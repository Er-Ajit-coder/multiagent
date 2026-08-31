"""LLM configuration and single access point used by every agent.

Kept as one thin function so agents stay simple and tests can monkeypatch
`call_llm` instead of reaching into each agent's internals.

Supports OpenAI, Anthropic, Google (Gemini), and local Ollama models. Pick
one with `LLM_PROVIDER` in `.env` (openai | anthropic | google | ollama); if
unset, the provider is auto-detected from whichever API key is present, and
falls back to an offline stub if none is configured.
"""

from __future__ import annotations

import json
import logging
import os
import threading

from dotenv import load_dotenv

from app.logging_config import setup_logging

load_dotenv()
setup_logging()

logger = logging.getLogger(__name__)

# --- Research Agent limits (prevent unbounded crawling/searching) ---
MAX_WEBSITE_PAGES = int(os.getenv("MAX_WEBSITE_PAGES", "5"))
MAX_SEARCH_QUERIES = int(os.getenv("MAX_SEARCH_QUERIES", "12"))
MAX_RESULTS_PER_QUERY = int(os.getenv("MAX_RESULTS_PER_QUERY", "5"))
MAX_SOURCE_CHARS = int(os.getenv("MAX_SOURCE_CHARS", "8000"))

_PROVIDER_KEY_ENV = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "google": "GOOGLE_API_KEY",
}


def _resolve_provider() -> str:
    provider = os.getenv("LLM_PROVIDER", "").strip().lower()
    if provider:
        return provider
    for name, key_env in _PROVIDER_KEY_ENV.items():
        if os.getenv(key_env):
            return name
    if os.getenv("OLLAMA_MODEL") or os.getenv("OLLAMA_BASE_URL"):
        return "ollama"
    return "stub"


_DEFAULT_MODELS = {
    "openai": ("OPENAI_MODEL", "gpt-4o-mini"),
    "anthropic": ("ANTHROPIC_MODEL", "claude-sonnet-5"),
    "google": ("GOOGLE_MODEL", "gemini-2.5-flash"),
    "ollama": ("OLLAMA_MODEL", "qwen2.5:7b"),
}


def _resolve_model_name(provider: str) -> str:
    env_var, default = _DEFAULT_MODELS[provider]
    return os.getenv(env_var, default)


def _build_chat_model(provider: str):
    model = _resolve_model_name(provider)

    if provider == "openai":
        from langchain_openai import ChatOpenAI

        return ChatOpenAI(model=model, temperature=0)

    if provider == "anthropic":
        from langchain_anthropic import ChatAnthropic

        return ChatAnthropic(model=model, temperature=0)

    if provider == "google":
        from langchain_google_genai import ChatGoogleGenerativeAI

        return ChatGoogleGenerativeAI(model=model, temperature=0)

    if provider == "ollama":
        from langchain_ollama import ChatOllama

        return ChatOllama(
            model=model,
            base_url=os.getenv("OLLAMA_BASE_URL", "http://localhost:11434"),
            temperature=0,
        )

    raise ValueError(
        f"Unknown LLM_PROVIDER '{provider}'. Expected one of: openai, anthropic, google, ollama."
    )


def _stub_response(system_prompt: str, user_prompt: str) -> str:
    """Deterministic offline fallback so the graph runs without any provider configured."""
    return json.dumps(
        {
            "note": "No LLM provider configured — returning stub response.",
            "system_prompt_excerpt": system_prompt[:200],
            "user_prompt_excerpt": user_prompt[:200],
        }
    )


_last_llm_warning: str | None = None


def get_last_llm_warning() -> str | None:
    """The reason the most recent `call_llm()` call fell back to the offline
    stub/heuristic path, or None if it returned a real model response.
    Callers check this right after `call_llm()` to record *why* their
    existing malformed-JSON fallback branch is about to fire, instead of
    that fallback looking identical whether the LLM is unavailable or just
    returned unexpected JSON."""
    return _last_llm_warning


# Per-thread flag set whenever a `call_llm`/OpenAI-search call fails
# specifically because billing credits/quota ran out (not a generic/transient
# error) — checked once per graph node by `app.graph.workflow._with_credits_gate`
# so a human can be paused-and-alerted instead of the run silently continuing
# on degraded offline heuristics. Thread-local for the same reason as
# `research_agent.py`'s `_warnings_local`: concurrent graph threads in one
# `langgraph dev`/API process must not race on a shared flag.
_credits_local = threading.local()


def mark_credits_exhausted(provider: str, detail: str) -> None:
    _credits_local.exhausted = {"provider": provider, "detail": detail}


def pop_credits_exhausted() -> dict | None:
    """Return and clear the current thread's credits-exhausted flag, if set."""
    exhausted = getattr(_credits_local, "exhausted", None)
    _credits_local.exhausted = None
    return exhausted


