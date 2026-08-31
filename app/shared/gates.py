"""Shared graph gates for common concerns across domains.

Graph gates wrap node functions to handle cross-cutting concerns:
- Credits/quota exhaustion (API failures requiring human attention)
- Common retry/continue/cancel decision flows

Both campaign and article graphs use the same gate implementation
to maintain consistent behavior.
"""

from __future__ import annotations

import logging
from langgraph.graph import END
from langgraph.types import interrupt

from app.config import pop_credits_exhausted
from app.graph.state import SalesState

logger = logging.getLogger(__name__)

# Fixed, generic text shown to a human at a credits-exhausted pause.
# Deliberately NOT interpolated with the raw provider exception 
# (which can contain a partially-masked API key fragment).
CREDITS_ALERT_MESSAGE = (
    "API request failed. The API key may be invalid, expired, or the usage "
    "limit/quota may have been exceeded.\n\n"
    "Please check the API credentials and limit. What would you like to do?"
)

# Decision keywords for credits gate
_CREDITS_RETRY_KEYWORDS = {"retry", "resume"}
_CREDITS_CANCEL_KEYWORDS = {"cancel", "cancelled", "canceled", "stop", "end"}
# Anything else defaults to "continue_offline"

# ─────────────────────────────────────────────────────────────────────────────
# Approval / status normalization — shared by both campaign and article gates
# ─────────────────────────────────────────────────────────────────────────────

APPROVAL_KEYWORDS = {"approve", "approved", "yes", "ok"}
EDIT_KEYWORDS = {"edit", "add", "revise", "change"}
REANALYZE_KEYWORDS = {"reanalyze", "re-analyze", "reanalyse"}
CANCEL_KEYWORDS = {"cancel", "cancelled", "canceled", "reject", "rejected"}


def _extract_text(value, key: str) -> str:
    """Extract a single key from a value that may be a dict or string."""
    if isinstance(value, dict):
        return value.get(key, "")
    return value or ""


def _normalize_credits_decision(raw: str) -> str:
    """Normalize credits gate decision to one of: retry, cancel, continue_offline."""
    lowered = str(raw or "").strip().lower()
    if lowered in _CREDITS_RETRY_KEYWORDS:
        return "retry"
    if lowered in _CREDITS_CANCEL_KEYWORDS:
        return "cancel"
    return "continue_offline"


def _with_credits_gate(name: str, node_fn):
    """Wrap a node that calls LLM/search so that API failures (quota, invalid key, rate limit)
    pause the graph for a human instead of silently continuing on offline results.

    Runs node_fn for real first (its own call_llm/search_web calls already degrade gracefully
    on any error) and only checks the credits-exhausted flag *after* it returns.
    
    Calls interrupt() at most ONCE per invocation. "Retry" is expressed as a
    credits_retry_pending flag on the returned state, consumed by a conditional edge
    that routes back to this same node for fresh execution.

    This gate is deliberately NOT skipped by AUTO_APPROVE_GATES — invalid/exhausted keys
    or rate limits are operational failures (not decisions) and should always surface.
    """

    def wrapped(state: SalesState):
        result = node_fn(state)
        exhausted = pop_credits_exhausted()
        if not exhausted:
            return {**result, "credits_retry_pending": None, "credits_cancelled": None}

        # Raw exception text (may contain a masked key fragment) goes only to the
        # server log — never into the interrupt() payload, which any UI renders verbatim.
        logger.warning(
            "%s [node=%s, provider=%s, cause=%s] — pausing for a decision "
            "(retry / continue_offline / cancel)",
            CREDITS_ALERT_MESSAGE.splitlines()[0],
            name,
            exhausted["provider"],
            exhausted["detail"],
        )

        decision = interrupt(
            {
                "credits_exhausted": True,
                "node": name,
                "provider": exhausted["provider"],
                "message": CREDITS_ALERT_MESSAGE,
                "options": ["retry", "continue_offline", "cancel"],
                "decision_options": {
                    "retry": {
                        "description": "Re-run this step now that credits are topped up.",
                        "resume_payload": {"credits_decision": "retry"},
                    },
                    "continue_offline": {
                        "description": "Keep the already-computed offline/heuristic result and proceed.",
                        "resume_payload": {"credits_decision": "continue_offline"},
                    },
                    "cancel": {
                        "description": "Stop this automation entirely — don't retry and don't "
                        "continue with degraded results.",
                        "resume_payload": {"credits_decision": "cancel"},
                    },
                },
            }
        )
        choice = decision.get("credits_decision") if isinstance(decision, dict) else decision
        normalized = _normalize_credits_decision(choice)
        return {
            **result,
            "credits_retry_pending": name if normalized == "retry" else None,
            "credits_cancelled": True if normalized == "cancel" else None,
        }

    return wrapped


def _route_after_credits_gate(name: str, next_node: str):
    """Router for every _with_credits_gate-wrapped node.
    
    Routes straight to END if gate was cancelled,
    loops back to 'name' for fresh execution if retry requested,
    otherwise proceeds to next_node normally.
    """

    def router(state: SalesState) -> str:
        if state.get("credits_cancelled"):
            return END
        return name if state.get("credits_retry_pending") == name else next_node

    return router


__all__ = [
    # Credits gate
    "CREDITS_ALERT_MESSAGE",
    "_with_credits_gate",
    "_route_after_credits_gate",
    "_normalize_credits_decision",
    # Approval/status normalization
    "APPROVAL_KEYWORDS",
    "EDIT_KEYWORDS",
    "REANALYZE_KEYWORDS",
    "CANCEL_KEYWORDS",
    "_extract_text",
]
