# Migration Safety Checklist

This document lists all the artifacts that must be preserved EXACTLY during the domain restructuring migration.

Changing any of these will break production workflows, tests, or external integrations.

## State Keys (CRITICAL - Do Not Rename)

### SalesState Fields (30 total)
All the following keys must remain unchanged in name and type:
- `campaign_request` — input request from API (contains `deliverables` list)
- `contacts_research` — list of researched contacts with research_result
- `ranked_contacts` — contacts after LLM ranking
- `selected_product` — product selected for campaign
- `strategy` — campaign strategy (value_proposition, next_steps, etc.)
- `campaign_plan` — plan with per-group deliverables
- `contact_plans` — list of {contact, campaign_assets, pending_dispatch}
- `campaign_assets` — per-contact content (subject, body, cta, sequence)
- `selected_templates` — templates used in campaign
- `mcp_campaign_id` — MCP campaign ID after launch
- `llm_warnings` — LLM provider warnings
- `incoming_messages` — incoming email replies
- `reply_actions` — actions to take on replies (escalate, send, unsubscribe)
- `campaign_run_summary` — launch results and status
- Additional fields: graph routing state, tracking IDs, etc. (see app/graph/state.py for complete list)

### ArticleFields (8 total)
All article-specific fields must remain unchanged:
- `article_draft` — article draft content
- `article_headline` — article title
- `article_body` — article full text
- `article_sections` — article structured sections
- `article_sources` — sources/references cited
- `published_article_url` — public article URL
- `published_article_id` — article ID in publishing system
- `published_at` — publication timestamp

**RULE**: Do not rename state keys. Agents are tightly coupled to these keys; renaming breaks all agents simultaneously.

---

## Graph Node Names (CRITICAL - Do Not Rename)

Changing node names breaks LangGraph checkpoint serialization and resume/interrupt workflows.

### Campaign Graph (workflow.py) - 9 nodes

```
research
planner
human_approval (INTERRUPT POINT)
campaign_type_review
campaign
email_review (INTERRUPT POINT - per-group loop)
schedule_review
communication
reply
```

### Article Graph (app/domains/article/graph.py) - 8 nodes total

Standalone graph, independent of the campaign graph — no campaign nodes are wired in:
```
research (own copy, with an editorial default goal — not shared with campaign's research node)
article_writer
article_approval (INTERRUPT POINT)
publisher
article_campaign
article_email_review (INTERRUPT POINT - editorial review)
communication
reply
```

Both graphs share:
- Same `research`, `planner`, `campaign_*`, `communication`, `reply` nodes
- Same flow logic and interrupt points (except article has article_approval instead of approval loop)

**RULE**: Node names are serialized in checkpoints. Changing any name breaks resume.

---

## Graph Routing Logic (CRITICAL - Do Not Change)

### Deliverables Fork
**Location**: After research_agent completes  
**Function**: `_route_after_research()` in article domain  
**Contract**: 
- If `campaign_request["deliverables"]` contains `"article"` → route to `article_writer`
- Otherwise (default or `"campaign"`) → route to `planner`

This is the core branching logic that distinguishes article from campaign.

### Interrupt Points
The following nodes MUST interrupt (via `@interrupt` decorator):
- `human_approval` — Campaign approval
- `email_review` — Campaign per-group email review
- `article_approval` — Article editorial approval
- `article_email_review` — Article email review

Removing or changing these breaks the human-in-the-loop workflow.

### End Node
Both graphs must end at a single `END` node (implicit in LangGraph).

---

## API Endpoint Paths (CRITICAL - Do Not Change)

### Campaign Automations Route
```
POST /api/ai/automations                          — Start new campaign
GET  /api/ai/automations/{thread_id}              — Get campaign status
POST /api/ai/automations/{thread_id}/decision    — Send campaign decision
```

### Article Route
```
POST /api/ai/articles                             — Start new article
GET  /api/ai/articles/{thread_id}                 — Get article status
POST /api/ai/articles/{thread_id}/decision       — Send article decision
```

**RULE**: Endpoint paths are hardcoded in clients and frontend. Do not rename or move routes.

---

## API Request/Response Format (CRITICAL - Do Not Change)

