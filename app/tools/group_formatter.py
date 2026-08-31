"""Builds the sync-ready payload for one contact-group — the group-level
counterpart to `app/tools/contact_formatter.py`.

`group` is the list of per-contact entries a Planner/Approval group is made
of (`app/graph/contact_queue.get_current_group`'s shape: each entry carries
`company`, `website`, and `research_result`, the same deep-research dict
`app/agents/research_agent.py` produces). No LLM call here — deterministic
composition only, matching `contact_formatter.py`'s style.
"""

from __future__ import annotations

from app.graph.contact_queue import contact_industry

_MAX_LIST_ITEMS = 3


def _as_text(item) -> str:
    """`pain_points`/`opportunities` entries are plain strings from the LLM
    path but dicts (e.g. `{"issue": ..., "confidence": ..., ...}`) from the
    offline heuristic fallback (`research_tools.deep_research_contact`) —
    normalize either shape to a short display string."""
    if isinstance(item, dict):
        for key in ("issue", "opportunity", "text", "description", "name"):
            if item.get(key):
                return str(item[key])
        return ""
    return str(item or "")


def _dedup_preserve_order(items: list) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        text = _as_text(item).strip()
        if not text or text.lower() in seen:
            continue
        seen.add(text.lower())
        out.append(text)
    return out


def _group_label(group: list[dict]) -> str:
    """The same label `contact_queue._group_key` grouped these contacts
    under — an industry name, or the representative's company for a
    singleton (unknown-industry) group."""
    industry = contact_industry(group[0])
    if industry:
        return industry
    return (group[0].get("company") or "unknown").strip().lower()


def _group_name(label: str, industry: str | None, query: str | None) -> str:
    # Industry alone (e.g. "Cafe Group") is the same across every run that
    # happens to find the same industry — not distinguishable. The original
    # lead-generation query is unique-ish per run and far more useful for
    # telling groups apart in BoomConsole, so prefer it when available.
    # specific_contacts mode has no query, so it keeps the industry-based name.
    if query:
        return f"{query.strip().title()} Group"
    if industry:
        return f"{industry.title()} Group"
    return f"{label.title()} Group"


def _build_description(group: list[dict], industry: str | None) -> str:
    """Deterministic summary built from fields already gathered during
    research (business overview, pain points, opportunities) — not
    otherwise surfaced on the group's name/status."""
    companies = [c.get("company") for c in group if c.get("company")]
    pain_points: list[str] = []
    opportunities: list[str] = []
    overview_summaries: list[str] = []

    for contact in group:
        research_result = contact.get("research_result") or {}
        pain_points.extend(research_result.get("pain_points") or [])
        opportunities.extend(research_result.get("opportunities") or [])
        overview = research_result.get("business_overview") or {}
        summary = overview.get("summary") if isinstance(overview, dict) else None
        if summary:
            overview_summaries.append(summary)

    pain_points = _dedup_preserve_order(pain_points)[:_MAX_LIST_ITEMS]
    opportunities = _dedup_preserve_order(opportunities)[:_MAX_LIST_ITEMS]

    if industry:
        lines = [f"Group of {len(group)} researched contact(s) in the {industry} industry: {', '.join(companies)}."]
    else:
        lines = [f"Group of {len(group)} researched contact(s): {', '.join(companies)}."]

    if overview_summaries:
        lines.append(overview_summaries[0])
    if pain_points:
        lines.append("Shared pain points: " + "; ".join(pain_points) + ".")
    if opportunities:
        lines.append("Shared opportunities: " + "; ".join(opportunities) + ".")

    return " ".join(lines)


def format_group_for_sync(group: list[dict], campaign_request: dict) -> dict:
    """Build the sync-ready payload for one contact-group.

    `group` never gets mutated or dropped — this only reshapes already-
    gathered research data for the BoomConsole group sync target.
    """
    industry = contact_industry(group[0])
    label = _group_label(group)
    query = campaign_request.get("query")

    return {
        "label": label,
        "name": _group_name(label, industry, query),
        "description": _build_description(group, industry),
        "industry": industry,
        "member_companies": [
            {"company": c.get("company"), "website": c.get("website")} for c in group
        ],
        "campaign_goal": campaign_request.get("goal", ""),
    }
