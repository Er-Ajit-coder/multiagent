"""Ties together formatting, member concept-id lookup, the BoomConsole group
push, and sync-ready persistence for one contact-group — the group-level
counterpart to `app/tools/contact_sync.py`. Called from
`app/graph/workflow.py`'s `human_approval_node` once a group's plan is
approved (group membership as of that moment, not earlier — a human can
still edit/reanalyze a group up to the point it's approved).
"""

from __future__ import annotations

import logging

from app.tools import sent_tracker
from app.tools.contact_store import load_contact
from app.tools.db_sync import sync_group_to_db
from app.tools.group_formatter import format_group_for_sync
from app.tools.group_store import save_group

logger = logging.getLogger(__name__)


def _skip_if_already_sent(email: str | None, company: str | None) -> bool:
    """Dedup check, kept as its own function and called from a single site
    in `_member_concept_ids` below — comment out *that* call (not this
    function) to go back to syncing every member into the BoomConsole
    audience unconditionally, with no other code changes needed.

    Checked here (before the member is ever added to the group) rather than
    at campaign-launch time, because MCP sends to a whole pre-built
    BoomConsole audience group in one call - there's no way to exclude an
    individual recipient once the group already contains them."""
    if not email:
        return False
    if sent_tracker.was_ever_sent(email):
        logger.info(
            "%s: this email is skipped as the email was sent previously (contact=%r)",
            email,
            company,
        )
        return True
    return False


def _member_concept_ids(group: list[dict]) -> list[str]:
    concept_ids = []
    for member in group:
        company = member.get("company")

        # Separate, single call site (see `_skip_if_already_sent` docstring):
        # comment out this `if` block to disable the dedup skip entirely.
        # if _skip_if_already_sent(member.get("email"), company):
        #     continue

        record = load_contact(company, member.get("website"))
        db_sync = (record or {}).get("metadata", {}).get("db_sync") or {}
        concept_id = db_sync.get("concept_id") if db_sync.get("ok") else None
        if concept_id:
            concept_ids.append(concept_id)
        else:
            logger.warning("Contact %r has no synced concept id - excluded from group sync", company)
    return concept_ids


def sync_contact_group(group: list[dict], campaign_request: dict) -> dict:
    """Sync one approved contact-group into BoomConsole as a `the_group`
    concept, linked to every member's already-synced contact concept.
    Never raises — a sync failure must not abort the graph run.
    """
    formatted = format_group_for_sync(group, campaign_request)
    group_name = formatted["name"]
    try:
        member_concept_ids = _member_concept_ids(group)
        result = sync_group_to_db(formatted, member_concept_ids)
        if result.get("ok"):
            save_group(
                {
                    "label": formatted["label"],
                    "name": formatted["name"],
                    "description": formatted["description"],
                    "status": "public",
                    "member_contact_ids": member_concept_ids,
                    "member_companies": [m["company"] for m in formatted["member_companies"]],
                    "concept_id": result.get("concept_id"),
                    "owner_entity_id": result.get("entity_id"),
                }
            )
            print(
                f"[GROUP SYNC] OK synced {group_name!r} to entity {result.get('entity_id')} "
                f"(concept_id={result.get('concept_id')}, members={len(member_concept_ids)})"
            )
        else:
            print(f"[GROUP SYNC] SKIP {group_name!r}: {result.get('error')}")
        return result
    except Exception as exc:  # noqa: BLE001 - deliberately broad, see docstring
        logger.warning("Contact-group DB sync failed for %r: %s", group_name, exc)
        print(f"[GROUP SYNC] FAIL {group_name!r}: {exc}")
        return {"ok": False, "error": str(exc)}
