"""Backward-compatible wrapper for the article announcement agent.

Legacy tests monkeypatch `call_llm` on this import path. We provide a wrapper
that ensures the patched call_llm is used by the domain implementation.
"""

from app.config import call_llm as _real_call_llm
from app.config import get_last_llm_warning
from app.domains.article.agents import announcement as _announcement_module

# This module-level copy of call_llm is what tests patch
call_llm = _real_call_llm


def article_campaign_agent(state):
    """Wrapper that ensures the (potentially patched) module-level call_llm
    is used by the domain implementation."""
    # Temporarily override the domain module's call_llm with this module's
    # (possibly patched) version for the duration of this call.
    original_call_llm = _announcement_module.call_llm
    try:
        _announcement_module.call_llm = call_llm
        return _announcement_module.article_campaign_agent(state)
    finally:
        _announcement_module.call_llm = original_call_llm


__all__ = ["article_campaign_agent", "call_llm", "get_last_llm_warning"]
