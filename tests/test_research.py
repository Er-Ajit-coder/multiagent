import json

import pytest

from app.agents.research_agent import REQUIRED_RESEARCH_KEYS, research_agent
from app.tools import contact_store
from app.tools.research_tools import (
    discover_important_pages,
    discover_team_page,
    enrich_contact,
    extract_team_members,
    generate_search_queries,
    is_leadership_title,
    research_company,
    search_candidate_contacts,
)


@pytest.fixture(autouse=True)
def _stub_web(monkeypatch, tmp_path):
    """Keep tests offline/deterministic instead of hitting real websites/search."""
    monkeypatch.setattr(
        "app.tools.research_tools.fetch_url_text",
        lambda url: "Example Co. sells widgets to local businesses." if url else None,
    )
    monkeypatch.setattr("app.tools.research_tools.extract_links", lambda url: [])
    monkeypatch.setattr("app.tools.research_tools.fetch_url_html", lambda url, timeout=None: None)
    monkeypatch.setattr("app.tools.research_tools.find_social_links", lambda url: {})
    monkeypatch.setattr("app.tools.research_tools.find_linkedin_profile", lambda name, kind="company": None)
    monkeypatch.setenv("SEARCH_PROVIDER", "stub")
    # Contact persistence writes to disk as a side effect of research_agent —
    # redirect it into a throwaway directory so tests don't pollute the repo.
    monkeypatch.setattr("app.tools.contact_store.CONTACTS_DIR", tmp_path)


def _fake_candidates_with_emails(n: int, *, domain: str = "example.com", start: int = 1) -> list[dict]:
    return [
        {
            "company": f"Company {i}",
            "website": f"https://company{i}.{domain}",
            "location": "Kathmandu",
            "industry": "jewelry stores",
            "snippet": "",
            "email": f"contact{i}@company{i}.{domain}",
            "phone": None,
        }
        for i in range(start, start + n)
    ]


def test_lead_generation_mode_selects_requested_count(monkeypatch):
    monkeypatch.setattr(
        "app.agents.research_agent.search_candidate_contacts",
        lambda query, limit: _fake_candidates_with_emails(3),
    )

    state = {
        "campaign_request": {
            "query": "jewelry stores in Kathmandu",
            "number_of_contacts": 3,
            "goal": "Sell our marketing platform",
        }
    }

    result = research_agent(state)

    assert result["lead_generation"]["number_of_contacts"] == 3
    assert result["lead_generation"]["contacts_with_valid_emails"] == 3
    assert result["lead_generation"]["contacts_found"] >= 3
    assert len(result["ranked_contacts"]) == 3
    assert "research_result" in result
    for key in REQUIRED_RESEARCH_KEYS:
        assert key in result["research_result"]


def test_lead_generation_mode_dedupes_duplicate_emails(monkeypatch):
    duplicate = _fake_candidates_with_emails(1)[0]

    def fake_search(query, limit):
        # Two different businesses sharing the same email address, plus one
        # unique one — only the unique email should count.
        return [
            duplicate,
            {**duplicate, "company": "Different Company", "website": "https://different.example.com"},
            _fake_candidates_with_emails(1, start=2)[0],
        ]

    monkeypatch.setattr("app.agents.research_agent.search_candidate_contacts", fake_search)

    state = {
        "campaign_request": {
            "query": "jewelry stores in Kathmandu",
            "number_of_contacts": 5,
            "goal": "Sell our marketing platform",
        }
    }

    result = research_agent(state)

    assert result["lead_generation"]["contacts_with_valid_emails"] == 2
    assert result["lead_generation"]["contacts_found"] == 3


def test_lead_generation_mode_excludes_invalid_email_format(monkeypatch):
    def fake_search(query, limit):
        return [
            {
                "company": "Bad Email Co",
                "website": "https://bademail.example.com",
                "location": "Kathmandu",
                "industry": "jewelry stores",
                "snippet": "",
                "email": "not-an-email",
                "phone": None,
            },
            *_fake_candidates_with_emails(1, start=2),
        ]

    monkeypatch.setattr("app.agents.research_agent.search_candidate_contacts", fake_search)

    state = {
        "campaign_request": {
            "query": "jewelry stores in Kathmandu",
            "number_of_contacts": 5,
            "goal": "Sell our marketing platform",
        }
    }

    result = research_agent(state)

    assert result["lead_generation"]["contacts_with_valid_emails"] == 1
    companies = {cr["company"] for cr in result["contacts_research"]}
    assert "Bad Email Co" not in companies


