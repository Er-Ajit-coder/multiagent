"""Research Agent: lead generation/selection and prospect research.

Owns: candidate collection, enrichment, lead scoring/ranking, top-contact
selection, and deep prospect research (website discovery, evidence
collection, evidence-based analysis). Does NOT select a product or build a
sales strategy — see `planner_agent` for that.
"""

from __future__ import annotations

import logging
import threading

from app.graph.contact_queue import get_contact_groups
from app.graph.state import SalesState
from app.json_utils import safe_json_loads
from app.config import call_llm, get_last_llm_warning, is_credits_exhausted_pending
from app.knowledge.products import build_default_goal, load_products
from app.prompts.research_prompt import (
    CONTACT_RESEARCH_SYSTEM_PROMPT,
    RESEARCH_SYSTEM_PROMPT,
    build_deep_research_prompt,
    build_industry_canonicalization_prompt,
    build_lead_ranking_prompt,
    build_nearby_locations_prompt,
)
from app.reports.research_report import build_research_report
from app.tools.contact_store import get_contact_by_id, load_contact, save_contact
from app.tools.contact_sync import sync_researched_contact
from app.tools.email_validate import is_valid_email, normalize_email
from app.tools.places_search import parse_industry_location
from app.tools.research_tools import (
    deep_research_contact,
    enrich_contact,
    research_company,
    score_lead,
    search_candidate_contacts,
)

logger = logging.getLogger(__name__)

# Starting candidate-pool multiplier for lead generation (pool size =
# number_of_contacts * this). `_find_valid_email_candidates` doubles this and
# searches again whenever the pool doesn't yet have enough unique, valid-email
# candidates to fill `number_of_contacts`, up to
# CANDIDATE_POOL_MAX_MULTIPLIER — bounds worst-case search cost for a sparse
# market instead of growing forever.
CANDIDATE_POOL_BASE_MULTIPLIER = 3
CANDIDATE_POOL_MAX_MULTIPLIER = 12
CANDIDATE_POOL_MAX_ATTEMPTS = 3

# Contact Research and Email Validation Rules (per spec): search the exact
# requested location thoroughly first; only expand to nearby areas if that's
# not enough, and only for a bounded number of areas ("2 or 3 times") so a
# genuinely sparse market degrades to "best effort, visibly" instead of
# expanding forever.
MAX_LOCATION_ATTEMPTS = 3


def _candidate_key(candidate: dict) -> str:
    return f"{(candidate.get('company') or '').strip().lower()}|{(candidate.get('website') or '').strip().lower()}"


def _suggest_nearby_location(industry: str, location: str, already_tried: list[str]) -> str | None:
    """Ask the LLM for one real nearby area not already tried. Returns None
    (stopping expansion) if the LLM is unavailable or returns nothing usable
    — never fabricates a location itself."""
    prompt = build_nearby_locations_prompt(industry, location, already_tried)
    raw = call_llm(CONTACT_RESEARCH_SYSTEM_PROMPT, prompt)
    _note_llm_warning("Nearby-location suggestion")
    parsed = safe_json_loads(raw)

    if not isinstance(parsed, dict) or not isinstance(parsed.get("locations"), list):
        if not get_last_llm_warning():
            _note_schema_mismatch("Nearby-location suggestion")
        return None

    tried_lower = {t.strip().lower() for t in already_tried}
    for candidate in parsed["locations"]:
        if isinstance(candidate, str) and candidate.strip() and candidate.strip().lower() not in tried_lower:
            return candidate.strip()
    return None


