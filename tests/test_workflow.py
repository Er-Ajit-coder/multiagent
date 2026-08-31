import json
import uuid

from langgraph.types import Command

import app.tools.group_store as group_store
from app.graph.workflow import build_workflow


def _stub_research_response(company: str, industry: str) -> str:
    return json.dumps(
        {
            "client_profile": {
                "company_name": company,
                "website": None,
                "industry": industry,
                "business_type": None,
                "location": None,
                "description": "",
            },
            "business_overview": {},
            "products_services": [],
            "target_audience": [],
            "online_presence": {},
            "marketing_channels": [],
            "customer_insights": {},
            "strengths": [],
            "weaknesses": [],
            "pain_points": [
                {"issue": "manual marketing", "confidence": "high", "basis": [], "evidence_ids": []}
            ],
            "opportunities": [],
            "competitors": [],
            "decision_makers": [],
            "evidence": [],
            "unknowns": [],
        }
    )


def _stub_llms(monkeypatch, industry_by_company: dict):
    """Stub research's deep-research LLM call (to control each company's
    `industry`, which drives grouping) and force the Planner onto its
    heuristic fallback (deterministic, keeps these tests focused on
    grouping/looping behavior rather than real LLM strategy content)."""

    def fake_research_llm(system_prompt, user_prompt):
        for company, industry in industry_by_company.items():
            if company in user_prompt:
                return _stub_research_response(company, industry)
        return _stub_research_response("Unknown", "unknown")

    monkeypatch.setattr("app.agents.research_agent.call_llm", fake_research_llm)
    monkeypatch.setattr(
        "app.agents.planner_agent.call_llm", lambda system_prompt, user_prompt: "not valid json"
    )


def _run_to_approval(app, config):
    campaign_request = {
        "contacts": [{"company_name": "ABC Jewelry", "website": "https://example.com"}],
        "goal": "Sell our marketing platform",
    }
    return app.invoke({"campaign_request": campaign_request}, config=config)


def _skip_all_campaign_confirmations(app, config, state):
    """After every plan is approved, the graph pauses through three more
    steps per real-campaign group: `campaign_type_review_node` (once for the
    whole run), then `email_review_node` + `schedule_review_node` (once per
    group). Distinguish them by their distinctive payload keys and resume
    each with its own "move on" decision — skipping at the email step also
    skips the schedule wait for that group (see `email_review_decision` in
    app/graph/workflow.py) — so tests that only care about "did the run
    finish" don't need to know how many groups fell out of
    `group_indices_by_audience`."""
    while "__interrupt__" in state:
        payload = state["__interrupt__"][0].value
        if "recommended_campaign_type" in payload:
            state = app.invoke(Command(resume={"campaign_type_decision": "approved"}), config=config)
        elif "ai_subject" in payload:
            state = app.invoke(Command(resume={"email_decision": "skip"}), config=config)
        else:
            break
    return state


def test_graph_compiles_with_expected_nodes():
    app = build_workflow()
    node_names = set(app.get_graph().nodes.keys())
    assert {
        "research",
        "planner",
        "human_approval",
        "campaign_type_review",
        "campaign",
        "email_review",
        "schedule_review",
    } <= node_names
    assert "reanalyze" not in node_names


def test_approve_path_reaches_campaign_agent(monkeypatch):
    app = build_workflow()
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    _stub_llms(monkeypatch, {"ABC Jewelry": "jewelry"})
    paused = _run_to_approval(app, config)
    assert "__interrupt__" in paused

    after_approval = app.invoke(
        Command(resume={"approval_status": "approved", "feedback": ""}), config=config
    )
    final_state = _skip_all_campaign_confirmations(app, config, after_approval)

    assert "__interrupt__" not in final_state
    assert final_state["approval_status"] == "approved"
    assert "campaign_assets" in final_state
    assert final_state["campaign_assets"]["template_source"] in {"existing", "generated"}
    assert len(final_state["contact_plans"]) == 1
    assert final_state["contact_plans"][0]["company"] == "ABC Jewelry"
    assert final_state["contact_plans"][0]["campaign_assets"]["template_source"] in {
        "existing",
        "generated",
    }


