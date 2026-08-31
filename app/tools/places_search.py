"""Google Places API (New) business discovery.

Supplements `search_web`-based candidate discovery in `research_tools.py`
with real business listings (name, website, phone, address) from Google
Places Text Search, paginated up to `max_results`. Optional: if
`GOOGLE_PLACES_API_KEY` isn't set, or a call fails, this returns `[]` and
callers fall back to web-search-only discovery — no hard dependency.
"""

from __future__ import annotations

import logging
import os
import re

import requests

logger = logging.getLogger(__name__)

_PLACES_SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"
_GEOCODE_URL = "https://maps.googleapis.com/maps/api/geocode/json"
_FIELD_MASK = (
    "places.displayName,places.formattedAddress,places.websiteUri,"
    "places.nationalPhoneNumber,places.types,places.id,nextPageToken"
)
_PAGE_SIZE = 20

# Grid fan-out: a single Text Search query caps out around 60 results
# (3 pages x 20) regardless of how high max_results is set — a Google Places
# platform limit, not something pagination can work around. Splitting one
# broad "<industry> in <location>" query into several location-biased
# sub-queries across a grid of points spanning the area's bounding box (each
# with its own ~60-result budget) is the standard workaround.
_GRID_ROWS = 3
_GRID_COLS = 3
_GRID_SEARCH_RADIUS_METERS = 4000.0


def _timeout() -> float:
    return float(os.getenv("WEB_FETCH_TIMEOUT", "10"))


def parse_industry_location(query: str) -> tuple[str, str]:
    """Split a `"<industry> in <location>"` query into (industry, location).

    Shared by `places_search.search_places` and
    `research_tools.search_candidate_contacts` so both parse the same query
    format identically.
    """
    location_match = re.search(r"in ([A-Za-z ]+)$", query.strip())
    location = location_match.group(1).strip() if location_match else "Unknown"
    industry = query.split(" in ")[0].strip() if " in " in query else query.strip()
    return industry, location


def search_places(
    query: str,
    max_results: int,
    location_bias: tuple[float, float] | None = None,
    radius_meters: float = _GRID_SEARCH_RADIUS_METERS,
) -> list[dict]:
    """Find up to `max_results` real businesses matching `query` via Google
    Places Text Search, paginating through results pages.

    `location_bias`, if given, is an (lat, lng) point that biases results
    toward that area (via a circular `locationBias`) rather than searching
    `query`'s text-embedded location globally — used by `search_places_grid`
    to run one search per grid cell.

    Returns candidates in the same shape `search_candidate_contacts` builds
    from web search: {company, website, location, industry, snippet, email,
    phone, place_id}. `email` is always None (Places doesn't provide it) —
    left for later enrichment. Never raises; returns [] if the API key is
    unset or any request fails.
    """
    api_key = os.getenv("GOOGLE_PLACES_API_KEY", "").strip()
    if not api_key or not query or max_results < 1:
        return []

    industry, location = parse_industry_location(query)

    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": _FIELD_MASK,
    }

    candidates: list[dict] = []
    page_token: str | None = None

    while len(candidates) < max_results:
        body: dict = {"textQuery": query, "pageSize": _PAGE_SIZE}
        # A paged request must repeat every parameter from the initial
        # request exactly (Places API rejects a mismatch with 400
        # INVALID_ARGUMENT) — so locationBias is set unconditionally here,
        # not only on the first page.
        if location_bias:
            lat, lng = location_bias
            body["locationBias"] = {
                "circle": {
                    "center": {"latitude": lat, "longitude": lng},
                    "radius": radius_meters,
                }
            }
        if page_token:
            body["pageToken"] = page_token

        try:
            response = requests.post(
                _PLACES_SEARCH_URL, json=body, headers=headers, timeout=_timeout()
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            logger.warning("Places search failed for %r: %s", query, exc)
            break

        data = response.json()
        for place in data.get("places", []):
            candidates.append(
                {
                    "company": place.get("displayName", {}).get("text", ""),
                    "website": place.get("websiteUri", ""),
                    "location": location,
                    "industry": industry.lower(),
                    "snippet": place.get("formattedAddress", ""),
                    "email": None,
                    "phone": place.get("nationalPhoneNumber"),
                    "place_id": place.get("id"),
                }
            )
            if len(candidates) >= max_results:
                break

        page_token = data.get("nextPageToken")
        if not page_token:
            break

    return [c for c in candidates if c["company"]][:max_results]


def _geocode_bounds(location: str) -> dict | None:
    """Resolve `location` to a viewport bounding box via the Geocoding API.

    Uses the same `GOOGLE_PLACES_API_KEY` (Geocoding is typically enabled
    on the same GCP project as Places). Returns None if the key is unset,
    the location can't be resolved, or the request fails — callers fall
    back to a single ungridded search in that case.
    """
    api_key = os.getenv("GOOGLE_PLACES_API_KEY", "").strip()
    if not api_key or not location or location == "Unknown":
        return None

    try:
        response = requests.get(
            _GEOCODE_URL,
            params={"address": location, "key": api_key},
            timeout=_timeout(),
        )
        response.raise_for_status()
        data = response.json()
    except requests.RequestException as exc:
        logger.warning("Geocoding failed for %r: %s", location, exc)
        return None

    results = data.get("results") or []
    if not results:
        return None

    geometry = results[0].get("geometry") or {}
    return geometry.get("viewport") or geometry.get("bounds")


def _grid_points(viewport: dict, rows: int, cols: int) -> list[tuple[float, float]]:
    """Lay a `rows` x `cols` grid of (lat, lng) points across a Geocoding
    API viewport's bounding box, so each point's search radius overlaps its
    neighbors and no gaps are left uncovered."""
    ne = viewport["northeast"]
    sw = viewport["southwest"]
    lat_step = (ne["lat"] - sw["lat"]) / rows
    lng_step = (ne["lng"] - sw["lng"]) / cols

    points = []
    for r in range(rows):
        for c in range(cols):
            lat = sw["lat"] + lat_step * (r + 0.5)
            lng = sw["lng"] + lng_step * (c + 0.5)
            points.append((lat, lng))
    return points


def search_places_grid(query: str, max_results: int) -> list[dict]:
    """Find up to `max_results` real businesses matching `query`, splitting
    one broad "<industry> in <location>" query into several location-biased
    sub-searches across a grid spanning the area, instead of a single Text
    Search call — works around the ~60-result-per-query platform cap.

    Falls back to a single ungridded `search_places` call if the location
    can't be geocoded (e.g. no API key, or an unresolvable location string).
    Deduplicates by Places `place_id` across grid cells. Never raises.
    """
    _, location = parse_industry_location(query)
    viewport = _geocode_bounds(location)
    if not viewport:
        return search_places(query, max_results)

    points = _grid_points(viewport, _GRID_ROWS, _GRID_COLS)

    candidates: list[dict] = []
    seen_place_ids: set[str] = set()
    for point in points:
        if len(candidates) >= max_results:
            break

        cell_results = search_places(
            query, max_results=_PAGE_SIZE * 3, location_bias=point
        )
        for candidate in cell_results:
            place_id = candidate.get("place_id")
            key = place_id or (candidate["company"].lower(), candidate.get("website", ""))
            if key in seen_place_ids:
                continue
            seen_place_ids.add(key)
            candidates.append(candidate)
            if len(candidates) >= max_results:
                break

    return candidates[:max_results]