def _find_valid_email_candidates(query: str, requested: int) -> tuple[list[dict], list[dict], int, list[str]]:
    """Search + enrich candidates for a lead-generation query, widening the
    candidate pool at the current location and, if still short, expanding to
    nearby areas — until enough candidates have a unique, valid-format email
    to fill `requested`, or reasonable search options are exhausted.

    Returns `(all_enriched_candidates, valid_email_candidates, contacts_found,
    locations_tried)`:
    - `all_enriched_candidates`: every unique candidate seen, regardless of email.
    - `valid_email_candidates`: unique candidates (deduped by normalized email)
      whose email passes format validation — the only ones that count toward
      `requested`.
    - `contacts_found`: count of unique relevant candidates discovered
      (`len(all_enriched_candidates)`).
    - `locations_tried`: every location searched, in order.

    Never fabricates an email or a location — a location only comes from
    `_suggest_nearby_location`'s real-place suggestion, and stops expanding
    the moment that returns nothing usable.
    """
    industry, location = parse_industry_location(query)

    all_enriched: list[dict] = []
    valid_email_candidates: list[dict] = []
    seen_keys: set[str] = set()
    seen_emails: set[str] = set()
    locations_tried: list[str] = []

    current_location = location
    for location_attempt in range(1, MAX_LOCATION_ATTEMPTS + 1):
        locations_tried.append(current_location)
        location_query = f"{industry} in {current_location}" if industry else current_location
        pool_size = max(requested * CANDIDATE_POOL_BASE_MULTIPLIER, requested)

        for attempt in range(1, CANDIDATE_POOL_MAX_ATTEMPTS + 1):
            candidates = search_candidate_contacts(location_query, pool_size)
            new_candidates = [c for c in candidates if _candidate_key(c) not in seen_keys]
            seen_keys.update(_candidate_key(c) for c in new_candidates)
            newly_enriched = [enrich_contact(c) for c in new_candidates]
            all_enriched.extend(newly_enriched)

            for candidate in newly_enriched:
                email = candidate.get("email")
                normalized = normalize_email(email)
                if is_valid_email(email) and normalized not in seen_emails:
                    seen_emails.add(normalized)
                    valid_email_candidates.append(candidate)

            at_cap = pool_size >= requested * CANDIDATE_POOL_MAX_MULTIPLIER
            if (
                len(valid_email_candidates) >= requested
                or at_cap
                or attempt == CANDIDATE_POOL_MAX_ATTEMPTS
                or not new_candidates
            ):
                break
            pool_size = min(pool_size * 2, requested * CANDIDATE_POOL_MAX_MULTIPLIER)

        if len(valid_email_candidates) >= requested or location_attempt == MAX_LOCATION_ATTEMPTS:
            break

        nearby = _suggest_nearby_location(industry, location, locations_tried)
        if not nearby:
            break
        current_location = nearby

    return all_enriched, valid_email_candidates, len(all_enriched), locations_tried


# Accumulates human-readable reasons whenever an LLM call in this module fell
# back to the offline heuristic path (no provider configured, the call
# failed, or the response didn't match the expected schema) — reset at the
# top of each entry point (`research_agent`, `_reanalyze_one_contact`) and
# merged into `state["llm_warnings"]` on return, so a human reviewing the
# plan can see *why* a fallback happened instead of just generic output.
#
# Thread-local (not a plain module-level list): `langgraph dev`/Platform can
# run several graph threads concurrently in one process (e.g. 3 LangGraph
# Studio tabs started at once), dispatching each thread's sync node
# functions onto its own worker thread. A single shared list would let one
# run's `.clear()` wipe out another concurrently-running query's
# in-progress warnings. `threading.local()` gives each thread its own
# independent list under the same `_warnings()` call.
_warnings_local = threading.local()


def _warnings() -> list[str]:
    if not hasattr(_warnings_local, "items"):
        _warnings_local.items = []
    return _warnings_local.items


def _note_llm_warning(context: str) -> None:
    reason = get_last_llm_warning()
    if reason:
        _warnings().append(f"{context}: {reason}")


def _note_schema_mismatch(context: str) -> None:
    _warnings().append(f"{context}: LLM response didn't match the expected format — used offline heuristic fallback")

REQUIRED_RESEARCH_KEYS = (
    "client_profile",
    "business_overview",
    "products_services",
    "target_audience",
    "online_presence",
    "marketing_channels",
    "recent_activity",
    "current_focus",
    "customer_insights",
    "strengths",
    "weaknesses",
    "pain_points",
    "opportunities",
    "competitors",
    "decision_makers",
    "evidence",
    "unknowns",
    "article_facts",
)

