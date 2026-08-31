"""Manual, live end-to-end smoke test for the BoomConsole group -> real MCP
campaign flow. NOT a pytest test (deliberately outside tests/ and guarded by
__main__) — it makes real network calls against whatever CLIENT_ID/
CLIENT_SECRET/MCP_SERVER_URL/MCP_JWT are configured in .env: BoomConsole
contact + group sync, and a real MCP create_campaign/launch_campaign.

Run with: python scripts/manual_mcp_smoke_test.py
"""

from __future__ import annotations

import json
import uuid

from langgraph.types import Command

from app.graph.workflow import build_workflow


def main() -> None:
    app = build_workflow()
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    campaign_request = {
        "contacts": [
            {"company_name": "Some Jewelry Shop", "website": "https://example.com"},
        ],
        "goal": "Sell our marketing platform",
    }

    state = app.invoke({"campaign_request": campaign_request}, config=config)

    # Two different pauses can fire, each expecting a different resume shape
    # — tell them apart the same way tests/test_workflow.py does: the
    # campaign_confirm pause always has a "subject" key, the plan-approval
    # pause never does. Blindly resuming both with the same payload shape
    # (as an earlier version of this script did) makes campaign_confirm
    # silently default to "skip" — no real campaign ever gets created.
    pause_num = 0
    while "__interrupt__" in state:
        pause_num += 1
        payload = state["__interrupt__"][0].value

        if "subject" in payload:
            print(f"\n=== [{pause_num}] campaign_confirm — progress {payload.get('progress')} ===")
            print(f"group_name: {payload.get('group_name')}")
            print(f"member_count: {payload.get('member_count')}  members: {payload.get('member_companies')}")
            print(f"subject: {payload.get('subject')}")
            print(f"body: {payload.get('body')}")
            print(f"audience_group_concept_id (current): {payload.get('audience_group_concept_id')}")
            print("available_groups:")
            print(json.dumps(payload.get("available_groups"), indent=2))

            # Approve to actually create the real MCP campaign. Leave
            # audience_group_concept_id as None to use the value shown
            # above, or set it to a concept_id from available_groups to
            # target a different existing group. schedule_time defaults to
            # "now" (UTC) if omitted — set an ISO-8601 UTC string to
            # schedule it later instead, e.g. "2026-08-20T09:00:00".
            state = app.invoke(
                Command(
                    resume={
                        "campaign_decision": "approved",
                        "audience_group_concept_id": None,
                        "schedule_time": None,
                    }
                ),
                config=config,
            )
        else:
            print(f"\n=== [{pause_num}] plan approval — progress {payload.get('progress')} ===")
            print("available_groups (previously-synced BoomConsole groups):")
            print(json.dumps(payload.get("available_groups"), indent=2))

            # Leave audience_group_concept_id as None to use this group's
            # own (about-to-be-synced) audience, or set it to a concept_id
            # from available_groups above to target an existing group.
            state = app.invoke(
                Command(
                    resume={
                        "approval_status": "approved",
                        "feedback": "",
                        "audience_group_concept_id": None,
                    }
                ),
                config=config,
            )

    final_state = state

    print("\n=== contact_groups_sync (BoomConsole the_group sync results) ===")
    print(json.dumps(final_state.get("contact_groups_sync"), indent=2, default=str))

    print("\n=== group_mcp_campaigns (create_campaign results, one per group) ===")
    print(json.dumps(final_state.get("group_mcp_campaigns"), indent=2, default=str))

    print("\n=== mcp_campaign (launch_campaign results) ===")
    print(json.dumps(final_state.get("mcp_campaign"), indent=2, default=str))


if __name__ == "__main__":
    main()
