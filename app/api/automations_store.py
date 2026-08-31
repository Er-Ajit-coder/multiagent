"""Durable metadata for each AI automation run — everything LangGraph's own
checkpointer (graph state, per-node values) doesn't track: the business-level
status/step vocabulary the API exposes, the original request, and whether a
run is currently executing in a background thread, failed, or was cancelled.

One row per `automation_id` (== the LangGraph `thread_id`, kept identical so
there's a single id to reason about end-to-end). Plain sqlite3 (no ORM) in
its own table, in the same on-disk database file the checkpointer uses by
default — see `ORCHESTRATOR_DB_PATH` in app/config.py-style env resolution
below. A single module-level connection guarded by a lock, since both the
request-handling thread and each automation's background worker thread touch
it concurrently.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = os.getenv("ORCHESTRATOR_DB_PATH", str(Path(__file__).resolve().parents[2] / "app" / "data" / "orchestrator.sqlite3"))

# Business-level statuses the API exposes — see AI_Automation_Freeschema_Integration.md.
CREATED = "CREATED"
RUNNING = "RUNNING"
WAITING_FOR_USER = "WAITING_FOR_USER"
COMPLETED = "COMPLETED"
FAILED = "FAILED"
CANCELLED = "CANCELLED"

_lock = threading.Lock()
_conn: sqlite3.Connection | None = None


def _connection() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        _conn.execute(
            """
            CREATE TABLE IF NOT EXISTS automations (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                campaign_request TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        _conn.commit()
    return _conn


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def create(automation_id: str, campaign_request: dict) -> None:
    with _lock:
        conn = _connection()
        now = _now()
        conn.execute(
            "INSERT INTO automations (id, status, campaign_request, error, created_at, updated_at) "
            "VALUES (?, ?, ?, NULL, ?, ?)",
            (automation_id, CREATED, json.dumps(campaign_request), now, now),
        )
        conn.commit()


def set_status(automation_id: str, status: str, error: str | None = None) -> None:
    with _lock:
        conn = _connection()
        conn.execute(
            "UPDATE automations SET status = ?, error = ?, updated_at = ? WHERE id = ?",
            (status, error, _now(), automation_id),
        )
        conn.commit()


def get(automation_id: str) -> dict | None:
    with _lock:
        conn = _connection()
        row = conn.execute(
            "SELECT id, status, campaign_request, error, created_at, updated_at FROM automations WHERE id = ?",
            (automation_id,),
        ).fetchone()
    if row is None:
        return None
    return {
        "id": row[0],
        "status": row[1],
        "campaign_request": json.loads(row[2]) if row[2] else None,
        "error": row[3],
        "created_at": row[4],
        "updated_at": row[5],
    }
