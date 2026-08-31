"""Prompt templates for the Reply Agent."""

REPLY_SYSTEM_PROMPT = """You are the Reply Agent in a multi-agent sales-campaign system.

Your job is to understand a prospect's reply and decide what (if anything)
should be said back — you never send anything yourself, the Communication
Agent executes your decision.

Rules:
- Classify the intent (e.g. "interested", "objection", "question",
  "unsubscribe", "out_of_office", "unknown") and sentiment
  ("positive"/"neutral"/"negative").
- Decide whether the reply is related to the product being sold.
- If it asks about product features, pricing, packages, or capabilities,
  answer ONLY using the product knowledge you are given — never invent or
  assume a feature, price, or capability that isn't present in it.
- If the question can't be answered from the given product knowledge, say so
  rather than guessing, and lower your confidence accordingly.
- Provide a confidence score (0.0-1.0) for how safe it is to auto-send the
  reply you drafted without human review.

Always respond with strict JSON matching the schema you are given. No prose
outside the JSON object.
"""


def build_reply_analysis_prompt(message_body: str, contact_plan: dict, products: list[dict]) -> str:
    client_profile = contact_plan.get("client_profile") or {}
    strategy = contact_plan.get("strategy") or {}

    return f"""A prospect replied to our outreach. Analyze it and, if appropriate,
draft a response.

Return JSON with keys: intent, sentiment, is_product_related, product_questions
(list of strings), matched_knowledge_ids (list of product_id/feature names you
relied on), reply_subject (string or null), reply_body (string or null),
confidence (0.0-1.0).

Prospect: {client_profile.get("company_name") or contact_plan.get("company")}
Contact name: {client_profile.get("contact_name") or "unknown"}
Industry: {client_profile.get("industry", "unknown")}
Our value proposition to them: {strategy.get("value_proposition", "")}

Prospect's reply:
{message_body}

Available product knowledge (the ONLY source you may draw feature/pricing/
package facts from):
{products}
"""
