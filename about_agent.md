# Multi-Agent Product Orchestrator — Full Architecture Analysis

## Stack & orchestration
Python + **LangGraph** (`StateGraph`), a graph of `research`, `planner`, `approval`, `campaign`, `campaign_confirm`, `communication` nodes (plus the implicit `START`/`END`) with **two** human-in-the-loop interrupts: `approval` (once per contact group, over the plan) and `campaign_confirm` (once per audience group, over each real marketing campaign). State is a single shared `SalesState` TypedDict (`app/graph/state.py`) threaded through every node. LLM access is unified behind one function, `call_llm()` (`app/config.py`), supporting OpenAI/Anthropic/Google/Ollama, auto-detected from `.env`, with a deterministic offline **stub** fallback so the whole graph runs without any API key.

A `reply_agent.py` module and a `reply_node`/`process_incoming_replies()` reply-intake implementation in `communication_agent.py` also exist, fully tested — but `app/graph/workflow.py` does **not** currently wire a `reply` node into the graph. The pipeline ends at `communication → END`.

## Directory structure
```
app/
  graph/
    workflow.py       # node wiring, approval interrupt, campaign-confirm interrupt, routing (the orchestrator)
    state.py           # SalesState — shared TypedDict
    contact_queue.py    # groups selected contacts by industry for shared planning/approval
  agents/
    research_agent.py   # Agent 1 — find & research prospects
    planner_agent.py     # Agent 2 — product/strategy/campaign plan
    campaign_agent.py    # Agent 3 — draft content (no sending, no real MCP campaign)
    communication_agent.py  # Agent 4 — dispatch + launch already-created group campaigns (1 graph node); also still contains an unwired reply-intake implementation
    reply_agent.py        # Agent 5 — per-message reply decision; not currently invoked by the graph
  tools/
    research_tools.py, web_search.py, web_fetch.py, contact_store.py
    campaign_tools.py     # templates, sequencing, SMTP send/schedule, mocked create/launch
    mcp_client.py          # Communication MCP server client (bulk campaign tools incl. extract_campaign_id + per-contact messaging)
    contact_formatter.py, contact_sync.py   # reshape + push one researched contact into BoomConsole
    group_formatter.py, group_store.py, group_sync.py  # same, for one approved contact-group
    db_sync.py              # low-level BoomConsole (ccs/mftsccs SDK) concept-graph client
  prompts/
    research_prompt.py, planner_prompt.py, campaign_prompt.py, reply_prompt.py
  reports/
    research_report.py, campaign_plan_report.py, formatting.py
  knowledge/
    products.py + products/*.json     # what's being sold
    company.py  + company/profile.json # who's sending (sender/SMTP identity)
  config.py            # call_llm(), get_sender_details(), get_mcp_config(), get_boomconsole_config(), env/provider resolution
  json_utils.py         # safe_json_loads (tolerant LLM-JSON parsing)
  main.py               # CLI entry point
tests/                  # pytest, one file per agent + full-graph workflow tests
```

## Graph shape
```
START → research → planner → approval ──approved & more groups──→ planner
                                │  └─approved & all groups done──→ campaign
                                │                                     │
                                │                                     v
                                │                          campaign_confirm ──more audience groups──→ campaign_confirm
                                │                                     │
                                │                                     └──all audience groups done──→ communication → END
                                └──reanalyze──→ research (re-loop)
                                └──rejected/edit──→ planner (revise)
```
Contacts are grouped by industry (`contact_queue.py`) so a batch of similar leads shares **one** Planner-generated plan and **one** approval pause, instead of a human re-approving an identical plan per contact. Once every group is approved, `campaign` runs once, drafting content and grouping `contact_plans` by `audience_group_concept_id` (`campaign_agent.group_indices_by_audience`). `campaign_confirm` then loops once per audience group — a second human gate over each real MCP campaign, before it's created. Once every audience group is confirmed, `communication` runs once, dispatching per-contact sends and launching every already-created campaign, straight through to `END` with no further human pause — risk there is managed by bounded retry and an escalation list instead of a blocking gate.

---

## Agent 1 — Research Agent (`app/agents/research_agent.py`)
**Question it answers:** "Who are we selling to, and what do we know about them?"

