"""Persistence for synced contact-groups — the group-level counterpart to
`app/tools/contact_store.py`. One JSON file per group under
`app/data/groups/`, so a future MCP tool can look up a group's BoomConsole
`concept_id` without re-syncing it.

Unlike contacts, a group is synced exactly once (when its plan is approved —
the graph never revisits an already-approved group), so there's no
merge-on-resave logic here, just a plain write.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

GROUPS_DIR = Path(__file__).resolve().parent.parent / "data" / "groups"


def _slug(label: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (label or "unknown").lower()).strip("_") or "unknown"


def save_group(record: dict) -> Path | None:
    """Persist one synced group's record to disk. Never raises — a failed
    write must not abort the graph run."""
    label = record.get("label") or "unknown"
    try:
        GROUPS_DIR.mkdir(parents=True, exist_ok=True)
        path = GROUPS_DIR / f"{_slug(label)}.json"
        record = {**record, "saved_at": datetime.now(timezone.utc).isoformat()}
        path.write_text(json.dumps(record, indent=2, default=str), encoding="utf-8")
        return path
    except OSError as exc:
        logger.warning("Failed to persist group %r: %s", label, exc)
        return None


def list_groups() -> list[dict]:
    """Load every persisted group record."""
    if not GROUPS_DIR.exists():
        return []
    return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(GROUPS_DIR.glob("*.json"))]