_LIST_FIELDS = (
    "products_services",
    "target_audience",
    "marketing_channels",
    "recent_activity",
    "current_focus",
    "strengths",
    "weaknesses",
    "pain_points",
    "opportunities",
    "competitors",
    "decision_makers",
    "evidence",
    "unknowns",
)


def _determine_mode(campaign_request: dict) -> str:
    if "query" in campaign_request:
        return "lead_generation"
    if "contacts" in campaign_request:
        return "specific_contacts"
    raise RuntimeError(
        "campaign_request has neither 'query' (lead-generation mode) nor "
        "'contacts' (specific-contacts mode) — nothing to research. "
        f"Received: {campaign_request!r}. Submit either "
        '{"query": "...", "number_of_contacts": N} or '
        '{"contacts": [{"company_name": "...", "website": "...", "email": "...", '
        '"phone": "...", "industry": "..."}, ...]} (entries may use "contact_id": '
        '"<slug>" instead to re-research an already-saved contact; "industry" is '
        "optional — when given it always wins over whatever research infers, and "
        "guarantees contacts sharing the same value are grouped together)."
    )


def _resolve_contact_entry(entry: dict) -> dict:
    """Resolve one `contacts[]` entry into a candidate dict, merging in any
    previously-saved record for the same contact (by `contact_id` or by
    company/website) so a repeat request doesn't lose already-known data.

    Fields explicitly provided on the entry win over the stored baseline.
    """
    contact_id = entry.get("contact_id")
    stored = None
    if contact_id:
        stored = get_contact_by_id(contact_id)
        if not stored:
            raise RuntimeError(
                f"No saved contact found for contact_id={contact_id!r}. "
                "Check app/data/contacts/ for the correct slug, or omit "
                "'contact_id' and provide 'company_name' for a fresh contact."
            )

    company_name = entry.get("company_name") or (stored or {}).get("company")
    if not company_name:
        raise RuntimeError(
            f"Each entry in campaign_request['contacts'] needs a 'company_name' "
            f"(or a valid 'contact_id'). Received entry: {entry!r}."
        )

    if stored is None:
        stored = load_contact(company_name, entry.get("website") or None)

    stored = stored or {}
    return {
        "company": company_name,
        "website": entry.get("website") or stored.get("website"),
        "email": entry.get("email") or stored.get("email"),
        "phone": entry.get("phone") or stored.get("phone"),
        "location": entry.get("location") or stored.get("location"),
        # Deliberately NOT falling back to a previously-stored industry here —
        # this must reflect only what THIS request explicitly asked for, so a
        # fresh research/canonicalization run can still correct a stale or
        # wrong value from an earlier run. (`_reanalyze_one_contact` has its
        # own separate stored-industry read, where preserving it is exactly
        # the point — keeping the reanalyzed contact in its existing group.)
        "industry": entry.get("industry"),
        "social_links": stored.get("social_links") or {},
        "key_people": stored.get("key_people") or [],
    }


def _research_one_contact(
    company: str,
    website: str | None,
    email: str | None,
    phone: str | None,
    location: str | None,
    social_links: dict | None,
    key_people: list | None,
    goal: str,
    notes: str | None,
    campaign_request: dict,
    industry: str | None = None,
) -> dict:
    """Run the full per-contact research pipeline (enrich, score, collect
    multi-source evidence, deep-research, persist) for one company.

    Used for every entry in `specific_contacts` mode's batch, and reused
    as-is by `_reanalyze_one_contact` to redo just one already-researched
    contact without touching any others.
    """
    candidate = {
        "company": company,
        "website": website,
        "email": email,
        "phone": phone,
        "location": location,
    }
    enriched_contact = enrich_contact(candidate)
    # enrich_contact re-derives social_links/key_people from a live scrape,
    # which can come back empty — fall back to whatever a prior run (or the
    # stored baseline) already found instead of losing it.
    if not enriched_contact.get("social_links") and social_links:
        enriched_contact["social_links"] = social_links
    if not enriched_contact.get("key_people") and key_people:
        enriched_contact["key_people"] = key_people
    scored_contact = {**enriched_contact, **score_lead(enriched_contact, goal)}

    research_bundle = research_company(company, website, goal)
    evidence = research_bundle["evidence"]
    deep_research = _deep_research(scored_contact, goal, evidence, notes)
    if industry:
        # Explicit input always wins over whatever research inferred — that's
        # the whole point of supplying it (guarantees grouping downstream).
        deep_research.setdefault("client_profile", {})["industry"] = industry
    if is_credits_exhausted_pending():
        # This contact's research just hit a credential failure (invalid/
        # exhausted API key or rate limit) — don't save/sync a result built
        # on it. `_with_credits_gate` (app/graph/workflow.py) still sees the
        # flag (this check doesn't clear it) and pauses for a human decision
        # after this node returns; a retry that actually succeeds re-runs
        # this whole function for real and persists normally on that pass.
        persisted = None
    else:
        save_contact(scored_contact, deep_research, evidence, campaign_request)
        persisted = load_contact(company, website)
        if persisted:
            sync_researched_contact(persisted)

    return {
        "company": company,
        "website": website,
        "email": scored_contact.get("email"),
        "phone": scored_contact.get("phone"),
        "lead_score": scored_contact.get("lead_score"),
        "research_result": deep_research,
        "research_report": build_research_report(deep_research),
        "selected": True,
        "enriched_contact": scored_contact,
    }


