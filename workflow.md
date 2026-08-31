# Workflow: Multi-Agent Sales Campaign Orchestrator

This document explains the multi-agent pipeline implemented with LangGraph in
[app/domains/campaign/graph.py](app/domains/campaign/graph.py). The article-aware
branch lives in [app/domains/article/graph.py](app/domains/article/graph.py). Several
LLM-backed agents run, gated by **two** human-in-the-loop interrupts: one over the
plan (loops once per contact group) and one over each real marketing campaign (loops
once per audience group), then a straight-through dispatch/launch tail.

```
START → Research Agent → Planner Agent → Human Approval ─┬─→ Planner Agent (next group, or revise this one)
                              ▲                            │
                              └──────────── reanalyze ─────┤
                                                            └─→ Campaign Agent → Campaign Confirm ─┬─→ Campaign Confirm (next audience group)
                                                                (only once every group is approved)  │
                                                                                                       └─→ Communication Agent → END
                                                                                                           (only once every audience group is confirmed)
```

Research always runs fully per-contact, once, at the start. Planner +
Human Approval then **loop**, once per business-category group of
researched contacts (see [app/graph/contact_queue.py](app/graph/contact_queue.py)):
approving a group's plan advances to the next group's Planner call (or, if
it was the last group, on to Campaign); `reanalyze` re-enters Research but
only to redo that one group's representative contact; `rejected`/`edit`
re-enters Planner for the *same* group with feedback. Once every group is
approved, **Campaign Agent** runs once, drafting content for every
individually approved contact across every group (`contact_plans`), leaving
every sequence step `pending_dispatch`, and preparing (but not creating) one
real MCP campaign's worth of content per **audience group** (contacts sharing
an `audience_group_concept_id`, stamped by the Approval node). **Campaign
Confirm** then loops once per audience group — a second human-in-the-loop
gate showing that group's generated content and target BoomConsole audience
before its real campaign is actually created (or skipped). Once every
audience group is confirmed, **Communication Agent** runs once: it
sends/schedules every `pending_dispatch` step (MCP server if configured, else
SMTP for email) and launches every real campaign Campaign Confirm created.

