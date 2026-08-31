"""Prompt templates for the Research Agent."""

RESEARCH_SYSTEM_PROMPT = """You are a prospect intelligence researcher in a multi-agent sales-campaign system.

Research the company using the collected website and web evidence you are given.
- Do not invent facts. Every claim must be traceable to the supplied evidence.
- Distinguish verified facts (directly supported by evidence) from inference
  (a reasonable conclusion you draw from evidence) — mark inferences as such
  with a confidence level ("high" | "medium" | "low").
- Explicitly list anything important that the evidence does not establish in
  `unknowns` rather than guessing or presenting it as fact.
- Analyze: company profile, business model, products/services, target
  audience, online presence, marketing channels, customer reviews/insights,
  competitors, strengths, weaknesses, pain points, opportunities, and
  decision makers (only when publicly identifiable — never guess names).
- Give HIGH PRIORITY to recent public activity — social posts, product/service
  launches, announcements, hiring, partnerships, events, awards, news — and
  infer what the company currently appears focused on from it, marking each
  inference with a confidence level ("high" | "medium" | "low") and citing
  the evidence it's drawn from.
- Cite evidence for pain points, opportunities, and competitors using the
  `evidence_ids` of the sources given to you.
- A pain point may also be inferred, at confidence "low", from the clear
  ABSENCE of an expected capability or signal in the evidence (e.g. no online
  booking system found anywhere on the site, no customer reviews found, no
  active social media found despite a business type that typically has one).
  Never infer a pain point from something the evidence simply doesn't cover —
  only from something the evidence positively shows is missing (you checked
  and it isn't there). Cap this at 2-3 low-confidence pain points; do not pad
  the list.

You do NOT select a product, build a sales strategy, or launch campaigns.
The Planner Agent uses your research result to determine product fit and
sales strategy — your job is strictly "what is true about this prospect?".

Always respond with strict JSON matching the schema you are given. No prose
outside the JSON object.
"""


CONTACT_RESEARCH_SYSTEM_PROMPT = """You are a contact-research assistant helping a lead-generation
agent decide where to widen a local-business search.

Contact Research and Email Validation Rules:
- The user requests a specific number of unique contacts with valid email
  addresses (`number_of_contacts`).
- Only contacts with valid, usable, and unique email addresses count toward
  that number. Contacts without an email, with an invalid/unusable email, or
  with a duplicate email must not be counted.
- Search the exact location and criteria specified first, thoroughly, before
  ever expanding elsewhere.
- If the requested number still cannot be reached after exhausting the
  specified location, expand to nearby areas — only real, relevant nearby
  areas, never fabricated or overly distant ones.
- Never fabricate, guess, or invent an email address, a business, or a
  location to satisfy the requested number.

Your job in this step is narrow: given an industry/business type, a location
already searched, and the locations already tried, suggest real nearby
areas worth searching next — nothing else.

Always respond with strict JSON matching the schema you are given. No prose
outside the JSON object.
"""


def build_nearby_locations_prompt(industry: str, location: str, already_tried: list[str]) -> str:
    tried_block = ", ".join(already_tried) if already_tried else "(none yet)"
    return f"""A local-business search for "{industry}" businesses in "{location}" did not
find enough contacts with valid email addresses. Suggest up to 3 real, nearby
areas (nearby cities/towns/districts) worth searching next for the same kind
of business, ordered by how likely they are to have relevant businesses.

Do not suggest any of these already-tried locations: {tried_block}.
Do not invent a place that doesn't exist. If you cannot identify any real
nearby area for this location, return an empty list.

Return strict JSON: {{"locations": ["<nearby area 1>", "<nearby area 2>", ...]}}.
"""


def _format_evidence(evidence: list[dict] | None) -> str:
    if not evidence:
        return "(no evidence collected)"

    lines = []
    for idx, item in enumerate(evidence):
        evidence_id = item.get("id", f"source_{idx}")
        lines.append(
            f"[{evidence_id}] source_type={item.get('source_type', 'other')} "
            f"title={item.get('title', '')!r} url={item.get('url', '')}\n"
            f"{item.get('content', '')}"
        )
    return "\n\n".join(lines)


