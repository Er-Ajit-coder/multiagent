"""FastAPI wrapper exposing the LangGraph orchestrator as a small, stable
"AI automation" API — see AI_Automation_Freeschema_Integration.md for the
target design this implements.

Endpoints (all under /api/ai):
    POST   /automations                  start a run, returns immediately
    GET    /automations/{id}             poll current status/step/data
    POST   /automations/{id}/decision    submit a human decision, resumes the graph
    POST   /automations/{id}/cancel      mark a run cancelled (best-effort, see note below)
    POST   /automations/{id}/retry       re-invoke the graph from its last checkpoint

Design notes:
- Every run executes in a background thread (`_run_in_background`) so the
  HTTP request never blocks on research/LLM calls — `POST /automations` and
  `POST .../decision` both return immediately with `status: RUNNING`; the
  client polls `GET /automations/{id}` until `WAITING_FOR_USER` or a
  terminal status.
- `automation_id` == the LangGraph `thread_id`, so the SQLite checkpointer
  (`build_workflow(checkpointer=...)`) and the business-level metadata table
  (`automations_store`) are always keyed the same way.
- The raw LangGraph interrupt payloads (see app/graph/workflow.py) are
  translated to/from the doc's generic `{status, current_step, data}` /
  `{step, action, value}` shapes in `_step_and_data`/`_translate_decision` —
  the browser-facing API never needs to know LangGraph node names.
- Cancel is best-effort: LangGraph's synchronous `invoke()` can't be
  preempted mid-node, so a cancel only takes effect at the next pause/resume
  boundary (the metadata flag is checked before starting a new background
  run) — documented rather than pretended away.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.article_routes import router as article_router
from app.api.campaign_routes import router as campaign_router
from app.api.common import (
    DecisionRequest,
    StartAutomationRequest,
    _build_campaign_request,
    _step_and_data,
    _translate_decision,
    _build_article_request,
)

logger = logging.getLogger(__name__)

CHECKPOINT_DB_PATH = os.getenv(
    "ORCHESTRATOR_CHECKPOINT_DB_PATH",
    str(Path(__file__).resolve().parents[2] / "app" / "data" / "checkpoints.sqlite3"),
)
JWT_SECRET_KEY = os.getenv("ORCHESTRATOR_JWT_SECRET", "default-secret-change-in-production")
JWT_ALGORITHM = "HS256"

app = FastAPI(title="AI Orchestrator API")


# The marketing UI (a browser page on its own origin, e.g.
# https://marketing.freeschema.com) calls this API directly via fetch/XHR —
# without CORS headers the browser blocks the response before JS ever sees
# it, regardless of the API itself working fine. Comma-separated so the same
# .env var covers a local dev frontend origin alongside the production one;
# defaults to just the production UI origin if unset.
_ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv("ORCHESTRATOR_ALLOWED_ORIGINS", "https://marketing.freeschema.com").split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "Authorization"],
)

app.include_router(campaign_router)
app.include_router(article_router)
