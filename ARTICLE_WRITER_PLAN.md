# Article-Writing Flow: One Unified Graph, Forked by `deliverables`

## Context

The project currently runs one fixed sales pipeline (`app/domains/campaign/graph.py`, with a compatibility re-export in `app/graph/workflow.py`):
research → planner → approval → campaign_type_review → campaign → email_review →
schedule_review → communication → reply, always ending in a real marketing
campaign. The user wants a second capability sharing the same research step:
given a query like "top 10 jewellers in Kathmandu," research real businesses,
rank them editorially, write a fact-grounded listicle article, get human
approval (with an edit/revise loop), publish it, then email each of the
top-N featured contacts a personalized "you're featured" message announcing
the article, dynamically worded per industry.

One query shape decides the purpose:
```json
{"campaign_request": {"query": "jewelry stores in Kathmandu", "number_of_contacts": 10, "deliverables": ["article"]}}
{"campaign_request": {"query": "jewelry stores in Kathmandu", "number_of_contacts": 10, "deliverables": ["campaign"]}}
```
`research_agent()` doesn't need to branch its own logic on `deliverables` —
it just researches/ranks the query, same as today. `deliverables` only
decides what happens *after* research finishes, so the fork belongs in the
graph. Existing callers that never send `deliverables` (or send
`["campaign"]`) get byte-identical behavior to today.

Decisions made with the user, in order:
- Publisher target: save locally (Markdown) + a slug-based placeholder link
  now; swap in a real CMS/site later without changing the agent's interface.
- Add a human review gate before the announcement emails send.
- Article needs richer fields than the sales schema has (price tier,
  certifications, rating, founding year, notable facts). Initially planned
  as a separate second-pass agent — rejected as double work (extra
  LLM+search calls per finalist on top of research that already ran).
  **Final call: extend `research_agent()`'s existing single per-contact
  deep-research call with these fields directly, as new optional keys.**
  This is the one deliberate, minimal touch to an existing file in this
  plan — see below for why it's safe.
- API: new separate route (e.g. `POST /api/ai/articles`) bound to the new
  unified graph; `/api/ai/automations` stays on the existing
  `build_workflow()` graph, untouched.

## The one deliberate edit: extend research_agent's schema, not duplicate the call