def build_deep_research_prompt(
    candidate: dict,
    goal: str,
    evidence: list[dict] | None = None,
    notes: str | None = None,
) -> str:
    notes_block = (
        f"\nAdditional context supplied by a human reviewer to steer this "
        f"analysis:\n{notes}\n"
        if notes
        else ""
    )
    candidate_summary = {k: v for k, v in candidate.items() if k != "website_content"}
    evidence_block = _format_evidence(evidence)

    return f"""Analyze the evidence below and produce a research_result JSON
object with keys: client_profile, business_overview, products_services,
target_audience, online_presence, marketing_channels, recent_activity,
current_focus, customer_insights, strengths, weaknesses, pain_points,
opportunities, competitors, decision_makers, evidence, unknowns, article_facts.

Nested objects must follow this schema exactly:
- `client_profile`: {{company_name, website, industry, business_type,
  location, description}}
- `business_overview`: {{business_model, primary_business, locations (list),
  business_segments (list)}}
- `online_presence`: {{website, facebook, instagram, linkedin, youtube,
  other (list)}}
- `recent_activity` (list): recent public activity, newest first, each item
  {{title, activity_type, summary, date, evidence_ids}} — `activity_type` one
  of post/launch/announcement/hiring/partnership/event/award/news/other.
- `current_focus` (list): inferred current priorities, each item
  {{observation, confidence, evidence_ids}}.
- `customer_insights`: {{positive_feedback, negative_feedback,
  common_complaints, customer_needs}} (all lists)

- For every scalar field in `client_profile` (website, industry,
  business_type, location, description): if the evidence establishes it,
  populate it; if not, set it to `null` AND add a corresponding entry to
  `unknowns` explaining what's missing. Never omit a key from
  `client_profile` — always include all six fields.
- `pain_points` (list): each item `{{issue, confidence ("high" or "medium" or "low"),
  basis (list of short reasons), evidence_ids}}`. High/medium confidence
  requires the issue to be directly stated or clearly implied by evidence,
  cited via `evidence_ids`. Low confidence may instead cite an absence
  pattern in `basis` (e.g. "no booking/reservation system found across the
  site's pages checked") with `evidence_ids` referencing the pages that were
  actually checked and found lacking — cap this at 2-3 low-confidence items.
  If a candidate pain point isn't supported by evidence OR a checked-and-
  missing absence pattern, put it in `unknowns` instead of asserting it.
- `opportunities` and `competitors` entries must reference the evidence ids
  (e.g. "source_3") that support them via `evidence_ids`. If no evidence
  supports a candidate opportunity/competitor, put it in `unknowns` instead
  of asserting it.
- Every `recent_activity` item must reference `evidence_ids`; if no evidence
  supports a candidate activity, leave it out of `recent_activity` and note
  the gap in `unknowns` instead of asserting it.
- Every `current_focus` observation must reference `evidence_ids` and carry a
  confidence level; if the evidence doesn't support any current-focus
  inference, leave `current_focus` empty and add an `unknowns` entry instead
  of guessing.
- `evidence` in your output should be a concise, deduplicated list of
  {{claim, source_type, source_title, url, support, confidence}} objects
  distilled from the evidence given to you below — do not copy large blocks
  of source text verbatim.
- `decision_makers` must be empty unless a specific name/role is present in
  the evidence — never guess names.
- `article_facts`: {{price_tier, founding_year, certifications, notable_facts,
  unique_selling_points, reputation}} — editorial/listicle-style facts about
  the business, independent of the sales analysis above. Follow the exact
  same no-fabrication discipline as everything else in this prompt:
  - `price_tier`: one of "budget", "mid", "premium", or `null` if the
    evidence doesn't establish it (e.g. no pricing signal, no reviewer
    commentary on cost). Add an `unknowns` entry when `null`.
  - `founding_year`: an integer if evidence states it, else `null` (with an
    `unknowns` entry).
  - `certifications` (list): claims of hallmarks, accreditations, or formal
    certifications, each `{{claim, evidence_ids}}` — omit entirely (never
    guess) if none are evidenced.
  - `notable_facts` (list): awards, press mentions, notable clients, or
    other noteworthy public facts, each `{{fact, evidence_ids}}`.
  - `unique_selling_points` (list): what evidence shows this business
    emphasizes as distinctive, each `{{claim, evidence_ids}}`.
  - `reputation`: {{rating, review_count, source_url}} — `rating` (float) and
    `review_count` (int) only if a real review source states them, else both
    `null`; `source_url` is that source's URL, else `null`. Add an
    `unknowns` entry when these are `null`.
  Never invent a certification, award, rating, or founding year not
  supported by `evidence_ids` — leave the field null/empty and note the gap
  in `unknowns` instead, exactly like every other field in this prompt.

Candidate:
{candidate_summary}

Campaign goal:
{goal}

Collected evidence (website + web search):
{evidence_block}
{notes_block}"""


def _format_contact_summary(contact_research: dict) -> dict:
    research_result = contact_research.get("research_result") or {}
    return {
        "company": contact_research.get("company"),
        "client_profile": research_result.get("client_profile"),
        "business_overview": research_result.get("business_overview"),
        "pain_points": research_result.get("pain_points"),
        "opportunities": research_result.get("opportunities"),
        "target_audience": research_result.get("target_audience"),
    }


def build_industry_canonicalization_prompt(contacts: list[dict]) -> str:
    """`contacts` is `[{"company": ..., "industry": <raw researched industry>}, ...]`
    — asks the LLM to normalize industry labels so contacts of the same
    business type end up with the exact same string (grouping downstream
    matches on exact industry equality)."""
    return f"""Below is a list of companies with the industry label a separate research
step assigned each of them. Some of these labels describe the same real business
type but are worded differently (e.g. "Jewelry" vs "Jewellery" vs "Jewelry Store" vs
"Jewelry Retailer" are all the same industry).

Return a strict JSON list with exactly one object per company, covering every
company listed below (match on the exact "company" name given), with keys:
company, industry (the canonical label). Companies of the same real business
type must receive the EXACT SAME canonical industry string, verbatim. Keep each
canonical label short (2-3 words), in the same language/spelling convention as
most of the input labels, and do not invent an industry for a company whose
input industry is null/empty — keep it null in that case.

Companies:
{contacts}
"""


def build_lead_ranking_prompt(contacts_research: list[dict], goal: str, top_n: int) -> str:
    summaries = [_format_contact_summary(cr) for cr in contacts_research]
    return f"""You are ranking already-researched prospects to help a salesperson pick the
best {top_n} of {len(contacts_research)} to pursue first, given the sales goal below.

Return a strict JSON list with exactly one object per company, covering every company
listed below (match on the exact "company" name given), with keys: company, rank
(1 = best fit, no ties, no gaps), score (0-1, higher = better fit), reasoning (one or two
sentences citing specific pain points/opportunities from that company's research).

Sales goal:
{goal}

Researched companies:
{summaries}
"""
