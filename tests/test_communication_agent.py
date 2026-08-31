import app.agents.communication_agent as communication_agent_module
from app.agents.communication_agent import communication_agent, reply_node


def _state(contact_plans=None, **extra):
    return {"contact_plans": contact_plans or [], **extra}


def _contact_plans_with_assets():
    return [
        {
            "company": "ABC Jewelry",
            "campaign_assets": {"subject": "Hello", "body": "Body text"},
        }
    ]


def _contact_plans_with_mcp_campaign_ids():
    """Two group members sharing one campaign id (Campaign Agent stamps the
    same `mcp_campaign_id` on every member of a group) plus one solo member
    with its own — Communication Agent should launch exactly 2 unique ids."""
    return [
        {"company": "ABC Jewelry", "mcp_campaign_id": "camp_123"},
        {"company": "XYZ Traders", "mcp_campaign_id": "camp_123"},
        {"company": "Solo Co", "mcp_campaign_id": "camp_456"},
    ]


def _contact_plan_with_pending_step(email="jane@abc.example"):
    return {
        "company": "ABC Jewelry",
        "email": email,
        "client_profile": {"company_name": "ABC Jewelry"},
        "campaign_assets": {
            "channel": "email",
            "recipient_email": email,
            "sequence": [
                {
                    "step": 1,
                    "send_at": None,
                    "status": "pending_dispatch",
                    "template_id": "t1",
                    "template_source": "existing",
                    "subject": "Hello",
                    "body": "Body text",
                    "cta": "Book a demo",
                }
            ],
        },
    }


class FakeMCPClient:
    """Stand-in for MCPClient with canned per-method responses, so tests
    never hit the network."""

    def __init__(self, *args, **kwargs):
        self.calls = []

    def initialize(self):
        self.calls.append("initialize")
        return {"ok": True, "result": {}}

    def list_audience_options(self):
        self.calls.append("list_audience_options")
        return {"ok": True, "result": [{"audienceId": "aud1", "audienceKind": "segment"}]}

    def create_campaign(self, **arguments):
        self.calls.append(("create_campaign", arguments))
        return {"ok": True, "result": {"campaignId": "camp_123"}}

    def launch_campaign(self, campaign_id):
        self.calls.append(("launch_campaign", campaign_id))
        return {"ok": True, "result": {"status": "launched"}}

    def send_message(self, **arguments):
        self.calls.append(("send_message", arguments))
        return {"ok": True, "result": {"messageId": "msg_1"}}

    def schedule_message(self, **arguments):
        self.calls.append(("schedule_message", arguments))
        return {"ok": True, "result": {"messageId": "msg_2"}}

    def list_incoming_messages(self, **arguments):
        self.calls.append(("list_incoming_messages", arguments))
        return {"ok": True, "result": []}

    def get_message_status(self, message_id):
        self.calls.append(("get_message_status", message_id))
        return {"ok": True, "result": {"status": "delivered"}}


class FailingLaunchMCPClient(FakeMCPClient):
    def launch_campaign(self, campaign_id):
        return {"ok": False, "error": "server error"}


class FailingSendMCPClient(FakeMCPClient):
    def send_message(self, **arguments):
        return {"ok": False, "error": "provider down"}