def test_lead_generation_mode_reports_shortfall_without_padding(monkeypatch):
    monkeypatch.setattr(
        "app.agents.research_agent.search_candidate_contacts",
        lambda query, limit: _fake_candidates_with_emails(2),
    )
    # No LLM provider configured in tests -> call_llm falls back to a stub
    # response that _suggest_nearby_location can't parse, so expansion stops
    # immediately rather than looping forever.

    state = {
        "campaign_request": {
            "query": "jewelry stores in Kathmandu",
            "number_of_contacts": 5,
            "goal": "Sell our marketing platform",
        }
    }

    result = research_agent(state)

    assert result["lead_generation"]["number_of_contacts"] == 5
    assert result["lead_generation"]["contacts_with_valid_emails"] == 2
    assert len(result["contacts_research"]) == 2
    assert any("requested 5" in w for w in result["llm_warnings"])
    assert "Contacts with valid emails: 2" in result["research_report"]


def test_lead_generation_mode_expands_to_nearby_area_when_short(monkeypatch):
    calls = []

    def fake_search(query, limit):
        calls.append(query)
        if "Kathmandu" in query:
            return _fake_candidates_with_emails(1)
        return _fake_candidates_with_emails(2, start=10)

    def fake_call_llm(system_prompt, user_prompt):
        return json.dumps({"locations": ["Lalitpur"]})

    monkeypatch.setattr("app.agents.research_agent.search_candidate_contacts", fake_search)
    monkeypatch.setattr("app.agents.research_agent.call_llm", fake_call_llm)

    state = {
        "campaign_request": {
            "query": "jewelry stores in Kathmandu",
            "number_of_contacts": 3,
            "goal": "Sell our marketing platform",
        }
    }

    result = research_agent(state)

    assert any("Lalitpur" in q for q in calls)
    assert result["lead_generation"]["contacts_with_valid_emails"] == 3
    assert result["lead_generation"]["locations_searched"] == ["Kathmandu", "Lalitpur"]


def test_specific_contacts_mode_produces_single_profile():
    state = {
        "campaign_request": {
            "contacts": [{"company_name": "ABC Jewelry", "website": "https://example.com"}],
            "goal": "Sell our marketing platform",
        }
    }

    result = research_agent(state)

    assert "lead_generation" not in result
    assert len(result["ranked_contacts"]) == 1
    assert result["ranked_contacts"][0]["company"] == "ABC Jewelry"
    assert result["contacts"][0]["website_content"] == (
        "Example Co. sells widgets to local businesses."
    )
    assert result["contacts"][0]["has_website"] is True
    assert "research_report" in result
    assert "Client Research Report" in result["research_report"]


def test_search_candidate_contacts_passes_fanout_true_to_search_web(monkeypatch):
    calls = []

    def _fake_search_web(query, max_results=5, *, fanout=False):
        calls.append({"query": query, "max_results": max_results, "fanout": fanout})
        return []

    monkeypatch.setattr("app.tools.research_tools.search_web", _fake_search_web)

    search_candidate_contacts("jewelry stores in Kathmandu", 10)

    assert len(calls) == 1
    assert calls[0]["fanout"] is True


def test_raises_clear_error_when_no_query_or_contacts():
    state = {"campaign_request": {"goal": "Sell our marketing platform"}}

    with pytest.raises(RuntimeError, match="nothing to research"):
        research_agent(state)


def test_specific_contacts_mode_works_with_company_name_only():
    state = {
        "campaign_request": {
            "contacts": [{"company_name": "Hotel Himalaya"}],
            "goal": "Sell our marketing platform",
        }
    }

    result = research_agent(state)

    assert result["ranked_contacts"][0]["company"] == "Hotel Himalaya"
    for key in REQUIRED_RESEARCH_KEYS:
        assert key in result["research_result"]


