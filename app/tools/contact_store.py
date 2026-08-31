"""Persistence for researched contacts.

Every contact the Research Agent produces a deep-research profile for is
saved here as one JSON file, so a future MCP tool (and a future UI list of
saved contacts) can look up a company's email/phone/social/decision-maker
data to actually send campaigns. Follows the same convention as
`app/tools/campaign_tools.py`'s template store: one file per record under
`app/data/`, read/write via plain `Path`/`json` calls.

Saving is merge-aware: re-researching a contact never drops data a previous
run (or the original input) already established — see `_merge_record`. The
on-disk filename is `{contact_id}__{saved_at timestamp}.json` — the stable
`contact_id` (company+website slug) never changes, but the timestamp suffix
is refreshed on every save (the old file is removed) so the most recently
researched contact is identifiable by filename alone without opening it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

CONTACTS_DIR = Path(__file__).resolve().parent.parent / "data" / "contacts"

_LIST_UNION_FIELDS = (
    "products_services",
    "target_audience",
    "marketing_channels",
    "recent_activity",
    "current_focus",
    "strengths",
    "weaknesses",
    "pain_points",
    "opportunities",
    "competitors",
    "decision_makers",
    "evidence",
    "unknowns",
)
_DICT_MERGE_FIELDS = ("client_profile", "business_overview", "online_presence", "customer_insights")


def _slug(company: str, website: str | None) -> str:
    """Slug a contact into a stable filename.

    Keyed on company + website (falling back to company alone) so
    re-researching the same company overwrites its existing record instead
    of duplicating it, while unrelated companies that happen to share a name
    still land in different files.
    """
    base = re.sub(r"[^a-z0-9]+", "_", (company or "unknown").lower()).strip("_") or "unknown"
    key = (website or company or "").strip().lower()
    suffix = hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]
    return f"{base}__{suffix}"


def _timestamp_suffix() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _find_existing_path(contact_id: str) -> Path | None:
    """Find the current on-disk file for a stable `contact_id`, regardless of
    its timestamp suffix. At most one should exist — `save_contact` always
    removes the previous file when it writes a new one."""
    matches = sorted(CONTACTS_DIR.glob(f"{contact_id}__*.json"))
    return matches[-1] if matches else None


def _union_by_name(old_items: list, new_items: list) -> list:
    """Union two lists of dicts, deduped by a case-insensitive `name` key
    when present, else by equality — used for `key_people`/`decision_makers`."""
    merged = list(old_items or [])
    seen = {
        (item.get("name") or "").strip().lower()
        for item in merged
        if isinstance(item, dict) and item.get("name")
    }
    for item in new_items or []:
        if isinstance(item, dict) and item.get("name"):
            key = item["name"].strip().lower()
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
        elif item not in merged:
            merged.append(item)
    return merged


def _union_evidence(old_evidence: list, new_evidence: list) -> list:
    merged = list(old_evidence or [])
    seen = {(e.get("source_type"), e.get("url")) for e in merged if isinstance(e, dict)}
    for entry in new_evidence or []:
        if not isinstance(entry, dict):
            continue
        key = (entry.get("source_type"), entry.get("url"))
        if key in seen:
            continue
        seen.add(key)
        merged.append(entry)
    return merged


def _merge_deep_research(old: dict, new: dict) -> dict:
    if not old:
        return new
    if not new:
        return old

    merged = dict(new)
    for field in _LIST_UNION_FIELDS:
        if field == "evidence":
            merged[field] = _union_evidence(old.get(field), new.get(field))
        elif field in ("decision_makers",):
            merged[field] = _union_by_name(old.get(field), new.get(field))
        else:
            merged_list = list(old.get(field) or [])
            for value in new.get(field) or []:
                if value not in merged_list:
                    merged_list.append(value)
            merged[field] = merged_list
    for field in _DICT_MERGE_FIELDS:
        old_dict = old.get(field) or {}
        new_dict = new.get(field) or {}
        merged[field] = {**old_dict, **{k: v for k, v in new_dict.items() if v}}
    return merged


def _merge_record(old: dict | None, new: dict) -> dict:
    """Merge a freshly-built record into a previously-saved one so provided
    data (e.g. an input-supplied email/phone) and prior research never get
    silently dropped by a later run that didn't re-find them."""
    if not old:
        return new

    merged = dict(new)
    for field in ("email", "phone", "location"):
        merged[field] = new.get(field) or old.get(field)

    merged["social_links"] = {**(old.get("social_links") or {}), **{
        k: v for k, v in (new.get("social_links") or {}).items() if v
    }}
    merged["key_people"] = _union_by_name(old.get("key_people"), new.get("key_people"))
    merged["decision_makers"] = _union_by_name(old.get("decision_makers"), new.get("decision_makers"))
    merged["deep_research"] = _merge_deep_research(old.get("deep_research") or {}, new.get("deep_research") or {})
    merged["evidence"] = _union_evidence(old.get("evidence"), new.get("evidence"))
    merged["lead_score"] = new.get("lead_score") if new.get("lead_score") is not None else old.get("lead_score")

    merged["metadata"] = {
        **new.get("metadata", {}),
        "first_saved_at": old.get("metadata", {}).get("first_saved_at")
        or old.get("metadata", {}).get("saved_at")
        or new.get("metadata", {}).get("saved_at"),
    }
    return merged