def test_approve_with_selected_product_id_rebinds_to_the_chosen_product(monkeypatch):
    app = build_workflow()
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    _stub_llms(monkeypatch, {"ABC Jewelry": "jewelry"})
    paused = _run_to_approval(app, config)
    payload = paused["__interrupt__"][0].value
    recommended_id = payload["selected_product"]["product_id"]
    other_id = next(
        p["product_id"] for p in payload["product_options"] if p["product_id"] != recommended_id
    )
    original_report = payload["campaign_plan_report"]

    after_approval = app.invoke(
        Command(resume={"approval_status": "approved", "selected_product_id": other_id, "feedback": ""}),
        config=config,
    )
    final_state = _skip_all_campaign_confirmations(app, config, after_approval)

    assert final_state["selected_product"]["product_id"] == other_id
    assert final_state["contact_plans"][0]["selected_product"]["product_id"] == other_id
    # Strategy/campaign_plan/report must be regenerated for the newly
    # selected product, not reused from the originally recommended one.
    assert final_state["strategy"]["product"] == other_id
    assert final_state["contact_plans"][0]["strategy"]["product"] == other_id
    assert final_state["campaign_plan_report"] != original_report


def test_approve_with_unknown_selected_product_id_keeps_recommended_product(monkeypatch):
    app = build_workflow()
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    _stub_llms(monkeypatch, {"ABC Jewelry": "jewelry"})
    paused = _run_to_approval(app, config)
    payload = paused["__interrupt__"][0].value
    recommended_id = payload["selected_product"]["product_id"]

    after_approval = app.invoke(
        Command(
            resume={"approval_status": "approved", "selected_product_id": "not_a_real_product", "feedback": ""}
        ),
        config=config,
    )
    final_state = _skip_all_campaign_confirmations(app, config, after_approval)

    assert final_state["selected_product"]["product_id"] == recommended_id
    assert final_state["contact_plans"][0]["selected_product"]["product_id"] == recommended_id


def test_edit_path_loops_back_to_planner_then_can_be_approved(monkeypatch):
    app = build_workflow()
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    _stub_llms(monkeypatch, {"ABC Jewelry": "jewelry"})
    _run_to_approval(app, config)

    edited_pause = app.invoke(
        Command(resume={"approval_status": "edit", "feedback": "Focus on customer retention."}),
        config=config,
    )
    assert "__interrupt__" in edited_pause

    after_approval = app.invoke(
        Command(resume={"approval_status": "approved", "feedback": ""}), config=config
    )
    final_state = _skip_all_campaign_confirmations(app, config, after_approval)
    assert final_state["strategy"]["primary_problem"] == "customer retention"
    assert "campaign_assets" in final_state


def test_cancel_action_ends_the_automation_without_looping_to_planner(monkeypatch):
    app = build_workflow()
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    _stub_llms(monkeypatch, {"ABC Jewelry": "jewelry"})
    _run_to_approval(app, config)

    final_state = app.invoke(
        Command(resume={"approval_status": "cancelled", "feedback": "no longer needed"}), config=config
    )

    assert "__interrupt__" not in final_state
    assert final_state["approval_status"] == "cancelled"
    assert final_state.get("contact_plans", []) == []


def test_reject_keyword_is_treated_as_cancel(monkeypatch):
    app = build_workflow()
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    _stub_llms(monkeypatch, {"ABC Jewelry": "jewelry"})
    _run_to_approval(app, config)

    final_state = app.invoke(
        Command(resume={"approval_status": "rejected", "feedback": "not a fit"}), config=config
    )

    assert "__interrupt__" not in final_state
    assert final_state["approval_status"] == "cancelled"


def test_edit_strategy_overrides_value_proposition_and_next_steps(monkeypatch):
    app = build_workflow()
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    _stub_llms(monkeypatch, {"ABC Jewelry": "jewelry"})
    _run_to_approval(app, config)

    custom_next_steps = [{"step": 1, "action": "Custom step", "expected_impact": "Custom impact"}]
    after_approval = app.invoke(
        Command(
            resume={
                "approval_status": "approved",
                "strategy_overrides": {"value_proposition": "Custom value prop"},
                "campaign_plan_overrides": {"next_steps": custom_next_steps},
            }
        ),
        config=config,
    )
    final_state = _skip_all_campaign_confirmations(app, config, after_approval)

    assert final_state["strategy"]["value_proposition"] == "Custom value prop"
    assert final_state["campaign_plan"]["next_steps"] == custom_next_steps
    assert final_state["contact_plans"][0]["strategy"]["value_proposition"] == "Custom value prop"
    assert final_state["contact_plans"][0]["campaign_plan"]["next_steps"] == custom_next_steps


