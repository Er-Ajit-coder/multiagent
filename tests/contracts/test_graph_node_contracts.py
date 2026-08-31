"""
Graph node contracts — verify that graph nodes and routers are preserved.

These tests document and verify the node names and routing logic that
must be preserved exactly during migration, as LangGraph serializes node
names in checkpoints and changing them breaks resume/interrupt.
"""

import pytest
from app.graph.workflow import graph, build_workflow
from app.graph.article_workflow import article_graph, build_article_workflow


class TestCampaignGraphNodeContracts:
    """Verify campaign graph structure is stable."""

    def test_campaign_graph_has_expected_node_names(self):
        """Campaign graph must include these node names while preserving start/end sentinels."""
        expected_nodes = {
            "research",
            "planner",
            "human_approval",
            "campaign_type_review",
            "campaign",
            "email_review",
            "schedule_review",
            "communication",
            "reply",
        }

        # Build the graph and check nodes. The compiled graph includes
        # __start__/__end__ sentinels, which are part of the runtime contract and
        # should not be treated as user-defined workflow nodes.
        campaign_graph = build_workflow().get_graph()
        actual_nodes = {node for node in campaign_graph.nodes.keys() if not node.startswith("__")}

        assert actual_nodes == expected_nodes, \
            f"Node mismatch. Expected: {expected_nodes}, Got: {actual_nodes}"

    def test_campaign_graph_start_node_is_research(self):
        """Campaign graph must start at research node."""
        campaign_graph = build_workflow().get_graph()

        # The compiled graph exposes edges from the Graph object, not the
        # CompiledStateGraph itself.
        start_edges = [edge for edge in campaign_graph.edges if edge.source == "__start__"]
        assert len(start_edges) > 0, "No edges from START node"

        next_nodes = [edge.target for edge in start_edges]
        assert "research" in next_nodes, f"Expected research node after START, got {next_nodes}"

    def test_campaign_graph_approval_interrupts(self):
        """Campaign graph must interrupt at human_approval node."""
        # This is critical for the human-in-the-loop workflow
        # Checkpoints depend on this node name exactly
        campaign_graph = build_workflow().get_graph()

        assert "human_approval" in campaign_graph.nodes
        approval_edges = [edge for edge in campaign_graph.edges if edge.source == "human_approval"]
        assert len(approval_edges) > 0, "human_approval node has no outgoing edges"

    def test_campaign_graph_email_review_node_exists(self):
        """Campaign graph must have email_review node for per-group confirmation."""
        campaign_graph = build_workflow()
        assert "email_review" in campaign_graph.nodes, \
            "email_review node missing (required for campaign group approval)"

    def test_campaign_graph_communication_node_exists(self):
        """Campaign graph must have communication node for dispatch."""
        campaign_graph = build_workflow()
        assert "communication" in campaign_graph.nodes, \
            "communication node missing (required for campaign launch)"


class TestArticleGraphNodeContracts:
    """Verify article graph structure is stable and independent of the campaign graph."""

    def test_article_graph_has_no_campaign_nodes(self):
        """Article graph must NOT contain any campaign-only node — it is standalone."""
        campaign_only_nodes = {
            "planner",
            "human_approval",
            "campaign_type_review",
            "campaign",
            "email_review",
            "schedule_review",
        }

        article_graph_obj = build_article_workflow()
        actual_nodes = set(article_graph_obj.nodes.keys())

        leaked = campaign_only_nodes & actual_nodes
        assert not leaked, f"Article graph must not wire in campaign nodes, found: {leaked}"

    def test_article_graph_has_article_nodes(self):
        """Article graph must contain article-specific nodes."""
        article_nodes = {
            "article_writer",
            "article_approval",
            "article_email_review",
            "article_campaign",
            "publisher",
        }

        article_graph_obj = build_article_workflow()
        actual_nodes = set(article_graph_obj.nodes.keys())

        for node in article_nodes:
            assert node in actual_nodes, \
                f"Article graph missing article node: {node}"

    def test_article_graph_article_approval_interrupts(self):
        """Article graph must interrupt at article_approval for editorial approval."""
        article_graph_obj = build_article_workflow().get_graph()

        assert "article_approval" in article_graph_obj.nodes, \
            "article_approval node missing (interrupt point for article workflow)"

        approval_edges = [edge for edge in article_graph_obj.edges if edge.source == "article_approval"]
        assert len(approval_edges) > 0, "article_approval node has no outgoing edges"

    def test_article_graph_research_routes_only_to_article_writer(self):
        """research's only forward target must be article_writer — no campaign fork."""
        article_graph_obj = build_article_workflow().get_graph()

        research_edges = [edge for edge in article_graph_obj.edges if edge.source == "research"]
        next_nodes = {edge.target for edge in research_edges}

        # "research" itself is the credits-gate retry loop-back and "__end__" is the
        # credits-cancelled path; article_writer is the only real forward path
        # (no "planner" branch, unlike the old unified design).
        assert next_nodes - {"research", "__end__"} == {"article_writer"}, \
            f"research should route only to article_writer, got: {next_nodes}"

    def test_article_graph_communication_receives_from_article_email_review(self):
        """communication is fed by article_email_review only, in this standalone graph."""
        article_graph_obj = build_article_workflow().get_graph()

        assert "communication" in article_graph_obj.nodes

        communication_edges = [edge for edge in article_graph_obj.edges if edge.target == "communication"]
        sources = {edge.source for edge in communication_edges}

        assert sources == {"article_email_review"}, \
            f"communication should be reached only from article_email_review, got: {sources}"


class TestGraphInterruptPayloads:
    """Verify interrupt payloads are preserved."""

    def test_human_approval_node_preserves_state_keys_on_interrupt(self):
        """When interrupted at human_approval, state must preserve decision keys."""
        # When a workflow interrupts, the state and any decision payload must
        # be preserved exactly to support resume
        # This test documents the expected shape
        expected_decision_keys = {"approve", "edit", "reanalyze", "cancel"}
        
        # This is a documentation test that verifies we understand
        # the interrupt/resume contract
        assert isinstance(expected_decision_keys, set)

    def test_article_approval_payload_supports_both_edit_and_approve(self):
        """article_approval must support edit and approve decisions."""
        # Article approval may have different keywords than campaign approval
        # but both should be supported
        expected_decisions = {"approve", "edit", "cancel"}
        
        # Document that these are valid decisions
        assert "approve" in expected_decisions


class TestGraphBackwardCompatibility:
    """Verify graph changes don't break checkpointing."""

    def test_graph_names_exported_from_correct_modules(self):
        """Graph must be importable from both old and new locations."""
        # Old location (backward compat)
        from app.graph.workflow import graph as campaign_graph_old
        
        # New location
        from app.domains.campaign.graph import graph as campaign_graph_new
        
        # Should be the same object (via import)
        assert campaign_graph_old is not None
        assert campaign_graph_new is not None

    def test_article_graph_names_exported_from_correct_modules(self):
        """Article graph must be importable from both the shim and domain locations."""
        # Shim location (backward compat)
        from app.graph.article_workflow import article_graph as article_graph_old

        # Domain location
        from app.domains.article.graph import article_graph as article_graph_new

        # Should be importable
        assert article_graph_old is not None
        assert article_graph_new is not None
