"""Article Writer Agent: turns already-researched, already-ranked company
data into a fact-grounded listicle article.

Owns: headline + section drafting, and feedback-driven revision. Does NOT
research, rank, publish, or send anything — it only transforms the
`contacts_research` `research_agent()` already produced (including the
`article_facts` field on each contact's `research_result`) into prose,
under the same no-fabrication/evidence-citation discipline research_agent
already enforces. See app/prompts/article_prompt.py for the actual rules.
"""

from __future__ import annotations

import threading

from app.config import call_llm, get_last_llm_warning
from app.domains.article.state import UnifiedState
from app.json_utils import safe_json_loads
from app.domains.article.prompts.writer import ARTICLE_WRITER_SYSTEM_PROMPT, build_article_prompt
from app.tools.places_search import parse_industry_location

REQUIRED_DRAFT_KEYS = ("headline", "intro", "sections", "conclusion", "sources")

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


def _selected_ranked_contacts(state: UnifiedState) -> list[dict]:
    """`contacts_research` selected subset, already in rank order — the
    ranking step (`_rank_and_select_contacts` in research_agent.py) sorts
    its output by rank ascending, so filtering preserves that order."""
    contacts_research = state.get("contacts_research") or []
    return [c for c in contacts_research if c.get("selected")]


def _derive_topic(campaign_request: dict, selected_count: int) -> str:
    query = campaign_request.get("query") or ""
    industry, location = parse_industry_location(query)
    if industry and location:
        return f"Top {selected_count} {industry.title()} in {location.title()}"
    return query or f"Top {selected_count} Businesses"


def _heuristic_draft(ranked_contacts: list[dict], topic: str) -> dict:
    """Offline fallback used when the LLM call fails or returns a malformed
    response — never invents facts, only restates what's already in the
    vetted `reasoning` field and lists whatever distilled evidence
    research_agent() already produced as this section's sources.

    Note: `research_result["evidence"]` entries (produced by
    `build_deep_research_prompt`'s {claim, source_type, source_title, url,
    support, confidence} schema — see research_prompt.py) don't carry their
    own id; the `evidence_ids` referenced elsewhere in research_result point
    back to the original *input* evidence list (transient, not part of
    research_result), not to this distilled output list. So this fallback
    assigns its own per-section source ids rather than trying to resolve
    ones that don't exist here.
    """
    sections = []
    sources = []
    next_source_id = 1

    for contact in ranked_contacts:
        company = contact.get("company") or "Unknown company"
        rank = contact.get("rank")
        reasoning = contact.get("reasoning") or "Selected based on the available research."
        evidence = (contact.get("research_result") or {}).get("evidence") or []

        section_source_ids = []
        for e in evidence:
            if not isinstance(e, dict):
                continue
            source_id = f"source_{next_source_id}"
            next_source_id += 1
            section_source_ids.append(source_id)
            sources.append(
                {
                    "evidence_id": source_id,
                    "source_type": e.get("source_type"),
                    "title": e.get("source_title") or e.get("title"),
                    "url": e.get("url"),
                }
            )

        sections.append(
            {
                "company": company,
                "rank": rank,
                "heading": f"{rank}. {company}" if rank else company,
                "body": reasoning,
                "evidence_ids": section_source_ids,
            }
        )

    return {
        "headline": topic,
        "intro": f"A ranked look at {topic.lower()}, based on available research.",
        "sections": sections,
        "conclusion": "Rankings reflect the research available at the time of writing.",
        "sources": sources,
    }


def _write_or_revise(
    ranked_contacts: list[dict], topic: str, feedback: str | None, previous_draft: dict | None
) -> dict:
    prompt = build_article_prompt(ranked_contacts, topic, feedback, previous_draft)
    raw = call_llm(ARTICLE_WRITER_SYSTEM_PROMPT, prompt)
    context = "Article draft" if not feedback else "Article revision"
    _note_llm_warning(context)
    parsed = safe_json_loads(raw)

    if isinstance(parsed, dict) and all(key in parsed for key in REQUIRED_DRAFT_KEYS):
        return parsed

    if not get_last_llm_warning():
        _note_schema_mismatch(context)
    return _heuristic_draft(ranked_contacts, topic)


def _render_body(draft: dict) -> str:
    lines = [f"# {draft.get('headline', '')}", "", draft.get("intro", ""), ""]
    for section in draft.get("sections") or []:
        lines.append(f"## {section.get('heading', section.get('company', ''))}")
        lines.append(section.get("body", ""))
        lines.append("")
    conclusion = draft.get("conclusion")
    if conclusion:
        lines.append(conclusion)
    return "\n".join(lines)


def article_writer_agent(state: UnifiedState) -> dict:
    """Writes a fresh article draft, or — when `article_feedback` is present
    on state (set by `article_approval`'s edit path in
    app/domains/article/graph.py) — revises the existing `article_draft`
    instead. Same function handles both, mirroring how the Planner Agent
    handles initial planning and feedback-driven revision in one call path.
    """
    _warnings().clear()
    campaign_request = state.get("campaign_request") or {}
    ranked_contacts = _selected_ranked_contacts(state)
    topic = _derive_topic(campaign_request, len(ranked_contacts))

    feedback = state.get("article_feedback") or None
    previous_draft = state.get("article_draft") if feedback else None

    draft = _write_or_revise(ranked_contacts, topic, feedback, previous_draft)

    return {
        "article_draft": draft,
        "article_headline": draft.get("headline"),
        "article_body": _render_body(draft),
        "article_sections": draft.get("sections") or [],
        "article_sources": draft.get("sources") or [],
        "article_feedback": "",
        "llm_warnings": (state.get("llm_warnings") or []) + _warnings(),
    }