def test_reanalyze_path_reruns_research_then_planner_then_can_be_approved(monkeypatch):
    app = build_workflow()
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    _stub_llms(monkeypatch, {"ABC Jewelry": "jewelry"})
    _run_to_approval(app, config)

    reanalyzed_pause = app.invoke(
        Command(
            resume={
                "approval_status": "reanalyze",
                "notes": "they just launched a new product line",
            }
        ),
        config=config,
    )
    assert "__interrupt__" in reanalyzed_pause

    state = app.get_state(config).values
    assert state["research_result"]
    assert state["contacts"]
    assert state["ranked_contacts"]
    assert state["selected_product"]
    assert state["strategy"]
    assert state["reanalysis_notes"] == ""

    after_approval = app.invoke(
        Command(resume={"approval_status": "approved", "feedback": ""}), config=config
    )
    final_state = _skip_all_campaign_confirmations(app, config, after_approval)
    assert "__interrupt__" not in final_state
    assert "campaign_assets" in final_state


def _run_two_contacts_to_approval(app, config):
    campaign_request = {
        "contacts": [
            {"company_name": "ABC Jewelry", "website": "https://example.com"},
            {"company_name": "XYZ Traders", "website": "https://xyz-example.com"},
        ],
        "goal": "Sell our marketing platform",
    }
    return app.invoke({"campaign_request": campaign_request}, config=config)


def test_same_industry_contacts_share_one_group_approval_and_plan(monkeypatch, tmp_path):
    # `group_store` reads/writes real files under app/data/groups/ by
    # default — isolate it so this test's `available_groups` assertion
    # isn't affected by whatever another test run (or a real campaign) has
    # already synced on disk.
    monkeypatch.setattr(group_store, "GROUPS_DIR", tmp_path / "groups")
    _stub_llms(monkeypatch, {"ABC Jewelry": "jewelry", "XYZ Traders": "jewelry"})
    app = build_workflow()
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    paused = _run_two_contacts_to_approval(app, config)
    assert "__interrupt__" in paused
    payload = paused["__interrupt__"][0].value
    assert set(payload["group_members"]) == {"ABC Jewelry", "XYZ Traders"}
    assert payload["progress"] == "1 of 1"
    assert "Applies To" in payload["campaign_plan_report"]
    # Nothing synced to BoomConsole yet in this run — no groups to offer.
    assert payload["available_groups"] == []

    after_approval = app.invoke(
        Command(resume={"approval_status": "approved", "feedback": ""}), config=config
    )
    # One plan-approval covered both contacts, but campaign_confirm still
    # pauses per real-campaign group before the run is truly done.
    final_state = _skip_all_campaign_confirmations(app, config, after_approval)
    assert "__interrupt__" not in final_state
    assert len(final_state["contact_plans"]) == 2
    companies = {p["company"] for p in final_state["contact_plans"]}
    assert companies == {"ABC Jewelry", "XYZ Traders"}
    # No audience_group_concept_id was picked and BoomConsole isn't
    # configured in tests (see conftest.py) — group sync fails soft, so both
    # members fall back to the same `None` audience, not two different ones.
    audience_ids = {p["audience_group_concept_id"] for p in final_state["contact_plans"]}
    assert audience_ids == {None}

    plans_by_company = {p["company"]: p for p in final_state["contact_plans"]}
    assert plans_by_company["ABC Jewelry"]["strategy"] == plans_by_company["XYZ Traders"]["strategy"]
    assert (
        plans_by_company["ABC Jewelry"]["selected_product"]
        == plans_by_company["XYZ Traders"]["selected_product"]
    )
    assert (
        plans_by_company["ABC Jewelry"]["client_profile"]
        != plans_by_company["XYZ Traders"]["client_profile"]
    )
    for plan in final_state["contact_plans"]:
        assert "campaign_assets" in plan


