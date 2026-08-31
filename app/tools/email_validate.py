"""Email format validation and normalization for the Research Agent's
contact-count rules (`number_of_contacts` counts only unique, valid emails).

This is a syntactic well-formedness check only — no SMTP/MX/deliverability
lookup is performed (no network guarantee available offline, and this
project's existing email handling is presence-only elsewhere too). It does
NOT blocklist any domain (e.g. `example.com`) since the test suite's stub
data legitimately uses such addresses — "valid" here means "well-formed",
not "reputable".
"""

from __future__ import annotations

import re

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


def is_valid_email(email: str | None) -> bool:
    if not email or not isinstance(email, str):
        return False
    candidate = email.strip()
    if not candidate or " " in candidate:
        return False
    return bool(_EMAIL_RE.fullmatch(candidate))


def normalize_email(email: str | None) -> str:
    return (email or "").strip().lower()
