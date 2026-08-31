from __future__ import annotations

import logging
import os
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Annotated

from fastapi import HTTPException, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt
from langgraph.types import Command
from pydantic import BaseModel

from app.api import automations_store
from app.graph.article_workflow import build_article_workflow
from app.graph.workflow import build_workflow

logger = logging.getLogger(__name__)

CHECKPOINT_DB_PATH = os.getenv(
    "ORCHESTRATOR_CHECKPOINT_DB_PATH",
    str(Path(__file__).resolve().parents[2] / "app" / "data" / "checkpoints.sqlite3"),
)
JWT_SECRET_KEY = os.getenv("ORCHESTRATOR_JWT_SECRET", "default-secret-change-in-production")
JWT_ALGORITHM = "HS256"

Path(CHECKPOINT_DB_PATH).parent.mkdir(parents=True, exist_ok=True)
_checkpoint_conn = sqlite3.connect(CHECKPOINT_DB_PATH, check_same_thread=False)
_checkpointer = None

try:
    from langgraph.checkpoint.sqlite import SqliteSaver

    _checkpointer = SqliteSaver(_checkpoint_conn)
    _checkpointer.setup()
except Exception:  # pragma: no cover
    _checkpointer = None

_graph_app = build_workflow(checkpointer=_checkpointer) if _checkpointer is not None else build_workflow()
_article_graph_app = build_article_workflow(checkpointer=_checkpointer) if _checkpointer is not None else build_article_workflow()

if JWT_SECRET_KEY == "default-secret-change-in-production":
    logger.warning(
        "ORCHESTRATOR_JWT_SECRET is not set — bearer tokens are verified against a "
        "hardcoded default secret. Set it before this service is reachable from anywhere but localhost."
    )

security = HTTPBearer()


def verify_bearer_token(credentials: Annotated[HTTPAuthorizationCredentials, Security(security)]) -> None:
    """Verify Bearer token from Authorization header."""
    try:
        jwt.decode(credentials.credentials, JWT_SECRET_KEY, algorithms=[JWT_ALGORITHM])
    except JWTError:
        raise HTTPException(status_code=401, detail="Invalid or expired Bearer token")


class StartAutomationRequest(BaseModel):
    source: str | None = None
    contact_ids: list[str] | None = None
    query: str | None = None
    number_of_contacts: int | None = None
    top_contacts: int | None = None
    goal: str | None = None
    deliverables: list[str] | None = None
    campaign_request: dict | None = None


class DecisionRequest(BaseModel):
    step: str
    action: str
    value: dict = {}


def _build_campaign_request(body: StartAutomationRequest) -> dict:
    if body.campaign_request:
        request = dict(body.campaign_request)
        if body.deliverables:
            request["deliverables"] = body.deliverables
        return request
    if body.source == "existing_contacts" or body.contact_ids:
        if not body.contact_ids:
            raise HTTPException(status_code=400, detail="contact_ids is required for source=existing_contacts")
        request: dict = {"contacts": [{"contact_id": cid} for cid in body.contact_ids]}
    elif body.source == "research" or body.query:
        if not body.query:
            raise HTTPException(status_code=400, detail="query is required for source=research")
        request = {"query": body.query, "number_of_contacts": body.number_of_contacts or 3}
        if body.top_contacts:
            request["choose_top_contacts_number"] = body.top_contacts
    else:
        raise HTTPException(
            status_code=400,
            detail="Provide either contact_ids (existing contacts) or query (new research)",
        )
    if body.goal:
        request["goal"] = body.goal
    if body.deliverables:
        request["deliverables"] = body.deliverables
    return request


def _config_for(automation_id: str) -> dict:
    return {"configurable": {"thread_id": automation_id}}


def _run_in_background(automation_id: str, resume_input, graph_app=None) -> None:
    graph_app = graph_app or _graph_app

    def _worker() -> None:
        automations_store.set_status(automation_id, automations_store.RUNNING)
        try:
            result = graph_app.invoke(resume_input, config=_config_for(automation_id))
            if "__interrupt__" in result:
                automations_store.set_status(automation_id, automations_store.WAITING_FOR_USER)
            elif result.get("approval_status") == "cancelled" or result.get("credits_cancelled"):
                automations_store.set_status(automation_id, automations_store.CANCELLED)
            else:
                automations_store.set_status(automation_id, automations_store.COMPLETED)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Automation %s failed", automation_id)
            automations_store.set_status(automation_id, automations_store.FAILED, error=str(exc))

    threading.Thread(target=_worker, daemon=True).start()


