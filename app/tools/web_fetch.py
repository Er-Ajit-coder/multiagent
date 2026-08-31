"""Real web fetching for prospect research.

Fetches a single URL's rendered HTML text (no JS execution, no crawling) so
the Research Agent can ground its deep-research prompt in what's actually on
a prospect's website instead of guessing from the URL string alone.
"""

from __future__ import annotations

import json
import os
import re
from urllib.parse import unquote, urldefrag, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

_USER_AGENT = (
    "Mozilla/5.0 (compatible; MultiAgentProductOrchestrator/1.0; "
    "+https://github.com/)"
)

_STRIP_TAGS = ("script", "style", "nav", "footer", "header", "noscript")

_NON_CONTENT_SCHEMES = ("javascript:", "mailto:", "tel:")
_NON_CONTENT_EXTENSIONS = (
    ".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp", ".ico",
    ".pdf", ".zip", ".css", ".js",
)

# Known social platforms, checked as substrings of a link's netloc. Used to
# surface a company's *actual* social profile URLs (found on their own site)
# rather than relying solely on search-engine snippets.
_SOCIAL_DOMAINS = {
    "facebook.com": "facebook",
    "instagram.com": "instagram",
    "linkedin.com": "linkedin",
    "twitter.com": "twitter",
    "x.com": "twitter",
    "youtube.com": "youtube",
    "tiktok.com": "tiktok",
}


def _timeout() -> float:
    return float(os.getenv("WEB_FETCH_TIMEOUT", "10"))


def _max_chars() -> int:
    return int(os.getenv("WEB_FETCH_MAX_CHARS", "8000"))


def _html_max_chars() -> int:
    return int(os.getenv("WEB_FETCH_HTML_MAX_CHARS", "50000"))


def _get(url: str, timeout: float | None = None) -> requests.Response | None:
    try:
        response = requests.get(
            url,
            headers={"User-Agent": _USER_AGENT},
            timeout=timeout if timeout is not None else _timeout(),
        )
        response.raise_for_status()
        return response
    except requests.RequestException:
        return None


def fetch_url_text(url: str) -> str | None:
    """Fetch `url` and return its extracted visible text, or None on failure."""
    if not url:
        return None

    response = _get(url)
    if response is None:
        return None

    soup = BeautifulSoup(response.text, "html.parser")
    for tag in soup(_STRIP_TAGS):
        tag.decompose()

    text = soup.get_text(separator=" ", strip=True)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return None

    return text[: _max_chars()]


def fetch_url_html(url: str, timeout: float | None = None) -> str | None:
    """Fetch `url` and return its raw HTML (tags intact), or None on failure.

    Unlike `fetch_url_text`, this preserves markup so callers can run
    structural extraction (e.g. team-member cards, schema.org markup, or
    LinkedIn anchor links) that plain visible text would destroy.

    `timeout` lets speculative callers (e.g. probing guessed URL paths that
    likely don't exist) use a tighter budget than the default fetch.
    """
    if not url:
        return None

    response = _get(url, timeout=timeout)
    if response is None:
        return None

    return response.text[: _html_max_chars()]


def find_social_links(url: str) -> dict[str, str]:
    """Fetch `url` and return {platform: profile_url} for social links found
    on the page — real profile URLs sourced from the company's own site,
    rather than guessed or scraped from search snippets."""
    if not url:
        return {}

    links = extract_links(url, same_domain_only=False)
    found: dict[str, str] = {}
    for link in links:
        netloc = urlparse(link).netloc.lower()
        for domain, platform in _SOCIAL_DOMAINS.items():
            if domain in netloc and platform not in found:
                found[platform] = link
                break

    return found


def extract_mailto_tel(url: str) -> tuple[str | None, str | None]:
    """Fetch `url` and return (email, phone) sourced from `mailto:`/`tel:`
    link hrefs on the page — the actual signal most sites publish for
    contact info (often an icon link with no visible text), which plain
    visible-text extraction (`fetch_url_text` + a text regex) never sees,
    since these schemes carry the address/number in the href, not in
    rendered text. Returns (None, None) on fetch failure or if neither kind
    of link is present.
    """
    if not url:
        return None, None

    response = _get(url)
    if response is None:
        return None, None

    soup = BeautifulSoup(response.text, "html.parser")
    email = None
    phone = None
    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()
        if email is None and href.lower().startswith("mailto:"):
            candidate = unquote(href[len("mailto:"):].split("?")[0]).strip()
            if candidate:
                email = candidate
        elif phone is None and href.lower().startswith("tel:"):
            candidate = unquote(href[len("tel:"):].split("?")[0]).strip()
            if candidate:
                phone = candidate
        if email and phone:
            break

    return email, phone


