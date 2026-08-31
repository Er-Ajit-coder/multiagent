## Plan: Separate Article And Campaign Domains

TL;DR: Keep research, delivery, persistence, provider configuration, and low-level integrations shared; move product-specific agents, prompts, reports, state, graph wiring, and API adapters into `app/domains/article` and `app/domains/campaign`. Migrate through compatibility re-exports and contract tests so existing imports, LangGraph graph names, API payloads, and checkpoint threads continue to work.

**Proposed Folder Tree**

- `app/domains/article/` — article graph, state, agents, prompts, publisher, announcement email, and article-owned reports.
- `app/domains/campaign/` — existing campaign graph, state, planner, campaign content, campaign prompts, and campaign-owned reports.
- `app/shared/research/` — Research Agent, research prompt/tools/report, and the shared `article_facts`-capable research contract.
- `app/shared/delivery/` — Communication Agent, reply handling, outbound message contract, retry, and dispatch orchestration.
- `app/shared/integrations/` — MCP client, SMTP/email helpers, web search/fetch, Places, contact/group persistence and BoomConsole sync.
- `app/shared/runtime/` — configuration, JSON utilities, logging, checkpoint/background-run primitives, and common API status handling.
- `app/api/` — `common.py`, `campaign_routes.py`, `article_routes.py`, and a small `server.py` composition root.
- `tests/article/`, `tests/campaign/`, `tests/shared/` — tests organized by ownership, with temporary compatibility wrappers where required.

**Current Inventory**

- Campaign-specific agents: `P:/multiagent-product-orchestrator/app/agents/planner_agent.py` (`planner_agent`, `_select_package`, `build_plan_and_report`), `campaign_agent.py` (`campaign_agent`, `group_indices_by_audience`), plus the campaign portions of `communication_agent.py` and `reply_agent.py`.
- Article-specific agents: `article_writer_agent.py` (`article_writer_agent`), `publisher_agent.py` (`publisher_agent`), `article_campaign_agent.py` (`article_campaign_agent`).
- Shared or cross-cutting agents: `research_agent.py` (`research_agent`, `_normalize_research_result`) is used by both domains; `communication_agent.py` owns delivery and also contains reply intake; `reply_agent.py` is shared with the delivery path but semantically campaign/reply-oriented.
- Campaign prompts/reports: `app/prompts/planner_prompt.py`, `campaign_prompt.py`, `reply_prompt.py`, `app/reports/campaign_plan_report.py`.
- Article prompts: `app/prompts/article_prompt.py`, `article_campaign_prompt.py`; no `article_report.py` currently exists despite the earlier design note.
- Shared prompts/report utilities: `research_prompt.py`, `research_report.py`, `app/reports/formatting.py`, `app/json_utils.py`.
- Campaign graph: `app/graph/workflow.py` (`human_approval_node`, `campaign_type_review_node`, `campaign_confirm_node`, `route_after_approval`, `route_after_schedule_review`, `_with_credits_gate`, `_route_after_credits_gate`, `build_workflow`, `graph`).
- Article/unified graph: `app/graph/unified_workflow.py` (`_research_for_unified_graph`, `_route_after_research`, `article_approval_node`, `route_after_article_approval`, `article_email_review_node`, `route_after_article_email_review`, `build_unified_workflow`, `unified_graph`). It imports and rewires campaign nodes rather than duplicating their implementations.
- State: `app/graph/state.py` defines the full `SalesState`; `app/graph/article_state.py` adds `ArticleFields` and makes `UnifiedState(SalesState, ArticleFields)`, so article state currently carries all sales fields.
- Shared infrastructure: `app/config.py` (`call_llm`, provider resolution, sender/MCP/BoomConsole config, retry and gate settings), `app/graph/contact_queue.py`, `app/tools/research_tools.py`, `web_fetch.py`, `web_search.py`, `places_search.py`, `contact_store.py`, `contact_sync.py`, `db_sync.py`, `group_store.py`, `group_sync.py`, `mcp_client.py`, `email_validate.py`, `sent_tracker.py`, `campaign_tools.py` delivery primitives, `app/knowledge/products.py` and `company.py`, `automations_store.py`, and `server.py` infrastructure.
- API: `app/api/server.py` owns auth, CORS, SQLite checkpointer, background execution, status translation, and both `/api/ai/automations` and `/api/ai/articles`. `_build_campaign_request` is currently the shared request normalizer; `_build_article_request`, `_step_and_data`, `_translate_decision`, `_status_response`, and article route handlers are mixed with campaign behavior.
- Configuration/registration: `langgraph.json` maps `orchestrator` to `app/graph/workflow.py:graph` and `article_orchestrator` to `app/graph/unified_workflow.py:unified_graph`; `pyproject.toml` packages all `app*` modules and contains no product-specific package settings. Runtime env entries are centralized mostly in `app/config.py`: LLM/provider/model keys, research limits, `SEARCH_PROVIDER`, `WEB_FETCH_*`, `MCP_*`, BoomConsole `CLIENT_*`/`BOOM_*`, SMTP/sender keys, `REPLY_AUTO_SEND_CONFIDENCE_THRESHOLD`, `COMMUNICATION_SEND_MAX_RETRIES`, `ENABLE_CAMPAIGN_SEQUENCING`, `ENABLE_TEMPLATE_REUSE`, and `AUTO_APPROVE_GATES`; API-only `ORCHESTRATOR_CHECKPOINT_DB_PATH`, `ORCHESTRATOR_JWT_SECRET`, `ORCHESTRATOR_ALLOWED_ORIGINS` are read in `server.py`.

