"""Company/sender profile loading.

Owns reading `app/knowledge/company/profile.json` — the operator's own
sender identity (SMTP config, sender email/name/phone) used by the Campaign
Agent, as opposed to `app/knowledge/products/` which describes what's being
sold. The real file is user-provided and gitignored (it can hold an SMTP
password); `profile.example.json` is the committed template.
"""

from __future__ import annotations

import json
from pathlib import Path

COMPANY_PROFILE_PATH = Path(__file__).resolve().parent / "company" / "profile.json"


def load_company_profile() -> dict:
    """Read the company/sender profile if present. Returns {} on a missing
    or invalid file — never raises, matching `load_products()`'s and the
    rest of this codebase's graceful-degradation style."""
    if not COMPANY_PROFILE_PATH.exists():
        return {}
    try:
        return json.loads(COMPANY_PROFILE_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