def _reanalyze_one_contact(state: SalesState, goal: str, notes: str, idx: int, campaign_request: dict) -> dict:
    """Re-research exactly one already-researched contact — the
    representative whose research drove the current group's shared plan —
    and replace its entry in `contacts_research` in place. Every other
    contact, plus the planner/approval loop's progress, is left untouched."""
    _warnings().clear()
    groups = get_contact_groups(state)
    target = groups[min(idx, len(groups) - 1)][0]
    company = target["company"]
    website = target.get("website")

    stored = load_contact(company, website) or {}
    stored_industry = (stored.get("deep_research") or {}).get("client_profile", {}).get("industry")

    one = _research_one_contact(
        company=company,
        website=website,
        email=stored.get("email"),
        phone=stored.get("phone"),
        location=stored.get("location"),
        social_links=stored.get("social_links"),
        key_people=stored.get("key_people"),
        goal=goal,
        notes=notes,
        campaign_request=campaign_request,
        industry=stored_industry,
    )
    updated_entry = {k: v for k, v in one.items() if k != "enriched_contact"}

    contacts_research = list(state.get("contacts_research") or [])
    for i, entry in enumerate(contacts_research):
        if entry.get("company") == company and entry.get("website") == website:
            contacts_research[i] = updated_entry
            break

    return {
        "contacts_research": contacts_research,
        "reanalyze_group_index": None,
        "reanalysis_notes": "",
        "llm_warnings": (state.get("llm_warnings") or []) + _warnings(),
    }


def _contact_evidence(contact: dict) -> list[dict]:
    """Build a minimal evidence list from a single-page-enriched contact
    (used in lead-generation mode, where full multi-source research is
    skipped per-candidate for cost reasons)."""
    website_content = contact.get("website_content")
    if not website_content:
        return []
    return [
        {
            "source_type": "official_website",
            "title": "Homepage",
            "url": contact.get("website", ""),
            "content": website_content,
        }
    ]


_DICT_FIELDS = ("client_profile", "business_overview", "online_presence", "customer_insights", "article_facts")


def _normalize_research_result(parsed: dict) -> dict:
    """Backfill any keys the LLM omitted with empty defaults instead of
    discarding an otherwise-good, evidence-grounded response — the model
    reliably nests real data under `client_profile` even when it drops a
    minor list/object field like `marketing_channels`."""
    normalized = dict(parsed)
    for field in _LIST_FIELDS:
        if not isinstance(normalized.get(field), list):
            normalized[field] = []
    for field in _DICT_FIELDS:
        if not isinstance(normalized.get(field), dict):
            normalized[field] = {}
    return normalized


