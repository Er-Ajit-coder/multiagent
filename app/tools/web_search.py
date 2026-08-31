"""Web search for prospect research.

`search_web()` is the search primitive used for both deep-research evidence
collection (reviews, social media, news, competitors) and lead-generation
candidate discovery. Selectable via `SEARCH_PROVIDER` (openai | duckduckgo |
stub); if unset, OpenAI's hosted `web_search` tool (Responses API) is used
automatically when `OPENAI_API_KEY` is set (real, cited search results,
reusing the same key every agent already uses for LLM calls), otherwise it
falls back to scraping DuckDuckGo's HTML search endpoint directly — no API
key required either way. `stub` forces deterministic offline results for
tests/CI.
"""

from __future__ import annotations

import logging
import os
import re
from urllib.parse import parse_qs, unquote, urlparse

import requests
from bs4 import BeautifulSoup

from app.config import is_credits_exhausted_error, mark_credits_exhausted

logger = logging.getLogger(__name__)

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (compatible; MultiAgentProductOrchestrator/1.0; "
        "+https://github.com/)"
    ),
}

_SEARCH_URL = "https://html.duckduckgo.com/html/"


def _timeout() -> float:
    return float(os.getenv("WEB_FETCH_TIMEOUT", "10"))


def _normalize_text(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", " ", value).strip()


def _decode_duckduckgo_url(raw_url: str) -> str:
    if not raw_url:
        return ""
    if raw_url.startswith("http://") or raw_url.startswith("https://"):
        return raw_url

    parsed = urlparse(raw_url)
    if parsed.scheme in ("https", "") and parsed.netloc in ("duckduckgo.com", ""):
        params = parse_qs(parsed.query)
        if params.get("uddg"):
            return unquote(params["uddg"][0])
    return raw_url


def extract_emails_and_phones(text: str) -> tuple[list[str], list[str]]:
    emails = re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text)
    phones = re.findall(r"(?:\+?\d[\d().\s-]{7,}\d)", text)
    return emails[:5], phones[:5]


_RESULTS_PER_PAGE = 30
_MAX_PAGES = 10  # DDG's html endpoint stops returning new results well before this


