"""Prompt templates for the Planner Agent."""

PLANNER_SYSTEM_PROMPT = """You are the Planner Agent in a multi-agent sales-campaign system.

Your job is to connect prospect research with company product knowledge:
- Match the prospect's problems to product features.
- Select a package.
- Create a client-specific value proposition.
- Create a sales strategy and campaign plan.

You do NOT perform new broad prospect research and you do NOT launch campaigns
— those belong to the Research Agent and Campaign Agent respectively.

Always respond with strict JSON matching the schema you are given. No prose
outside the JSON object.
"""


def _format_group_research(group: list[dict]) -> str:
    """Render every group member's research as a labeled block, so prompts
    reason over the whole group instead of a single representative."""
    blocks = []
    for member in group:
        blocks.append(
            f"--- {member.get('company', 'Unknown')} ---\n"
            f"Structured research:\n{member.get('research_result', {})}\n\n"
            f"Narrative report:\n{member.get('research_report', '')}"
        )
    return "\n\n".join(blocks)


def build_product_matching_prompt(group: list[dict], products: list[dict]) -> str:
    return f"""Compare the group's problems against each candidate product and
score the match (0-1). The group below is every contact this plan will be
applied to (same business category) — weigh pain points that recur across
multiple contacts more heavily than one contact's one-off issue. Also treat
each contact's `recent_activity` and `current_focus` (from their research) as
product-fit evidence alongside pain points and industry — a company visibly
expanding, hiring, or launching something related to a product's features may
be a strong fit even without an explicitly stated pain point. Return a
JSON list of objects with keys: product_id, match_score, reason (list of
strings).

Group research ({len(group)} contact(s)):
{_format_group_research(group)}

Candidate products:
{products}
"""


def build_strategy_prompt(
    group: list[dict],
    selected_product: dict,
    feedback: str | None = None,
) -> str:
    feedback_block = (
        f"""
Previous feedback to incorporate:
{feedback}

If this feedback describes a promotional offer/campaign package — whether as
JSON or as plain text with a title, a description, a list of included
deliverables, and labeled lines like "Campaign Period: N days", "Special
Offer: ...", "Primary Goal: ..." — incorporate it directly: use the primary
goal for `campaign_plan.objective`/`message_angle`, use the occasion/special
offer in `strategy.value_proposition`, and build `next_steps` as relative
day markers spread across the campaign period (e.g. "Day 1", "Day N/2",
"Day N-2 to N") that collectively work through the included deliverables
rather than repeating them all in one step. Also echo the offer back as a
top-level "offer" key in your JSON response — {{name, occasion, description,
campaign_period: {{duration_days}}, special_offer, primary_goal, includes}}
— or null if no offer was given.

Otherwise, if this feedback names a specific time-bound event or promotion
(e.g. a sale window with a start and end date but no offer package), do not
just mention it once — build `next_steps` around that actual timeline: one
step at/near the start, at least one mid-window check-in or engagement step,
and a final follow-up step shortly before the window closes, each naming the
concrete date or timeframe it happens in.

Otherwise, apply the feedback directly to the relevant field(s) it addresses.
"""
        if feedback
        else ""
    )
    return f"""Create a sales strategy and campaign plan for this prospect group
using the selected product. The group below is every contact this one plan
will apply to (same business category) — base the strategy on what's common
across them, not just the first contact. Return JSON with keys:
- strategy: {{target, primary_problem (a short phrase, e.g. "poor customer
  follow-up" — no trailing punctuation), value_proposition, channel, cta (a
  short imperative phrase, e.g. "schedule a demo" — no trailing
  punctuation), personalization_hook}}
- campaign_plan: {{objective, message_angle, cta, next_steps}}
- offer (optional): a promotional offer/campaign package parsed from
  feedback, or null — see below

`next_steps` is an ordered list of concrete follow-up actions to actually run this
product with this client for positive impact, customer growth, and increased
engagement — not generic filler. Each item: {{step (int, starting at 1), action
(a specific, doable task naming the actual product feature/package involved),
expected_impact (what this achieves for the client)}}. Cover onboarding/activation
first, then at least one ongoing engagement or growth-focused step. 3-5 steps total.

If the group's research includes `recent_activity` or `current_focus` signals,
ground `campaign_plan.message_angle` in the most relevant/recent one (e.g. a
launch, hire, expansion) instead of purely generic pain-point framing, and set
`strategy.personalization_hook` to a short, one-sentence opening line citing
that specific activity/observation. If no such signal exists, fall back to
pain-point-based framing for `message_angle` and set `personalization_hook` to
null — never invent one.
{feedback_block}
Group research ({len(group)} contact(s)):
{_format_group_research(group)}

Selected product:
{selected_product}
"""