Owns candidate discovery, enrichment, scoring, ranking, and deep evidence-based research. Never touches product selection or strategy.

Two entry modes, chosen by `_determine_mode()`:
- **`lead_generation`** (`campaign_request["query"]`): `search_candidate_contacts()` → `enrich_contact()` each → `score_lead()` each → sort by `lead_score` → keep top `requested_contacts`.
- **`specific_contacts`** (`campaign_request["contacts"]`): for each entry, `_resolve_contact_entry()` merges in any previously-saved record (`app/tools/contact_store.py`), then runs the full per-contact pipeline.

Per-contact pipeline (`_research_one_contact`):
1. `enrich_contact()` — scrapes the site for social links / key people.
2. `score_lead()` — heuristic fit score against the sales goal.
3. `research_company()` — multi-source evidence collection (site pages + web search via `research_tools.py`/`web_fetch.py`/`web_search.py`).
4. `_deep_research()` — the actual LLM call: `build_deep_research_prompt(contact, goal, evidence, notes)` → structured JSON (`client_profile, business_overview, products_services, target_audience, online_presence, marketing_channels, customer_insights, strengths, weaknesses, pain_points, opportunities, competitors, decision_makers, evidence, unknowns`). Missing keys are backfilled with empty defaults rather than discarding a good response; malformed/failed responses fall back to `deep_research_contact()` (offline heuristic).
5. `save_contact()` — persists to `app/data/contacts/` for reuse across runs.
6. `sync_researched_contact()` (`app/tools/contact_sync.py`) — optionally pushes the just-saved contact into BoomConsole (concept-graph DB via the `ccs`/`mftsccs` SDK); skipped without `CLIENT_ID`/`CLIENT_SECRET` configured, and a sync failure is caught and recorded (`metadata.db_sync`) rather than aborting the run.

Optional ranking step: if `choose_top_contacts_number` is set, `_rank_and_select_contacts()` asks the LLM to rank all researched contacts and marks the top N `selected` (falls back to input order if the LLM response is malformed).

Also handles **reanalyze**: `_reanalyze_one_contact()` re-runs just the current group's representative contact in place, leaving everything else (other contacts, approval progress) untouched — this is what the "reanalyze" branch in the graph routes back into.

**Output → state:** `client_profile`, `research_result`, `research_report`, `contacts`, `contacts_research`, `ranked_contacts`, resets `current_group_index: 0` and `contact_plans: []`.

---

## Agent 2 — Planner Agent (`app/agents/planner_agent.py`)
**Question it answers:** "What should we sell them, and what's the strategy?"

Owns product/package selection, value proposition, sales strategy, and the campaign plan (objective, message angle, CTA, next steps). Also handles **revision** when a human rejects with feedback. Never does new research or generates actual campaign assets.

Runs once per **group** (`get_current_group(state)` — the industry-grouped batch from `contact_queue.py`), using `group[0]` as the representative whose research drives the shared plan:

1. **Product selection**: if only one product exists, it's auto-selected via `_select_package()` (prefers "managed"/"starter" packages). If multiple (the current state — 2 products are loaded), `_match_products()` asks the LLM to score every product against the group's research, falling back to `_heuristic_match_score()` (pain-point/industry overlap scoring) on failure.
2. **Strategy + campaign plan**: `_build_strategy()` → `build_strategy_prompt(group, selected_product, feedback)` → LLM returns `{strategy: {target, primary_problem, value_proposition, channel, cta}, campaign_plan: {objective, message_angle, cta, next_steps}}`. `next_steps` is a list of `{step, action, expected_impact}` — human-facing recommendations, not machine-scheduled dates. On failure, `_heuristic_strategy()` generates a deterministic fallback, including two special free-text-driven paths: a **promotional offer** parsed from human feedback (`_extract_offer`/`_parse_offer_text`) or a **date-range promotion** (`_extract_date_range`), each producing tailored `next_steps` (e.g. launch/mid-window/final-follow-up around real dates).
3. `feedback` (only present when `approval_status == "rejected"`) is passed into the same prompt so a rejection becomes a *revision* of the existing plan, not a restart.
4. `build_campaign_plan_report()` renders the whole thing to human-readable Markdown (`app/reports/campaign_plan_report.py`) — this is what the human sees at the approval interrupt.

