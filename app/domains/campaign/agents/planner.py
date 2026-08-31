"""Planner Agent: connects prospect research to company product knowledge.

Owns: product matching (skipped when only one product exists), package
selection, value proposition, sales strategy, and campaign plan. Also
handles revision when the human rejects with feedback. Does NOT perform new
broad research or launch campaigns.
"""

from __future__ import annotations

import re
import threading
from datetime import date, timedelta

from app.graph.contact_queue import get_current_group
from app.graph.state import SalesState
from app.json_utils import safe_json_loads
from app.config import call_llm, get_last_llm_warning
from app.knowledge.products import load_products
from app.domains.campaign.prompts.planner import (
    PLANNER_SYSTEM_PROMPT,
    build_product_matching_prompt,
    build_strategy_prompt,
)
from app.domains.campaign.reports.plan import build_campaign_plan_report

# Accumulates human-readable reasons whenever an LLM call in this module fell
# back to the offline heuristic path — reset at the top of `planner_agent`
# and merged into `state["llm_warnings"]` on return. Mirrors the same
# pattern in `research_agent.py`.
#
# Thread-local (not a plain module-level list) — see the matching comment in
# app/agents/research_agent.py for why: concurrent graph threads in one
# `langgraph dev` process would otherwise race on a shared list.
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


def _pain_point_issue(pain_point) -> str:
    if isinstance(pain_point, dict):
        return str(pain_point.get("issue", ""))
    return str(pain_point)


def _heuristic_match_score(product: dict, group: list[dict]) -> tuple[float, list[str]]:
    """Aggregate pain points/industry across every contact in the group,
    weighting problems that recur across multiple contacts over a single
    contact's one-off issue."""
    pain_point_counts: dict[str, int] = {}
    industries: set[str] = set()
    activity_texts: list[str] = []
    for member in group:
        research_result = member.get("research_result") or {}
        for p in research_result.get("pain_points", []):
            issue = _pain_point_issue(p).lower()
            if issue:
                pain_point_counts[issue] = pain_point_counts.get(issue, 0) + 1
        industry = (research_result.get("client_profile", {}) or {}).get("industry", "").lower()
        if industry:
            industries.add(industry)
        for activity in research_result.get("recent_activity", []) or []:
            text = f"{activity.get('title', '')} {activity.get('summary', '')}".strip().lower()
            if text:
                activity_texts.append(text)
        for focus in research_result.get("current_focus", []) or []:
            observation = (focus.get("observation") or "").strip().lower()
            if observation:
                activity_texts.append(observation)

    problems_solved = {p.lower() for p in product.get("problems_solved", [])}
    overlap = set(pain_point_counts) & problems_solved
    recurring = sorted(overlap, key=lambda item: pain_point_counts[item], reverse=True)
    reasons = [
        f"Addresses '{item}'" + (f" ({pain_point_counts[item]}/{len(group)} contacts)" if len(group) > 1 else "")
        for item in recurring
    ]

    score = 0.4
    if overlap:
        score += 0.4 * (len(overlap) / max(len(problems_solved), 1))
    target_industries = [i.lower() for i in product.get("target_industries", [])]
    matched_industries = industries & set(target_industries)
    if matched_industries:
        score += 0.2
        reasons.append(f"Matches {', '.join(sorted(matched_industries))} industry")

    signal_keywords = problems_solved | {f.lower() for f in product.get("features", [])}
    activity_blob = " ".join(activity_texts)
    matched_signals = {kw for kw in signal_keywords if kw and kw in activity_blob}
    if matched_signals:
        score += 0.1
        reasons.append(f"Recent activity/focus signals align with {', '.join(sorted(matched_signals))}")

    return round(min(score, 1.0), 2), reasons or ["General product/problem alignment"]


def _match_products(group: list[dict], products: list[dict]) -> list[dict]:
    prompt = build_product_matching_prompt(group, products)
    raw = call_llm(PLANNER_SYSTEM_PROMPT, prompt)
    _note_llm_warning("Product matching")
    parsed = safe_json_loads(raw)
    if isinstance(parsed, list) and all("product_id" in m and "match_score" in m for m in parsed):
        return parsed

    if not get_last_llm_warning():
        _note_schema_mismatch("Product matching")
    matches = []
    for product in products:
        score, reasons = _heuristic_match_score(product, group)
        matches.append({"product_id": product["product_id"], "match_score": score, "reason": reasons})
    return matches


