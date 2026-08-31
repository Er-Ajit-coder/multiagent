"""Human-readable rendering of a structured research_result.

Purely a presentation layer over the JSON the Research Agent already
produces — the Planner Agent never consumes this, only the structured
`research_result` dict.
"""

from __future__ import annotations

from app.reports.formatting import bullet_list as _bullet_list


def build_research_report(research_result: dict) -> str:
    profile = research_result.get("client_profile", {}) or {}
    business_overview = research_result.get("business_overview", {}) or {}
    online_presence = research_result.get("online_presence", {}) or {}
    customer_insights = research_result.get("customer_insights", {}) or {}
    evidence = research_result.get("evidence", []) or []

    company_name = profile.get("company_name") or profile.get("company") or "Unknown company"

    sections = [
        "Client Research Report",
        "",
        f"## 1. Executive Summary",
        f"Research summary for {company_name}. "
        f"{profile.get('description') or 'No description available from evidence.'}",
        "",
        "## 2. Company Profile",
        f"- Company: {company_name}",
        f"- Website: {profile.get('website') or 'Unknown'}",
        f"- Industry: {profile.get('industry') or 'Unknown'}",
        f"- Business type: {profile.get('business_type') or 'Unknown'}",
        f"- Location: {profile.get('location') or 'Unknown'}",
        "",
        "## 3. Business Overview",
        f"- Business model: {business_overview.get('business_model') or 'Unknown'}",
        f"- Primary business: {business_overview.get('primary_business') or 'Unknown'}",
        f"- Locations: {', '.join(business_overview.get('locations', []) or []) or 'Unknown'}",
        f"- Business segments: {', '.join(business_overview.get('business_segments', []) or []) or 'Unknown'}",
        "",
        "## 4. Products & Services",
        _bullet_list(research_result.get("products_services", [])),
        "",
        "## 5. Target Audience",
        _bullet_list(research_result.get("target_audience", [])),
        "",
        "## 6. Online Presence",
        f"- Website: {online_presence.get('website') or 'Unknown'}",
        f"- Facebook: {online_presence.get('facebook') or 'Not found'}",
        f"- Instagram: {online_presence.get('instagram') or 'Not found'}",
        f"- LinkedIn: {online_presence.get('linkedin') or 'Not found'}",
        f"- YouTube: {online_presence.get('youtube') or 'Not found'}",
        f"- Other: {', '.join(online_presence.get('other', []) or []) or 'None'}",
        "",
        "## 7. Recent Business Activity",
        _bullet_list(
            [
                f"{a.get('title') or 'Activity'} ({a.get('activity_type', 'other')}, "
                f"{a.get('date') or 'date unknown'}): {a.get('summary', '')}"
                for a in research_result.get("recent_activity", []) or []
            ],
            empty="No recent activity found.",
        ),
        "",
        "## 8. Current Focus",
        _bullet_list(
            [
                f"{f.get('observation', '')} (confidence: {f.get('confidence', 'unknown')})"
                for f in research_result.get("current_focus", []) or []
            ],
            empty="No inferred focus areas.",
        ),
        "",
        "## 9. Marketing Channels",
        _bullet_list(research_result.get("marketing_channels", [])),
        "",
        "## 10. Customer Insights",
        f"- Positive feedback: {', '.join(customer_insights.get('positive_feedback', []) or []) or 'None found'}",
        f"- Negative feedback: {', '.join(customer_insights.get('negative_feedback', []) or []) or 'None found'}",
        f"- Common complaints: {', '.join(customer_insights.get('common_complaints', []) or []) or 'None found'}",
        f"- Customer needs: {', '.join(customer_insights.get('customer_needs', []) or []) or 'None found'}",
        "",
        "## 11. Strengths",
        _bullet_list(research_result.get("strengths", [])),
        "",
        "## 12. Weaknesses",
        _bullet_list(research_result.get("weaknesses", [])),
        "",
        "## 13. Pain Points",
        _bullet_list(research_result.get("pain_points", [])),
        "",
        "## 14. Competitors",
        _bullet_list(research_result.get("competitors", [])),
        "",
        "## 15. Potential Opportunities",
        _bullet_list(research_result.get("opportunities", [])),
        "",
        "## 16. Potential Decision Makers",
        _bullet_list(research_result.get("decision_makers", []), empty="None publicly identified."),
        "",
        "## 17. Information Gaps",
        _bullet_list(research_result.get("unknowns", []), empty="No significant gaps noted."),
        "",
        "## 18. Sources",
        _bullet_list(
            [
                f"{e.get('source_type', 'other')}: {e.get('source_title') or e.get('title', '')} — {e.get('url', '')}"
                for e in evidence
            ],
            empty="No sources recorded.",
        ),
    ]

    return "\n".join(sections)
