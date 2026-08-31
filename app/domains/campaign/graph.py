
"""LangGraph orchestration: node wiring, approval interrupt, conditional routing."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from app.domains.campaign.agents.content import campaign_agent, group_indices_by_audience
from app.agents.communication_agent import communication_agent, reply_node
from app.domains.campaign.agents.planner import _select_package, build_plan_and_report, planner_agent
from app.agents.research_agent import research_agent
from app.config import AUTO_APPROVE_GATES, get_mcp_config
from app.shared.gates import (
    APPROVAL_KEYWORDS,
    CANCEL_KEYWORDS,
    EDIT_KEYWORDS,
    REANALYZE_KEYWORDS,
    _extract_text,
    _route_after_credits_gate,
    _with_credits_gate,
)
from app.graph.contact_queue import get_contact_groups, get_current_group
from app.graph.state import SalesState
from app.knowledge.products import get_product
from app.tools.campaign_tools import compute_send_at
from app.tools.group_store import list_groups
from app.tools.group_sync import sync_contact_group
from app.tools.mcp_client import MCPClient, extract_campaign_id

logger = logging.getLogger(__name__)

# Approval keywords are imported from app.shared.gates


def _normalize_status(raw_status: str | None) -> str:
    lowered = (raw_status or "").strip().lower()
    if lowered in APPROVAL_KEYWORDS:
        return "approved"
    if lowered in REANALYZE_KEYWORDS:
        return "reanalyze"
    if lowered in CANCEL_KEYWORDS:
        return "cancelled"
    # EDIT_KEYWORDS and anything else unrecognized fall through to "edit" —
    # the safe default so a missing/garbled status doesn't silently cancel
    # the automation.
    return "edit"


# _extract_text is imported from app.shared.gates


def human_approval_node(state: SalesState) -> dict:
    """Pause the graph and wait for a human decision on the Planner's output.

    The interrupt payload documents every resume shape via
    `decision_options` so any client (LangGraph Studio's raw resume box, a
    future FastAPI frontend, or app/main.py's CLI) can discover the expected
    JSON without reading the source. If a resume value picks "edit" or
    "reanalyze" but omits the text field that decision needs, a second
    `interrupt()` asks for it directly — this makes the gate resilient to
    terse/bare resumes (e.g. a client just sending the string "edit"), not
    just fully-formed dicts.
    """
    group = get_current_group(state)
    groups = get_contact_groups(state)
    current_index = state.get("current_group_index", 0)
    group_members = [member.get("company") for member in group]

    approval_interrupt_payload = {
        "group_members": group_members,
        "progress": f"{current_index + 1} of {len(groups)}",
        "selected_product": state.get("selected_product"),
        "product_options": state.get("product_options"),
        "product_selection_required": state.get("product_selection_required"),
        "strategy": state.get("strategy"),
        "campaign_plan": state.get("campaign_plan"),
        "campaign_plan_report": state.get("campaign_plan_report"),
        "available_groups": _available_groups(),
        "decision_options": {
            "approved": {
                "description": f"Approve this plan for this group of {len(group_members)} "
                "contact(s). If other groups still need review, moves on to the next one; "
                "once every group is approved, campaigns are generated for all contacts. "
                "Optionally schedule the campaign's first send for later instead of "
                "immediately, via `start_at` (an ISO-8601 timestamp) or `start_delay_days` "
                "(days from now); if both are given `start_at` wins, and if neither is given "
                "the campaign starts immediately (unchanged default behavior). This group's "
                "real marketing campaign targets a BoomConsole group as its audience — by "
                "default, this group's own (about to be synced) audience; pick a different "
                "`audience_group_concept_id` from `available_groups` to target an existing "
                "one instead.",
                "resume_payload": {
                    "approval_status": "approved",
                    "selected_product_id": "<optional: product_id from product_options — leave "
                    "blank to keep the recommended product>",
                    "start_at": "<optional: ISO-8601 timestamp>",
                    "start_delay_days": "<optional: int, days from now>",
                    "audience_group_concept_id": "<optional: concept_id from available_groups "
                    "— leave blank to use this group's own audience>",
                    "strategy_overrides": "<optional: {'value_proposition': '<new text>'}>",
                    "campaign_plan_overrides": "<optional: {'next_steps': [...]}>",
                },
            },
            "edit": {
                "description": "Request a change to this group's strategy/campaign plan — the "
                "Planner revises it using your feedback (also re-matches the product from scratch).",
                "resume_payload": {"approval_status": "edit", "feedback": "<what to change>"},
            },
            "reanalyze": {
                "description": "Redo research on this group's representative contact only, from scratch.",
                "resume_payload": {"approval_status": "reanalyze", "notes": "<optional: what to focus on>"},
            },
            "cancelled": {
                "description": "Cancel this automation entirely — ends the run without generating "
                "a campaign for this or any remaining group. Optional feedback records why. "
                "('reject'/'rejected' are treated the same as 'cancel'/'cancelled'.)",
                "resume_payload": {"approval_status": "cancelled", "feedback": "<optional reason>"},
            },
        },
    }

    if AUTO_APPROVE_GATES:
        decision = {"approval_status": "approved"}
    else:
        decision = interrupt(approval_interrupt_payload)

    if isinstance(decision, dict):
        raw_status = decision.get("approval_status", "edit")
        feedback_provided = "feedback" in decision
        feedback = decision.get("feedback", "")
        notes_provided = "notes" in decision
        notes = decision.get("notes", "")
        start_at = decision.get("start_at")
        start_delay_days = decision.get("start_delay_days")
        chosen_audience_concept_id = decision.get("audience_group_concept_id") or None
        selected_product_id = decision.get("selected_product_id") or None
        strategy_overrides = decision.get("strategy_overrides") or None
        campaign_plan_overrides = decision.get("campaign_plan_overrides") or None
    else:
        raw_status = decision
        feedback_provided = False
        feedback = ""
        notes_provided = False
        notes = ""
        start_at = None
        start_delay_days = None
        chosen_audience_concept_id = None
        selected_product_id = None
        strategy_overrides = None
        campaign_plan_overrides = None

    lowered = (raw_status or "").strip().lower()

    if lowered in EDIT_KEYWORDS and not feedback_provided:
        follow_up = interrupt({"follow_up_for": "feedback", "prompt": "What would you like to change?"})
        feedback = _extract_text(follow_up, "feedback")

    if lowered in REANALYZE_KEYWORDS and not notes_provided:
        follow_up = interrupt(
            {
                "follow_up_for": "notes",
                "prompt": "Anything specific to focus on or that was missing? (optional — leave blank to skip)",
            }
        )
        notes = _extract_text(follow_up, "notes")

    normalized_status = _normalize_status(raw_status)
    result: dict = {
        "approval_status": normalized_status,
        "feedback": feedback,
        "reanalysis_notes": notes,
        # Only tag the group to re-research when the decision is actually a
        # reanalyze — routing to research_agent. Leaving a stale int here on
        # approve/edit/reject was harmless given current routing, but nulling
        # it removes the latent trap of a stray value ever triggering an
        # unintended reanalyze if research runs for any other reason.
        "reanalyze_group_index": current_index if normalized_status == "reanalyze" else None,
    }

    if normalized_status == "approved":
        # Rebind to a different product if the human picked one at approval
        # time, and regenerate strategy/campaign_plan/campaign_plan_report for
        # it — reusing the plan text written for the originally recommended
        # product would be actively wrong (it names the old product and
        # frames the pitch around whatever problems *that* product solves).
        # An unknown id or the recommended id itself is a no-op, keeping the
        # existing plan untouched.
        effective_product = state.get("selected_product") or {}
        effective_strategy = state.get("strategy")
        effective_campaign_plan = state.get("campaign_plan")
        effective_campaign_plan_report = state.get("campaign_plan_report")
        if selected_product_id and str(selected_product_id) != str(effective_product.get("product_id")):
            new_product = get_product(selected_product_id)
            if new_product is not None:
                representative_research = (group[0].get("research_result") or {}) if group else {}
                package_info = _select_package(new_product, representative_research)
                effective_product = {
                    "product_id": new_product["product_id"],
                    "selection_method": "human_selected",
                    **package_info,
                }
                plan_result = build_plan_and_report(
                    group, new_product, effective_product, feedback or None, state.get("llm_warnings")
                )
                effective_strategy = plan_result["strategy"]
                effective_campaign_plan = plan_result["campaign_plan"]
                effective_campaign_plan_report = plan_result["campaign_plan_report"]
                result["llm_warnings"] = plan_result["llm_warnings"]
        # Manual overrides (e.g. a human-edited value_proposition/next_steps)
        # apply on top of whatever strategy/campaign_plan is effective at
        # this point — the original recommendation, or the just-regenerated
        # one for a switched product.
        if strategy_overrides:
            effective_strategy = {**(effective_strategy or {}), **strategy_overrides}
        if campaign_plan_overrides:
            effective_campaign_plan = {**(effective_campaign_plan or {}), **campaign_plan_overrides}
        result["selected_product"] = effective_product
        result["strategy"] = effective_strategy
        result["campaign_plan"] = effective_campaign_plan
        result["campaign_plan_report"] = effective_campaign_plan_report

        # Optional scheduled start for this group's campaign: `start_at`
        # wins over `start_delay_days` if both are given; if neither is
        # given campaign_start_at stays None, meaning "start now" — the
        # unchanged default the Campaign Agent already assumes.
        campaign_start_at = start_at
        if not campaign_start_at and start_delay_days:
            campaign_start_at = compute_send_at(int(start_delay_days))
        result["campaign_start_at"] = campaign_start_at

        # Sync this group into BoomConsole now that it's approved — group
        # membership as of this exact moment (not earlier), since a human
        # could still edit/reanalyze the group up until approval. Do this
        # before building `new_plans` so its own concept_id is available as
        # the audience fallback below.
        group_sync_result = sync_contact_group(group, state.get("campaign_request") or {})
        result["contact_groups_sync"] = list(state.get("contact_groups_sync") or []) + [group_sync_result]

        # Explicit pick wins; otherwise fall back to this group's own
        # just-synced audience; `None` if that also failed — Campaign Agent
        # treats a missing id as "skip the real MCP campaign for this group",
        # never blocking the run.
        audience_group_concept_id = chosen_audience_concept_id or group_sync_result.get("concept_id")

        # Apply the group's one shared plan to every member — same
        # strategy/campaign_plan/selected_product, but each contact keeps
        # its own client_profile so Campaign still personalizes per contact.
        new_plans = list(state.get("contact_plans", []))
        for member in group:
            member_research = member.get("research_result") or {}
            client_profile = dict(member_research.get("client_profile") or {})
            # Surface a real decision maker (if research found one) as the
            # greeting target, so the Campaign Agent can personalize to a
            # person instead of falling back to a generic "there".
            decision_makers = member_research.get("decision_makers") or []
            if decision_makers and isinstance(decision_makers[0], dict):
                dm_name = decision_makers[0].get("name")
                if dm_name and not client_profile.get("contact_name"):
                    client_profile["contact_name"] = dm_name
            new_plans.append(
                {
                    "company": member.get("company"),
                    "website": member.get("website"),
                    "email": member.get("email"),
                    "phone": member.get("phone"),
                    "client_profile": client_profile,
                    "selected_product": effective_product,
                    "strategy": effective_strategy,
                    "campaign_plan": effective_campaign_plan,
                    "campaign_plan_report": effective_campaign_plan_report,
                    "campaign_start_at": campaign_start_at,
                    "audience_group_concept_id": audience_group_concept_id,
                }
            )
        result["contact_plans"] = new_plans
        result["current_group_index"] = current_index + 1

    return result


def _format_schedule_time(raw: str | None) -> str:
    """MCP's `create_campaign` expects `scheduleTime` as UTC ISO-8601 with a
    `Z` suffix (e.g. "2026-08-20T09:00:00Z" — confirmed from the operator's
    example payload). `raw` (from the campaign_confirm resume payload) is
    assumed to already be UTC; defaults to 2 minutes from the current UTC
    time when omitted or unparseable — never raises."""
    if raw:
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            parsed = datetime.now(timezone.utc) 
            # parsed = datetime.now(timezone.utc) + timedelta(minutes=2)
    else:
        parsed = datetime.now(timezone.utc)
        # parsed = datetime.now(timezone.utc) + timedelta(minutes=2)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _available_groups() -> list[dict]:
    """Previously-synced BoomConsole groups the human can target as a real
    campaign's audience — a plain local disk read (`group_store.list_groups()`),
    deliberately NOT a live MCP call, since `interrupt()` is replayed on
    every resume. Shared by `human_approval_node` and `campaign_confirm_node`."""
    return [
        {
            "concept_id": g.get("concept_id"),
            "name": g.get("name"),
            "member_companies": g.get("member_companies"),
        }
        for g in list_groups()
        if g.get("concept_id")
    ]


def _functional_campaign_types(product: dict | None) -> list[dict]:
    """Only functionally-complete email campaign types from the selected
    product's `campaign_details.email_campaign_types` (see
    app/knowledge/products/marketing-platform-documentation.json) — anything
    still `status: "planned - ..."` (e.g. A/B, Drip today) is excluded, never
    offered as a real choice until it's actually built."""
    types = ((product or {}).get("campaign_details") or {}).get("email_campaign_types") or []
    return [t for t in types if "planned" not in str(t.get("status", "")).lower()]


