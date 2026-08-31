"""Campaign Agent: prepares content for the approved plan.

Owns: customer-type detection, template lookup/reuse/generation,
personalization, and sequencing. Never changes the approved product,
package, or strategy. Does NOT dispatch/send/launch anything, and does NOT
create the real MCP campaign either — that happens per-group, with a human
confirmation pause showing the generated content, in
`app/graph/workflow.py`'s `campaign_confirm_node` (right after this node).
This agent only gets that confirmation loop ready: it generates every
contact's content, and makes one informational `initialize()` +
`list_audience_options()`/`list_campaigns()` MCP call so the confirmation
step doesn't need to (see `group_indices_by_audience`, reused by that node
to iterate the same per-group content this agent produced).
"""

from __future__ import annotations

import re
import threading

from app.graph.state import SalesState
from app.json_utils import safe_json_loads
from app.config import (
    ENABLE_CAMPAIGN_SEQUENCING,
    ENABLE_TEMPLATE_REUSE,
    call_llm,
    get_last_llm_warning,
    get_mcp_config,
    get_sender_details,
)
from app.knowledge.products import get_product
from app.domains.campaign.prompts.content import CAMPAIGN_SYSTEM_PROMPT, build_template_generation_prompt
from app.tools.campaign_tools import (
    CURRENT_PLACEHOLDER_SCHEMA_VERSION,
    compute_send_at,
    compute_sequence_offsets,
    create_campaign,
    find_template,
    launch_campaign,
    parse_campaign_start_at,
    personalize_template,
    save_template,
)
from app.tools.mcp_client import MCPClient

REQUIRED_TEMPLATE_KEYS = ("subject", "body", "cta")
DEFAULT_SEQUENCE_LENGTH = 3  # used when campaign_plan.next_steps is absent/empty

# Hard fallback product id — if Planner's product-matching/strategy step
# ever fails to resolve a real `strategy["product"]` (seen in practice: an
# LLM hiccup or a stale/ambiguous product-matching pass), campaign emails
# must never ship with a blank product name/sender identity. This app is
# built to sell exactly this product, so it's the one, deliberate hardcoded
# fallback rather than leaving {{product_name}}/{{sender_title}}/
# {{sender_company}} empty. Update this if the real product's file/id ever
# changes name.
_FALLBACK_PRODUCT_ID = "marketing_platform_documentation"

# Accumulates human-readable reasons whenever an LLM call in this module fell
# back to the offline heuristic path — reset at the top of `campaign_agent`
# and merged into `state["llm_warnings"]` on return. Mirrors the same
# pattern in `research_agent.py`/`planner_agent.py`.
#
# Thread-local (not a plain module-level list) — see the matching comment in
# app/agents/research_agent.py for why: concurrent graph threads in one
# `langgraph dev` process would otherwise race on a shared list.
_warnings_local = threading.local()


def _warnings() -> list[str]:
    if not hasattr(_warnings_local, "items"):
        _warnings_local.items = []
    return _warnings_local.items


def _note_llm_warning(context: str) -> None:
    reason = get_last_llm_warning()
    if reason:
        _warnings().append(f"{context}: {reason}")


def _note_schema_mismatch(context: str) -> None:
    _warnings().append(f"{context}: LLM response didn't match the expected format — used offline heuristic fallback")


def _derive_customer_type(client_profile: dict, strategy: dict) -> str:
    industry = (client_profile.get("industry") or "general").lower().replace(" ", "_")
    role = (strategy.get("target") or "decision_maker").lower()
    if "owner" in role:
        role_slug = "owner"
    elif "manager" in role:
        role_slug = "manager"
    else:
        role_slug = "decision_maker"
    return f"{industry}_business_{role_slug}"


def _slugify(text: str, max_len: int = 60) -> str:
    # Objectives can be long free-text strings from the LLM; cap the slug so
    # it can't produce a filesystem-hostile (or over-long) template filename.
    slug = "_".join(text.lower().split())
    return slug[:max_len].rstrip("_")


def _company_name(client_profile: dict) -> str:
    """The research `client_profile` keys the company under `company_name`.
    Fall back to `company` (older/back-compat shape) then empty string.
    """
    return client_profile.get("company_name") or client_profile.get("company") or ""


