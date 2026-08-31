"""Shared helper for parsing LLM JSON output defensively."""

from __future__ import annotations

import json
import re


def safe_json_loads(text: str):
    """Parse JSON from LLM output, tolerating ```json fences. Returns None on failure."""
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    fence_match = re.search(r"```(?:json)?\s*(.*?)```", stripped, re.DOTALL)
    if fence_match:
        stripped = fence_match.group(1).strip()
    try:
        return json.loads(stripped)
    except (json.JSONDecodeError, TypeError):
        return None
