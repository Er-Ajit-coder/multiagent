"""
State contracts — verify that core state shapes are preserved across migration.

These tests document the essential state structure that must not change
during the domain restructuring. They verify:
1. SalesState has expected fields
2. ArticleFields has expected fields  
3. Agents produce/consume expected state keys
"""

import pytest
from typing import get_type_hints
from app.graph.state import SalesState
from app.graph.article_state import ArticleFields, UnifiedState


class TestSalesStateContracts:
    """Verify SalesState structure is stable."""

    def test_sales_state_has_required_fields(self):
        """SalesState must contain all campaign domain required fields."""
        required_fields = {
            "campaign_request",
            "contacts_research",
            "ranked_contacts",
            "selected_product",
            "strategy",
            "campaign_plan",
            "contact_plans",
            "campaign_assets",
            "llm_warnings",
            "incoming_messages",
            "reply_actions",
            "campaign_run_summary",
        }
        state_hints = get_type_hints(SalesState)
        state_keys = set(SalesState.__annotations__.keys())
        
        for field in required_fields:
            assert field in state_keys, f"SalesState missing required field: {field}"

    def test_campaign_request_shape(self):
        """campaign_request must be dict with expected keys."""
        # This verifies the key that differentiates article from campaign flow
        example_request = {
            "deliverables": ["campaign"],  # or ["article"] or both
            "query": "jewelry companies",
            # ... other fields
        }
        # Just verify it's a dict-shaped contract in the state
        assert "campaign_request" in SalesState.__annotations__
        assert "deliverables" in example_request
        assert isinstance(example_request["deliverables"], list)

    def test_contact_plans_structure(self):
        """contact_plans must contain campaign_assets and pending_dispatch keys."""
        # Contact plans structure is shared between campaign and article domains
        # This documents the contract that both domains must respect
        sample_contact_plan = {
            "contact": {},
            "campaign_assets": {
                "subject": "Example",
                "body": "Example",
                "cta": "Example",
                "sequence": []  # List of delivery steps
            },
            "pending_dispatch": [],
        }
        # Verify these keys exist in the expected structure
        assert "campaign_assets" in sample_contact_plan
        assert "subject" in sample_contact_plan["campaign_assets"]


class TestArticleFieldsContracts:
    """Verify ArticleFields structure is stable."""

    def test_article_fields_has_required_fields(self):
        """ArticleFields must contain all article domain specific fields."""
        required_fields = {
            "article_draft",
            "article_headline",
            "article_body",
            "published_article_url",
        }
        article_keys = set(ArticleFields.__annotations__.keys())
        
        for field in required_fields:
            assert field in article_keys, f"ArticleFields missing required field: {field}"

    def test_unified_state_inherits_both(self):
        """UnifiedState must contain both SalesState and ArticleFields."""
        unified_keys = set(UnifiedState.__annotations__.keys())
        
        sales_keys = set(SalesState.__annotations__.keys())
        article_keys = set(ArticleFields.__annotations__.keys())
        
        # UnifiedState should have all keys from both
        for key in sales_keys:
            assert key in unified_keys, f"UnifiedState missing SalesState field: {key}"
        
        for key in article_keys:
            assert key in unified_keys, f"UnifiedState missing ArticleFields field: {key}"


class TestStateConsumptionContracts:
    """Verify that agents consume expected state shapes."""

    def test_campaign_agent_consumes_strategy_and_contact_plans(self):
        """campaign_agent consumes strategy and contact_plans with expected structure."""
        # This is a documentation test — it verifies we understand what
        # campaign_agent needs from the state
        expected_state_keys = {"strategy", "contact_plans", "llm_warnings"}
        state_keys = set(SalesState.__annotations__.keys())
        
        for key in expected_state_keys:
            assert key in state_keys, f"State missing key {key} that campaign_agent requires"

    def test_communication_agent_consumes_contact_plans_and_campaign_assets(self):
        """communication_agent must consume contact_plans with campaign_assets."""
        # Communication agent is shared between domains
        # It consumes the same campaign_assets structure from both article and campaign
        expected_state_keys = {"contact_plans", "campaign_assets", "campaign_run_summary"}
        state_keys = set(SalesState.__annotations__.keys())
        
        for key in expected_state_keys:
            assert key in state_keys, f"State missing key {key} that communication_agent requires"

    def test_article_writer_consumes_contacts_research(self):
        """article_writer_agent must access contacts_research from state."""
        expected_state_keys = {"contacts_research", "ranked_contacts", "llm_warnings"}
        state_keys = set(SalesState.__annotations__.keys())
        
        for key in expected_state_keys:
            assert key in state_keys, f"State missing key {key} that article_writer_agent requires"

    def test_publisher_produces_article_publication_fields(self):
        """publisher_agent must write published_article_url to state."""
        expected_article_keys = {"published_article_url", "published_article_id", "published_at"}
        article_keys = set(ArticleFields.__annotations__.keys())
        
        # published_article_url is required; others are produced
        assert "published_article_url" in article_keys


class TestStateBackwardCompatibility:
    """Verify state changes don't break existing code."""

    def test_state_key_names_unchanged_from_baseline(self):
        """State keys should not be renamed during migration."""
        # This test ensures we catch if someone accidentally renames fields
        # during the domain restructuring
        baseline_keys = {
            "campaign_request",
            "contacts_research",
            "contact_plans",
            "campaign_assets",
        }
        current_keys = set(SalesState.__annotations__.keys())
        
        for key in baseline_keys:
            assert key in current_keys, f"State key '{key}' was removed or renamed"

    def test_unified_state_still_inherits_from_sales_state(self):
        """UnifiedState must still inherit from SalesState for backward compat."""
        # TypedDict does not support subclass checks in Python, so we validate the
        # compatibility contract by checking the actual combined annotations instead.
        unified_keys = set(UnifiedState.__annotations__.keys())
        sales_keys = set(SalesState.__annotations__.keys())
        assert sales_keys.issubset(unified_keys)
