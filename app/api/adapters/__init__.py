"""API adapters for domain-specific routing."""

from app.api.adapters.campaign import CampaignAdapter
from app.api.adapters.article import ArticleAdapter

__all__ = ["CampaignAdapter", "ArticleAdapter"]