def test_different_industry_contacts_require_separate_group_approvals(monkeypatch):
    _stub_llms(monkeypatch, {"ABC Jewelry": "jewelry", "XYZ Traders": "electronics"})
    app = build_workflow()
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    first_pause = _run_two_contacts_to_approval(app, config)
    assert "__interrupt__" in first_pause
    first_payload = first_pause["__interrupt__"][0].value
    assert first_payload["group_members"] == ["ABC Jewelry"]
    assert first_payload["progress"] == "1 of 2"

    after_first_approval = app.invoke(
        Command(resume={"approval_status": "approved", "feedback": ""}), config=config
    )
    # Still mid-loop: the second group hasn't been planned/approved, and
    # Campaign hasn't run for anyone yet.
    assert "__interrupt__" in after_first_approval
    second_payload = after_first_approval["__interrupt__"][0].value
    assert second_payload["group_members"] == ["XYZ Traders"]
    assert second_payload["progress"] == "2 of 2"

    mid_state = app.get_state(config).values
    assert len(mid_state["contact_plans"]) == 1
    assert mid_state["contact_plans"][0]["company"] == "ABC Jewelry"
    assert "campaign_assets" not in mid_state["contact_plans"][0]

    after_approval = app.invoke(
        Command(resume={"approval_status": "approved", "feedback": ""}), config=config
    )
    final_state = _skip_all_campaign_confirmations(app, config, after_approval)
    assert "__interrupt__" not in final_state
    assert len(final_state["contact_plans"]) == 2
    companies = {p["company"] for p in final_state["contact_plans"]}
    assert companies == {"ABC Jewelry", "XYZ Traders"}
    for plan in final_state["contact_plans"]:
        assert "campaign_assets" in plan


def test_explicit_audience_group_concept_id_overrides_group_own_audience(monkeypatch):
    """An explicit `audience_group_concept_id` in the resume payload wins
    over the group's own (BoomConsole-sync-derived) audience — this doesn't
    depend on BoomConsole actually being configured, since the explicit pick
    short-circuits before that fallback is ever consulted."""
    _stub_llms(monkeypatch, {"ABC Jewelry": "jewelry", "XYZ Traders": "electronics"})
    app = build_workflow()
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    _run_two_contacts_to_approval(app, config)
    after_first_approval = app.invoke(
        Command(
            resume={
                "approval_status": "approved",
                "feedback": "",
                "audience_group_concept_id": "existing_group_123",
            }
        ),
        config=config,
    )
    assert "__interrupt__" in after_first_approval

    mid_state = app.get_state(config).values
    assert mid_state["contact_plans"][0]["audience_group_concept_id"] == "existing_group_123"


def test_reanalyze_on_first_group_does_not_touch_second_groups_research(monkeypatch):
    _stub_llms(monkeypatch, {"ABC Jewelry": "jewelry", "XYZ Traders": "electronics"})
    app = build_workflow()
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    _run_two_contacts_to_approval(app, config)
    before_state = app.get_state(config).values
    second_contact_research_before = before_state["contacts_research"][1]["research_result"]

    reanalyzed_pause = app.invoke(
        Command(resume={"approval_status": "reanalyze", "notes": "double-check pain points"}),
        config=config,
    )
    assert "__interrupt__" in reanalyzed_pause

    after_state = app.get_state(config).values
    assert after_state["current_group_index"] == 0
    assert after_state["contact_plans"] == []
    assert after_state["contacts_research"][1]["research_result"] == second_contact_research_before
    # Still reviewing the first group (not advanced to the second by the reanalyze).
    reanalyzed_payload = reanalyzed_pause["__interrupt__"][0].value
    assert reanalyzed_payload["group_members"] == ["ABC Jewelry"]


def test_bare_edit_string_triggers_follow_up_prompt_for_feedback(monkeypatch):
    """Simulates a client (e.g. LangGraph Studio's raw resume box) that
    resumes with a bare string instead of a full {"approval_status",
    "feedback"} dict — the gate should pause again asking specifically for
    the missing feedback text, instead of silently proceeding with none."""
    app = build_workflow()
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    _stub_llms(monkeypatch, {"ABC Jewelry": "jewelry"})
    _run_to_approval(app, config)

    follow_up_pause = app.invoke(Command(resume="edit"), config=config)
    assert "__interrupt__" in follow_up_pause
    follow_up_payload = follow_up_pause["__interrupt__"][0].value
    assert follow_up_payload["follow_up_for"] == "feedback"


