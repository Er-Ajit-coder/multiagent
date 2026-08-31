"""Shared human-readable formatting helpers for the report renderers under
`app/reports/` (research report, campaign plan report, ...)."""

from __future__ import annotations


def bullet_list(items: list, empty: str = "None identified.") -> str:
    if not items:
        return empty
    lines = []
    for item in items:
        if isinstance(item, dict):
            label = item.get("issue") or item.get("name") or item.get("claim") or str(item)
            extra = []
            if item.get("confidence"):
                extra.append(f"confidence: {item['confidence']}")
            if item.get("basis"):
                basis = item["basis"]
                extra.append(f"basis: {'; '.join(basis) if isinstance(basis, list) else basis}")
            if item.get("website"):
                extra.append(f"website: {item['website']}")
            if item.get("role"):
                extra.append(f"role: {item['role']}")
            suffix = f" ({', '.join(extra)})" if extra else ""
            lines.append(f"- {label}{suffix}")
        else:
            lines.append(f"- {item}")
    return "\n".join(lines)
