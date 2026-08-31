"""Backward-compatible wrapper for the article writer agent.

Legacy callers and tests monkeypatch module-level globals like
`call_llm` on this module. We relay the patched values to the domain
implementation.
"""

from app.config import call_llm as _real_call_llm
from app.config import get_last_llm_warning
from app.domains.article.agents import writer as _writer_module

# This module-level copy of call_llm is what tests patch
call_llm = _real_call_llm


def article_writer_agent(state):
    """Wrapper that ensures the (potentially patched) module-level call_llm
    is used by the domain implementation."""
    # Temporarily override the domain module's call_llm with this module's
    # (possibly patched) version for the duration of this call.
    original_call_llm = _writer_module.call_llm
    try:
        _writer_module.call_llm = call_llm
        return _writer_module.article_writer_agent(state)
    finally:
        _writer_module.call_llm = original_call_llm


__all__ = ["article_writer_agent", "call_llm", "get_last_llm_warning"]
