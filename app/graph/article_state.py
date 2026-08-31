"""ArticleFields — forwarding re-export for backward compatibility.

This module will be deprecated after the domain restructuring is complete.
Update imports to use: from app.domains.article.state import ArticleFields, UnifiedState
"""

from app.domains.article.state import ArticleFields, UnifiedState

__all__ = ["ArticleFields", "UnifiedState"]
