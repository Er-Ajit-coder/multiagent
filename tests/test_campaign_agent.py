import app.agents.campaign_agent as campaign_agent_module
import app.tools.campaign_tools as campaign_tools
from app.agents.campaign_agent import _build_sequence_steps, _run_campaign_for_one, campaign_agent
from app.tools.campaign_tools import compute_sequence_offsets


def _isolate_templates_dir(monkeypatch, tmp_path):
    """Point template storage at a scratch dir so tests don't read/write
    real templates under app/templates/ or leak state between tests."""
    monkeypatch.setattr(campaign_tools, "TEMPLATES_DIR", tmp_path / "templates")


def _strategy(channel: str = "Email") -> dict:
    return {
        "target": "Business owner",
        "primary_problem": "manual marketing",
        "value_proposition": "Automate manual marketing",
        "channel": channel,
        "cta": "Book a demo",
    }


def _campaign_plan(next_steps=None) -> dict:
    plan = {"objective": "Generate product demo", "message_angle": "Reduce manual marketing", "cta": "Book a demo"}
    if next_steps is not None:
        plan["next_steps"] = next_steps
    return plan


def _client_profile() -> dict:
    return {"company_name": "ABC Jewelry", "industry": "jewelry", "contact_name": "Jane"}


class TestBuildSequenceSteps:
    def test_uses_next_steps_when_present(self):
        next_steps = [
            {"step": 1, "action": "Intro", "expected_impact": "Awareness"},
            {"step": 2, "action": "Nudge", "expected_impact": "Engagement"},
        ]
        steps = _build_sequence_steps(_campaign_plan(next_steps))
        assert [s["step"] for s in steps] == [1, 2]
        assert steps[0]["action"] == "Intro"
        assert steps[1]["expected_impact"] == "Engagement"

    def test_synthesizes_default_when_missing(self):
        steps = _build_sequence_steps(_campaign_plan(next_steps=None))
        assert len(steps) == 3
        assert [s["step"] for s in steps] == [1, 2, 3]

    def test_synthesizes_default_when_empty(self):
        steps = _build_sequence_steps(_campaign_plan(next_steps=[]))
        assert len(steps) == 3


class TestComputeSequenceOffsets:
    def test_length_one(self):
        assert compute_sequence_offsets(1) == [0]

    def test_length_three_matches_default(self):
        assert compute_sequence_offsets(3) == [0, 3, 7]

    def test_length_five_extends_sanely(self):
        offsets = compute_sequence_offsets(5)
        assert offsets[:3] == [0, 3, 7]
        assert offsets == sorted(offsets)
        assert len(offsets) == 5

    def test_zero_or_negative_returns_empty(self):
        assert compute_sequence_offsets(0) == []
        assert compute_sequence_offsets(-1) == []


class TestRunCampaignForOneEmail:
    def test_sequence_shape_and_statuses(self, monkeypatch, tmp_path):
        _isolate_templates_dir(monkeypatch, tmp_path)
        monkeypatch.setattr(campaign_agent_module, "ENABLE_CAMPAIGN_SEQUENCING", True)
        result = _run_campaign_for_one(
            _strategy("Email"), _campaign_plan(), _client_profile(), email="jane@abc.example"
        )

        sequence = result["sequence"]
        assert len(sequence) == 3
        assert sequence[0]["status"] == "pending_dispatch"
        assert sequence[0]["send_at"] is not None
        for step in sequence[1:]:
            assert step["status"] == "pending_dispatch"
            assert step["send_at"] is not None

        send_ats = [step["send_at"] for step in sequence[1:]]
        assert send_ats == sorted(send_ats)

    def test_flat_fields_mirror_first_step(self, monkeypatch, tmp_path):
        _isolate_templates_dir(monkeypatch, tmp_path)
        result = _run_campaign_for_one(
            _strategy("Email"), _campaign_plan(), _client_profile(), email="jane@abc.example"
        )
        first = result["sequence"][0]
        assert result["template_id"] == first["template_id"]
        assert result["template_source"] == first["template_source"]
        assert result["subject"] == first["subject"]
        assert result["body"] == first["body"]
        assert result["cta"] == first["cta"]
        assert result["send_status"] == first["status"]

    def test_single_step_when_sequencing_disabled_by_default(self, monkeypatch, tmp_path):
        _isolate_templates_dir(monkeypatch, tmp_path)
        result = _run_campaign_for_one(
            _strategy("Email"), _campaign_plan(), _client_profile(), email="jane@abc.example"
        )
        assert len(result["sequence"]) == 1
        assert result["sequence"][0]["status"] == "pending_dispatch"
        assert result["sequence"][0]["send_at"] is not None

    def test_no_email_skips_send(self, monkeypatch, tmp_path):
        _isolate_templates_dir(monkeypatch, tmp_path)
        result = _run_campaign_for_one(_strategy("Email"), _campaign_plan(), _client_profile(), email=None)
        assert result["send_status"] == "skipped_no_email"
        assert all(step["status"] == "skipped_no_email" for step in result["sequence"])

    def test_step_templates_reused_on_second_run(self, monkeypatch, tmp_path):
        _isolate_templates_dir(monkeypatch, tmp_path)
        monkeypatch.setattr(campaign_agent_module, "ENABLE_CAMPAIGN_SEQUENCING", True)
        monkeypatch.setattr(campaign_agent_module, "ENABLE_TEMPLATE_REUSE", True)
        strategy, plan, profile = _strategy("Email"), _campaign_plan(), _client_profile()

        first_result = _run_campaign_for_one(strategy, plan, profile, email="jane@abc.example")
        assert first_result["sequence"][0]["template_source"] == "generated"
        assert first_result["sequence"][1]["template_source"] == "generated"
        assert first_result["sequence"][0]["template_id"] != first_result["sequence"][1]["template_id"]

        second_result = _run_campaign_for_one(strategy, plan, profile, email="jane@abc.example")
        assert all(step["template_source"] == "existing" for step in second_result["sequence"])
        assert second_result["sequence"][0]["template_id"] == first_result["sequence"][0]["template_id"]
        assert second_result["sequence"][1]["template_id"] == first_result["sequence"][1]["template_id"]