def _current_interrupt_payload(automation_id: str, graph_app=None) -> dict | None:
    graph_app = graph_app or _graph_app
    snapshot = graph_app.get_state(_config_for(automation_id))
    if snapshot.interrupts:
        return snapshot.interrupts[0].value
    return None


def _step_and_data(payload: dict) -> tuple[str, dict]:
    if "decision_options" in payload and "headline" in payload:
        return "article_review", {
            "headline": payload.get("headline"),
            "body": payload.get("body"),
            "sources": payload.get("sources"),
        }
    if "drafts" in payload and "decision_options" in payload:
        return "article_email_review", {"drafts": payload.get("drafts")}
    if "credits_exhausted" in payload:
        return "credits_exhausted", {
            "node": payload.get("node"),
            "provider": payload.get("provider"),
            "message": payload.get("message"),
            "options": payload.get("options"),
        }
    if "recommended_campaign_type" in payload:
        recommended = payload.get("recommended_campaign_type") or {}
        alternatives = [
            t for t in (payload.get("available_campaign_types") or []) if t.get("id") != recommended.get("id")
        ]
        return "campaign_review", {
            "recommended_campaign": recommended or None,
            "alternatives": alternatives,
        }
    if "ai_subject" in payload:
        return "email_review", {
            "progress": payload.get("progress"),
            "member_companies": payload.get("member_companies"),
            "ai_subject": payload.get("ai_subject"),
            "ai_content": payload.get("ai_body"),
        }
    if "subject" in payload:
        return "schedule_review", {
            "progress": payload.get("progress"),
            "group_name": payload.get("group_name"),
            "member_companies": payload.get("member_companies"),
            "final_subject": payload.get("subject"),
            "final_content": payload.get("body"),
            "suggested_time": None,
            "audience_group_concept_id": payload.get("audience_group_concept_id"),
            "available_groups": payload.get("available_groups"),
        }
    recommended_product = payload.get("selected_product") or {}
    alternatives = [
        p for p in (payload.get("product_options") or []) if p.get("product_id") != recommended_product.get("product_id")
    ]
    return "product_review", {
        "progress": payload.get("progress"),
        "group_members": payload.get("group_members"),
        "recommended_product": payload.get("selected_product"),
        "alternatives": alternatives,
        "product_selection_required": payload.get("product_selection_required"),
        "strategy": payload.get("strategy"),
        "campaign_plan": payload.get("campaign_plan"),
        "campaign_plan_report": payload.get("campaign_plan_report"),
        "available_groups": payload.get("available_groups"),
    }


