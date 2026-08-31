import json

from langgraph.types import Command

from app.agents import article_campaign_agent as article_campaign_module
from app.agents import article_writer_agent as article_writer_module
from app.agents.publisher_agent import publisher_agent
from app.api.server import (
    StartAutomationRequest,
    _build_article_request,
    _step_and_data,
    _translate_decision,
)
from app.graph.article_workflow import build_article_workflow
from app.domains.article.graph import _route_after_research
from app.agents.research_agent import _normalize_research_result


def _contact(company="ABC Jewelry", email="hello@example.com"):
    return {
        "company": company,
        "website": "https://example.com",
        "email": email,
        "rank": 1,
        "selected": True,
        "reasoning": "Strong public reputation.",
        "research_result": {
            "article_facts": {
                "price_tier": "premium",
                "founding_year": 1995,
                "certifications": [],
                "notable_facts": [],
                "unique_selling_points": [],
                "reputation": {"rating": 4.8, "review_count": 20, "source_url": "https://reviews.example.com"},
            },
            "evidence": [
                {"source_type": "official_website", "source_title": "Homepage", "url": "https://example.com"}
            ],
        },
    }


def test_article_facts_are_backfilled_when_llm_omits_them():
    normalized = _normalize_research_result({"client_profile": {}})

    assert normalized["article_facts"] == {}
    assert normalized["evidence"] == []


def test_article_writer_uses_heuristic_fallback_when_llm_json_is_invalid(monkeypatch):
    monkeypatch.setattr(article_writer_module, "call_llm", lambda system, prompt: "not json")

    result = article_writer_module.article_writer_agent(
        {"campaign_request": {"query": "jewelry stores in Kathmandu"}, "contacts_research": [_contact()]}
    )

    assert result["article_draft"]["sections"][0]["company"] == "ABC Jewelry"
    assert result["article_headline"] == "Top 1 Jewelry Stores in Kathmandu"
    assert result["article_body"].startswith("# Top 1 Jewelry Stores in Kathmandu")


def test_publisher_writes_markdown_and_returns_public_identity(monkeypatch, tmp_path):
    monkeypatch.setattr("app.agents.publisher_agent.ARTICLES_DIR", tmp_path)

    result = publisher_agent(
        {"article_headline": "Top Jewelry Stores", "article_body": "# Top Jewelry Stores\n\nIntro."}
    )

    output = tmp_path / "top-jewelry-stores.md"
    assert output.exists()
    assert "title: 'Top Jewelry Stores'" in output.read_text(encoding="utf-8")
    assert result["published_article_id"] == "top-jewelry-stores"
    assert result["published_article_url"].endswith("/top-jewelry-stores")


def test_article_campaign_creates_pending_email_dispatch(monkeypatch):
    monkeypatch.setattr(
        article_campaign_module,
        "call_llm",
        lambda system, prompt: json.dumps({"subject": "You are featured", "body": "<p>Congratulations.</p>"}),
    )

    result = article_campaign_module.article_campaign_agent(
        {
            "campaign_request": {"query": "jewelry stores in Kathmandu"},
            "contacts_research": [_contact()],
            "article_headline": "Top Jewelry Stores",
            "published_article_url": "https://articles.example.com/top-jewelry-stores",
        }
    )

    step = result["contact_plans"][0]["campaign_assets"]["sequence"][0]
    assert step["status"] == "pending_dispatch"
    assert step["subject"] == "You are featured"


def test_article_graph_contains_article_nodes_and_no_campaign_nodes():
    graph = build_article_workflow()
    nodes = set(graph.get_graph().nodes)
    assert {"article_writer", "article_approval", "publisher", "article_campaign", "article_email_review"} <= nodes
    assert not {"planner", "human_approval", "campaign", "campaign_type_review", "email_review", "schedule_review"} & nodes
    assert _route_after_research({"campaign_request": {"deliverables": ["article"]}}) == "article_writer"
    assert _route_after_research({"campaign_request": {}}) == "article_writer"


def test_article_api_request_and_decision_translation():
    request = _build_article_request(StartAutomationRequest(query="cafes in Kathmandu"))
    assert request["deliverables"] == ["article"]

    review_step, review_data = _step_and_data(
        {"headline": "Top Cafes", "body": "...", "sources": [], "decision_options": {}}
    )
    assert review_step == "article_review"
    assert review_data["headline"] == "Top Cafes"
    assert _translate_decision("article_review", "edit", {"feedback": "Shorten it"}, {}) == {
        "approval_status": "edit",
        "feedback": "Shorten it",
    }
    assert _translate_decision("article_email_review", "approve", {}, {}) == {"email_decision": "approved"}
