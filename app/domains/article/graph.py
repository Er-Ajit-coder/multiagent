"""Standalone article-writing LangGraph orchestration.

This graph is fully independent of the campaign graph (`app/domains/campaign/graph.py`)
— it does not import or wire in any campaign node or router. It owns the entire
article path: research (with an editorial default goal), the article draft/approval
loop, publishing, the announcement-email draft/approval loop, and the dispatch tail.
It shares only generic, domain-neutral infrastructure with the campaign graph:
the credits gate and approval/status keyword helpers (`app.shared.gates`) and the
communication/reply dispatch agents (`app.agents.communication_agent`).
"""

from __future__ import annotations

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from app.domains.article.agents.announcement import article_campaign_agent
from app.domains.article.agents.writer import article_writer_agent
from app.agents.communication_agent import communication_agent, reply_node
from app.domains.article.agents.publisher import publisher_agent
from app.agents.research_agent import research_agent
from app.config import AUTO_APPROVE_GATES
from app.domains.article.state import UnifiedState
from app.shared.gates import (
    APPROVAL_KEYWORDS,
    CANCEL_KEYWORDS,
    _extract_text,
    _route_after_credits_gate,
    _with_credits_gate,
)

# Default ranking goal for the article branch when the caller doesn't supply
# one — research_agent()'s own default (`build_default_goal`) is a sales
# pitch goal, which would rank companies by product fit instead of editorial
# merit. This keeps the article branch correct out of the box without
# requiring every caller to remember to pass a goal.
def _research_for_article(state: UnifiedState) -> dict:
    """Research for article branch with editorial goal.
    
    Injects a default editorial goal when the caller doesn't supply one,
    so article results rank by reputation/merit rather than product fit.
    """
    campaign_request = dict(state.get("campaign_request") or {})
    if not campaign_request.get("goal"):
        campaign_request["goal"] = (
            "Identify and rank these businesses purely on editorial/reputational merit "
            "for a 'best of' listicle article — reputation, certifications, customer "
            "trust, and public credibility. This is NOT a sales-lead ranking; do not "
            "weigh fit for any product or service."
        )
    return research_agent({**state, "campaign_request": campaign_request})


def _route_after_research(state: UnifiedState) -> str:
    """Credits-gate retry/cancel only — this graph has a single path after research."""
    if state.get("credits_cancelled"):
        return END
    if state.get("credits_retry_pending") == "research":
        return "research"
    return "article_writer"


def _normalize_article_status(raw_status: str | None) -> str:
    """Mirrors workflow.py's `_normalize_status`, minus the "reanalyze"
    outcome — there's no reanalysis concept in the article-approval loop, so
    anything that isn't a clear approve/cancel falls through to "edit", the
    same safe default `_normalize_status` uses."""
    lowered = (raw_status or "").strip().lower()
    if lowered in APPROVAL_KEYWORDS:
        return "approved"
    if lowered in CANCEL_KEYWORDS:
        return "cancelled"
    return "edit"


def article_approval_node(state: UnifiedState) -> dict:
    """Human gate on the drafted article — mirrors `human_approval_node`'s
    shape (interrupt payload documents every resume option;
    `edit` without feedback triggers a follow-up interrupt for it) but over
    a single article instead of a per-group sales plan."""
    approval_interrupt_payload = {
        "headline": state.get("article_headline"),
        "body": state.get("article_body"),
        "sources": state.get("article_sources"),
        "decision_options": {
            "approved": {
                "description": "Approve this article draft as-is and proceed to publish it.",
                "resume_payload": {"approval_status": "approved"},
            },
            "edit": {
                "description": "Request a change to this draft — the Article Writer revises it "
                "using your feedback and this same review happens again.",
                "resume_payload": {"approval_status": "edit", "feedback": "<what to change>"},
            },
            "cancelled": {
                "description": "Cancel this run entirely — nothing is published or sent.",
                "resume_payload": {"approval_status": "cancelled"},
            },
        },
    }

    if AUTO_APPROVE_GATES:
        decision = {"approval_status": "approved"}
    else:
        decision = interrupt(approval_interrupt_payload)

    if isinstance(decision, dict):
        raw_status = decision.get("approval_status", "edit")
        feedback_provided = "feedback" in decision
        feedback = decision.get("feedback", "")
    else:
        raw_status = decision
        feedback_provided = False
        feedback = ""

    lowered = (raw_status or "").strip().lower()
    if lowered in {"edit", "add", "revise", "change"} and not feedback_provided:
        follow_up = interrupt({"follow_up_for": "feedback", "prompt": "What would you like to change?"})
        feedback = _extract_text(follow_up, "feedback")

    normalized_status = _normalize_article_status(raw_status)
    return {
        "article_approval_status": normalized_status,
        "article_feedback": feedback if normalized_status == "edit" else "",
    }