class TestRunCampaignForOneNonEmail:
    def test_sms_channel_single_not_applicable_entry(self, monkeypatch, tmp_path):
        _isolate_templates_dir(monkeypatch, tmp_path)
        monkeypatch.setattr(
            campaign_agent_module,
            "call_llm",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not call LLM for non-email channel")),
        )
        result = _run_campaign_for_one(
            _strategy("SMS"), _campaign_plan(), _client_profile(), phone="+1-555-0100"
        )
        assert len(result["sequence"]) == 1
        step = result["sequence"][0]
        assert step["status"] == "not_applicable"
        assert step["template_source"] == "unsupported_channel"
        assert step["subject"] is None
        assert step["body"] is None
        assert step["cta"] is None
        assert result["send_status"] == "not_applicable"
        assert (tmp_path / "templates" / "sms").exists() is False

    def test_social_channel_single_not_applicable_entry(self, monkeypatch, tmp_path):
        _isolate_templates_dir(monkeypatch, tmp_path)
        monkeypatch.setattr(
            campaign_agent_module,
            "call_llm",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not call LLM for non-email channel")),
        )
        result = _run_campaign_for_one(
            _strategy("Social media"), _campaign_plan(), _client_profile()
        )
        assert len(result["sequence"]) == 1
        step = result["sequence"][0]
        assert step["status"] == "not_applicable"
        assert step["template_source"] == "unsupported_channel"
        assert step["subject"] is None
        assert step["body"] is None


class TestCampaignDetailsGrounding:
    def test_get_product_resolves_marketing_platform_campaign_details(self):
        from app.knowledge.products import get_product, load_products

        product_ids = [p["product_id"] for p in load_products()]
        marketing_id = next(pid for pid in product_ids if "marketing_platform" in pid)
        product = get_product(marketing_id)
        assert product is not None
        spec = product["campaign_details"]["regular_campaign_email_template"]
        assert spec["email_body"]["placeholders"] == [
            "{{contact_first_name}}",
            "{{company_name}}",
            "{{landing_page_url}}",
            "{{sender_name}}",
        ]

    def test_get_product_returns_none_for_unknown_id(self):
        from app.knowledge.products import get_product

        assert get_product("does_not_exist") is None
        assert get_product(None) is None

    def test_prompt_is_grounded_when_spec_present(self):
        from app.knowledge.products import get_product, load_products
        from app.prompts.campaign_prompt import build_template_generation_prompt

        product_ids = [p["product_id"] for p in load_products()]
        marketing_id = next(pid for pid in product_ids if "marketing_platform" in pid)
        spec = get_product(marketing_id)["campaign_details"]["regular_campaign_email_template"]

        prompt = build_template_generation_prompt(
            _strategy("Email"), _campaign_plan(), "jewelry_business_owner", email_template_spec=spec,
        )
        assert "{{contact_first_name}}" in prompt
        assert "{{landing_page_url}}" in prompt
        assert "SMS" in prompt  # content constraint mentions not to reference SMS
        # placeholder list line should not carry the old generic placeholders
        placeholder_line = next(line for line in prompt.splitlines() if "{{company_name}}" in line)
        assert "{{industry}}" not in placeholder_line
        assert "{{pain_point}}" not in placeholder_line

    def test_prompt_falls_back_to_generic_when_spec_absent(self):
        from app.prompts.campaign_prompt import APPROVED_PLACEHOLDERS, build_template_generation_prompt

        prompt = build_template_generation_prompt(
            _strategy("Email"), _campaign_plan(), "jewelry_business_owner", email_template_spec=None,
        )
        for placeholder in APPROVED_PLACEHOLDERS:
            assert placeholder in prompt

    def test_variables_include_contact_first_name_landing_page_and_sender_name(self, monkeypatch, tmp_path):
        _isolate_templates_dir(monkeypatch, tmp_path)
        import app.tools.campaign_tools as campaign_tools

        fixed_template = {
            "template_id": "fixed",
            "channel": "email",
            "customer_type": "x",
            "campaign_goal": "campaign",
            "step": 1,
            "subject": "Hi {{contact_first_name}}",
            "body": "{{contact_first_name}} {{landing_page_url}} {{sender_name}}",
            "cta": "Reply",
            "placeholder_schema_version": campaign_tools.CURRENT_PLACEHOLDER_SCHEMA_VERSION,
        }
        monkeypatch.setattr(campaign_agent_module, "find_template", lambda *a, **k: fixed_template)

        strategy = _strategy("Email")
        strategy["product"] = "does_not_exist"  # no product match -> landing_page_url stays empty, no crash
        result = _run_campaign_for_one(
            strategy,
            _campaign_plan(),
            {"company_name": "ABC Jewelry", "industry": "jewelry", "contact_name": "Ram Sharma"},
            email="ram@abc.example",
            sender_details={"sender_name": "Alex"},
        )
        assert result["subject"] == "Hi Ram"
        assert result["body"] == "Ram  Alex"