def is_credits_exhausted_pending() -> bool:
    """Non-destructive read of the current thread's credits-exhausted flag
    (see `mark_credits_exhausted`/`pop_credits_exhausted`) — used by
    research_agent.py to skip persisting a contact whose research just hit
    a credential failure, without consuming the flag the outer
    `_with_credits_gate` (app/graph/workflow.py) still needs to see."""
    return bool(getattr(_credits_local, "exhausted", None))


def is_credits_exhausted_error(exc: Exception) -> bool:
    """Matches any provider failure that means the run can't produce real
    results until a human acts: exhausted billing/quota, an invalid/expired
    API key, or a rate limit (429) — including a plain transient one. All
    three get paused-and-alerted rather than silently absorbed into the
    offline-heuristic fallback, since silently degrading a whole
    research/planning/campaign step to placeholder content is worse than one
    extra human click, even when the rate limit would in principle clear on
    its own. Only genuine connection/timeout errors (unrelated to
    credentials) are left to the existing silent fallback."""
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(
        keyword in text
        for keyword in (
            # Quota/billing exhaustion.
            "insufficient_quota",
            "credit_balance_exhausted",
            "exceeded your current quota",
            "insufficient credit",
            "out of credits",
            # Invalid/expired/missing API key.
            "invalid_api_key",
            "invalid api key",
            "incorrect api key",
            "unauthorized",
            "401",
            # Rate limiting, including plain transient 429s.
            "429",
            "rate limit",
        )
    )


def _classify_llm_error(exc: Exception) -> str:
    """Generic substring classification over the exception text — avoids
    importing every provider SDK's exception classes (openai/anthropic/
    google/ollama all raise different types) while still giving a useful
    reason instead of a raw stack trace."""
    text = f"{type(exc).__name__}: {exc}".lower()
    if "401" in text or "unauthorized" in text or "authentication" in text or "invalid api key" in text:
        return "invalid or missing API key"
    if "429" in text or "rate limit" in text or "quota" in text or "insufficient_quota" in text:
        return "rate limited or out of credits/quota"
    if "connection" in text or "timeout" in text or "timed out" in text:
        return "network/connection error"
    detail = f"{type(exc).__name__}: {exc}"
    return detail[:200]


def call_llm(system_prompt: str, user_prompt: str) -> str:
    """Call the configured chat model and return its raw text content.

    Never raises for provider/API failures — falls back to the same offline
    stub response used when no provider is configured at all, so every
    caller's existing malformed-JSON fallback logic handles both cases
    identically. `get_last_llm_warning()` reports why, right after the call.
    """
    global _last_llm_warning
    _last_llm_warning = None

    provider = _resolve_provider()
    if provider == "stub":
        _last_llm_warning = "No LLM provider configured — using offline heuristic fallback"
        print("[LLM] provider=stub (no API key/provider configured) — returning offline stub response")
        return _stub_response(system_prompt, user_prompt)

    print(f"[LLM] provider={provider} model={_resolve_model_name(provider)}")

    from langchain_core.messages import HumanMessage, SystemMessage

    try:
        llm = _build_chat_model(provider)
        response = llm.invoke(
            [SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)]
        )
        return response.content
    except Exception as exc:  # noqa: BLE001 - deliberately broad: any provider SDK can raise here
        reason = _classify_llm_error(exc)
        _last_llm_warning = f"LLM call to {provider} failed ({reason}) — using offline heuristic fallback"
        logger.warning("call_llm: %s call failed: %s", provider, exc)
        if is_credits_exhausted_error(exc):
            mark_credits_exhausted(provider, str(exc))
        return _stub_response(system_prompt, user_prompt)


def get_sender_details() -> dict:
    """Resolve the operator's own sender/company identity (SMTP config,
    sender email/name/phone) used by the Campaign Agent to attach to its
    output for a future sending step.

    Two-tier, per-field fallback: `app/knowledge/company/profile.json` (a
    document the operator provides, same idea as product knowledge) wins
    when it sets a field; otherwise falls back to the matching `.env` var.
    Never raises — an unconfigured field just resolves to None.
    """
    from app.knowledge.company import load_company_profile

    profile = load_company_profile()
    smtp_profile = profile.get("smtp") or {}

    return {
        "sender_email": profile.get("sender_email") or os.getenv("SENDER_EMAIL"),
        "sender_name": profile.get("sender_name") or os.getenv("SENDER_NAME"),
        "sender_phone": profile.get("sender_phone") or os.getenv("SENDER_PHONE"),
        "smtp": {
            "host": smtp_profile.get("host") or os.getenv("SMTP_HOST"),
            "port": smtp_profile.get("port") or os.getenv("SMTP_PORT"),
            "username": smtp_profile.get("username") or os.getenv("SMTP_USERNAME"),
            "password": smtp_profile.get("password") or os.getenv("SMTP_PASSWORD"),
        },
    }


