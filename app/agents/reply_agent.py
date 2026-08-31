"""Reply Agent: interprets an inbound prospect reply and decides what (if
anything) to say back, using only verified product knowledge.

Boundary: this file decides WHAT to say (intent/sentiment/confidence/reply
body) and whether it's safe to auto-send; it never sends anything itself —
`communication_agent.py` (HOW/delivery) executes the decision, exactly like
the Planner decides strategy while the Campaign Agent only executes it.

Not a graph node — called as a plain per-message function from
`communication_agent.py`'s incoming-reply intake flow, the same way
`campaign_agent.py` calls `_run_campaign_for_one` per contact.
"""

from __future__ import annotations

import threading

from app.config import REPLY_AUTO_SEND_CONFIDENCE_THRESHOLD, call_llm, get_last_llm_warning
from app.graph.state import SalesState
from app.json_utils import safe_json_loads
from app.knowledge.products import load_products
from app.prompts.reply_prompt import REPLY_SYSTEM_PROMPT, build_reply_analysis_prompt

REQUIRED_REPLY_KEYS = (
    "intent",
    "sentiment",
    "is_product_related",
    "product_questions",
    "reply_subject",
    "reply_body",
    "confidence",
)

# Accumulates human-readable reasons whenever an LLM call in this module fell
# back to the offline heuristic path — reset at the top of `reply_agent` and
# merged into `state["llm_warnings"]` on return. Mirrors the same pattern in
# `research_agent.py`/`planner_agent.py`/`campaign_agent.py`.
#
# Thread-local (not a plain module-level list) — see the matching comment in
# app/agents/research_agent.py for why: concurrent graph threads in one
# `langgraph dev` process would otherwise race on a shared list.
_warnings_local = threading.local()


def _warnings() -> list[str]:
    if not hasattr(_warnings_local, "items"):
        _warnings_local.items = []
    return _warnings_local.items


def _note_llm_warning(context: str) -> None:
    reason = get_last_llm_warning()
    if reason:
        _warnings().append(f"{context}: {reason}")


def _note_schema_mismatch(context: str) -> None:
    _warnings().append(f"{context}: LLM response didn't match the expected format — used offline heuristic fallback")


_UNSUBSCRIBE_KEYWORDS = ("unsubscribe", "stop emailing", "remove me", "opt out", "opt-out")
_OUT_OF_OFFICE_KEYWORDS = ("out of office", "out-of-office", "on vacation", "on leave", "auto-reply", "automatic reply")
_INTERESTED_KEYWORDS = ("interested", "sounds good", "tell me more", "let's talk", "schedule a call", "book a demo")
_OBJECTION_KEYWORDS = ("not interested", "no thanks", "too expensive", "not a good fit", "already have")
_QUESTION_KEYWORDS = ("?", "pricing", "price", "cost", "feature", "package", "plan", "integrate", "support")


def _classify_intent_heuristic(message_body: str) -> dict:
    """Keyword-based fallback used when the LLM call fails/returns malformed
    JSON — mirrors the style of planner_agent.py's offer/date-range regex
    heuristics: cheap, deterministic, conservative."""
    text = (message_body or "").lower()

    if any(kw in text for kw in _UNSUBSCRIBE_KEYWORDS):
        return {"intent": "unsubscribe", "sentiment": "negative", "is_product_related": False}
    if any(kw in text for kw in _OUT_OF_OFFICE_KEYWORDS):
        return {"intent": "out_of_office", "sentiment": "neutral", "is_product_related": False}
    if any(kw in text for kw in _OBJECTION_KEYWORDS):
        return {"intent": "objection", "sentiment": "negative", "is_product_related": False}
    if any(kw in text for kw in _QUESTION_KEYWORDS):
        return {"intent": "question", "sentiment": "neutral", "is_product_related": True}
    if any(kw in text for kw in _INTERESTED_KEYWORDS):
        return {"intent": "interested", "sentiment": "positive", "is_product_related": False}
    return {"intent": "unknown", "sentiment": "neutral", "is_product_related": False}


def _search_product_knowledge(message_body: str, products: list[dict]) -> list[dict]:
    """Simple keyword-overlap match against product features/problems
    solved/package names+descriptions — same load-then-filter approach the
    Planner already uses (`_heuristic_match_score`), no new index."""
    text = (message_body or "").lower()
    matches = []
    for product in products:
        haystacks = [
            product.get("name", ""),
            product.get("description", ""),
            *product.get("features", []),
            *product.get("problems_solved", []),
            *[pkg.get("name", "") for pkg in product.get("packages", [])],
            *[pkg.get("description", "") for pkg in product.get("packages", [])],
        ]
        if any(str(h).lower() and str(h).lower() in text for h in haystacks):
            matches.append(product)
    return matches


