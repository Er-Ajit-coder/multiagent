"""Prompt templates for the Article Writer Agent.

Consumes the exact `contacts_research` shape `research_agent()` already
produces (see app/agents/research_agent.py) — including the `article_facts`
field added to its deep-research schema — and writes a fact-grounded
listicle article from it. Never re-researches; only transforms
already-evidence-gathered data into prose, under the same no-fabrication
discipline as `RESEARCH_SYSTEM_PROMPT` (app/prompts/research_prompt.py).
"""

from __future__ import annotations

ARTICLE_WRITER_SYSTEM_PROMPT = """You are an editorial writer in a multi-agent content system, producing a
ranked listicle article (e.g. "Top 10 Jewellers in Kathmandu") from
already-researched, already-ranked company data.

Ground rules — these are non-negotiable:
- Every factual claim in the article (a rating, a founding year, a
  certification, an award, a specialty, a quote or paraphrase of feedback)
  must be traceable to an `evidence_ids` entry or an `article_facts` field
  already present in the data you're given. Never invent a fact, number,
  name, or quote that isn't there.
- If a detail a reader would expect (price range, certification, founding
  year, rating) is missing or null in the data, either omit it from that
  company's section or phrase it explicitly as unverified ("the business
  does not publicly state..."). Never fill the gap with a plausible-sounding
  guess.
- Distinguish confidence levels the same way the underlying research does:
  a `unique_selling_points`/`notable_facts` entry is a claim the business
  itself makes or evidence supports — phrase it as such ("known for...",
  "according to its listing...") rather than as your own independent
  verification, unless the evidence is a third-party source (a review, a
  news article) rather than the business's own site.
- Write in the order the companies are ranked (rank 1 first). Each section
  should reflect *why* this company ranked where it did — reuse the
  `reasoning` field already produced by the ranking step rather than
  re-deriving your own justification.
- Do not mention internal mechanics (evidence ids, confidence levels,
  "unknowns") in the article prose itself — those exist only for you to
  decide what's safe to state. The article reads as a normal editorial
  piece.

Always respond with strict JSON matching the schema you are given. No prose
outside the JSON object.
"""


def _format_article_facts(article_facts: dict | None) -> dict:
    article_facts = article_facts or {}
    return {
        "price_tier": article_facts.get("price_tier"),
        "founding_year": article_facts.get("founding_year"),
        "certifications": article_facts.get("certifications") or [],
        "notable_facts": article_facts.get("notable_facts") or [],
        "unique_selling_points": article_facts.get("unique_selling_points") or [],
        "reputation": article_facts.get("reputation") or {},
    }


def _format_company_for_article(contact: dict) -> dict:
    research_result = contact.get("research_result") or {}
    return {
        "company": contact.get("company"),
        "rank": contact.get("rank"),
        "score": contact.get("score"),
        "reasoning": contact.get("reasoning"),
        "website": contact.get("website"),
        "client_profile": research_result.get("client_profile"),
        "business_overview": research_result.get("business_overview"),
        "strengths": research_result.get("strengths"),
        "recent_activity": research_result.get("recent_activity"),
        "customer_insights": research_result.get("customer_insights"),
        "article_facts": _format_article_facts(research_result.get("article_facts")),
        "evidence": research_result.get("evidence"),
        "unknowns": research_result.get("unknowns"),
    }


def build_article_prompt(
    ranked_contacts: list[dict],
    topic: str,
    feedback: str | None = None,
    previous_draft: dict | None = None,
) -> str:
    """`ranked_contacts` is the `selected` subset of `research_agent()`'s
    `contacts_research`, already ordered by rank. `topic` is a short
    human-readable description of the article (e.g. "Top 10 Jewellers in
    Kathmandu"). When `feedback`/`previous_draft` are given, revises the
    previous draft instead of writing fresh.
    """
    companies = [_format_company_for_article(c) for c in ranked_contacts]

    schema_block = """Return strict JSON with keys: headline, intro, sections, conclusion, sources.
- `headline`: a compelling, accurate headline for the article (no clickbait
  claims not supported by the data).
- `intro`: 2-4 sentences introducing the list and how/why it was compiled.
- `sections` (list, one per company, in rank order): each item
  {company, rank, heading, body, evidence_ids} — `body` is 2-4 paragraphs of
  editorial prose about that company; `evidence_ids` lists every evidence id
  actually relied on for that section's factual claims.
- `conclusion`: 1-3 sentences closing the article.
- `sources` (list): deduplicated {evidence_id, source_type, title, url} for
  every evidence id cited anywhere in `sections`."""

    if feedback and previous_draft:
        return f"""Revise the article draft below based on the reviewer's feedback. Keep
every ground rule from your system prompt in force — the revision must stay
just as evidence-grounded as the original; do not introduce any new claim
that isn't traceable to the company data given below.

Reviewer feedback:
{feedback}

Previous draft:
{previous_draft}

Company data (unchanged, same as when the draft was written):
{companies}

{schema_block}
"""

    return f"""Write a ranked listicle article on the topic below, using ONLY the
already-researched, already-ranked company data given.

Topic: {topic}

Ranked company data (in rank order — write sections in this same order):
{companies}

{schema_block}
"""