class IncomingReplyMCPClient(FakeMCPClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._served = False

    def list_incoming_messages(self, **arguments):
        self.calls.append(("list_incoming_messages", arguments))
        if self._served:
            return {"ok": True, "result": []}
        self._served = True
        return {
            "ok": True,
            "result": [
                {
                    "message_id": "in_1",
                    "from": "jane@abc.example",
                    "channel": "email",
                    "subject": "Re: Hello",
                    "body": "not interested, please stop emailing me",
                    "timestamp": "2026-01-01T00:00:00+00:00",
                }
            ],
        }


def _clear_mcp_env(monkeypatch):
    for key in ("MCP_SERVER_URL", "MCP_JWT"):
        monkeypatch.delenv(key, raising=False)


def _set_mcp_env(monkeypatch):
    monkeypatch.setenv("MCP_SERVER_URL", "https://example.test/api/v1/mcp")
    monkeypatch.setenv("MCP_JWT", "fake-jwt")


class TestNotConfigured:
    def test_missing_server_url_and_jwt_skips(self, monkeypatch):
        _clear_mcp_env(monkeypatch)
        result = communication_agent(_state(_contact_plans_with_mcp_campaign_ids()))
        assert result["mcp_campaign"] == []


class TestGroupCampaignLaunch:
    """create_campaign now happens in campaign_agent — communication_agent
    only launches whatever `mcp_campaign_id`s are already stamped on
    contact_plans, deduped across a group's members."""

    def test_launches_each_unique_campaign_id_once(self, monkeypatch):
        _set_mcp_env(monkeypatch)
        monkeypatch.setattr(communication_agent_module, "MCPClient", FakeMCPClient)
        result = communication_agent(_state(_contact_plans_with_mcp_campaign_ids()))
        mcp_campaign = result["mcp_campaign"]
        assert {c["campaign_id"] for c in mcp_campaign} == {"camp_123", "camp_456"}
        assert all(c["status"] == "launched" for c in mcp_campaign)

    def test_no_campaign_ids_launches_nothing(self, monkeypatch):
        _set_mcp_env(monkeypatch)
        monkeypatch.setattr(communication_agent_module, "MCPClient", FakeMCPClient)
        result = communication_agent(_state(_contact_plans_with_assets()))
        assert result["mcp_campaign"] == []

    def test_launch_failure_reported_per_campaign(self, monkeypatch):
        _set_mcp_env(monkeypatch)
        monkeypatch.setattr(communication_agent_module, "MCPClient", FailingLaunchMCPClient)
        result = communication_agent(_state(_contact_plans_with_mcp_campaign_ids()))
        mcp_campaign = result["mcp_campaign"]
        assert all(c["status"] == "failed" for c in mcp_campaign)
        assert all(c["error"] == "server error" for c in mcp_campaign)


def _group_mcp_campaigns():
    return [
        {
            "audience_group_concept_id": "grp1",
            "mcp_campaign_id": "camp_123",
            "subject": "Hello Jewelry Shops",
            "status": "created",
            "error": None,
        },
        {
            "audience_group_concept_id": "grp2",
            "mcp_campaign_id": None,
            "subject": "Hello Electronics",
            "status": "failed",
            "error": "MCP error: bad request",
        },
    ]


class TestCampaignRunSummary:
    def test_success_and_create_failure_reported(self, monkeypatch):
        _set_mcp_env(monkeypatch)
        monkeypatch.setattr(communication_agent_module, "MCPClient", FakeMCPClient)
        state = _state(
            [{"company": "ABC Jewelry", "mcp_campaign_id": "camp_123"}],
            group_mcp_campaigns=_group_mcp_campaigns(),
        )
        result = communication_agent(state)
        summary = result["campaign_run_summary"]
        assert len(summary) == 2

        by_campaign_id = {s["campaign_id"]: s for s in summary if s["campaign_id"]}
        assert by_campaign_id["camp_123"]["status"] == "success"
        assert "SUCCESS" in by_campaign_id["camp_123"]["message"]

        create_failure = next(s for s in summary if s["stage"] == "create")
        assert create_failure["status"] == "failed"
        assert "Hello Electronics" in create_failure["message"]

    def test_launch_failure_reported_in_summary(self, monkeypatch):
        _set_mcp_env(monkeypatch)
        monkeypatch.setattr(communication_agent_module, "MCPClient", FailingLaunchMCPClient)
        state = _state(
            [{"company": "ABC Jewelry", "mcp_campaign_id": "camp_123"}],
            group_mcp_campaigns=[_group_mcp_campaigns()[0]],
        )
        result = communication_agent(state)
        summary = result["campaign_run_summary"]
        assert len(summary) == 1
        assert summary[0]["status"] == "failed"
        assert summary[0]["stage"] == "launch"
        assert "server error" in summary[0]["message"]

    def test_no_mcp_client_marks_launch_skipped(self, monkeypatch):
        _clear_mcp_env(monkeypatch)
        state = _state(
            [{"company": "ABC Jewelry", "mcp_campaign_id": "camp_123"}],
            group_mcp_campaigns=[_group_mcp_campaigns()[0]],
        )
        result = communication_agent(state)
        summary = result["campaign_run_summary"]
        assert summary[0]["status"] == "skipped"
        assert "not launched" in summary[0]["message"]


def _clear_smtp_env(monkeypatch):
    for key in ("SENDER_EMAIL", "SENDER_NAME", "SENDER_PHONE", "SMTP_HOST", "SMTP_PORT", "SMTP_USERNAME", "SMTP_PASSWORD"):
        monkeypatch.delenv(key, raising=False)


class TestPerContactDispatchNoMcp:
    def test_falls_back_to_smtp_when_unconfigured(self, monkeypatch):
        _clear_mcp_env(monkeypatch)
        _clear_smtp_env(monkeypatch)
        # No SMTP configured either -> send_email degrades to "skipped_no_smtp_config",
        # which this module treats as a failed attempt (bounded retries, then escalate).
        result = communication_agent(_state([_contact_plan_with_pending_step()]))
        step = result["contact_plans"][0]["campaign_assets"]["sequence"][0]
        assert step["status"] == "failed"
        assert result["pending_escalations"][0]["type"] == "send_failure"


class TestPerContactDispatchWithMcp:
    def test_dispatches_pending_step_via_mcp(self, monkeypatch):
        _set_mcp_env(monkeypatch)
        monkeypatch.setattr(communication_agent_module, "MCPClient", FakeMCPClient)
        result = communication_agent(_state([_contact_plan_with_pending_step()]))
        step = result["contact_plans"][0]["campaign_assets"]["sequence"][0]
        assert step["status"] == "sent"
        assert step["message_id"] == "msg_1"
        messages = result["contact_plans"][0]["communication"]["messages"]
        assert messages[-1]["direction"] == "outbound"
        assert messages[-1]["status"] == "sent"

    def test_send_failure_escalates_after_retries(self, monkeypatch):
        _set_mcp_env(monkeypatch)
        monkeypatch.setattr(communication_agent_module, "MCPClient", FailingSendMCPClient)
        result = communication_agent(_state([_contact_plan_with_pending_step()]))
        step = result["contact_plans"][0]["campaign_assets"]["sequence"][0]
        assert step["status"] == "failed"
        escalation = result["pending_escalations"][0]
        assert escalation["type"] == "send_failure"
        assert escalation["contact"] == "ABC Jewelry"


class TestIncomingReplies:
    def test_unsubscribe_reply_is_escalated_not_auto_sent(self, monkeypatch):
        _set_mcp_env(monkeypatch)
        monkeypatch.setattr(communication_agent_module, "MCPClient", IncomingReplyMCPClient)
        plan = _contact_plan_with_pending_step()
        plan["campaign_assets"]["sequence"][0]["status"] = "not_applicable"  # avoid outbound dispatch noise
        result = reply_node(_state([plan]))
        assert len(result["reply_actions"]) == 1
        action = result["reply_actions"][0]
        assert action["decision"] == "escalate"
        assert any(e["type"] == "reply_escalation" for e in result["pending_escalations"])

    def test_unmatched_reply_is_escalated(self, monkeypatch):
        _set_mcp_env(monkeypatch)
        monkeypatch.setattr(communication_agent_module, "MCPClient", IncomingReplyMCPClient)
        result = reply_node(_state([]))
        assert any(e["type"] == "unmatched_reply" for e in result["pending_escalations"])