def _generate_reply_heuristic(intent: dict, matched_knowledge: list[dict], contact_plan: dict) -> dict:
    """Template-based fallback reply, built ONLY from matched_knowledge —
    never invents pricing/features not present in it."""
    client_profile = contact_plan.get("client_profile") or {}
    contact_name = client_profile.get("contact_name") or "there"

    if intent["intent"] == "unsubscribe":
        return {
            "reply_subject": None,
            "reply_body": None,
            "confidence": 1.0,  # confidently "don't send anything"
        }
    if intent["intent"] == "out_of_office":
        return {"reply_subject": None, "reply_body": None, "confidence": 1.0}

    if intent["intent"] == "question" and matched_knowledge:
        feature_bits = ", ".join(p.get("name", p.get("product_id", "")) for p in matched_knowledge)
        body = (
            f"Hi {contact_name},\n\n"
            f"Thanks for asking! {feature_bits} covers what you're looking for — "
            "happy to walk you through the details on a quick call.\n\n"
            "Best,\nThe Team"
        )
        return {"reply_subject": "Re: your question", "reply_body": body, "confidence": 0.6}

    if intent["intent"] == "interested":
        body = (
            f"Hi {contact_name},\n\n"
            "Great to hear! Let's find a time to talk through the details.\n\n"
            "Best,\nThe Team"
        )
        return {"reply_subject": "Re: let's connect", "reply_body": body, "confidence": 0.5}

    # objection / unknown / unanswerable question — don't guess
    return {"reply_subject": None, "reply_body": None, "confidence": 0.3}


def _build_reply(message_body: str, contact_plan: dict, products: list[dict]) -> dict:
    prompt = build_reply_analysis_prompt(message_body, contact_plan, products)
    raw = call_llm(REPLY_SYSTEM_PROMPT, prompt)
    _note_llm_warning("Reply analysis")
    parsed = safe_json_loads(raw)
    if isinstance(parsed, dict) and all(key in parsed for key in REQUIRED_REPLY_KEYS):
        parsed.setdefault("matched_knowledge", [])
        return parsed

    if not get_last_llm_warning():
        _note_schema_mismatch("Reply analysis")

    intent = _classify_intent_heuristic(message_body)
    matched_knowledge = _search_product_knowledge(message_body, products) if intent["is_product_related"] else []
    reply = _generate_reply_heuristic(intent, matched_knowledge, contact_plan)
    return {
        "intent": intent["intent"],
        "sentiment": intent["sentiment"],
        "is_product_related": intent["is_product_related"],
        "product_questions": [message_body] if intent["intent"] == "question" else [],
        "matched_knowledge": matched_knowledge,
        "reply_subject": reply["reply_subject"],
        "reply_body": reply["reply_body"],
        "confidence": reply["confidence"],
    }


def _decide(parsed: dict) -> tuple[str, str | None]:
    if not parsed.get("is_product_related") and parsed.get("intent") == "unknown":
        return "escalate", "unrecognized/non-product reply"
    if parsed.get("intent") in ("unsubscribe", "out_of_office"):
        return "escalate", f"{parsed['intent']} — no auto-reply sent"
    if not parsed.get("reply_body"):
        return "escalate", "no reply could be drafted from available product knowledge"
    if (parsed.get("confidence") or 0.0) >= REPLY_AUTO_SEND_CONFIDENCE_THRESHOLD:
        return "auto_reply", None
    return "escalate", "confidence below threshold"


def reply_agent(inbound_message: dict, contact_plan: dict, state: SalesState) -> dict:
    """Analyze one inbound reply and decide whether/what to auto-reply.

    Returns a partial-state dict (`reply_actions`, `llm_warnings`) meant to
    be merged by the caller (`communication_agent.py`), same convention as
    every other agent function in this codebase.
    """
    _warnings().clear()
    message_body = inbound_message.get("body", "")
    products = load_products()

    parsed = _build_reply(message_body, contact_plan, products)
    decision, escalation_reason = _decide(parsed)

    action = {
        "message_id": inbound_message.get("message_id"),
        "contact": contact_plan.get("company"),
        "intent": parsed.get("intent"),
        "sentiment": parsed.get("sentiment"),
        "is_product_related": parsed.get("is_product_related"),
        "product_questions": parsed.get("product_questions") or [],
        "matched_knowledge": parsed.get("matched_knowledge") or [],
        "confidence": parsed.get("confidence"),
        "decision": decision,
        "reply_subject": parsed.get("reply_subject"),
        "reply_body": parsed.get("reply_body"),
        "escalation_reason": escalation_reason,
    }

    return {
        "reply_actions": (state.get("reply_actions") or []) + [action],
        "llm_warnings": (state.get("llm_warnings") or []) + _warnings(),
    }
