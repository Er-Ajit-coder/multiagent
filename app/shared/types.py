"""Domain-neutral type contracts for shared components.

These TypedDict definitions document the essential data structures that
flow between the shared and domain-specific components. They serve as:
1. Documentation of expected data shapes
2. Type hints for shared component functions
3. Contracts that must be preserved during domain separation

These are NOT meant to replace existing dict shapes in the codebase,
only to provide type clarity and validation.
"""

from typing import TypedDict, Optional, Any, List


class ResearchResultDict(TypedDict, total=False):
    """Shape of a single contact's research result.
    
    Produced by research_agent; consumed by planner_agent and article_writer_agent.
    """
    client_profile: dict
    target_audience: List[str]
    marketing_channels: List[str]
    pain_points: List[str]
    opportunities: List[str]
    competitors: List[str]
    industry: str
    recent_activity: str
    # Article-specific fields
    editorial_merit: str
    public_credibility: str
    certifications: List[str]
    article_facts: dict


class ContactPlanDict(TypedDict, total=False):
    """Shape of a contact plan in the workflow.
    
    Created/updated by campaign_agent and article_campaign_agent.
    Consumed by communication_agent for dispatch.
    Shared structure used by both campaign and article domains.
    """
    contact: dict
    client_profile: dict
    industry: str
    campaign_assets: dict  # Contains subject, body, cta, sequence
    campaign_id: Optional[str]
    pending_dispatch: List[dict]


class CampaignAssetsDict(TypedDict, total=False):
    """Content assets for a single contact's delivery.
    
    Produced by campaign_agent (for sales) or article_campaign_agent (for articles).
    Consumed by communication_agent for dispatch.
    Both domains use this same structure.
    """
    subject: str
    body: str
    cta: str
    sequence: List[dict]  # List of send steps


class DeliverySequenceStep(TypedDict, total=False):
    """A single send step in the delivery sequence.
    
    Part of campaign_assets.sequence.
    """
    body: str
    send_at: str  # ISO format datetime
    pending_dispatch: List[dict]


class GraphGateResultDict(TypedDict, total=False):
    """Result from a graph gate check (credits, approval, etc).
    
    Used by _with_credits_gate and similar gate functions.
    """
    passed: bool
    reason: Optional[str]
    data: dict


class OutboundMessageDict(TypedDict, total=False):
    """A single outbound message to be sent.
    
    Part of pending_dispatch list.
    """
    recipient_email: str
    subject: str
    body: str
    scheduled_at: Optional[str]
    status: str  # "pending", "sent", "failed"


class ArticlePublicationDict(TypedDict, total=False):
    """Article publication details.
    
    Produced by publisher_agent.
    """
    url: str
    published_at: str
    article_id: str
    markdown_file: str


# Re-export state types for convenience
try:
    from app.graph.state import SalesState
    from app.graph.article_state import ArticleFields, UnifiedState
except ImportError:
    # If state modules not available, define minimal versions
    SalesState = dict  # Fallback
    ArticleFields = dict  # Fallback
    UnifiedState = dict  # Fallback


__all__ = [
    "ResearchResultDict",
    "ContactPlanDict",
    "CampaignAssetsDict",
    "DeliverySequenceStep",
    "GraphGateResultDict",
    "OutboundMessageDict",
    "ArticlePublicationDict",
    "SalesState",
    "ArticleFields",
    "UnifiedState",
]
