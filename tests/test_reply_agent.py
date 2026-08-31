from app.agents.reply_agent import _classify_intent_heuristic, _search_product_knowledge, reply_agent


def _contact_plan():
    return {
        "company": "ABC Jewelry",
        "client_profile": {"company_name": "ABC Jewelry", "contact_name": "Jane", "industry": "jewelry"},
        "strategy": {"value_proposition": "Automate manual marketing"},
    }


def _products():
    return [
        {
            "product_id": "growth_suite",
            "name": "Growth Suite",
            "description": "Marketing automation platform",
            "features": ["email campaigns", "sms campaigns"],
            "problems_solved": ["manual marketing"],
            "packages": [{"name": "managed", "description": "Fully managed campaigns"}],
        }
    ]


class TestClassifyIntentHeuristic:
    def test_unsubscribe(self):
        assert _classify_intent_heuristic("please unsubscribe me")["intent"] == "unsubscribe"

    def test_out_of_office(self):
        assert _classify_intent_heuristic("I am out of office until Monday")["intent"] == "out_of_office"

    def test_objection(self):
        assert _classify_intent_heuristic("not interested, thanks")["intent"] == "objection"

    def test_question(self):
        result = _classify_intent_heuristic("what's your pricing?")
        assert result["intent"] == "question"
        assert result["is_product_related"] is True

    def test_interested(self):
        assert _classify_intent_heuristic("sounds good, tell me more")["intent"] == "interested"

    def test_unknown(self):
        assert _classify_intent_heuristic("ok")["intent"] == "unknown"


class TestSearchProductKnowledge:
    def test_matches_on_feature_keyword(self):
        matches = _search_product_knowledge("do you support email campaigns?", _products())
        assert len(matches) == 1
        assert matches[0]["product_id"] == "growth_suite"

    def test_no_match_returns_empty(self):
        assert _search_product_knowledge("completely unrelated text", _products()) == []


class TestReplyAgent:
    def test_unsubscribe_escalates(self):
        message = {"message_id": "m1", "body": "please unsubscribe me from this list"}
        result = reply_agent(message, _contact_plan(), {"reply_actions": [], "llm_warnings": []})
        action = result["reply_actions"][0]
        assert action["decision"] == "escalate"
        assert action["intent"] == "unsubscribe"
        assert action["reply_body"] is None

    def test_unknown_non_product_reply_escalates(self):
        message = {"message_id": "m2", "body": "hmm ok"}
        result = reply_agent(message, _contact_plan(), {"reply_actions": [], "llm_warnings": []})
        action = result["reply_actions"][0]
        assert action["decision"] == "escalate"
        assert action["escalation_reason"] is not None

    def test_llm_warning_recorded_under_stub_provider(self):
        message = {"message_id": "m3", "body": "what features do you offer?"}
        result = reply_agent(message, _contact_plan(), {"reply_actions": [], "llm_warnings": []})
        assert len(result["llm_warnings"]) == 1
        assert "Reply analysis" in result["llm_warnings"][0]

    def test_appends_to_existing_reply_actions(self):
        state = {"reply_actions": [{"existing": True}], "llm_warnings": []}
        message = {"message_id": "m4", "body": "please unsubscribe"}
        result = reply_agent(message, _contact_plan(), state)
        assert len(result["reply_actions"]) == 2
        assert result["reply_actions"][0] == {"existing": True}
