"""Ties together formatting, sync-ready persistence, and the BoomConsole DB
push for one already-saved contact — the single entry point the Research
Agent calls right after `contact_store.save_contact()`.
"""

from __future__ import annotations

import logging
import sys

from app.tools.contact_formatter import format_contact_for_sync
from app.tools.contact_store import save_formatted_contact, update_contact_sync_status
from app.tools.db_sync import sync_contact_to_db

logger = logging.getLogger(__name__)


def _safe_print(message: str) -> None:
    """Print without letting the console's codec (e.g. Windows cp1252) turn a
    non-ASCII company name into an unhandled UnicodeEncodeError that aborts
    the whole graph run.
    """
    try:
        print(message)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "ascii"
        print(message.encode(encoding, errors="replace").decode(encoding))


def sync_researched_contact(record: dict) -> dict:
    """Format a saved contact, persist the sync-ready JSON, push it to
    BoomConsole, and record the result (incl. `concept_id`) back onto the
    contact's saved record. Never raises — a sync failure must not abort
    the graph run.

    Prints a `[DB SYNC]` status line either way (same visibility convention
    as `call_llm`'s `[LLM] provider=...` line in `app/config.py`) so the
    outcome is visible in the console/CLI demo without needing logging
    configured — the full result is also always written to
    `metadata.db_sync` on the contact's saved JSON.
    """
    company = record.get("company", "<unknown>")
    try:
        formatted = format_contact_for_sync(record)
        save_formatted_contact(record["contact_id"], formatted)
        result = sync_contact_to_db(formatted)
        update_contact_sync_status(record["contact_id"], result)
        if result.get("ok"):
            _safe_print(
                f"[DB SYNC] OK synced {company!r} to entity {result.get('entity_id')} "
                f"(concept_id={result.get('concept_id')})"
            )
        else:
            _safe_print(f"[DB SYNC] SKIP {company!r}: {result.get('error')}")
        return result
    except Exception as exc:  # noqa: BLE001 - deliberately broad, see docstring
        logger.warning("Contact DB sync failed for %r: %s", company, exc)
        _safe_print(f"[DB SYNC] FAIL {company!r}: {exc}")
        return {"ok": False, "error": str(exc)}
