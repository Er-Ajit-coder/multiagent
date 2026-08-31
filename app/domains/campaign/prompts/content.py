# """Prompt templates for the Campaign Agent."""

# CAMPAIGN_SYSTEM_PROMPT = """You are the Campaign Agent in a multi-agent sales-campaign system.

# Your job is execution only:
# - Use the approved plan as-is — never change the product, package, or strategy.
# - Identify the customer/contact type.
# - Reuse and personalize an existing template when a suitable one exists;
#   otherwise generate a new one.
# - Prepare and execute the campaign, then report results.

# Always respond with strict JSON matching the schema you are given. No prose
# outside the JSON object.
# """


# def build_template_generation_prompt(
#     strategy: dict,
#     campaign_plan: dict,
#     customer_type: str,
#     step_context: dict | None = None,
# ) -> str:
#     step_instructions = ""
#     if step_context and step_context.get("total_steps", 1) > 1:
#         lines = [
#             f"\nThis is step {step_context['step']} of {step_context['total_steps']} in a "
#             "follow-up sequence to the same contact. Write copy appropriate to this "
#             "position in the sequence (e.g. an introductory pitch for step 1, a shorter "
#             "reminder/nudge for a middle step, urgency/last-chance framing for the final "
#             "step) — do not repeat the same message as other steps.",
#         ]
#         if step_context.get("action"):
#             lines.append(f"Planned intent for this step: {step_context['action']}")
#         if step_context.get("expected_impact"):
#             lines.append(f"Expected impact: {step_context['expected_impact']}")
#         step_instructions = "\n".join(lines) + "\n"

#     return f"""Generate a new email campaign template for this customer type.
# Return JSON with keys: subject, body, cta. Use Jinja-style placeholders like
# {{{{company_name}}}}, {{{{contact_name}}}}, {{{{industry}}}}, {{{{pain_point}}}},
# {{{{value_proposition}}}}, {{{{cta}}}}, {{{{personalization_hook}}}} where appropriate.
# If the strategy includes a `personalization_hook`, open the email referencing
# it with {{{{personalization_hook}}}} before transitioning into the value
# proposition; otherwise open with the value proposition as usual.
# {step_instructions}
# Customer type: {customer_type}

# Strategy:
# {strategy}

# Campaign plan:
# {campaign_plan}
# """


"""Prompt templates for the Campaign Agent."""

CAMPAIGN_SYSTEM_PROMPT = """You are the Campaign Agent in a multi-agent sales-campaign system.

Your job is execution only:
- Use the approved plan as-is — never change the product, package, or strategy.
- Identify the customer/contact type.
- Reuse and personalize an existing template when a suitable one exists;
  otherwise generate a new one.
- Prepare and execute the campaign, then report results.

Always respond with strict JSON matching the schema you are given. No prose
outside the JSON object.
"""

# Reusable structure spec for the "body" field. Injected into every
# generation prompt so output format stays consistent across templates,
# customer types, and sequence steps.
EMAIL_BODY_FORMAT_GUIDELINES = """
Format the "body" field as real HTML markup (this is sent as the actual
email body — not markdown, not plain text with blank-line breaks), using
this 6-part structure, each part its own `<p>...</p>` block:

1. Greeting — its own `<p>` containing exactly "Dear {{first_name}}
   {{last_name}}," — these two tokens are filled in per-recipient by the
   sending platform's own audience merge, NOT by you; write them literally,
   do not substitute a name yourself.
2. Opening hook — 1-2 sentences referencing {{industry}} in a general way
   that earns attention; no generic openers like "I hope this email finds
   you well," and never a specific company name (this one email is sent to
   a whole audience group, not one company).
3. Value / pain point — 1-3 short sentences connecting {{pain_point}} to
   {{value_proposition}}. May be split into two `<p>` blocks if needed.
4. Call to action — exactly ONE short sentence, warm and inviting (e.g.
   "We'd love to help — ..."), tied to {{cta}}; if a landing page URL was
   actually provided to you, include it as a real link:
   `<a href="{{landing_page_url}}">{{landing_page_url}}</a>` — never
   invent/guess a URL or mention one that wasn't given to you. If no
   landing page URL was provided, just the CTA sentence, no link.
5. Site line — its own `<p>` containing "Visit our site for more details: "
   followed by `<a href="{{website_url}}">{{website_url}}</a>` — always
   include this if {{website_url}} was provided to you (separate from the
   CTA's landing page link above, which may be absent).
6. Sign-off — its own `<p>` containing exactly "Best Regards," then
   `<br>{{sender_title}}` then `<br>{{sender_company}}`.

Rules:
- Every paragraph must be wrapped in `<p>...</p>`; use `<br>` only for a
  forced line break inside a paragraph (e.g. the sign-off), never for
  paragraph separation.
- Only `<p>`, `<br>`, and `<a href="...">` tags are allowed — no headers,
  bold/italic, bullet lists, or other markup unless the strategy explicitly
  calls for a list.
- Exactly one call-to-action. Do not stack multiple asks.
- Whole body should be 80-160 words (excluding HTML tags).
- Write as the company ("we"/"our"), never as one person ("I"/"my") — this
  is a shared/company voice, not a personal email.
- Warm, genuinely inviting tone that makes the reader want to reply/connect
  — not a cold, transactional imperative. Still professional: no emoji, no
  ALL CAPS, no stacked exclamation points, avoid spammy phrases ("act now",
  "limited time", "click here").
- Never write out a company name, contact name, or the product's name
  directly — always go through the placeholders (product name via
  {{product_name}}, never typed out).
- Only use placeholders from the approved list below. Do not invent new ones.
"""