**Coupling And Import Findings**

1. `unified_workflow.py` depends directly on campaign graph internals from `workflow.py`, including private helpers and approval routers. This is deliberate reuse, but moving `workflow.py` without a compatibility module will break article graph imports.
2. Both article agents import `UnifiedState` from `app.graph.article_state`; `publisher_agent` therefore has an unnecessary dependency on sales-derived state. Introduce domain-neutral protocol/state types before moving it.
3. `research_agent.py` imports `SalesState`, `contact_queue`, product knowledge, campaign-oriented prompts/default goal, contact persistence/sync, and research report rendering. Its `article_facts` schema is shared input data, but its default goal is sales-oriented and article routing compensates in `_research_for_unified_graph`.
4. Article writing and announcement agents use `contacts_research`, `selected`, `rank`, `reasoning`, email/phone, and `contact_plans[i].campaign_assets.sequence`. `communication_agent()` consumes that shape without knowing whether content came from a sales campaign or article announcement. This is the highest-value shared contract to name and test.
5. Article announcement delivery reuses campaign-oriented names (`contact_plans`, `campaign_assets`, `pending_dispatch`) and the full `communication_agent`; changing those keys would affect campaign tests and send tracking.
6. `workflow.py` mixes graph policy and campaign execution setup: it imports campaign agent, product knowledge, group sync/store, MCP client, and shared credits handling. Extracting only shared graph gates first will reduce later article/campaign coupling.
7. `server.py` has a single generic `StartAutomationRequest`, generic decision translation, and status rendering that branches on article payload keys. Splitting routes without first extracting a common runner/status adapter risks divergent auth, cancellation, retry, and checkpointer behavior.
8. `app/main.py` imports only `build_workflow`; it is campaign-only and should remain a campaign CLI or become an explicit domain entry point rather than silently selecting the unified graph.
9. `app/research_only.py` imports research plus private planner helpers (`_match_products`, `_select_package`), so campaign planner moves need compatibility exports or a deliberate CLI refactor.

**Recommended Target Structure**

- `app/core/` — shared runtime contracts and infrastructure: `config.py` (or a compatibility wrapper around it), `json_utils.py`, `logging_config.py`, `run_state.py` for common status/checkpoint execution, and typed protocols for message sequences and research records.
- `app/research/` — shared research capability: `agent.py` from `research_agent.py`, `prompt.py` from the research prompt, `tools.py` from the research-specific portions of `research_tools.py`, and `reports.py` from `research_report.py`. Keep contact persistence/sync in shared infrastructure, not in a product domain.
- `app/delivery/` — shared outbound/inbound mechanics: `communication.py` for dispatch/retry/launch mechanics, `reply.py` for reply interpretation if retained as cross-cutting, `mcp.py`, `email.py`/the relevant `campaign_tools.py` delivery functions, and `sent_tracker.py`. Keep real campaign creation/launch policy in the campaign domain; keep transport calls here.
- `app/integrations/` — shared external adapters: MCP client, BoomConsole/CCS sync, contact/group stores and formatters, web search/fetch, places search, and email validation. This is a later mechanical move; do not combine it with graph behavior changes.
- `app/domains/campaign/` — `state.py` (campaign-only fields), `agents/planner.py`, `agents/content.py` (current campaign agent), `agents/communication.py` only if campaign-specific orchestration remains, `prompts/planner.py` and `prompts/content.py`, `reports/plan.py`, and `graph.py` containing the current campaign graph and campaign approval/confirm nodes.
- `app/domains/article/` — `state.py` (article draft, approval, publication, announcement fields), `agents/writer.py`, `agents/publisher.py`, `agents/announcement.py`, `prompts/writer.py` and `prompts/announcement.py`, optional `reports/article.py`, and `graph.py` containing article approval/email-review nodes and article graph routing.
- `app/api/` — `common.py` for auth, checkpointer/background runner/status primitives; `campaign_routes.py` and `article_routes.py` for request normalization, decision translation, and endpoints; `server.py` remains the FastAPI composition root.
- `tests/campaign/`, `tests/article/`, `tests/shared/` — preserve current test behavior while making domain ownership visible. Keep temporary old test modules as import-compatible wrappers during migration if test paths are externally referenced.

