"""Shared configuration — forwarding re-export for backward compatibility.

This module re-exports configuration from app.config, allowing future migration
of config handling to this shared location without breaking existing imports.

All configuration access should eventually use: from app.shared.config import ...
But old imports (from app.config import ...) will continue to work via this forwarding.
"""

# Re-export all configuration interfaces from app.config
from app.config import (
    # LLM/Provider configuration
    call_llm,
    get_last_llm_warning,
    get_mcp_config,
    get_sender_details,
    
    # Gate and approval settings
    AUTO_APPROVE_GATES,
    
    # Integration settings
    ENABLE_CAMPAIGN_SEQUENCING,
    ENABLE_TEMPLATE_REUSE,
    REPLY_AUTO_SEND_CONFIDENCE_THRESHOLD,
    COMMUNICATION_SEND_MAX_RETRIES,
    
    # Research configuration
    MAX_WEBSITE_PAGES,
    MAX_SEARCH_QUERIES,
    MAX_RESULTS_PER_QUERY,
    MAX_SOURCE_CHARS,
)

__all__ = [
    "call_llm",
    "get_last_llm_warning",
    "get_mcp_config",
    "get_sender_details",
    "AUTO_APPROVE_GATES",
    "ENABLE_CAMPAIGN_SEQUENCING",
    "ENABLE_TEMPLATE_REUSE",
    "REPLY_AUTO_SEND_CONFIDENCE_THRESHOLD",
    "COMMUNICATION_SEND_MAX_RETRIES",
    "MAX_WEBSITE_PAGES",
    "MAX_SEARCH_QUERIES",
    "MAX_RESULTS_PER_QUERY",
    "MAX_SOURCE_CHARS",
]
