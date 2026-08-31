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
    verify_bearer_token,
)

router = APIRouter(prefix="/api/ai", tags=["campaign"])


@router.post("/automations", dependencies=[Depends(verify_bearer_token)])
def create_automation(body: StartAutomationRequest) -> dict:
    campaign_request = _build_campaign_request(body)
    automation_id = f"auto_{__import__('uuid').uuid4().hex[:12]}"
    automations_store.create(automation_id, campaign_request)
    _run_in_background(automation_id, {"campaign_request": campaign_request})
    return {"automation_id": automation_id, "status": automations_store.RUNNING}


@router.get("/automations/{automation_id}", dependencies=[Depends(verify_bearer_token)])
def get_automation(automation_id: str) -> dict:
    return _status_response(automation_id)


@router.post("/automations/{automation_id}/decision", dependencies=[Depends(verify_bearer_token)])
def submit_decision(automation_id: str, body: DecisionRequest) -> dict:
    record = automations_store.get(automation_id)
    if record is None:
        raise HTTPException(status_code=404, detail="automation not found")
    if record["status"] == automations_store.CANCELLED:
        raise HTTPException(status_code=409, detail="automation was cancelled")
    if record["status"] != automations_store.WAITING_FOR_USER:
        raise HTTPException(
            status_code=409,
            detail=f"automation is not waiting for a decision (status={record['status']})",
        )

    current_payload = _current_interrupt_payload(automation_id) or {}
    resume_payload = _translate_decision(body.step, body.action, body.value, current_payload)
    _run_in_background(automation_id, Command(resume=resume_payload))
    return {"automation_id": automation_id, "status": automations_store.RUNNING}


@router.post("/automations/{automation_id}/cancel", dependencies=[Depends(verify_bearer_token)])
def cancel_automation(automation_id: str) -> dict:
    record = automations_store.get(automation_id)
    if record is None:
        raise HTTPException(status_code=404, detail="automation not found")
    if record["status"] in (automations_store.COMPLETED, automations_store.FAILED, automations_store.CANCELLED):
        raise HTTPException(status_code=409, detail=f"cannot cancel a {record['status']} automation")
    automations_store.set_status(automation_id, automations_store.CANCELLED)
    return {"automation_id": automation_id, "status": automations_store.CANCELLED}


@router.post("/automations/{automation_id}/retry", dependencies=[Depends(verify_bearer_token)])
def retry_automation(automation_id: str) -> dict:
    record = automations_store.get(automation_id)
    if record is None:
        raise HTTPException(status_code=404, detail="automation not found")
    if record["status"] != automations_store.FAILED:
        raise HTTPException(status_code=409, detail=f"can only retry a FAILED automation (status={record['status']})")
    _run_in_background(automation_id, None)
    return {"automation_id": automation_id, "status": automations_store.RUNNING}


__all__ = [
    "router",
    "create_automation",
    "get_automation",
    "submit_decision",
    "cancel_automation",
    "retry_automation",
]
