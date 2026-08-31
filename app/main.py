"""Demo entry point: prompts for the campaign/client details, runs the graph
up to the human-approval interrupt, then interactively prompts for a
decision (approve / edit / reanalyze) and resumes the graph accordingly,
looping until approved."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

from langgraph.types import Command

from app.graph.workflow import build_workflow


def interrupt_payload(state: dict) -> dict:
    payload = state.get("__interrupt__")
    if isinstance(payload, (list, tuple)) and payload:
        value = getattr(payload[0], "value", None)
        if isinstance(value, dict):
            return value
    return {}


def _print_interrupt(state: dict) -> None:
    print("\n=== Paused for human approval ===")
    interrupt_payload = state.get("__interrupt__")
    report = None
    if isinstance(interrupt_payload, (list, tuple)) and interrupt_payload:
        value = getattr(interrupt_payload[0], "value", None)
        if isinstance(value, dict):
            report = value.get("campaign_plan_report")
    if report:
        print("\n--- Campaign plan report ---")
        print(report)
    print(json.dumps(interrupt_payload or "no interrupt payload", default=str, indent=2))


def _print_research_report(state: dict) -> None:
    print("\n=== Research report ===")
    report = state.get("research_report")
    if report:
        print(report)
    print("\n--- ranked_contacts ---")
    print(json.dumps(state.get("ranked_contacts"), default=str, indent=2))


def _prompt_contact_entry() -> dict:
    raw = input(
        "  Company name (or 'id:<contact_id>' to re-research a saved contact): "
    ).strip()
    if raw.lower().startswith("id:"):
        return {"contact_id": raw[3:].strip()}

    entry = {"company_name": raw}
    website = input("  Website (optional): ").strip()
    if website:
        entry["website"] = website
    email = input("  Email (optional, keep if already known): ").strip()
    if email:
        entry["email"] = email
    phone = input("  Phone (optional, keep if already known): ").strip()
    if phone:
        entry["phone"] = phone
    return entry


def _prompt_campaign_request() -> dict:
    print("=== New campaign ===")
    mode = input(
        "Search for leads or target specific companies? (search/specific) [search]: "
    ).strip().lower()
    goal = input(
        "Goal override (optional — leave blank to auto-derive from product knowledge): "
    ).strip()

    if mode in ("specific", "company"):
        contacts = []
        print("Enter one or more companies (blank company name to stop):")
        while True:
            entry = _prompt_contact_entry()
            if not entry.get("company_name") and not entry.get("contact_id"):
                break
            contacts.append(entry)
        request: dict = {"contacts": contacts}
        if goal:
            request["goal"] = goal
        return request

    query = ""
    while not query:
        query = input("Search query (e.g. 'jewelry stores in Kathmandu'): ").strip()
    requested_raw = input("Number of contacts to select [3]: ").strip()
    try:
        number_of_contacts = int(requested_raw) if requested_raw else 3
    except ValueError:
        number_of_contacts = 3
    request = {"query": query, "number_of_contacts": number_of_contacts}
    if goal:
        request["goal"] = goal
    return request


def _interrupt_step(payload: dict) -> str:
    """Identify which of the four wait points a resumed interrupt payload
    belongs to, by its distinctive keys (no shared "step" field exists on
    the raw LangGraph interrupt payload itself — see app/graph/workflow.py)."""
    if "credits_exhausted" in payload:
        return "credits_exhausted"
    if "recommended_campaign_type" in payload:
        return "campaign_type_review"
    if "ai_subject" in payload:
        return "email_review"
    if "subject" in payload:
        return "schedule_review"
    return "approval"


def _prompt_decision(state: dict) -> dict:
    payload = interrupt_payload(state)
    step = _interrupt_step(payload)

    if step == "credits_exhausted":
        print(f"\n!!! {payload.get('message')}")
        print("\n[Retry] [Continue Offline] [Cancel]")
        raw = input("Topped up? (retry/continue/cancel) [retry]: ").strip().lower()
        if raw in ("cancel", "cancelled", "canceled", "stop", "end"):
            return {"credits_decision": "cancel"}
        if raw in ("continue", "continue_offline", "offline", "skip"):
            return {"credits_decision": "continue_offline"}
        return {"credits_decision": "retry"}

    if step == "campaign_type_review":
        recommended = payload.get("recommended_campaign_type") or {}
        print(f"\nRecommended campaign type: {recommended.get('name', '(none configured)')}")
        raw = input("Decision — approve, or paste a different campaign_type_id: ").strip()
        if raw and raw.lower() not in ("approve", "approved", "yes", "ok", ""):
            return {"campaign_type_decision": "approved", "campaign_type_id": raw}
        return {"campaign_type_decision": "approved"}

    if step == "email_review":
        raw = input("\nDecision — approve / update / skip: ").strip().lower()
        if raw == "skip":
            return {"email_decision": "skip"}
        if raw == "update":
            subject = input("  New subject: ")
            content = input("  New body: ")
            return {"email_decision": "update", "subject": subject, "content": content}
        return {"email_decision": "approved"}

    if step == "schedule_review":
        schedule_choice = input(
            "Start campaign now, or schedule for later? (now/schedule) [now]: "
        ).strip().lower()
        if schedule_choice == "schedule":
            date_str = input("  Start date (YYYY-MM-DD): ").strip()
            time_str = input("  Start time (HH:MM, 24h, your local time): ").strip()
            try:
                local_dt = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")
                schedule_time = local_dt.astimezone(timezone.utc).isoformat()
                return {"schedule_decision": "approved", "schedule_time": schedule_time}
            except ValueError:
                print("  Couldn't parse that date/time — starting immediately instead.")
        return {"schedule_decision": "approved"}

    # step == "approval"
    raw = input("\nDecision — approve / edit / reanalyze: ")
    choice = raw.strip().lower()
    if choice in ("edit", "revise", "change"):
        feedback = input("What would you like to change? ")
        return {"approval_status": "edit", "feedback": feedback}
    if choice in ("reanalyze", "re-analyze", "reanalyse"):
        notes = input("Notes to steer the re-research? ")
        return {"approval_status": "reanalyze", "notes": notes}
    return {"approval_status": "approved", "feedback": ""}


def _run_until_pause(app, config, input_or_command, last_research_result):
    """Stream the graph node-by-node so the research report can be printed
    the moment it's ready, instead of waiting for Planner/Approval to also
    finish (which `app.invoke()` would require)."""
    state: dict = {}
    for chunk in app.stream(input_or_command, config=config, stream_mode="values"):
        state = chunk
        research_result = chunk.get("research_result")
        if research_result and research_result != last_research_result:
            _print_research_report(chunk)
            last_research_result = research_result
    return state, last_research_result


def main() -> None:
    app = build_workflow()
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    campaign_request = _prompt_campaign_request()

    state, last_research_result = _run_until_pause(
        app, config, {"campaign_request": campaign_request}, None
    )

    while "__interrupt__" in state:
        _print_interrupt(state)
        decision = _prompt_decision(state)
        state, last_research_result = _run_until_pause(
            app, config, Command(resume=decision), last_research_result
        )

    print("\n=== Final state ===")
    print(json.dumps(state, default=str, indent=2))


if __name__ == "__main__":
    main()