def _deep_research(
    contact: dict, goal: str, evidence: list[dict], notes: str | None = None
) -> dict:
    prompt = build_deep_research_prompt(contact, goal, evidence, notes)
    raw = call_llm(RESEARCH_SYSTEM_PROMPT, prompt)
    context = f"Deep research for {contact.get('company')!r}"
    _note_llm_warning(context)
    parsed = safe_json_loads(raw)

    if isinstance(parsed, dict) and isinstance(parsed.get("client_profile"), dict):
        missing = [key for key in REQUIRED_RESEARCH_KEYS if key not in parsed]
        if missing:
            logger.warning(
                "LLM research response for %r was missing keys %s — backfilling "
                "with empty defaults instead of discarding real data",
                contact.get("company"),
                missing,
            )
        return _normalize_research_result(parsed)

    if not get_last_llm_warning():
        _note_schema_mismatch(context)
    logger.warning(
        "LLM research response for %r had no usable client_profile — "
        "falling back to the offline heuristic profile. Raw response: %r",
        contact.get("company"),
        raw[:500] if isinstance(raw, str) else raw,
    )
    return deep_research_contact(contact)


def _canonicalize_industries(contacts_research: list[dict], locked_companies: set[str]) -> list[dict]:
    """Normalize `client_profile.industry` across every un-locked contact via
    one batch LLM call, so contacts of the same real business type (e.g.
    "Jewelry" vs "Jewellery") end up with the exact same string — grouping
    downstream (`app/graph/contact_queue.py`) matches on exact equality.
    Contacts in `locked_companies` (explicit caller-supplied industry) are
    left untouched. Never raises — falls back to leaving industries as
    research produced them on any LLM/parsing failure."""
    targets = [cr for cr in contacts_research if cr["company"] not in locked_companies]
    if len(targets) < 2:
        # Nothing to reconcile — 0 or 1 un-locked contacts can't disagree.
        return contacts_research

    payload = [
        {
            "company": cr["company"],
            "industry": (cr.get("research_result") or {}).get("client_profile", {}).get("industry"),
        }
        for cr in targets
    ]
    prompt = build_industry_canonicalization_prompt(payload)
    raw = call_llm(RESEARCH_SYSTEM_PROMPT, prompt)
    _note_llm_warning("Industry canonicalization")
    parsed = safe_json_loads(raw)

    companies = {item["company"] for item in payload}
    valid = (
        isinstance(parsed, list)
        and len(parsed) == len(payload)
        and all(isinstance(item, dict) and item.get("company") in companies for item in parsed)
    )

    if not valid:
        if not get_last_llm_warning():
            _note_schema_mismatch("Industry canonicalization")
        logger.warning(
            "Industry canonicalization response was missing/malformed for %d contacts — "
            "leaving researched industries unchanged. Raw response: %r",
            len(payload),
            raw[:500] if isinstance(raw, str) else raw,
        )
        return contacts_research

    canonical_by_company = {item["company"]: item.get("industry") for item in parsed}
    for cr in contacts_research:
        if cr["company"] in canonical_by_company:
            client_profile = (cr.get("research_result") or {}).setdefault("client_profile", {})
            client_profile["industry"] = canonical_by_company[cr["company"]]
    return contacts_research


def _heuristic_rank(contacts_research: list[dict], top_n: int) -> list[dict]:
    """Fallback ranking when the LLM ranking call is unavailable/malformed —
    keeps input order and marks the first `top_n` selected rather than
    blocking the run."""
    ranked = []
    for idx, contact in enumerate(contacts_research):
        ranked.append({**contact, "rank": idx + 1, "selected": idx < top_n})
    return ranked


