"""Tracks which (email, campaign subject) pairs have already had a
successful send, so re-running the same campaign (e.g. after a crash, or
launching the same "regular" campaign again) doesn't email the same contact
a second time for the same content.

Deliberately kept in its own module with its own file
(`data/sent_campaigns.json`), separate from `contact_store`/`group_store`.
The dedup check in `communication_agent.py` is a single, clearly-marked
call site — comment that one call out to go back to sending unconditionally
to everyone, with no other code changes needed.
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

SENT_LOG_PATH = Path("data/sent_campaigns.json")

_LOCK_PATH = SENT_LOG_PATH.parent / "sent_campaigns.json.lock"
_LOCK_TIMEOUT_SECONDS = 10
_LOCK_STALE_SECONDS = 30


class _FileLock:
    """Minimal cross-platform exclusive lock (stdlib only) so concurrent
    `record_sent` calls can't read-modify-write over each other and lose a
    record. Uses an O_CREAT|O_EXCL sentinel file rather than flock/msvcrt
    since those aren't both available on Windows and POSIX."""

    def __init__(self, path: Path, timeout: float = _LOCK_TIMEOUT_SECONDS) -> None:
        self._path = path
        self._timeout = timeout
        self._fd: int | None = None

    def __enter__(self) -> "_FileLock":
        self._path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.time() + self._timeout
        while True:
            try:
                self._fd = os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                return self
            except FileExistsError:
                try:
                    if time.time() - self._path.stat().st_mtime > _LOCK_STALE_SECONDS:
                        self._path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                if time.time() >= deadline:
                    raise TimeoutError(f"Timed out waiting for lock: {self._path}")
                time.sleep(0.05)

    def __exit__(self, *exc_info: object) -> None:
        if self._fd is not None:
            os.close(self._fd)
        try:
            self._path.unlink(missing_ok=True)
        except OSError:
            pass


def _normalize(email: str, campaign_name: str) -> tuple[str, str]:
    return (email or "").strip().lower(), (campaign_name or "").strip().lower()


def _load() -> list[dict]:
    if not SENT_LOG_PATH.exists():
        return []
    try:
        return json.loads(SENT_LOG_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("sent_campaigns.json is unreadable/corrupt (%s) - treating as empty", exc)
        return []


def _save(records: list[dict]) -> None:
    SENT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    SENT_LOG_PATH.write_text(json.dumps(records, indent=2), encoding="utf-8")


def was_already_sent(email: str, campaign_name: str) -> bool:
    """True if this (email, campaign_name) pair has a prior successful-send record."""
    key_email, key_campaign = _normalize(email, campaign_name)
    if not key_email:
        return False
    return any(
        r.get("email") == key_email and r.get("campaign_name") == key_campaign for r in _load()
    )


def was_ever_sent(email: str) -> bool:
    """True if this email has any prior successful-send record, regardless of
    which campaign - used for the group/audience-sync dedup check, where a
    contact should never be re-added to a BoomConsole audience once they've
    received anything from any campaign."""
    key_email, _ = _normalize(email, "")
    if not key_email:
        return False
    return any(r.get("email") == key_email for r in _load())


def record_sent(email: str, campaign_name: str) -> None:
    """Append a new success record. Call only after a confirmed successful
    send/schedule - never before, so a failed send stays retryable."""
    key_email, key_campaign = _normalize(email, campaign_name)
    if not key_email:
        return
    with _FileLock(_LOCK_PATH):
        records = _load()
        records.append(
            {
                "email": key_email,
                "campaign_name": key_campaign,
                "sent_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        _save(records)
