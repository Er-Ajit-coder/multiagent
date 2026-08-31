"""article_prompt — forwarding re-export for backward compatibility.

This module will be deprecated after the domain restructuring is complete.
Update imports to use: from app.domains.article.prompts.writer import ...
"""

from app.domains.article.prompts.writer import (
    ARTICLE_WRITER_SYSTEM_PROMPT,
    build_article_prompt,
)

__all__ = ["ARTICLE_WRITER_SYSTEM_PROMPT", "build_article_prompt"]