def save_contact(
    contact: dict, deep_research: dict, evidence: list[dict], campaign_request: dict
) -> Path | None:
    """Persist one contact's scraped info + full deep research to disk.

    Merges into any existing record for the same company/website instead of
    overwriting it, so previously-saved or input-provided fields (email,
    phone, decision makers, evidence, ...) survive a run that didn't
    re-discover them. Never raises — a failed write must not abort the
    graph run, matching the rest of the research tooling's fail-gracefully
    philosophy.
    """
    company = contact.get("company", "")
    website = contact.get("website")
    client_profile = deep_research.get("client_profile", {})
    online_presence = deep_research.get("online_presence", {})
    social_links = contact.get("social_links") or {
        key: online_presence.get(key)
        for key in ("facebook", "instagram", "linkedin", "youtube")
        if online_presence.get(key)
    }

    slug = _slug(company, website)
    record = {
        "contact_id": slug,
        "company": company,
        "website": website,
        "email": contact.get("email"),
        "phone": contact.get("phone"),
        "location": contact.get("location") or client_profile.get("location"),
        "social_links": social_links,
        "key_people": contact.get("key_people", []),
        "decision_makers": deep_research.get("decision_makers", []),
        "lead_score": contact.get("lead_score"),
        "deep_research": deep_research,
        "evidence": evidence,
        "metadata": {
            "saved_at": datetime.now(timezone.utc).isoformat(),
            "campaign_goal": campaign_request.get("goal", ""),
            "campaign_query": campaign_request.get("query"),
            "mode": "lead_generation" if "query" in campaign_request else "specific_contacts",
        },
    }

    try:
        CONTACTS_DIR.mkdir(parents=True, exist_ok=True)
        old_path = _find_existing_path(slug)
        existing = json.loads(old_path.read_text(encoding="utf-8")) if old_path else None
        record = _merge_record(existing, record)

        new_path = CONTACTS_DIR / f"{slug}__{_timestamp_suffix()}.json"
        new_path.write_text(json.dumps(record, indent=2, default=str), encoding="utf-8")
        if old_path and old_path != new_path:
            old_path.unlink()
        return new_path
    except OSError as exc:
        logger.warning("Failed to persist contact %r: %s", company, exc)
        return None


def load_contact(company: str, website: str | None = None) -> dict | None:
    """Load a previously persisted contact by company (+ optional website
    for disambiguation). Returns None if not found."""
    return get_contact_by_id(_slug(company, website))


def get_contact_by_id(contact_id: str) -> dict | None:
    """Load a previously persisted contact directly by its stable storage id
    (the slug also exposed as `contact_id` on every saved record) — the id
    never changes, even though the on-disk filename's timestamp suffix does."""
    path = _find_existing_path(contact_id)
    if not path:
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def list_contacts() -> list[dict]:
    """Load every persisted contact record."""
    if not CONTACTS_DIR.exists():
        return []
    return [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(CONTACTS_DIR.glob("*.json"))
    ]


def save_formatted_contact(contact_id: str, formatted: dict) -> Path | None:
    """Persist the DB-sync-ready payload for a contact (see
    `contact_formatter.format_contact_for_sync`) under its own stable file,
    separate from the full research record. Never raises."""
    try:
        sync_ready_dir = CONTACTS_DIR / "sync_ready"
        sync_ready_dir.mkdir(parents=True, exist_ok=True)
        path = sync_ready_dir / f"{contact_id}.json"
        path.write_text(json.dumps(formatted, indent=2, default=str), encoding="utf-8")
        return path
    except OSError as exc:
        logger.warning("Failed to persist sync-ready contact %r: %s", contact_id, exc)
        return None


def update_contact_sync_status(contact_id: str, sync_result: dict) -> None:
    """Record the outcome of a BoomConsole DB sync attempt (incl. any
    returned `concept_id`) onto the contact's existing persisted record, so
    it can later be looked up for group/segment creation. Never raises — a
    failed status write must not abort the graph run."""
    path = _find_existing_path(contact_id)
    if not path:
        return
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        record.setdefault("metadata", {})["db_sync"] = {
            **sync_result,
            "synced_at": datetime.now(timezone.utc).isoformat(),
        }
        path.write_text(json.dumps(record, indent=2, default=str), encoding="utf-8")
    except OSError as exc:
        logger.warning("Failed to record DB sync status for %r: %s", contact_id, exc)