def _plan(company: str, audience_group_concept_id: str | None, email: str = "jane@abc.example") -> dict:
    return {
        "company": company,
        "email": email,
        "phone": None,
        "client_profile": {"company_name": company, "industry": "jewelry", "contact_name": "Jane"},
        "strategy": _strategy("Email"),
        "campaign_plan": _campaign_plan(),
        "campaign_start_at": None,
        "audience_group_concept_id": audience_group_concept_id,
    }


class FakeMCPClient:
    def __init__(self, *args, **kwargs):
        self.calls = []

    def initialize(self):
        self.calls.append("initialize")
        return {"ok": True, "result": {}}

    def list_audience_options(self):
        self.calls.append("list_audience_options")
        return {"ok": True, "result": {"success": True, "data": []}}

    def list_campaigns(self):
        self.calls.append("list_campaigns")
        return {"ok": True, "result": {"success": True, "count": 0, "data": []}}

    def create_campaign(self, **arguments):
        self.calls.append(("create_campaign", arguments))
        return {"ok": True, "result": {"campaignId": f"camp_{arguments['audienceId']}"}}


def _set_mcp_env(monkeypatch):
    monkeypatch.setenv("MCP_SERVER_URL", "https://example.test/api/v1/mcp")
    monkeypatch.setenv("MCP_JWT", "fake-jwt")


def _clear_mcp_env(monkeypatch):
    monkeypatch.delenv("MCP_SERVER_URL", raising=False)
    monkeypatch.delenv("MCP_JWT", raising=False)


class TestCampaignAgentMcpInformational:
    """create_campaign no longer happens in campaign_agent — that moved to
    `campaign_confirm_node` (app/graph/workflow.py), gated by a per-group
    human confirmation. This node only does the one-time informational
    initialize()/list_audience_options()/list_campaigns() calls and resets
    the confirm loop's index."""

    def test_never_calls_create_campaign(self, monkeypatch, tmp_path):
        _isolate_templates_dir(monkeypatch, tmp_path)
        _set_mcp_env(monkeypatch)
        fake_client = FakeMCPClient()
        monkeypatch.setattr(campaign_agent_module, "MCPClient", lambda *a, **k: fake_client)

        state = {
            "contact_plans": [
                _plan("ABC Jewelry", "grp1"),
                _plan("XYZ Traders", "grp1"),
                _plan("Solo Co", "grp2"),
            ]
        }
        result = campaign_agent(state)

        assert "initialize" in fake_client.calls
        assert "list_audience_options" in fake_client.calls
        assert "list_campaigns" in fake_client.calls
        assert not any(isinstance(c, tuple) and c[0] == "create_campaign" for c in fake_client.calls)

        assert "mcp_campaign_id" not in result["contact_plans"][0]
        assert "group_mcp_campaigns" not in result
        assert result["current_campaign_group_index"] == 0
        assert result["mcp_audience_options"] == {"success": True, "data": []}

    def test_mcp_not_configured_skips_entirely(self, monkeypatch, tmp_path):
        _isolate_templates_dir(monkeypatch, tmp_path)
        _clear_mcp_env(monkeypatch)

        state = {"contact_plans": [_plan("ABC Jewelry", "grp1")]}
        result = campaign_agent(state)

        assert result["mcp_audience_options"] is None
        assert result["current_campaign_group_index"] == 0
