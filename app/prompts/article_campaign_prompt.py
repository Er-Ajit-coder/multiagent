"""article_campaign_prompt — forwarding re-export for backward compatibility.

This module will be deprecated after the domain restructuring is complete.
Update imports to use: from app.domains.article.prompts.announcement import ...
"""

from app.domains.article.prompts.announcement import (
    ARTICLE_CAMPAIGN_SYSTEM_PROMPT,
    build_article_announcement_prompt,
)

__all__ = ["ARTICLE_CAMPAIGN_SYSTEM_PROMPT", "build_article_announcement_prompt"]
