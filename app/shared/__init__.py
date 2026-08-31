"""Shared components for campaign and article domains.

This package contains utilities, abstractions, and interfaces that are
used by both the campaign and article domains:

- **config**: Shared configuration access (LLM, MCP, SMTP, etc.)
- **types**: Domain-neutral TypedDict contracts for data flowing between components
- **runtime**: Execution primitives (status, decisions, background running)
- **gates**: Graph gates for common concerns (credits, approval)
- **research**: Shared research agent and tools (future)
- **delivery**: Shared communication and dispatch (future)
- **integrations**: Shared external adapters (future)

Subdirectories can be populated incrementally during migration without
affecting existing imports. All public exports are re-exported here.
"""

# Core shared utilities
from app.shared.config import (
    call_llm,
    get_last_llm_warning,
    get_mcp_config,
    get_sender_details,
    AUTO_APPROVE_GATES,
)

from app.shared.types import (
    ResearchResultDict,
    ContactPlanDict,
    CampaignAssetsDict,
    DeliverySequenceStep,
    GraphGateResultDict,
    OutboundMessageDict,
    ArticlePublicationDict,
    SalesState,
    ArticleFields,
    UnifiedState,
)

from app.shared.runtime import (
    WorkflowStatus,
    DecisionType,
    GraphGate,
    BackgroundRunner,
    StatusTranslator,
    DecisionHandler,
)

from app.shared.gates import (
    CREDITS_ALERT_MESSAGE,
    _with_credits_gate,
    _route_after_credits_gate,
    _normalize_credits_decision,
)

__all__ = [
    # Config
    "call_llm",
    "get_last_llm_warning",
    "get_mcp_config",
    "get_sender_details",
    "AUTO_APPROVE_GATES",
    
    # Types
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
    
    # Runtime
    "WorkflowStatus",
    "DecisionType",
    "GraphGate",
    "BackgroundRunner",
    "StatusTranslator",
    "DecisionHandler",
    
    # Gates
    "CREDITS_ALERT_MESSAGE",
    "_with_credits_gate",
    "_route_after_credits_gate",
    "_normalize_credits_decision",
]
