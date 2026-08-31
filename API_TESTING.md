# Testing the AI Orchestrator API

Manual and Postman instructions for `app/api/server.py`, the FastAPI wrapper
around the LangGraph orchestrator (see its module docstring for design notes).

## 1. Start the server

```bash
cd multiagent-product-orchestrator
.venv/Scripts/python.exe -m uvicorn app.api.server:app --reload
```

Default base URL: `http://127.0.0.1:8000`

## 2. Auth

Every endpoint requires a Bearer JWT, verified against `ORCHESTRATOR_JWT_SECRET`
(set in your environment / `.env`). If it isn't set, the server falls back to a
hardcoded insecure default and logs a startup warning.

```
Authorization: Bearer <your jwt>
```

## 2a. CORS (browser clients only — not relevant to Postman/curl)

A browser page (e.g. the marketing UI) calling this API via `fetch`/XHR needs
a CORS-allowed origin, or the browser blocks the response client-side. Set
`ORCHESTRATOR_ALLOWED_ORIGINS` (comma-separated) in `.env`; defaults to
`https://marketing.freeschema.com` if unset. See `deploy/` for the
systemd + nginx/TLS setup used to actually expose this API to that origin in
production.

## 3. Endpoints

All requests use `Content-Type: application/json` where a body is sent.

| Step | Method | URL | Body |
|---|---|---|---|
| Start a run | POST | `/api/ai/automations` | see below |
| Poll status | GET | `/api/ai/automations/{automation_id}` | — |
| Submit a decision | POST | `/api/ai/automations/{automation_id}/decision` | see below |
| Cancel | POST | `/api/ai/automations/{automation_id}/cancel` | — |
| Retry (only if `status: FAILED`) | POST | `/api/ai/automations/{automation_id}/retry` | — |

`automation_id` comes back from the create call — use it as the path param
for every other request. Poll every ~5-10s; research + planning takes a
couple of minutes before the first interrupt.

### Create a run — from a research query

```json
{
  "query": "bakeries in kathmandu",
  "number_of_contacts": 2
}
```

### Create a run — from existing contacts

```json
{
  "contact_ids": ["CONTACT_ID_HERE"]
}
```

### Submit a decision

The `step` must match the `current_step` returned by the last status poll.
`_translate_decision` in `app/api/server.py` is the source of truth for
exactly what each step accepts — summarized below.

Interrupt steps you'll see, in order: `product_review` → `campaign_review` →
`email_review` → `schedule_review`. Each pause repeats per contact
group/real-campaign until every group has moved past it.

#### `product_review`

| `action` | `value` | Effect |
|---|---|---|
| `approve` | `{}` (optionally `start_at`, `start_delay_days`, `audience_group_concept_id`) | Approve the recommended product as-is. |
| `select` | `{"product_id": "..."}` (+ any `approve` fields, + optional `feedback`) | Approve a *different* product from `data.alternatives`. Strategy/campaign plan are regenerated for the newly selected product, not reused from the original recommendation. |
| `feedback` (alias: `edit`) | `{"feedback": "..."}` | Revise via the Planner using free-text feedback — re-matches the product from scratch and regenerates the plan. Pauses again at `product_review` for the same group. |
| `edit_strategy` | `{"value_proposition": "...", "next_steps": [...]}` (+ any `approve`/`select` fields) | Manually overwrite just these two plan fields — no Planner/LLM call. Composable with `product_id` in the same request. |
| `reject` (alias: `cancel`) | `{"feedback": "..."}` (optional) | **Cancels the whole automation** — ends the run, no campaign is generated for this or any remaining group. `status` becomes `CANCELLED`. |
| `reanalyze` | `{"notes": "..."}` (optional) | Redo research on this group's representative contact from scratch, then re-plan. |

```json
{
  "step": "product_review",
  "action": "select",
  "value": {"product_id": "capture_the_moment_documentation", "feedback": "prefer this one"}
}
```

#### `campaign_review`, `email_review`, `schedule_review`

Unchanged — `action: "approve"` (optionally `campaign_type_id` /
`scheduled_at` / `audience_group_concept_id`), `email_review`'s `"update"`
(with `subject`/`content`) or `"skip"`/`"reject"`. See `_translate_decision`
for exact field names per step.

### `product_review`'s poll response

`GET /automations/{id}` while paused at `product_review` returns, under
`data`: `recommended_product`, `alternatives` (other `product_options` the
UI can offer for `select`), `product_selection_required`, `strategy`,
`campaign_plan`, `campaign_plan_report`, `available_groups`, `progress`,
`group_members`.

## 4. Expected status/error behavior

- `POST /automations` and `POST .../decision` return immediately with
  `status: RUNNING` — the graph runs in a background thread; poll `GET` for
  the outcome.
- `GET` on an unknown `automation_id` → `404`.
- Missing both `contact_ids` and `query` on create → `400`.
- `POST .../decision` when the automation isn't `WAITING_FOR_USER` → `409`.
- `POST .../cancel` on an already-terminal automation (`COMPLETED` /
  `FAILED` / `CANCELLED`) → `409`. Cancel is best-effort — an in-flight node
  finishes before the cancel takes effect (see server.py docstring).
- `POST .../retry` when status isn't `FAILED` → `409`.
- Missing/invalid/expired Bearer token → `401`.

## 5. Postman collection

An importable collection covering all of the above (with a test script that
auto-captures `automation_id` from the create response into a collection
variable) is generated on request — ask for it again if you need a fresh
copy, since it isn't checked into the repo.