def _rank_and_select_contacts(
    contacts_research: list[dict], goal: str, top_n: int, notes: str | None = None
) -> tuple[list[dict], dict]:
    """Rank already-deep-researched contacts by fit against `goal` via an LLM
    comparison and mark the top `top_n` as selected. Falls back to input
    order (no ranking signal) on any LLM/parsing failure — never raises."""
    prompt = build_lead_ranking_prompt(contacts_research, goal, top_n)
    if notes:
        prompt += f"\nAdditional context to weigh: {notes}\n"
    raw = call_llm(RESEARCH_SYSTEM_PROMPT, prompt)
    _note_llm_warning("Lead ranking")
    parsed = safe_json_loads(raw)

    companies = {cr["company"] for cr in contacts_research}
    valid = (
        isinstance(parsed, list)
        and len(parsed) == len(contacts_research)
        and all(isinstance(item, dict) and item.get("company") in companies for item in parsed)
    )

    if not valid:
        if not get_last_llm_warning():
            _note_schema_mismatch("Lead ranking")
        logger.warning(
            "Lead ranking response was missing/malformed for %d contacts — falling back to "
            "input order for top-%d selection. Raw response: %r",
            len(contacts_research),
            top_n,
            raw[:500] if isinstance(raw, str) else raw,
        )
        ranked = _heuristic_rank(contacts_research, top_n)
    else:
        by_company = {cr["company"]: cr for cr in contacts_research}
        ordered = sorted(parsed, key=lambda item: item.get("rank", 0))
        ranked = [
            {
                **by_company[item["company"]],
                "rank": item.get("rank"),
                "score": item.get("score"),
                "reasoning": item.get("reasoning"),
                "selected": idx < top_n,
            }
            for idx, item in enumerate(ordered)
        ]

    selection_meta = {
        "researched_count": len(contacts_research),
        "requested_top": top_n,
        "selected_count": sum(1 for cr in ranked if cr["selected"]),
    }
    return ranked, selection_meta


def _combined_report(
    contacts_research: list[dict], selection_meta: dict | None, lead_generation_meta: dict | None = None
) -> str:
    header = [f"# Research Report — {len(contacts_research)} contact(s) researched", ""]
    if lead_generation_meta:
        number_of_contacts = lead_generation_meta["number_of_contacts"]
        contacts_found = lead_generation_meta["contacts_found"]
        contacts_with_valid_emails = lead_generation_meta["contacts_with_valid_emails"]
        header.append(f"Requested contacts: {number_of_contacts}")
        header.append(f"Contacts found: {contacts_found}")
        header.append(f"Contacts with valid emails: {contacts_with_valid_emails}")
        if contacts_with_valid_emails < number_of_contacts:
            header.append(
                f"Shortfall: only {contacts_with_valid_emails} of the requested "
                f"{number_of_contacts} unique, valid-email contact(s) could be found after "
                f"searching {len(lead_generation_meta.get('locations_searched') or [])} area(s) "
                "— returning all available valid contacts."
            )
        header.append("")
    if selection_meta:
        header.append(
            f"Selected top {selection_meta['selected_count']} of "
            f"{selection_meta['researched_count']} researched contacts "
            f"(requested: {selection_meta['requested_top']}):"
        )
        for cr in contacts_research:
            if cr.get("selected") and cr.get("reasoning"):
                header.append(f"- {cr['company']}: {cr['reasoning']}")
        header.append("")

    sections = ["\n".join(header)]
    for cr in contacts_research:
        tag = "  [SELECTED]" if cr.get("selected") else ""
        divider = "=" * 70
        sections.append(f"{divider}\nCONTACT: {cr['company']}{tag}\n{divider}\n\n{cr['research_report']}")

    return "\n\n".join(sections)