def _parse_result_page(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    result_links = soup.select("a.result__a")

    page_results: list[dict] = []
    for link in result_links:
        title = _normalize_text(link.get_text(" ", strip=True))
        raw_url = _normalize_text(link.get("href", ""))
        url = _decode_duckduckgo_url(raw_url)
        if not title or not url:
            continue

        snippet = ""
        parent = link.parent
        if parent:
            snippet_node = parent.find(class_="result__snippet")
            if snippet_node:
                snippet = _normalize_text(snippet_node.get_text(" ", strip=True))

        page_results.append({"title": title, "url": url, "snippet": snippet})

    return page_results


def _search_duckduckgo(query: str, max_results: int) -> list[dict]:
    """Search DuckDuckGo's HTML endpoint, paging via the `s` offset param
    until `max_results` is reached, a page returns no new results (end of
    results), or `_MAX_PAGES` is hit — whichever comes first. In practice
    DDG's html endpoint tends to stop yielding new results somewhere around
    a few hundred, well before `_MAX_PAGES * _RESULTS_PER_PAGE` (300) would
    be reached, so treat that as a soft ceiling, not a guarantee.
    """
    results: list[dict] = []
    seen_urls: set[str] = set()

    for page in range(_MAX_PAGES):
        if len(results) >= max_results:
            break

        params = {"q": query}
        if page > 0:
            params["s"] = str(page * _RESULTS_PER_PAGE)

        try:
            response = requests.get(
                _SEARCH_URL, params=params, headers=_HEADERS, timeout=_timeout()
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            logger.warning("DuckDuckGo search failed for %r (page %d): %s", query, page, exc)
            break

        page_results = _parse_result_page(response.text)
        new_results = [r for r in page_results if r["url"] not in seen_urls]
        if not new_results:
            break

        for result in new_results:
            seen_urls.add(result["url"])
            results.append(result)

    return results[:max_results]


def _search_openai(query: str, max_results: int) -> list[dict]:
    """Search via OpenAI's hosted `web_search` tool (Responses API).

    The model performs a real, cited web search; each `url_citation`
    annotation on the returned message maps a source's title/url to the
    span of text that cites it, which stands in for a search snippet —
    giving the same `{title, url, snippet}` shape `_search_duckduckgo`
    returns, so callers don't need to know which provider ran.
    """
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        logger.warning("OPENAI_API_KEY not set — cannot use openai search provider")
        return []

    from openai import OpenAI  # lazy import, mirrors app/config.py's provider imports

    try:
        client = OpenAI(api_key=api_key)
        response = client.responses.create(
            model=os.getenv("OPENAI_SEARCH_MODEL", "gpt-4o-mini"),
            input=query,
            tools=[{"type": "web_search"}],
        )
    except Exception as exc:
        logger.warning("OpenAI web_search failed for %r: %s", query, exc)
        if is_credits_exhausted_error(exc):
            mark_credits_exhausted("openai", str(exc))
        return []

    results: list[dict] = []
    seen_urls: set[str] = set()
    for item in getattr(response, "output", None) or []:
        if getattr(item, "type", None) != "message":
            continue
        for content in getattr(item, "content", None) or []:
            text = getattr(content, "text", "") or ""
            for annotation in getattr(content, "annotations", None) or []:
                if getattr(annotation, "type", None) != "url_citation":
                    continue
                url = _normalize_text(annotation.url).split("?")[0]
                if not url or url in seen_urls:
                    continue
                seen_urls.add(url)
                snippet = _normalize_text(text[annotation.start_index:annotation.end_index])
                results.append(
                    {"title": _normalize_text(annotation.title), "url": url, "snippet": snippet}
                )
                if len(results) >= max_results:
                    return results

    return results


def _search_stub(query: str, max_results: int) -> list[dict]:
    """Deterministic offline results so tests/CI don't hit the network."""
    return [
        {
            "title": f"{query} — result {i}",
            "url": f"https://example.com/search-result-{i}",
            "snippet": f"Synthetic snippet for query '{query}' (result {i}).",
        }
        for i in range(1, max_results + 1)
    ]


def _resolve_provider() -> str:
    provider = os.getenv("SEARCH_PROVIDER", "").strip().lower()
    if provider:
        return provider
    return "openai" if os.getenv("OPENAI_API_KEY", "").strip() else "duckduckgo"


def search_web(query: str, max_results: int = 5) -> list[dict]:
    """Search the web and return up to `max_results` {title, url, snippet} dicts.

    Fails gracefully to `[]` on any error — one failed search must not abort
    the broader research workflow. Falls back to DuckDuckGo if OpenAI search
    is selected but returns nothing (e.g. rate-limited or misconfigured key).
    """
    if not query or max_results < 1:
        return []

    provider = _resolve_provider()
    try:
        if provider == "stub":
            return _search_stub(query, max_results)
        if provider == "openai":
            results = _search_openai(query, max_results)
            return results if results else _search_duckduckgo(query, max_results)
        return _search_duckduckgo(query, max_results)
    except Exception as exc:
        logger.warning("search_web failed for %r: %s", query, exc)
        return []


def find_linkedin_profile(name: str, kind: str = "company") -> str | None:
    """Find a real LinkedIn profile URL for a company or person via a
    targeted `site:linkedin.com` search, instead of relying on a generic
    text snippet. `kind` is "company" or "person".
    """
    if not name:
        return None

    path = "company" if kind == "company" else "in"
    results = search_web(f'site:linkedin.com/{path} "{name}"', max_results=5)
    for result in results:
        url = result.get("url", "")
        if f"linkedin.com/{path}/" in url.lower():
            return url.split("?")[0]
    return None
