"""Helpers for interpreting `SalesState`'s per-contact research as a queue of
business-category groups.

`research_agent` may produce multiple independent per-contact results
(`contacts_research`). Contacts in the same business category (industry)
share one Planner-generated plan and one human-approval pause instead of
each requiring its own — asking a human to approve the identical plan for
every jewelry shop in a batch is pure friction. Research itself stays fully
per-contact; only planning/approval is grouped. These helpers centralize
"which groups are in play and which one is current" so that logic isn't
duplicated across nodes.
"""

from __future__ import annotations


def get_selected_contacts(state: dict) -> list[dict]:
    """Every contact still in play for planning/approval, in order."""
    contacts_research = state.get("contacts_research")
    if not contacts_research:
        # Back-compat: state built directly (e.g. unit tests, or a future
        # caller that skips research_agent) with only a flat
        # research_result/research_report — treat it as a single contact.
        research_result = state.get("research_result") or {}
        return [
            {
                "company": (research_result.get("client_profile") or {}).get(
                    "company_name", "Unknown"
                ),
                "website": None,
                "research_result": research_result,
                "research_report": state.get("research_report", ""),
                "selected": True,
            }
        ]
    return [c for c in contacts_research if c.get("selected", True)]


def contact_industry(contact: dict) -> str | None:
    """The normalized industry string driving grouping, or None if missing/
    low-confidence — shared by `_group_key` and anything else (e.g. BoomConsole
    group sync) that needs the exact same label a contact was grouped under."""
    industry = ((contact.get("research_result") or {}).get("client_profile") or {}).get(
        "industry"
    )
    industry = (industry or "").strip().lower()
    return industry if industry and industry != "unknown" else None


def _group_key(contact: dict) -> str:
    industry = contact_industry(contact)
    if not industry:
        # Never merge on a missing/low-confidence industry — each such
        # contact stays its own singleton group.
        return f"company:{(contact.get('company') or '').strip().lower()}"
    return f"industry:{industry}"


def get_contact_groups(state: dict) -> list[list[dict]]:
    """Selected contacts grouped by business category, in first-seen order."""
    groups: dict[str, list[dict]] = {}
    order: list[str] = []
    for contact in get_selected_contacts(state):
        key = _group_key(contact)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(contact)
    return [groups[key] for key in order]


def get_current_group(state: dict) -> list[dict]:
    """The group of contacts currently being planned/approved together."""
    groups = get_contact_groups(state)
    idx = state.get("current_group_index", 0)
    return groups[min(idx, len(groups) - 1)]


def get_group_representative(state: dict) -> dict:
    """The contact whose research drives the shared plan for its group."""
    return get_current_group(state)[0]
