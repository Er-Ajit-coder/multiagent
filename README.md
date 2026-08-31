# multiagent-product-orchestrator

A LangGraph-based multi-agent system that researches prospects, matches them against
company product knowledge, and drafts and dispatches approved outreach campaigns — with a
human-approval gate over the plan, a campaign-type confirmation, a per-group email review,
and a per-group schedule/create confirmation before any real marketing campaign goes out,
and real send steps (MCP or SMTP) at the end. The graph can be driven directly (CLI,
`langgraph dev`, tests) or through a small FastAPI HTTP wrapper — see
[Run the automation API](#run-the-automation-api) below.

```text
Campaign Request -> Research -> Planner -> Human Approval -> Campaign Type Review -> Campaign
                                     ^            |
                                     +-- edit -----+
                                     +-- reject ---+
                                     |
                          (reanalyze routes back to Research)

Article Request -> Research -> Article Writer -> Article Approval -> Publish
                                      ^                    |
                                      +------ edit --------+
                                                        -> Email Review -> Communication

  Campaign -> Email Review -> Schedule Review -> Communication -> Reply -> END
                   ^                |
                   +-- (loops once per audience group) --+
```

Contacts are grouped by industry: each group gets one Planner-generated plan and one
approval pause (not one per contact). That loop repeats per group — once every group is
approved, a one-time **Campaign Type Review** confirms which email campaign type to use for
every group's content, then the **Campaign Agent** drafts content for every approved contact
(leaving each sequence step `pending_dispatch`) and, once per contact-group, prepares one
real MCP campaign's content targeting that group's own BoomConsole-synced audience. Two more
gates then pause once per audience group before that campaign is actually created: **Email
Review** (approve, edit, or skip the drafted subject/body) followed immediately by
**Schedule Review** (confirm the send time and audience, which is what actually calls the
MCP server's `create_campaign`). The Communication Agent then sends/schedules every
`pending_dispatch` step (via an external Communication MCP server, or SMTP as a fallback for
email) and launches every group's already-created campaign.

The Reply Agent (`app/agents/reply_agent.py`) and its MCP reply-polling logic
(`process_incoming_replies()`/`reply_node` in `app/agents/communication_agent.py`) run as the
graph's final node (`communication → reply → END`) — see
[Handling inbound replies](#handling-inbound-replies-optional) below. Without the Communication
MCP server configured, `reply_node` is a no-op (there's no channel to poll for replies), so the
graph still completes normally either way.

## Layout

```text
app/
  main.py              Interactive CLI: prompts for a campaign request, streams the graph,
                        prints research/approval output, and prompts for each decision
                        (approve / edit / reanalyze, then campaign-type / email / schedule
                        review) until every contact group and audience group is approved
  config.py             LLM provider selection (call_llm), sender/SMTP identity resolution
                        (get_sender_details), MCP server config (get_mcp_config), research
                        limit constants
  json_utils.py          safe_json_loads: tolerant JSON parsing of LLM output
  api/
    server.py             FastAPI wrapper exposing campaign `/automations` and article
                `/articles` start/poll/decide/cancel/retry APIs — see
                          [Run the automation API](#run-the-automation-api) below
    automations_store.py  SQLite-backed business-level status/metadata for each automation
                          run (CREATED/RUNNING/WAITING_FOR_USER/COMPLETED/FAILED/CANCELLED),
                          separate from LangGraph's own checkpoint state
  graph/
    state.py             Shared SalesState (TypedDict) passed between all nodes
    workflow.py          LangGraph StateGraph wiring: the human-approval interrupt (approve/
                          edit/reanalyze/reject, once per contact group), the one-time
                          campaign-type-review interrupt, and the per-audience-group
                          email-review + schedule-review interrupts (the second of which
                          actually creates the real MCP campaign), plus conditional routing
    contact_queue.py      Groups contacts_research by industry into approval batches;
                          tracks which group is currently being planned/approved
  agents/
    research_agent.py    Lead generation, scoring, ranking, deep evidence-based prospect
                          research (per contact); persists results via contact_store
    planner_agent.py     Product matching, package selection, sales strategy, campaign plan
                          (one shared plan per contact group)
    campaign_agent.py    Template lookup/generation, personalization, optional multi-step
                          email sequencing (`ENABLE_CAMPAIGN_SEQUENCING`, off by default —
                          see below) — drafts content per approved contact and leaves every
                          sequence step `pending_dispatch`; does NOT dispatch or launch
                          anything itself. Also groups contact_plans by
                          `audience_group_concept_id` (`group_indices_by_audience`, shared
                          with `workflow.py`'s email-review/schedule-review nodes) and snapshots MCP
                          audience options for that node to reuse
    communication_agent.py  The delivery layer (HOW, not WHAT): dispatches every
                          `pending_dispatch` sequence step (MCP if configured, else SMTP for
                          email) with bounded retry, launches every real MCP campaign the
                          schedule-review gate already created (one per audience group), and
                          builds a human-readable `campaign_run_summary`. Also exports the
                          graph's final node, `reply_node` (polls the Communication MCP server
                          for inbound prospect replies via standalone `process_incoming_replies()`
                          — a no-op without MCP configured) — see "Handling inbound replies"
    reply_agent.py        Interprets one inbound prospect reply (intent/sentiment/confidence)
                          and drafts a reply using ONLY verified product knowledge — decides
                          WHAT to say and whether it's safe to auto-send; never sends. Invoked
                          per-message by `reply_node` (see "Handling inbound replies")
  prompts/               Prompt templates for each agent (research/planner/campaign/reply)
  tools/
    web_fetch.py          Single-page fetch (fetch_url_text) + same-page link discovery
                          (extract_links)
    web_search.py          Real web search (search_web: OpenAI hosted tool or DuckDuckGo
                          HTML scrape, no API key required) + contact-info extraction
    research_tools.py      Evidence-collection workflow (research_company), lead discovery,
                          enrichment, scoring
    contact_store.py       Persists every researched contact as merge-aware JSON under
                          app/data/contacts/ (re-research never drops prior data); also
                          persists the DB-sync-ready payload and BoomConsole sync outcome
    campaign_tools.py      Template persistence, personalization, sequencing, mocked
                          email/CRM/campaign-platform calls
    mcp_client.py           Synchronous JSON-RPC client for the Communication MCP server
                          (Streamable HTTP transport): bulk campaign tools (create/launch)
                          plus per-contact 1:1 messaging tools (send/schedule/list incoming)
    contact_formatter.py   Reshapes a saved contact record into the flat payload
                          BoomConsole sync expects
    contact_sync.py         Formats + persists + pushes one researched contact into
                          BoomConsole (sync_researched_contact) — called right after
                          contact_store.save_contact()
    group_formatter.py     Builds the sync-ready payload (name/description/members) for
                          one approved contact-group, no LLM call
    group_store.py          Persists every synced contact-group as JSON under
                          app/data/groups/
    group_sync.py            Formats + pushes one approved contact-group into BoomConsole,
                          linked to its members' already-synced concept ids
                          (sync_contact_group) — called on group approval
    db_sync.py                Low-level BoomConsole (CCS concept-graph) client: creates the
                          concept/connection graph for one contact or group via the `ccs`
                          SDK (`mftsccs`); never raises, degrades to `{"ok": False, ...}`
  reports/
    research_report.py     Renders research_result into a 16-section human-readable report
    campaign_plan_report.py  Renders the Planner's strategy/campaign_plan for the
                          human-approval interrupt
    formatting.py           Shared text-formatting helpers for the report builders
  knowledge/
    products.py             Loads/normalizes app/knowledge/products/*.json (what's sold)
    products/                Static product knowledge (JSON, one file per product)
    company.py               Loads app/knowledge/company/profile.json (operator's own
                          sender/SMTP identity — gitignored; see profile.example.json)
  data/
    contacts/                Persisted per-contact research records (JSON), one per
                          company+website, re-researchable by contact_id
      sync_ready/              DB-sync-ready payload per contact (contact_formatter output)
    groups/                  Persisted synced contact-groups (JSON), one per approved group
  templates/                Saved/reusable campaign templates (JSON, one subdir per channel)
tests/                   pytest suite for each layer (137 tests)
```

## Prerequisites

- Python 3.11+
- (Optional) credentials for one LLM provider — OpenAI, Anthropic, Google (Gemini), or a
  local Ollama install. None are required: without one configured, agents fall back to a
  deterministic offline stub so the graph still runs end-to-end.

## Setup

Create a virtual environment and install the project in editable mode. Commands are given
for both PowerShell and bash/Git Bash — use whichever shell you're running.

**PowerShell:**

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev,providers]"
```

**bash / Git Bash:**

```bash
python -m venv .venv
source .venv/Scripts/activate   # macOS/Linux: source .venv/bin/activate
python -m pip install -e ".[dev,providers]"
```

If you don't want to activate the venv, you can always call the interpreter directly instead:
`.\.venv\Scripts\python.exe` (PowerShell) or `./.venv/Scripts/python.exe` (bash).

`.[dev,providers]` installs everything (pytest, the LangGraph CLI, and the LangChain
integration packages for Anthropic/Google/Ollama — OpenAI's is a base dependency already).
If you only need one provider, install a smaller combination instead, e.g. `.[dev]` for
OpenAI/stub only, or `.[dev,anthropic]` for OpenAI + Anthropic.

`fastapi`, `uvicorn`, and `langgraph-checkpoint-sqlite` are base dependencies (always
installed, no extra needed) — they back the optional HTTP automation API in `app/api/`, see
[Run the automation API](#run-the-automation-api) below. You don't need them for the CLI,
`langgraph dev`, or the test suite.

Copy `.env.example` to `.env` and fill in whichever sections you need — everything is
optional and each missing piece degrades gracefully (see below).

## Configure the LLM (optional)

All provider settings live in `.env`. Set `LLM_PROVIDER` to pick one explicitly, or leave
it blank to auto-detect from whichever API key is present (checked in this order: OpenAI →
Anthropic → Google → Ollama), falling back to the offline stub if nothing is configured.

| Provider | `.env` variables | Notes |
|---|---|---|
| **OpenAI** | `OPENAI_API_KEY`, `OPENAI_MODEL` | Default model `gpt-4o-mini` |
| **Anthropic** | `ANTHROPIC_API_KEY`, `ANTHROPIC_MODEL` | Default model `claude-sonnet-5` |
| **Google (Gemini)** | `GOOGLE_API_KEY`, `GOOGLE_MODEL` | Default model `gemini-2.5-flash` |
| **Ollama (local)** | `OLLAMA_MODEL`, `OLLAMA_BASE_URL` | No API key. Requires `ollama serve` running locally and the model pulled (`ollama pull qwen2.5:7b`). Default model is `qwen2.5:7b`. Leave both blank if you're not running Ollama — setting `OLLAMA_MODEL` alone is enough to auto-select this provider. |

Example — force Anthropic:

```text
LLM_PROVIDER=anthropic
ANTHROPIC_API_KEY=sk-ant-...
ANTHROPIC_MODEL=claude-sonnet-5
```

Example — run fully local with Ollama:

```text
LLM_PROVIDER=ollama
OLLAMA_MODEL=qwen2.5:7b
OLLAMA_BASE_URL=http://localhost:11434
```

Start Ollama and pull the model before running the graph:

```bash
ollama pull qwen2.5:7b
ollama serve
```

Without any provider configured, every agent falls back to a deterministic offline stub
(`app/config.py`) — the graph still runs end-to-end (useful for development and tests), but
research/matching/copy quality will be generic rather than reasoned.

## Running the project

There are three ways to run the graph, each suited to a different purpose. All three run
the exact same `StateGraph` — the difference is who's driving the human-in-the-loop pauses
and what persists the interrupt/resume state.

### 1. Direct Python (`app/main.py`) — quick local workflow test

The interactive CLI: no server, no extra process, just prompts in your terminal. Best for a
fast end-to-end check that the graph, an LLM provider, and (optionally) MCP/BoomConsole are
all wired up correctly. Uses `build_workflow()`'s in-memory `MemorySaver` checkpointer, so
state only lives for the duration of the process. `app/main.py` takes no CLI arguments — it
prompts for everything (campaign request, then each approve/edit/reanalyze/campaign-type/
email/schedule decision) via `input()`.

```bash
python -m app.main
```

```powershell
.\.venv\Scripts\python.exe -m app.main
```

Run it as `python -m app.main` (not `python app/main.py`) so the `app.*` package imports
resolve correctly. See [Run the demo](#run-the-demo) below for full walkthroughs.

### 2. LangGraph dev server (`langgraph dev`) — visual debugging/tracing

Runs the module-level `graph` object (`app/domains/campaign/graph.py:graph`, referenced from
`langgraph.json`'s `graphs.campaign_orchestrator` entry) behind LangGraph's local dev server, giving
you **LangGraph Studio** — a browser UI to step through Research → Planner → Human Approval →
Campaign Type Review → Campaign → Email Review → Schedule Review → Communication node by
node, inspect `SalesState` after each one, and respond to every interrupt interactively
instead of scripting it. Best for debugging a specific node's output or watching state
mutate live, not for a hands-off automated run.

```bash
langgraph dev
```

```powershell
.\.venv\Scripts\langgraph.exe dev
```

This prints `API: http://127.0.0.1:2024`, `Studio UI: https://smith.langchain.com/studio/?baseUrl=http://127.0.0.1:2024`,
and `API Docs: http://127.0.0.1:2024/docs`. See
[Run with LangGraph Studio](#run-with-langgraph-studio-langgraph-dev) below for setup notes
(including how to quiet its default log noise) and example payloads.

### 3. FastAPI automation API (`app/api/server.py`) — production / HTTP integration

Runs the same graph behind a small poll-based REST API (`app/api/server.py`'s `app =
FastAPI(...)` object) with a durable `SqliteSaver` checkpointer, so a run survives a process
restart and can be driven by any HTTP client (a web frontend, another backend service, a
script) instead of a terminal or Studio session. Best for actually integrating this
orchestrator into another system.

```bash
uvicorn app.api.server:app --reload
```

```powershell
.\.venv\Scripts\uvicorn.exe app.api.server:app --reload
```

No host/port is set in code, so this binds to uvicorn's default `http://127.0.0.1:8000`
(pass `--host`/`--port` to change it). See
[Run the automation API](#run-the-automation-api) below for the endpoint list, request/
response shapes, and auth/env var configuration.

## Deep research (website + web search)

For each contact in a `specific_contacts` request (one or more
`{company_name, website}`/`{contact_id}` entries), the Research Agent does comprehensive,
evidence-based research instead of reading a single page:

1. Fetch the homepage (`app/tools/web_fetch.py::fetch_url_text`).
2. Discover internal links on that page (`extract_links`) and pick the most relevant ones —
   generically scored by URL-path keywords (about, services, pricing, contact, team, ...),
   not hardcoded to any one industry — up to `MAX_WEBSITE_PAGES`.
3. Fetch those pages too.
4. Generate a set of search queries adapted to the company (reviews, social media, news,
   competitors, complaints), capped at `MAX_SEARCH_QUERIES`.
5. Search the web for each (`app/tools/web_search.py::search_web`) — real, cited results via
   OpenAI's hosted `web_search` tool (reusing `OPENAI_API_KEY`), falling back to scraping
   DuckDuckGo's public HTML search endpoint if no OpenAI key is configured.
6. Every fetched/found piece of text becomes a source-tagged **evidence** item
   (`official_website | web_search | review | social_media | news | competitor | other`,
   each with its URL) fed to the LLM, which must ground every pain point / opportunity /
   competitor in specific evidence ids and put anything unsupported into `unknowns` instead
   of guessing.

A company-name-only request (no `website`) works too — it skips the website steps and
relies on search alone. Referencing a contact by `contact_id` loads its previously saved
record (see [Contact persistence](#contact-persistence) below) and re-researches it,
merging in anything new without dropping what was already known.

| Env var | Default | Purpose |
|---|---|---|
| `SEARCH_PROVIDER` | `openai` (if `OPENAI_API_KEY` set), else `duckduckgo` | `openai` = real, cited search via OpenAI's hosted `web_search` tool. `duckduckgo` = real search, no key needed. `stub` = deterministic offline results (used automatically by the test suite). |
| `GOOGLE_PLACES_API_KEY` | unset (Places discovery skipped) | Optional. When set, lead-generation candidate search also queries Google Places Text Search for real business listings (name, website, phone, address), merged with web-search results — needed to reliably reach candidate pools near 100. Same key as any Google Maps Platform key; enable "Places API" for its Cloud project. |
| `MAX_WEBSITE_PAGES` | `5` | Max internal pages fetched per company. |
| `MAX_SEARCH_QUERIES` | `12` | Max search queries run per company. |
| `MAX_RESULTS_PER_QUERY` | `5` | Max results kept per search query. |
| `MAX_SOURCE_CHARS` | `8000` | Max characters kept per evidence source. |
| `WEB_FETCH_TIMEOUT` | `10` | HTTP timeout (seconds) for both fetch and search requests. |
| `WEB_FETCH_MAX_CHARS` | `8000` | Max text characters kept per fetched page. |
| `WEB_FETCH_HTML_MAX_CHARS` | `50000` | Max raw HTML kept in memory when extracting team/leadership pages. |

Every step fails gracefully — an unreachable site, a failed search, or a blocked page never
aborts the rest of the research; the gap just ends up in `unknowns` instead of crashing.
Note: DuckDuckGo HTML scraping is unofficial (no SLA, selectors can change) — acceptable
given the no-API-key constraint, but worth knowing if you see reliability issues.

The structured `research_result` (consumed by the Planner Agent) and a parallel
human-readable `research_report` (16 sections: executive summary, company profile, business
overview, products/services, target audience, online presence, marketing channels, customer
insights, strengths, weaknesses, pain points, competitors, opportunities, decision makers,
information gaps, sources) are both written to state — see `app/reports/research_report.py`.

## Contact persistence

Every contact the Research Agent produces a deep-research profile for is saved as one JSON
file under `app/data/contacts/` (`app/tools/contact_store.py`), named
`{contact_id}__{timestamp}.json` where `contact_id` is a stable slug of company+website.
Saving is **merge-aware**: re-researching a contact never drops data a previous run (or the
original input) already established — emails/phones/locations/decision-makers/evidence are
unioned or filled in, never overwritten with nothing. Reference a saved contact again in a
future request with `{"contact_id": "<slug>"}` to re-research it.

## BoomConsole contact/group DB sync (optional)

Right after a contact is saved locally, the Research Agent also pushes it into
**BoomConsole** (a concept-graph DB reached via the `ccs` SDK, PyPI package `mftsccs`) as one
`the_entity` concept with name/type/website/emails/phones/addresses/social-links/tag/lead-score
attached as connected child concepts, linked under a configured parent entity
(`app/tools/contact_sync.py::sync_researched_contact` → `app/tools/db_sync.py`). Once a
contact group is approved (see below), it's synced too, as one `the_group` concept linked to
every member's already-synced contact concept (`app/tools/group_sync.py::sync_contact_group`).

This is entirely optional and additive — it never fails the graph run:
- Without the `boomconsole` extra installed, or without `CLIENT_ID`/`CLIENT_SECRET`
  configured, sync is skipped and everything else works exactly as before (contacts/groups
  still save to `app/data/contacts/` / `app/data/groups/`).
- A network/auth failure during sync logs a warning and returns `{"ok": False, "error": ...}`
  — the contact/group is still saved locally either way.

Install the optional dependency:

```bash
pip install -e ".[boomconsole]"
```

Configure via `.env` (same variable names as the Medium_extractor reference project this
integration mirrors):

| Env var | Default | Purpose |
|---|---|---|
| `CLIENT_ID` | — | BoomConsole service-account client id. Also the default `BOOM_ENTITY_ID`/`BOOM_USER_ID`. Leave blank to skip DB sync entirely. |
| `CLIENT_SECRET` | — | BoomConsole service-account secret. |
| `BOOM_URL` | `https://boomconsole.com` | BoomConsole API URL. |
| `BOOM_NODE_URL` | `https://boomconsole.com` | BoomConsole node URL. |
| `BOOM_ENTITY_ID` | `CLIENT_ID` | Parent entity ("clientid") every synced contact/group is linked under. |
| `BOOM_USER_ID` | `CLIENT_ID` (or `101`) | Concept-creator user id. |
| `ACCESS_ID` | `4` | Access level for created concepts. |
| `SESSION_INFORMATION_ID` | `999` | Session id for created concepts. |

The outcome of each sync attempt (`ok`, `concept_id`, `error`) is written back to
`metadata.db_sync` on the contact's saved record (`contact_store.update_contact_sync_status`)
and appended to `state["contact_groups_sync"]` for groups, so it can be inspected without
re-syncing.

A synced group's BoomConsole name now prefers the original lead-generation `query` (e.g.
`"Boutique Hotels In Austin Group"`) over the shared industry (`"Hotel Group"`) when one is
available — different runs that happen to land on the same industry are otherwise
indistinguishable in BoomConsole (`app/tools/group_formatter.py::_group_name`).
`specific_contacts` requests have no `query`, so they still fall back to the industry-based
name.

**⚠️ Testing safeguard — synced contacts currently use static test emails.** Every contact
pushed to BoomConsole is synced with one of two hardcoded test inboxes (`TEST_EMAILS` in
`app/tools/db_sync.py::_sync_contact_async`, picked deterministically per contact via
`_pick_test_email`) instead of its real researched email. This exists because a group's
BoomConsole audience (its synced members' emails) is what a real MCP campaign (see below)
actually sends to — until real emails are restored, no real MCP campaign built from a synced
group's audience can reach an actual prospect. Swap back to the commented-out
`formatted.get("emails")` line (and remove `TEST_EMAILS`) once contacts should carry their
real emails again.

## Human approval: approve / edit / reanalyze / reject

Contacts are grouped by industry (`app/graph/contact_queue.py`) so a batch of similar
prospects shares one plan and one approval pause instead of one per contact. At each pause,
the interrupt payload includes a `decision_options` map documenting every resume shape, so
any client (LangGraph Studio's raw resume box, `app/main.py`'s CLI, or a future frontend)
can discover the expected JSON without reading the source:

| Decision | Resume payload | Effect |
|---|---|---|
| **approve** | `{"approval_status": "approved", "selected_product_id": "...", "start_at": "...", "start_delay_days": 0, "audience_group_concept_id": "..."}` | Locks in the plan for this group's contacts, syncs the group into BoomConsole, and moves to the next group; once every group is approved, the Campaign Agent runs. `selected_product_id` optionally rebinds to a different product from the interrupt payload's `product_options` before the group's `contact_plans` are built — this does **not** re-run the Planner's LLM, so `strategy`/`campaign_plan`/`campaign_plan_report` still reflect the originally recommended product's text; only the product/package actually used downstream (in `contact_plans` and the real campaign) changes. An unknown id, or the already-recommended id, is a no-op. `start_at` (ISO-8601) or `start_delay_days` optionally delays the group's first send instead of dispatching immediately (`start_at` wins if both given). `audience_group_concept_id` optionally targets a different, already-synced BoomConsole group as this group's real-campaign audience instead of the group's own (just-synced) one — see [Sending real campaigns](#sending-real-campaigns-optional). |
| **edit** | `{"approval_status": "edit", "feedback": "..."}` | Routes back to the Planner with your feedback to revise this group's plan (same mechanism as reject, friendlier label). |
| **reanalyze** | `{"approval_status": "reanalyze", "notes": "..."}` | Redoes research on this group's representative contact from scratch, then re-plans. |
| **reject** | `{"approval_status": "rejected", "feedback": "..."}` | Planner revises the plan using your feedback. |

If a resume value picks `edit` or `reanalyze` but omits the text field it needs, a second
`interrupt()` asks for it directly, so a terse resume (e.g. just the string `"edit"`) still
works.

Once every group is approved, the graph pauses **once more for the whole run** to confirm
the email campaign type, then **again, twice per audience group** — see
[Confirming each group's real campaign](#confirming-each-groups-real-campaign) below —
before any real MCP campaign is actually created.

## Run the demo

`app/main.py` is an interactive CLI: it prompts for a campaign request (lead search or
specific companies), streams the graph node-by-node so the research report can be printed
the moment it's ready, prints each group's approval prompt as it becomes available, and asks
you to choose approve / edit / reanalyze at each plan-approval pause, then approve (or
override) at the campaign-type-review pause, then approve / update / skip at each group's
email-review pause, then approve / schedule at each group's schedule-review pause — looping
(`_interrupt_step()` tells the four pause shapes apart by their distinctive payload keys)
until every contact group and audience group has cleared its gate and the Campaign +
Communication agents have run.

```bash
python -m app.main
```

or, without activating the venv:

```powershell
.\.venv\Scripts\python.exe -m app.main
```

## Run the tests

```bash
pytest
```

or:

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

This runs 129 tests covering: `fetch_url_text`/`extract_links` (web_fetch), `search_web`/
email-phone extraction (web_search, monkeypatched DuckDuckGo HTML + stub provider), the
evidence-collection workflow (`research_company`, `discover_important_pages`,
`generate_search_queries`), lead-generation vs. specific-contact research modes, contact
persistence/merge behavior (`contact_store`), the single-product bypass vs. multi-product
matching in the Planner, feedback-driven strategy revision on rejection, the Campaign
Agent's multi-step email sequencing and template reuse (now leaving every step
`pending_dispatch` instead of sending directly), the Communication Agent's per-contact
dispatch (MCP-first with SMTP fallback, bounded retry, escalation on repeated failure) and
bulk MCP campaign-launch flow (including skip/failure paths when unconfigured or
unreachable), the Reply Agent's intent/sentiment classification and confidence-gated
auto-reply vs. escalation decisions, and the compiled graph's approve/edit/reanalyze/reject
routing across contact groups plus the full `campaign → communication → reply → END` tail.
`tests/conftest.py` forces `LLM_PROVIDER=stub` for every test so assertions on heuristic
fallbacks stay deterministic regardless of what's configured in your local `.env`.

## Run with LangGraph Studio (`langgraph dev`)

The graph is also exposed for the LangGraph CLI's local dev server, which gives you a
Studio UI to step through Research → Planner → Human Approval → Campaign → Communication,
inspect state after each node, and respond to the approval interrupt interactively instead
of scripting it in `app/main.py`. Config lives in `langgraph.json` at the project root,
pointing at the module-level `graph` object in `app/domains/campaign/graph.py` (compiled
without a bound checkpointer — the dev server supplies its own persistence).

`langgraph-cli[inmem]` is included in the `dev` extra, so if you already ran the setup
step above you have it. Start the server:

```bash
langgraph dev
```

or, without activating the venv:

```powershell
.\.venv\Scripts\langgraph.exe dev
```

This prints:

```text
- API: http://127.0.0.1:2024
- Studio UI: https://smith.langchain.com/studio/?baseUrl=http://127.0.0.1:2024
- API Docs: http://127.0.0.1:2024/docs
```

**Quieter terminal output**: by default `langgraph dev` is noisy — repeating "N changes
detected" reload spam, periodic worker/queue stats, and a `typing.TypedDict` schema
warning. This repo's `app/logging_config.py` already silences the worst of it and keeps
this project's own `app.*` logs visible. To also quiet the file-watcher's "changes
detected" spam (it runs in a separate process that starts before `.env` is loaded, so it
needs a real shell environment variable, not a `.env` entry — see `.env.example`):

```powershell
$env:LOG_LEVEL = "WARNING"; langgraph dev
```

```bash
LOG_LEVEL=WARNING langgraph dev
```

Open the Studio UI link, pick the `campaign_orchestrator` graph (or `article_orchestrator`
for the standalone article-writing graph), and submit one of the three
`campaign_request` shapes the Research Agent accepts:

**Lead generation** — search for candidate businesses (`goal` is optional; if omitted it's
auto-derived from `app/knowledge/products/*.json`):

```json
{
  "campaign_request": {
    "query": "jewelry stores in Kathmandu",
    "number_of_contacts": 3
  }
}
```

**Specific contacts** — research one or more known companies in a single request. Each
entry may already carry `email`/`phone`/`location`; a re-research run never removes data
already saved for that contact, it only fills in what's missing. Every contact gets its own
full report — `research_report` is sectioned per company (`CONTACT: <name>` headers), never
merged/mixed across companies:

```json
{
  "campaign_request": {
    "contacts": [
      {"company_name": "NLG Jewellers", "website": "https://nlg.com"},
      {"company_name": "Kris Kanchan Jewellery", "email": "info@kk.com", "phone": "+977-1-4123456"}
    ]
  }
}
```

Add an optional `choose_top_contacts_number` to research every listed company first and then
have an LLM rank them by fit against the goal, marking only the top N `selected` (all
companies are still researched and saved — the rest just aren't marked selected):

```json
{
  "campaign_request": {
    "contacts": [
      {"company_name": "NLG Jewellers"},
      {"company_name": "Kris Kanchan Jewellery"},
      {"company_name": "Alpine Crystals"}
    ],
    "choose_top_contacts_number": 2
  }
}
```

**Re-research an existing saved contact** — reference it by the `contact_id` from its
saved record under `app/data/contacts/`:

```json
{
  "campaign_request": {
    "contacts": [{"contact_id": "nlg_jewellers__b0dc7dc8"}]
  }
}
```

Contacts are planned/approved in industry-grouped batches (see
[Human approval](#human-approval-approve--edit--reanalyze--reject) above) — Studio's
interrupt payload shows which group is paused (`group_members`, `progress`) and the full
`decision_options` map for the resume payload:
`{"approval_status": "approved" | "edit" | "reanalyze" | "rejected", ...}`, same as
`Command(resume=...)` in `app/main.py`.

## Run the automation API

`app/api/server.py` is a small FastAPI wrapper (`AI Orchestrator API`) that exposes the same
graph as a browser-friendly, poll-based HTTP API instead of a raw LangGraph
`interrupt()`/`Command(resume=...)` cycle — the module docstring cites an
`AI_Automation_Freeschema_Integration.md` design doc as the target shape this implements,
though that file isn't present in this repo. Every run executes in a background thread so the
HTTP request never blocks on research/LLM calls; the client polls `GET
/api/ai/automations/{id}` until it sees `WAITING_FOR_USER` or a terminal status.

Start it (installed automatically — `fastapi`/`uvicorn` are base dependencies):

```bash
uvicorn app.api.server:app --reload
```

```powershell
.\.venv\Scripts\uvicorn.exe app.api.server:app --reload
```

Endpoints (all under `/api/ai`):

| Method & path | Purpose |
|---|---|
| `POST /automations` | Start a run — body is `{"query": "...", "number_of_contacts": 3, "goal": "..."}` (research mode), `{"contact_ids": ["..."]}` (existing contacts), or `{"campaign_request": {...}}` (the raw internal shape). Returns `{"automation_id", "status": "RUNNING"}` immediately. |
| `GET /automations/{id}` | Poll current status (`CREATED`/`RUNNING`/`WAITING_FOR_USER`/`COMPLETED`/`FAILED`/`CANCELLED`) plus a `current_step` (`product_review`/`campaign_review`/`email_review`/`schedule_review`/`processing`/`completed`/...) and translated `data` for whichever gate is currently paused. |
| `POST /automations/{id}/decision` | Submit a human decision — body is `{"step": "...", "action": "...", "value": {...}}` — and resume the graph. |
| `POST /automations/{id}/cancel` | Mark a run cancelled. Best-effort: LangGraph's synchronous `invoke()` can't be preempted mid-node, so this only takes effect at the next pause/resume boundary. |
| `POST /automations/{id}/retry` | Re-invoke a `FAILED` automation from its last durable checkpoint. |

`automation_id` doubles as the LangGraph `thread_id`, so the SQLite checkpointer
(`app/api/server.py`, `SqliteSaver`) and the business-level metadata table
(`app/api/automations_store.py` — status, the original `campaign_request`, timestamps,
error) are always keyed the same way. The four raw LangGraph interrupt payloads (see
[app/domains/campaign/graph.py](app/domains/campaign/graph.py)) are translated to/from the API's generic
`{status, current_step, data}` / `{step, action, value}` shapes — a browser-facing client
never needs to know LangGraph node names. `human_approval_node`'s pause is exposed as step
`product_review`, `campaign_type_review_node`'s as `campaign_review`, and
`email_review_node`/`schedule_review_node`'s as `email_review`/`schedule_review`.

Configure via env vars: `ORCHESTRATOR_JWT_SECRET` (secret used to verify the Bearer JWTs the
frontend sends to every endpoint; falls back to a hardcoded insecure default, with a startup
warning, if unset — always set this in production), `ORCHESTRATOR_CHECKPOINT_DB_PATH` (default
`app/data/checkpoints.sqlite3` — LangGraph's own state), `ORCHESTRATOR_DB_PATH` (default
`app/data/orchestrator.sqlite3` — the `automations` metadata table).

## Sending real campaigns (optional)

The Campaign Agent only **drafts** content — every sequence step it produces is left
`pending_dispatch`; it never calls a send API, and it never creates a real MCP campaign
either. Real marketing campaigns are now **per audience group** (one per contact-group, not
one bulk campaign for the whole run), each targeting that group's own BoomConsole-synced
audience, and each gated behind its own human confirmation before it's created.

### Single-send vs. multi-step sequencing

By default, Campaign Agent drafts **one** send per contact per channel, matching what a real
MCP "regular" campaign actually supports (one subject/body — it isn't a drip sequence). Set
`ENABLE_CAMPAIGN_SEQUENCING=true` in `.env` to switch email back to the original multi-step
day-0/3/7 follow-up sequence (sourced from `campaign_plan.next_steps`, or a synthesized
3-step default) — useful for the SMTP-fallback path or a future MCP campaign type that does
support multi-touch sequences. `sms`/`social_media` are always single-step either way.

### Confirming each group's real campaign

After every group's plan is approved, the graph pauses **once more for the whole run** at
`campaign_type_review_node` to confirm which functionally-complete email campaign type
(today, only "Regular Campaign" — A/B and Drip are excluded until they're actually built —
see `_functional_campaign_types()`) the Campaign Agent should use for every group's content:

| Decision | Resume payload | Effect |
|---|---|---|
| **approve** | `{"campaign_type_decision": "approved", "campaign_type_id": "<optional override>"}` | Locks in `selected_campaign_type` (the recommended type, or your override) for every group. |

The Campaign Agent then runs once, drafting content for every approved contact. The graph
then pauses **twice per audience group**
(`app/agents/campaign_agent.py::group_indices_by_audience`, grouped by
`audience_group_concept_id`, which `human_approval_node` stamped onto each `contact_plans`
entry at approval time) — first at `email_review_node`, then immediately at
`schedule_review_node` for the same group (`app/domains/campaign/graph.py`):

| Gate | Interrupt payload | Decision | Resume payload | Effect |
|---|---|---|---|---|
| **Email Review** | `ai_subject`/`ai_body`, `member_companies`, `progress` | approve | `{"email_decision": "approved"}` | Keeps the AI-drafted subject/body as-is. |
| | | update | `{"email_decision": "update", "subject": "...", "content": "..."}` | Replaces the subject/body with your edited version (the AI originals are preserved separately as `ai_subject`/`ai_body`). |
| | | skip | `{"email_decision": "skip"}` | No real MCP campaign for this group at all — short-circuits Schedule Review too (it returns immediately with `error: "skipped by reviewer"`, no second wait). Per-contact direct dispatch is unaffected either way. |
| **Schedule Review** | `subject`/`body` (the reviewed content), `audience_group_concept_id`, `available_groups` | approve | `{"schedule_decision": "approved", "audience_group_concept_id": "<optional override>", "schedule_time": "2026-08-20T09:00:00"}` | Actually calls the MCP server's `create_campaign` for this group, targeting `audience_group_concept_id` (override, or the value shown, or the group's own synced audience). `schedule_time` (UTC, no timezone suffix needed) sets when it sends — omit to default to the current UTC time. |

The created campaign's id is stamped as `mcp_campaign_id` onto every member of that group's
`contact_plans` entries, and a `group_mcp_campaigns` entry records the create outcome
(`created`/`skipped`/`failed`, with `error`). Nothing is actually *launched* yet at this
point — see Communication Agent below. Once every audience group has cleared both gates
(`route_after_schedule_review` loops back to Email Review for the next group, or on to
Communication once none remain), the run proceeds.

### Communication Agent — dispatch + launch

The Communication Agent is the one delivery layer (the "HOW"), and does two independent,
additive things, neither of which ever fails the graph run when unconfigured:

- **Per-contact dispatch** — `communication_agent` walks every `contact_plans[i]`'s
  `campaign_assets.sequence` and sends/schedules each step that's `pending_dispatch` and due
  (`send_at` in the past or unset), with up to `COMMUNICATION_SEND_MAX_RETRIES` (`.env`,
  default `2`) retries per step. If an MCP client is configured (see below), every channel
  goes through it (`send_message`/`schedule_message`); otherwise only `email` has a working
  fallback path — direct SMTP via `send_email`/`schedule_email`
  (`app/tools/campaign_tools.py`), using credentials resolved by `get_sender_details()`
  (`app/config.py`): `app/knowledge/company/profile.json` (copy from `profile.example.json`;
  gitignored, since it can hold an SMTP password) wins per-field over the matching `.env`
  var (`SENDER_EMAIL`, `SENDER_NAME`, `SENDER_PHONE`, `SMTP_HOST`, `SMTP_PORT`,
  `SMTP_USERNAME`, `SMTP_PASSWORD`). `sms`/`social_media` steps are `not_applicable` without
  MCP configured. A step that still fails after every retry is recorded in
  `state["pending_escalations"]` instead of silently disappearing.
- **Group campaign launch** — for every unique `mcp_campaign_id` the Schedule Review gate
  stamped onto `contact_plans` (deduped across a group's members), calls
  `mcp_client.launch_campaign(campaign_id)`. Results are combined with each group's create
  outcome into `state["campaign_run_summary"]` — one human-readable line per group (e.g.
  `"SUCCESS: campaign 'Acme Co campaign' (id=42) created and launched"`), printed to the
  console for quick review.

Configure via `.env`: `MCP_SERVER_URL`, `MCP_JWT`, `MCP_TIMEOUT`
(`app/tools/mcp_client.py`, Streamable HTTP JSON-RPC transport). A missing config,
unreachable server, or a group with no audience concept id never fails the graph run — that
group's campaign is just recorded as skipped/failed in `group_mcp_campaigns`/
`campaign_run_summary`. (`MCP_DEFAULT_AUDIENCE_ID`/`MCP_DEFAULT_AUDIENCE_KIND` are no longer
used — audience is always a specific BoomConsole group's `concept_id` now, chosen per group
at the Schedule Review gate, not a fixed default.)

The MCP client reuses one HTTP connection (`requests.Session()`) across every call for its
lifetime — needed because a fresh connection per call can land on a different backend behind
a load balancer that doesn't share session state, which would otherwise silently drop the
`Mcp-Session-Id` `initialize()` established. It also sends the required
`notifications/initialized` notification right after a successful `initialize()` (without it
the server 400s the first real tool call), and retries a failed call — including `initialize()`
itself, not just `tools/call` — with exponential backoff (`MCP_TOOL_CALL_MAX_RETRIES`,
`MCP_TOOL_CALL_BACKOFF_BASE_SECONDS`, `MCP_TOOL_CALL_BACKOFF_MAX_SECONDS` in `.env`, defaults
4 retries / 1s base / 10s cap) — observed in practice that firing many calls back-to-back on
one session (e.g. one `schedule_message` per contact) can transiently 400 with an empty body,
including on the very first call of a run, which previously left the MCP client silently
unusable for the whole run with no way to tell that apart from MCP simply not being
configured. A handshake failure is now also logged with the real reason instead of failing
silently.

### Preventing duplicate sends

A contact who was already emailed in a past run is never emailed again, enforced at two
independent points (`app/tools/sent_tracker.py` records every send by recipient email):

- **Group sync** — before a contact is added into a BoomConsole audience group, it's skipped
  if that email was ever sent to before. This has to happen here rather than at send time
  because a real MCP campaign sends to a whole pre-built audience group in one call — once a
  recipient is in the group, there's no way to exclude them individually.
- **Per-contact dispatch** — each individual send/schedule step is also checked against the
  same tracker (by recipient + campaign) immediately before dispatch, and marked
  `skipped_duplicate` instead of resent if it was already sent.

A successful send, schedule, or group campaign launch records the recipient as sent so later
runs pick it up.

## Handling inbound replies (optional)

The **Reply Agent** (`app/agents/reply_agent.py`) and the reply-intake logic
(`process_incoming_replies()`/`reply_node` in `app/agents/communication_agent.py`) run as
`reply`, the graph's last node — `app/domains/campaign/graph.py` wires `communication → reply → END`.
`reply_node` polls the Communication MCP server for new prospect replies
(`list_incoming_messages`, tracked via `state["reply_poll_cursor"]`), hands each to the Reply
Agent (classifies intent/sentiment, checks whether a question is answerable from
`app/knowledge/products/*.json` alone, drafts a reply, returns a confidence score), then
auto-sends when confidence clears `REPLY_AUTO_SEND_CONFIDENCE_THRESHOLD` (code default `0.90`
in `app/config.py`; `.env.example` ships it explicitly set to `0.75`) or escalates to
`state["pending_escalations"]` otherwise. Without `MCP_SERVER_URL`/`MCP_JWT` configured,
`reply_node` is a no-op (there's no channel to poll a reply from) and the graph still
completes normally — this gate is additive, never blocking. `process_incoming_replies(state)`
is also callable directly (e.g. from a script or a future poller/webhook) to process replies
outside a full graph run.

## Adding real product knowledge

Drop additional product JSON files into `app/knowledge/products/`. Two schemas are
supported:

- **Simple** — `{"product_id", "name", "target_industries", "problems_solved", "features",
  "packages", ...}` as shown in the architecture doc.
- **Detailed product-overview export** — `{"product", "core_features", "pricing", "use_cases",
  ...}` (see `marketing-platform-documentation.json` for a real example). The Planner
  normalizes this automatically (`app/knowledge/products.py::_normalize_product`).

With exactly one product file present, the Planner skips product matching/scoring
(`selection_method: "single_available_product"`). Add a second file to exercise the
multi-product matching path.

## Scope

- **Research Agent** — lead generation (real web search, no synthetic candidates), scoring,
  ranking, and deep evidence-based research per contact — website homepage + internal-page
  discovery, adaptive web search (reviews/social/news/competitors), evidence-tagged
  sourcing, an expanded 15-key research schema (`client_profile`, `business_overview`,
  `products_services`, `target_audience`, `online_presence`, `marketing_channels`,
  `customer_insights`, `strengths`, `weaknesses`, `pain_points`, `opportunities`,
  `competitors`, `decision_makers`, `evidence`, `unknowns`), and merge-aware persistence to
  `app/data/contacts/`, plus optional BoomConsole DB sync per contact and per approved group.
  See [Deep research](#deep-research-website--web-search),
  [Contact persistence](#contact-persistence), and
  [BoomConsole contact/group DB sync](#boomconsole-contactgroup-db-sync-optional) above, and
  [workflow.md](workflow.md) for the full pipeline.
- **Planner Agent** — single-product bypass, multi-product matching, package selection,
  strategy, one shared plan per industry-grouped batch of contacts.
- **Human Approval** — LangGraph interrupt with four decisions (approve / edit / reanalyze /
  reject), looping per contact group until all are approved. See
  [Human approval](#human-approval-approve--edit--reanalyze--reject) above.
- **Campaign Agent** — template reuse/generation, personalization, multi-step email
  sequencing. Drafts only — every step is left `pending_dispatch` for the Communication
  Agent to actually send; also groups contacts by audience and snapshots MCP
  audience/campaign state for the Email/Schedule Review gates to reuse.
- **Campaign Type Review** (`app/domains/campaign/graph.py::campaign_type_review_node`) — a
  once-per-run human-in-the-loop gate confirming which functionally-complete email campaign
  type the Campaign Agent should use. **Email Review**
  (`email_review_node`) and **Schedule Review** (`schedule_review_node`) then each pause once
  per audience group — Email Review shows the drafted subject/body (approve/update/skip);
  Schedule Review confirms the target audience and send time and is what actually calls
  `create_campaign`. See
  [Confirming each group's real campaign](#confirming-each-groups-real-campaign) above.
- **Communication Agent** — the delivery layer: dispatches every `pending_dispatch` sequence
  step (MCP-first, SMTP fallback for email, bounded retry) and launches every real MCP
  campaign the Schedule Review gate already created (one per audience group), building a
  human-readable `campaign_run_summary`. See
  [Sending real campaigns](#sending-real-campaigns-optional) above.
- **Automation API** (`app/api/server.py`) — an optional FastAPI wrapper exposing the same
  graph over HTTP as a small set of `/api/ai/automations` endpoints, for a caller that would
  rather poll/resume a background run than drive the graph directly. See
  [Run the automation API](#run-the-automation-api) below.
- **Reply Agent** — classifies each inbound prospect reply's intent/sentiment, answers
  product questions only from verified `app/knowledge/products/*.json` content, and decides
  auto-reply vs. human escalation by confidence score. Runs as `reply`, the graph's last node
  (`communication → reply → END`) — a no-op without the Communication MCP server configured.
  See [Handling inbound replies](#handling-inbound-replies-optional) above.

Real website fetching (`app/tools/web_fetch.py`), real web search (`app/tools/web_search.py`,
OpenAI's hosted `web_search` tool with a DuckDuckGo-scrape fallback), real per-contact
send/schedule dispatch (Communication MCP server, or SMTP fallback for email), real
per-audience-group campaign creation/launch (with a human confirmation gate before each real
campaign is created), and inbound-reply handling (MCP polling + confidence-gated auto-reply,
a no-op without MCP configured) are all implemented and wired into the graph. What's still
mocked/out of scope: the CRM/campaign-platform side of
`app/tools/campaign_tools.py` (`create_campaign`/`launch_campaign` are thin mocks — the real
send/schedule path is the Communication MCP server or SMTP), the exact tool names/argument
shapes for the MCP server's per-contact messaging tools (`app/tools/mcp_client.py` notes
these are placeholders pending the operator's real server spec), synced contacts currently
carrying a static test email instead of their real one (see the BoomConsole section above),
and vector search/RAG over product knowledge — see the architecture doc for rationale.