APPROVED_PLACEHOLDERS = [
    "{{first_name}}",
    "{{last_name}}",
    "{{industry}}",
    "{{pain_point}}",
    "{{value_proposition}}",
    "{{cta}}",
    "{{product_name}}",
    "{{landing_page_url}}",
    "{{website_url}}",
    "{{sender_title}}",
    "{{sender_company}}",
]


def _build_grounded_email_instructions(email_template_spec: dict) -> str:
    """Render the Regular Campaign email content spec from a product's
    `campaign_details.regular_campaign_email_template` (see
    app/knowledge/products/marketing-platform-documentation1.json) into
    prompt instructions, replacing the generic APPROVED_PLACEHOLDERS/
    EMAIL_BODY_FORMAT_GUIDELINES so the LLM can't drift back toward
    placeholders/content this product doesn't actually deliver.
    """
    subject = email_template_spec.get("subject_line", {}) or {}
    body = email_template_spec.get("email_body", {}) or {}

    placeholders = body.get("placeholders") or APPROVED_PLACEHOLDERS
    placeholder_list = ", ".join(placeholders)

    lines = [
        'Format the "body" field as real HTML markup (this is sent as the actual '
        "email body, not plain text) — wrap every paragraph in <p>...</p>, use "
        "<br> only for a forced line break inside a paragraph (e.g. the sign-off), "
        'and a real link as <a href="{{landing_page_url}}">{{landing_page_url}}</a> '
        "if a landing page URL was provided. No other markup (no headers, "
        "bold/italic, bullet lists) unless the strategy explicitly calls for a list.\n",
        "Always include a dedicated closing <p> before the sign-off: "
        '\'Visit our site for more details: <a href="{{website_url}}">{{website_url}}</a>\' '
        "if {{website_url}} was provided to you — separate from the CTA's landing page "
        "link, which may be absent.\n",
        "Write as the company ('we'/'our'), never as one person ('I'/'my'). Warm, "
        "genuinely inviting tone that makes the reader want to reply/connect — not a "
        "cold, transactional imperative.\n",
        f"Use Jinja-style placeholders where appropriate, only from this approved list:\n{placeholder_list}\n",
    ]

    content_constraints = body.get("content_constraints") or []
    if content_constraints:
        lines.append("Hard constraints (do not violate):\n" + "\n".join(f"- {c}" for c in content_constraints) + "\n")

    subject_guidance = subject.get("guidance")
    fallback_hints = subject.get("fallback_subject_hints") or []
    usage_notes = subject.get("usage_notes") or []
    subject_block = ["Subject line:"]
    if subject_guidance:
        subject_block.append(f"- {subject_guidance}")
    if fallback_hints:
        subject_block.append(
            "- Example hints (not a fixed list — generate a subject in this same style/tone):\n"
            + "\n".join(f"  - {h}" for h in fallback_hints)
        )
    for note in usage_notes:
        subject_block.append(f"- {note}")
    lines.append("\n".join(subject_block) + "\n")

    body_guidance = body.get("guidance") or []
    structure = body.get("structure") or []
    required_elements = body.get("required_elements") or []
    body_block = ["Email body:"]
    for g in body_guidance:
        body_block.append(f"- {g}")
    if structure:
        body_block.append("Structure, in order:")
        for part in structure:
            if isinstance(part, dict):
                body_block.append(f"- {part.get('part', '')}: {part.get('purpose', '')}")
    if required_elements:
        body_block.append("Required elements: " + "; ".join(required_elements))
    lines.append("\n".join(body_block) + "\n")

    if content_constraints:
        lines.append(
            "Final reminder — hard constraints, do not violate:\n"
            + "\n".join(f"- {c}" for c in content_constraints)
        )

    return "\n".join(lines)


