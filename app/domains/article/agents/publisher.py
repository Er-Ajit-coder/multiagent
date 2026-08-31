"""Publisher Agent: takes an approved article and "publishes" it.

Today this means: save it as Markdown under app/data/articles/ and return a
slug-based placeholder URL. There is no real CMS/website integration in this
project yet — swapping one in later only means changing the body of
`publisher_agent()` below; its return shape ({published_article_url,
published_article_id, published_at}) is what every other node reads, so
nothing downstream needs to change when a real backend is wired in.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

from app.domains.article.state import UnifiedState

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
ARTICLES_DIR = PROJECT_ROOT / "app" / "data" / "articles"

# TODO: replace with the real published site's domain once a CMS/website
# integration exists — everything downstream only reads `published_article_url`
# from this agent's return value, so that's the only line that needs to change.
PLACEHOLDER_ARTICLES_BASE_URL = "https://articles.example.com/articles"


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").strip().lower()).strip("-")
    return slug or "article"


def publisher_agent(state: UnifiedState) -> dict:
    headline = state.get("article_headline") or "Untitled Article"
    body = state.get("article_body") or ""
    sources = state.get("article_sources") or []

    slug = _slugify(headline)
    article_id = slug
    published_at = datetime.now(timezone.utc).isoformat()

    ARTICLES_DIR.mkdir(parents=True, exist_ok=True)
    out_path = ARTICLES_DIR / f"{slug}.md"

    frontmatter_lines = [
        "---",
        f"title: {headline!r}",
        f"published_at: {published_at}",
        "---",
        "",
    ]
    sources_lines = []
    if sources:
        sources_lines = ["", "## Sources", ""]
        for s in sources:
            title = s.get("title") or "(untitled source)"
            url = s.get("url") or ""
            sources_lines.append(f"- {title} — {url}" if url else f"- {title}")

    out_path.write_text("\n".join(frontmatter_lines) + body + "\n".join(sources_lines), encoding="utf-8")

    return {
        "published_article_url": f"{PLACEHOLDER_ARTICLES_BASE_URL}/{slug}",
        "published_article_id": article_id,
        "published_at": published_at,
    }