def test_specific_contacts_mode_researches_a_batch_of_companies():
    state = {
        "campaign_request": {
            "contacts": [
                {"company_name": "Company One", "website": "https://one.example.com"},
                {"company_name": "Company Two", "email": "info@two.example.com"},
            ],
            "goal": "Sell our marketing platform",
        }
    }

    result = research_agent(state)

    companies = {c["company"] for c in result["ranked_contacts"]}
    assert companies == {"Company One", "Company Two"}
    saved_files = list(contact_store.CONTACTS_DIR.glob("*.json"))
    assert len(saved_files) == 2


def test_specific_contacts_mode_preserves_input_email_on_resave():
    first_run = {
        "campaign_request": {
            "contacts": [{"company_name": "Preserve Co", "email": "keep@preserve.example.com"}],
            "goal": "Sell our marketing platform",
        }
    }
    research_agent(first_run)

    second_run = {
        "campaign_request": {
            "contacts": [{"company_name": "Preserve Co"}],
            "goal": "Sell our marketing platform",
        }
    }
    research_agent(second_run)

    saved = contact_store.load_contact("Preserve Co")
    assert saved["email"] == "keep@preserve.example.com"


def test_goal_auto_derived_from_product_knowledge_when_omitted():
    state = {
        "campaign_request": {
            "contacts": [{"company_name": "No Goal Co"}],
        }
    }

    result = research_agent(state)

    assert "research_result" in result


def _fake_deep_research_json(company: str, pain_point: str) -> str:
    return json.dumps(
        {
            "client_profile": {
                "company_name": company,
                "website": None,
                "industry": None,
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
                {"issue": pain_point, "confidence": "high", "basis": [], "evidence_ids": []}
            ],
            "opportunities": [],
            "competitors": [],
            "decision_makers": [],
            "evidence": [],
            "unknowns": [],
        }
    )


def _company_in_prompt(user_prompt: str, companies: list[str]) -> str:
    for company in companies:
        if company in user_prompt:
            return company
    return "Unknown"


def test_specific_contacts_reports_are_not_merged_across_companies(monkeypatch):
    companies = ["Alpha Co", "Beta Co"]

    def fake_call_llm(system_prompt, user_prompt):
        company = _company_in_prompt(user_prompt, companies)
        return _fake_deep_research_json(company, f"{company} unique pain point")

    monkeypatch.setattr("app.agents.research_agent.call_llm", fake_call_llm)

    state = {
        "campaign_request": {
            "contacts": [{"company_name": "Alpha Co"}, {"company_name": "Beta Co"}],
            "goal": "Sell our marketing platform",
        }
    }
    result = research_agent(state)
    report = result["research_report"]

    assert report.count("CONTACT: Alpha Co") == 1
    assert report.count("CONTACT: Beta Co") == 1
    alpha_section = report.split("CONTACT: Beta Co")[0]
    assert "Alpha Co unique pain point" in alpha_section
    assert "Beta Co unique pain point" not in alpha_section
    # research_result (Planner-facing) reflects only the primary contact, not a union.
    assert result["research_result"]["pain_points"] == [
        {"issue": "Alpha Co unique pain point", "confidence": "high", "basis": [], "evidence_ids": []}
    ]


def test_choose_top_contacts_number_selects_top_n_via_llm_ranking(monkeypatch):
    companies = ["Alpha Co", "Beta Co", "Gamma Co"]

    def fake_call_llm(system_prompt, user_prompt):
        if "ranking" in user_prompt.lower():
            return json.dumps(
                [
                    {"company": "Alpha Co", "rank": 2, "score": 0.4, "reasoning": "less fit"},
                    {"company": "Beta Co", "rank": 1, "score": 0.9, "reasoning": "best fit"},
                    {"company": "Gamma Co", "rank": 3, "score": 0.2, "reasoning": "poor fit"},
                ]
            )
        company = _company_in_prompt(user_prompt, companies)
        return _fake_deep_research_json(company, f"{company} pain point")

    monkeypatch.setattr("app.agents.research_agent.call_llm", fake_call_llm)

    state = {
        "campaign_request": {
            "contacts": [{"company_name": c} for c in companies],
            "choose_top_contacts_number": 1,
            "goal": "Sell our marketing platform",
        }
    }
    result = research_agent(state)

    assert result["selection_meta"] == {"researched_count": 3, "requested_top": 1, "selected_count": 1}
    selected = [c["company"] for c in result["ranked_contacts"] if c["selected"]]
    assert selected == ["Beta Co"]
    assert result["research_result"]["client_profile"]["company_name"] == "Beta Co"