def campaign_type_review_node(state: SalesState) -> dict:
    """One pause for the whole run (not per-group, unlike the approval/email/
    schedule loops) to confirm which email campaign type Campaign Agent
    should use for every approved group's content. Today only "Regular
    Campaign" is functionally complete (see `_functional_campaign_types`), so
    this is effectively a confirm-only step — it exists so the API/UI step
    vocabulary has a real `campaign_review` stage to show, and so
    `selected_campaign_type` is available once A/B or Drip campaigns are
    actually built.
    """
    contact_plans = state.get("contact_plans") or []
    product = None
    if contact_plans:
        product = get_product((contact_plans[0].get("strategy") or {}).get("product"))
    options = _functional_campaign_types(product)
    recommended = options[0] if options else None

    if AUTO_APPROVE_GATES:
        decision = {"campaign_type_decision": "approved"}
    else:
        decision = interrupt(
            {
                "recommended_campaign_type": recommended,
                "available_campaign_types": options,
                "decision_options": {
                    "approved": {
                        "description": (
                            f"Use {recommended['name']} for every approved group's outreach email. "
                            "Optionally override with `campaign_type_id` from `available_campaign_types`."
                            if recommended
                            else "No functionally-complete campaign type is configured for this product."
                        ),
                        "resume_payload": {
                            "campaign_type_decision": "approved",
                            "campaign_type_id": "<optional: id from available_campaign_types>",
                        },
                    },
                },
            }
        )

    chosen_id = None
    if isinstance(decision, dict):
        chosen_id = decision.get("campaign_type_id")
    if not chosen_id:
        chosen_id = (recommended or {}).get("id")

    return {"selected_campaign_type": chosen_id}