Do not initially split `app/knowledge/products.py`, `contact_queue.py`, `campaign_tools.py` wholesale, or `config.py`: they contain mixed/shared behavior. First extract narrow interfaces (`ResearchRecord`, `OutboundMessagePlan`, `DeliveryResult`, `GraphGate`) and move implementations only when imports prove the boundary is stable.

**Phased Implementation**

1. **Baseline and contracts** — no behavior changes. Run `pytest tests/`; capture current `langgraph.json` graph imports and API endpoint behavior. Add focused contract tests for research output including `article_facts`, article announcement sequence shape, campaign sequence shape, delivery consumption of `pending_dispatch`, decision translation, and graph node/route inventories. Define domain-neutral TypedDict/protocols for research results, article drafts, and outbound sequence entries while accepting current dict shapes.
2. **Extract shared runtime seams** — create `app/core`/`app/research`/`app/delivery` interfaces with forwarding implementations. Move or wrap `_with_credits_gate`, `_route_after_credits_gate`, provider config access, background runner, and common status/checkpoint handling. Keep `app/config.py`, `app/graph/workflow.py`, and `app/agents/*` re-exporting old names. Validate with the focused contract tests and the full suite.
3. **Isolate campaign domain** — move campaign graph implementation and campaign agents/prompts/report behind `app/domains/campaign`. Preserve `app.graph.workflow.build_workflow` and `graph`, `app.agents.planner_agent`, `campaign_agent`, and private helpers used by `research_only.py` as compatibility re-exports until all first-party imports are updated. Keep campaign-specific group approval, product matching, campaign-type review, campaign confirmation, and real MCP campaign creation policy together. Update `main.py` to import the domain path only after compatibility tests pass.
4. **Isolate article domain** — move `ArticleFields`, article writer, publisher, announcement agent, article prompts, and article graph nodes to `app/domains/article`. Replace article imports of `UnifiedState` with an article state composed from shared research/delivery fields; retain a temporary `app.graph.article_state.UnifiedState` alias. Keep `_research_for_unified_graph` behavior explicit as an article research policy, ideally as a shared research-agent option such as an editorial goal rather than a deliverables check buried in graph wiring. Preserve article interrupt payload keys and resume values exactly.
5. **Split API adapters** — extract common auth/checkpointer/background execution/status logic from `server.py`; implement campaign and article request/decision adapters separately. Keep endpoint paths, response keys, status names, ID prefixes, and checkpoint thread IDs unchanged. Add API tests for start/poll/decision/cancel/retry on both route families, including article payload translation and campaign payload translation. `server.py` should only mount routers and initialize shared infrastructure.
6. **Registration and documentation** — update `langgraph.json` to point at `app/domains/campaign/graph.py:graph` and `app/domains/article/graph.py:graph` after import compatibility is verified. Update `README.md`, `ARCHITECTURE.md`, `ARTICLE_WRITER_PLAN.md`, `workflow.md`, `FRONTEND_INTEGRATION.md`, `LANGGRAPH_SERVER_TESTING.md`, and Postman descriptions to use the new ownership paths. Document which env variables are shared, campaign-only, article-only, or API-only; no new article-specific env setting is required unless a real publisher is introduced.
7. **Deprecation cleanup** — after at least one release/cycle of compatibility, remove duplicate forwarding modules only if no external imports remain. Remove `UnifiedState` inheritance from `SalesState` once the shared state contract is proven, and rename legacy `campaign_request` only in a separately versioned API migration; do not combine that breaking change with the folder move.

