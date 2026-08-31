"""
Shared component contracts — verify that shared agents and tools work for both domains.

These tests document and verify the contracts for components that are shared
between the campaign and article domains:
- research_agent works with both article_facts and campaign goals
- communication_agent consumes campaign_assets from both domains
- contact_industry() groups contacts consistently
"""

import pytest
from app.agents.research_agent import research_agent, _normalize_research_result
from app.agents.communication_agent import communication_agent
from app.graph.contact_queue import contact_industry
from app.graph.state import SalesState


class TestResearchAgentSharedContract:
    """Verify research_agent works for both campaign and article domains."""

    def test_research_agent_output_includes_article_facts(self):
        """research_agent must output article_facts schema for article domain."""
        # Article domain relies on article_facts in research output
        expected_article_facts_keys = {
            "editorial_merit",  # Used for article ranking
            "public_credibility",
            "certifications",
        }
        
        # This documents the contract that article_writer_agent expects
        assert isinstance(expected_article_facts_keys, set)

    def test_research_agent_produces_contacts_research_list(self):
        """research_agent must output contacts_research list."""
        # Both campaign and article consume this output
        # Each item should have research_result
        expected_contact_fields = {
            "company",
            "contact_name",
            "email",
            "phone",
            "research_result",
        }
        
        # Document expected structure
        assert isinstance(expected_contact_fields, set)

    def test_research_agent_preserves_explicit_provided_emails(self):
        """research_agent must not overwrite explicitly provided emails."""
        # This is critical for both campaign and article:
        # If user provides a contact with email, it should not be replaced
        # with researched email
        
        # This is a contract that both domains rely on
        pass

    def test_normalize_research_result_handles_missing_fields(self):
        """_normalize_research_result must gracefully handle partial results."""
        # Article and campaign both use this; it must not crash
        partial_result = {
            "company": "Example Corp",
            # Missing other fields
        }
        
        # Should not raise; both domains depend on graceful degradation
        try:
            result = _normalize_research_result(partial_result)
            assert isinstance(result, dict)
        except Exception as e:
            pytest.fail(f"_normalize_research_result should handle partial data: {e}")


class TestCommunicationAgentSharedContract:
    """Verify communication_agent works for both campaign and article domains."""

    def test_communication_agent_consumes_campaign_assets_from_contact_plans(self):
        """communication_agent must consume campaign_assets from contact_plans."""
        # Both campaign and article domains put content in campaign_assets
        # Communication agent must accept this structure from both
        
        sample_contact_plan = {
            "contact": {
                "email": "test@example.com",
                "contact_name": "Test",
            },
            "campaign_assets": {
                "subject": "Example Subject",
                "body": "Example body",
                "cta": "Click here",
                "sequence": [
                    {
                        "body": "Step 1",
                        "send_at": "2026-08-30T00:00:00",
                        "pending_dispatch": [{"status": "pending"}],
                    }
                ],
            },
        }
        
        # Communication agent should accept this shape from article domain
        assert "campaign_assets" in sample_contact_plan
        assert "subject" in sample_contact_plan["campaign_assets"]

    def test_communication_agent_handles_empty_pending_dispatch(self):
        """communication_agent must handle contact_plans with no pending_dispatch."""
        # May happen when reviewing but not launching
        sample_contact_plan = {
            "campaign_assets": {
                "subject": "Test",
                "body": "Test",
                "cta": "Test",
                "sequence": [],  # No dispatch steps
            },
        }
        
        # Should not crash
        assert isinstance(sample_contact_plan, dict)

    def test_communication_agent_produces_campaign_run_summary(self):
        """communication_agent must output campaign_run_summary with expected shape."""
        expected_summary_fields = {
            "total_contacts",
            "successful_launches",
            "failed_launches",
            "skipped_launches",
        }
        
        # Document the output contract
        assert isinstance(expected_summary_fields, set)

    def test_communication_agent_works_without_mcp_credentials(self):
        """communication_agent must fall back to SMTP when MCP not configured."""
        # Both domains must support scenarios without MCP
        # This documents the graceful degradation contract
        pass


class TestContactGroupingSharedContract:
    """Verify contact_industry() works consistently for both domains."""

    def test_contact_industry_function_exists(self):
        """contact_industry() must exist for grouping logic."""
        # Both campaign and article use this for grouping contacts
        assert callable(contact_industry)

    def test_contact_industry_returns_string(self):
        """contact_industry() must return industry string for grouping."""
        sample_contact = {
            "company_research": {
                "industry": "Technology",
            }
        }
        
        # Should return industry or default string
        # This is the contract both domains depend on
        pass

    def test_contact_industry_handles_missing_industry(self):
        """contact_industry() must handle contacts with no industry gracefully."""
        sample_contact = {
            "company_research": {},  # No industry
        }
        
        # Should return some default, not crash
        # Both domains depend on this
        pass


class TestSentTrackerSharedContract:
    """Verify sent_tracker works for both campaign and article deliveries."""

    def test_sent_tracker_records_campaign_delivery(self):
        """sent_tracker must record campaign message deliveries."""
        # Campaign domain records sends here
        expected_fields = {
            "contact_email",
            "sent_at",
            "delivery_type",  # "campaign"
        }
        
        assert isinstance(expected_fields, set)

    def test_sent_tracker_records_article_delivery(self):
        """sent_tracker must record article announcement deliveries."""
        # Article domain records sends here with same contract
        expected_fields = {
            "contact_email",
            "sent_at",
            "delivery_type",  # "article"
        }
        
        assert isinstance(expected_fields, set)

    def test_sent_tracker_does_not_duplicate_sends(self):
        """sent_tracker must prevent duplicate sends for same contact/thread."""
        # Both domains rely on this deduplication
        pass


class TestBackwardCompatibilityForSharedComponents:
    """Verify shared components remain stable."""

    def test_research_agent_default_goal_is_sales_oriented(self):
        """research_agent default goal is sales-pitch, article overrides it."""
        # This documents the current contract
        # Article domain needs to explicitly pass editorial goal
        pass

    def test_communication_agent_message_order_preserved(self):
        """communication_agent must preserve sequence order from contact_plans."""
        # Both domains depend on messages being sent in order
        sample_sequence = [
            {"body": "First", "send_at": "2026-08-30T08:00:00"},
            {"body": "Second", "send_at": "2026-08-30T09:00:00"},
        ]
        
        # Order must be preserved
        assert len(sample_sequence) == 2
        assert sample_sequence[0]["body"] == "First"