def _canonical_channel(raw: str | None) -> str:
    """Map a possibly free-text `strategy.channel` (e.g. the LLM returning
    "email and social media") to a stable, filesystem-safe channel token used
    for template storage/reuse and the send decision. Email is the only
    executable send path here, so any channel mentioning email canonicalizes
    to "email" (which also restores template reuse across near-duplicate
    phrasings); otherwise pick a single slugified token.
    """
    text = (raw or "email").lower()
    if "email" in text:
        return "email"
    if "sms" in text:
        return "sms"
    if "social" in text:
        return "social_media"
    token = re.split(r"[^a-z0-9]+", text.strip())[0] if text.strip() else "email"
    return token or "email"


def _resolve_product(strategy: dict) -> dict | None:
    """`get_product(strategy.get("product"))`, with a hardcoded fallback to
    `_FALLBACK_PRODUCT_ID` if that doesn't resolve — see its comment for why."""
    product = get_product(strategy.get("product"))
    if product is not None:
        return product
    _warnings().append(
        f"Product resolution: strategy['product']={strategy.get('product')!r} did not "
        f"match any known product — fell back to {_FALLBACK_PRODUCT_ID!r}"
    )
    return get_product(_FALLBACK_PRODUCT_ID)


def _normalize_url(url: str) -> str:
    if url and not url.startswith(("http://", "https://")):
        url = f"https://{url}"
    return url


def _match_industry_landing_page(
    product: dict | None, industry: str | None, campaign_query: str | None = None
) -> str:
    """The contact's industry-specific landing page (e.g. .../for-jewellers),
    matched against `product["industry_landing_pages"]` (a list of
    `{"industries": [synonyms...], "url": ...}` entries - see
    app/knowledge/products/marketing-platform-documentation.json). Matches
    either direction as a substring so close variants (e.g. researched
    industry "Jewellery Store" vs configured synonym "jewellery shop") still
    hit, case-insensitively.

    Tries the contact's own researched `industry` first, then falls back to
    the original `campaign_query` text (e.g. "jewelers around dhangadhi") if
    that didn't match - a per-contact industry classification can come back
    oddly specific (e.g. "New Shining Watch Center" researched as "Watches"
    rather than "Jewelry") even though the query that found it was clearly
    for one of our configured segments. Empty string if neither matches -
    never falls back to the general website (that's handled separately,
    always present, via {{website_url}})."""
    entries = (product or {}).get("industry_landing_pages") or []
    for text in (industry, campaign_query):
        text_lower = (text or "").strip().lower()
        if not text_lower:
            continue
        for entry in entries:
            synonyms = entry.get("industries") or []
            if any(s.lower() in text_lower or text_lower in s.lower() for s in synonyms):
                return _normalize_url(entry.get("url", ""))
    return ""


def _match_industry_email_variant(
    product: dict | None, industry: str | None, campaign_query: str | None = None
) -> dict | None:
    """The contact's industry-specific email content additions, matched
    against `product["campaign_details"]["industry_email_variants"]` (a
    list of `{"industries": [synonyms...], "email_body_additions": {...}}`
    entries) using the same case-insensitive, bidirectional substring
    matching as `_match_industry_landing_page`. None if no variant matches
    or none are configured for this product."""
    entries = ((product or {}).get("campaign_details") or {}).get("industry_email_variants") or []
    for text in (industry, campaign_query):
        text_lower = (text or "").strip().lower()
        if not text_lower:
            continue
        for entry in entries:
            synonyms = entry.get("industries") or []
            if any(s.lower() in text_lower or text_lower in s.lower() for s in synonyms):
                return entry
    return None


