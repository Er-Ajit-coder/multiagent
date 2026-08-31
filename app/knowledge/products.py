"""Product knowledge loading, shared by the Planner and Research agents.

Owns reading/normalizing `app/knowledge/products/*.json`. The Planner uses
this to match/select a product; the Research Agent uses it only to derive a
default sales `goal` when a campaign request doesn't supply one.
"""

from __future__ import annotations

import json
from pathlib import Path

PRODUCTS_DIR = Path(__file__).resolve().parent / "products"

# Maps a core-feature name to the client problem it addresses, used to derive
# `problems_solved` for product files that describe features but not problems
# directly (e.g. detailed product-overview exports).
FEATURE_PROBLEM_MAP = {
    "email campaigns": "manual campaign management",
    "sms campaigns": "manual campaign management",
    "content management": "manual content creation",
    "contact management": "disorganized contact management",
    "inbox": "fragmented customer communication",
    "analytics": "lack of marketing visibility",
    "lead generation": "lack of qualified leads",
    "ai assistant": "manual marketing execution",
    "ai-powered content editing": "manual content creation",
}


def _normalize_product(raw: dict, source_stem: str) -> dict:
    """Normalize either the simple `{product_id, ...}` schema or a detailed
    product-overview export (`{product, core_features, pricing, use_cases, ...}`)
    into the flat schema the Planner works with."""
    if "product_id" in raw:
        return raw

    product = raw.get("product", {})
    features = [f["name"] for f in raw.get("core_features", [])]

    problems_solved = []
    for feature in features:
        problem = FEATURE_PROBLEM_MAP.get(feature.lower())
        if problem and problem not in problems_solved:
            problems_solved.append(problem)
    if not problems_solved:
        problems_solved = ["manual marketing"]

    audience_text = " ".join(raw.get("use_cases", {}).get("target_audience", [])).lower()
    target_business_size = [
        size for size in ("small", "medium", "enterprise") if size in audience_text
    ]

    target_industries = [
        solution.lower() for solution in raw.get("use_cases", {}).get("industry_solutions", [])
    ]

    packages = [
        {"name": plan["id"], "description": plan.get("description", "")}
        for plan in raw.get("pricing", {}).get("plans", [])
    ]

    return {
        "product_id": source_stem.replace("-", "_"),
        "name": product.get("name", source_stem),
        "brand": product.get("brand", ""),
        "description": product.get("short_description", product.get("tagline", "")),
        "website": product.get("website", ""),
        "landing_page": product.get("landing_page", ""),
        "industry_landing_pages": product.get("industry_landing_pages", []),
        "target_industries": target_industries,
        "target_business_size": target_business_size,
        "problems_solved": problems_solved,
        "features": features,
        "packages": packages,
        "campaign_details": raw.get("campaign_details", {}),
    }


def load_products() -> list[dict]:
    products = []
    for path in sorted(PRODUCTS_DIR.glob("*.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        products.append(_normalize_product(raw, path.stem))
    return products


def get_product(product_id: str | None) -> dict | None:
    """Find a normalized product by `product_id` (as stored on
    `strategy["product"]`), or None if unset/not found."""
    return next((p for p in load_products() if p.get("product_id") == product_id), None)


def build_default_goal(products: list[dict]) -> str:
    """Derive a generic sales goal from configured product knowledge, used
    when a campaign request doesn't supply an explicit `goal`."""
    if not products:
        return ""

    parts = []
    for product in products:
        name = product.get("name") or product.get("product_id", "our product")
        description = product.get("description", "")
        parts.append(f"{name} ({description})" if description else name)

    return f"Sell {', '.join(parts)} to prospects."