def _translate_decision(step: str, action: str, value: dict, current_payload: dict) -> dict:
    if step == "article_review":
        if action in ("approve", "select"):
            return {"approval_status": "approved"}
        if action in ("cancel", "reject"):
            return {"approval_status": "cancelled"}
        if action in ("edit", "feedback", "revise"):
            return {"approval_status": "edit", "feedback": value.get("feedback", "")}
        raise HTTPException(status_code=400, detail=f"Unsupported action {action!r} for step article_review")

    if step == "article_email_review":
        if action in ("skip", "reject", "cancel"):
            return {"email_decision": "skip"}
        if action in ("approve", "select"):
            return {"email_decision": "approved"}
        raise HTTPException(
            status_code=400, detail=f"Unsupported action {action!r} for step article_email_review"
        )

    if step == "credits_exhausted":
        lowered_action = (action or "").strip().lower()
        if lowered_action in ("cancel", "cancelled", "canceled", "stop", "end"):
            return {"credits_decision": "cancel"}
        if lowered_action in ("continue", "continue_offline", "offline", "skip"):
            return {"credits_decision": "continue_offline"}
        return {"credits_decision": "retry"}

    if step == "product_review":
        if action in ("approve", "select", "edit_strategy"):
            resume: dict = {"approval_status": "approved"}
            product_id = (value or {}).get("product_id")
            if product_id:
                resume["selected_product_id"] = product_id
            if value.get("feedback"):
                resume["feedback"] = value["feedback"]
            if value.get("start_at"):
                resume["start_at"] = value["start_at"]
            if value.get("audience_group_concept_id"):
                resume["audience_group_concept_id"] = value["audience_group_concept_id"]
            if action == "edit_strategy":
                strategy_overrides = {}
                if "value_proposition" in value:
                    strategy_overrides["value_proposition"] = value["value_proposition"]
                if strategy_overrides:
                    resume["strategy_overrides"] = strategy_overrides
                campaign_plan_overrides = {}
                if "next_steps" in value:
                    campaign_plan_overrides["next_steps"] = value["next_steps"]
                if campaign_plan_overrides:
                    resume["campaign_plan_overrides"] = campaign_plan_overrides
            return resume
        if action in ("feedback", "edit"):
            return {"approval_status": "edit", "feedback": value.get("feedback", "")}
        if action in ("reject", "cancel"):
            return {"approval_status": "cancelled", "feedback": value.get("feedback", "")}
        if action == "reanalyze":
            return {"approval_status": "reanalyze", "notes": value.get("notes", "")}
        raise HTTPException(status_code=400, detail=f"Unsupported action {action!r} for step product_review")

    if step == "campaign_review":
        resume = {"campaign_type_decision": "approved"}
        if value.get("campaign_type_id"):
            resume["campaign_type_id"] = value["campaign_type_id"]
        return resume

    if step == "email_review":
        if action == "update":
            return {
                "email_decision": "update",
                "subject": value.get("subject", ""),
                "content": value.get("content", ""),
            }
        if action in ("skip", "reject"):
            return {"email_decision": "skip"}
        return {"email_decision": "approved"}

    if step == "schedule_review":
        resume = {"schedule_decision": "approved"}
        if value.get("scheduled_at"):
            resume["schedule_time"] = value["scheduled_at"]
        if value.get("audience_group_concept_id"):
            resume["audience_group_concept_id"] = value["audience_group_concept_id"]
        return resume

    raise HTTPException(status_code=400, detail=f"Unknown step {step!r}")


def _status_response(automation_id: str, graph_app=None) -> dict:
    graph_app = graph_app or _graph_app
    record = automations_store.get(automation_id)
    if record is None:
        raise HTTPException(status_code=404, detail="automation not found")

    status = record["status"]
    response = {
        "automation_id": automation_id,
        "status": status,
        "created_at": record["created_at"],
        "updated_at": record["updated_at"],
        "error": record["error"],
    }

    if status == automations_store.WAITING_FOR_USER:
        payload = _current_interrupt_payload(automation_id, graph_app)
        if payload is not None:
            step, data = _step_and_data(payload)
            response["current_step"] = step
            response["data"] = data
            return response

    if status == automations_store.COMPLETED:
        values = graph_app.get_state(_config_for(automation_id)).values
        response["current_step"] = "completed"
        response["data"] = {
            "campaign_run_summary": values.get("campaign_run_summary"),
            "article_headline": values.get("article_headline"),
            "article_body": values.get("article_body"),
            "published_article_url": values.get("published_article_url"),
        }
        return response

    if status == automations_store.CREATED:
        response["current_step"] = "research"
    elif status == automations_store.RUNNING:
        response["current_step"] = "processing"
    elif status == automations_store.FAILED:
        response["current_step"] = "failed"
    elif status == automations_store.CANCELLED:
        response["current_step"] = "cancelled"
    response["data"] = {}
    return response


def _build_article_request(body: StartAutomationRequest) -> dict:
    request = _build_campaign_request(body)
    deliverables = list(request.get("deliverables") or [])
    if "article" not in deliverables:
        deliverables.append("article")
    request["deliverables"] = deliverables
    return request


__all__ = [
    "CHECKPOINT_DB_PATH",
    "JWT_SECRET_KEY",
    "JWT_ALGORITHM",
    "StartAutomationRequest",
    "DecisionRequest",
    "verify_bearer_token",
    "_build_campaign_request",
    "_build_article_request",
    "_config_for",
    "_run_in_background",
    "_current_interrupt_payload",
    "_step_and_data",
    "_translate_decision",
    "_status_response",
    "_graph_app",
    "_article_graph_app",
]
