"""Article domain API adapter.

Translates HTTP requests/responses to article graph domain format.
"""

from typing import Any, Dict, Optional


class ArticleAdapter:
    """Adapter for article domain API operations."""
    
    def __init__(self):
        from app.domains.article.graph import build_article_workflow, article_graph
        self.graph = article_graph
        self.build_workflow = build_article_workflow
    
    def normalize_request(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Convert HTTP request to article graph input."""
        return {
            "campaign_request": {**request, "deliverables": ["article"]},
            "contacts_research": [],
            "ranked_contacts": [],
            "contact_groups": [],
            "current_group_index": 0,
            "article_draft": "",
            "published_article_url": None,
        }
    
    def translate_decision(self, decision: str, data: Optional[Dict] = None) -> Dict[str, Any]:
        """Convert human decision to graph routing."""
        base = {
            "approve": {"approval_status": "approved"},
            "edit": {"approval_status": "edit", "feedback": data.get("feedback") if data else ""},
            "cancel": {"approval_status": "cancelled"},
        }
        return base.get(decision, {"approval_status": decision})
    
    def translate_status(self, status: str, data: Optional[Dict] = None) -> Dict[str, Any]:
        """Convert graph status to HTTP response."""
        return {
            "status": status,
            "data": data or {},
            "timestamp": None,
        }


__all__ = ["ArticleAdapter"]