**Migration Risks**

- Checkpoint compatibility: LangGraph serializes state and resumes by thread ID; preserve node names, interrupt payload shapes, state keys, and endpoint ID routing during the first migration.
- Private-import breakage: `unified_workflow.py`, `research_only.py`, and tests import private campaign/planner helpers. Use re-exports first and update consumers deliberately.
- State over-sharing: article currently inherits all `SalesState`; narrowing it too early can cause missing keys in `communication_agent` and article announcement tests. Introduce protocols before removing fields.
- Delivery semantic drift: `communication_agent` treats any `campaign_assets.sequence` with `pending_dispatch` as sendable. Preserve exact nested keys, status names, deduplication, sent tracking, and retry behavior.
- Product policy leakage: `research_agent` defaults to sales goals and imports product knowledge. Make editorial goal selection an explicit research policy before relocating the agent.
- API behavior drift: generic `_step_and_data` is key-based and supports both domains; split translators only with parity tests for `article_review`, `article_email_review`, credits, product, campaign, email, and schedule steps.
- External side effects: tests deliberately clear BoomConsole/MCP credentials and isolate sent tracking. Preserve `tests/conftest.py` safeguards before moving integration modules.
- Documentation/config drift: `langgraph.json`, package discovery, service deployment imports, and CLI imports may reference old paths even when pytest passes.

**Relevant Files**

- `P:/multiagent-product-orchestrator/app/graph/unified_workflow.py` — primary article/campaign coupling point and first graph extraction target.
- `P:/multiagent-product-orchestrator/app/graph/workflow.py` — campaign graph and shared credit-gate/approval implementation.
- `P:/multiagent-product-orchestrator/app/api/server.py` — mixed API composition and domain adapter logic.
- `P:/multiagent-product-orchestrator/app/graph/state.py` and `article_state.py` — state contracts to replace incrementally.
- `P:/multiagent-product-orchestrator/app/agents/research_agent.py` — shared research behavior plus article-specific `article_facts` and sales default-goal coupling.
- `P:/multiagent-product-orchestrator/app/agents/communication_agent.py` — shared delivery contract consumed by both domains.
- `P:/multiagent-product-orchestrator/app/config.py`, `langgraph.json`, `pyproject.toml` — runtime settings, graph registration, and packaging.
- `P:/multiagent-product-orchestrator/tests/test_article_workflow.py`, `test_workflow.py`, `test_research.py`, `test_campaign_agent.py`, `test_communication_agent.py`, `test_reply_agent.py`, `conftest.py` — current behavioral and safety boundaries.

**Verification**

1. Before and after each phase, run `pytest tests/` with offline provider/search and external-service credentials cleared as established by `tests/conftest.py`.
2. Import-check old and new graph symbols, including `app.graph.workflow.build_workflow`, `app.graph.workflow.graph`, `app.graph.unified_workflow.build_unified_workflow`, and both entries in `langgraph.json`.
3. Exercise campaign and article graphs with interrupt/resume, edit, cancel, credits retry/cancel, and completion paths; compare node names and payload keys.
4. Add API tests for both route families, including shared status transitions and domain-specific decision translation.
5. Verify `python -m app.main`, `python -m app.research_only`, package discovery, and `langgraph dev` graph loading after registration changes.
6. Confirm no real email, MCP, BoomConsole, or article publication side effects occur in tests; use temporary article/output directories and isolated sent-tracker paths.

**Decisions**

- Preserve current public imports and API contracts during migration; compatibility shims are intentional and temporary.
- Share research, transport/delivery, persistence, external clients, LLM/config, and common API execution infrastructure; do not duplicate them per domain.
- Keep campaign creation/approval policy in the campaign domain, even though MCP transport remains shared.
- Keep article publication policy and article-specific review/announcement policy in the article domain.
- Treat `campaign_request` and `contact_plans[].campaign_assets.sequence` as legacy compatibility contracts until a separately planned schema version exists.
- No files are edited as part of this planning task.

**Scope Exclusions**

- No CMS integration, new article report, reply-graph redesign, API version bump, state-key rename, dependency change, or unrelated bug fix is included in the folder-separation migration.