def test_choose_top_contacts_number_falls_back_to_input_order_on_malformed_ranking(monkeypatch):
    companies = ["Alpha Co", "Beta Co"]

    def fake_call_llm(system_prompt, user_prompt):
        if "ranking" in user_prompt.lower():
            return "not valid json"
        company = _company_in_prompt(user_prompt, companies)
        return _fake_deep_research_json(company, f"{company} pain point")

    monkeypatch.setattr("app.agents.research_agent.call_llm", fake_call_llm)

    state = {
        "campaign_request": {
            "contacts": [{"company_name": c} for c in companies],
            "choose_top_contacts_number": 1,
            "goal": "Sell our marketing platform",
        }
    }
    result = research_agent(state)

    assert result["selection_meta"]["selected_count"] == 1
    selected = [c["company"] for c in result["ranked_contacts"] if c["selected"]]
    assert selected == ["Alpha Co"]


def test_choose_top_contacts_number_omitted_keeps_everyone_selected(monkeypatch):
    companies = ["Alpha Co", "Beta Co"]

    def fake_call_llm(system_prompt, user_prompt):
        company = _company_in_prompt(user_prompt, companies)
        return _fake_deep_research_json(company, f"{company} pain point")

    monkeypatch.setattr("app.agents.research_agent.call_llm", fake_call_llm)

    state = {
        "campaign_request": {
            "contacts": [{"company_name": c} for c in companies],
            "goal": "Sell our marketing platform",
        }
    }
    result = research_agent(state)

    assert "selection_meta" not in result
    assert all(c["selected"] for c in result["ranked_contacts"])


def test_targeted_reanalyze_only_touches_the_specified_contact(monkeypatch):
    companies = ["Alpha Co", "Beta Co"]

    def fake_call_llm(system_prompt, user_prompt):
        company = _company_in_prompt(user_prompt, companies)
        return _fake_deep_research_json(company, f"{company} reanalyzed pain point")

    monkeypatch.setattr("app.agents.research_agent.call_llm", fake_call_llm)

    existing_contacts_research = [
        {
            "company": "Alpha Co",
            "website": None,
            "lead_score": 0.5,
            "research_result": {"client_profile": {"company_name": "Alpha Co"}, "pain_points": []},
            "research_report": "OLD REPORT for Alpha",
            "selected": True,
        },
        {
            "company": "Beta Co",
            "website": None,
            "lead_score": 0.5,
            "research_result": {"client_profile": {"company_name": "Beta Co"}, "pain_points": []},
            "research_report": "OLD REPORT for Beta",
            "selected": True,
        },
    ]
    state = {
        "campaign_request": {
            "contacts": [{"company_name": "Alpha Co"}, {"company_name": "Beta Co"}],
            "goal": "Sell our marketing platform",
        },
        "contacts_research": existing_contacts_research,
        "current_group_index": 1,
        "contact_plans": [{"company": "Alpha Co"}],
        "reanalyze_group_index": 0,
    }

    result = research_agent(state)

    assert result["reanalyze_group_index"] is None
    assert result["reanalysis_notes"] == ""
    # current_group_index/contact_plans are left untouched (omitted from
    # the return) so the planner/approval loop resumes exactly where it was.
    assert "current_group_index" not in result
    assert "contact_plans" not in result

    updated = result["contacts_research"]
    assert updated[0]["company"] == "Alpha Co"
    assert "Alpha Co reanalyzed pain point" in updated[0]["research_result"]["pain_points"][0]["issue"]
    assert updated[1] == existing_contacts_research[1]