def _current_campaign_group(state: SalesState):
    """Shared lookup for `email_review_node`/`schedule_review_node`: the
    contact-plan indices, representative plan, generated assets, and
    BoomConsole group name for whichever campaign-group is up next (per
    `current_campaign_group_index`, mirroring `human_approval_node`'s loop).
    """
    contact_plans = state.get("contact_plans") or []
    campaign_groups = group_indices_by_audience(contact_plans)
    current_index = state.get("current_campaign_group_index", 0)
    indices = campaign_groups[min(current_index, len(campaign_groups) - 1)]
    representative = contact_plans[indices[0]]
    assets = representative.get("campaign_assets") or {}
    member_companies = [contact_plans[i].get("company") for i in indices]
    current_audience_id = representative.get("audience_group_concept_id")
    available_groups = _available_groups()
    # The BoomConsole group's real name (e.g. "Cafes Around Lalitpur Group")
    # — audience_group_concept_id alone is just an opaque id, not enough to
    # recognize which group is about to get a real campaign.
    group_name = next(
        (g["name"] for g in available_groups if g.get("concept_id") == current_audience_id),
        None,
    )
    return (
        contact_plans,
        campaign_groups,
        current_index,
        indices,
        representative,
        assets,
        member_companies,
        current_audience_id,
        available_groups,
        group_name,
    )