def _apply_industry_email_variant(
    email_template_spec: dict | None, variant: dict | None
) -> dict | None:
    """Extends `email_template_spec["email_body"]["guidance"/"required_elements"/
    "content_constraints"]` with the matched industry variant's additions,
    without mutating the loaded product JSON (shared across contacts in the
    same run). Returns `email_template_spec` unchanged if there's no variant
    or spec."""
    if not variant or not email_template_spec:
        return email_template_spec
    additions = variant.get("email_body_additions") or {}
    extra_guidance = additions.get("guidance") or []
    extra_required = additions.get("required_elements") or []
    extra_constraints = additions.get("content_constraints") or []
    if not extra_guidance and not extra_required and not extra_constraints:
        return email_template_spec
    merged = dict(email_template_spec)
    body = dict(merged.get("email_body") or {})
    body["guidance"] = [*(body.get("guidance") or []), *extra_guidance]
    body["required_elements"] = [*(body.get("required_elements") or []), *extra_required]
    body["content_constraints"] = [*(body.get("content_constraints") or []), *extra_constraints]
    merged["email_body"] = body
    return merged


def _resolve_website_url(product: dict | None) -> str:
    """The product's general site - always mentioned in its own line in the
    body (see `_heuristic_template`), separate from any industry-specific
    landing-page CTA link."""
    return _normalize_url((product or {}).get("website", ""))


def _short_phrase(text: str | None) -> str:
    """Trim a value destined for a short-phrase placeholder slot (e.g.
    {{pain_point}}, {{cta}}) to its first sentence and strip trailing
    punctuation. The Planner's LLM-generated strategy fields aren't
    guaranteed to be a bare phrase — this stops a full sentence (with its
    own trailing period) from colliding with the enclosing sentence frame's
    own punctuation (see `_heuristic_template`) and producing a doubled/
    broken sentence.
    """
    text = (text or "").strip()
    first_sentence = re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0]
    return first_sentence.rstrip(".!;: ").strip()


def _heuristic_template(
    strategy: dict,
    campaign_plan: dict,
    landing_page_url: str = "",
    website_url: str = "",
    email_template_spec: dict | None = None,
    product: dict | None = None,
) -> dict:
    """Offline fallback used when `_generate_template`'s LLM call fails or
    returns a malformed response.

    A "Regular Campaign" is one shared send to an entire audience group (see
    `campaign_confirm_node` in app/graph/workflow.py) — so this body must stay
    company/contact-agnostic; the recipient's own name is filled in by MCP's
    own audience-merge, not by us (`{{first_name}}`/`{{last_name}}` are left
    as literal tokens — never added to the `variables` dict this app
    substitutes). The subject draws from the product's `fallback_subject_hints`
    (`campaign_details.regular_campaign_email_template.subject_line` in the
    product JSON) when available, and always names the actual selected
    product via the `{{product_name}}` placeholder (substituted by us, so the
    name can't drift/be mis-typed) instead of a generic fixed sentence.

    `landing_page_url` (industry-specific, e.g. .../for-jewellers - see
    `_match_industry_landing_page`) only appears in the CTA when actually
    resolved for this contact's industry; `website_url` (the general site)
    is its own always-present closing line either way, so the recipient
    always has somewhere to click even when no industry page matched.
    """
    fallback_hints = ((email_template_spec or {}).get("subject_line") or {}).get(
        "fallback_subject_hints"
    ) or []
    if fallback_hints:
        seed = f"{strategy.get('primary_problem', '')}|{campaign_plan.get('objective', '')}"
        hint = fallback_hints[abs(hash(seed)) % len(fallback_hints)]
        subject = hint if "{{product_name}}" in hint else f"{hint} — {{{{product_name}}}}"
    else:
        subject = "A simpler way to grow your business with {{product_name}}"

    cta_sentence = (
        "We'd love to help — {{cta}}, and learn more at "
        '<a href="{{landing_page_url}}">{{landing_page_url}}</a>.'
        if landing_page_url
        else "We'd love to help — {{cta}}, whenever works for you."
    )
    site_line = (
        '<p>Visit our site for more details: <a href="{{website_url}}">{{website_url}}</a></p>'
        if website_url
        else ""
    )

    return {
        "subject": subject,
        # HTML, not plain text — this is what actually gets sent as the
        # campaign body (MCP's create_campaign, and the HTML part of the
        # SMTP fallback in send_email), so paragraph breaks/links render
        # correctly in the recipient's mail client instead of depending on
        # bare \n\n surviving whatever renders the message.
        "body": _heuristic_body(product, cta_sentence, site_line),
        "cta": strategy.get("cta", campaign_plan.get("cta", "Book a demo")),
    }


