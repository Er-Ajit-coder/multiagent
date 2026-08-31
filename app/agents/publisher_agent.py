"""Backward-compatible wrapper for the article publisher agent.

Legacy tests patch `ARTICLES_DIR` on this module path. We provide a wrapper
that ensures the patched ARTICLES_DIR is used by the domain implementation.
"""

from app.domains.article.agents.publisher import publisher_agent as _publisher_agent_impl
from app.domains.article.agents.publisher import ARTICLES_DIR as _default_articles_dir

ARTICLES_DIR = _default_articles_dir


def publisher_agent(state):
    """Wrapper that ensures the (potentially patched) module-level ARTICLES_DIR
    is passed to the domain implementation."""
    import app.domains.article.agents.publisher as pub_module
    
    # Temporarily override the domain module's ARTICLES_DIR with this module's
    # (possibly patched) version for the duration of this call.
    original_articles_dir = pub_module.ARTICLES_DIR
    try:
        pub_module.ARTICLES_DIR = ARTICLES_DIR
        return _publisher_agent_impl(state)
    finally:
        pub_module.ARTICLES_DIR = original_articles_dir


__all__ = ["publisher_agent", "ARTICLES_DIR"]
