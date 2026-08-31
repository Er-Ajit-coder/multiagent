"""Campaign domain API adapter.

Translates HTTP requests/responses to campaign graph domain format.
"""

from typing import Any, Dict, Optional


class CampaignAdapter:
    """Adapter for campaign domain API operations."""
    
    def __init__(self):
        from app.domains.campaign.graph import build_workflow, graph
        self.graph = graph
        self.build_workflow = build_workflow
    
    def normalize_request(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Convert HTTP request to campaign graph input."""
        return {
            "campaign_request": request,
            "contacts_research": [],
            "ranked_contacts": [],
            "contact_groups": [],
            "current_group_index": 0,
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


__all__ = ["CampaignAdapter"]