def email_review_node(state: SalesState) -> dict:
    """Pause once per contact-group (mirrors `human_approval_node`'s loop
    shape) to show the human the AI-drafted subject/body for that group,
    before any real MCP `create_campaign` call fires — approve as-is, submit
    an edited version, or skip this group's real campaign entirely (skipping
    here short-circuits `schedule_review_node` too — see
    `email_review_decision`). Per-contact direct dispatch/local sequences are
    unaffected either way; this only gates the bulk audience-campaign path.
    """
    (
        contact_plans,
        campaign_groups,
        current_index,
        indices,
        representative,
        assets,
        member_companies,
        current_audience_id,
        available_groups,
        group_name,
    ) = _current_campaign_group(state)

    if AUTO_APPROVE_GATES:
        decision = {"email_decision": "approved"}
    else:
        decision = interrupt(
            {
                "progress": f"{current_index + 1} of {len(campaign_groups)}",
                "group_name": group_name or "(not yet synced to BoomConsole)",
                "member_count": len(member_companies),
                "member_companies": member_companies,
                "ai_subject": assets.get("subject"),
                "ai_body": assets.get("body"),
                "decision_options": {
                    "approved": {
                        "description": "Keep the AI-drafted subject/body as-is for this group.",
                        "resume_payload": {"email_decision": "approved"},
                    },
                    "update": {
                        "description": "Replace the subject/body with your edited version for this group.",
                        "resume_payload": {
                            "email_decision": "update",
                            "subject": "<your edited subject>",
                            "content": "<your edited body>",
                        },
                    },
                    "skip": {
                        "description": f"Don't create a real MCP campaign for {group_name or 'this group'} "
                        "at all (per-contact direct dispatch, if any, is unaffected).",
                        "resume_payload": {"email_decision": "skip"},
                    },
                },
            }
        )

    raw_decision = decision.get("email_decision") if isinstance(decision, dict) else decision
    lowered = str(raw_decision or "").strip().lower()

    plans = list(contact_plans)
    if lowered == "update" and isinstance(decision, dict):
        new_subject = decision.get("subject") or assets.get("subject")
        new_body = decision.get("content") or decision.get("body") or assets.get("body")
        for i in indices:
            existing_assets = plans[i].get("campaign_assets") or {}
            plans[i] = {
                **plans[i],
                "campaign_assets": {
                    **existing_assets,
                    "subject": new_subject,
                    "body": new_body,
                    # Preserve what the AI actually generated, separate from
                    # the human's final edit — the doc's "store both" rule.
                    "ai_subject": existing_assets.get("ai_subject", existing_assets.get("subject")),
                    "ai_body": existing_assets.get("ai_body", existing_assets.get("body")),
                },
            }

    return {
        "contact_plans": plans,
        "email_review_decision": "skip" if lowered == "skip" else "approved",
    }


