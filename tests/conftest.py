"""Test-suite fixtures.

Agent tests assert on the deterministic heuristic fallbacks in the agent
modules, so they must run against the offline stub regardless of whatever
LLM provider is configured in the developer's local `.env` (e.g. a live
Ollama model), which would otherwise produce differently-worded but valid
output and make exact-match assertions flaky.

Same reasoning for BoomConsole/MCP credentials: full-graph tests
(`test_workflow.py`) exercise `human_approval_node`/`campaign_agent`/
`communication_agent` without mocking `ccs`/`MCPClient`, so a real
`CLIENT_ID`/`CLIENT_SECRET`/`MCP_JWT` in `.env` would make every test run
create/sync real BoomConsole contacts, groups, and marketing campaigns
against the live services. Individual tests that DO want to exercise the
MCP path already set/monkeypatch it explicitly (see `test_communication_agent.py`
`_set_mcp_env`), so clearing it here by default only affects tests that
never opted in.
"""

import pytest

from app.tools import sent_tracker


@pytest.fixture(autouse=True)
def _force_stub_llm(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "stub")
    # `app/tools/web_search.py` resolves its own provider independently of
    # LLM_PROVIDER, defaulting to "openai" whenever OPENAI_API_KEY is set -
    # without this, any test that doesn't override SEARCH_PROVIDER itself
    # (test_web_search.py's tests do) makes a real, billed OpenAI web-search
    # call whenever a real key is present in the developer's local `.env`.
    monkeypatch.setenv("SEARCH_PROVIDER", "stub")


@pytest.fixture(autouse=True)
def _clear_external_service_credentials(monkeypatch):
    for key in ("CLIENT_ID", "CLIENT_SECRET", "MCP_SERVER_URL", "MCP_JWT"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def _isolate_sent_tracker(monkeypatch, tmp_path):
    """`sent_tracker` persists to a real file (`data/sent_campaigns.json`) so
    dedup survives across separate `langgraph dev` runs - without this,
    tests that send an email would leave a record a later, unrelated test
    could read back and wrongly skip as a duplicate."""
    monkeypatch.setattr(sent_tracker, "SENT_LOG_PATH", tmp_path / "sent_campaigns.json")