**Output → state:** `selected_product`, `product_options`, `strategy`, `campaign_plan`, `campaign_plan_report`, `approval_status: "pending"`.

---

## Human Approval node (`human_approval_node` in `app/graph/workflow.py`)
Not an LLM agent — a LangGraph `interrupt()` gate. Presents the Planner's output plus `decision_options` documenting every valid resume shape (self-documenting for any client). Four decisions:

| Decision | Effect |
|---|---|
| `approved` | Syncs the group into BoomConsole (`group_sync.sync_contact_group()`) first, resolves `audience_group_concept_id` (an explicit override, else the group's own just-synced `concept_id`), then applies the group's shared `strategy`/`campaign_plan`/`selected_product` — plus that resolved audience id and an optional scheduled `campaign_start_at` (`start_at`/`start_delay_days`) — to every member as a new `contact_plans` entry (each keeps its own `client_profile` for personalization); advances `current_group_index`. Also promotes a research-found decision-maker's name into `client_profile["contact_name"]` for a real greeting. Group sync result appended to `state["contact_groups_sync"]`, never blocks approval. |
| `edit` | Alias for `rejected` — same LLM-revision mechanism, friendlier label. Second `interrupt()` collects the change text if not supplied inline. |
| `reanalyze` | Routes back to `research` for just the current group's representative. Second `interrupt()` optionally collects focus notes. |
| `rejected` | Routes back to `planner` with `feedback` for revision. |

`route_after_approval()` then decides: more groups left → `planner` (next group); all groups approved → `campaign`; reanalyze → `research`.

---

## Agent 3 — Campaign Agent (`app/agents/campaign_agent.py`)
**Question it answers:** "What campaign content should we create from the strategy?"

Runs once, after every group has been approved, iterating `contact_plans` in-process (no human pause of its own). **Drafts only** — it never sends or schedules anything itself, and it never creates or launches a real MCP campaign either; every sequence step it produces is left `status: "pending_dispatch"` for the Communication Agent (Agent 4) to actually deliver, and real-campaign creation is deferred to the **Campaign Confirm** gate (below), a human-in-the-loop step this agent only prepares for. This mirrors the Planner/Campaign decide-vs-execute split, one layer down (draft vs. dispatch, prepare vs. confirm-and-create).

For each contact (`_run_campaign_for_one`):
1. `_canonical_channel(strategy.channel)` — normalizes free text to `"email"` / `"sms"` / `"social_media"`.
2. `_derive_customer_type()` — builds a template-lookup key like `retail_business_owner`.
3. **Sequence construction** (email only): `_build_sequence_steps(campaign_plan)` turns the Planner's `next_steps` into a multi-touch sequence (or synthesizes 3 generic steps if `next_steps` is absent); `compute_sequence_offsets()`/`compute_send_at()` assign day-offsets (`0, 3, 7...`).
4. **Per-step templates**: `find_template(..., step=n)` reuses a saved template, or `_generate_template()` calls the LLM (`step_context` steers tone: intro → reminder → urgency) and `save_template()` persists it.
5. `personalize_template()` fills `{{company_name}}, {{contact_name}}, {{industry}}, {{pain_point}}, {{value_proposition}}, {{cta}}` per contact.
6. **Draft status, not send**: each step's `status` becomes `pending_dispatch` (real email on file, channel is email), `skipped_no_email` (channel is email, no address), or `not_applicable` (non-email channel, no direct-send path without MCP). `create_campaign()`/`launch_campaign()` (`app/tools/campaign_tools.py`) wrap the draft — both mocked, no real send call happens in this module.
7. `sender_details` (from `get_sender_details()` — `app/knowledge/company/profile.json` with `.env` fallback) is stamped on the output as `from_email`/`from_name`/`from_phone`, for the Communication Agent to reuse.

After every contact is drafted, it also calls `group_indices_by_audience(contact_plans)` (groups indices by `audience_group_concept_id`, public — reused by Campaign Confirm) and makes one informational-only MCP `initialize()` + `list_audience_options()`/`list_campaigns()` call, so Campaign Confirm doesn't repeat it.

**Output → state:** each `contact_plans[i]` gains `campaign_assets` (flat back-compat fields + `sequence: [...]`, every step `pending_dispatch`/`skipped_no_email`/`not_applicable`), plus top-level `campaign_assets` (last contact, back-compat), `selected_templates` (all step IDs, all contacts), `sender_details`, `mcp_audience_options`/`mcp_campaigns_snapshot` (the informational snapshot), `current_campaign_group_index: 0`.

---

## Campaign Confirm node (`campaign_confirm_node` in `app/graph/workflow.py`)
**Question it answers:** "Should this specific real marketing campaign actually go out, to this audience?"

Not an LLM agent — a second LangGraph `interrupt()` gate, mirroring `human_approval_node`'s loop shape but over **audience groups** (`campaign_agent.group_indices_by_audience`) instead of contact groups. Runs right after Campaign Agent, once per audience group, before that group's real MCP campaign is created.

Shows the group's already-generated `subject`/`body`, its resolved BoomConsole audience (name + `concept_id`, or "(not yet synced to BoomConsole)"), and `available_groups` (every previously-synced group, in case a different audience should be targeted). Two decisions:

| Decision | Effect |
|---|---|
| `approved` | Resolves the audience (override or shown value), then — right in this node, not a separate agent module — `MCPClient.initialize()` → `create_campaign(...)` (with an optional `schedule_time`, normalized to UTC `Z`-suffixed ISO-8601, defaulting to now) → `extract_campaign_id()`. Stamps `mcp_campaign_id`/`audience_group_concept_id` (or `mcp_campaign_error` on failure) onto every member of that audience group's `contact_plans` entries. |
| `skip` | Stamps `mcp_campaign_id: None`, `mcp_campaign_error: "skipped by reviewer"` onto the group's members instead — per-contact direct dispatch is unaffected either way. |

Either way, appends one summary dict to `state["group_mcp_campaigns"]` and advances `current_campaign_group_index`. `route_after_campaign_confirm()` loops back to itself while more audience groups remain, else moves on to `communication`. Nothing is *launched* here — only created; launching happens in Communication Agent, next.

---

## Agent 4 — Communication Agent (`app/agents/communication_agent.py`)
**Question it answers:** "How does a drafted message actually reach a prospect, and how does an already-created campaign actually go out?"

The delivery layer (the "HOW"): it never decides strategy, wording, or *whether* a campaign gets created — Planner/Campaign decide outbound content, Campaign Confirm decides whether/what audience a real campaign targets, this module only executes. One graph node, `communication_agent`, the last node before `END`.

**`communication_agent`** — runs once, right after every audience group has cleared Campaign Confirm, doing two independent, additive things:
1. **Per-contact dispatch** (`_dispatch_pending_steps`) — for every `contact_plans[i]`, sends/schedules each `pending_dispatch` sequence step that's due, via `_send_with_retry()` (bounded by `COMMUNICATION_SEND_MAX_RETRIES`, default 2). Prefers the MCP client (`app/tools/mcp_client.py::send_message`/`schedule_message`) when `MCP_SERVER_URL`/`MCP_JWT` are configured — for **every** channel; otherwise falls back to direct SMTP (`send_email`/`schedule_email`, `app/tools/campaign_tools.py`) for `email` only, leaving `sms`/`social_media` `not_applicable`. A step that still fails after retries is appended to `state["pending_escalations"]`. Every attempt is appended to `contact_plans[i]["communication"]["messages"]`.
2. **Group MCP campaign launch** (`_launch_group_campaigns`) — Campaign Confirm already created one real campaign per audience group and stamped its id (`mcp_campaign_id`) onto every member; this collects every **unique** id (deduped across a group's members) and calls `mcp_client.launch_campaign(campaign_id)` once per id. `_build_campaign_run_summary()` then merges each group's create outcome (`state["group_mcp_campaigns"]`) with its launch outcome into one human-readable line per group, printed and written to `state["campaign_run_summary"]`.

This module also still defines `reply_node`/`process_incoming_replies(state)` — an inbound-reply-polling implementation (delegates to `reply_agent()`, Agent 5, below, per matched message) — but **`app/graph/workflow.py` does not add a `reply` node to the graph**, so this code doesn't run automatically. It remains directly callable as a plain function for a script, test, or future poller/webhook.

**Output → state:** updated `contact_plans` (dispatch statuses + message threads + `mcp_campaign_id`), `mcp_campaign` (now a **list**, one entry per unique launched campaign id), `campaign_run_summary`, `pending_escalations`.

---

## Agent 5 — Reply Agent (`app/agents/reply_agent.py`) — not currently invoked by the graph
**Question it answers:** "What, if anything, should we say back to this prospect's reply — and is it safe to auto-send?"

Fully implemented and tested, but reachable only through `communication_agent.py`'s `reply_node`/`process_incoming_replies()`, which is itself not wired into the compiled graph (see the Agent 4 entry above) — so this code doesn't run as part of a normal `build_workflow()`/`graph` invocation today. Not a graph node even when reachable — called as a plain per-message function, `reply_agent(inbound_message, contact_plan, state)`, from Communication Agent's reply intake, the same way Campaign Agent calls `_run_campaign_for_one()` per contact. Decides WHAT to say; never sends (Communication Agent executes the decision) — same boundary as Planner (decides) vs. Campaign (executes), mirrored for inbound.

1. `_build_reply()` — `call_llm(REPLY_SYSTEM_PROMPT, build_reply_analysis_prompt(...))`, given the message body, the prospect's `client_profile`/`strategy.value_proposition`, and every loaded product (`app/knowledge/products.py::load_products()` — the same knowledge base Planner matches against). Requires `intent, sentiment, is_product_related, product_questions, reply_subject, reply_body, confidence` in the parsed JSON; on failure falls back to a small heuristic pipeline: keyword-based intent classification (`unsubscribe`/`out_of_office`/`objection`/`question`/`interested`/`unknown`) → keyword-overlap product matching (only if product-related) → a template reply built **only** from matched knowledge, never inventing a feature/price.
2. `_decide()` — the auto-reply/escalate gate: escalates on an unrecognized non-product reply, `unsubscribe`/`out_of_office` (never auto-replied to regardless of confidence), a missing `reply_body`, or confidence below `REPLY_AUTO_SEND_CONFIDENCE_THRESHOLD` (default `0.75`); otherwise `auto_reply`.
3. Returns a `reply_actions` entry (`intent, sentiment, is_product_related, product_questions, matched_knowledge, confidence, decision, reply_subject, reply_body, escalation_reason`) plus any `llm_warnings`, merged by the caller.

---

## Shared infrastructure
- **`SalesState`** (`app/graph/state.py`) — the single TypedDict every node reads/writes; nothing is a separate side-channel, except per-contact message history, which lives nested at `contact_plans[i]["communication"]["messages"]` rather than as a top-level list.
- **`config.call_llm()`** — every agent's only LLM entry point; never raises, always falls back to a deterministic stub so `get_last_llm_warning()` can tell each agent *why* it fell back (missing key, rate limit, network, bad schema) — surfaced to the human via `llm_warnings` in the approval report.
- **`config.get_mcp_config()`** — resolves the Communication MCP server's connection details (`MCP_SERVER_URL`, `MCP_JWT`, `timeout`) from `.env` only; no fixed default audience anymore — used by Campaign Agent, Campaign Confirm, and Communication Agent to decide whether to construct an `MCPClient` at all.
- **`app/tools/mcp_client.py::MCPClient`** — synchronous JSON-RPC client (Streamable HTTP) for both bulk campaign tools and per-contact 1:1 messaging tools, plus the module-level `extract_campaign_id()` helper (shared by Campaign Confirm, which creates, and previously used by Communication Agent before campaign creation moved out of it); never raises, degrades to `{"ok": False, "error": ...}` on any failure.
- **`config.get_boomconsole_config()`** — resolves BoomConsole (CCS concept-graph) connection details (`CLIENT_ID`/`CLIENT_SECRET`/`BOOM_URL`/`BOOM_NODE_URL`/`BOOM_ENTITY_ID`/`BOOM_USER_ID`) from `.env` only; used by `app/tools/db_sync.py` to decide whether to attempt a sync at all.
- **`app/tools/db_sync.py`** — low-level BoomConsole client (`ccs`/`mftsccs` SDK, async-only, bridged via `asyncio.run()`): creates a `the_entity`/`the_group` concept plus connected child concepts for one contact/group, linked under the configured parent entity. Never raises — degrades to `{"ok": False, "error": ...}` on a missing SDK, missing credentials, or any network/auth failure; `app/tools/contact_sync.py`/`group_sync.py` are the higher-level entry points agents actually call. **⚠️ Testing safeguard, currently active**: every synced contact's email is hardcoded to a static `TEST_EMAIL` constant instead of its real researched email, since a group's real MCP campaign (Campaign Confirm, above) sends to that group's synced members — this prevents a real campaign from reaching an actual prospect while testing.
- **`knowledge/products/*.json`** — what's being sold (Planner's matching + Research's default-goal derivation + Reply Agent's answer-source).
- **`knowledge/company/profile.json`** — who's sending (sender/SMTP identity for both Campaign Agent's stamped metadata and Communication Agent's actual SMTP fallback send; gitignored, `.example.json` committed).
- **`json_utils.safe_json_loads`** — tolerant parsing so slightly-malformed LLM JSON doesn't always trigger the heuristic fallback.

---

## Campaign & Communication feature checklist (vs. target scope)

| # | Feature | Status |
|---|---|---|
| 1 | Campaign structure | Implemented — plan object comes from the Planner; Campaign Agent drafts, Campaign Confirm creates a real MCP campaign per audience group (human-gated), Communication Agent launches it |
| 2 | Email campaign creation | Implemented (draft by Campaign Agent, send by Communication Agent) |
| 3 | SMS campaign creation | Partial — recognized as a channel token and gets an MCP send path when configured; no direct-send path without MCP |
| 4 | Social campaign creation | Partial — same as SMS |
| 5 | Message templates | Implemented — full find/generate/save/personalize lifecycle |
| 6 | Subject lines | Implemented (email; MCP channels pass subject through too) |
| 7 | Campaign sequence (multi-step) | Implemented — `sequence` list per contact, sourced from `campaign_plan.next_steps` or a synthesized default |
| 8 | Personalization variables | Implemented |
| 9 | Follow-up schedule | Implemented — `schedule_email()`/MCP `schedule_message()` with computed `send_at`; group's real campaign can also be scheduled via `campaign_start_at`/Campaign Confirm's `schedule_time` |
| 10 | Contact segmentation | Implemented for real-campaign targeting — one real MCP campaign per audience group (BoomConsole group `concept_id`, not one fixed default); still used as a template-lookup key too |
| 11 | Campaign configuration | Implemented — sender/SMTP config and MCP config both resolved and used to drive real sends |
| 12 | Draft/execute separation | Implemented, now three-way — Campaign Agent only drafts (`pending_dispatch`, no MCP create/launch); Campaign Confirm gates and creates each real campaign; Communication Agent dispatches per-contact sends and launches |
| 13 | Human confirmation before a real campaign goes out | Implemented (new) — Campaign Confirm pauses once per audience group, showing generated content + target audience, before `create_campaign` is called |
| 14 | Inbound reply handling | Implemented in `reply_agent.py`/`communication_agent.py`'s reply-intake code, but **not currently wired into the graph** — see the Communication/Reply Agent sections above |
| 15 | Delivery retry/escalation | Implemented — bounded retry (`COMMUNICATION_SEND_MAX_RETRIES`), failures recorded in `pending_escalations` instead of silently dropped |
| 16 | BoomConsole contact/group DB sync | Implemented (optional) — every researched contact and every approved contact-group is pushed into BoomConsole via the `ccs`/`mftsccs` SDK when `CLIENT_ID`/`CLIENT_SECRET` are configured; skipped/degrades gracefully otherwise, never blocks the graph. **Currently syncs a static test email per contact, not the real one** (safeguard against a real campaign reaching an actual prospect while testing) |

Still mocked/out of scope: `create_campaign()`/`launch_campaign()` in `app/tools/campaign_tools.py` remain thin mocks (unrelated to the real MCP tools of the same name, which now live behind `campaign_confirm_node`/Communication Agent); the MCP server's per-contact messaging tool names/argument shapes are placeholders pending the operator's real server spec (`app/tools/mcp_client.py` docstring); vector search/RAG over product knowledge; `app/main.py`'s CLI doesn't yet send the `campaign_decision` resume shape Campaign Confirm expects, so real campaigns get skipped when driven from the CLI today (see `workflow.md`'s "Running it" section).