The **Reply Agent** and Communication Agent's reply-intake logic
(`reply_node`/`process_incoming_replies()`) are fully implemented and tested
but **not currently wired into the graph** — the pipeline ends at
`communication → END`, not `→ reply → END`. See
[Reply Agent (not currently wired into the graph)](#6-reply-agent-not-currently-wired-into-the-graph)
below. The root graph now lives under the campaign domain package while the legacy
compatibility re-export remains in [app/graph/workflow.py](app/graph/workflow.py).

- **Shared state**: all agents read/write a single `SalesState` TypedDict
  ([app/graph/state.py](app/graph/state.py)) that LangGraph threads through the
  whole graph. Each node returns only the keys it updates; LangGraph merges
  them into state.
- **LLM access**: every agent calls the same `call_llm(system_prompt, user_prompt)`
  helper ([app/config.py](app/config.py)), which picks a provider (OpenAI,
  Anthropic, Google, Ollama, or an offline stub) based on env vars.
- **Resilience pattern**: every agent asks the LLM for strict JSON, parses it
  with `safe_json_loads`, and falls back to a deterministic heuristic/local
  function if the response is missing or malformed. This keeps the graph
  runnable even with no LLM configured (stub mode).

---

## 0. Contact grouping (`app/graph/contact_queue.py`)

Not a graph node — a set of pure helper functions that Research, Planner,
and the Approval node all call to agree on "which groups exist and which
one is current." Exists because asking a human to approve the *identical*
plan separately for every same-industry contact in a batch (e.g. five
jewelry shops) is pure friction; grouping lets them share one plan and one
approval decision, while contacts in different industries still each get
their own.

- `get_selected_contacts(state)` — every `contacts_research` entry with
  `selected` truthy, in order. Back-compat: if `contacts_research` isn't in
  state at all (e.g. a test builds state directly with just a flat
  `research_result`), synthesizes a single-contact list from that instead.
- `_group_key(contact)` — lowercased `client_profile.industry`. Missing or
  `"unknown"` industry is **never** merged with anything else — that
  contact becomes its own singleton group instead of bucketing with
  unrelated companies.
- `get_contact_groups(state)` — selected contacts partitioned by
  `_group_key`, in first-seen order.
- `get_current_group(state)` — the group at `state["current_group_index"]`.
- `get_group_representative(state)` — `get_current_group(state)[0]` — the
  contact whose research actually drives the group's shared plan.

With a single specific-contacts request (or lead-gen mode, which is
typically one industry), there's usually just one group — the loop below
then behaves exactly like a single-pass pipeline.

---

## 1. Research Agent

File: [app/agents/research_agent.py](app/agents/research_agent.py)
Prompt: [app/prompts/research_prompt.py](app/prompts/research_prompt.py)
Tools: [app/tools/research_tools.py](app/tools/research_tools.py), [app/tools/web_fetch.py](app/tools/web_fetch.py), [app/tools/web_search.py](app/tools/web_search.py)
Report: [app/reports/research_report.py](app/reports/research_report.py)

### Responsibility
Prospect intelligence only — finds/selects contacts and researches them,
evidence-based ("what is true about this prospect?"). It does **not** pick a
product or build a strategy — that's the Planner Agent's job, and the
Research Agent's system prompt says so explicitly.

Two modes, chosen automatically from the request shape (`_determine_mode()`
raises with a usage message if neither key is present):
- **`lead_generation`** — request has a `query` (e.g. `"jewelry stores in
  Kathmandu"`). Searches a candidate pool via real web search, enriches,
  scores, ranks, and keeps the top N.
- **`specific_contacts`** — request instead has a `contacts` **list**. Each
  entry is either `{company_name, website?, email?, phone?, location?}` (a
  fresh or updated contact) or `{contact_id}` (re-research an already-saved
  contact by its slug, looked up via `app/tools/contact_store.py`). **Every**
  entry runs the full deep-research evidence pipeline below — nothing is
  skipped for cost the way lead-gen mode skips it. An optional
  `choose_top_contacts_number` on the request then ranks the researched
  contacts and marks the best N as `selected` (see step 14 below); without
  it, every researched contact is implicitly `selected`.
- `goal` is optional on either shape — if omitted, it's derived from
  `app/knowledge/products/*.json` via `build_default_goal()`.

`_resolve_contact_entry()` merges each `contacts[]` entry with any
previously-saved record for the same contact (by `contact_id`, or by
company+website via `load_contact()`) before research runs — fields
explicitly given on the entry win, but anything already known (email,
phone, social links, key people) is never silently dropped just because
this request didn't repeat it.

### Pipeline inside the node

**Candidate selection:**
1. `search_candidate_contacts(query, pool_size)` (lead-gen only) — real
   web search (`search_web`) for the query, scored by term/contact-info
   overlap; pool size = `requested_contacts * 4`. No more synthetic
   `"{Industry} Prospect N"` candidates.
2. `enrich_contact(candidate)` — fetches the candidate's website
   (`fetch_url_text`); signals not actually derived from evidence
   (`employee_count_estimate`, `has_social_presence`) are `None` rather than
   fabricated.
3. `score_lead(candidate, goal)` — compute a 0–1 lead score + breakdown.
4. Sort by score, keep top `requested_contacts` (lead-gen) or the single
   candidate (specific-contact).

**Evidence collection** (`research_company(company_name, website, goal)`,
specific-contact mode only — lead-gen mode uses each candidate's single
enriched homepage as a lighter-weight evidence source instead, for cost):
5. Fetch the homepage (`fetch_url_text`).
6. `discover_important_pages(website)` — `extract_links` the homepage, score
   links generically by URL-path keywords (about, services, products,
   pricing, contact, team, ... — not hardcoded to one industry), keep the
   top `MAX_WEBSITE_PAGES`.
7. Fetch each of those pages too.
8. `generate_search_queries(company_name)` — adaptive query set (reviews,
   customer reviews, complaints, Facebook, Instagram, LinkedIn, news,
   competitors, contact info), capped at `MAX_SEARCH_QUERIES`.
9. `search_web(query, MAX_RESULTS_PER_QUERY)` per query; each query's
   category maps to an evidence `source_type` (`official_website |
   web_search | review | social_media | news | competitor | other`).
10. Every fetched page / search result becomes an evidence item
    (`{source_type, title, url, content}`, content capped at
    `MAX_SOURCE_CHARS`) — this is what gets passed to the LLM, not raw page
    text. Every step degrades gracefully (unreachable site, blocked page,
    failed search → skipped, never aborts the rest).

**Analysis (per contact):**
11. `call_llm(RESEARCH_SYSTEM_PROMPT, build_deep_research_prompt(contact, goal, evidence, notes))`
    → research JSON grounded in the evidence, with pain points/opportunities/
    competitors citing `evidence_ids` and unsupported claims routed to
    `unknowns` instead of being asserted; falls back to
    `deep_research_contact()` if parsing fails or `REQUIRED_RESEARCH_KEYS`
    are missing. `_normalize_research_result()` backfills any keys the LLM
    dropped (missing list fields → `[]`, missing dict fields → `{}`).
12. `save_contact()` persists the contact + its deep research to
    `app/data/contacts/<contact_id>.json` (merge-aware — see
    `ARCHITECTURE.md`). Each researched contact becomes one entry in
    `contacts_research`: `{company, website, lead_score, research_result,
    research_report, selected}` — `research_report` here is that single
    contact's own report via `build_research_report()`, **not** yet the
    combined one written to state.
12b. `sync_researched_contact(persisted)` (`app/tools/contact_sync.py`) — right
    after saving, formats the record (`contact_formatter.format_contact_for_sync`),
    persists the sync-ready payload (`app/data/contacts/sync_ready/<contact_id>.json`),
    and pushes it into **BoomConsole** (a concept-graph DB, `app/tools/db_sync.py`) as
    one linked `the_entity` concept under the configured parent entity. Optional and
    additive — skipped without `CLIENT_ID`/`CLIENT_SECRET` configured (or the
    `mftsccs` SDK installed), and any failure is caught, logged, and recorded onto
    `metadata.db_sync` on the contact's saved record — it never aborts the graph run
    or changes what `research_agent()` returns to state. See README's
    "BoomConsole contact/group DB sync" section for setup.

**Ranking/selection (only when multiple contacts were researched and
`choose_top_contacts_number` was supplied and is smaller than the researched
count):**
13. `_rank_and_select_contacts(contacts_research, goal, top_n, notes)` —
    asks the LLM (`build_lead_ranking_prompt`) to rank every researched
    company against the sales `goal` (returns `{company, rank, score,
    reasoning}` per company); marks the top `top_n` `selected: true`. Falls
    back to `_heuristic_rank()` (keeps input order, marks the first `top_n`
    selected, no `score`/`reasoning`) if the LLM response is malformed or
    doesn't cover every company. Produces `selection_meta =
    {researched_count, requested_top, selected_count}`.
    Without `choose_top_contacts_number` (or when it's ≥ the researched
    count), this step is skipped and every contact stays `selected: true` in
    input order — no LLM call, no `selection_meta` in the output.
14. `research_result`/`client_profile` fed to the **Planner** are taken from
    **`contacts_research[0]`** only — the top-ranked contact if step 13 ran,
    otherwise simply the first contact researched. There is **no merging
    across contacts** (unlike an earlier version of this pipeline) — with
    multiple contacts and no ranking, only the first one's research actually
    drives product matching/strategy; the rest are still fully researched,
    saved, and shown in the report, just not planned against.
15. `_combined_report(contacts_research, selection_meta)` builds the
    human-readable `research_report` written to state: one `====` divided
    section per contact (each contact's own 16-section
    `build_research_report()` output), tagged `[SELECTED]` when applicable,
    with a header summarizing the ranking outcome (and each selected
    contact's `reasoning`) when ranking ran.

On a fresh (non-reanalyze) run, the node also initializes the group-loop
bookkeeping consumed by Planner/Approval: `current_group_index: 0`,
`contact_plans: []`.

**Reanalyze is a different, much narrower code path**, not a re-run of the
above. When a human picks "reanalyze" at the Human Approval gate for a
group, `human_approval_node` sets `reanalyze_group_index` to that group's
index and routes back to `research_agent`. The very first thing
`research_agent()` does is check `state["reanalyze_group_index"]` — if it's
set, the node calls `_reanalyze_one_contact(state, goal, notes, idx,
campaign_request)` and returns immediately, **skipping mode
detection/candidate search entirely**:
- Looks up `get_contact_groups(state)[idx][0]` — the representative contact
  of the group being reanalyzed (only ever the representative, even if the
  group has other members).
- Reloads its previously-saved baseline (`load_contact()`) and re-runs the
  same per-contact pipeline as steps 5-12 above for that one company
  (`_research_one_contact()`, shared code with the initial batch research).
  `notes` (the human's reanalyze-time input) steers the deep-research LLM
  call same as before.
- Replaces that one entry in `contacts_research` in place (matched by
  company+website) — every other contact, plus `current_group_index` and
  `contact_plans` (the loop's progress so far), are left completely
  untouched.
- Resets `reanalyze_group_index` to `None` and `reanalysis_notes` to `""`.

So "reanalyze" no longer means "redo the whole run" — it means "redo just
this one group's representative, then fall through to Planner to
regenerate that group's plan from the fresh research."

### Input (reads from state)

Four valid shapes for `campaign_request`, `goal` optional on all of them:

```jsonc
// 1. Lead generation — search for candidates
{
  "campaign_request": {
    "query": "jewelry stores in Kathmandu",
    "requested_contacts": 3,
    "goal": "Sell our marketing platform"   // optional
  },
  "reanalysis_notes": "…"   // optional — only set when re-entering via "reanalyze"
}
```

```jsonc
// 2. Specific contacts — every entry gets fully researched; without
// choose_top_contacts_number, all of them are "selected" (only the first
// still drives the Planner — see step 14 above)
{
  "campaign_request": {
    "contacts": [
      {"company_name": "Ganapati Jewellers Nepal Pvt. Ltd", "website": "https://ganapatijewellers.com/"},
      {"company_name": "Shree Riddhi Siddhi Jewellers", "email": "riddhisiddhi.goldsilver851@gmail.com", "phone": "+977-9857821851"}
    ]
  }
}
```

```jsonc
// 3. Specific contacts with ranking — research all N, then rank and keep
// only the best 2 (LLM-ranked against `goal`, with reasoning) for planning
{
  "campaign_request": {
    "contacts": [
      {"company_name": "Ganapati Jewellers Nepal Pvt. Ltd", "website": "https://ganapatijewellers.com/"},
      {"company_name": "Shree Riddhi Siddhi Jewellers", "email": "riddhisiddhi.goldsilver851@gmail.com"},
      {"company_name": "Alpine Crystals", "website": "https://alpinecrystals.com"}
    ],
    "choose_top_contacts_number": 2,
    "goal": "Sell our marketing platform to jewelry retailers"
  }
}
```

```jsonc
// 4. Re-research an already-saved contact by id (app/data/contacts/<contact_id>.json)
{
  "campaign_request": {
    "contacts": [{"contact_id": "nlg_jewellers__b0dc7dc8"}]
  }
}
```

### Output (writes to state)
```jsonc
{
  "client_profile": {
    "company_name": "...", "website": "...", "industry": "...",
    "business_type": "...", "location": "...", "description": "..."
  },
  "research_result": {
    "client_profile": { /* same shape as above */ },
    "business_overview": { "business_model": "...", "locations": [], "primary_business": "...", "business_segments": [] },
    "products_services": ["..."],
    "target_audience": ["..."],
    "online_presence": { "website": "...", "facebook": null, "instagram": null, "linkedin": null, "youtube": null, "other": [] },
    "marketing_channels": ["..."],
    "customer_insights": { "positive_feedback": [], "negative_feedback": [], "common_complaints": [], "customer_needs": [] },
    "strengths": ["..."],
    "weaknesses": ["..."],
    "pain_points": [ { "issue": "...", "confidence": "medium", "basis": ["..."], "evidence_ids": ["source_3"] } ],
    "opportunities": ["..."],
    "competitors": [ { "name": "...", "website": "...", "reason_competitor": "...", "strengths": [], "weaknesses": [], "evidence": [] } ],
    "decision_makers": [ { "name": "...", "role": "...", "company": "...", "source_url": "...", "confidence": "high" } ],
    "evidence": [ { "claim": "...", "source_type": "review", "source_title": "...", "url": "...", "support": "...", "confidence": "high" } ],
    "unknowns": ["..."]
  },
  "research_report": "# Research Report — 2 contact(s) researched\n\n======...\nCONTACT: Ganapati Jewellers Nepal Pvt. Ltd  [SELECTED]\n======...\n\nClient Research Report\n\n## 1. Executive Summary\n...",
  "contacts": [ /* all enriched candidates */ ],
  "contacts_research": [
    {
      "company": "Ganapati Jewellers Nepal Pvt. Ltd",
      "website": "https://ganapatijewellers.com/",
      "email": "info@ganapatijewellers.com",   // from the enriched/provided candidate — threaded through to contact_plans for real sending
      "phone": "+977-1-4123456",
      "lead_score": 0.81,
      "research_result": { /* full per-contact research_result, same shape as above */ },
      "research_report": "Client Research Report\n\n## 1. Executive Summary\n...",
      "selected": true,
      "rank": 1,             // only present when choose_top_contacts_number ran ranking
      "score": 0.9,          // only present when ranking ran
      "reasoning": "..."     // only present when ranking ran
    }
  ],
  "ranked_contacts": [ { "company": "...", "lead_score": 0.77, "selected": true } ],
  "lead_generation": {                       // only present in lead_generation mode
    "requested_count": 3,
    "candidate_count": 12,
    "selected_count": 3
  },
  "selection_meta": {                        // only present when choose_top_contacts_number ran ranking
    "researched_count": 3,
    "requested_top": 2,
    "selected_count": 2
  },
  "reanalysis_notes": "",
  "current_group_index": 0,                  // fresh run only — group-loop bookkeeping for Planner/Approval
  "contact_plans": [],                       // fresh run only — filled in by the Approval node as groups are approved
  "llm_warnings": []                         // one entry per LLM call this node made that fell back to a heuristic (provider failure or malformed response); [] if every call succeeded
}
```

(On a `reanalyze` re-entry, the output is much smaller — just an updated
`contacts_research` plus `reanalyze_group_index: None` and
`reanalysis_notes: ""`; `current_group_index`/`contact_plans` are left as
whatever they already were, not reset.)

Note: `client_profile`/`research_result` above are only ever the **first**
entry of `contacts_research` (see step 14) — with multiple contacts and no
`choose_top_contacts_number`, that's whichever contact was listed first in
the request, not a merge of all of them.

Required LLM JSON schema for deep research (`REQUIRED_RESEARCH_KEYS`):
`client_profile, business_overview, products_services, target_audience,
online_presence, marketing_channels, customer_insights, strengths,
weaknesses, pain_points, opportunities, competitors, decision_makers,
evidence, unknowns`.

Note: `pain_points` moved from bare strings to objects
(`{issue, confidence, basis, evidence_ids}`); the Planner's heuristic
fallback (`_pain_point_issue()` in `app/agents/planner_agent.py`) reads
`.get("issue")` when given a dict but still accepts a plain string, so old-
shape data doesn't break it.

---

## 2. Planner Agent

File: [app/agents/planner_agent.py](app/agents/planner_agent.py)
Prompt: [app/prompts/planner_prompt.py](app/prompts/planner_prompt.py)
Knowledge: `app/knowledge/products/*.json` (loaded via [app/knowledge/products.py](app/knowledge/products.py))
Report: [app/reports/campaign_plan_report.py](app/reports/campaign_plan_report.py)

### Responsibility
Connects research to product knowledge for **one contact group at a time**:
matches problems to products, picks a package, writes the value
proposition, sales strategy, campaign plan, and a concrete next-steps
action plan — shared by every member of the current group. Also handles
**revision** when a human rejects with feedback (loops back to itself via
the approval edge for the *same* group). Does not do new research or
launch campaigns.

### Pipeline inside the node
0. `group = contact_queue.get_current_group(state)` — the group being
   planned this call. `representative = group[0]`'s `research_result`/
   `research_report` are what get echoed to top-level state (`client_profile`,
   `research_result`, `research_report`) and what `_select_package()` uses;
   **product matching and strategy generation reason over the whole
   `group`**, not just the representative (changed from an earlier version
   of this pipeline that used the representative alone for everything).
   Other members ride along on the same shared plan but keep their own
   `client_profile` for later personalization.
1. `load_products()` (`app/knowledge/products.py`, shared with the Research Agent) — load and normalize every product JSON in `app/knowledge/products/` (handles both a simple `{product_id,...}` schema and a detailed product-overview export).
2. **Product selection**, using every group member's structured `research_result` **and** narrative `research_report` (`build_product_matching_prompt` formats each company as its own labeled block via `_format_group_research()`):
   - If only **one** product exists → skip matching, `product_selection_required = False`.
   - If **multiple** products exist → `call_llm(PLANNER_SYSTEM_PROMPT, build_product_matching_prompt(group, products))` to score each product 0–1 against the whole group (told explicitly to weigh pain points recurring across multiple contacts more heavily than a one-off issue); falls back to `_heuristic_match_score(product, group)` if parsing fails — the heuristic tallies pain-point occurrence counts and matched industries across every group member, and reason strings show an `"(N/total contacts)"` tally when the group has more than one member. Best match wins, `product_selection_required = True`.
3. `_select_package(product, research_result)` — **representative only**, unlike step 2: prefers `managed`/`starter`, else first non-trial package, else first package. Returns `package_reason` (not `reason`, to avoid colliding with the product-match `reason` list).
4. `call_llm(PLANNER_SYSTEM_PROMPT, build_strategy_prompt(group, selected_product, feedback))` → `{strategy, campaign_plan, offer}` — again reasoning over the whole group's research, not just the representative's — where `campaign_plan.next_steps` is a **required** ordered list of 3-5 concrete action steps (`{step, action, expected_impact}`) covering onboarding/activation first, then at least one ongoing engagement/growth step. Falls back to `_heuristic_strategy(group, ...)` if parsing fails or `next_steps` is missing/empty. If the state carries rejection `feedback`, it's included in the prompt (and nudges the heuristic fallback too) — this revises the plan for the **same group** the human just rejected, not a different one. See "Promotional offers & date-bound campaigns" below for what `offer` is and how `feedback` can produce one.
5. `build_campaign_plan_report(selected_product, product, strategy, campaign_plan, applies_to=[m["company"] for m in group], offer=offer, llm_warnings=all_warnings)` renders a human-readable `campaign_plan_report` — this is what a human actually reads at the approval gate, not raw JSON. Section order: `⚠️ LLM Fallback Warnings` (if any), `Applies To` (if the group has more than one member), `Promotional Offer` (if `offer` is set), then the product/target/objective/next-steps/decision sections.
6. Re-writes `client_profile`/`research_result`/`research_report` to state from the representative, so these top-level keys always reflect whichever group is currently being planned (they'd otherwise still show a previous group's data between planner calls).
7. Sets `approval_status = "pending"` so the graph proceeds to the human-approval node.

### Promotional offers & date-bound campaigns

A human rejecting/editing a plan can paste a **promotional offer** or a
**date-bound event** into `feedback`, and the Planner will build the whole
`next_steps` plan around it instead of the generic 3-step template.

- **LLM path**: `build_strategy_prompt`'s feedback block explicitly
  instructs the model — if `feedback` looks like an offer (JSON or plain
  text with a title/description/"includes:" list/labeled `Campaign Period:
  N days` / `Special Offer: ...` / `Primary Goal: ...` lines), use the
  primary goal for `objective`/`message_angle`, the occasion/special offer
  in `value_proposition`, and build `next_steps` as day-numbered markers
  (`"Day 1"`, `"Day N/2"`, `"Day N-2 to N"`) spread across the campaign
  period, working through the `includes` list rather than repeating it all
  in one step — then echo the parsed offer back as a top-level `offer` key.
  If feedback names a date-bound event without a full offer package (a sale
  window with start/end dates, no `Campaign Period` line), build `next_steps`
  around that literal timeline instead (launch / mid-window check-in / final
  follow-up), without setting `offer`.
- **Heuristic fallback path** (`_heuristic_strategy`, used when the LLM call
  fails or returns something malformed): `_extract_offer(feedback)` tries
  `safe_json_loads` first (a pasted `{"offer": {...}}` or bare offer dict),
  then `_parse_offer_text()` — a line-based parser that reads an optional
  title line, an "includes:" (or "package includes") triggered list of
  deliverables, and labeled lines (`Campaign Period`, `Special Offer`,
  `Primary Goal`, `Occasion`); returns `None` (not an offer) if no
  `Campaign Period: N days` line is found, so ordinary feedback like "make
  the target a business owner" is left alone. If an offer *is* found,
  `_offer_next_steps()` builds 3 day-numbered steps (Day 1 launch / midpoint
  push / final push before the deadline) covering `includes` in chunks of 2.
  If no offer but a plain date range is found instead (`_extract_date_range`
  — matches ISO dates, `"1st of June" to "30th of July"`, or `"June 1" to
  "July 30"`, inferring the year and rolling over if the end precedes the
  start), `_timed_next_steps()` builds the launch/midpoint/final-follow-up
  shape keyed to those literal dates.
- Either way, `offer` (when set) is stashed inside `campaign_plan["offer"]`
  — not a new top-level `SalesState` key — so it survives into `contact_plans`
  on approval and shows up in `campaign_plan_report`'s "Promotional Offer"
  section without needing a state-schema change.

### LLM failure warnings (`llm_warnings`)

Every LLM-backed call in this module (`_match_products`/`_build_strategy`,
and the equivalents in Research/Campaign) is now followed by a check:
`_note_llm_warning(context)` reads `config.get_last_llm_warning()` — set
whenever the underlying provider call itself failed or no provider is
configured — and, if that's empty but the parsed response still didn't
match the expected schema, `_note_schema_mismatch(context)` records that
instead. Both accumulate into a module-level list, cleared at the top of
`planner_agent()`, then merged onto `state["llm_warnings"]` (which already
carries whatever Research collected) and passed to
`build_campaign_plan_report()` — so a human approving a plan can see, right
in the report, which specific parts were an LLM's actual reasoning versus
an offline heuristic's best guess, and why.

### Input (reads from state)
```jsonc
{
  "contacts_research": [ /* from Research Agent — group() reads this, whole group used for matching/strategy */ ],
  "current_group_index": 0,     // which group this call plans for
  "feedback": "…",              // only used when approval_status == "rejected" (revision loop); may describe a promotional offer or date-bound event
  "approval_status": "rejected", // presence triggers feedback incorporation
  "llm_warnings": [ "…" ]        // carried forward from Research, appended to
}
```

### Output (writes to state)
```jsonc
{
  "product_options": [ /* all normalized products */ ],
  "selected_product": {
    "product_id": "growth_suite",
    "match_score": 0.82,                 // only when multiple products
    "selection_method": "product_matching", // or "single_available_product"
    "reason": ["Addresses 'manual marketing'"],
    "package": "managed",
    "package_reason": "Client appears to need assistance with campaign execution."
  },
  "product_selection_required": true,
  "strategy": {
    "target": "Business owner / marketing manager",
    "primary_problem": "manual marketing",
    "product": "growth_suite",
    "package": "managed",
    "value_proposition": "...",
    "channel": "Email",
    "cta": "Book a product demonstration"
  },
  "campaign_plan": {
    "objective": "Generate product demo",
    "message_angle": "Reduce manual marketing",
    "cta": "Book a demo",
    "next_steps": [
      { "step": 1, "action": "Introduce growth_suite to Acme Co, framed around solving manual marketing.", "expected_impact": "Establishes relevance and gets a first response." },
      { "step": 2, "action": "Launch the first Email touch using the value proposition above.", "expected_impact": "Moves the client toward the CTA." },
      { "step": 3, "action": "Review engagement after 2 weeks and adjust targeting/messaging.", "expected_impact": "Keeps outreach relevant, improves conversion on future touches." }
    ],
    "offer": null   // set to a structured offer object when feedback described a promotional offer/date-bound campaign — see "Promotional offers" above
  },
  "campaign_plan_report": "Campaign Plan Report\n\n## 1. Selected Product\n- Product: Growth Suite\n...\n## 4. Next Steps\n1. Introduce growth_suite...\n",
  "approval_status": "pending",
  "feedback": "",
  "llm_warnings": [ "Product matching: LLM response didn't match the expected format — used offline heuristic fallback" ]  // accumulated across Research + Planner calls this run; [] if every LLM call succeeded cleanly
}
```

Example `campaign_plan.offer` when feedback described a promotion:
```jsonc
{
  "name": "Summer Sale Bundle",
  "occasion": "Summer",
  "description": "Boost engagement during the summer slow season.",
  "campaign_period": { "duration_days": 30 },
  "special_offer": "20% off the managed package",
  "primary_goal": ["Drive demo bookings", "Increase managed-package upgrades"],
  "includes": ["Email blast", "Social media posts", "Landing page", "Follow-up sequence"]
}
```

Required LLM JSON schema for product matching: list of
`{product_id, match_score, reason}`. For strategy: `{strategy, campaign_plan,
offer}` where `campaign_plan.next_steps` must be a non-empty list (the
parsed response is rejected — and the heuristic fallback used instead — if
`next_steps` is missing or empty); `offer` is optional/nullable.

---

## 3. Human Approval (not an LLM agent — a graph gate)

Node: `human_approval_node` in [app/domains/campaign/graph.py](app/domains/campaign/graph.py)

### Responsibility
Pauses the graph via LangGraph's `interrupt()` and surfaces the current
**group's** plan (`selected_product`, `product_selection_required`,
`strategy`, `campaign_plan`, `campaign_plan_report`), plus which group this
is (`group_members`, `progress`), to a human for a decision. Execution
resumes only when the caller sends a `Command(resume=...)`. On approval, it
also records that group's shared plan against every member in
`contact_plans` and advances to the next group.

### Input (payload shown to the human on interrupt)
```jsonc
{
  "group_members": ["Ganapati Jewellers Nepal Pvt. Ltd", "Shree Riddhi Siddhi Jewellers"], // every company in this group
  "progress": "1 of 2",         // "this group's position" of "total groups"
  "selected_product": { ... },
  "product_selection_required": true,
  "strategy": { ... },
  "campaign_plan": { ... },
  "campaign_plan_report": "Campaign Plan Report\n\n## Applies To (2 contacts)\n...", // human-readable rendering, includes "Applies To" when group_members has >1 entry
  "available_groups": [ { "concept_id": "123", "name": "Cafes Around Lalitpur Group", "member_companies": ["..."] } ], // every previously-synced BoomConsole group — pick one as this group's real-campaign audience instead of its own
  "decision_options": {
    "approved":  {
      "description": "Approve this plan for this group of 2 contact(s). If other groups still need review, moves on to the next one; once every group is approved, campaigns are generated for all contacts. Optionally schedule the first send via start_at/start_delay_days. This group's real marketing campaign targets a BoomConsole group as its audience — by default this group's own (about to be synced) audience; pick a different audience_group_concept_id from available_groups to target an existing one instead.",
      "resume_payload": { "approval_status": "approved", "start_at": "<optional: ISO-8601 timestamp>", "start_delay_days": "<optional: int, days from now>", "audience_group_concept_id": "<optional: concept_id from available_groups>" }
    },
    "edit":      { "description": "Request a targeted change to this group's strategy/campaign plan.", "resume_payload": { "approval_status": "edit", "feedback": "<what to change>" } },
    "reanalyze": { "description": "Redo research on this group's representative contact only, from scratch.", "resume_payload": { "approval_status": "reanalyze", "notes": "<optional: what to focus on>" } },
    "rejected":  { "description": "Reject this group's plan; Planner revises using optional feedback.", "resume_payload": { "approval_status": "rejected", "feedback": "<optional reason>" } }
  }
}
```
`decision_options` is a machine-readable contract, not just documentation
for humans reading the source: it lets **any** client discover the exact
resume shape without reading code — LangGraph Studio's generic "raw JSON"
resume box, a future FastAPI frontend rendering a form from it, or
`app/main.py`'s CLI prompt.

### What happens on approval

`human_approval_node` doesn't just flip `approval_status` — on `approved` it
first calls `sync_contact_group(group, campaign_request)`
(`app/tools/group_sync.py`) to push the just-approved group into
**BoomConsole** as one `the_group` concept, linked to every member's
already-synced contact concept (looked up by `metadata.db_sync.concept_id`
on each member's saved record). Group membership is captured at this exact
moment — a human could still edit/reanalyze the group up until approval, but
never after. The result (`{"ok": ..., "concept_id": ..., ...}` or `{"ok":
False, "error": ...}`) is appended to `state["contact_groups_sync"]`; like
the per-contact sync in the Research Agent, this is optional/additive and
never blocks approval from completing even if BoomConsole is unconfigured or
unreachable.

`audience_group_concept_id` is then resolved — an explicit value in the
resume payload wins, otherwise it falls back to the group's own just-synced
`concept_id` (`None` if that sync also failed; Campaign Agent/Campaign
Confirm treat a missing id as "no real campaign for this group," never
blocking the run). `campaign_start_at` is computed from `start_at`/
`start_delay_days` if either was given (`start_at` wins if both are), else
left `None` (dispatch as soon as due — unchanged default). The node then
builds the shared-plan-per-contact record the Campaign Agent will later
consume:
```python
for member in group:
    client_profile = dict(member["research_result"]["client_profile"])  # per-member, not shared
    # If research found a named decision maker, surface them as the
    # greeting target — see Campaign Agent section below.
    decision_makers = member["research_result"].get("decision_makers") or []
    if decision_makers and decision_makers[0].get("name"):
        client_profile.setdefault("contact_name", decision_makers[0]["name"])
    contact_plans.append({
        "company": member["company"],
        "website": member["website"],
        "email": member.get("email"),                                   # from the contacts_research entry — enables real sending
        "phone": member.get("phone"),
        "client_profile": client_profile,
        "selected_product": state["selected_product"],                  # shared across the group
        "strategy": state["strategy"],                                  # shared across the group
        "campaign_plan": state["campaign_plan"],                        # shared across the group
        "campaign_plan_report": state["campaign_plan_report"],          # shared across the group
        "campaign_start_at": campaign_start_at,                          # optional scheduled first-send time
        "audience_group_concept_id": audience_group_concept_id,          # shared across the group — this group's real-campaign audience
    })
