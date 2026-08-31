from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from langgraph.types import Command

from app.api import automations_store
from app.api.common import (
    DecisionRequest,
    StartAutomationRequest,
    _build_campaign_request,
    _current_interrupt_payload,
    _run_in_background,
    _status_response,
    _translate_decision,
    _article_graph_app,
    verify_bearer_token,
)

router = APIRouter(prefix="/api/ai", tags=["article"])


def _build_article_request(body: StartAutomationRequest) -> dict:
    request = _build_campaign_request(body)
    deliverables = list(request.get("deliverables") or [])
    if "article" not in deliverables:
        deliverables.append("article")
    request["deliverables"] = deliverables
    return request


@router.post("/articles", dependencies=[Depends(verify_bearer_token)])
def create_article(body: StartAutomationRequest) -> dict:
    article_request = _build_article_request(body)
    automation_id = f"article_{__import__('uuid').uuid4().hex[:12]}"
    automations_store.create(automation_id, article_request)
    _run_in_background(automation_id, {"campaign_request": article_request}, _article_graph_app)
    return {"automation_id": automation_id, "status": automations_store.RUNNING}


@router.get("/articles/{automation_id}", dependencies=[Depends(verify_bearer_token)])
def get_article(automation_id: str) -> dict:
    return _status_response(automation_id, _article_graph_app)


@router.post("/articles/{automation_id}/decision", dependencies=[Depends(verify_bearer_token)])
def submit_article_decision(automation_id: str, body: DecisionRequest) -> dict:
    record = automations_store.get(automation_id)
    if record is None:
        raise HTTPException(status_code=404, detail="article not found")
    if record["status"] == automations_store.CANCELLED:
        raise HTTPException(status_code=409, detail="article was cancelled")
    if record["status"] != automations_store.WAITING_FOR_USER:
        raise HTTPException(
            status_code=409,
            detail=f"article is not waiting for a decision (status={record['status']})",
        )

    current_payload = _current_interrupt_payload(automation_id, _article_graph_app) or {}
    resume_payload = _translate_decision(body.step, body.action, body.value, current_payload)
    _run_in_background(automation_id, Command(resume=resume_payload), _article_graph_app)
    return {"automation_id": automation_id, "status": automations_store.RUNNING}


@router.post("/articles/{automation_id}/cancel", dependencies=[Depends(verify_bearer_token)])
def cancel_article(automation_id: str) -> dict:
    record = automations_store.get(automation_id)
    if record is None:
        raise HTTPException(status_code=404, detail="article not found")
    if record["status"] in (automations_store.COMPLETED, automations_store.FAILED, automations_store.CANCELLED):
        raise HTTPException(status_code=409, detail=f"cannot cancel a {record['status']} article")
    automations_store.set_status(automation_id, automations_store.CANCELLED)
    return {"automation_id": automation_id, "status": automations_store.CANCELLED}


@router.post("/articles/{automation_id}/retry", dependencies=[Depends(verify_bearer_token)])
def retry_article(automation_id: str) -> dict:
    record = automations_store.get(automation_id)
    if record is None:
        raise HTTPException(status_code=404, detail="article not found")
    if record["status"] != automations_store.FAILED:
        raise HTTPException(status_code=409, detail=f"can only retry a FAILED article (status={record['status']})")
    _run_in_background(automation_id, None, _article_graph_app)
    return {"automation_id": automation_id, "status": automations_store.RUNNING}


__all__ = [
    "router",
    "create_article",
    "get_article",
    "submit_article_decision",
    "cancel_article",
    "retry_article",
]
