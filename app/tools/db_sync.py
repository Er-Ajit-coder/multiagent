"""Syncs one formatted contact into BoomConsole (a concept-graph DB reached
via the `ccs` SDK, PyPI package `mftsccs`) under a configured target entity
("clientid") — mirrors the pattern used for Google Maps places in the
Medium_extractor project's `database_sync.py`: one `the_entity` concept per
contact, with name/type/website/emails/phones/location/social-links attached
as connected child concepts, linked to the parent entity via
`the_entity_s_crm_contact`.

Vocabulary tokens below are copied from that project's `naming.py` (not
invented) so both projects write the same concept/connection shape into
BoomConsole. Field resolution that reference does via an external
FreeSchema canonicalization microservice (phone/address dedup) is
intentionally *not* replicated here — contacts sync as plain local concepts
instead, which keeps this module dependency-free beyond `mftsccs` itself.

The `ccs` SDK is async-only; the rest of this codebase is fully synchronous
(see `mcp_client.py`'s docstring for why *that* client stayed sync instead of
bridging into asyncio) — here there's no sync alternative, so
`sync_contact_to_db` bridges into the async path via `asyncio.run()` at the
single call site, and is itself synchronous like every other tool in
`app/tools/`.

Never raises: a missing/unconfigured SDK, missing credentials, or any
BoomConsole/network failure all resolve to `{"ok": False, "error": ...}`
instead of aborting the graph run.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import zlib

from app.config import get_boomconsole_config

logger = logging.getLogger(__name__)

# TESTING SAFEGUARD: every contact synced to BoomConsole gets one of these
# static test inboxes instead of its real researched email, so a real MCP
# campaign built from a synced group's audience can never reach an actual
# client while testing. See the commented-out real-email line in
# `_sync_contact_async` below — swap back to it (and remove these constants)
# once contacts should carry their real emails again (e.g. once emails are
# linked from CRM contacts instead of research).
TEST_EMAILS = ["ajit@boomconsole.com", "tulsiacharya@boomconsole.com", "mfajit2@gmail.com"]


def _pick_test_email(contact_id: str | None) -> str:
    """Deterministically spread synced contacts across `TEST_EMAILS` (e.g.
    two scraped test contacts land on two different test inboxes) instead of
    piling every contact onto the same one, while still being stable for a
    given `contact_id` across re-syncs. Uses `zlib.crc32` rather than the
    builtin `hash()`, which is salted per-process (`PYTHONHASHSEED`) and
    would pick a different email for the same contact_id on every run."""
    if not contact_id:
        return TEST_EMAILS[0]
    return TEST_EMAILS[zlib.crc32(contact_id.encode("utf-8")) % len(TEST_EMAILS)]

try:
    import ccs

    BOOM_SDK_AVAILABLE = True
except ImportError as exc:  # pragma: no cover - exercised when mftsccs isn't installed
    BOOM_SDK_AVAILABLE = False
    BOOM_SDK_IMPORT_ERROR = exc

try:
    # `langgraph dev`'s blockbuster instrumentation flags the ccs SDK's
    # synchronous local-ID persistence (plain open()/json.dump() calls deep in
    # ccs.data.local_id.LocalId) as blocking, since it runs inside the event
    # loop asyncio.run() starts below. blockbuster is dev-only tooling, not a
    # hard dependency, so fall back to no-op if it isn't installed.
    from blockbuster.blockbuster import blockbuster_skip
except ImportError:  # pragma: no cover - blockbuster is dev-only tooling
    blockbuster_skip = None

try:
    # Not part of `ccs`'s public `__init__` exports, but this is the only way
    # to tell a genuinely-synced concept from one that silently stayed local
    # (see `_sync_contact_async` docstring note below) — `commitTransaction()`
    # does not raise or otherwise signal an auth/network failure.
    from ccs.data.local_sync_data import LocalSyncData as _LocalSyncData
except ImportError:  # pragma: no cover - depends on installed mftsccs internals
    _LocalSyncData = None

# Concept/connection-type tokens, copied verbatim from Medium_extractor's
# `src/web_scraper/naming.py` (the subset this module uses).
THE_ENTITY = "the_entity"
THE_NAME = "the_name"
THE_ENTITY_NAME = "the_entity_name"
THE_FIRST_NAME = "the_first_name"
THE_ENTITY_FIRST_NAME = "the_entity_first_name"
THE_LAST_NAME = "the_last_name"
THE_ENTITY_LAST_NAME = "the_entity_last_name"
THE_TYPE = "the_type"
THE_ENTITY_TYPE = "the_entity_type"
THE_WEB_ADDRESS = "the_web_address"
THE_ENTITY_S_WEB_ADDRESS = "the_entity_s_web_address"
THE_EMAIL_ADDRESS = "the_email_address"
THE_ENTITY_S_EMAIL_ADDRESS = "the_entity_s_email_address"
THE_PHONE_NUMBER = "the_phone_number"
THE_ENTITY_S_PHONE_NUMBER = "the_entity_s_phone_number"
THE_ENTITY_S_EMAIL = "the_entity_s_email"
THE_EMAIL = "the_email"
THE_ENTITY_S_PHONE = "the_entity_s_phone"
THE_PHONE = "the_phone"
THE_NUMBER = "the_number"
THE_LOCATION = "the_location"
THE_ENTITY_LOCATION = "the_entity_location"
THE_LINK = "the_link"
THE_ENTITY_S_LINK = "the_entity_s_link"
THE_URL = "the_url"
THE_LINK_URL = "the_link_url"
THE_LINK_TYPE = "the_link_type"
THE_TAG = "the_tag"
THE_ENTITY_S_TAG = "the_entity_s_tag"
THE_LEAD_SCORE = "the_lead_score"
THE_ENTITY_LEAD_SCORE = "the_entity_lead_score"
THE_ENTITY_S_CRM_CONTACT = "the_entity_s_crm_contact"

# Group tokens — locally invented (not part of the reference vocabulary),
# following the same `the_x` / `the_entity_s_y` convention as the contact
# tokens above. A group is created under the client's own entity exactly
# like a CRM contact (`the_entity_s_group` mirrors `the_entity_s_crm_contact`).
THE_GROUP = "the_group"
THE_ENTITY_S_GROUP = "the_entity_s_group"
THE_DESCRIPTION = "the_description"
THE_GROUP_DESCRIPTION = "the_group_description"
THE_GROUP_NAME = "the_group_name"
THE_GROUP_OWNER = "the_group_owner"
THE_GROUP_S_MEMBER = "the_group_s_member"
THE_STATUS = "the_status"
THE_GROUP_STATUS = "the_group_status"

_initialized = False
# Guards the check-then-set below — `sync_contact_to_db`/`sync_group_to_db`
# are sync functions each bridging into their own `asyncio.run()` event
# loop, dispatched onto their own OS thread by LangGraph's sync-node
# executor. Without this lock, two concurrent graph threads (e.g. multiple
# LangGraph Studio tabs started at once) could both see `_initialized`
# False and both call `ccs.init()` concurrently.
_init_lock = threading.Lock()


async def _ensure_initialized(config: dict) -> None:
    global _initialized
    if _initialized:
        return
    with _init_lock:
        if _initialized:  # another thread finished init while we waited for the lock
            return
        print(f"[DB SYNC] connecting to BoomConsole at {config['url']}...")
        ccs_config = ccs.CCSConfig(
            clientId=str(config["client_id"]),
            clientSecret=str(config["client_secret"]),
        )
        await ccs.init(
            url=config["url"],
            nodeUrl=config["node_url"],
            applicationName="multiagent-product-orchestrator",
            config=ccs_config,
        )
        _initialized = True


async def _make_concept(tx, config: dict, type_token: str, value: str, composition: bool = True):
    return await tx.MakeTheInstanceConceptLocal(
        type_token,
        value,
        composition,
        userId=config["user_id"],
        accessId=config["access_id"],
        sessionInformationId=config["session_information_id"],
    )


def _capitalize_words(text: str) -> str:
    """Capitalize just the first letter of each word, leaving the rest of
    each word as-is if it doesn't already start with a capital (e.g.
    "mcdonald jewelers" -> "Mcdonald Jewelers", "McDonald" stays "McDonald")."""
    return " ".join(w[:1].upper() + w[1:] if w and not w[0].isupper() else w for w in text.split())


def _split_person_name(full_name: str) -> tuple[str, str]:
    """"Jane Doe Smith" -> ("Jane", "Doe Smith") - first word is the first
    name, everything else joins into the last name. A single-word name
    (e.g. "Cher") has no last name."""
    parts = full_name.split()
    if not parts:
        return "", ""
    return parts[0], " ".join(parts[1:])


def _derive_tag_from_query(query: str) -> str:
    """Best-effort tag from a lead-generation query when no researched
    industry is available, e.g. "jewellery stores in kathmandu" ->
    "jewellery_stores" - drops a trailing "in <location>" clause, if any."""
    text = re.split(r"\bin\b", query.strip().lower(), maxsplit=1)[0].strip()
    return "_".join(text.split())


async def _sync_link(tx, config: dict, contact_entity, name: str, url: str) -> None:
    link = await _make_concept(tx, config, THE_LINK, "")
    await tx.CreateConnection(contact_entity, link, THE_ENTITY_S_LINK)
    url_concept = await _make_concept(tx, config, THE_URL, url, composition=False)
    await tx.CreateConnection(link, url_concept, THE_LINK_URL)
    type_concept = await _make_concept(tx, config, THE_TYPE, name, composition=False)
    await tx.CreateConnection(link, type_concept, THE_LINK_TYPE)

async def _sync_email_indirect(tx, config: dict, contact_entity, email: str) -> None:
    email_node = await _make_concept(tx, config, THE_EMAIL, "")
    await tx.CreateConnection(contact_entity, email_node, THE_ENTITY_S_EMAIL)
    value_concept = await _make_concept(tx, config, THE_EMAIL, email, composition=False)
    await tx.CreateConnection(email_node, value_concept, THE_EMAIL_ADDRESS)

async def _sync_phone_indirect(tx, config: dict, contact_entity, phone: str) -> None:
    phone_node = await _make_concept(tx, config, THE_PHONE, "")
    await tx.CreateConnection(contact_entity, phone_node, THE_ENTITY_S_PHONE)
    value_concept = await _make_concept(tx, config, THE_NUMBER, phone, composition=False)
    await tx.CreateConnection(phone_node, value_concept, THE_PHONE_NUMBER)

async def _sync_contact_async(formatted: dict, entity_id: str, config: dict) -> dict:
    company = formatted.get("name") or entity_id
    await _ensure_initialized(config)

    tx = ccs.LocalTransaction()
    await tx.initialize()
    print(f"[DB SYNC] {company}: transaction opened")

    contact_entity = await _make_concept(tx, config, THE_ENTITY, "")
    print(f"[DB SYNC] {company}: entity concept created")

    if formatted.get("name"):
        name_concept = await _make_concept(tx, config, THE_NAME, formatted["name"])
        await tx.CreateConnection(contact_entity, name_concept, THE_ENTITY_NAME)

        # Same `formatted["name"]` value, split into first/last - lets the
        # CRM-side campaign platform's audience merge fill in
        # "Dear {{first_name}} {{last_name}}," per recipient (see
        # app/agents/campaign_agent.py). Additive alongside `the_name`
        # above, never replacing it.
        #
        # Deliberately not using formatted["key_people"] here: those names
        # are scraped from the company's team page independently of the
        # stored email (see research_tools.py::extract_team_members /
        # _discover_contact_details), so there's no verified link between a
        # given key_people entry and whoever actually reads mail at that
        # address - attaching one would risk confidently greeting a real
        # named person who has nothing to do with the inbox.
        first_name, last_name = _split_person_name(formatted["name"])
        first_name, last_name = _capitalize_words(first_name), _capitalize_words(last_name)
        first_name_concept = await _make_concept(tx, config, THE_FIRST_NAME, first_name)
        await tx.CreateConnection(contact_entity, first_name_concept, THE_ENTITY_FIRST_NAME)
        last_name_concept = await _make_concept(tx, config, THE_LAST_NAME, last_name)
        await tx.CreateConnection(contact_entity, last_name_concept, THE_ENTITY_LAST_NAME)
        print(f"[DB SYNC] {company}: attached first/last name ({first_name!r}, {last_name!r})")

    # Hardcoded rather than `formatted.get("type")` - every contact synced here
    # comes out of the Research Agent's pipeline, so "research" is the only
    # value this ever takes today.
    type_concept = await _make_concept(tx, config, THE_TYPE, "research")
    await tx.CreateConnection(contact_entity, type_concept, THE_ENTITY_TYPE)

    if formatted.get("website"):
        website_concept = await _make_concept(tx, config, THE_WEB_ADDRESS, formatted["website"], composition=False)
        await tx.CreateConnection(contact_entity, website_concept, THE_ENTITY_S_WEB_ADDRESS)
    print(f"[DB SYNC] {company}: name/type/website attached")

    # TESTING SAFEGUARD (see TEST_EMAILS above), currently disabled — real
    # syncing is active below. Re-comment the real-email line and uncomment
    # this one to go back to routing every synced contact to a static test
    # inbox instead of its real researched email.
    # emails = [_pick_test_email(formatted.get("contact_id"))]
    emails = formatted.get("emails") or []  # <- real email(s)
    for email in emails:
        email_concept = await _make_concept(tx, config, THE_EMAIL_ADDRESS, email, composition=False)
        await tx.CreateConnection(contact_entity, email_concept, THE_ENTITY_S_EMAIL_ADDRESS)
        await _sync_email_indirect(tx, config, contact_entity, email)

    phones = formatted.get("phone") or []
    for phone in phones:
        phone_concept = await _make_concept(tx, config, THE_PHONE_NUMBER, phone)
        await tx.CreateConnection(contact_entity, phone_concept, THE_ENTITY_S_PHONE_NUMBER)
        await _sync_phone_indirect(tx, config, contact_entity, phone)

    addresses = formatted.get("addresses") or []
    for address in addresses:
        location_concept = await _make_concept(tx, config, THE_LOCATION, address)
        await tx.CreateConnection(contact_entity, location_concept, THE_ENTITY_LOCATION)
    print(
        f"[DB SYNC] {company}: attached {len(emails)} email(s), "
        f"{len(phones)} phone(s), {len(addresses)} address(es)"
    )

    social_links = formatted.get("social_links") or []
    for link in social_links:
        await _sync_link(tx, config, contact_entity, link.get("name", ""), link.get("url", ""))
    if social_links:
        print(f"[DB SYNC] {company}: attached {len(social_links)} social link(s)")

    # Single tag: the industry, lowercased (e.g. "Jewelry" -> "jewelry") - not
    # a grab-bag of source/campaign_mode/lead_score like before. Falls back to
    # a tag derived from the lead-generation query when no industry was
    # researched (e.g. specific_contacts mode never sets one).
    industry = formatted.get("industry")
    tag_value = str(industry).strip().lower() if industry else ""
    if not tag_value and formatted.get("campaign_query"):
        tag_value = _derive_tag_from_query(formatted["campaign_query"])
    if tag_value:
        tag_concept = await _make_concept(tx, config, THE_TAG, tag_value)
        await tx.CreateConnection(contact_entity, tag_concept, THE_ENTITY_S_TAG)
        print(f"[DB SYNC] {company}: attached tag {tag_value!r}")

    if formatted.get("lead_score") is not None:
        lead_score_concept = await _make_concept(
            tx, config, THE_LEAD_SCORE, str(formatted["lead_score"]), composition=False
        )
        await tx.CreateConnection(contact_entity, lead_score_concept, THE_ENTITY_LEAD_SCORE)
        print(f"[DB SYNC] {company}: attached lead score {formatted['lead_score']}")

    parent_entity = await ccs.GetTheConcept(int(entity_id))
    if parent_entity and getattr(parent_entity, "id", 0) != 0:
        await tx.CreateConnection(parent_entity, contact_entity, THE_ENTITY_S_CRM_CONTACT)
        print(f"[DB SYNC] {company}: linked to parent entity {entity_id}")
    else:
        logger.warning("BoomConsole parent entity %r not found - contact synced without CRM link", entity_id)

    ghost_id = getattr(contact_entity, "id", None)
    print(f"[DB SYNC] {company}: committing transaction...")
    await tx.commitTransaction()

    # `commitTransaction()` does not raise on an auth/network failure — the
    # SDK's `_callSyncApi` swallows `TokenRefreshError`/connection errors and
    # returns the original *unsynced* local concepts instead (see
    # `ccs.data.local_sync_data.LocalSyncData._callSyncApi`), so a call that
    # completes without an exception can still mean nothing was written. The
    # one reliable signal is whether the concept's local ghost id got mapped
    # to a real server-assigned id in `LocalSyncData.ghostIdMap`.
    real_id = _LocalSyncData.ghostIdMap.get(ghost_id) if _LocalSyncData else ghost_id
    if real_id is None:
        return {
            "ok": False,
            "error": (
                "BoomConsole did not confirm the write - commit completed without "
                "raising, but no server id was assigned (likely invalid "
                "CLIENT_ID/CLIENT_SECRET or a network failure during sync)"
            ),
            "entity_id": entity_id,
        }

    return {"ok": True, "concept_id": real_id, "entity_id": entity_id}


async def _sync_group_async(formatted: dict, member_concept_ids: list[str], config: dict) -> dict:
    group_name = formatted.get("name") or formatted.get("label") or "group"
    await _ensure_initialized(config)

    tx = ccs.LocalTransaction()
    await tx.initialize()
    print(f"[GROUP SYNC] {group_name}: transaction opened")

    group_entity = await _make_concept(tx, config, THE_GROUP, "")
    print(f"[GROUP SYNC] {group_name}: group concept created")

    if formatted.get("name"):
        name_concept = await _make_concept(tx, config, THE_NAME, formatted["name"])
        await tx.CreateConnection(group_entity, name_concept, THE_GROUP_NAME)

    if formatted.get("description"):
        description_concept = await _make_concept(tx, config, THE_DESCRIPTION, formatted["description"])
        await tx.CreateConnection(group_entity, description_concept, THE_GROUP_DESCRIPTION)

    status_concept = await _make_concept(tx, config, THE_STATUS, "public")
    await tx.CreateConnection(group_entity, status_concept, THE_GROUP_STATUS)
    print(f"[GROUP SYNC] {group_name}: name/description/status attached")

    entity_id = config["entity_id"]
    owner_entity = await ccs.GetTheConcept(int(entity_id))
    if owner_entity and getattr(owner_entity, "id", 0) != 0:
        await tx.CreateConnection(group_entity, owner_entity, THE_GROUP_OWNER)
        # Primary "this group lives under this entity" link — same forward
        # relationship as `THE_ENTITY_S_CRM_CONTACT` for a contact.
        await tx.CreateConnection(owner_entity, group_entity, THE_ENTITY_S_GROUP)
        print(f"[GROUP SYNC] {group_name}: linked to owner entity {entity_id}")
    else:
        logger.warning(
            "BoomConsole owner entity %r not found - group synced without owner/entity link", entity_id
        )

    linked_members = 0
    for member_id in member_concept_ids:
        member_entity = await ccs.GetTheConcept(int(member_id))
        if member_entity and getattr(member_entity, "id", 0) != 0:
            await tx.CreateConnection(group_entity, member_entity, THE_GROUP_S_MEMBER)
            linked_members += 1
        else:
            logger.warning("BoomConsole member concept %r not found - skipped for group %r", member_id, group_name)
    print(f"[GROUP SYNC] {group_name}: linked {linked_members} of {len(member_concept_ids)} member(s)")

    ghost_id = getattr(group_entity, "id", None)
    print(f"[GROUP SYNC] {group_name}: committing transaction...")
    await tx.commitTransaction()

    # See `_sync_contact_async`'s matching comment: `commitTransaction()`
    # does not raise on an auth/network failure, so the ghost->real id
    # mapping is the only reliable signal the write actually landed.
    real_id = _LocalSyncData.ghostIdMap.get(ghost_id) if _LocalSyncData else ghost_id
    if real_id is None:
        return {
            "ok": False,
            "error": (
                "BoomConsole did not confirm the group write - commit completed without "
                "raising, but no server id was assigned (likely invalid "
                "CLIENT_ID/CLIENT_SECRET or a network failure during sync)"
            ),
            "entity_id": entity_id,
        }

    return {
        "ok": True,
        "concept_id": real_id,
        "entity_id": entity_id,
        "member_concept_ids": member_concept_ids,
    }


def sync_group_to_db(formatted: dict, member_concept_ids: list[str]) -> dict:
    """Push one formatted contact-group into BoomConsole under the
    configured entity, linking it to `member_concept_ids` (the already-
    synced contact concept ids for this group's members). Returns
    `{"ok": False, "error": ...}` without raising if BoomConsole isn't
    configured/installed or the sync fails."""
    config = get_boomconsole_config()
    group_name = formatted.get("name") or formatted.get("label") or "group"

    if not BOOM_SDK_AVAILABLE:
        return {"ok": False, "error": "mftsccs (ccs SDK) is not installed - group sync skipped"}
    if not config.get("client_id") or not config.get("client_secret"):
        return {"ok": False, "error": "CLIENT_ID/CLIENT_SECRET not configured - group sync skipped"}
    if not config.get("entity_id"):
        return {"ok": False, "error": "CLIENT_ID/BOOM_ENTITY_ID not configured - group sync skipped"}
    if not member_concept_ids:
        return {"ok": False, "error": "no synced member concept ids - group sync skipped"}

    print(f"[GROUP SYNC] {group_name}: starting sync -> entity {config['entity_id']}")

    skip_token = blockbuster_skip.set(True) if blockbuster_skip is not None else None
    try:
        return asyncio.run(_sync_group_async(formatted, member_concept_ids, config))
    except Exception as exc:  # noqa: BLE001 - SDK/network errors must not abort the graph run
        logger.warning("BoomConsole group sync failed for %r: %s", group_name, exc)
        return {"ok": False, "error": str(exc)}
    finally:
        if skip_token is not None:
            blockbuster_skip.reset(skip_token)


def sync_contact_to_db(formatted: dict, entity_id: str | None = None) -> dict:
    """Push one formatted contact into BoomConsole under `entity_id` (falls
    back to `BOOM_ENTITY_ID`, then `CLIENT_ID`). Returns
    `{"ok": False, "error": ...}` without raising if BoomConsole isn't
    configured/installed or the sync fails."""
    config = get_boomconsole_config()
    resolved_entity_id = entity_id or config.get("entity_id")

    if not BOOM_SDK_AVAILABLE:
        return {"ok": False, "error": "mftsccs (ccs SDK) is not installed - DB sync skipped"}
    if not config.get("client_id") or not config.get("client_secret"):
        return {"ok": False, "error": "CLIENT_ID/CLIENT_SECRET not configured - DB sync skipped"}
    if not resolved_entity_id:
        return {"ok": False, "error": "CLIENT_ID/BOOM_ENTITY_ID not configured - DB sync skipped"}

    company = formatted.get("name") or resolved_entity_id
    print(f"[DB SYNC] {company}: starting sync -> entity {resolved_entity_id}")

    skip_token = blockbuster_skip.set(True) if blockbuster_skip is not None else None
    try:
        return asyncio.run(_sync_contact_async(formatted, resolved_entity_id, config))
    except Exception as exc:  # noqa: BLE001 - SDK/network errors must not abort the graph run
        logger.warning("BoomConsole sync failed for %r: %s", formatted.get("name"), exc)
        return {"ok": False, "error": str(exc)}
    finally:
        if skip_token is not None:
            blockbuster_skip.reset(skip_token)