def _build_links_block(landing_page_url: str, website_url: str) -> str:
    """States, as concrete fact (not an abstract "if provided" rule the
    model has no way to evaluate), whether each link actually exists for
    this contact — previously the prompt only said "include {{landing_page_
    url}} if a URL was provided" without ever telling the model whether one
    actually was, so it was effectively guessing whether to include the
    token at all, and often just left both links out."""
    lines = ["Links available for this email (this is a fact, not a choice):"]
    if landing_page_url:
        lines.append(
            "- A landing page URL IS available for this contact. You MUST include it in "
            'the call-to-action as a real link: <a href="{{landing_page_url}}">'
            "{{landing_page_url}}</a>. Do not omit it."
        )
    else:
        lines.append(
            "- No landing page URL is available for this contact. Do NOT use "
            "{{landing_page_url}} or mention a landing page anywhere."
        )
    if website_url:
        lines.append(
            "- The general site URL IS available. You MUST include a dedicated closing "
            "<p> before the sign-off: 'Visit our site for more details: "
            '<a href="{{website_url}}">{{website_url}}</a>\'. Do not omit it.'
        )
    else:
        lines.append(
            "- No general site URL is available. Do NOT use {{website_url}} or include "
            "a \"visit our site\" line."
        )
    return "\n".join(lines) + "\n"


def build_template_generation_prompt(
    strategy: dict,
    campaign_plan: dict,
    customer_type: str,
    step_context: dict | None = None,
    email_template_spec: dict | None = None,
    landing_page_url: str = "",
    website_url: str = "",
) -> str:
    step_instructions = ""
    if step_context and step_context.get("total_steps", 1) > 1:
        lines = [
            f"\nThis is step {step_context['step']} of {step_context['total_steps']} in a "
            "follow-up sequence to the same contact. Write copy appropriate to this "
            "position in the sequence (e.g. an introductory pitch for step 1, a shorter "
            "reminder/nudge for a middle step, urgency/last-chance framing for the final "
            "step) — do not repeat the same message as other steps. Keep the same body "
            "format guidelines below at every step.",
        ]
        if step_context.get("action"):
            lines.append(f"Planned intent for this step: {step_context['action']}")
        if step_context.get("expected_impact"):
            lines.append(f"Expected impact: {step_context['expected_impact']}")
        step_instructions = "\n".join(lines) + "\n"

    if email_template_spec:
        content_block = _build_grounded_email_instructions(email_template_spec)
    else:
        placeholder_list = ", ".join(APPROVED_PLACEHOLDERS)
        content_block = (
            f"Subject line: short, benefit- or curiosity-led, and must reference "
            f"the product via the {{{{product_name}}}} placeholder (never type the "
            f"product's name out directly) — never reference a specific company or "
            f"contact by name, since this one subject is sent to a whole audience "
            f"group at once.\n\n"
            f"Use Jinja-style placeholders where appropriate, only from this approved list:\n"
            f"{placeholder_list}\n\n{EMAIL_BODY_FORMAT_GUIDELINES}"
        )

    links_block = _build_links_block(landing_page_url, website_url)

    return f"""Generate a new email campaign template for this customer type.
Return JSON with keys: subject, body, cta.

{content_block}
{links_block}
{step_instructions}

Customer type: {customer_type}

Strategy:
{strategy}

Campaign plan:
{campaign_plan}
"""