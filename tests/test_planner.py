from app.agents.planner_agent import load_products, planner_agent


def _research_result():
    return {
        "client_profile": {"company": "ABC Jewelry", "industry": "jewelry"},
        "target_audience": ["local customers"],
        "marketing_channels": ["email"],
        "pain_points": ["manual marketing"],
        "opportunities": ["automated campaigns"],
        "competitors": [],
    }


def _single_product_for_bypass():
    return {"product_id": "marketing_platform", "name": "Marketing Platform",
            "target_industries": ["jewelry"], "problems_solved": ["manual marketing"],
            "features": ["email campaigns"], "packages": [{"name": "starter"}]}


def test_single_product_bypasses_comparison(monkeypatch):
    # Bypass depends on exactly one product being AVAILABLE, not on how many
    # product JSONs ship (several ship to exercise the matching path).
    monkeypatch.setattr("app.agents.planner_agent.load_products", lambda: [_single_product_for_bypass()])

    state = {"research_result": _research_result()}
    result = planner_agent(state)

    assert result["product_selection_required"] is False
    assert result["selected_product"]["selection_method"] == "single_available_product"
    assert result["selected_product"]["product_id"] == "marketing_platform"
    assert "match_score" not in result["selected_product"]


def test_planner_output_contains_strategy_and_campaign_plan():
    state = {"research_result": _research_result(), "research_report": "Client Research Report\n..."}
    result = planner_agent(state)

    assert set(result["strategy"]) >= {
        "target",
        "primary_problem",
        "value_proposition",
        "channel",
        "cta",
    }
    assert set(result["campaign_plan"]) >= {"objective", "message_angle", "cta", "next_steps"}
    assert result["approval_status"] == "pending"


def test_planner_output_includes_campaign_plan_report():
    state = {"research_result": _research_result(), "research_report": "Client Research Report\n..."}
    result = planner_agent(state)

    report = result["campaign_plan_report"]
    assert "Campaign Plan Report" in report
    assert "Next Steps" in report

    next_steps = result["campaign_plan"]["next_steps"]
    assert isinstance(next_steps, list)
    assert len(next_steps) > 0
    for item in next_steps:
        assert "action" in item
        assert "expected_impact" in item


def test_campaign_plan_report_omits_applies_to_for_single_contact():
    state = {"research_result": _research_result(), "research_report": "Client Research Report\n..."}
    result = planner_agent(state)

    assert "Applies To" not in result["campaign_plan_report"]


def test_planner_plans_once_for_a_group_of_same_industry_contacts():
    shared_research_result = _research_result()
    other_research_result = {
        **_research_result(),
        "client_profile": {"company_name": "XYZ Jewelers", "industry": "jewelry"},
    }
    state = {
        "contacts_research": [
            {
                "company": "ABC Jewelry",
                "website": None,
                "research_result": shared_research_result,
                "research_report": "Report A",
                "selected": True,
            },
            {
                "company": "XYZ Jewelers",
                "website": None,
                "research_result": other_research_result,
                "research_report": "Report B",
                "selected": True,
            },
        ],
        "current_group_index": 0,
    }

    result = planner_agent(state)

    assert "Applies To" in result["campaign_plan_report"]
    assert "ABC Jewelry" in result["campaign_plan_report"]
    assert "XYZ Jewelers" in result["campaign_plan_report"]


def test_planner_heuristic_fallback_still_produces_next_steps(monkeypatch):
    monkeypatch.setattr("app.agents.planner_agent.call_llm", lambda system_prompt, user_prompt: "not valid json")

    state = {"research_result": _research_result()}
    result = planner_agent(state)

    next_steps = result["campaign_plan"]["next_steps"]
    assert isinstance(next_steps, list)
    assert len(next_steps) > 0
    assert "Next Steps" in result["campaign_plan_report"]


def test_rejection_feedback_influences_revised_strategy():
    state = {
        "research_result": _research_result(),
        "approval_status": "edit",
        "feedback": "Target the business owner instead. Focus on customer retention.",
    }
    result = planner_agent(state)

    assert result["strategy"]["target"] == "Business owner"
    assert result["strategy"]["primary_problem"] == "customer retention"


def test_planner_handles_evidence_based_pain_points():
    """New research schema: pain_points are dicts with issue/confidence/basis,
    not bare strings. Planner's heuristic path must still work."""
    research_result = {
        **_research_result(),
        "client_profile": {"company_name": "ABC Jewelry", "industry": "jewelry"},
        "pain_points": [
            {
                "issue": "manual marketing",
                "confidence": "medium",
                "basis": ["No automated campaigns found on website"],
                "evidence_ids": ["source_0"],
            }
        ],
    }
    state = {"research_result": research_result}

    result = planner_agent(state)

    assert result["strategy"]["primary_problem"] == "manual marketing"
    assert "ABC Jewelry" in result["strategy"]["value_proposition"]