def _select_package(product: dict, research_result: dict) -> dict:
    packages = product.get("packages", [])
    if not packages:
        return {"package": None, "package_reason": "No packages defined for this product."}

    package_names = [p["name"] for p in packages]
    for preferred in ("managed", "starter"):
        if preferred in package_names:
            return {
                "package": preferred,
                "package_reason": "Client appears to need assistance with campaign execution.",
            }

    non_trial = [name for name in package_names if name not in ("free_trial", "trial")]
    if non_trial:
        return {"package": non_trial[0], "package_reason": "Default paid package selection."}
    return {"package": package_names[0], "package_reason": "Default package selection."}


_MONTHS = {
    name: idx
    for idx, name in enumerate(
        [
            "january", "february", "march", "april", "may", "june",
            "july", "august", "september", "october", "november", "december",
        ],
        start=1,
    )
}
_MONTH_ALT = "|".join(_MONTHS)
_DATE_RANGE_PATTERNS = [
    # ISO: 2026-06-01 to 2026-07-30
    re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2}).{1,15}?(\d{4})-(\d{1,2})-(\d{1,2})", re.IGNORECASE),
    # "1st of June" to "30th of July" (optional trailing year)
    re.compile(
        rf"(\d{{1,2}})\w*\s+of\s+({_MONTH_ALT})(?:\s+(\d{{4}}))?.{{1,15}}?"
        rf"(\d{{1,2}})\w*\s+of\s+({_MONTH_ALT})(?:\s+(\d{{4}}))?",
        re.IGNORECASE,
    ),
    # "June 1" to "July 30" (optional trailing year)
    re.compile(
        rf"({_MONTH_ALT})\s+(\d{{1,2}})\w*(?:,?\s+(\d{{4}}))?.{{1,15}}?"
        rf"({_MONTH_ALT})\s+(\d{{1,2}})\w*(?:,?\s+(\d{{4}}))?",
        re.IGNORECASE,
    ),
]


def _extract_date_range(feedback: str) -> tuple[date, date] | None:
    """Best-effort extraction of a start/end date from free-text feedback
    (e.g. "summer sale from 1st of June to 30th of July"). Used only by the
    offline heuristic fallback — the LLM path handles this via prompt
    instructions instead. Returns None if no recognizable range is found."""
    if not feedback:
        return None
    today = date.today()

    match = _DATE_RANGE_PATTERNS[0].search(feedback)
    if match:
        y1, mo1, d1, y2, mo2, d2 = match.groups()
        try:
            return date(int(y1), int(mo1), int(d1)), date(int(y2), int(mo2), int(d2))
        except ValueError:
            return None

    for pattern, month_first in ((_DATE_RANGE_PATTERNS[1], False), (_DATE_RANGE_PATTERNS[2], True)):
        match = pattern.search(feedback)
        if not match:
            continue
        groups = match.groups()
        if month_first:
            mo1, d1, y1, mo2, d2, y2 = groups
        else:
            d1, mo1, y1, d2, mo2, y2 = groups
        try:
            start = date(int(y1) if y1 else today.year, _MONTHS[mo1.lower()], int(d1))
            end = date(int(y2) if y2 else today.year, _MONTHS[mo2.lower()], int(d2))
        except (ValueError, KeyError):
            continue
        if end < start:
            end = end.replace(year=end.year + 1)
        return start, end

    return None


def _timed_next_steps(start: date, end: date, product_name: str, primary_problem: str) -> list[dict]:
    midpoint = start + (end - start) / 2
    follow_up = max(start, end - timedelta(days=3))
    return [
        {
            "step": 1,
            "action": (
                f"Launch {product_name} outreach on {start.strftime('%B %d')} at the start of the "
                f"promotion window, framed around solving {primary_problem}."
            ),
            "expected_impact": "Captures early interest right as the promotion opens.",
        },
        {
            "step": 2,
            "action": f"Send a mid-window check-in around {midpoint.strftime('%B %d')} with updated offer details.",
            "expected_impact": "Re-engages contacts who haven't converted yet while the promotion is still live.",
        },
        {
            "step": 3,
            "action": (
                f"Send a final follow-up by {follow_up.strftime('%B %d')}, before the "
                f"{end.strftime('%B %d')} deadline, creating urgency to act before it ends."
            ),
            "expected_impact": "Converts remaining interest before the promotion window closes.",
        },
    ]


