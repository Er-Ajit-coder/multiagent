"""Communication Agent: the delivery layer — HOW a message actually reaches
a prospect. It never decides sales strategy, product, or wording (that's
Planner/Campaign for outbound, Reply Agent for inbound replies) — it only
executes what those agents already decided, via the external Communication
MCP server when configured, falling back to direct SMTP for email otherwise.

Runs once, after Campaign Agent has finished for every approved contact.
`communication_agent` (the "communication" graph node) does two independent,
additive things — neither ever raises or blocks the other:

1. Per-contact dispatch: sends/schedules every `pending_dispatch` step in
   each contact's `campaign_assets.sequence` that's due, with bounded retry.
2. Group MCP campaign launch: the Campaign Agent already created one real
   MCP campaign per contact-group (targeting that group's BoomConsole
   audience) and stamped its id onto every member's plan as
   `mcp_campaign_id` — this just calls `launch_campaign` once per unique id,
   then builds `campaign_run_summary` — one human-readable success/failure
   line per group (create+launch outcome combined) for quick review.

Incoming reply intake — polling the MCP server for new prospect replies,
handing each to the Reply Agent, and auto-sending or escalating per its
decision — runs immediately afterward as its own graph node, `reply_node`
(the "reply" node), via `process_incoming_replies(state)`. That function is
also exported as a plain, directly callable entry point (not just a graph
node) for a future poller/webhook/FastAPI endpoint to call on its own
schedule, since this graph is request/response and has no notion of time
passing between runs.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from app.agents.reply_agent import reply_agent
from app.config import COMMUNICATION_SEND_MAX_RETRIES, get_mcp_config, get_sender_details
from app.graph.state import SalesState
from app.tools import sent_tracker
from app.tools.campaign_tools import schedule_email, send_email
from app.tools.mcp_client import MCPClient

logger = logging.getLogger(__name__)


def _build_mcp_client(mcp_config: dict) -> MCPClient | None:
    """Construct + initialize an `MCPClient`, or return `None` if MCP isn't
    configured or the handshake fails. `initialize()` isn't optional here:
    per its own docstring, this server 400s every subsequent `tools/call`
    with an empty body until the `notifications/initialized` notice it sends
    has gone out — skipping it (as this module previously did in all three
    call sites) makes every `schedule_message`/`launch_campaign` on this
    client fail. `campaign_agent.py` and `workflow.py`'s
    `campaign_confirm_node` already do this; this mirrors that."""
    if not (mcp_config.get("server_url") and mcp_config.get("jwt")):
        return None
    client = MCPClient(mcp_config["server_url"], mcp_config["jwt"], mcp_config.get("timeout", 15))
    init_result = client.initialize()
    if not init_result.get("ok"):
        # Downstream (`_build_campaign_run_summary`) can't tell "MCP isn't
        # configured" apart from "MCP is configured but the handshake just
        # failed" - both collapse to this same `None` return - so log the
        # real reason here or it's silently indistinguishable from a missing
        # CLIENT_ID/JWT, even though `initialize()` now retries with backoff
        # before giving up.
        logger.warning("MCP handshake failed - this run's launches will be skipped: %s", init_result.get("error"))
        return None
    return client


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_due(send_at: str | None) -> bool:
    if not send_at:
        return True
    try:
        due = datetime.fromisoformat(send_at)
    except ValueError:
        return True
    if due.tzinfo is None:
        due = due.replace(tzinfo=timezone.utc)
    return due <= datetime.now(timezone.utc)


# --- Bulk MCP campaign launch (unchanged) ---


def _launch_group_campaigns(contact_plans: list[dict], mcp_client: MCPClient | None) -> list[dict]:
    """Launch every real MCP campaign the Campaign Agent already created
    (one per contact-group, stamped as `mcp_campaign_id` on every member's
    plan in that group — see `campaign_agent.py`). Dedups across a group's
    members so each campaign id is launched exactly once. Never raises;
    a missing/unreachable MCP client just means nothing gets launched."""
    if mcp_client is None:
        return []

    campaign_ids = []
    seen = set()
    for plan in contact_plans:
        campaign_id = plan.get("mcp_campaign_id")
        if campaign_id and campaign_id not in seen:
            seen.add(campaign_id)
            campaign_ids.append(campaign_id)

    results = []
    for campaign_id in campaign_ids:
        launch_result = mcp_client.launch_campaign(campaign_id)
        if launch_result.get("ok"):
            results.append({"campaign_id": campaign_id, "status": "launched", "error": None})
            _record_group_launch_sends(contact_plans, campaign_id)
        else:
            results.append({"campaign_id": campaign_id, "status": "failed", "error": launch_result.get("error")})
    return results


def _record_group_launch_sends(contact_plans: list[dict], campaign_id: str) -> None:
    """After a group's real MCP campaign successfully launches, record every
    member's email as sent - this is what `group_sync.py`'s
    `_skip_if_already_sent` checks before a future run re-adds the same
    contact to a BoomConsole audience. Kept as its own function so it can be
    disabled independently of the per-contact dispatch dedup above."""
    for plan in contact_plans:
        if plan.get("mcp_campaign_id") != campaign_id:
            continue
        assets = plan.get("campaign_assets") or {}
        email = assets.get("recipient_email")
        if email:
            sent_tracker.record_sent(email, assets.get("subject") or "")


def _build_campaign_run_summary(group_mcp_campaigns: list[dict], launch_results: list[dict]) -> list[dict]:
    """One human-readable success/failure line per contact-group, merging
    the Campaign Agent's `create_campaign` outcome (`group_mcp_campaigns`)
    with this agent's `launch_campaign` outcome (`launch_results`) — so a
    reviewer (e.g. in LangGraph Studio) can see at a glance whether each
    group's real marketing campaign actually went out, without cross-
    referencing two separate state fields."""
    launch_by_id = {r["campaign_id"]: r for r in launch_results}
    summary = []
    for group in group_mcp_campaigns or []:
        subject = group.get("subject") or "(no subject)"
        campaign_id = group.get("mcp_campaign_id")

        if group.get("status") != "created" or not campaign_id:
            message = f"FAILED to create campaign {subject!r}: {group.get('error')}"
            summary.append({"status": "failed", "stage": "create", "campaign_id": None, "message": message})
            continue

        launch = launch_by_id.get(campaign_id)
        if launch is None:
            message = f"Campaign {subject!r} (id={campaign_id}) created but not launched — MCP not configured"
            summary.append(
                {"status": "skipped", "stage": "launch", "campaign_id": campaign_id, "message": message}
            )
        elif launch["status"] == "launched":
            message = f"SUCCESS: campaign {subject!r} (id={campaign_id}) created and launched"
            summary.append(
                {"status": "success", "stage": "launch", "campaign_id": campaign_id, "message": message}
            )
        else:
            message = f"FAILED to launch campaign {subject!r} (id={campaign_id}): {launch['error']}"
            summary.append(
                {"status": "failed", "stage": "launch", "campaign_id": campaign_id, "message": message}
            )

    for entry in summary:
        print(f"[CAMPAIGN] {entry['message']}")
    return summary


# --- Per-contact dispatch (new) ---


def _append_message(plan: dict, message: dict) -> dict:
    communication = dict(plan.get("communication") or {})
    communication["messages"] = list(communication.get("messages") or []) + [message]
    communication.setdefault("thread_id", None)
    return {**plan, "communication": communication}


def _send_once(
    *, to: str, channel: str, subject: str | None, body: str, send_at: str | None, sender_details: dict,
    mcp_client: MCPClient | None,
) -> dict:
    """One send attempt (no retry). Returns {status, message_id, error}."""
    is_scheduled = bool(send_at)

    if mcp_client is not None:
        if is_scheduled:
            result = mcp_client.schedule_message(to=to, channel=channel, subject=subject, body=body, send_at=send_at)
        else:
            result = mcp_client.send_message(to=to, channel=channel, subject=subject, body=body)
        if result.get("ok"):
            payload = result.get("result") or {}
            message_id = payload.get("messageId") or payload.get("message_id") or payload.get("id")
            return {"status": "scheduled" if is_scheduled else "sent", "message_id": message_id, "error": None}
        return {"status": "failed", "message_id": None, "error": result.get("error")}

    if channel != "email":
        # No SMS/social send path exists without MCP configured.
        return {"status": "not_applicable", "message_id": None, "error": None}

    if is_scheduled:
        schedule_email(to, subject or "", body, send_at)
        return {"status": "scheduled", "message_id": None, "error": None}

    send_result = send_email(to, subject or "", body, sender_details)
    if send_result.get("status") == "sent":
        return {"status": "sent", "message_id": None, "error": None}
    return {"status": "failed", "message_id": None, "error": send_result.get("error") or send_result.get("status")}


def _send_with_retry(**kwargs) -> dict:
    last_result = None
    for _ in range(COMMUNICATION_SEND_MAX_RETRIES + 1):
        last_result = _send_once(**kwargs)
        if last_result["status"] != "failed":
            return last_result
    return last_result


def _check_already_sent(to: str, channel: str, campaign_name: str | None) -> bool:
    """Dedup check, kept as its own function and called from a single site
    in `_dispatch_pending_steps` below — comment out *that* call (not this
    function) to go back to sending unconditionally to every contact on
    every run, with no other code changes needed.

    Only applies to email (sent_tracker records email addresses); other
    channels always return False (never skipped)."""
    if channel != "email":
        return False
    if sent_tracker.was_already_sent(to, campaign_name or ""):
        logger.info(
            "%s: this email is skipped as the email was sent previously (campaign=%r)",
            to,
            campaign_name,
        )
        return True
    return False


def _dispatch_pending_steps(
    contact_plans: list[dict], sender_details: dict, mcp_client: MCPClient | None
) -> tuple[list[dict], list[dict]]:
    updated_plans = []
    escalations = []

    for plan in contact_plans:
        assets = dict(plan.get("campaign_assets") or {})
        sequence = assets.get("sequence") or []
        channel = assets.get("channel")
        to = assets.get("recipient_email") if channel == "email" else assets.get("recipient_phone")
        company = plan.get("company")

        updated_sequence = []
        working_plan = plan
        for step in sequence:
            if step.get("status") != "pending_dispatch" or not _is_due(step.get("send_at")):
                updated_sequence.append(step)
                continue

            # Separate, single call site (see `_check_already_sent` docstring):
            # comment out this `if` block to disable the dedup skip entirely.
            if _check_already_sent(to, channel, step.get("subject")):
                updated_sequence.append({**step, "status": "skipped_duplicate", "message_id": None})
                continue

            result = _send_with_retry(
                to=to,
                channel=channel,
                subject=step.get("subject"),
                body=step.get("body", ""),
                send_at=step.get("send_at"),
                sender_details=sender_details,
                mcp_client=mcp_client,
            )
            updated_sequence.append({**step, "status": result["status"], "message_id": result["message_id"]})
            working_plan = _append_message(
                working_plan,
                {
                    "direction": "outbound",
                    "step": step.get("step"),
                    "message_id": result["message_id"],
                    "channel": channel,
                    "subject": step.get("subject"),
                    "body": step.get("body"),
                    "timestamp": _now_iso(),
                    "status": result["status"],
                },
            )
            if result["status"] in ("sent", "scheduled"):
                sent_tracker.record_sent(to, step.get("subject") or "")
            if result["status"] == "failed":
                escalations.append(
                    {
                        "type": "send_failure",
                        "contact": company,
                        "step": step.get("step"),
                        "error": result["error"],
                    }
                )

        if updated_sequence:
            assets["sequence"] = updated_sequence
            assets["send_status"] = updated_sequence[0]["status"]
        working_plan = {**working_plan, "campaign_assets": assets}
        updated_plans.append(working_plan)

    return updated_plans, escalations


# --- Incoming reply intake (new) ---


def _poll_incoming_messages(mcp_client: MCPClient, since_cursor: str | None) -> list[dict]:
    result = mcp_client.list_incoming_messages(since=since_cursor)
    if not result.get("ok"):
        return []
    payload = result.get("result")
    if isinstance(payload, dict):
        return payload.get("messages") or payload.get("data") or []
    if isinstance(payload, list):
        return payload
    return []


def _find_matching_plan_index(contact_plans: list[dict], message: dict) -> int | None:
    sender = str(message.get("from") or message.get("email") or message.get("phone") or "").strip().lower()
    if not sender:
        return None
    for idx, plan in enumerate(contact_plans):
        assets = plan.get("campaign_assets") or {}
        candidates = {
            str(plan.get("email") or "").lower(),
            str(plan.get("phone") or "").lower(),
            str(assets.get("recipient_email") or "").lower(),
            str(assets.get("recipient_phone") or "").lower(),
        }
        if sender in candidates:
            return idx
    return None


def _process_incoming_replies(
    state: SalesState, contact_plans: list[dict], mcp_client: MCPClient | None, sender_details: dict
) -> dict:
    """Returns {contact_plans, reply_actions, escalations, reply_poll_cursor,
    llm_warnings} where `reply_actions`/`escalations`/`llm_warnings` are only
    the NEW entries produced by this call (callers merge them onto whatever
    state already held)."""
    if mcp_client is None:
        return {
            "contact_plans": contact_plans,
            "reply_actions": [],
            "escalations": [],
            "reply_poll_cursor": state.get("reply_poll_cursor"),
            "llm_warnings": [],
        }

    cursor = state.get("reply_poll_cursor")
    raw_messages = _poll_incoming_messages(mcp_client, cursor)

    updated_plans = list(contact_plans)
    new_reply_actions = []
    new_escalations = []
    new_llm_warnings = []

    for raw in raw_messages:
        message_id = raw.get("message_id") or raw.get("id")
        if message_id:
            cursor = message_id

        idx = _find_matching_plan_index(updated_plans, raw)
        if idx is None:
            new_escalations.append({"type": "unmatched_reply", "message": raw})
            continue

        plan = _append_message(
            updated_plans[idx],
            {
                "direction": "inbound",
                "step": None,
                "message_id": message_id,
                "channel": raw.get("channel", "email"),
                "subject": raw.get("subject"),
                "body": raw.get("body", ""),
                "timestamp": raw.get("timestamp") or _now_iso(),
                "status": "received",
            },
        )

        reply_result = reply_agent(raw, plan, {"reply_actions": [], "llm_warnings": []})
        action = reply_result["reply_actions"][-1]
        new_reply_actions.append(action)
        new_llm_warnings.extend(reply_result.get("llm_warnings") or [])

        if action["decision"] == "auto_reply":
            channel = raw.get("channel", "email")
            to = raw.get("from") or raw.get("email") or raw.get("phone")
            send_result = _send_with_retry(
                to=to,
                channel=channel,
                subject=action.get("reply_subject"),
                body=action.get("reply_body") or "",
                send_at=None,
                sender_details=sender_details,
                mcp_client=mcp_client,
            )
            plan = _append_message(
                plan,
                {
                    "direction": "outbound",
                    "step": None,
                    "message_id": send_result["message_id"],
                    "channel": channel,
                    "subject": action.get("reply_subject"),
                    "body": action.get("reply_body"),
                    "timestamp": _now_iso(),
                    "status": send_result["status"],
                },
            )
            if send_result["status"] == "failed":
                new_escalations.append(
                    {"type": "send_failure", "contact": plan.get("company"), "error": send_result["error"]}
                )
        else:
            new_escalations.append(
                {
                    "type": "reply_escalation",
                    "contact": plan.get("company"),
                    "reason": action.get("escalation_reason"),
                }
            )

        updated_plans[idx] = plan

    return {
        "contact_plans": updated_plans,
        "reply_actions": new_reply_actions,
        "escalations": new_escalations,
        "reply_poll_cursor": cursor,
        "llm_warnings": new_llm_warnings,
    }


def process_incoming_replies(state: SalesState) -> dict:
    """Standalone entry point for out-of-graph callers (a future
    poller/webhook/FastAPI endpoint) that want to process incoming replies
    on their own trigger, independent of a full campaign run. Reuses the
    same MCP config and `contact_plans` state as `communication_agent`.
    Returns a partial-state dict to merge into the checkpointed graph state
    (e.g. via `graph.update_state()`, the same mechanism used to resume the
    human-approval interrupt).
    """
    mcp_config = get_mcp_config()
    mcp_client = _build_mcp_client(mcp_config)
    contact_plans = state.get("contact_plans") or []
    sender_details = get_sender_details()
    result = _process_incoming_replies(state, contact_plans, mcp_client, sender_details)
    return {
        "contact_plans": result["contact_plans"],
        "reply_actions": (state.get("reply_actions") or []) + result["reply_actions"],
        "pending_escalations": (state.get("pending_escalations") or []) + result["escalations"],
        "reply_poll_cursor": result["reply_poll_cursor"],
        "llm_warnings": (state.get("llm_warnings") or []) + result["llm_warnings"],
    }


def dispatch_due_campaigns(state: SalesState) -> dict:
    """Standalone entry point for an external scheduler (a cron/poller hit
    via the `schedule` skill) to fire any `pending_dispatch` steps whose
    `send_at` has come due, independent of a full graph run — mirrors
    `process_incoming_replies` below. Reuses the same dispatch logic
    `communication_agent` runs inline; a caller merges the returned partial
    state via `graph.update_state()` the same way the human-approval resume
    does.
    """
    mcp_config = get_mcp_config()
    mcp_client = _build_mcp_client(mcp_config)
    sender_details = get_sender_details()
    contact_plans = state.get("contact_plans") or []

    dispatched_plans, dispatch_escalations = _dispatch_pending_steps(contact_plans, sender_details, mcp_client)

    return {
        "contact_plans": dispatched_plans,
        "pending_escalations": (state.get("pending_escalations") or []) + dispatch_escalations,
    }


def communication_agent(state: SalesState) -> dict:
    mcp_config = get_mcp_config()
    mcp_client = _build_mcp_client(mcp_config)

    sender_details = get_sender_details()
    contact_plans = state.get("contact_plans") or []

    dispatched_plans, dispatch_escalations = _dispatch_pending_steps(contact_plans, sender_details, mcp_client)

    mcp_campaign = _launch_group_campaigns(dispatched_plans, mcp_client)
    campaign_run_summary = _build_campaign_run_summary(state.get("group_mcp_campaigns") or [], mcp_campaign)

    return {
        "contact_plans": dispatched_plans,
        "mcp_campaign": mcp_campaign,
        "campaign_run_summary": campaign_run_summary,
        "pending_escalations": (state.get("pending_escalations") or []) + dispatch_escalations,
    }


def reply_node(state: SalesState) -> dict:
    """Graph node wrapping incoming-reply intake (poll MCP, run Reply Agent
    per message, auto-send or escalate). Runs once, right after
    `communication_agent` dispatches outbound sends — same logic and timing
    as before this was split out, just now its own node in the graph so it's
    visible in the diagram and gets its own checkpoint boundary. Delegates to
    `process_incoming_replies`, the same entry point a future poller/webhook
    would call out-of-graph.
    """
    return process_incoming_replies(state)