def get_mcp_config() -> dict:
    """Resolve the Communication MCP server's connection details. Used by
    the Campaign Agent to create one real campaign per contact-group
    (audience = that group's BoomConsole concept_id, not a fixed `.env`
    default) and by the Communication Agent to launch it.

    `.env`-only (no `profile.json` tier, unlike `get_sender_details()`) —
    never raises; an unconfigured field just resolves to None, and both
    agents treat a missing `server_url`/`jwt` as "skip".
    """
    return {
        "server_url": os.getenv("MCP_SERVER_URL"),
        "jwt": os.getenv("MCP_JWT"),
        "timeout": int(os.getenv("MCP_TIMEOUT", "15")),
    }


def get_boomconsole_config() -> dict:
    """Resolve the BoomConsole (CCS concept-graph) connection details, used
    by `app/tools/db_sync.py` to sync a researched contact into the target
    entity ("clientid") after the Research Agent saves it locally.

    Uses the same env var names as the Medium_extractor reference
    (`CLIENT_ID`/`CLIENT_SECRET`/`BOOM_URL`/`BOOM_NODE_URL`) for the service
    account. This is a single-operator system with no separate per-request
    entity/user identity, so both `entity_id` (the "clientid" contacts are
    synced under) and `user_id` (the concept creator) default to `CLIENT_ID`
    itself, same as the reference's own `self._entity_id = env_client_id`
    fallback — `BOOM_ENTITY_ID`/`BOOM_USER_ID` can still override either
    independently if ever needed. `ACCESS_ID`/`SESSION_INFORMATION_ID`
    default to the reference's own defaults (4/999).

    `.env`-only, same shape as `get_mcp_config()` — never raises; a missing
    `client_id`/`client_secret`/`entity_id` just means sync is skipped.
    """
    client_id = os.getenv("CLIENT_ID") or None
    try:
        default_user_id = int(client_id) if client_id else 101
    except ValueError:
        default_user_id = 101

    return {
        "client_id": client_id,
        "client_secret": os.getenv("CLIENT_SECRET") or None,
        # `or default` (not `os.getenv(var, default)`) throughout: a `.env`
        # line like `BOOM_USER_ID=` sets the var to `""`, not "unset", so the
        # getenv-default form would silently return the empty string instead
        # of falling back — and `int("")` raises.
        "url": os.getenv("BOOM_URL") or "https://boomconsole.com",
        "node_url": os.getenv("BOOM_NODE_URL") or "https://boomconsole.com",
        "entity_id": os.getenv("BOOM_ENTITY_ID") or client_id,
        "user_id": int(os.getenv("BOOM_USER_ID") or default_user_id),
        "access_id": int(os.getenv("ACCESS_ID") or "4"),
        "session_information_id": int(os.getenv("SESSION_INFORMATION_ID") or "999"),
    }


# Reply Agent auto-sends its generated response only when confident enough;
# otherwise the reply is escalated to `state["pending_escalations"]` for a
# human to handle instead.
REPLY_AUTO_SEND_CONFIDENCE_THRESHOLD = float(os.getenv("REPLY_AUTO_SEND_CONFIDENCE_THRESHOLD", "0.90"))

# Bounded retry count for Communication Agent's MCP/SMTP dispatch calls —
# not infinite, so a persistently failing provider surfaces as a
# pending_escalations entry instead of looping.
COMMUNICATION_SEND_MAX_RETRIES = int(os.getenv("COMMUNICATION_SEND_MAX_RETRIES", "2"))

# Off by default: email campaigns generate a single send (matching the
# real MCP "regular" campaign, which only ever carries one subject/body)
# instead of a multi-step day-0/3/7 follow-up sequence.
ENABLE_CAMPAIGN_SEQUENCING = os.getenv("ENABLE_CAMPAIGN_SEQUENCING", "false").strip().lower() == "true"

# Off by default: every campaign run generates fresh subject/body content
# from the product JSON's current requirements instead of reusing a
# previously saved template for the same customer_type/goal/step. Generated
# content is still saved to app/templates/<channel>/ either way, purely as a
# record of what was actually sent — just never read back to decide content
# while this is off. Turn on to restore template reuse across contacts/runs.
ENABLE_TEMPLATE_REUSE = os.getenv("ENABLE_TEMPLATE_REUSE", "false").strip().lower() == "true"

# Off by default: skips every human-approval interrupt() in app/graph/workflow.py,
# auto-selecting "approved" at each of the 4 gates so the graph runs end-to-end
# without pausing. For local/automated testing only — this also lets the final
# schedule_review gate fire the real MCP create_campaign call unattended, so never
# enable this against a real MCP server/production data.
AUTO_APPROVE_GATES = os.getenv("AUTO_APPROVE_GATES", "false").strip().lower() == "true"