_OFFER_LABEL_LINE = re.compile(
    r"^\s*(campaign period|special offer|primary goal|occasion)\s*:\s*(.+)$", re.IGNORECASE
)
_OFFER_DURATION = re.compile(r"(\d+)\s*day", re.IGNORECASE)
_OFFER_INCLUDES_TRIGGER = re.compile(r"includes\s*:?\s*$", re.IGNORECASE)


def _parse_offer_text(feedback: str) -> dict | None:
    """Parse a human-written promotional offer out of free-text feedback,
    e.g. a title line, a description paragraph, an unmarked list of
    deliverables introduced by an "includes" line, then labeled lines
    (Campaign Period / Special Offer / Primary Goal / Occasion). Returns
    None if the text doesn't look like an offer (no parseable campaign
    period), so ordinary edit feedback is left untouched."""
    fields: dict[str, str] = {}
    includes: list[str] = []
    description_lines: list[str] = []
    name = None
    in_includes = False

    for raw_line in feedback.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if re.fullmatch(r"offer:?", line, re.IGNORECASE):
            continue

        label_match = _OFFER_LABEL_LINE.match(line)
        if label_match:
            fields[label_match.group(1).lower()] = label_match.group(2).strip()
            in_includes = False
            continue

        if _OFFER_INCLUDES_TRIGGER.search(line) or "package includes" in line.lower():
            in_includes = True
            continue

        if in_includes:
            includes.append(line)
        elif name is None:
            name = line
        else:
            description_lines.append(line)

    duration_match = _OFFER_DURATION.search(fields.get("campaign period", ""))
    if not duration_match:
        return None

    primary_goal = None
    if "primary goal" in fields:
        parts = re.split(r",|\band\b", fields["primary goal"])
        primary_goal = [p.strip().rstrip(".") for p in parts if p.strip()]

    return {
        "name": name,
        "occasion": fields.get("occasion"),
        "description": " ".join(description_lines) or None,
        "campaign_period": {"duration_days": int(duration_match.group(1))},
        "special_offer": fields.get("special offer"),
        "primary_goal": primary_goal,
        "includes": includes,
    }


def _extract_offer(feedback: str) -> dict | None:
    """Extract a structured promotional offer from edit feedback, whether
    pasted as JSON or written as plain text (see `_parse_offer_text`).
    Returns None if the feedback isn't an offer, so normal free-text
    revisions (e.g. "make the target a business owner") are unaffected."""
    parsed = safe_json_loads(feedback)
    if isinstance(parsed, dict):
        if isinstance(parsed.get("offer"), dict):
            return parsed["offer"]
        if "name" in parsed and ("campaign_period" in parsed or "includes" in parsed):
            return parsed
    return _parse_offer_text(feedback)


