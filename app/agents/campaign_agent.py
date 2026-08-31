"""campaign_agent — forwarding re-export for backward compatibility.

Legacy tests monkeypatch attributes on this import path. We expose all the
key patchable names and wrap functions to ensure patched values are used.

Update new imports to use: from app.domains.campaign.agents.content import campaign_agent
"""

from app.config import ENABLE_CAMPAIGN_SEQUENCING, ENABLE_TEMPLATE_REUSE, call_llm, get_last_llm_warning
from app.domains.campaign.agents import content as _content_module
from app.domains.campaign.agents.content import (
    MCPClient,
    _build_sequence_steps,
    campaign_agent,
    find_template,
)

# These module-level copies are what tests patch
call_llm = call_llm
ENABLE_CAMPAIGN_SEQUENCING = ENABLE_CAMPAIGN_SEQUENCING
ENABLE_TEMPLATE_REUSE = ENABLE_TEMPLATE_REUSE


def _run_campaign_for_one(strategy, campaign_plan, client_profile, email=None, phone=None):
    """Wrapper that ensures the (potentially patched) module-level configuration
    flags and call_llm are used by the domain implementation."""
    # Temporarily override the domain module's values with this module's
    # (possibly patched) versions for the duration of this call.
    original_enable_seq = _content_module.ENABLE_CAMPAIGN_SEQUENCING
    original_enable_reuse = _content_module.ENABLE_TEMPLATE_REUSE
    original_call_llm = _content_module.call_llm
    try:
        _content_module.ENABLE_CAMPAIGN_SEQUENCING = ENABLE_CAMPAIGN_SEQUENCING
        _content_module.ENABLE_TEMPLATE_REUSE = ENABLE_TEMPLATE_REUSE
        _content_module.call_llm = call_llm
        return _content_module._run_campaign_for_one(strategy, campaign_plan, client_profile, email, phone)
    finally:
        _content_module.ENABLE_CAMPAIGN_SEQUENCING = original_enable_seq
        _content_module.ENABLE_TEMPLATE_REUSE = original_enable_reuse
        _content_module.call_llm = original_call_llm


__all__ = [
    "campaign_agent",
    "_build_sequence_steps",
    "_run_campaign_for_one",
    "call_llm",
    "get_last_llm_warning",
    "ENABLE_CAMPAIGN_SEQUENCING",
    "ENABLE_TEMPLATE_REUSE",
    "MCPClient",
    "find_template",
]