def route_after_article_approval(state: UnifiedState) -> str:
    status = state.get("article_approval_status")
    if status == "approved":
        return "publisher"
    if status == "cancelled":
        return "cancelled"
    return "article_writer"


def article_email_review_node(state: UnifiedState) -> dict:
    """Human gate before the announcement emails send — mirrors
    `email_review_node`'s shape, but flat over every top-N contact at once
    instead of per-audience-group, since this flow never syncs a BoomConsole
    audience or creates a bulk MCP campaign (see article_campaign_agent's
    docstring). Only approve-all / skip-all for now; per-contact editing
    can be added the same way `email_review_node`'s "update" path works, if
    needed later.
    """
    contact_plans = state.get("contact_plans") or []
    drafts = []
    for plan in contact_plans:
        first_step = ((plan.get("campaign_assets") or {}).get("sequence") or [{}])[0]
        drafts.append(
            {
                "company": plan.get("company"),
                "subject": first_step.get("subject"),
                "body": first_step.get("body"),
            }
        )

    if AUTO_APPROVE_GATES:
        decision = {"email_decision": "approved"}
    else:
        decision = interrupt(
            {
                "drafts": drafts,
                "decision_options": {
                    "approved": {
                        "description": f"Send every drafted announcement as-is ({len(drafts)} contact(s)).",
                        "resume_payload": {"email_decision": "approved"},
                    },
                    "skip": {
                        "description": "Don't send any announcement emails for this run.",
                        "resume_payload": {"email_decision": "skip"},
                    },
                },
            }
        )

    raw_decision = decision.get("email_decision") if isinstance(decision, dict) else decision
    lowered = str(raw_decision or "").strip().lower()
    return {"article_email_review_decision": "skip" if lowered == "skip" else "approved"}


def route_after_article_email_review(state: UnifiedState) -> str:
    """Route after article email review: skip or proceed to communication."""
    if state.get("article_email_review_decision") == "skip":
        return END
    return "communication"


def _build_article_graph() -> StateGraph:
    builder = StateGraph(UnifiedState)

    builder.add_node("research", _with_credits_gate("research", _research_for_article))
    builder.add_node("article_writer", _with_credits_gate("article_writer", article_writer_agent))
    builder.add_node("article_approval", article_approval_node)
    builder.add_node("publisher", publisher_agent)
    builder.add_node("article_campaign", _with_credits_gate("article_campaign", article_campaign_agent))
    builder.add_node("article_email_review", article_email_review_node)
    builder.add_node("communication", communication_agent)
    builder.add_node("reply", _with_credits_gate("reply", reply_node))

    builder.add_edge(START, "research")
    builder.add_conditional_edges(
        "research",
        _route_after_research,
        {"research": "research", "article_writer": "article_writer", END: END},
    )

    builder.add_conditional_edges(
        "article_writer",
        _route_after_credits_gate("article_writer", "article_approval"),
        {"article_writer": "article_writer", "article_approval": "article_approval", END: END},
    )
    builder.add_conditional_edges(
        "article_approval",
        route_after_article_approval,
        {"article_writer": "article_writer", "publisher": "publisher", "cancelled": END},
    )
    builder.add_edge("publisher", "article_campaign")
    builder.add_conditional_edges(
        "article_campaign",
        _route_after_credits_gate("article_campaign", "article_email_review"),
        {"article_campaign": "article_campaign", "article_email_review": "article_email_review", END: END},
    )
    builder.add_conditional_edges(
        "article_email_review",
        route_after_article_email_review,
        {"communication": "communication", END: END},
    )

    builder.add_edge("communication", "reply")
    builder.add_conditional_edges(
        "reply", _route_after_credits_gate("reply", END), {"reply": "reply", END: END}
    )

    return builder


def build_article_workflow(checkpointer=None):
    """Compile the article graph for local/programmatic use (tests, scripts).
    Defaults to an in-memory checkpointer for standalone interrupt/resume.
    """
    return _build_article_graph().compile(checkpointer=checkpointer or MemorySaver())


# Module-level compiled graph for the LangGraph CLI (`langgraph dev`) and
# LangGraph Platform. No checkpointer bound here — the dev server/platform
# supplies its own. Named 'article_graph' to match langgraph.json registration
# as 'article_orchestrator'.
article_graph = _build_article_graph().compile()
