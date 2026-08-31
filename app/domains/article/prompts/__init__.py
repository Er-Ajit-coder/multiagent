"""Article prompt exports."""

from app.domains.article.prompts.announcement import (
    ARTICLE_CAMPAIGN_SYSTEM_PROMPT,
    build_article_announcement_prompt,
)
from app.domains.article.prompts.writer import ARTICLE_WRITER_SYSTEM_PROMPT, build_article_prompt

__all__ = [
    "ARTICLE_CAMPAIGN_SYSTEM_PROMPT",
    "ARTICLE_WRITER_SYSTEM_PROMPT",
    "build_article_announcement_prompt",
    "build_article_prompt",
]