def _find_schema_org_contact_fields(node) -> tuple[str | None, str | None]:
    """Recursively search a parsed JSON-LD structure for the first
    `email`/`telephone` string values, including inside `@graph`/
    `contactPoint` nesting (arbitrary depth, since sites nest these
    differently)."""
    email = None
    phone = None
    if isinstance(node, dict):
        if isinstance(node.get("email"), str):
            email = node["email"].strip() or None
        if isinstance(node.get("telephone"), str):
            phone = node["telephone"].strip() or None
        if email and phone:
            return email, phone
        for value in node.values():
            found_email, found_phone = _find_schema_org_contact_fields(value)
            email = email or found_email
            phone = phone or found_phone
            if email and phone:
                break
    elif isinstance(node, list):
        for item in node:
            found_email, found_phone = _find_schema_org_contact_fields(item)
            email = email or found_email
            phone = phone or found_phone
            if email and phone:
                break
    return email, phone


def extract_schema_org_contact(url: str) -> tuple[str | None, str | None]:
    """Fetch `url` and return (email, phone) sourced from schema.org
    JSON-LD structured data (`Organization`/`LocalBusiness` markup —
    `email`/`telephone` fields, including nested `contactPoint` entries).

    A third real signal source, independent of visible text and
    `mailto:`/`tel:` link hrefs — some sites only publish contact info this
    way (e.g. for search-engine rich results) without a matching visible
    link on the page. Never raises — malformed JSON-LD is skipped.
    """
    if not url:
        return None, None

    response = _get(url)
    if response is None:
        return None, None

    email = None
    phone = None
    for block in re.findall(
        r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        response.text,
        re.IGNORECASE | re.DOTALL,
    ):
        try:
            data = json.loads(block)
        except (json.JSONDecodeError, ValueError):
            continue
        found_email, found_phone = _find_schema_org_contact_fields(data)
        email = email or found_email
        phone = phone or found_phone
        if email and phone:
            break

    return email, phone


def _decode_cfemail(cfemail: str) -> str | None:
    """Decode a Cloudflare email-obfuscation hex string back to the real
    email address. Not encryption — a published, reversible single-byte XOR
    cipher Cloudflare applies (on any proxied site with email obfuscation
    enabled) to both the visible text and the `mailto:` href of any email on
    the page, replacing them with a `[email&#160;protected]` decoy and this
    hex string; the first byte is the XOR key for the rest.
    """
    try:
        key = int(cfemail[:2], 16)
        decoded = "".join(chr(int(cfemail[i : i + 2], 16) ^ key) for i in range(2, len(cfemail), 2))
    except ValueError:
        return None
    return decoded if "@" in decoded else None


def extract_cloudflare_email(url: str) -> str | None:
    """Fetch `url` and return the real email hidden behind Cloudflare's
    email-obfuscation feature (`data-cfemail="..."` spans), if present.

    A fourth signal source: a Cloudflare-protected site strips the real
    email out of both the visible text and the `mailto:` href, replacing
    them with a decoy — so `fetch_url_text`'s text regex, `extract_mailto_tel`,
    and `extract_schema_org_contact` all only ever see the decoy and can
    never recover the real address; this reads the hex-encoded original
    Cloudflare leaves behind instead.
    """
    if not url:
        return None

    response = _get(url)
    if response is None:
        return None

    for match in re.findall(r'data-cfemail="([0-9a-fA-F]+)"', response.text):
        email = _decode_cfemail(match)
        if email:
            return email

    return None


def extract_links(url: str, same_domain_only: bool = True) -> list[str]:
    """Fetch `url` and return normalized, deduplicated same-page links.

    Single-page link discovery only — does not follow links or crawl.
    """
    if not url:
        return []

    response = _get(url)
    if response is None:
        return []

    soup = BeautifulSoup(response.text, "html.parser")
    base_domain = urlparse(url).netloc

    links: list[str] = []
    seen: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()
        if not href or href.startswith("#") or href.lower().startswith(_NON_CONTENT_SCHEMES):
            continue

        resolved = urljoin(url, href)
        resolved, _ = urldefrag(resolved)
        resolved = resolved.rstrip("/")

        parsed = urlparse(resolved)
        if parsed.scheme not in ("http", "https"):
            continue
        if parsed.path.lower().endswith(_NON_CONTENT_EXTENSIONS):
            continue
        if same_domain_only and parsed.netloc != base_domain:
            continue
        if resolved in seen:
            continue

        seen.add(resolved)
        links.append(resolved)

    return links
