"""Execution-side tools shared by the Campaign and Communication Agents.

Templates are execution assets, kept separate from `knowledge/products/`
(what we sell) per the architecture doc. They are persisted as JSON files
under `app/templates/<channel>/` so successful templates can be reused
across campaigns. `send_email`/`schedule_email` are the SMTP fallback path
used by `communication_agent.py` when no MCP server is configured — the
Campaign Agent itself only prepares content (never dispatches). `send_email`
sends for real over SMTP (e.g. Mailtrap); `schedule_email` and the
CRM/campaign-platform calls below remain mocked pending a real job scheduler.
"""

from __future__ import annotations

import html
import json
import logging
import re
import smtplib
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

logger = logging.getLogger(__name__)


def _redact_email(email: str) -> str:
    """Mask a recipient address for logging, e.g. 'jane@example.com' -> 'j***@example.com'."""
    local, _, domain = (email or "").partition("@")
    if not domain:
        return "***"
    return f"{local[:1]}***@{domain}"


TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"

DEFAULT_SEQUENCE_OFFSETS = (0, 3, 7)  # days: initial send, follow-up 1, follow-up 2

# Bumped whenever the placeholder/content contract templates are generated
# under changes (e.g. the campaign_details-grounded prompt) — templates saved
# under an older version are treated as stale and regenerated rather than
# silently reused, since their content may not match the current contract.
CURRENT_PLACEHOLDER_SCHEMA_VERSION = 6


def find_template(customer_type: str, channel: str, campaign_goal: str, step: int = 1) -> dict | None:
    """Look for an existing template matching the customer type/goal/step.
    Templates saved before per-step sequencing existed have no "step" key —
    treat those as step 1 so they keep resolving. Templates saved under an
    older placeholder_schema_version are ignored (treated as stale) so they
    regenerate under the current contract.
    """
    channel_dir = TEMPLATES_DIR / channel
    if not channel_dir.exists():
        return None

    for path in channel_dir.glob("*.json"):
        template = json.loads(path.read_text(encoding="utf-8"))
        if (
            template.get("customer_type") == customer_type
            and template.get("campaign_goal") == campaign_goal
            and template.get("step", 1) == step
            and template.get("placeholder_schema_version", 1) == CURRENT_PLACEHOLDER_SCHEMA_VERSION
        ):
            return template
    return None


def compute_sequence_offsets(step_count: int) -> list[int]:
    """Day-offsets (from now) for each step in a sequence of length
    `step_count`. Step 1 is always offset 0 (sent immediately, not
    scheduled). Uses DEFAULT_SEQUENCE_OFFSETS when it already has enough
    entries; otherwise extends by a constant 4-day gap per extra step.
    """
    if step_count <= 0:
        return []
    offsets = list(DEFAULT_SEQUENCE_OFFSETS[:step_count])
    while len(offsets) < step_count:
        offsets.append(offsets[-1] + 4)
    return offsets


def compute_send_at(offset_days: int, *, now: datetime | None = None) -> str:
    """ISO-8601 timestamp `offset_days` days from `now` (default: current UTC time)."""
    base = now or datetime.now(timezone.utc)
    return (base + timedelta(days=offset_days)).isoformat()


def parse_campaign_start_at(value: str | None) -> datetime | None:
    """Parse an optional ISO-8601 `campaign_start_at` into a `datetime` for
    use as `compute_send_at`'s `now=` anchor. Returns None (meaning "start
    now") for a missing/unparseable value, so a malformed value degrades to
    the unchanged default behavior instead of crashing the campaign run."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def save_template(template: dict, channel: str) -> Path:
    """Persist a newly generated template for future reuse."""
    channel_dir = TEMPLATES_DIR / channel
    channel_dir.mkdir(parents=True, exist_ok=True)
    path = channel_dir / f"{template['template_id']}.json"
    path.write_text(json.dumps(template, indent=2), encoding="utf-8")
    return path


def personalize_template(template: dict, variables: dict) -> dict:
    """Fill `{{placeholder}}` variables in a template's subject/body."""
    personalized = dict(template)
    for field in ("subject", "body"):
        if field in personalized:
            text = personalized[field]
            for key, value in variables.items():
                text = text.replace(f"{{{{{key}}}}}", str(value))
            personalized[field] = text
    return personalized


_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _html_to_plain_text(body_html: str) -> str:
    """Derive a plain-text fallback from an HTML campaign body (for
    text-only mail clients) — `body` is real HTML (e.g. "<p>...</p>",
    generated by the Campaign Agent, see app/agents/campaign_agent.py),
    not plain text, so this strips tags rather than the reverse. `<p>`/
    `<br>` become line breaks; everything else is stripped and HTML
    entities are unescaped."""
    text = re.sub(r"(?i)<br\s*/?>", "\n", body_html)
    text = re.sub(r"(?i)</p>", "\n\n", text)
    text = _HTML_TAG_RE.sub("", text)
    return html.unescape(text).strip()


def send_email(to: str, subject: str, body: str, sender_details: dict | None = None) -> dict:
    """Send an email immediately over SMTP using the operator's configured
    credentials (see `app/config.py::get_sender_details` — Mailtrap or any
    other SMTP provider). Falls back to a "skipped" mock result if SMTP
    isn't configured, and to a "failed" result if the send itself errors,
    so a misconfigured/unreachable provider never crashes the campaign run.
    """
    sender_details = sender_details or {}
    smtp = sender_details.get("smtp") or {}
    host, port, username, password = (
        smtp.get("host"),
        smtp.get("port"),
        smtp.get("username"),
        smtp.get("password"),
    )
    if not host or not port:
        logger.warning("send_email: SMTP not configured — skipping real send to %r", _redact_email(to))
        return {"status": "skipped_no_smtp_config", "to": to, "subject": subject}

    from_email = sender_details.get("sender_email") or username
    from_name = sender_details.get("sender_name")

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = f"{from_name} <{from_email}>" if from_name else from_email
    message["To"] = to
    message.set_content(_html_to_plain_text(body))
    message.add_alternative(body, subtype="html")

    try:
        with smtplib.SMTP(host, int(port), timeout=10) as server:
            server.starttls()
            if username and password:
                server.login(username, password)
            server.send_message(message)
    except Exception as exc:  # noqa: BLE001 - any SMTP/network error should degrade, not crash the run
        logger.warning("send_email: SMTP send to %r failed: %s", _redact_email(to), exc)
        return {"status": "failed", "to": to, "subject": subject, "error": str(exc)}

    return {"status": "sent", "to": to, "subject": subject}


def schedule_email(to: str, subject: str, body: str, send_at: str) -> dict:
    """Mock scheduled email — sending `send_email` immediately would send
    follow-up steps early, and there's no job scheduler wired up yet to fire
    it at `send_at`. Replace with a real provider/MCP integration + job
    scheduler in Phase 3."""
    return {"status": "scheduled", "to": to, "subject": subject, "send_at": send_at}


def create_campaign(name: str, channel: str) -> dict:
    """Mock campaign-platform campaign creation."""
    return {"campaign_id": f"camp_{name.lower().replace(' ', '_')}", "channel": channel}


def launch_campaign(campaign_id: str) -> dict:
    """Mock campaign launch."""
    return {"campaign_id": campaign_id, "status": "launched"}