def _heuristic_body(product: dict | None, cta_sentence: str, site_line: str) -> str:
    """Product-specific offline body copy for `_heuristic_template`. Falls
    back to a neutral generic pitch for any product without a dedicated
    branch (e.g. an unresolved product, or a future third product), so a send
    never breaks."""
    product_id = (product or {}).get("product_id")

    if product_id == "marketing_platform_documentation":
        intro = (
            "<p>Running a business often means juggling contacts, campaigns, "
            "content, and customer conversations across too many disconnected "
            "tools.</p>"
            "<p>{{product_name}} brings all of that into one place — manage your "
            "contacts, run email and SMS campaigns, create content, and track "
            "performance, all from a single dashboard.</p>"
            "<p>For {{industry}}, this means less time piecing tools together and "
            f"more time actually reaching and following up with customers. {cta_sentence}</p>"
        )
    elif product_id == "capture_the_moment_documentation":
        intro = (
            "<p>Photos and videos from an event often end up scattered across "
            "phones, chats, and different people's cameras — making them hard to "
            "collect and even harder to find later.</p>"
            "<p>{{product_name}} brings everyone's photos, videos, and memories "
            "from an event into one shared, organized space, with timelines and "
            "highlight reels that make it easy to relive later.</p>"
            "<p>For {{industry}}, this means a lasting, easy-to-access record of "
            f"the event, without anyone having to manually track it down. {cta_sentence}</p>"
        )
    else:
        intro = (
            "<p>Managing business and customer follow-ups can take a lot of "
            "time, especially when you are trying to reach new customers while "
            "staying focused on your business.</p>"
            "<p>{{product_name}} helps businesses automate outreach, manage "
            "contacts, create marketing content, and keep customer communication "
            "organized — without adding more manual work.</p>"
            "<p>For {{industry}}, this can help you reach more potential "
            "customers, follow up with inquiries, and keep your business running "
            f"consistently. {cta_sentence}</p>"
        )

    return (
        "<p>Dear {{first_name}} {{last_name}},</p>"
        f"{intro}"
        f"{site_line}"
        "<p>If you'd like to see how it could work for your business, we'd be "
        "happy to give you a quick demonstration.</p>"
        "<p>Best Regards,<br>{{sender_title}}<br>{{sender_company}}</p>"
    )


def _generate_template(
    strategy: dict,
    campaign_plan: dict,
    customer_type: str,
    landing_page_url: str = "",
    website_url: str = "",
    step_context: dict | None = None,
    email_template_spec: dict | None = None,
    product: dict | None = None,
) -> dict:
    prompt = build_template_generation_prompt(
        strategy, campaign_plan, customer_type, step_context, email_template_spec,
        landing_page_url=landing_page_url, website_url=website_url,
    )
    raw = call_llm(CAMPAIGN_SYSTEM_PROMPT, prompt)
    _note_llm_warning("Email template generation")
    parsed = safe_json_loads(raw)
    if isinstance(parsed, dict) and all(key in parsed for key in REQUIRED_TEMPLATE_KEYS):
        return parsed
    if not get_last_llm_warning():
        _note_schema_mismatch("Email template generation")
    return _heuristic_template(strategy, campaign_plan, landing_page_url, website_url, email_template_spec, product)


def _build_sequence_steps(campaign_plan: dict) -> list[dict]:
    """Describe each touch in the email sequence as {step, action,
    expected_impact}, sourced from campaign_plan['next_steps'] (the
    Planner's human-facing recommendations) when present, else a synthesized
    default of DEFAULT_SEQUENCE_LENGTH generic steps. Doesn't assume a fixed
    length or extract dates from `next_steps` free text (display-only).
    """
    next_steps = campaign_plan.get("next_steps")
    if isinstance(next_steps, list) and next_steps:
        steps = []
        for i, entry in enumerate(next_steps, start=1):
            entry = entry if isinstance(entry, dict) else {}
            steps.append({
                "step": i,
                "action": entry.get("action"),
                "expected_impact": entry.get("expected_impact"),
            })
        return steps
    return [
        {"step": i, "action": None, "expected_impact": None}
        for i in range(1, DEFAULT_SEQUENCE_LENGTH + 1)
    ]