class _FakeMCPClient:
    """Shared fake for campaign_confirm tests: informational calls always
    succeed; `create_campaign` calls are recorded on the class-level list
    passed in at construction so both `campaign_agent`'s and
    `campaign_confirm_node`'s separately-constructed instances (each module
    binds its own `MCPClient` import) share one observable call log."""

    def __init__(self, create_calls, *args, **kwargs):
        self._create_calls = create_calls

    def initialize(self):
        return {"ok": True, "result": {}}

    def list_audience_options(self):
        return {"ok": True, "result": {"success": True, "data": []}}

    def list_campaigns(self):
        return {"ok": True, "result": {"success": True, "count": 0, "data": []}}

    def create_campaign(self, **arguments):
        self._create_calls.append(arguments)
        return {"ok": True, "result": {"campaignId": "camp_999"}}


def test_campaign_confirm_creates_real_campaign_when_approved(monkeypatch):
    _stub_llms(monkeypatch, {"ABC Jewelry": "jewelry"})
    monkeypatch.setenv("MCP_SERVER_URL", "https://example.test/api/v1/mcp")
    monkeypatch.setenv("MCP_JWT", "fake-jwt")
    create_calls: list[dict] = []
    monkeypatch.setattr(
        "app.agents.campaign_agent.MCPClient", lambda *a, **k: _FakeMCPClient(create_calls, *a, **k)
    )
    monkeypatch.setattr(
        "app.graph.workflow.MCPClient", lambda *a, **k: _FakeMCPClient(create_calls, *a, **k)
    )

    app = build_workflow()
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    _run_to_approval(app, config)
    after_plan_approval = app.invoke(
        Command(resume={"approval_status": "approved", "feedback": ""}), config=config
    )
    assert "__interrupt__" in after_plan_approval
    type_payload = after_plan_approval["__interrupt__"][0].value
    assert "recommended_campaign_type" in type_payload  # campaign_type_review pause

    after_type_review = app.invoke(
        Command(resume={"campaign_type_decision": "approved"}), config=config
    )
    assert "__interrupt__" in after_type_review
    email_payload = after_type_review["__interrupt__"][0].value
    assert "ai_subject" in email_payload  # email_review pause
    assert email_payload["member_companies"] == ["ABC Jewelry"]

    after_email_review = app.invoke(
        Command(resume={"email_decision": "approved"}), config=config
    )
    assert "__interrupt__" in after_email_review
    schedule_payload = after_email_review["__interrupt__"][0].value
    assert "subject" in schedule_payload  # schedule_review pause
    assert schedule_payload["member_companies"] == ["ABC Jewelry"]

    final_state = app.invoke(
        Command(resume={"schedule_decision": "approved", "audience_group_concept_id": "grp_42"}),
        config=config,
    )
    assert "__interrupt__" not in final_state
    assert len(create_calls) == 1
    assert create_calls[0]["audienceId"] == "grp_42"
    assert create_calls[0]["audienceKind"] == "group"
    assert create_calls[0]["type"] == "regular"
    assert final_state["contact_plans"][0]["mcp_campaign_id"] == "camp_999"
    assert final_state["group_mcp_campaigns"][0]["status"] == "created"


def test_campaign_confirm_skip_does_not_call_create_campaign(monkeypatch):
    _stub_llms(monkeypatch, {"ABC Jewelry": "jewelry"})
    monkeypatch.setenv("MCP_SERVER_URL", "https://example.test/api/v1/mcp")
    monkeypatch.setenv("MCP_JWT", "fake-jwt")
    create_calls: list[dict] = []
    monkeypatch.setattr(
        "app.agents.campaign_agent.MCPClient", lambda *a, **k: _FakeMCPClient(create_calls, *a, **k)
    )

    class _ExplodingMCPClient:
        def __init__(self, *a, **k):
            raise AssertionError("MCPClient should never be constructed when the reviewer skips")

    monkeypatch.setattr("app.graph.workflow.MCPClient", _ExplodingMCPClient)

    app = build_workflow()
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    _run_to_approval(app, config)
    app.invoke(Command(resume={"approval_status": "approved", "feedback": ""}), config=config)
    app.invoke(Command(resume={"campaign_type_decision": "approved"}), config=config)

    final_state = app.invoke(Command(resume={"email_decision": "skip"}), config=config)
    assert "__interrupt__" not in final_state
    assert create_calls == []
    assert final_state["contact_plans"][0]["mcp_campaign_id"] is None
    assert final_state["group_mcp_campaigns"][0]["status"] == "skipped"
    assert final_state["group_mcp_campaigns"][0]["error"] == "skipped by reviewer"
