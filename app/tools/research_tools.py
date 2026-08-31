"""External research capabilities used by the Research Agent.

Real integrations: `search_web` (DuckDuckGo scrape, no API key) for lead
discovery and evidence collection, `fetch_url_text`/`extract_links` for
website grounding. `score_lead` and `deep_research_contact` remain local
heuristics/fallbacks so the graph can still run end-to-end offline when the
LLM or a search/fetch call is unavailable.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from app.config import (
    MAX_RESULTS_PER_QUERY,
    MAX_SEARCH_QUERIES,
    MAX_SOURCE_CHARS,
    MAX_WEBSITE_PAGES,
)
from app.tools.web_fetch import (
    extract_cloudflare_email,
    extract_links,
    extract_mailto_tel,
    extract_schema_org_contact,
    fetch_url_html,
    fetch_url_text,
    find_social_links,
)
from app.tools.places_search import parse_industry_location, search_places_grid
from app.tools.web_search import extract_emails_and_phones, find_linkedin_profile, search_web

# Generic page-priority keywords used to pick which internal pages are worth
# fetching. Deliberately business-type-agnostic (not hotel-specific) — matched
# against a link's URL path.
_PAGE_PRIORITY_KEYWORDS = (
    "about", "company", "who-we-are", "team", "contact", "location",
    "services", "products", "solutions", "pricing", "plans",
    "rooms", "facilities", "restaurant", "menu", "events",
    "portfolio", "work", "case-studies", "overview", "offerings",
)

# Search-query categories mapped to evidence source_type.
_CATEGORY_SOURCE_TYPE = {
    "general": "web_search",
    "reviews": "review",
    "complaints": "review",
    "facebook": "social_media",
    "instagram": "social_media",
    "linkedin": "social_media",
    "news": "news",
    "competitors": "competitor",
}

# Common team/leadership page paths, tried directly when link-discovery on
# the homepage doesn't surface one (many sites don't link "About" pages from
# nav in a way our generic keyword scan can find).
_TEAM_PAGE_PATHS = (
    "team", "about-us", "about", "our-team", "leadership", "about/team",
    "about/leadership", "company/team", "company/about", "people", "staff",
    "management", "executives", "founders",
)

# Common contact-page paths, tried directly when link-discovery on the
# homepage doesn't surface one — mirrors _TEAM_PAGE_PATHS's fallback strategy.
_CONTACT_PAGE_PATHS = (
    "contact", "contact-us", "contactus", "get-in-touch", "reach-us",
    "about/contact", "company/contact",
)

_LEADERSHIP_KEYWORDS = (
    "ceo", "cfo", "cto", "coo", "cmo", "cio", "chief", "president",
    "founder", "co-founder", "owner", "partner", "vp", "vice president",
    "director", "head of", "managing", "executive", "principal",
)

_NON_NAME_PATTERNS = (
    re.compile(r"^\d"),
    re.compile(r"(click|read|learn|more|view|see|contact|email|phone)", re.I),
    re.compile(
        r"(monday|tuesday|wednesday|thursday|friday|saturday|sunday)", re.I
    ),
)


def _looks_like_name(text: str) -> bool:
    if not text or len(text) < 3 or len(text) > 60:
        return False
    if any(c in text for c in "@#$%&*/\\"):
        return False
    if len(text.split()) > 5:
        return False
    return not any(pattern.search(text) for pattern in _NON_NAME_PATTERNS)


def is_leadership_title(title: str) -> bool:
    title_lower = title.lower()
    return any(keyword in title_lower for keyword in _LEADERSHIP_KEYWORDS)


def extract_team_members(html: str, limit: int = 20) -> list[dict]:
    """Extract {name, title, linkedin} dicts from a team/about page's raw
    HTML. Best-effort regex extraction over common patterns (card markup,
    schema.org Person markup, LinkedIn anchor links) — real names/titles
    when the page structure matches, empty otherwise. Never fabricates."""
    if not html:
        return []

    members: list[dict] = []
    seen_names: set[str] = set()

    def _add(name: str, title: str = "", linkedin: str = "") -> None:
        name = re.sub(r"\s+", " ", name).strip()
        if not name or not _looks_like_name(name):
            return
        key = name.lower()
        if key in seen_names:
            if linkedin:
                for member in members:
                    if member["name"].lower() == key and not member["linkedin"]:
                        member["linkedin"] = linkedin
            return
        seen_names.add(key)
        members.append({"name": name, "title": title.strip(), "linkedin": linkedin})

    card_pattern = (
        r'<(?:div|article|li)[^>]*class="[^"]*(?:team|member|person|staff|employee)[^"]*"'
        r'[^>]*>.*?<(?:h[2-4]|strong|span)[^>]*>([^<]+)</(?:h[2-4]|strong|span)>'
        r'.*?<(?:p|span|div)[^>]*>([^<]+)</(?:p|span|div)>'
    )
    for name, title in re.findall(card_pattern, html, re.IGNORECASE | re.DOTALL):
        _add(name, title)

    schema_pattern = r'"@type"\s*:\s*"Person"[^}]*"name"\s*:\s*"([^"]+)"'
    for match in re.finditer(schema_pattern, html):
        name = match.group(1)
        # jobTitle is optional and order-independent in JSON — look for it
        # within the same object rather than baking it into the same regex
        # (a single greedy/lazy pattern can't reliably capture an optional
        # field followed by more optional content).
        window = html[match.end(): match.end() + 200]
        title_match = re.search(r'"jobTitle"\s*:\s*"([^"]+)"', window)
        _add(name, title_match.group(1) if title_match else "")

    linkedin_pattern = r'<a[^>]*href="(https?://(?:www\.)?linkedin\.com/in/[^"]+)"[^>]*>([^<]+)</a>'
    for linkedin_url, name in re.findall(linkedin_pattern, html):
        _add(name, "", linkedin_url)

    return members[:limit]


def discover_team_page(website: str) -> str | None:
    """Find a team/leadership/about page for `website`.

    First checks links already found on the homepage (via
    `discover_important_pages`'s keyword scoring); if none look like a
    team page, falls back to probing common fixed paths directly, since
    many sites don't surface an About/Team link in a way generic keyword
    scanning of on-page links catches.
    """
    if not website:
        return None

    for page_url in discover_important_pages(website):
        path = urlparse(page_url).path.lower()
        if any(keyword in path for keyword in ("team", "about", "leadership", "people", "staff")):
            return page_url

    base_url = website.rstrip("/")
    if not base_url.startswith("http"):
        base_url = f"https://{base_url}"

    for path in _TEAM_PAGE_PATHS:
        candidate = f"{base_url}/{path}"
        # Tight timeout: these paths are guesses, not known-good URLs — most
        # will 404 quickly, and a slow/hanging one shouldn't stall research
        # for up to 14x the normal fetch timeout.
        html = fetch_url_html(candidate, timeout=4.0)
        if html and len(html) > 1000:
            return candidate

    return None


def discover_contact_page(website: str) -> str | None:
    """Find a contact page for `website`, mirroring `discover_team_page`'s
    strategy — many sites keep an email/phone off the homepage but publish
    them on a dedicated /contact page."""
    if not website:
        return None

    for page_url in discover_important_pages(website):
        path = urlparse(page_url).path.lower()
        if any(keyword in path for keyword in ("contact", "get-in-touch", "reach-us")):
            return page_url

    base_url = website.rstrip("/")
    if not base_url.startswith("http"):
        base_url = f"https://{base_url}"

    for path in _CONTACT_PAGE_PATHS:
        candidate = f"{base_url}/{path}"
        html = fetch_url_html(candidate, timeout=4.0)
        if html and len(html) > 500:
            return candidate

    return None


def _discover_contact_details(website: str, homepage_text: str | None) -> tuple[str | None, str | None]:
    """Find an email/phone for `website` — first from the already-fetched
    homepage text (no extra cost), then from a discovered contact page if
    either is still missing.

    Also checks `mailto:`/`tel:` link hrefs (on the homepage and, if still
    missing, the contact page) — often an icon link with no visible text, so
    the address/number lives only in the href, which the plain text-regex
    extraction above never sees — schema.org JSON-LD structured data
    (`Organization`/`LocalBusiness` markup), a third source some sites
    publish contact info to for search engines without a matching visible
    link on the page at all — and, for email specifically, Cloudflare's
    email-obfuscation encoding (`data-cfemail`), which a Cloudflare-proxied
    site substitutes for the real email in both visible text and the
    `mailto:` href, defeating all three sources above at once unless
    decoded directly.
    """
    emails, phones = extract_emails_and_phones(homepage_text) if homepage_text else ([], [])
    email = emails[0] if emails else None
    phone = phones[0] if phones else None

    if (not email or not phone) and website:
        mailto_email, tel_phone = extract_mailto_tel(website)
        email = email or mailto_email
        phone = phone or tel_phone

    if (not email or not phone) and website:
        schema_email, schema_phone = extract_schema_org_contact(website)
        email = email or schema_email
        phone = phone or schema_phone

    if not email and website:
        email = extract_cloudflare_email(website)

    if (not email or not phone) and website:
        contact_page_url = discover_contact_page(website)
        if contact_page_url:
            contact_text = fetch_url_text(contact_page_url)
            if contact_text:
                more_emails, more_phones = extract_emails_and_phones(contact_text)
                email = email or (more_emails[0] if more_emails else None)
                phone = phone or (more_phones[0] if more_phones else None)

            if not email or not phone:
                mailto_email, tel_phone = extract_mailto_tel(contact_page_url)
                email = email or mailto_email
                phone = phone or tel_phone

            if not email or not phone:
                schema_email, schema_phone = extract_schema_org_contact(contact_page_url)
                email = email or schema_email
                phone = phone or schema_phone

            if not email:
                email = extract_cloudflare_email(contact_page_url)

    return email, phone


def _tokenize(text: str) -> list[str]:
    return [t for t in re.split(r"[^a-z0-9]+", text.lower()) if t]


def _score_candidate(candidate: dict, terms: list[str]) -> float:
    text = " ".join([candidate.get("company", ""), candidate.get("snippet", "")]).lower()
    score = 0.0
    for term in terms:
        if term and term in text:
            score += 1.5
    if candidate.get("email"):
        score += 1.2
    if candidate.get("phone"):
        score += 0.7
    if candidate.get("website"):
        score += 0.5
    return score


def search_candidate_contacts(query: str, limit: int) -> list[dict]:
    """Find candidate businesses/contacts matching a lead-generation query.

    Merges real business listings from Google Places (`search_places_grid` —
    real name/website/phone, up to `limit` via pagination and, when the
    query names a location, a geo-tiled fan-out across the area to get past
    Places' ~60-result-per-query cap) with web search (`search_web`)
    results, instead of fabricating candidates. Places is optional: if
    `GOOGLE_PLACES_API_KEY` isn't set, `search_places_grid` returns [] and
    behavior is identical to web-search-only.
    """
    industry, location = parse_industry_location(query)

    place_candidates = search_places_grid(query, max_results=limit)

    results = search_web(query, max_results=max(limit * 4, limit))
    terms = _tokenize(query)

    candidates = list(place_candidates)
    seen_domains = {
        urlparse(c["website"]).netloc.lower()
        for c in place_candidates
        if c.get("website")
    }

    for result in results:
        title = result.get("title", "")
        website = result.get("url", "")
        snippet = result.get("snippet", "")
        if not title or not website:
            continue

        domain = urlparse(website).netloc.lower()
        if domain and domain in seen_domains:
            continue

        emails, phones = extract_emails_and_phones(snippet)
        candidate = {
            "company": title,
            "website": website,
            "location": location,
            "industry": industry.lower(),
            "snippet": snippet,
            "email": emails[0] if emails else None,
            "phone": phones[0] if phones else None,
        }
        candidates.append(candidate)

    for candidate in candidates:
        candidate["_relevance_score"] = _score_candidate(candidate, terms)

    candidates.sort(key=lambda c: c["_relevance_score"], reverse=True)
    for candidate in candidates:
        candidate.pop("_relevance_score", None)

    return candidates[:limit]


def discover_important_pages(website: str) -> list[str]:
    """Discover up to MAX_WEBSITE_PAGES important internal pages on a site.

    Generic, business-type-agnostic prioritization by URL-path keywords —
    not hardcoded for any single industry. Falls back to whatever links were
    found if none match the priority keywords.
    """
    links = extract_links(website)
    if not links:
        return []

    scored = []
    unscored = []
    for link in links:
        path = urlparse(link).path.lower()
        score = sum(1 for keyword in _PAGE_PRIORITY_KEYWORDS if keyword in path)
        if score > 0:
            scored.append((score, link))
        else:
            unscored.append(link)

    scored.sort(key=lambda item: item[0], reverse=True)
    ordered = [link for _, link in scored] + unscored
    return ordered[:MAX_WEBSITE_PAGES]


def generate_search_queries(
    company_name: str, location: str | None = None, business_hint: str | None = None
) -> list[tuple[str, str]]:
    """Generate (query, category) pairs adapted to the company, not hardcoded
    to a single business type. `category` maps to an evidence source_type."""
    if not company_name:
        return []

    name = f'"{company_name.strip()}"'
    queries: list[tuple[str, str]] = []

    if location:
        queries.append((f"{name} {location}", "general"))
    queries.append((f"{name} reviews", "reviews"))
    queries.append((f"{name} customer reviews", "reviews"))
    queries.append((f"{name} complaints", "complaints"))
    queries.append((f"{name} Facebook", "facebook"))
    queries.append((f"{name} Instagram", "instagram"))
    queries.append((f"{name} LinkedIn", "linkedin"))
    queries.append((f"{name} news", "news"))
    queries.append((f"{name} competitors", "competitors"))
    if business_hint:
        queries.append((f"{name} {business_hint}", "general"))
    queries.append((f"{name} contact information", "general"))

    return queries[:MAX_SEARCH_QUERIES]


def _page_title_from_url(url: str) -> str:
    path = urlparse(url).path.strip("/")
    if not path:
        return "Homepage"
    return path.rsplit("/", 1)[-1].replace("-", " ").replace("_", " ").title()


def research_company(company_name: str, website: str | None, goal: str = "") -> dict:
    """Collect an evidence bundle for a company from its website and the web.

    Every step degrades gracefully — a failed fetch or search never aborts
    the rest of the workflow. Handles company-name-only input (no website) by
    relying on search alone.
    """
    evidence: list[dict] = []

    if website:
        homepage_text = fetch_url_text(website)
        if homepage_text:
            evidence.append(
                {
                    "source_type": "official_website",
                    "title": "Homepage",
                    "url": website,
                    "content": homepage_text[:MAX_SOURCE_CHARS],
                }
            )

        for page_url in discover_important_pages(website):
            page_text = fetch_url_text(page_url)
            if page_text:
                evidence.append(
                    {
                        "source_type": "official_website",
                        "title": _page_title_from_url(page_url),
                        "url": page_url,
                        "content": page_text[:MAX_SOURCE_CHARS],
                    }
                )

        team_page_url = discover_team_page(website)
        if team_page_url:
            team_html = fetch_url_html(team_page_url)
            members = extract_team_members(team_html or "")
            if members:
                lines = [
                    f"{m['name']} — {m['title'] or 'role not stated'}"
                    + (f" (LinkedIn: {m['linkedin']})" if m["linkedin"] else "")
                    for m in members
                ]
                evidence.append(
                    {
                        "source_type": "team_page",
                        "title": "Team / Leadership",
                        "url": team_page_url,
                        "content": "\n".join(lines),
                    }
                )

        for platform, profile_url in find_social_links(website).items():
            evidence.append(
                {
                    "source_type": "social_media",
                    "title": f"{platform.title()} Profile",
                    "url": profile_url,
                    "content": f"Official {platform} profile linked from {website}.",
                }
            )

    linkedin_company_url = find_linkedin_profile(company_name, kind="company")
    if linkedin_company_url:
        evidence.append(
            {
                "source_type": "social_media",
                "title": "LinkedIn Company Page",
                "url": linkedin_company_url,
                "content": f"LinkedIn company profile for {company_name}.",
            }
        )

    for query, category in generate_search_queries(company_name):
        results = search_web(query, max_results=MAX_RESULTS_PER_QUERY)
        source_type = _CATEGORY_SOURCE_TYPE.get(category, "web_search")
        for result in results:
            content = result.get("snippet", "")
            if not content:
                continue
            evidence.append(
                {
                    "source_type": source_type,
                    "title": result.get("title", ""),
                    "url": result.get("url", ""),
                    "content": content[:MAX_SOURCE_CHARS],
                }
            )

    return {
        "company_name": company_name,
        "website": website,
        "goal": goal,
        "evidence": evidence,
    }


def enrich_contact(candidate: dict) -> dict:
    """Attach lightweight enrichment signals to a candidate.

    Fetches the candidate's website (if any) so downstream deep research can
    be grounded in real page content instead of guessing from the URL alone.
    Also pulls real signals where they're actually discoverable: social
    profile links found on the site itself, and key people found on a
    team/leadership page. Signals that aren't actually derived from evidence
    are left as `None`/empty rather than fabricated.
    """
    website = candidate.get("website", "")
    website_content = fetch_url_text(website)
    has_website = website_content is not None

    social_links = find_social_links(website) if website else {}

    key_people: list[dict] = []
    if website:
        team_page_url = discover_team_page(website)
        if team_page_url:
            team_html = fetch_url_html(team_page_url)
            key_people = extract_team_members(team_html or "", limit=10)

    scraped_email, scraped_phone = _discover_contact_details(website, website_content)

    return {
        **candidate,
        "employee_count_estimate": None,
        "website_content": website_content,
        "has_website": has_website,
        "email": candidate.get("email") or scraped_email,
        "phone": candidate.get("phone") or scraped_phone,
        "social_links": social_links,
        "has_social_presence": bool(social_links) if has_website else None,
        "key_people": key_people,
        "digital_presence_score": round(
            0.4
            + (0.3 if has_website else 0.0)
            + (0.2 if social_links else 0.0)
            + (0.1 if key_people else 0.0),
            2,
        ),
    }


def score_lead(candidate: dict, goal: str) -> dict:
    """Compute a lead score and breakdown for a single candidate.

    `contactability` reflects whether `enrich_contact` (which runs before
    this, see research_agent.py) actually found a way to reach this
    candidate — an email-having candidate ranks well above a phone-only one,
    which ranks above one with neither. Without this, `number_of_contacts`
    selection (top-N by `lead_score`) was blind to reachability and could
    just as easily fill the requested N with un-emailable candidates,
    leaving fewer than requested actually eligible to send to later.
    """
    if candidate.get("email"):
        contactability = 0.9
    elif candidate.get("phone"):
        contactability = 0.5
    else:
        contactability = 0.15
    breakdown = {
        "industry_fit": 0.8,
        "business_fit": 0.75,
        "need_fit": 0.7,
        "marketing_opportunity": 0.75,
        "contactability": contactability,
    }
    lead_score = round(sum(breakdown.values()) / len(breakdown), 2)
    return {
        "company": candidate["company"],
        "lead_score": lead_score,
        "score_breakdown": breakdown,
    }


def deep_research_contact(candidate: dict) -> dict:
    """Local fallback deep-research signals, used when no LLM is available.

    Still grounds `online_presence` and `decision_makers` in whatever real
    signals `enrich_contact` already collected (social links, team-page
    members) instead of leaving them as pure placeholders.
    """
    company = candidate.get("company")
    social_links = candidate.get("social_links") or {}
    key_people = candidate.get("key_people") or []

    return {
        "client_profile": {
            "company_name": company,
            "website": candidate.get("website"),
            "industry": candidate.get("industry", "unknown"),
            "business_type": "unknown",
            "location": candidate.get("location", "unknown"),
            "description": "",
        },
        "business_overview": {
            "business_model": "",
            "locations": [],
            "primary_business": "",
            "business_segments": [],
        },
        "products_services": [],
        "target_audience": ["local customers", "returning customers"],
        "online_presence": {
            "website": candidate.get("website"),
            "facebook": social_links.get("facebook"),
            "instagram": social_links.get("instagram"),
            "linkedin": social_links.get("linkedin"),
            "youtube": social_links.get("youtube"),
            "other": [],
        },
        "marketing_channels": ["email", "social media"],
        "recent_activity": [],
        "current_focus": [],
        "customer_insights": {
            "positive_feedback": [],
            "negative_feedback": [],
            "common_complaints": [],
            "customer_needs": [],
        },
        "strengths": [],
        "weaknesses": [],
        "pain_points": [
            {
                "issue": "manual marketing",
                "confidence": "low",
                "basis": ["Offline fallback — no LLM/evidence available"],
                "evidence_ids": [],
            }
        ],
        "opportunities": ["automated campaigns", "customer retention"],
        "competitors": [],
        "decision_makers": [
            {
                "name": person["name"],
                "title": person.get("title") or "unknown",
                "linkedin": person.get("linkedin") or None,
            }
            for person in key_people
            if is_leadership_title(person.get("title", ""))
        ],
        "evidence": [],
        "unknowns": ["No LLM provider available — this is an offline fallback profile."],
        "article_facts": {},
    }