def _step_template_id(customer_type: str, campaign_goal: str, step: int) -> str:
    base = f"{customer_type}_{_slugify(campaign_goal)}_v1"
    return base if step == 1 else f"{customer_type}_{_slugify(campaign_goal)}_step{step}_v1"


def _resolve_template_for_step(
    strategy: dict,
    campaign_plan: dict,
    customer_type: str,
    channel: str,
    campaign_goal: str,
    step_info: dict,
    total_steps: int,
    landing_page_url: str = "",
    website_url: str = "",
    email_template_spec: dict | None = None,
    product: dict | None = None,
) -> tuple[dict, str]:
    step = step_info["step"]
    if ENABLE_TEMPLATE_REUSE:
        template = find_template(customer_type, channel, campaign_goal, step=step)
        if template is not None:
            return template, "existing"
    generated = _generate_template(
        strategy,
        campaign_plan,
        customer_type,
        landing_page_url=landing_page_url,
        website_url=website_url,
        step_context={**step_info, "total_steps": total_steps} if total_steps > 1 else None,
        email_template_spec=email_template_spec,
        product=product,
    )
    template = {
        **generated,
        "template_id": _step_template_id(customer_type, campaign_goal, step),
        "channel": channel,
        "customer_type": customer_type,
        "campaign_goal": campaign_goal,
        "step": step,
        "placeholder_schema_version": CURRENT_PLACEHOLDER_SCHEMA_VERSION,
    }
    save_template(template, channel)
    return template, "generated"


