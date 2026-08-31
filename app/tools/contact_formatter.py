"""Transforms a saved `contact_store.py` record into the sync-ready payload
consumed by `app/tools/db_sync.py` to push a contact into BoomConsole.

Mirrors the shape produced by Medium_extractor's `GoogleMapsPlace.to_dict()`
(list-typed phone/emails/addresses/social_links) so the two projects sync
contacts into BoomConsole with the same field conventions.
"""

from __future__ import annotations


def format_contact_for_sync(record: dict) -> dict:
    """Build the sync-ready payload for one researched contact.

    `record` is a full record as returned by `contact_store.get_contact_by_id`
    / `load_contact` (i.e. what `save_contact` persists) — this never mutates
    or drops fields from it, it only reshapes/flattens for the sync target.
    """
    deep_research = record.get("deep_research") or {}
    client_profile = deep_research.get("client_profile") or {}
    metadata = record.get("metadata") or {}

    return {
        "contact_id": record.get("contact_id"),
        "name": record.get("company") or "",
        "type": "contact",
        "website": record.get("website") or "",
        "emails": [record["email"]] if record.get("email") else [],
        "phone": [record["phone"]] if record.get("phone") else [],
        "addresses": [record["location"]] if record.get("location") else [],
        "social_links": [
            {"name": name, "url": url}
            for name, url in (record.get("social_links") or {}).items()
            if url
        ],
        "key_people": record.get("key_people") or [],
        "decision_makers": record.get("decision_makers") or [],
        "lead_score": record.get("lead_score"),
        "industry": client_profile.get("industry"),
        "source": "research_agent",
        "campaign_mode": metadata.get("mode"),
        "campaign_query": metadata.get("campaign_query"),
    }