### Campaign Request Format
```json
{
  "query": "string",
  "target_city": "string",
  "contact_count": integer,
  "deliverables": ["campaign"]  // optional, defaults to campaign
}
```

### Campaign Response Format
```json
{
  "thread_id": "string",
  "status": "string",  // "running" | "interrupted" | "completed" | "failed"
  "message": "string"
}
```

### Decision Request Format
```json
{
  "decision": "string"  // "approve" | "edit" | "reanalyze" | "cancel" (for campaign)
                        // "approve" | "edit" | "cancel" (for article)
}
```

**RULE**: Request/response schemas are versioned (v1 currently). Do not change field names or types.

---

## Interrupt Payload Keys (CRITICAL - Do Not Change)

Clients send these decision payloads when resuming interrupted workflows.

### Campaign Decision Keywords
- `approve` — Approve current content
- `edit` — Edit feedback as string
- `reanalyze` — Restart research
- `cancel` — Cancel workflow

### Article Decision Keywords
- `approve` — Approve article draft
- `edit` — Editorial feedback
- `cancel` — Cancel article workflow

**RULE**: These keywords are hardcoded in frontend; changing breaks resume.

---

## Status Names (CRITICAL - Do Not Change)

Clients poll for these statuses:
- `running` — Workflow is executing
- `interrupted` — Waiting for human decision
- `completed` — Workflow finished successfully
- `failed` — Workflow failed with error
- `cancelled` — User cancelled

**RULE**: Status names are logged and monitored. Changing breaks dashboards.

---

## Thread ID Format (IMPORTANT - Keep Consistent)

Thread IDs are used to retrieve workflow state from checkpoints.

### Format Contract
- Campaign threads: Should be distinguishable from article threads (optional)
- Must be unique
- Must be stable (deterministic, not random per resume)

Current format (example):
```
campaign_12345abc_20260830T120000
article_67890def_20260830T120100
```

**RULE**: Do not change ID format; breaks checkpoint lookups and sent tracking.

---

## Configuration Keys (IMPORTANT - Do Not Change)

Environment variables and their meanings must remain stable.

### Shared Configuration
- `LLM_PROVIDER` — LLM provider selection
- `OPENAI_API_KEY` — OpenAI key
- `ANTHROPIC_API_KEY` — Anthropic key
- `SEARCH_PROVIDER` — Web search provider
- `MCP_SERVER_URL` — MCP server endpoint
- `REPLY_AUTO_SEND_CONFIDENCE_THRESHOLD` — Confidence threshold for auto-replies

### Campaign-Only Configuration
- `ENABLE_CAMPAIGN_SEQUENCING` — Enable multi-step campaigns
- `ENABLE_TEMPLATE_REUSE` — Allow template reuse

### Article-Only Configuration
- None currently defined (future use for publisher integration)

### API-Only Configuration
- `ORCHESTRATOR_CHECKPOINT_DB_PATH` — SQLite checkpoint path
- `ORCHESTRATOR_JWT_SECRET` — JWT signing secret
- `ORCHESTRATOR_ALLOWED_ORIGINS` — CORS origins

**RULE**: Do not rename or reinterpret config keys; they're used in deployment.

---

## Shared Component Contracts

### research_agent() Output Shape
Must always produce:
```python
{
    "contacts_research": [
        {
            "company": str,
            "contact_name": str,
            "email": str,
            "phone": str,
            "research_result": {
                "industry": str,
                "pain_points": [str],
                "competitors": [str],
                "article_facts": {  # Used by article domain
                    "editorial_merit": str,
                    "public_credibility": str,
                }
            }
        }
    ],
    "ranked_contacts": [...]  # Subset of contacts_research
}
```

Both campaign and article rely on this output exactly.

### communication_agent() Input Shape
Must accept:
```python
{
    "contact_plans": [
        {
            "contact": {...},
            "campaign_assets": {
                "subject": str,
                "body": str,
                "cta": str,
                "sequence": [
                    {
                        "body": str,
                        "send_at": str,
                        "pending_dispatch": [...]
                    }
                ]
            }
        }
    ],
    "mcp_campaign_id": str,
    ...
}
```