def test_enrich_contact_does_not_fabricate_signals(monkeypatch):
    monkeypatch.setattr("app.tools.research_tools.fetch_url_text", lambda url: None)

    enriched = enrich_contact({"company": "No Site Co", "website": "https://unreachable.example.invalid"})

    assert enriched["has_website"] is False
    assert enriched["website_content"] is None
    assert enriched["employee_count_estimate"] is None
    assert enriched["has_social_presence"] is None
    assert enriched["email"] is None
    assert enriched["phone"] is None


def test_enrich_contact_extracts_email_and_phone_from_homepage_text(monkeypatch):
    monkeypatch.setattr(
        "app.tools.research_tools.fetch_url_text",
        lambda url: "Contact us at info@acme.example.com or call +1 415-555-0100 today.",
    )

    enriched = enrich_contact({"company": "Acme", "website": "https://acme.example.com"})

    assert enriched["email"] == "info@acme.example.com"
    assert enriched["phone"] == "+1 415-555-0100"


def test_enrich_contact_falls_back_to_contact_page_for_missing_email(monkeypatch):
    def fake_fetch_url_text(url):
        if url == "https://acme.example.com/contact":
            return "Reach the team at sales@acme.example.com."
        return "Welcome to Acme, we build great things."

    monkeypatch.setattr("app.tools.research_tools.fetch_url_text", fake_fetch_url_text)
    monkeypatch.setattr("app.tools.research_tools.extract_links", lambda url: [])
    monkeypatch.setattr(
        "app.tools.research_tools.fetch_url_html",
        lambda url, timeout=None: ("<html>" + "x" * 600 + "</html>") if url.endswith("/contact") else None,
    )

    enriched = enrich_contact({"company": "Acme", "website": "https://acme.example.com"})

    assert enriched["email"] == "sales@acme.example.com"


def test_enrich_contact_never_overwrites_explicitly_provided_email(monkeypatch):
    monkeypatch.setattr(
        "app.tools.research_tools.fetch_url_text",
        lambda url: "Contact us at scraped@acme.example.com.",
    )

    enriched = enrich_contact(
        {"company": "Acme", "website": "https://acme.example.com", "email": "provided@acme.example.com"}
    )

    assert enriched["email"] == "provided@acme.example.com"


def test_enrich_contact_marks_no_website_when_fetch_fails(monkeypatch):
    monkeypatch.setattr("app.tools.research_tools.fetch_url_text", lambda url: None)
    state = {
        "campaign_request": {
            "contacts": [
                {"company_name": "No Site Co", "website": "https://unreachable.example.invalid"}
            ],
            "goal": "Sell our marketing platform",
        }
    }

    result = research_agent(state)

    assert result["contacts"][0]["has_website"] is False
    assert result["contacts"][0]["website_content"] is None


def test_generate_search_queries_is_not_hotel_specific():
    hotel_queries = generate_search_queries("Hotel Himalaya")
    saas_queries = generate_search_queries("Acme SaaS")

    assert hotel_queries
    assert saas_queries
    # Categories are generic across business types, not hardcoded per-industry.
    hotel_categories = {c for _, c in hotel_queries}
    saas_categories = {c for _, c in saas_queries}
    assert hotel_categories == saas_categories
    assert any("Hotel Himalaya" in q for q, _ in hotel_queries)
    assert any("Acme SaaS" in q for q, _ in saas_queries)


def test_discover_important_pages_returns_empty_when_no_links(monkeypatch):
    monkeypatch.setattr("app.tools.research_tools.extract_links", lambda url: [])
    assert discover_important_pages("https://example.com") == []


def test_discover_important_pages_prioritizes_generic_keywords(monkeypatch):
    monkeypatch.setattr(
        "app.tools.research_tools.extract_links",
        lambda url: [
            "https://example.com/blog/post-1",
            "https://example.com/about",
            "https://example.com/pricing",
        ],
    )
    pages = discover_important_pages("https://example.com")

    assert pages[0] in ("https://example.com/about", "https://example.com/pricing")
    assert "https://example.com/blog/post-1" in pages