def _run_campaign_for_one(
    strategy: dict,
    campaign_plan: dict,
    client_profile: dict,
    email: str | None = None,
    phone: str | None = None,
    sender_details: dict | None = None,
    campaign_start_at: str | None = None,
    campaign_query: str | None = None,
) -> dict:
    sender_details = sender_details or {}
    start_base = parse_campaign_start_at(campaign_start_at)
    channel = _canonical_channel(strategy.get("channel"))
    campaign_goal = campaign_plan.get("objective", "campaign")
    customer_type = _derive_customer_type(client_profile, strategy)
    company = _company_name(client_profile)

    # Product/campaign-details lookup grounds email-template generation in
    # the matched product's documented campaign spec (see
    # app/knowledge/products/marketing-platform-documentation1.json's
    # `campaign_details.regular_campaign_email_template`) instead of the
    # generic hardcoded prompt rules. Absent for products with no
    # campaign_details (e.g. capture-the-moment) — falls back to generic.
    product = _resolve_product(strategy)
    campaign_details = (product or {}).get("campaign_details") or {}
    email_template_spec = campaign_details.get("regular_campaign_email_template") or None
    industry_variant = _match_industry_email_variant(product, client_profile.get("industry"), campaign_query)
    email_template_spec = _apply_industry_email_variant(email_template_spec, industry_variant)

    campaign = create_campaign(company or "campaign", channel)

    # Multi-step follow-up sequencing is opt-in (ENABLE_CAMPAIGN_SEQUENCING)
    # and email-only, since email is the only channel with a working send
    # path; non-email and sequencing-disabled runs both keep a single-entry
    # "sequence" wrapping one step (sms/social_media wrap the existing
    # not_applicable result).
    if channel == "email" and ENABLE_CAMPAIGN_SEQUENCING:
        step_infos = _build_sequence_steps(campaign_plan)
    else:
        step_infos = [{"step": 1, "action": None, "expected_impact": None}]
    total_steps = len(step_infos)
    offsets = compute_sequence_offsets(total_steps)

    contact_name = client_profile.get("contact_name") or company or "there"
    landing_page_url = _match_industry_landing_page(product, client_profile.get("industry"), campaign_query)
    website_url = _resolve_website_url(product)

    # Note: {{first_name}}/{{last_name}} are deliberately NOT in this dict —
    # a "Regular Campaign" (see `campaign_confirm_node`, app/graph/
    # workflow.py) sends one shared subject/body to a whole audience group
    # via MCP's real campaign API, so any company/contact name we bake in
    # here ends up on every recipient in the group, not just this one. Those
    # two tokens are left as literal placeholders for MCP's own per-recipient
    # audience-merge to fill in on send.
    variables = {
        "company_name": company,
        "contact_name": contact_name,
        "contact_first_name": (contact_name.split() or [contact_name])[0],
        # Industry-specific (e.g. .../for-jewellers) - only set when the
        # contact's researched industry actually matches one of the
        # product's configured pages; empty otherwise (no fallback link).
        "landing_page_url": landing_page_url,
        # The general site - always present in its own closing line
        # regardless of whether an industry-specific page matched.
        "website_url": website_url,
        "sender_name": sender_details.get("sender_name", ""),
        # Dynamic sign-off/subject identity, sourced from the Planner-
        # selected product (not hardcoded) — e.g. "Marketing Platform Team"
        # / "Freeschema", and the exact product name for the subject line.
        "product_name": (product or {}).get("name", ""),
        "sender_title": f"{product['name']} Team" if product else "",
        "sender_company": (product or {}).get("brand", ""),
        "industry": client_profile.get("industry", ""),
        "pain_point": _short_phrase(strategy.get("primary_problem", "")),
        "value_proposition": strategy.get("value_proposition", ""),
        "cta": _short_phrase(strategy.get("cta", campaign_plan.get("cta", ""))),
        "personalization_hook": strategy.get("personalization_hook") or "",
    }

    # Only email is a functional send channel today (see campaign_details.
    # campaign_types in the product knowledge — SMS/A-B/Drip are documented
    # as not_functional/planned); any other channel short-circuits without
    # ever calling the LLM or persisting a template, so no content gets
    # fabricated for a campaign type that doesn't actually exist yet.
    sequence: list[dict] = []
    for step_info, offset_days in zip(step_infos, offsets):
        step = step_info["step"]
        if channel != "email":
            sequence.append({
                "step": step,
                "send_at": None,
                "status": "not_applicable",
                "template_id": f"{customer_type}_{_slugify(campaign_goal)}_unsupported",
                "template_source": "unsupported_channel",
                "subject": None,
                "body": None,
                "cta": None,
            })
            continue

        template, template_source = _resolve_template_for_step(
            strategy, campaign_plan, customer_type, channel, campaign_goal, step_info, total_steps,
            landing_page_url=landing_page_url, website_url=website_url, email_template_spec=email_template_spec,
            product=product,
        )
        personalized = personalize_template(template, variables)
        send_at = compute_send_at(offset_days, now=start_base)

        # Dispatch itself is the Communication Agent's job (HOW/delivery, via
        # MCP or the SMTP fallback) — this agent only decides WHAT to send
        # and leaves it queued.
        status = "pending_dispatch" if email else "skipped_no_email"
        if status == "skipped_no_email":
            # Previously silent — a selected contact with no discoverable
            # email just never got dispatched, with nothing in the run
            # output explaining why fewer contacts got emailed than
            # requested. `score_lead` (app/tools/research_tools.py) now
            # weights contactability into selection to minimize how often
            # this fires, but it can still happen if too few contactable
            # candidates existed in the pool.
            _warnings().append(
                f"Campaign generation: {company or 'a selected contact'} has no discoverable "
                f"email — this contact's campaign was skipped, not sent"
            )

        sequence.append({
            "step": step,
            "send_at": send_at,
            "status": status,
            "template_id": template["template_id"],
            "template_source": template_source,
            "subject": personalized.get("subject"),
            "body": personalized.get("body"),
            "cta": personalized.get("cta", variables["cta"]),
        })

    launch_campaign(campaign["campaign_id"])

    first = sequence[0]
    return {
        "channel": channel,
        "sequence": sequence,
        "template_id": first["template_id"],
        "template_source": first["template_source"],
        "subject": first["subject"],
        "body": first["body"],
        "cta": first["cta"],
        "recipient_email": email,
        "recipient_phone": phone,
        "send_status": first["status"],
        "from_email": sender_details.get("sender_email"),
        "from_name": sender_details.get("sender_name"),
        "from_phone": sender_details.get("sender_phone"),
    }