Both domains put content in `campaign_assets`; communication_agent must accept this shape from both.

### Sent Tracker Recording
Tracks all outbound messages with:
```python
{
    "thread_id": str,
    "contact_email": str,
    "sent_at": str,
    "delivery_type": str,  # "campaign" or "article"
}
```

Must not duplicate sends for same thread/email.

---

## LangGraph Registration (langgraph.json)

Current (final) entries — the campaign and article graphs are two fully independent
LangGraph graphs; the article graph no longer wires in any campaign node:
```json
{
  "graphs": {
    "campaign_orchestrator": "./app/domains/campaign/graph.py:graph",
    "article_orchestrator": "./app/domains/article/graph.py:article_graph"
  }
}
```

**RULE**: Graph names (`campaign_orchestrator`, `article_orchestrator`) are used by langgraph CLI and API. Do not rename again without updating this checklist, README.md, and LANGGRAPH_SERVER_TESTING.md.

Note: the campaign graph's key was renamed from `orchestrator` to `campaign_orchestrator`,
and the article graph's compiled-graph attribute was renamed from `unified_graph` to
`article_graph` (it is no longer a "unified" campaign+article graph).

---

## Backward Compatibility Imports (IMPORTANT - Preserve Until Deprecation)

These old import paths must work through at least one release:
- `from app.agents.planner_agent import planner_agent`
- `from app.agents.campaign_agent import campaign_agent`
- `from app.agents.article_writer_agent import article_writer_agent`
- `from app.agents.publisher_agent import publisher_agent`
- `from app.graph.workflow import graph, build_workflow`
- `from app.graph.article_workflow import article_graph, build_article_workflow`
- `from app.prompts.planner_prompt import ...`
- Etc.

**RULE**: These should redirect to new domain paths via forwarding re-exports until external imports are updated.

---

## Tests That Must Pass

### Contract Tests (tests/contracts/)
- `test_state_contracts.py` — State shape preservation
- `test_graph_node_contracts.py` — Node names and routing
- `test_api_contracts.py` — API endpoints and responses
- `test_shared_contracts.py` — Shared component behavior

### Full Integration Tests
- `tests/test_workflow.py` — Campaign graph end-to-end
- `tests/test_article_workflow.py` — Article graph end-to-end
- `tests/test_campaign_agent.py` — Campaign agent specifically
- `tests/test_planner.py` — Planner agent specifically
- All other existing tests must pass without modification

**RULE**: Zero breaking changes during migration. Existing tests must pass at each phase.

---

## Verification Checklist (Before & After Each Phase)

Before starting migration:
- [ ] Run all contract tests; all should pass
- [ ] Run full test suite: `pytest tests/ -v`
- [ ] Verify graphs compile: `langgraph dev`
- [ ] Verify API endpoints respond: `curl http://localhost:8000/api/ai/automations`

After each phase:
- [ ] All contract tests still pass
- [ ] All existing tests still pass
- [ ] No new import errors
- [ ] Graphs compile with no changes to node names
- [ ] API response format unchanged

Before merging to main:
- [ ] All tests pass (contract + integration + unit)
- [ ] No breaking changes to any external interface
- [ ] Documentation updated with new import paths
- [ ] No side effects in tests (no real emails, MCP calls, etc.)

---

## Red Flags (Stop and Review If)

If any of these occur during migration, stop and reassess:
1. A state key is renamed or removed (breaks all agents)
2. A graph node is renamed or removed (breaks checkpoints)
3. An API endpoint path changes (breaks clients)
4. Import paths change without re-exports (breaks external code)
5. Any test in `tests/contracts/` fails (breaks contract)
6. An existing test fails for the first time (regression)
7. New warnings or errors in LangGraph compilation

---

## Success Criteria

Migration is complete when:
- ✅ All contract tests pass
- ✅ All existing tests pass (no regressions)
- ✅ Graphs load with identical node names
- ✅ API endpoints respond with identical formats
- ✅ Both old and new import paths work
- ✅ No production side effects (no real emails, MCP calls in test)
- ✅ Documentation updated
- ✅ Zero manual migrations or data updates needed (purely code restructuring)