def schedule_review_node(state: SalesState) -> dict:
    """Pause once per contact-group, right after `email_review_node` for the
    same group, to confirm when the (now-reviewed) campaign should send —
    then makes the real MCP `create_campaign` call. If the group was skipped
    at the email step (`email_review_decision`), this returns immediately
    with no second wait, matching the old combined node's skip behavior.
    """
    (
        contact_plans,
        campaign_groups,
        current_index,
        indices,
        representative,
        assets,
        member_companies,
        current_audience_id,
        available_groups,
        group_name,
    ) = _current_campaign_group(state)

    email_skipped = state.get("email_review_decision") == "skip"
    plans = list(contact_plans)
    campaign_id = None
    error = None
    resolved_audience_id = current_audience_id
    schedule_time_raw = None

    if email_skipped:
        error = "skipped by reviewer"
    else:
        if AUTO_APPROVE_GATES:
            decision = {"schedule_decision": "approved"}
        else:
            decision = interrupt(
                {
                    "progress": f"{current_index + 1} of {len(campaign_groups)}",
                    "group_name": group_name or "(not yet synced to BoomConsole)",
                    "member_companies": member_companies,
                    "subject": assets.get("subject"),
                    "body": assets.get("body"),
                    "audience_group_concept_id": current_audience_id,
                    "available_groups": available_groups,
                    "decision_options": {
                        "approved": {
                            "description": f"Create the real MCP campaign for {group_name or 'this group'} "
                            f"({len(member_companies)} contact(s): {', '.join(member_companies)}) with the "
                            "reviewed content/audience above. Optionally override "
                            "`audience_group_concept_id` with a different concept_id from "
                            "`available_groups` before creating it. Optionally set `schedule_time` (UTC "
                            "ISO-8601, e.g. \"2026-08-20T09:00:00\") for when the campaign should send — "
                            "defaults to the current time if omitted.",
                            "resume_payload": {
                                "schedule_decision": "approved",
                                "audience_group_concept_id": "<optional: override, else uses the "
                                "value shown above>",
                                "schedule_time": "<optional: UTC date+time, e.g. 2026-08-20T09:00:00 "
                                "— defaults to now>",
                            },
                        },
                    },
                }
            )
        override_audience_id = decision.get("audience_group_concept_id") if isinstance(decision, dict) else None
        schedule_time_raw = decision.get("schedule_time") if isinstance(decision, dict) else None
        resolved_audience_id = override_audience_id or current_audience_id

        if not resolved_audience_id:
            error = "no audience_group_concept_id available"
        else:
            mcp_config = get_mcp_config()
            if not (mcp_config.get("server_url") and mcp_config.get("jwt")):
                error = "MCP not configured - skipped"
            else:
                mcp_client = MCPClient(mcp_config["server_url"], mcp_config["jwt"], mcp_config.get("timeout", 15))
                init_result = mcp_client.initialize()
                if not init_result.get("ok"):
                    error = init_result.get("error")
                else:
                    company = (
                        representative.get("client_profile", {}).get("company_name")
                        or representative.get("company")
                        or "Campaign"
                    )
                    create_result = mcp_client.create_campaign(
                        type="regular",  # "abc" support deferred until requested
                        name=f"{company} campaign",
                        audienceKind="group",
                        # BoomConsole's concept_id is an int; the MCP server
                        # requires audienceId as a string.
                        audienceId=str(resolved_audience_id),
                        category="general",
                        subject=assets.get("subject", ""),
                        body=assets.get("body", ""),
                        scheduleTime=_format_schedule_time(schedule_time_raw),
                    )
                    if create_result.get("ok"):
                        campaign_id = extract_campaign_id(create_result.get("result"))
                        if not campaign_id:
                            error = "no campaignId in response"
                    else:
                        error = create_result.get("error")

    for i in indices:
        plans[i] = {
            **plans[i],
            "mcp_campaign_id": campaign_id,
            "mcp_campaign_error": error,
            "audience_group_concept_id": resolved_audience_id,
        }

    group_summary_entry = {
        "audience_group_concept_id": resolved_audience_id,
        "mcp_campaign_id": campaign_id,
        "subject": assets.get("subject"),
        "schedule_time": schedule_time_raw,
        "status": "created" if campaign_id else ("skipped" if email_skipped else "failed"),
        "error": error,
    }

    return {
        "contact_plans": plans,
        "group_mcp_campaigns": list(state.get("group_mcp_campaigns") or []) + [group_summary_entry],
        "current_campaign_group_index": current_index + 1,
        "email_review_decision": None,
    }


