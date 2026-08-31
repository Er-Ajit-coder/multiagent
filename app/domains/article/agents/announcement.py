"""Article Campaign Agent: writes the "you're featured" announcement email
for each top-N contact in a published article.

Mirrors app/agents/campaign_agent.py's per-contact content-generation shape
(one `campaign_assets` dict per contact, in `contact_plans`), but produces
announcement content instead of a product pitch, and skips everything
campaign_agent does that this flow doesn't need: no template reuse/storage,
no multi-step sequencing, no MCP audience/campaign-create calls. The output
shape is exactly what `communication_agent`'s per-contact direct-dispatch
path already expects, so delivery needs no new code.
"""

from __future__ import annotations

import re
import threading

from app.config import call_llm, get_last_llm_warning
from app.domains.article.state import UnifiedState
from app.graph.contact_queue import contact_industry
from app.json_utils import safe_json_loads
from app.domains.article.prompts.announcement import (
    ARTICLE_CAMPAIGN_SYSTEM_PROMPT,
    build_article_announcement_prompt,
)
from app.tools.places_search import parse_industry_location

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


def _slugify(text: str, max_len: int = 60) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", (text or "").strip().lower()).strip("_")
    return (slug or "company")[:max_len]


def _selected_ranked_contacts(state: UnifiedState) -> list[dict]:
    contacts_research = state.get("contacts_research") or []
    return [c for c in contacts_research if c.get("selected")]


def _derive_industry_label(campaign_request: dict, ranked_contacts: list[dict]) -> str:
    """A human-facing category phrase (e.g. "Jewellers in Kathmandu"), used
    verbatim in the announcement email so wording is dynamic per industry
    with no industry-specific logic in this module. Prefers each contact's
    own researched industry (via `contact_industry()`, same normalization
    used for sales-flow grouping); falls back to parsing the original
    query text when research didn't establish an industry."""
    query = campaign_request.get("query") or ""
    _, location = parse_industry_location(query)

    industry = None
    if ranked_contacts:
        industry = contact_industry(ranked_contacts[0])
    if not industry:
        industry, _ = parse_industry_location(query)

    if industry and location:
        return f"{industry.title()} in {location.title()}"
    return (industry or query or "this list").title()


def _heuristic_announcement(
    company: str, rank: int | None, total: int, industry_label: str, article_headline: str, article_url: str
) -> tuple[str, str]:
    rank_text = f"#{rank} of {total}" if rank else f"one of the top {total}"
    subject = f"{company} — {rank_text} {industry_label}"
    body = (
        f"<p>Congratulations — {company} was named {rank_text} in "
        f"{article_headline!r}.</p>"
        f'<p>Read the full article here: <a href="{article_url}">{article_url}</a></p>'
    )
    return subject, body


def _run_article_announcement_for_one(
    company: str,
    email: str | None,
    rank: int | None,
    total: int,
    reasoning: str | None,
    industry_label: str,
    article_headline: str,
    article_url: str,
) -> dict:
    prompt = build_article_announcement_prompt(
        company, industry_label, article_headline, article_url, rank, total, reasoning
    )
    raw = call_llm(ARTICLE_CAMPAIGN_SYSTEM_PROMPT, prompt)
    context = f"Article announcement email for {company!r}"
    _note_llm_warning(context)
    parsed = safe_json_loads(raw)

    if isinstance(parsed, dict) and parsed.get("subject") and parsed.get("body"):
        subject, body = parsed["subject"], parsed["body"]
        template_source = "generated"
    else:
        if not get_last_llm_warning():
            _note_schema_mismatch(context)
        subject, body = _heuristic_announcement(company, rank, total, industry_label, article_headline, article_url)
        template_source = "heuristic"

    status = "pending_dispatch" if email else "skipped_no_email"
    if status == "skipped_no_email":
        _warnings().append(
            f"Article announcement: {company or 'a featured contact'} has no discoverable "
            f"email — this contact's announcement was skipped, not sent"
        )

    return {
        "channel": "email",
        "recipient_email": email,
        "recipient_phone": None,
        "sequence": [
            {
                "step": 1,
                "send_at": None,
                "status": status,
                "template_id": f"article_announcement_{_slugify(company)}",
                "template_source": template_source,
                "subject": subject,
                "body": body,
                "cta": None,
            }
        ],
        "send_status": status,
    }


def article_campaign_agent(state: UnifiedState) -> dict:
    """Generate the announcement email for every featured contact. Runs
    once, after `publisher_agent` has produced a real
    `published_article_url` — mirrors `campaign_agent`'s "runs once after
    approval, no per-contact human loop" shape."""
    _warnings().clear()
    campaign_request = state.get("campaign_request") or {}
    ranked_contacts = _selected_ranked_contacts(state)
    total = len(ranked_contacts)
    article_headline = state.get("article_headline") or ""
    article_url = state.get("published_article_url") or ""
    industry_label = _derive_industry_label(campaign_request, ranked_contacts)

    contact_plans = []
    for contact in ranked_contacts:
        assets = _run_article_announcement_for_one(
            company=contact.get("company"),
            email=contact.get("email"),
            rank=contact.get("rank"),
            total=total,
            reasoning=contact.get("reasoning"),
            industry_label=industry_label,
            article_headline=article_headline,
            article_url=article_url,
        )
        contact_plans.append(
            {
                "company": contact.get("company"),
                "website": contact.get("website"),
                "email": contact.get("email"),
                "phone": contact.get("phone"),
                "campaign_assets": assets,
            }
        )

    return {
        "contact_plans": contact_plans,
        "llm_warnings": (state.get("llm_warnings") or []) + _warnings(),
    }
