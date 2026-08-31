"""Research-only runner: get a research report for one company without
running the planner/approval/campaign/email/communication pipeline, and
without pushing the contact to BoomConsole (DB sync is skipped here).

Calls `research_agent()` directly instead of going through the LangGraph
workflow, so nothing beyond research itself happens (no campaign, no email).
Also computes a recommended product for this contact using the same product-
matching logic the Planner Agent uses, and appends it to the saved report.
Saves the resulting report as a .md file under `research_report/`.

Usage:
    python -m app.research_only "American Tauros Jewelry" --website https://americantaurosjewelry.com/
    python -m app.research_only "Some Other Company"
"""

from __future__ import annotations

import argparse
import re
from contextlib import contextmanager
from pathlib import Path

import app.agents.research_agent as research_agent_module
from app.agents.planner_agent import _match_products, _select_package
from app.knowledge.products import load_products
from app.tools.contact_store import load_contact

PROJECT_ROOT = Path(__file__).resolve().parent.parent
REPORTS_DIR = PROJECT_ROOT / "research_report"


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    return slug or "company"


@contextmanager
def _no_db_sync():
    """Research-only runs shouldn't push contacts to BoomConsole — swap
    `sync_researched_contact` for a no-op just for the duration of this call,
    instead of touching `research_agent.py`'s shared pipeline behavior."""
    original = research_agent_module.sync_researched_contact
    research_agent_module.sync_researched_contact = lambda record: {
        "ok": False,
        "error": "DB sync skipped - research-only run",
    }
    try:
        yield
    finally:
        research_agent_module.sync_researched_contact = original


def _recommended_product_section(company_name: str, research_result: dict) -> str:
    """Recommend a product for this contact using the Planner's own
    product-matching logic (`_match_products`/`_select_package`), without
    running the rest of planning (no strategy/campaign plan/human approval)."""
    products = load_products()
    if not products:
        return "## Recommended Product\nNo products configured.\n"

    group = [{"company": company_name, "research_result": research_result}]

    if len(products) == 1:
        product = products[0]
        package_info = _select_package(product, research_result)
        lines = [
            "## Recommended Product",
            f"- Product: {product.get('name') or product['product_id']}",
            f"- Selection method: only product configured",
            f"- Recommended package: {package_info.get('package') or 'None'}",
            f"- Package reason: {package_info.get('package_reason')}",
        ]
        return "\n".join(lines) + "\n"

    matches = _match_products(group, products)
    best = max(matches, key=lambda m: m["match_score"])
    product = next(p for p in products if p["product_id"] == best["product_id"])
    package_info = _select_package(product, research_result)
    reasons = best.get("reason") or []
    if isinstance(reasons, str):
        reasons = [reasons]

    lines = [
        "## Recommended Product",
        f"- Product: {product.get('name') or product['product_id']}",
        f"- Match score: {best.get('match_score')}",
        f"- Recommended package: {package_info.get('package') or 'None'}",
        f"- Package reason: {package_info.get('package_reason')}",
        "- Why this product fits:",
    ]
    lines += [f"  - {reason}" for reason in reasons] or ["  - No specific reason returned."]
    return "\n".join(lines) + "\n"


def _bullets(items: list, empty: str = "None found.") -> str:
    if not items:
        return empty
    return "\n".join(f"- {item}" for item in items)


def _contact_details_section(record: dict) -> str:
    """Everything the contact's saved JSON record carries beyond what
    `build_research_report` already renders from `deep_research` alone:
    contact info, key people, decision makers, lead score, and metadata —
    same fields visible in app/data/contacts/*.json."""
    social_links = record.get("social_links") or {}
    key_people = record.get("key_people") or []
    decision_makers = record.get("decision_makers") or []
    metadata = record.get("metadata") or {}

    lines = [
        "## Contact Details",
        f"- Email: {record.get('email') or 'Unknown'}",
        f"- Phone: {record.get('phone') or 'Unknown'}",
        f"- Location: {record.get('location') or 'Unknown'}",
        f"- Lead score: {record.get('lead_score') if record.get('lead_score') is not None else 'Unknown'}",
        "",
        "### Social Links",
        _bullets([f"{platform}: {url}" for platform, url in social_links.items() if url]),
        "",
        "### Key People",
        _bullets(
            [
                f"{p.get('name')}" + (f" — {p.get('title')}" if p.get("title") else "")
                + (f" ({p.get('linkedin')})" if p.get("linkedin") else "")
                for p in key_people
            ],
            empty="None found.",
        ),
        "",
        "### Decision Makers",
        _bullets(
            [
                f"{d.get('name')}" + (f" — {d.get('title')}" if d.get("title") else "")
                for d in decision_makers
            ],
            empty="None identified.",
        ),
        "",
        "### Metadata",
        f"- Mode: {metadata.get('mode') or 'Unknown'}",
        f"- Campaign goal: {metadata.get('campaign_goal') or 'None'}",
        f"- Campaign query: {metadata.get('campaign_query') or 'None'}",
        f"- Saved at: {metadata.get('saved_at') or 'Unknown'}",
    ]
    return "\n".join(lines) + "\n"


def _full_evidence_section(deep_research: dict) -> str:
    """The full evidence trail (claim/support/confidence, not just source/url
    as shown in the main report's Sources section) — same shape as
    `deep_research.evidence` in the saved contact JSON."""
    evidence = deep_research.get("evidence") or []
    if not evidence:
        return "## Full Evidence Trail\nNo evidence recorded.\n"

    lines = ["## Full Evidence Trail"]
    for e in evidence:
        if not isinstance(e, dict):
            continue
        lines.append(f"- Claim: {e.get('claim', '(no claim)')}")
        lines.append(f"  - Source: {e.get('source_type', 'other')} — {e.get('source_title', '')} ({e.get('url', '')})")
        if e.get("support"):
            lines.append(f"  - Support: {e['support']}")
        lines.append(f"  - Confidence: {e.get('confidence', 'unknown')}")
    return "\n".join(lines) + "\n"


def run_research_only(company_name: str, website: str | None = None) -> Path:
    """Research one company (no DB sync, no campaign/email) and save its
    report - including contact details, full evidence trail, and a
    recommended-product section - to research_report/<slug>.md. Returns the
    path to the saved report.
    """
    contact_entry: dict = {"company_name": company_name}
    if website:
        contact_entry["website"] = website

    state = {"campaign_request": {"contacts": [contact_entry]}}
    with _no_db_sync():
        result = research_agent_module.research_agent(state)

    report = result.get("research_report", "(no report generated)")
    research_result = result.get("research_result") or {}

    record = load_contact(company_name, website) or {}
    sections = [report]
    if record:
        sections.append(_contact_details_section(record))
    sections.append(_full_evidence_section(research_result))
    sections.append(_recommended_product_section(company_name, research_result))
    report = "\n\n".join(sections)

    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = REPORTS_DIR / f"{_slugify(company_name)}_research_report.md"
    out_path.write_text(report, encoding="utf-8")
    return out_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Run research-only (no campaign/email/DB sync) for one company.")
    parser.add_argument("company_name", help="Company name to research")
    parser.add_argument("--website", default=None, help="Known website (optional, improves accuracy)")
    args = parser.parse_args()

    out_path = run_research_only(args.company_name, args.website)
    print(f"Report saved to: {out_path}")


if __name__ == "__main__":
    main()