def research_agent(state: SalesState) -> dict:
    _warnings().clear()
    campaign_request = state["campaign_request"]
    goal = campaign_request.get("goal") or build_default_goal(load_products())
    notes = state.get("reanalysis_notes") or ""

    reanalyze_idx = state.get("reanalyze_group_index")
    if reanalyze_idx is not None:
        return _reanalyze_one_contact(state, goal, notes, reanalyze_idx, campaign_request)

    mode = _determine_mode(campaign_request)

    lead_generation_meta = None
    choose_top = None
    locked_industry_companies: set[str] = set()

    if mode == "lead_generation":
        requested = campaign_request.get("number_of_contacts", 10)
        enriched, valid_email_candidates, contacts_found, locations_tried = _find_valid_email_candidates(
            campaign_request["query"], requested
        )

        if not enriched:
            raise RuntimeError(
                f"No candidates found for query '{campaign_request['query']}'. "
                "search_web() returned no results across all attempts. Check the "
                "langgraph dev terminal for an 'OpenAI web_search failed' warning "
                "log to see the actual cause (invalid/rate-limited OPENAI_API_KEY, "
                "or no network egress from this process). Set SEARCH_PROVIDER=stub "
                "in .env for an offline/deterministic run to isolate search-layer "
                "issues from LLM issues."
            )

        # Only unique, valid-email candidates ever count toward `requested` —
        # never padded with non-contactable candidates to fake a full result.
        selected = valid_email_candidates[:requested]
        contacts_with_valid_emails = len(valid_email_candidates)
        if contacts_with_valid_emails < requested:
            _warnings().append(
                f"Lead generation: requested {requested} contact(s) with a valid email but only "
                f"{contacts_with_valid_emails} unique, valid-email contact(s) were found after "
                f"searching {len(locations_tried)} area(s) ({', '.join(locations_tried)}) — "
                f"returning all available valid contacts instead of padding with unemailable ones."
            )
        lead_generation_meta = {
            "number_of_contacts": requested,
            "contacts_found": contacts_found,
            "contacts_with_valid_emails": contacts_with_valid_emails,
            "locations_searched": locations_tried,
        }
        all_contacts = enriched
        evidence_list = [_contact_evidence(c) for c in selected]

        deep_results = []
        for contact, evidence in zip(selected, evidence_list):
            deep_research = _deep_research(contact, goal, evidence, notes)
            if not is_credits_exhausted_pending():
                # See the matching guard/comment in `_research_one_contact` —
                # don't persist a contact whose research just hit a
                # credential failure.
                save_contact(contact, deep_research, evidence, campaign_request)
                persisted = load_contact(contact["company"], contact.get("website"))
                if persisted:
                    sync_researched_contact(persisted)
            deep_results.append({**contact, "deep_research": deep_research})

        contacts_research = [
            {
                "company": dr["company"],
                "website": dr.get("website"),
                "email": dr.get("email"),
                "phone": dr.get("phone"),
                "lead_score": dr.get("lead_score"),
                "research_result": dr["deep_research"],
                "research_report": build_research_report(dr["deep_research"]),
                "selected": True,
            }
            for dr in deep_results
        ]
    else:
        contacts_input = campaign_request.get("contacts") or []
        choose_top = campaign_request.get("choose_top_contacts_number")
        if not contacts_input:
            raise RuntimeError(
                "campaign_request['contacts'] is empty — nothing to research. Provide "
                'at least one entry: {"contacts": [{"company_name": "...", '
                '"website": "..."}]}.'
            )
        contacts_research = []
        all_contacts = []
        for entry in contacts_input:
            resolved = _resolve_contact_entry(entry)
            if resolved.get("industry"):
                locked_industry_companies.add(resolved["company"])
            one = _research_one_contact(
                company=resolved["company"],
                website=resolved.get("website"),
                email=resolved.get("email"),
                phone=resolved.get("phone"),
                location=resolved.get("location"),
                social_links=resolved.get("social_links"),
                key_people=resolved.get("key_people"),
                goal=goal,
                notes=notes,
                campaign_request=campaign_request,
                industry=resolved.get("industry"),
            )
            all_contacts.append(one["enriched_contact"])
            contacts_research.append({k: v for k, v in one.items() if k != "enriched_contact"})

    contacts_research = _canonicalize_industries(contacts_research, locked_industry_companies)

    selection_meta = None
    if choose_top and 0 < choose_top < len(contacts_research):
        contacts_research, selection_meta = _rank_and_select_contacts(
            contacts_research, goal, choose_top, notes
        )

    primary = contacts_research[0]["research_result"] if contacts_research else {}

    result: dict = {
        "client_profile": primary.get("client_profile") or {},
        "research_result": primary,
        "research_report": _combined_report(contacts_research, selection_meta, lead_generation_meta),
        "contacts": all_contacts,
        "contacts_research": contacts_research,
        "ranked_contacts": [
            {
                "company": cr["company"],
                "lead_score": cr["lead_score"],
                "selected": cr["selected"],
            }
            for cr in contacts_research
        ],
        "reanalysis_notes": "",
        "current_group_index": 0,
        "contact_plans": [],
        "llm_warnings": (state.get("llm_warnings") or []) + _warnings(),
    }
    if lead_generation_meta:
        result["lead_generation"] = lead_generation_meta
    if selection_meta:
        result["selection_meta"] = selection_meta
    return result