`research_agent()`'s deep-research step already makes one LLM call per
contact, grounded in collected evidence, governed by `REQUIRED_RESEARCH_KEYS`
in [research_agent.py:186](app/agents/research_agent.py#L186) and
`build_deep_research_prompt` in
[research_prompt.py:112](app/prompts/research_prompt.py#L112). Today that
schema has no slot for price tier / certifications / rating / founding year
/ notable facts.

Two ways to get them:
- A **separate second-pass agent** (`article_research_agent.py`) re-querying
  evidence and calling the LLM again per finalist — rejected: real extra
  cost (network + LLM) for data the first call's evidence often already
  contains.
- **Add the new fields to the existing call's schema** — one new optional
  top-level key, `article_facts`, added to `REQUIRED_RESEARCH_KEYS` and to
  the JSON shape `build_deep_research_prompt` asks for. This is what we're
  doing.

Why this is safe to add without touching existing behavior:
- It's **purely additive** — a new key, not a rename/removal of any existing
  one. `_normalize_research_result` ([research_agent.py:422](app/agents/research_agent.py#L422))
  already backfills missing keys with empty defaults, so this follows the
  exact same pattern already used for every other field.
- `planner_agent` (the sales-flow consumer of this same research_result)
  never reads `article_facts` — it only looks at `client_profile`,
  `pain_points`, `opportunities`, etc., which are untouched. A slightly
  larger JSON object per contact has zero effect on its behavior.
- It runs for every contact already receiving a deep-research call today —
  no new call, no new node, no new agent file. Same call, marginally bigger
  schema, same evidence-citation discipline (`evidence_ids`,
  `unknowns` for anything unsupported) already enforced for every other
  field in this prompt.

Concrete addition (implementation detail, to be finalized in the diff):
```
article_facts: {
  price_tier: "budget" | "mid" | "premium" | null,
  founding_year: int | null,
  certifications: [{claim, evidence_ids}],
  notable_facts: [{fact, evidence_ids}],       // awards, press, notable clients
  unique_selling_points: [{claim, evidence_ids}],
  reputation: {rating: float|null, review_count: int|null, source_url: string|null}
}
```
Scalar sub-fields (`price_tier`, `founding_year`, `reputation.*`) follow the
same rule already used for `client_profile`'s scalars
([research_prompt.py:133](app/prompts/research_prompt.py#L133)): set to
`null` and add an `unknowns` entry if evidence doesn't establish it — never
guessed. `article_facts` is added to `_DICT_FIELDS` so it backfills to `{}`
if the LLM omits it entirely, same as `client_profile`/`business_overview`.

## Key existing pieces reused unmodified

- **`research_agent()` / `research_prompt.py`** — reused as the single
  research+ranking step for both branches, with the one additive schema
  extension above (the article branch reads `article_facts`; the sales
  branch ignores it).
- **`goal` override** ([research_agent.py:624](app/agents/research_agent.py#L624)) —
  passing an **editorial** goal ("rank by reputation, certifications,
  customer trust — not sales fit") through this existing extension point
  gets correct article-ranking with no ranking-prompt changes, since
  `build_lead_ranking_prompt` ranks purely by whatever `goal` text says.
- **`planner_agent`, `human_approval_node`, `campaign_type_review_node`,
  `campaign_agent`, `email_review_node`, `schedule_review_node`,
  `communication_agent`, `reply_node`, `route_after_approval`,
  `route_after_schedule_review`, `_with_credits_gate`,
  `_route_after_credits_gate`** — imported as-is into the new
  graph-builder file to rebuild the existing campaign branch exactly, not
  reimplemented.
- **`contact_industry()`** ([app/graph/contact_queue.py](app/graph/contact_queue.py)) —
  reused to make the announcement email's wording dynamic per industry
  ("Top 10 Jewellers" vs "Top 10 Cafes").
- **`communication_agent`'s per-contact direct-dispatch path** — already
  sends/schedules any `contact_plans[i].campaign_assets.sequence` entry
  marked `pending_dispatch`, independent of the group/MCP-campaign
  machinery. The article branch reuses this same final node — no
  group/audience/MCP-campaign-create step needed for announcement emails.

## New files

1. **`app/graph/article_state.py`** — new optional keys only:
   `article_headline`, `article_body`, `article_sections`,
   `article_feedback`, `article_approval_status`, `published_article_url`,
   `published_article_id`. Combined with `SalesState` via TypedDict
   inheritance (`class UnifiedState(SalesState, ArticleFields)`) purely for
   the new graph file's type hints — `app/graph/state.py` itself untouched.
   Everything else (`campaign_request`, `contacts_research`,
   `contact_plans`, `sender_details`, `llm_warnings`, ...) is reused as-is
   from `SalesState`.

2. **`app/prompts/article_prompt.py`** — `ARTICLE_WRITER_SYSTEM_PROMPT` +
   `build_article_prompt(ranked_contacts, topic, feedback=None,
   previous_draft=None)`: writes headline + one section per ranked company,
   every claim tied to an `evidence_id` or `article_facts` entry;
   unverifiable gaps stay phrased as unverified. Same function handles
   first draft and feedback-driven rewrite (reads `article_feedback`/
   `previous_draft` when present).

3. **`app/agents/article_writer_agent.py`** — `article_writer_agent(state)`:
   thin wrapper calling `build_article_prompt` over `contacts_research`
   (which now already carries `article_facts` per contact) and parsing the
   response into `{headline, body, sections, sources}`.

4. **`app/agents/publisher_agent.py`** — `publisher_agent(state)`: writes
   the approved article to `app/data/articles/<slug>.md`, generates a
   placeholder public URL (marked as a stub to swap for a real CMS call
   later), returns `{published_article_url, published_article_id,
   published_at}`.

5. **`app/prompts/article_campaign_prompt.py`** — prompt for the "you're
   featured" announcement email, parameterized by industry name (via
   `contact_industry()`), company rank/reasoning, and the published article
   URL.

6. **`app/agents/article_campaign_agent.py`** — `article_campaign_agent(state)`:
   mirrors `campaign_agent.py`'s per-contact loop shape
   (`_run_campaign_for_one`) but produces announcement content instead of a
   product pitch, outputting `contact_plans[i]["campaign_assets"]` in the
   exact shape `communication_agent` already expects.

7. **`app/domains/article/graph.py`** (original design below; superseded — the article graph
   was later made fully standalone with no campaign-branch wiring at all, registered as
   `article_orchestrator`; compatibility re-export lives in `app/graph/article_workflow.py`):
   - `research` — `_with_credits_gate("research", research_agent)` (both
     imported, research_agent now producing `article_facts` too per the
     schema extension above).
   - `route_after_research(state)` — new, small:
     `"article_writer" if "article" in (state["campaign_request"].get("deliverables") or ["campaign"]) else "planner"`.
     Missing/`["campaign"]` → existing behavior, unchanged.
   - Campaign branch: `planner`, `approval`, `campaign_type_review`,
     `campaign`, `email_review`, `schedule_review` — imported directly from
     `workflow.py`/`campaign_agent.py`, wired identically to today.
   - Article branch (new nodes): `article_writer` → `article_approval` (new
     `interrupt()` gate mirroring `human_approval_node`'s shape, reusing
     the imported keyword-normalization helpers; `edit` loops back to
     `article_writer` with `article_feedback` set; `cancelled` → END) →
     `publisher` → `article_campaign` → `article_email_review` (new
     `interrupt()` gate mirroring `email_review_node`'s shape, flat over
     all top-N contacts since no bulk MCP audience sync is needed here).
   - Both branches converge on the same `communication` node instance (then
     `reply`), reused unmodified.
   - `build_unified_workflow(checkpointer=None)` + module-level compiled
     `unified_graph`, mirroring `build_workflow()`/`graph` in `workflow.py`.

8. **`app/api/server.py` addition** — new route `POST /api/ai/articles`
   (plus matching `GET .../{id}`, `.../decision`, `.../cancel`, `.../retry`,
   mirroring the existing automation endpoints) bound to
   `build_unified_workflow()`. `/api/ai/automations` keeps using
   `build_workflow()`, unchanged. Additive only — no existing route handler
   is modified.

9. **`app/reports/article_report.py`** (optional, small) — human-readable
   Markdown rendering of the article + sources, mirrors
   `app/reports/research_report.py`.

## Verification

1. `SEARCH_PROVIDER=stub` (or no LLM keys) — hit the new
   `POST /api/ai/articles` with `deliverables: ["article"]` and confirm the
   graph runs end-to-end on offline fallbacks, producing a saved
   `app/data/articles/*.md` and logged (not sent) per-contact announcement
   drafts.
2. Same route with `deliverables: ["campaign"]` (or omitted) — confirm it
   behaves identically to today's `/api/ai/automations` run, proving the
   fork and the `article_facts` schema addition are non-breaking for the
   existing case.
3. With real LLM/search configured: confirm `article_facts` gets populated
   with real, evidence-cited data (or stays null + `unknowns` entries when
   unsupported — never invented); confirm the article's claims all trace to
   an evidence id / `article_facts` entry; confirm `article_approval`'s
   `edit` resume produces a real revision; confirm `article_email_review`
   gates the per-contact sends before `communication_agent` dispatches.
4. `pytest tests/` — confirm the full existing suite still passes. Add one
   new assertion to whatever test already covers `_deep_research`'s schema
   (see `tests/test_research.py`) confirming `article_facts` backfills to
   `{}` when the LLM omits it, matching every other optional field's
   behavior.
