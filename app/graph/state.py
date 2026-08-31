"""Shared LangGraph state passed between all agents."""

from __future__ import annotations

from typing_extensions import TypedDict


class SalesState(TypedDict, total=False):
    campaign_request: dict

    client_profile: dict
    research_result: dict
    research_report: str

    contacts: list
    contacts_research: list
    ranked_contacts: list
    lead_generation: dict
    selection_meta: dict

    current_group_index: int
    contact_plans: list
    reanalyze_group_index: int
    contact_groups_sync: list

    product_options: list
    selected_product: dict
    product_selection_required: bool

    # Campaign-type selection (regular/A-B/drip) — see campaign_type_review_node
    # in app/graph/workflow.py. Only functionally-complete types (currently
    # just "regular_campaign") are ever offered.
    selected_campaign_type: str | None
    # Transient per-group flag set by email_review_node and consumed by
    # schedule_review_node in the same graph step to skip the schedule wait
    # entirely when the reviewer skipped the group at the email step.
    email_review_decision: str | None
    # Transient flag set by `_with_credits_gate` (app/graph/workflow.py) to
    # the name of the node that just asked to retry after a credits-exhausted
    # pause — consumed by that same node's conditional edge to loop back for
    # a fresh execution, then cleared (None) on the next normal pass.
    credits_retry_pending: str | None
    # Set True by `_with_credits_gate` when a human chose to cancel the
    # automation entirely at a credits-exhausted pause — consumed by that
    # same node's conditional edge to route straight to END, and by
    # app/api/server.py to report the run as CANCELLED rather than COMPLETED.
    credits_cancelled: bool | None

    strategy: dict
    campaign_plan: dict
    campaign_plan_report: str

    campaign_assets: dict
    selected_templates: list
    sender_details: dict
    mcp_audience_options: dict | None
    mcp_campaigns_snapshot: dict | None
    # Loop index for campaign_confirm_node's per-group human confirmation
    # before each real MCP campaign is created (mirrors current_group_index).
    current_campaign_group_index: int
    group_mcp_campaigns: list
    # One real MCP campaign launch result per unique campaign id (was a
    # single dict from the old whole-run bulk campaign) — see
    # `communication_agent.py`'s `_launch_group_campaigns`.
    mcp_campaign: list
    # One human-readable success/failure line per group (create + launch
    # outcome combined) — see `_build_campaign_run_summary`.
    campaign_run_summary: list

    # --- Communication / Reply Agent (cross-cutting; per-contact history
    # lives nested at contact_plans[i]["communication"] instead) ---
    incoming_messages: list
    reply_actions: list
    pending_escalations: list
    reply_poll_cursor: str

    approval_status: str
    feedback: str
    reanalysis_notes: str
    campaign_start_at: str | None

    llm_warnings: list