def group_indices_by_audience(plans: list[dict]) -> list[list[int]]:
    """Group plan indices by `audience_group_concept_id` (stamped by
    `human_approval_node` — see `app/graph/workflow.py`), falling back to a
    per-index singleton key when it's `None` (un-synced/solo plans), so
    those never get merged into the same real MCP campaign. Order is
    first-seen, mirroring `contact_queue.get_contact_groups`.

    Public (no leading underscore) — also used by `app/graph/workflow.py`'s
    `campaign_confirm_node` to iterate the same groups this module's
    content-generation loop produced, one at a time, with a human pause
    before each group's real MCP campaign gets created.
    """
    groups: dict[str, list[int]] = {}
    order: list[str] = []
    for i, plan in enumerate(plans):
        key = plan.get("audience_group_concept_id") or f"__solo_{i}"
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(i)
    return [groups[key] for key in order]


def campaign_agent(state: SalesState) -> dict:
    """Generate campaign assets for every approved contact.

    Runs once, after the Planner/Approval loop has finished for *all*
    selected contacts (see `route_after_approval` in `app/graph/workflow.py`)
    — no human-in-the-loop pause is needed here, so unlike planning/approval
    this doesn't need its own graph-level loop; it just iterates
    `contact_plans` in-process.
    """
    _warnings().clear()
    # Sender identity is constant for the whole run (one operator, not
    # per-contact) — resolve once via app/knowledge/company/profile.json,
    # falling back to .env per-field (see app/config.py::get_sender_details).
    sender_details = get_sender_details()
    contact_plans = state.get("contact_plans") or []
    # Original search query (e.g. "jewelers around dhangadhi"), if this run
    # was lead-generation mode — used as a fallback landing-page-matching
    # signal when a contact's own researched industry comes back too
    # specific/off to match (see _match_industry_landing_page). Absent
    # (None) for specific-contacts mode; matching just uses industry then.
    campaign_query = (state.get("campaign_request") or {}).get("query")
    updated_plans = []
    for plan in contact_plans:
        campaign_assets = _run_campaign_for_one(
            plan.get("strategy") or {},
            plan.get("campaign_plan") or {},
            plan.get("client_profile") or {},
            plan.get("email"),
            plan.get("phone"),
            sender_details,
            plan.get("campaign_start_at"),
            campaign_query,
        )
        updated_plans.append({**plan, "campaign_assets": campaign_assets})

    # Real MCP campaigns aren't created here — that now happens per-group,
    # with a human confirmation pause, in `app/graph/workflow.py`'s
    # `campaign_confirm_node` (right after this node). This just does the
    # informational/validation initialize + list once, after every group's
    # approval is done and before that confirmation loop starts.
    mcp_config = get_mcp_config()
    mcp_audience_options = None
    mcp_campaigns_snapshot = None
    if mcp_config.get("server_url") and mcp_config.get("jwt"):
        mcp_client = MCPClient(mcp_config["server_url"], mcp_config["jwt"], mcp_config.get("timeout", 15))
        init_result = mcp_client.initialize()
        if init_result.get("ok"):
            options_result = mcp_client.list_audience_options()
            mcp_audience_options = options_result.get("result") if options_result.get("ok") else None
            campaigns_result = mcp_client.list_campaigns()
            mcp_campaigns_snapshot = campaigns_result.get("result") if campaigns_result.get("ok") else None

    return {
        "contact_plans": updated_plans,
        # Convenience/back-compat fields reflecting the last processed
        # contact — `contact_plans` is the authoritative multi-contact output.
        "campaign_assets": updated_plans[-1]["campaign_assets"] if updated_plans else None,
        "selected_templates": [
            step["template_id"]
            for p in updated_plans
            for step in (p.get("campaign_assets") or {}).get("sequence", [])
        ],
        "sender_details": sender_details,
        "mcp_audience_options": mcp_audience_options,
        "mcp_campaigns_snapshot": mcp_campaigns_snapshot,
        "current_campaign_group_index": 0,
        "llm_warnings": (state.get("llm_warnings") or []) + _warnings(),
    }
