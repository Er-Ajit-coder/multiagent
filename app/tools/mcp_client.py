"""Thin synchronous JSON-RPC client for the external Communication MCP
server (Streamable HTTP transport, see the operator-provided `test.md`
for the exact request/response shapes).

Built on `requests` (already a direct dependency) instead of the official
`mcp` SDK, which is async-first — the rest of this codebase is fully
synchronous, so this keeps the same style rather than bridging into
asyncio for a single call site. Every method returns `{"ok": True,
"result": ...}` or `{"ok": False, "error": ...}` and never raises, so a
misconfigured/unreachable MCP server degrades gracefully instead of
crashing the graph (same pattern as `send_email` in
`app/tools/campaign_tools.py`).
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import time

import requests

logger = logging.getLogger(__name__)

# A single 1s retry wasn't enough once a run fires many `tools/call`s
# back-to-back on the same session (e.g. one `schedule_message` per contact)
# - live runs still saw every call 400 with an empty body in that case. More
# attempts with exponential backoff gives the server's documented rate/
# timing sensitivity (see `_tool_call`) more room to clear between calls.
MCP_TOOL_CALL_MAX_RETRIES = int(os.getenv("MCP_TOOL_CALL_MAX_RETRIES", "4"))
MCP_TOOL_CALL_BACKOFF_BASE_SECONDS = float(os.getenv("MCP_TOOL_CALL_BACKOFF_BASE_SECONDS", "1"))
MCP_TOOL_CALL_BACKOFF_MAX_SECONDS = float(os.getenv("MCP_TOOL_CALL_BACKOFF_MAX_SECONDS", "10"))


def _parse_body(resp: requests.Response) -> dict:
    """Streamable HTTP servers may answer a single request with either a
    plain JSON body or an SSE-framed one (`event: message\\ndata: {...}`),
    even for non-streaming calls — this server does the latter. Extract the
    JSON-RPC envelope from whichever shape shows up."""
    content_type = resp.headers.get("Content-Type", "")
    if "text/event-stream" in content_type:
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[len("data:"):].strip())
        raise ValueError("no 'data:' line found in SSE response")
    return resp.json()


def _unwrap_tool_content(result):
    """A `tools/call` result's payload is wrapped as
    `{"content": [{"type": "text", "text": "<json>"}], ...}` per the MCP
    spec — unwrap the first text block into its parsed JSON. Falls back to
    the raw string (or the original `result`) if it isn't JSON/isn't in
    the expected shape, so an unexpected server response degrades to
    something inspectable rather than raising."""
    if not isinstance(result, dict):
        return result
    content = result.get("content")
    if not isinstance(content, list) or not content:
        return result
    first = content[0]
    if not isinstance(first, dict) or first.get("type") != "text":
        return result
    text = first.get("text", "")
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return text


def extract_campaign_id(result: dict) -> str | None:
    """`create_campaign`'s unwrapped payload has been observed as either the
    campaign fields directly, or nested under a `data` envelope (matching
    the `{"success": true, "data": {...}}` shape `list_audience_options`
    also uses) — check both, and both id key casings. Shared by the Campaign
    Agent (creates) and Communication Agent (launches, needs the id too)."""
    result = result or {}
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    for source in (result, data):
        campaign_id = source.get("campaignId") or source.get("campaign_id") or source.get("id")
        if campaign_id:
            return campaign_id
    return None


class MCPClient:
    def __init__(self, server_url: str, jwt: str, timeout: int = 15):
        self.server_url = server_url
        self.jwt = jwt
        self.timeout = timeout
        self._session_id: str | None = None
        self._ids = itertools.count(1)
        # A fresh `requests.post()` per call opens a new TCP connection each
        # time. If the server sits behind a load balancer without shared
        # session storage across backends, a connection landing on a
        # different backend than the one that issued Mcp-Session-Id (from
        # `initialize`) won't recognize that session - reusing one
        # connection via `requests.Session()` keeps every call for this
        # client pinned to the same backend, matching how a tool like
        # Postman stays on one connection across a request sequence.
        self._http = requests.Session()

    def _headers(self) -> dict:
        headers = {
            "Authorization": f"Bearer {self.jwt}",
            "Content-Type": "application/json",
            # Streamable HTTP transport (MCP spec) requires the client to
            # accept both response modes, or compliant servers reject the
            # request with 406 Not Acceptable.
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    def _call(self, method: str, params: dict | None = None, *, label: str | None = None) -> dict:
        # `method` is the JSON-RPC method - for every tool invocation that's
        # just the literal "tools/call", so logging `method` alone can't
        # distinguish e.g. a failing `list_audience_options` from a
        # succeeding `list_campaigns`. `label` (defaults to `method`) is what
        # actually gets logged, and `_tool_call` passes the real tool name.
        label = label or method
        payload = {"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params or {}}
        try:
            resp = self._http.post(self.server_url, json=payload, headers=self._headers(), timeout=self.timeout)
        except requests.RequestException as exc:
            logger.warning("MCP call %s failed: %s", label, exc)
            return {"ok": False, "error": f"request failed: {exc}"}

        session_id = resp.headers.get("Mcp-Session-Id")
        if session_id:
            self._session_id = session_id

        try:
            resp.raise_for_status()
            data = _parse_body(resp)
        except (requests.HTTPError, ValueError) as exc:
            # `HTTPError`'s message is just the status line - the server's actual
            # reason (the part that would show up in Postman) is in the response
            # body, which `raise_for_status()` never surfaces on its own.
            body = resp.text.strip()
            logger.warning("MCP call %s got a bad response (%s): %s | body: %s", label, resp.status_code, exc, body)
            detail = f" | {body}" if body else ""
            return {"ok": False, "error": f"bad response ({resp.status_code}): {exc}{detail}"}

        if "error" in data:
            return {"ok": False, "error": data["error"]}
        return {"ok": True, "result": data.get("result")}

    def _call_with_retry(self, method: str, params: dict | None = None, *, label: str | None = None) -> dict:
        """`_call` plus the exponential-backoff retry (see module-level
        `MCP_TOOL_CALL_MAX_RETRIES` docstring). Used by both `initialize()`
        and `_tool_call()` - `initialize()` previously called `_call`
        directly with no retry at all, so a single transient 400/network
        hiccup on the very first call of a session (the same rate/timing
        sensitivity `_tool_call` already retries around) left the whole
        client unusable for the rest of that run, with nothing distinguishing
        it from MCP simply not being configured."""
        response = self._call(method, params, label=label)
        attempt = 0
        while not response.get("ok") and attempt < MCP_TOOL_CALL_MAX_RETRIES:
            delay = min(MCP_TOOL_CALL_BACKOFF_BASE_SECONDS * (2**attempt), MCP_TOOL_CALL_BACKOFF_MAX_SECONDS)
            time.sleep(delay)
            response = self._call(method, params, label=label)
            attempt += 1
        return response

    def _notify(self, method: str, params: dict | None = None) -> None:
        """Fire a JSON-RPC notification (no `id`, no reply expected - the
        Streamable HTTP spec has servers answer these with a bare 202
        Accepted). Best-effort: a failure here shouldn't block the caller,
        since notifications don't carry a result to act on."""
        payload = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        try:
            resp = self._http.post(self.server_url, json=payload, headers=self._headers(), timeout=self.timeout)
            session_id = resp.headers.get("Mcp-Session-Id")
            if session_id:
                self._session_id = session_id
        except requests.RequestException as exc:
            logger.warning("MCP notification %s failed: %s", method, exc)

    def initialize(self) -> dict:
        result = self._call_with_retry(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "multiagent-product-orchestrator", "version": "1.0"},
            },
        )
        if result.get("ok"):
            # Streamable HTTP transport requires this notification before any
            # `tools/call` - without it this server 400s the first tool call
            # with an empty body (confirmed from a live run: initialize
            # succeeds, tools/call then fails with no error detail).
            self._notify("notifications/initialized")
        return result

    def _tool_call(self, name: str, arguments: dict) -> dict:
        """Unwraps the MCP tool-result envelope
        (`{"content": [{"type": "text", "text": "<json>"}], "isError": ...}`)
        into the actual payload, so callers get plain dicts instead of
        having to know this transport detail.

        Retries with exponential backoff (`MCP_TOOL_CALL_MAX_RETRIES` extra
        attempts beyond the first, doubling from
        `MCP_TOOL_CALL_BACKOFF_BASE_SECONDS` up to
        `MCP_TOOL_CALL_BACKOFF_MAX_SECONDS`) on a failed call - observed live
        that firing tool calls back-to-back on the same session (e.g.
        `list_audience_options()` immediately followed by `list_campaigns()`,
        or one `schedule_message` per contact in a loop) can 400 with an
        empty body even though the same call succeeds on its own, which
        looks like a server-side rate/timing sensitivity rather than a real
        client or payload problem. A single 1s retry wasn't always enough."""
        response = self._call_with_retry(
            "tools/call", {"name": name, "arguments": arguments}, label=f"tools/call:{name}"
        )
        if not response.get("ok"):
            return response
        result = _unwrap_tool_content(response.get("result"))
        if isinstance(response.get("result"), dict) and response["result"].get("isError"):
            return {"ok": False, "error": result}
        return {"ok": True, "result": result}

    def list_audience_options(self) -> dict:
        return self._tool_call("list_audience_options", {})

    def create_campaign(self, **arguments) -> dict:
        return self._tool_call("create_campaign", arguments)

    def list_campaigns(self) -> dict:
        return self._tool_call("list_campaigns", {})

    def get_campaign(self, campaign_id: str) -> dict:
        return self._tool_call("get_campaign", {"campaignId": campaign_id})

    def launch_campaign(self, campaign_id: str) -> dict:
        return self._tool_call("launch_campaign", {"campaignId": campaign_id})

    # --- Per-contact (1:1) messaging ---
    # Tool names/argument shapes below are placeholders: the operator's real
    # MCP server exposes per-contact send/receive/schedule/track tools, but
    # their exact names and casing aren't documented in this repo (see the
    # module docstring's note about the operator-provided `test.md`). Kept
    # isolated to these four methods so a rename only touches this file, not
    # any calling agent code.

    def send_message(
        self, *, to: str, channel: str, subject: str | None, body: str, contact_id: str | None = None
    ) -> dict:
        return self._tool_call(
            "send_message",
            {"to": to, "channel": channel, "subject": subject, "body": body, "contactId": contact_id},
        )

    def schedule_message(
        self,
        *,
        to: str,
        channel: str,
        subject: str | None,
        body: str,
        send_at: str,
        contact_id: str | None = None,
    ) -> dict:
        return self._tool_call(
            "schedule_message",
            {
                "to": to,
                "channel": channel,
                "subject": subject,
                "body": body,
                "sendAt": send_at,
                "contactId": contact_id,
            },
        )

    def list_incoming_messages(self, *, since: str | None = None) -> dict:
        return self._tool_call("list_incoming_messages", {"since": since} if since else {})

    def get_message_status(self, message_id: str) -> dict:
        return self._tool_call("get_message_status", {"messageId": message_id})