def _offer_next_steps(offer: dict, product_name: str) -> list[dict]:
    duration = (offer.get("campaign_period") or {}).get("duration_days") or 14
    includes = offer.get("includes") or []
    offer_name = offer.get("name") or offer.get("special_offer") or "this offer"

    mid_day = max(2, duration // 2)
    final_start = max(mid_day + 1, duration - 2)
    final_label = f"Day {final_start}-{duration}" if final_start < duration else f"Day {duration}"

    def _chunk(items: list[str], idx: int, size: int = 2) -> list[str]:
        return items[idx * size : idx * size + size]

    return [
        {
            "step": 1,
            "action": (
                f"Day 1: Launch {product_name} outreach for {offer_name}, kicking off with "
                f"{', '.join(_chunk(includes, 0)) or 'the campaign announcement'}."
            ),
            "expected_impact": "Gets the promotion in front of customers right as the window opens.",
        },
        {
            "step": 2,
            "action": (
                f"Day {mid_day}: Mid-campaign push covering "
                f"{', '.join(_chunk(includes, 1)) or 'ongoing promotional content'} to re-engage "
                "existing customers who haven't responded yet."
            ),
            "expected_impact": "Keeps the offer visible and converts contacts who needed a second touch.",
        },
        {
            "step": 3,
            "action": (
                f"{final_label}: Final push using "
                f"{', '.join(_chunk(includes, 2)) or 'a last-call reminder'} before the "
                f"{duration}-day window closes, tracked via campaign performance/analytics."
            ),
            "expected_impact": "Converts remaining interest before the offer ends.",
        },
    ]


def _personalization_hook(research_result: dict) -> str | None:
    """Best-effort single-sentence opening line grounded in the most recent
    `recent_activity` item, falling back to the first `current_focus`
    observation — mirrors the LLM path's instruction to cite a specific,
    real signal or return None rather than invent one."""
    for activity in research_result.get("recent_activity", []) or []:
        title = activity.get("title")
        if title:
            return f"Saw your recent {activity.get('activity_type') or 'update'}: {title}."
    for focus in research_result.get("current_focus", []) or []:
        observation = focus.get("observation")
        if observation:
            return f"Noticed {observation}."
    return None


def _heuristic_strategy(group: list[dict], selected_product: dict, feedback: str | None) -> dict:
    pain_point_counts: dict[str, int] = {}
    company_names = []
    for member in group:
        research_result = member.get("research_result") or {}
        company_names.append(
            (research_result.get("client_profile", {}) or {}).get("company_name")
            or member.get("company")
            or "your business"
        )
        for p in research_result.get("pain_points", []):
            issue = _pain_point_issue(p)
            if issue:
                pain_point_counts[issue.lower()] = pain_point_counts.get(issue.lower(), 0) + 1

    personalization_hook = _personalization_hook(group[0].get("research_result") or {})
    primary_problem = max(pain_point_counts, key=pain_point_counts.get) if pain_point_counts else "manual marketing"
    target = "Business owner / marketing manager"
    offer = _extract_offer(feedback) if feedback else None
    date_range = _extract_date_range(feedback) if not offer and feedback else None

    if feedback:
        lowered = feedback.lower()
        if "business owner" in lowered:
            target = "Business owner"
        if "retention" in lowered:
            primary_problem = "customer retention"

    company_label = company_names[0] if len(company_names) == 1 else f"{len(company_names)} businesses in this group"
    value_proposition = (
        f"Automate {primary_problem.replace('manual ', '')} for "
        f"{company_label} without adding manual work."
    )
    if offer:
        occasion_or_special = offer.get("occasion") or offer.get("special_offer")
        if occasion_or_special:
            value_proposition += f" Built around {offer.get('name') or 'the offer'} ({occasion_or_special})."

    product_name = selected_product.get("product_id", "the product")
    channel = "Email"
    objective = "Generate product demo"
    message_angle = (
        f"Reduce {primary_problem}, opening with their recent activity: {personalization_hook}"
        if personalization_hook
        else f"Reduce {primary_problem}"
    )

    if offer:
        next_steps = _offer_next_steps(offer, product_name)
        if offer.get("primary_goal"):
            objective = "; ".join(offer["primary_goal"])
            message_angle = objective
    elif date_range:
        next_steps = _timed_next_steps(date_range[0], date_range[1], product_name, primary_problem)
    else:
        next_steps = [
            {
                "step": 1,
                "action": f"Introduce {product_name} to {company_label}, framed around solving {primary_problem}.",
                "expected_impact": "Establishes relevance and gets the client to a first response.",
            },
            {
                "step": 2,
                "action": f"Launch the first {channel} touch using the value proposition above.",
                "expected_impact": "Moves the client toward the CTA (a product demonstration).",
            },
            {
                "step": 3,
                "action": "Review engagement after 2 weeks and adjust targeting/messaging based on response.",
                "expected_impact": "Keeps outreach relevant and improves conversion on future touches.",
            },
        ]

    strategy = {
        "target": target,
        "primary_problem": primary_problem,
        "product": selected_product.get("product_id"),
        "package": selected_product.get("package"),
        "value_proposition": value_proposition,
        "channel": channel,
        "cta": "Book a product demonstration",
        "personalization_hook": personalization_hook,
    }
    campaign_plan = {
        "objective": objective,
        "message_angle": message_angle,
        "cta": "Book a demo",
        "next_steps": next_steps,
    }
    return {"strategy": strategy, "campaign_plan": campaign_plan, "offer": offer}


def _build_strategy(group: list[dict], selected_product: dict, feedback: str | None) -> dict:
    prompt = build_strategy_prompt(group, selected_product, feedback)
    raw = call_llm(PLANNER_SYSTEM_PROMPT, prompt)
    _note_llm_warning("Strategy/campaign plan generation")
    parsed = safe_json_loads(raw)
    if (
        isinstance(parsed, dict)
        and isinstance(parsed.get("strategy"), dict)
        and isinstance(parsed.get("campaign_plan"), dict)
        and parsed["campaign_plan"].get("next_steps")
    ):
        parsed.setdefault("offer", _extract_offer(feedback) if feedback else None)
        return parsed
    if not get_last_llm_warning():
        _note_schema_mismatch("Strategy/campaign plan generation")
    return _heuristic_strategy(group, selected_product, feedback)


def build_plan_and_report(
    group: list[dict], product: dict, selected_product: dict, feedback: str | None, base_warnings: list | None
) -> dict:
    """Generate strategy/campaign_plan/campaign_plan_report for `selected_product`
    (and its full `product` doc), clearing and collecting this module's LLM-warning
    accumulator the same way `planner_agent` does. Shared by `planner_agent` (initial
    plan) and `human_approval_node`'s product-switch path (app/graph/workflow.py) —
    a newly picked product needs this same regeneration, not a reuse of the plan text
    written for the originally recommended product."""
    _warnings().clear()
    plan = _build_strategy(group, selected_product, feedback)
    # Force the deterministically-selected product id onto the strategy
    # rather than trusting the LLM to echo it back correctly — the strategy
    # prompt's schema doesn't even request a "product" key, so an
    # LLM-generated strategy always left this unset, causing
    # campaign_agent._resolve_product to silently fall back to the wrong
    # hardcoded product (and its website/landing pages) for every
    # LLM-generated plan. selected_product was already computed by the
    # caller, independent of the LLM strategy call, so it's always correct.
    plan["strategy"]["product"] = selected_product["product_id"]
    offer = plan.get("offer")
    if offer:
        # Stashed inside campaign_plan (rather than a new SalesState key) so it
        # survives into contact_plans on approval without a state-schema change.
        plan["campaign_plan"]["offer"] = offer
    all_warnings = (base_warnings or []) + _warnings()
    campaign_plan_report = build_campaign_plan_report(
        selected_product,
        product,
        plan["strategy"],
        plan["campaign_plan"],
        applies_to=[member["company"] for member in group],
        offer=offer,
        llm_warnings=all_warnings,
    )
    return {
        "strategy": plan["strategy"],
        "campaign_plan": plan["campaign_plan"],
        "campaign_plan_report": campaign_plan_report,
        "llm_warnings": all_warnings,
    }


def planner_agent(state: SalesState) -> dict:
    group = get_current_group(state)
    representative = group[0]
    research_result = representative["research_result"]
    research_report = representative.get("research_report", "")
    products = load_products()
    feedback = state.get("feedback") if state.get("approval_status") == "edit" else None

    if len(products) == 1:
        product = products[0]
        package_info = _select_package(product, research_result)
        selected_product = {
            "product_id": product["product_id"],
            "selection_method": "single_available_product",
            **package_info,
        }
        product_selection_required = False
    else:
        matches = _match_products(group, products)
        best = max(matches, key=lambda m: m["match_score"])
        product = next(p for p in products if p["product_id"] == best["product_id"])
        package_info = _select_package(product, research_result)
        selected_product = {
            "product_id": best["product_id"],
            "match_score": best["match_score"],
            "selection_method": "product_matching",
            "reason": best.get("reason", []),
            **package_info,
        }
        product_selection_required = True

    plan_result = build_plan_and_report(group, product, selected_product, feedback, state.get("llm_warnings"))

    return {
        "product_options": products,
        "selected_product": selected_product,
        "product_selection_required": product_selection_required,
        "client_profile": research_result.get("client_profile") or {},
        "research_result": research_result,
        "research_report": research_report,
        "strategy": plan_result["strategy"],
        "campaign_plan": plan_result["campaign_plan"],
        "campaign_plan_report": plan_result["campaign_plan_report"],
        "approval_status": "pending",
        "feedback": "",
        "llm_warnings": plan_result["llm_warnings"],
    }