def test_research_company_collects_evidence_with_graceful_degradation(monkeypatch):
    monkeypatch.setattr("app.tools.research_tools.fetch_url_text", lambda url: None)
    monkeypatch.setattr("app.tools.research_tools.extract_links", lambda url: [])
    monkeypatch.setenv("SEARCH_PROVIDER", "stub")

    bundle = research_company("Hotel Himalaya", "https://unreachable.example.invalid", "goal")

    assert bundle["company_name"] == "Hotel Himalaya"
    assert isinstance(bundle["evidence"], list)
    assert len(bundle["evidence"]) > 0
    assert all("source_type" in e and "url" in e for e in bundle["evidence"])


def test_extract_team_members_finds_card_schema_and_linkedin_patterns():
    html = """
    <div class="team-member"><h3>Jane Doe</h3><p>Chief Executive Officer</p></div>
    <script type="application/ld+json">
    {"@type": "Person", "name": "Alex Rivera", "jobTitle": "VP of Sales"}
    </script>
    <a href="https://www.linkedin.com/in/priya-shah">Priya Shah</a>
    """

    members = extract_team_members(html)
    names = {m["name"] for m in members}

    assert names == {"Jane Doe", "Alex Rivera", "Priya Shah"}
    jane = next(m for m in members if m["name"] == "Jane Doe")
    assert jane["title"] == "Chief Executive Officer"
    assert is_leadership_title(jane["title"])
    priya = next(m for m in members if m["name"] == "Priya Shah")
    assert priya["linkedin"] == "https://www.linkedin.com/in/priya-shah"


def test_extract_team_members_returns_empty_for_no_html():
    assert extract_team_members("") == []
    assert extract_team_members(None) == []


def test_discover_team_page_falls_back_to_fixed_paths(monkeypatch):
    monkeypatch.setattr("app.tools.research_tools.extract_links", lambda url: [])
    monkeypatch.setattr(
        "app.tools.research_tools.fetch_url_html",
        lambda url, timeout=None: ("<html>" + "x" * 2000 + "</html>") if url.endswith("/team") else None,
    )

    page = discover_team_page("https://example.com")

    assert page == "https://example.com/team"


def test_discover_team_page_returns_none_when_nothing_found(monkeypatch):
    monkeypatch.setattr("app.tools.research_tools.extract_links", lambda url: [])
    monkeypatch.setattr("app.tools.research_tools.fetch_url_html", lambda url, timeout=None: None)

    assert discover_team_page("https://example.com") is None
    assert discover_team_page("") is None


def test_research_company_includes_team_page_evidence_when_found(monkeypatch):
    monkeypatch.setattr("app.tools.research_tools.fetch_url_text", lambda url: "Homepage text")
    monkeypatch.setattr("app.tools.research_tools.extract_links", lambda url: [])
    monkeypatch.setattr(
        "app.tools.research_tools.discover_team_page",
        lambda website: "https://example.com/team",
    )
    monkeypatch.setattr(
        "app.tools.research_tools.fetch_url_html",
        lambda url: '<div class="team-member"><h3>Jane Doe</h3><p>CEO</p></div>',
    )
    monkeypatch.setenv("SEARCH_PROVIDER", "stub")

    bundle = research_company("Acme", "https://example.com", "goal")

    team_evidence = [e for e in bundle["evidence"] if e["source_type"] == "team_page"]
    assert len(team_evidence) == 1
    assert "Jane Doe" in team_evidence[0]["content"]


def test_enrich_contact_includes_key_people_when_team_page_found(monkeypatch):
    monkeypatch.setattr("app.tools.research_tools.fetch_url_text", lambda url: "Homepage text")
    monkeypatch.setattr(
        "app.tools.research_tools.discover_team_page",
        lambda website: "https://example.com/team",
    )
    monkeypatch.setattr(
        "app.tools.research_tools.fetch_url_html",
        lambda url, timeout=None: '<div class="team-member"><h3>Jane Doe</h3><p>CEO</p></div>',
    )
    monkeypatch.setattr("app.tools.research_tools.extract_links", lambda url: [])

    enriched = enrich_contact({"company": "Acme", "website": "https://example.com"})

    assert enriched["key_people"] == [{"name": "Jane Doe", "title": "CEO", "linkedin": ""}]
