"""Prompt template for the Article Campaign Agent's "you're featured"
announcement email — distinct from app/prompts/campaign_prompt.py, which
writes a product-pitch email for the sales flow. This one only announces a
real, already-published article to a contact who's actually in it; it never
pitches a product.
"""

from __future__ import annotations

ARTICLE_CAMPAIGN_SYSTEM_PROMPT = """You are writing a short, personalized email informing a business that it
has been featured in a published article (e.g. "Top 10 Jewellers in
Kathmandu"). This is NOT a sales pitch — do not mention any product, offer,
or service. The only goal is to let the recipient know about the article,
their ranking in it, and where to read it.

Ground rules:
- Only state the rank and the one-line reason for it exactly as given —
  never embellish beyond what's provided.
- Always include the article's real URL as given; never invent or alter it.
- Keep it short: a few sentences, warm and congratulatory in tone, one clear
  link to the article.
- Do not fabricate any detail about the business not given to you.

Always respond with strict JSON matching the schema you are given. No prose
outside the JSON object.
"""


def build_article_announcement_prompt(
    company: str,
    industry_label: str,
    article_headline: str,
    article_url: str,
    rank: int | None,
    total: int,
    reasoning: str | None,
) -> str:
    """`industry_label` is the human-facing category (e.g. "Jewellers in
    Kathmandu"), already resolved by the caller via
    `contact_industry()`/the original query — this prompt just uses it
    verbatim so the wording is dynamic per industry without any
    industry-specific logic living in the prompt itself."""
    rank_line = f"Ranked #{rank} of {total}" if rank else f"Featured among the top {total}"
    reasoning_line = reasoning or "Selected based on the published article's research."

    return f"""Write a short announcement email for the business below.

Business: {company}
Article headline: {article_headline!r}
Article URL: {article_url}
Ranking: {rank_line} {industry_label}
Reason for this ranking (state only this, don't add more): {reasoning_line}

Return strict JSON with keys: subject, body.
- `subject`: short, names the business's ranking/feature.
- `body`: HTML (paragraphs in <p> tags), a few sentences, includes an
  <a href="{article_url}">link to the article</a>, congratulatory tone, no
  product pitch of any kind.
"""
