"""Additional state fields for the article graph (see app/domains/article/graph.py).
Purely additive — `SalesState`
(app/graph/state.py) is not modified; `UnifiedState` just adds these new
optional keys on top of it via TypedDict inheritance so the sales branch's
existing fields (campaign_request, contacts_research, contact_plans,
sender_details, llm_warnings, ...) are reused as-is.
"""

from __future__ import annotations

from typing_extensions import TypedDict

from app.graph.state import SalesState


class ArticleFields(TypedDict, total=False):
    # Authoritative structured draft: {headline, intro, sections, conclusion,
    # sources}, as produced by article_writer_agent. The fields below are
    # convenience projections of it (mirroring research_agent.py's
    # client_profile/research_result pattern), kept for easy display/report
    # rendering without re-deriving them from article_draft each time.
    article_draft: dict
    article_headline: str
    article_body: str
    article_sections: list
    article_sources: list
    article_feedback: str
    article_approval_status: str
    article_email_review_decision: str | None
    published_article_url: str
    published_article_id: str
    published_at: str


class UnifiedState(SalesState, ArticleFields):
    pass