def route_after_schedule_review(state: SalesState) -> str:
    contact_plans = state.get("contact_plans") or []
    campaign_groups = group_indices_by_audience(contact_plans)
    if state.get("current_campaign_group_index", 0) < len(campaign_groups):
        return "email_review"
    return "communication"


def route_after_approval(state: SalesState) -> str:
    status = state.get("approval_status")
    if status == "approved":
        groups = get_contact_groups(state)
        # current_group_index was already incremented above when approved.
        if state.get("current_group_index", 0) < len(groups):
            return "planner"
        return "campaign_type_review"
    if status == "reanalyze":
        return "reanalyze"
    if status == "cancelled":
        return "cancelled"
    return "planner"


def _build_graph() -> StateGraph:
    builder = StateGraph(SalesState)

    builder.add_node("research", _with_credits_gate("research", research_agent))
    builder.add_node("planner", _with_credits_gate("planner", planner_agent))
    builder.add_node("human_approval", human_approval_node)
    builder.add_node("campaign_type_review", campaign_type_review_node)
    builder.add_node("campaign", _with_credits_gate("campaign", campaign_agent))
    builder.add_node("email_review", email_review_node)
    builder.add_node("schedule_review", schedule_review_node)
    builder.add_node("communication", communication_agent)
    builder.add_node("reply", _with_credits_gate("reply", reply_node))

    builder.add_edge(START, "research")
    builder.add_conditional_edges(
        "research",
        _route_after_credits_gate("research", "planner"),
        {"research": "research", "planner": "planner", END: END},
    )
    builder.add_conditional_edges(
        "planner",
        _route_after_credits_gate("planner", "human_approval"),
        {"planner": "planner", "human_approval": "human_approval", END: END},
    )
    builder.add_conditional_edges(
        "human_approval",
        route_after_approval,
        # "reanalyze" routes back into the real Research Agent node, which
        # re-researches only the current group's representative contact (via
        # `reanalyze_group_index`) and flows back into Planner as normal —
        # no separate reanalyze node/logic. "planner" covers both revising
        # the same group (edit/reject) and moving on to the next group after
        # an approval; "campaign_type_review" only fires once every group has
        # been approved. "cancelled" (reject/cancel) ends the automation
        # entirely instead of looping anywhere.
        {
            "planner": "planner",
            "campaign_type_review": "campaign_type_review",
            "reanalyze": "research",
            "cancelled": END,
        },
    )
    builder.add_edge("campaign_type_review", "campaign")
    builder.add_conditional_edges(
        "campaign",
        _route_after_credits_gate("campaign", "email_review"),
        {"campaign": "campaign", "email_review": "email_review", END: END},
    )
    builder.add_edge("email_review", "schedule_review")
    builder.add_conditional_edges(
        "schedule_review",
        route_after_schedule_review,
        # Loops per contact-group, mirroring the approval loop above — one
        # email review + one schedule confirmation per real MCP campaign
        # before it's created.
        {"email_review": "email_review", "communication": "communication"},
    )
    builder.add_edge("communication", "reply")
    builder.add_conditional_edges(
        "reply", _route_after_credits_gate("reply", END), {"reply": "reply", END: END}
    )

    return builder


def build_workflow(checkpointer=None):
    """Compile the Research -> Planner -> Human Approval -> Campaign Type
    Review -> Campaign -> Email Review -> Schedule Review -> Communication ->
    Reply graph for local/programmatic use (tests, `app/main.py`).
    Defaults to an in-memory checkpointer so the human-approval interrupt
    works standalone.
    """
    return _build_graph().compile(checkpointer=checkpointer or MemorySaver())


# Module-level compiled graph for the LangGraph CLI (`langgraph dev`) and
# LangGraph Platform, referenced from `langgraph.json`. No checkpointer is
# bound here — the dev server / platform supplies its own persistence layer,
# which is what makes the human-approval interrupt resumable across API calls.
graph = _build_graph().compile()