```
appended onto whatever `contact_plans` already held from previously
approved groups, and `current_group_index` is incremented — this is what
lets `route_after_approval` (below) know whether more groups remain.

`reanalyze_group_index` in the node's return is set to the current group
index **only when the decision is actually `reanalyze`** — `None` on
every other decision. This was tightened from an earlier version that set
it unconditionally (harmless under current routing, since only the
`reanalyze` edge ever reads it, but a latent trap if that ever changed).

### Resume payload (what the human/caller sends back)
```jsonc
// Approve
{ "approval_status": "approved", "feedback": "" }

// Approve, scheduled, targeting a different existing BoomConsole group's audience
{ "approval_status": "approved", "start_delay_days": 2, "audience_group_concept_id": "123" }

// Edit — targeted change request, same mechanism as a rejection
{ "approval_status": "edit", "feedback": "Change the CTA to a free consultation." }

// Reanalyze — completely fresh Research Agent run, optionally steered by notes
{ "approval_status": "reanalyze", "notes": "they just launched a new product line" }
```

`approval_status` is matched case-insensitively against three keyword sets
in `_normalize_status()`:
- **Approval**: `"approve"`, `"approved"`, `"yes"`, `"ok"` → canonical
  `"approved"`.
- **Reanalyze**: `"reanalyze"`, `"re-analyze"`, `"reanalyse"` → canonical
  `"reanalyze"`.
- **Everything else** — including `"reject"`/`"rejected"` and the edit
  aliases `"edit"`, `"revise"`, `"change"` (or a missing value) — → canonical
  `"rejected"`.

`"edit"` is intentionally **not** a distinct canonical state value: it's a
friendlier, discoverable label exposed at the approval gate for the exact
same underlying flow as a rejection (free-text `feedback` re-applied by the
Planner's LLM). This keeps `approval_status` a 3-value contract
(`approved` / `rejected` / `reanalyze`) that `planner_agent`'s
`feedback`-gating logic and `route_after_approval` both key off directly.

The node also reads an optional `notes` field from the resume payload
(used only by the reanalyze path) and writes it to `reanalysis_notes`.

### Follow-up interrupts for terse/bare resumes

Not every client sends a fully-formed `{"approval_status": ..., "feedback":
...}` dict — e.g. typing a bare string like `"edit"` into LangGraph
Studio's generic resume box, with no `feedback` key at all. If that
happened silently, the Planner would rerun with empty feedback and produce
what looks like an unprompted, unexplained revision — which is exactly the
"it just regenerates the plan and I never get asked what to edit" symptom
this guards against.

So `human_approval_node` checks whether the required text field was
**present as a key** in the resume payload (not just falsy — an explicit
`"feedback": ""` counts as provided and is respected as-is):
- If the choice is `edit`/`revise`/`change` and `feedback` was not
  supplied at all, the node calls `interrupt()` a **second time** with
  `{"follow_up_for": "feedback", "prompt": "What would you like to
  change?"}` and uses the response as `feedback`.
- If the choice is `reanalyze` and `notes` was not supplied at all, same
  pattern with `{"follow_up_for": "notes", "prompt": "..."}`.

This means a single human decision can produce **two sequential
`__interrupt__`s** for a terse resume — callers should keep looping on
`"__interrupt__" in state` (as `app/main.py`'s `while` loop already does)
until it clears. Clients that always send the full dict (like
`app/main.py`'s CLI, which prompts for the text up front) never trigger
the follow-up — `feedback`/`notes` are already present, so this is fully
backward compatible.

### Routing (`route_after_approval`)
- `approval_status == "approved"` → if `current_group_index` (already
  incremented above) is still less than the total number of groups, go
  back to **Planner Agent** — to plan the *next* group. Only once every
  group has been approved does it go to **Campaign Agent**.
- `approval_status == "reanalyze"` → go back to the **Research Agent**
  node, but only to re-research the *current group's representative
  contact* (via `reanalyze_group_index`, `_reanalyze_one_contact()`) —
  not a fresh run of the whole request. This then flows into **Planner
  Agent** as normal (`research -> planner` is an unconditional edge,
  unaffected by how `research` was entered) to replan the same group from
  the fresh research, before re-entering the approval gate for that group.
  No separate node or logic — it's the exact same `research_agent`/
  `planner_agent` nodes used on the very first pass, just scoped narrower.
- anything else (`"rejected"`, including the `"edit"` alias) → go back to
  the **Planner Agent** node only (research is *not* re-run) with
  `feedback` in state, so the Planner revises the strategy/plan for the
  **same group** from the existing research and the graph re-enters the
  approval gate for that group.

So for a multi-group request, a full run looks like: `research → planner
(group 1) → approval (group 1, loops on edit/reject/reanalyze until
approved) → planner (group 2) → approval (group 2, same loop) → ... →
campaign → campaign_confirm (loops once per audience group) →
communication → END` — one plan-then-approve cycle per contact group, then
one campaign-generation pass covering every individually approved contact,
then one confirm-then-create cycle per audience group (see section 4a
below) before dispatch/launch.

---

## 4. Campaign Agent

File: [app/agents/campaign_agent.py](app/agents/campaign_agent.py)
Prompt: [app/prompts/campaign_prompt.py](app/prompts/campaign_prompt.py)
Tools: [app/tools/campaign_tools.py](app/tools/campaign_tools.py)

### Responsibility
**Drafting** only, for **every individually approved contact** across every
group, in one pass at the end. Takes each contact's approved strategy/plan
as-is — never changes product, package, or strategy. Identifies the
customer type, finds or generates a template, and personalizes it —
repeated once per `contact_plans` entry. Does **not** send or schedule
anything itself: every sequence step is left `status: "pending_dispatch"`
for the **Communication Agent** to actually deliver, via MCP or the SMTP
fallback. Does **not** create or launch a real MCP campaign either — it only
prepares the ground (per-audience-group content + an informational MCP
snapshot) for **Campaign Confirm**, the next node, to do that after a human
reviews it. This mirrors the Planner/Campaign split on the outbound-planning
side — decide vs. execute — just one layer further down (draft vs. dispatch,
and now also prepare vs. confirm-and-create).

Unlike Planner/Approval, this node itself needs no human-in-the-loop pause,
so it doesn't need its own graph-level loop either — it just iterates
`contact_plans` in-process in a single node call. (The confirmation pause
lives in the *next* node, Campaign Confirm, below.)

### Pipeline inside the node
0. `sender_details = config.get_sender_details()` — resolved **once per run** (it's the operator's own identity, not per-contact), not per-contact-plan. See "Sender identity" below.

For each entry in `state["contact_plans"]`, `_run_campaign_for_one(strategy, campaign_plan, client_profile, email=None, phone=None, sender_details=None)`:
1. `_derive_customer_type(client_profile, strategy)` — builds a slug like `retail_business_owner` from industry + target role.
2. `channel = _canonical_channel(strategy.get("channel"))` — maps the (possibly free-text, multi-word) `strategy.channel` to a stable token: anything mentioning "email" → `"email"`, "sms" → `"sms"`, "social" → `"social_media"`, otherwise the first slugified word. This is what fixes the channel-fragmentation problem described further down — see "Resolved: `strategy.channel` canonicalization" below.
3. `company = _company_name(client_profile)` — reads `client_profile["company_name"]` (the actual key the Research Agent's schema uses), falling back to the older `company` key.
4. For the `email` channel, `_build_sequence_steps(campaign_plan)` turns `campaign_plan["next_steps"]` (the Planner's human-facing recommendations) into a multi-touch sequence — one `{step, action, expected_impact}` per `next_steps` entry, or `DEFAULT_SEQUENCE_LENGTH` (3) generic steps when `next_steps` is missing/empty. `compute_sequence_offsets(len(steps))` (in `campaign_tools.py`) turns that into day-offsets — `(0, 3, 7)` by default, extended by +4 days/step for longer sequences. Non-email channels (`sms`/`social_media`) get a single-step "sequence" instead, preserving today's one-shot behavior since only email has a working send path.
5. For each step, `find_template(customer_type, channel, campaign_goal, step=n)` — look for a reusable template under `app/templates/<channel>/` for that step of the sequence (templates saved before sequencing existed have no `step` key and are treated as step 1).
   - If found → `template_source = "existing"`.
   - If not found → `call_llm(CAMPAIGN_SYSTEM_PROMPT, build_template_generation_prompt(..., step_context={step, total_steps, action, expected_impact}))` → `{subject, body, cta}`; falls back to `_heuristic_template()` if parsing fails (recorded via `_note_llm_warning`/`_note_schema_mismatch`, same pattern as Research/Planner). `step_context` steers later steps toward reminder/urgency framing instead of repeating the intro message. New template is persisted via `save_template()` (with a `_step{n}` suffix on `template_id` for steps ≥2) for future reuse. `template_source = "generated"`.
6. `personalize_template(template, variables)` — fills `{{placeholders}}` (company_name, contact_name, industry, pain_point, value_proposition, cta) using that contact's own `client_profile`, once per step. `contact_name` prefers `client_profile["contact_name"]` (a real decision-maker name, if the Approval node found one — see "What happens on approval" above), then falls back to the company name, then the literal string `"there"` — never the audience *role* (`strategy.target`), since greeting "Hi Business owner / marketing manager," reads as an unfilled slot.
7. `create_campaign()` → `launch_campaign()` (both mocked wrapper calls bracketing the draft in `app/tools/campaign_tools.py` — unrelated to the real MCP tools of the same name, and no real send happens here). For the `email` channel, each step's `status` is set to `"pending_dispatch"` **only if `email` is present** on the contact, or `"skipped_no_email"` if not; non-email channels get `"not_applicable"` (no direct-send path without MCP). `send_at` for steps ≥2 is computed from that step's day-offset (`compute_send_at`) but nothing is actually sent or scheduled yet — that's entirely the Communication Agent's job, later. Each step's status is recorded in the `sequence` list on the returned `campaign_assets` (see Output below).
8. `sender_details` is echoed onto the returned `campaign_assets` as `from_email`/`from_name`/`from_phone` — so each generated asset records who it would be sent *from*, alongside who it's sent *to* (`recipient_email`/`recipient_phone`); the Communication Agent reuses these same fields for the actual send.

After every contact's content is drafted, the node makes one more, purely
informational MCP call — `initialize()` → `list_audience_options()` +
`list_campaigns()` (when `MCP_SERVER_URL`/`MCP_JWT` are configured) — and
writes the results to `state["mcp_audience_options"]`/
`state["mcp_campaigns_snapshot"]`, so **Campaign Confirm** (next) doesn't
have to repeat those calls. It also resets `state["current_campaign_group_index"]`
to `0`, the loop counter Campaign Confirm uses.

Note: contacts in the same group share `strategy`/`campaign_plan` (and
therefore usually the same `customer_type` → the same template gets
reused/generated once and shared), but each still gets its own
personalization pass, its own `email`/`phone`, and its own `campaign_assets`
entry.

### Sender identity

`campaign_agent()` needs to know *who* is sending outbound campaigns —
that's operator-level configuration, not something the Research/Planner
pipeline produces. `config.get_sender_details()` resolves it with per-field
fallback: `app/knowledge/company/profile.json` (copy from the committed
`profile.example.json` template — `{sender_email, sender_name,
sender_phone, smtp: {host, port, username, password}}`) wins for any field
it sets; otherwise the matching `.env` var (`SENDER_EMAIL`, `SENDER_NAME`,
`SENDER_PHONE`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`)
is used instead. `profile.json` is gitignored (it can hold an SMTP
password); the `.env` fallback exists so a deployment doesn't strictly need
that file. Resolved once per `campaign_agent()` call and written to
`state["sender_details"]` at the top level, in addition to being stamped
onto every `campaign_assets` entry.

### Input (reads from state)
```jsonc
{
  "contact_plans": [
    {
      "company": "Ganapati Jewellers Nepal Pvt. Ltd",
      "website": "https://ganapatijewellers.com/",
      "email": "info@ganapatijewellers.com",   // from the contacts_research entry — actually used to send now
      "phone": "+977-1-4123456",
      "client_profile": { "company_name": "...", "contact_name": "Ram Sharma", /* set only if research found a named decision maker */ "industry": "...", "..." : "..." },
      "selected_product": { /* shared across this contact's group */ },
      "strategy": { /* shared across this contact's group */ },
      "campaign_plan": { /* shared across this contact's group */ },
      "campaign_plan_report": "..."
    }
    /* ...one entry per approved contact, across every approved group */
  ]
}
```

### Output (writes to state — feeds straight into the Communication Agent next, not terminal)
```jsonc
{
  "contact_plans": [
    {
      "company": "Ganapati Jewellers Nepal Pvt. Ltd",
      /* ...same fields as input, plus: */
      "campaign_assets": {
        "channel": "email",
        "sequence": [
          {
            "step": 1,
            "send_at": null,                                        // step 1 dispatches as soon as due, not scheduled
            "status": "pending_dispatch" | "skipped_no_email" | "not_applicable",
            "template_id": "retail_business_owner_generate_product_demo_v1",
            "template_source": "existing" | "generated",
            "subject": "...",
            "body": "...",
            "cta": "..."
          },
          {
            "step": 2,
            "send_at": "2026-08-20T12:00:00+00:00",                 // ISO-8601, computed from compute_send_at()
            "status": "pending_dispatch" | "skipped_no_email" | "not_applicable",
            "template_id": "retail_business_owner_generate_product_demo_step2_v1",
            "template_source": "existing" | "generated",
            "subject": "...",
            "body": "...",
            "cta": "..."
          }
          /* ...one entry per sequence step (default 3 for email, sourced from campaign_plan.next_steps
             when present, else DEFAULT_SEQUENCE_LENGTH generic steps; always exactly 1 entry for
             sms/social_media, which have no direct-send path without MCP configured) */
        ],
        /* top-level fields below mirror sequence[0] — kept for back-compat with single-send callers */
        "template_id": "retail_business_owner_generate_product_demo_v1",
        "template_source": "existing" | "generated",
        "subject": "...",
        "body": "...",
        "cta": "...",
        "recipient_email": "info@ganapatijewellers.com",  // echoes the input email (or null)
        "recipient_phone": "+977-1-4123456",               // echoes the input phone (or null)
        "send_status": "pending_dispatch" | "skipped_no_email" | "not_applicable",  // mirrors sequence[0].status — the Communication Agent overwrites this to sent/scheduled/failed
        "from_email": "campaigns@yourcompany.com",          // from sender_details — same for every contact this run
        "from_name": "Your Company",
        "from_phone": "+1-555-0100"
      }
    }
    /* ...one entry per approved contact */
  ],
  "campaign_assets": { /* same shape as one contact_plans[i].campaign_assets — the LAST contact processed, kept for back-compat with single-contact callers */ },
  "selected_templates": ["retail_business_owner_generate_product_demo_v1", "retail_business_owner_generate_product_demo_step2_v1", "..."],  // flattened across every step of every contact's sequence
  "sender_details": {
    "sender_email": "campaigns@yourcompany.com",
    "sender_name": "Your Company",
    "sender_phone": "+1-555-0100",
    "smtp": { "host": "smtp.yourprovider.com", "port": 587, "username": "...", "password": "..." }
  },
  "mcp_audience_options": { /* list_audience_options() result, or null if MCP isn't configured/reachable */ },
  "mcp_campaigns_snapshot": { /* list_campaigns() result, or null */ },
  "current_campaign_group_index": 0,  // fresh loop counter for Campaign Confirm, next
  "llm_warnings": [ "…" ]  // accumulated across Research + Planner + Campaign so far this run
}
```

Required LLM JSON schema for template generation: `{subject, body, cta}`.

Note: `campaign_assets` at the top level is now only the **last** processed
contact's assets — with multiple approved contacts, `contact_plans` (each
entry carrying its own `campaign_assets`) is the authoritative output, not
the top-level field.

---

## 4a. Campaign Confirm (not an LLM agent — a graph gate)

Node: `campaign_confirm_node` in [app/domains/campaign/graph.py](app/domains/campaign/graph.py)

### Responsibility
A **second** human-in-the-loop gate, mirroring `human_approval_node`'s loop
shape but over **audience groups** instead of contact groups: pauses once
per group of `contact_plans` sharing the same `audience_group_concept_id`
(`app/agents/campaign_agent.py::group_indices_by_audience`), shows the
content Campaign Agent already generated for that group plus its resolved
target BoomConsole audience, and only *then* calls the MCP server's
`create_campaign` for real — or skips it entirely. Per-contact direct
dispatch (email/SMS/social, handled later by Communication Agent) is
unaffected either way; this gate only controls whether/how a real
audience-wide marketing campaign gets created.

### Input (payload shown to the human on interrupt)
```jsonc
{
  "progress": "1 of 2",                     // "this audience group's position" of "total audience groups"
  "group_name": "Cafes Around Lalitpur Group", // resolved from available_groups by audience_group_concept_id, or "(not yet synced to BoomConsole)"
  "member_count": 2,
  "member_companies": ["Ganapati Jewellers Nepal Pvt. Ltd", "Shree Riddhi Siddhi Jewellers"],
  "subject": "...",                          // from the representative member's campaign_assets
  "body": "...",
  "audience_group_concept_id": "123",
  "available_groups": [ { "concept_id": "123", "name": "Cafes Around Lalitpur Group", "member_companies": ["..."] } ],
  "decision_options": {
    "approved": { "description": "Create the real MCP campaign ... with an optional audience_group_concept_id override and schedule_time.", "resume_payload": { "campaign_decision": "approved", "audience_group_concept_id": "<optional override>", "schedule_time": "<optional: UTC date+time, e.g. 2026-08-20T09:00:00>" } },
    "skip":     { "description": "Don't create a real MCP campaign for this group at all.", "resume_payload": { "campaign_decision": "skip" } }
  }
}
```

### What happens on approval
On `approved`, the node — right in the interrupt handler, not a separate
agent module — resolves the audience (override, or the value shown),
constructs an `MCPClient`, calls `initialize()` then `create_campaign(type="regular",
name=f"{company} campaign", audienceKind="group", audienceId=<resolved id>,
category="general", subject=..., body=..., scheduleTime=_format_schedule_time(schedule_time))`,
and extracts the new campaign's id via `mcp_client.extract_campaign_id()`.
`_format_schedule_time()` normalizes an optional UTC `schedule_time` to the
`YYYY-MM-DDTHH:MM:SSZ` shape the server expects, defaulting to the current
time if omitted/unparseable. The resulting `mcp_campaign_id` (or `None` on
any failure, with `mcp_campaign_error` set) and the resolved
`audience_group_concept_id` are stamped onto **every** member of that
audience group's `contact_plans` entries. On `skip`, the same fields are set
with `campaign_id=None` and `error: "skipped by reviewer"`. Either way, one
summary dict (`audience_group_concept_id`, `mcp_campaign_id`, `subject`,
`status: "created"|"skipped"|"failed"`, `error`) is appended to
`state["group_mcp_campaigns"]`, and `current_campaign_group_index` is
incremented.

Nothing is actually **launched** at this point — `create_campaign` only
creates it; `launch_campaign` happens in Communication Agent, next, once
every audience group has been through this gate.

### Routing (`route_after_campaign_confirm`)
Loops back to `campaign_confirm` while `current_campaign_group_index` is
less than the number of audience groups; once every group has been through
the gate, moves on to `communication`.

---

## 5. Communication Agent

File: [app/agents/communication_agent.py](app/agents/communication_agent.py)
Tools: [app/tools/mcp_client.py](app/tools/mcp_client.py), [app/tools/campaign_tools.py](app/tools/campaign_tools.py)

### Responsibility
The delivery layer — **HOW** a message actually reaches a prospect, never
**WHAT**/**WHY**/**whether** (that's Planner/Campaign for content, Campaign
Confirm for whether a real campaign gets created at all, Reply Agent for
inbound). Runs once, right after **every** audience group has cleared
Campaign Confirm, with no human-in-the-loop pause of its own — the last
node before `END`.

This file also still defines `reply_node`/`process_incoming_replies()` (see
"Reply intake — implemented but not wired in" below), but
`app/graph/workflow.py` only wires up `communication_agent` as a graph node
today; the pipeline is `campaign_confirm → communication → END`, not
`→ communication → reply → END`.

### Pipeline inside `communication_agent`
Two independent, additive things, neither of which ever raises or blocks
the other:

**1. Per-contact dispatch** (`_dispatch_pending_steps`)
For every `contact_plans[i]`, walk `campaign_assets.sequence` and, for each
step that is still `status == "pending_dispatch"` **and** due
(`_is_due(send_at)` — true if `send_at` is unset or already in the past;
naive timestamps are treated as UTC):
1. `_send_with_retry()` → `_send_once()` attempts the send, retrying up to
   `COMMUNICATION_SEND_MAX_RETRIES` (`.env`, default `2`) times if it comes
   back `"failed"`.
2. If an MCP client is configured (`MCP_SERVER_URL`/`MCP_JWT` set) — used
   for **every** channel: `mcp_client.send_message()` for an immediate
   step, `mcp_client.schedule_message()` for a step carrying `send_at`.
3. Otherwise — **email only** — falls back to direct SMTP via
   `send_email()`/`schedule_email()` (`app/tools/campaign_tools.py`), the
   same credentials Campaign Agent resolved via `get_sender_details()`.
   `sms`/`social_media` steps without MCP configured get
   `status: "not_applicable"` — no direct-send path exists for them yet.
4. The step's new `status` (`sent`/`scheduled`/`failed`/`not_applicable`)
   replaces `pending_dispatch` in `sequence`, and `campaign_assets.send_status`
   is updated to mirror the first step's status. A step that still fails
   after every retry is appended to `state["pending_escalations"]`
   (`type: "send_failure"`) instead of disappearing silently.
5. Every attempt (success or failure) is appended to that contact's own
   `contact_plans[i]["communication"]["messages"]` thread
   (`direction: "outbound"`) — see "Per-contact message history" below.

**2. Group MCP campaign launch** (`_launch_group_campaigns`): Campaign
Confirm already **created** one real MCP campaign per audience group and
stamped its id onto every member's plan as `mcp_campaign_id`. This step
collects every **unique** id across `contact_plans` (deduped, since a
group's members all share one id) and calls
`mcp_client.launch_campaign(campaign_id)` once per id:
1. Result per id: `{"campaign_id", "status": "launched"|"failed", "error"}`.
2. `_build_campaign_run_summary()` merges each group's create outcome
   (`state["group_mcp_campaigns"]`, from Campaign Confirm) with its launch
   outcome above into one human-readable line per group — e.g. `"SUCCESS:
   campaign 'Acme Co campaign' (id=42) created and launched"`, `"FAILED to
   launch campaign ... : <error>"`, or `"... created but not launched — MCP
   not configured"` — printed to the console (`[CAMPAIGN] ...`) and written
   to `state["campaign_run_summary"]`.
3. The raw per-id launch results are written to `state["mcp_campaign"]` — a
   **list** now (one entry per unique campaign id), not a single dict, since
   a run can create multiple real campaigns (one per audience group).

A missing MCP config, unreachable server, or a group with no
`mcp_campaign_id` (never confirmed, or Campaign Confirm skipped/failed it)
never fails the graph run — that group's line in `campaign_run_summary`
just reflects the gap.

### Per-contact message history

`contact_plans[i]["communication"]["messages"]` is a list, not a top-level
state field — each entry is
`{direction: "outbound"|"inbound", step, message_id, channel, subject,
body, timestamp, status}`. Dispatch (above) appends to it; so would reply
intake, if it were wired into the graph (see below).

### Input (reads from state)
```jsonc
{
  "contact_plans": [ /* from Campaign Confirm — each with campaign_assets.sequence steps to dispatch, and mcp_campaign_id stamped per audience group */ ],
  "group_mcp_campaigns": [ /* from Campaign Confirm — one create-outcome entry per audience group */ ]
}
```

### Output (writes to state — the last node before END)
```jsonc
{
  "contact_plans": [
    {
      /* ...same fields as input, with campaign_assets.sequence[i].status
         updated from "pending_dispatch" to "sent"|"scheduled"|"failed"|
         "not_applicable", and a new "communication": {"messages": [...]} key */
    }
  ],
  "mcp_campaign": [
    { "campaign_id": "42", "status": "launched", "error": null }
    /* ...one entry per unique campaign id launched this run */
  ],
  "campaign_run_summary": [
    { "status": "success", "stage": "launch", "campaign_id": "42", "message": "SUCCESS: campaign 'Acme Co campaign' (id=42) created and launched" }
    /* ...one entry per audience group */
  ],
  "pending_escalations": [ { "type": "send_failure", "contact": "...", "step": 2, "error": "..." } ]  // appended, not replaced
}
```

Configure via `.env`: `MCP_SERVER_URL`, `MCP_JWT`, `MCP_TIMEOUT`,
`COMMUNICATION_SEND_MAX_RETRIES`. (`MCP_DEFAULT_AUDIENCE_ID`/
`MCP_DEFAULT_AUDIENCE_KIND` are no longer read anywhere — audience is always
a specific BoomConsole group's `concept_id`, chosen per group at the
Campaign Confirm gate.)

### Reply intake — implemented but not wired in

This module also defines `reply_node()`/`process_incoming_replies(state)`,
which would poll the MCP server for inbound prospect replies and hand each
to the Reply Agent — see [section 6](#6-reply-agent-not-currently-wired-into-the-graph)
below for the full pipeline description. **`app/domains/campaign/graph.py` does not
add a `reply` node to the graph**, so none of this runs automatically today.
`process_incoming_replies(state)` remains directly callable (it's a plain
function, not gated behind the graph node) for a script, test, or future
poller/webhook to invoke on its own.

---

## 6. Reply Agent (not currently wired into the graph)

File: [app/agents/reply_agent.py](app/agents/reply_agent.py)
Prompt: [app/prompts/reply_prompt.py](app/prompts/reply_prompt.py)
Invoked by: `communication_agent.py`'s `reply_node` / `process_incoming_replies()` — **neither of which `app/domains/campaign/graph.py` currently wires into the compiled graph**. Everything below describes what this code does when called directly; it just doesn't run automatically as part of a `build_workflow()`/`graph` run today (the graph ends at `communication → END`).

### Responsibility
Interprets **one** inbound prospect reply and decides what (if anything) to
say back, using only verified product knowledge. Decides **WHAT** to say
and whether it's safe to auto-send; never sends anything itself — the
Communication Agent executes the decision. Not a graph node itself — called
as a plain per-message function, the same way `campaign_agent.py` calls
`_run_campaign_for_one()` per contact.

### Pipeline (inbound reply intake, driven by `reply_node`)
1. `reply_node` delegates entirely to `process_incoming_replies(state)`,
   which is also exported as a **standalone function** — not just wrapped
   by the graph node — so a future poller/webhook/FastAPI endpoint can
   trigger reply processing on its own schedule, independent of a full
   graph run (this graph is request/response, with no notion of time
   passing between invocations).
2. `_poll_incoming_messages()` — `mcp_client.list_incoming_messages(since=cursor)`,
   where `cursor` is `state["reply_poll_cursor"]` (advanced to the last
   processed message's id so repeat polls don't reprocess the same
   messages). Without an MCP client configured, this is a no-op — inbound
   reply handling requires the MCP server; there's no SMTP-side fallback
   for *receiving*.
3. `_find_matching_plan_index()` matches the sender (`from`/`email`/`phone`)
   case-insensitively against every `contact_plans[i]`'s known
   email/phone. An unmatched sender is escalated
   (`type: "unmatched_reply"`) rather than guessed at.
4. A matched message is appended to that contact's `communication.messages`
   thread (`direction: "inbound"`), then handed to
   `reply_agent(inbound_message, contact_plan, state)`:
   - `_build_reply()` — `call_llm(REPLY_SYSTEM_PROMPT, build_reply_analysis_prompt(...))`,
     given the message body, the prospect's `client_profile`/
     `strategy.value_proposition`, and every loaded product
     (`app/knowledge/products.py::load_products()`). Requires
     `REQUIRED_REPLY_KEYS` (`intent, sentiment, is_product_related,
     product_questions, reply_subject, reply_body, confidence`) in the
     parsed JSON; falls back to a heuristic pipeline otherwise:
     `_classify_intent_heuristic()` (keyword-based: unsubscribe /
     out_of_office / objection / question / interested / unknown) →
     `_search_product_knowledge()` (keyword overlap against product
     name/description/features/problems-solved/packages, only for
     product-related messages) → `_generate_reply_heuristic()` (template
     reply built **only** from matched knowledge — never invents a
     feature/price; returns `reply_body: None` for unsubscribe/
     out-of-office/unanswerable messages rather than guessing).
   - `_decide()` — the auto-reply/escalate gate: escalates on an
     unrecognized non-product reply, `unsubscribe`/`out_of_office` (never
     auto-replied to regardless of confidence), a missing `reply_body`, or
     confidence below `REPLY_AUTO_SEND_CONFIDENCE_THRESHOLD` (`.env`,
     default `0.75`); otherwise `auto_reply`.
   - Returns one `reply_actions` entry (`{message_id, contact, intent,
     sentiment, is_product_related, product_questions, matched_knowledge,
     confidence, decision, reply_subject, reply_body, escalation_reason}`)
     plus any `llm_warnings` from the analysis call.
5. Back in `communication_agent.py`: **`auto_reply`** → the drafted reply
   is sent immediately via `_send_with_retry()` (no scheduling — replies go
   out right away); a failed send is escalated (`type: "send_failure"`).
   **`escalate`** → appended to `pending_escalations`
   (`type: "reply_escalation"`, with `escalation_reason`), no send
   attempted.

### Input (one inbound message + the contact's plan)
```jsonc
{
  "message_id": "msg_123", "from": "owner@ganapatijewellers.com",
  "channel": "email", "subject": "Re: your outreach",
  "body": "What's included in the managed package?", "timestamp": "2026-08-18T09:00:00+00:00"
}
```

### Output (one `reply_actions` entry, merged by the caller)
```jsonc
{
  "message_id": "msg_123",
  "contact": "Ganapati Jewellers Nepal Pvt. Ltd",
  "intent": "question",
  "sentiment": "neutral",
  "is_product_related": true,
  "product_questions": ["What's included in the managed package?"],
  "matched_knowledge": [ { "product_id": "growth_suite", "...": "..." } ],
  "confidence": 0.82,
  "decision": "auto_reply",
  "reply_subject": "Re: your question",
  "reply_body": "Hi Ram,\n\nGreat question — the managed package includes...\n\nBest,\nThe Team",
  "escalation_reason": null
}
```

Required LLM JSON schema for reply analysis: `{intent, sentiment,
is_product_related, product_questions, reply_subject, reply_body,
confidence}` (plus an optional `matched_knowledge_ids`/`matched_knowledge`).

---

## End-to-end state shape (`SalesState`)

Defined in [app/graph/state.py](app/graph/state.py) — every key is optional
(`total=False`) since it's populated incrementally as the graph runs:

| Key | Set by |
|---|---|
| `campaign_request` | caller (initial input) |
| `client_profile`, `research_result`, `research_report`, `contacts`, `contacts_research`, `ranked_contacts`, `lead_generation`, `selection_meta` | Research Agent on the initial run; `client_profile`/`research_result`/`research_report` also re-written by Planner from the current group's representative; `contacts_research` also updated in-place by Research on `reanalyze` |
| `current_group_index`, `reanalyze_group_index` | Initialized by Research (`current_group_index: 0`); both advanced/set by the Approval node; `reanalyze_group_index` consumed and reset to `None` by Research |
| `contact_plans` | Initialized empty by Research; appended to by the Approval node (once per approved group); each entry gains `campaign_assets` from Campaign Agent |
| `contact_groups_sync` | Approval node — appends one BoomConsole group-sync result (`{"ok": ..., "concept_id": ..., ...}` or `{"ok": False, "error": ...}`) per approved group; empty/absent when BoomConsole isn't configured |
| `product_options`, `selected_product`, `product_selection_required`, `strategy`, `campaign_plan`, `campaign_plan_report` | Planner Agent — always for the *current* group only |
| `approval_status`, `feedback`, `reanalysis_notes` | Human Approval node (Planner resets `feedback` to `""`; Research Agent resets `reanalysis_notes` to `""` after consuming it) |
| `campaign_assets`, `selected_templates`, `sender_details`, `mcp_audience_options`, `mcp_campaigns_snapshot` | Campaign Agent — `campaign_assets` is now just the last-processed contact's assets; `contact_plans` is authoritative for multi-contact output; `sender_details` resolved once per run (and re-resolved by Communication Agent for the SMTP fallback send); `mcp_audience_options`/`mcp_campaigns_snapshot` are an informational MCP snapshot for Campaign Confirm to reuse |
| `current_campaign_group_index`, `group_mcp_campaigns` | Initialized by Campaign Agent (`current_campaign_group_index: 0`); both advanced/appended-to by Campaign Confirm, once per audience group — mirrors `current_group_index`/`contact_plans` for the approval loop, but for the confirm loop |
| `contact_plans[i].mcp_campaign_id`, `.mcp_campaign_error`, `.audience_group_concept_id`, `.campaign_start_at` | `audience_group_concept_id`/`campaign_start_at` stamped by the Approval node at plan-approval time; `mcp_campaign_id`/`mcp_campaign_error` stamped by Campaign Confirm once that contact's audience group has been confirmed (or skipped/failed) |
| `mcp_campaign`, `campaign_run_summary` | Communication Agent — `mcp_campaign` is a **list**, one entry per unique real campaign id launched this run (not a single dict); `campaign_run_summary` is the merged, human-readable create+launch outcome, one line per audience group |
| `incoming_messages`, `reply_actions`, `pending_escalations`, `reply_poll_cursor` | `pending_escalations` is written by Communication Agent's dispatch/launch failures. `reply_actions`/`reply_poll_cursor`/`incoming_messages` belong to the reply-intake code (`reply_node`/`process_incoming_replies`) — **implemented but not currently invoked by the graph**, so they stay empty/absent on a normal run unless that function is called directly. Per-contact message history itself lives nested at `contact_plans[i]["communication"]["messages"]`, not as a top-level list |
| `llm_warnings` | Cross-cutting — Research, Planner, and Campaign each append their own module's LLM-fallback reasons onto whatever prior nodes already collected; never reset mid-run (only cleared per-node internally before that node's own contribution is added back) |

## Running it

- Programmatic/local runs (tests, [app/main.py](app/main.py)): `build_workflow()` compiles the graph with an in-memory `MemorySaver` checkpointer so `interrupt()`/resume works standalone.
- `langgraph dev` / LangGraph Platform: the module-level `graph` in [app/domains/campaign/graph.py](app/domains/campaign/graph.py) is compiled without a checkpointer — the platform supplies its own persistence for the interrupt/resume cycle.

See [app/main.py](app/main.py) for a minimal example. It first interactively
prompts for the `campaign_request` itself — search-for-leads mode
(`query`/`requested_contacts`/optional `goal`) or specific-companies mode
(repeatedly prompts for a company, building up a `contacts: [...]` list;
each entry is `company_name` + optional `website`/`email`/`phone`, or
`id:<contact_id>` to re-research an already-saved contact; blank company
name ends the loop) — before invoking the graph, rather than hardcoding a
client. It then prints `campaign_plan_report` (extracted from the interrupt
payload — the raw payload underneath also carries `group_members`/
`progress` when the request spans more than one contact group) followed by
the raw `__interrupt__` payload, and interactively prompts (`approve / edit
/ reanalyze`) for a decision and resumes the graph with the matching
payload — looping (printing each subsequent interrupt and re-prompting)
until `approve` is chosen **for every group** and the final state (with
`contact_plans`, each entry carrying its own `campaign_assets`) is printed.
Typing `edit` prompts for free-text feedback and resumes with
`Command(resume={"approval_status": "edit", "feedback": <typed text>})`;
typing `reanalyze` prompts for notes and resumes with
`Command(resume={"approval_status": "reanalyze", "notes": <typed text>})`.
Because the loop is now per-group, a multi-industry batch of contacts will
pause and prompt **multiple times** before reaching Campaign — once (or
more, if edited/reanalyzed) per group, not once for the whole run.

Once every group is approved, the graph runs Campaign Agent and then pauses
**again**, once per audience group, at `campaign_confirm_node` — `app/main.py`'s
`while "__interrupt__" in state:` loop is generic enough to catch this
second gate too (it doesn't distinguish which node raised the interrupt),
but `_prompt_decision()` was written only for the approval gate's
`approval_status` shape, not `campaign_confirm_node`'s `campaign_decision`
shape. So today, resuming a `campaign_confirm` interrupt from `app/main.py`
sends `{"approval_status": "approved", ...}`, which `campaign_confirm_node`
doesn't recognize (`decision.get("campaign_decision", "skip")` falls
through to its default) — **every audience group's real campaign gets
skipped** when driven from the CLI, even though you're prompted and type
"approve." Per-contact dispatch and any group's *local* content are
unaffected; only the real MCP `create_campaign` call is skipped. Driving
this gate correctly today requires resuming with the `campaign_decision`
shape directly (e.g. via LangGraph Studio's raw resume box, or a custom
script) — see [section 4a](#4a-campaign-confirm-not-an-llm-agent--a-graph-gate)
above for the exact payload.

Once every audience group has been through Campaign Confirm, `app/main.py`
lets the graph run through Communication Agent to completion with no further
prompts, and prints the final state, including each contact's dispatched
`campaign_assets.sequence`, `state["mcp_campaign"]`,
`state["campaign_run_summary"]`, and any `pending_escalations` a human
should follow up on.

---

## Current project state (as of this analysis)

- **Products loaded** (`app/knowledge/products/`): 2 files —
  `marketing-platform-documentation.json` and
  `capture-the-moment-documentation.json`, both in the detailed
  product-overview schema (normalized via `_normalize_product()`). Since
  there are 2 products, the Planner always runs the LLM/heuristic
  **product-matching** path (`product_selection_required = True`); the
  single-product shortcut is currently dead code in practice but still
  exercised by tests.
- **LLM provider**: `.env` has `LLM_PROVIDER`, `OPENAI_API_KEY`,
  `ANTHROPIC_API_KEY`, and `GOOGLE_API_KEY` all set, so `call_llm()` uses
  whichever `LLM_PROVIDER` selects (or auto-detects) rather than the offline
  stub — real model calls happen on every agent step unless overridden for
  tests (`tests/conftest.py` forces `LLM_PROVIDER=stub` for the whole suite,
  so heuristic-fallback assertions stay deterministic).
- **Deep research is implemented**: the Research Agent's `specific_contacts`
  mode runs the full website-discovery + adaptive-web-search evidence
  pipeline described in section 1 above (`research_company()` in
  `app/tools/research_tools.py`), backed by real HTTP fetching
  (`app/tools/web_fetch.py`) and real web search
  (`app/tools/web_search.py` — OpenAI hosted `web_search` when
  `OPENAI_API_KEY` is set, else a DuckDuckGo HTML scrape, no API key
  required either way). The `lead_generation` mode's candidate search
  (`search_candidate_contacts`) is also real now (previously 100% synthetic
  `"{Industry} Prospect N"` fabrication). `SEARCH_PROVIDER=stub` (used by
  the test suite) swaps in deterministic offline results instead of hitting
  the network.
- **Contacts persist across runs**: every deep-research profile is saved to
  `app/data/contacts/*.json` (`app/tools/contact_store.py::save_contact()`),
  merge-aware so a repeat request for the same company (matched by
  `contact_id`, or by company+website) adds to what's known rather than
  overwriting it. `campaign_request["contacts"]` entries can reference a
  saved contact directly via `{"contact_id": "<slug>"}` instead of retyping
  its details.
- **Product knowledge loading moved to `app/knowledge/products.py`**,
  shared by both the Planner (`load_products()`, product matching) and the
  Research Agent (`build_default_goal()`, deriving a default `goal` when
  `campaign_request` doesn't supply one).
- **Multi-contact research no longer merges results.** An earlier version of
  the Research Agent unioned list fields (pain points, competitors, ...)
  across every researched contact into one `research_result`. That's gone —
  every contact is now fully researched independently and kept in
  `contacts_research`, but only the **first** entry (or the top-ranked one,
  if `choose_top_contacts_number` triggered ranking) feeds `research_result`/
  `client_profile` to the Planner. The combined `research_report` still
  covers every contact for human review, it just no longer drives planning
  for anything but the top pick.
- **Optional LLM-based lead ranking**: `campaign_request["choose_top_contacts_number"]`
  (specific-contacts mode only) triggers `_rank_and_select_contacts()` —
  ranks all researched contacts against the sales `goal` via
  `build_lead_ranking_prompt()`, with a same-order heuristic fallback
  (`_heuristic_rank()`) if the LLM response is malformed.
- **Campaign plan gained a `next_steps` action plan and a human-readable
  report**: `build_strategy_prompt()` now requires `campaign_plan.next_steps`
  (3-5 concrete onboarding → engagement steps), and `planner_agent()` renders
  the whole plan into `campaign_plan_report` via the new
  `app/reports/campaign_plan_report.py`, shown at the human-approval
  interrupt (`app/main.py` now prints it before the raw JSON payload).
- **New shared `app/reports/formatting.py::bullet_list()`** — the
  dict-aware bullet-list renderer used by both `research_report.py` and
  `campaign_plan_report.py`, deduplicating what used to be
  `research_report.py`-only formatting logic.
- **Planning/approval is now grouped by industry, looping per group**
  (`app/graph/contact_queue.py`, new): with multiple researched contacts,
  Planner + Human Approval no longer run once for the whole batch (nor once
  per contact) — they loop once per business-category group, so
  same-industry contacts share one plan/approval decision while
  different-industry contacts each get their own. `reanalyze` now only
  re-researches the current group's representative contact, not the whole
  request. Campaign still runs once at the end, generating assets for every
  individually approved contact via the new `contact_plans` state field.
  This changes the interrupt/resume shape (`group_members`/`progress` added
  to the payload) and means `app/main.py`'s approval loop may now pause and
  prompt multiple times per run instead of once.
- **Campaign Agent personalization bug fixes**: `_company_name()` now reads
  `client_profile["company_name"]` (the key the Research Agent's schema
  actually produces) instead of `company`, which previously meant every
  research-produced profile silently personalized templates with an empty
  company name. `contact_name` personalization now prefers a real named
  decision maker (surfaced onto `client_profile["contact_name"]` by the
  Approval node when research found one — see the Human Approval section
  above), then the company name, then `"there"` — never the audience role
  string like `"Business owner / marketing manager"`.
- **`strategy.channel` free-text fragmentation is now handled** — see
  "Resolved: `strategy.channel` free-text fragmentation" further down.
- **Real email addresses are threaded through to dispatch**: `email`/
  `phone` are stamped onto every `contacts_research` entry by
  `research_agent()`, copied onto each `contact_plans` entry by the
  Approval node, and passed into `campaign_agent()`'s
  `_run_campaign_for_one()`. A step is left `pending_dispatch` only when a
  real `email` is on file for that contact (channel is email but no
  address → `send_status: "skipped_no_email"` instead of silently
  "sending" to the company name, which is what happened before).
- **Campaign drafting and message delivery are now separate agents**: what
  used to be `campaign_agent()` calling `send_email()`/`schedule_email()`
  directly is now split — Campaign Agent only drafts and leaves every
  sequence step `pending_dispatch`; the new **Communication Agent**
  (`app/agents/communication_agent.py`) is the one place that actually
  sends, preferring the Communication MCP server (`app/tools/mcp_client.py`)
  when configured and falling back to SMTP for email only, with bounded
  retry (`COMMUNICATION_SEND_MAX_RETRIES`) and escalation
  (`state["pending_escalations"]`) on repeated failure. The graph gained two
  new nodes for this at the time: `campaign → communication → reply → END`.
  **Superseded** — see the bullet below; the `reply` node was later removed
  from the graph.
- **Inbound prospect replies were handled end-to-end at the time, but the
  `reply` node has since been removed from the graph** (see the next bullet
  for what replaced it): the **Reply Agent**
  (`app/agents/reply_agent.py`), invoked per-message by Communication
  Agent's `reply_node`/`process_incoming_replies()`, polls the MCP server
  for new replies, classifies intent/sentiment, answers product questions
  only from verified `app/knowledge/products/*.json` content, and returns a
  confidence score. Communication Agent auto-sends the drafted reply when
  confidence clears `REPLY_AUTO_SEND_CONFIDENCE_THRESHOLD` (default
  `0.75`), otherwise escalates to a human. Every inbound/outbound message
  (including auto-replies) is appended to
  `contact_plans[i]["communication"]["messages"]`. **This code is all still
  present and tested, but `app/domains/campaign/graph.py` no longer adds a `reply`
  node to the graph** — see [section 6](#6-reply-agent-not-currently-wired-into-the-graph)
  above.
- **Real marketing campaigns are now per audience group, gated by a second
  human confirmation, instead of one bulk campaign at the end**: what used
  to be `communication_agent()`'s `_launch_bulk_campaign()` (one campaign,
  built from the first contact with content, sent to a fixed
  `.env`-configured default audience) is now split across three places —
  Campaign Agent prepares content + an informational MCP snapshot per
  audience group (`audience_group_concept_id`, stamped by the Approval node
  from the group's own just-synced BoomConsole `concept_id`, or an override
  a human picked at approval time); the new **Campaign Confirm** graph node
  (`app/domains/campaign/graph.py::campaign_confirm_node`) pauses once per audience
  group to show that content and actually call `create_campaign`, after a
  human approves (or skips) it; Communication Agent then only *launches*
  each already-created campaign (`_launch_group_campaigns()`) and builds a
  human-readable `campaign_run_summary`. `get_mcp_config()` no longer
  resolves `MCP_DEFAULT_AUDIENCE_ID`/`MCP_DEFAULT_AUDIENCE_KIND` — every
  real campaign now targets a specific BoomConsole group. The graph shape
  changed to `campaign → campaign_confirm (loops per audience group) →
  communication → END`. See [section 4a](#4a-campaign-confirm-not-an-llm-agent--a-graph-gate)
  above.
- **BoomConsole-synced contacts currently use a static test email, not
  their real one** (`TEST_EMAIL` in `app/tools/db_sync.py::_sync_contact_async`)
  — a deliberate safeguard so a real per-group MCP campaign (which sends to
  that group's synced members' emails) can't reach an actual prospect while
  this flow is being tested. See README's BoomConsole section.
- **Synced group names now prefer the original lead-generation `query`**
  over the shared industry (`app/tools/group_formatter.py::_group_name`),
  since multiple runs landing on the same industry were otherwise
  indistinguishable in BoomConsole.
- **Product matching and strategy generation now reason over the whole
  contact group, not just the representative** (`planner_agent.py`):
  `_match_products()`/`_build_strategy()` take `group: list[dict]` and
  format every member's research into the prompt (`_format_group_research()`
  in `planner_prompt.py`), and the heuristic fallbacks aggregate pain points/
  industries across the whole group. Package selection (`_select_package()`)
  and the top-level `client_profile`/`research_result`/`research_report`
  written to state are still representative-only.
- **Promotional offers and date-bound campaigns**: rejection/edit `feedback`
  can now describe a promotional offer or a specific sale window, and the
  Planner (both the LLM prompt and the offline heuristic path — see
  "Promotional offers & date-bound campaigns" above) builds `next_steps`
  around it instead of the generic 3-step template. `offer` is carried in
  `campaign_plan["offer"]`, through approval into `contact_plans`, and
  rendered in `campaign_plan_report`.
- **LLM call failures no longer crash the graph, and are surfaced to the
  human reviewer**: `app/config.py::call_llm()` now catches any provider
  SDK exception and falls back to the same offline stub used when no
  provider is configured, classifying *why* (`get_last_llm_warning()` —
  bad API key, rate limit, network error, or the response text). Every
  agent (Research, Planner, Campaign, Reply) records these plus
  schema-mismatch fallbacks into `state["llm_warnings"]`, and the Planner
  renders them as a `⚠️ LLM Fallback Warnings` section at the top of
  `campaign_plan_report`.
- **Sender/SMTP identity**: `app/knowledge/company/profile.json` (gitignored,
  copy from `profile.example.json`) or `.env` (`SENDER_EMAIL`, `SMTP_HOST`,
  etc.) supplies the operator's own sending identity, resolved once per run
  via `config.get_sender_details()` and stamped onto `state["sender_details"]`
  plus every `campaign_assets` entry's `from_email`/`from_name`/`from_phone`
  — see "Sender identity" above.
- **BoomConsole contact/group DB sync (new)**: every researched contact is
  now also pushed into BoomConsole (a concept-graph DB, `ccs`/`mftsccs` SDK)
  right after `save_contact()` (`app/tools/contact_sync.py::sync_researched_contact()`
  → `app/tools/db_sync.py`), and every approved contact-group is synced the
  same way once `human_approval_node` approves it
  (`app/tools/group_sync.py::sync_contact_group()`), linked to its members'
  already-synced contact concepts. Both are entirely optional (skipped
  without `CLIENT_ID`/`CLIENT_SECRET`/the `boomconsole` extra installed) and
  additive — local persistence to `app/data/contacts/`/`app/data/groups/`
  never depends on BoomConsole being reachable, and a sync failure is caught
  and recorded (`metadata.db_sync` on the contact, `state["contact_groups_sync"]`
  for groups) rather than aborting the run. See README's "BoomConsole
  contact/group DB sync" section for env var setup.

## Resolved: `strategy.channel` free-text fragmentation

`build_strategy_prompt()` (`app/prompts/planner_prompt.py`) still asks the
LLM for a `channel` string with no enum/format constraint, and it can still
return a descriptive multi-word phrase (e.g. `"digital channels (social
media, email) and the client's existing website"`). That used to pass
through to `find_template()`/`save_template()` verbatim as a template-store
subdirectory name, fragmenting reuse across near-duplicate phrasings and
silently no-oping the `if channel == "email"` send check for anything not
an exact match.

This is now handled at the boundary instead of at the source:
`campaign_agent.py::_canonical_channel()` maps any channel string
containing "email" → `"email"`, "sms" → `"sms"`, "social" → `"social_media"`,
else the first slugified word — so near-duplicate multi-channel phrases
that all mention email now collapse to the same `app/templates/email/`
directory and correctly trigger `send_email()`. The Planner's prompt itself
is unchanged (still unconstrained free text); the fix is a normalization
layer in the Campaign Agent, not a schema constraint upstream.


---

## Example CLI sessions (`python -m app.main`)

**Lead-generation mode:**

```text
=== New campaign ===
Search for leads or target specific companies? (search/specific) [search]: search
Goal override (optional — leave blank to auto-derive from product knowledge): Promote our new email marketing service to boutique hotels
Search query (e.g. 'jewelry stores in Kathmandu'): boutique hotels in Austin
Number of contacts to select [3]: 3
```

**Specific-companies mode (mixed fresh + saved contact):**

```text
=== New campaign ===
Search for leads or target specific companies? (search/specific) [search]: specific
Goal override (optional — leave blank to auto-derive from product knowledge):
Enter one or more companies (blank company name to stop):
  Company name (or 'id:<contact_id>' to re-research a saved contact): NLG Jewellers
  Website (optional): https://nlg.com
  Email (optional, keep if already known):
  Phone (optional, keep if already known):
  Company name (or 'id:<contact_id>' to re-research a saved contact): id:kris_kanchan_jewellery__cfe42f25
  Company name (or 'id:<contact_id>' to re-research a saved contact):
```
