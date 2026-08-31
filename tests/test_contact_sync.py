import pytest

from app.config import get_boomconsole_config
from app.tools import contact_store, contact_sync, db_sync
from app.tools.contact_formatter import format_contact_for_sync


@pytest.fixture(autouse=True)
def _isolate_store(monkeypatch, tmp_path):
    monkeypatch.setattr(contact_store, "CONTACTS_DIR", tmp_path)


def test_boomconsole_config_defaults_entity_and_user_id_to_client_id(monkeypatch):
    monkeypatch.setenv("CLIENT_ID", "12345")
    monkeypatch.setenv("CLIENT_SECRET", "secret")
    monkeypatch.delenv("BOOM_ENTITY_ID", raising=False)
    monkeypatch.delenv("BOOM_USER_ID", raising=False)

    config = get_boomconsole_config()

    assert config["entity_id"] == "12345"
    assert config["user_id"] == 12345
    assert config["access_id"] == 4
    assert config["session_information_id"] == 999


def test_boomconsole_config_treats_blank_env_vars_as_unset(monkeypatch):
    """A `.env` line like `BOOM_USER_ID=` sets the var to `""`, not "unset" —
    this must fall back the same as a fully absent var, not crash on
    `int("")` (regression: this exact shape broke a real langgraph dev run)."""
    monkeypatch.setenv("CLIENT_ID", "12345")
    monkeypatch.setenv("CLIENT_SECRET", "secret")
    monkeypatch.setenv("BOOM_ENTITY_ID", "")
    monkeypatch.setenv("BOOM_USER_ID", "")
    monkeypatch.setenv("BOOM_URL", "")
    monkeypatch.setenv("ACCESS_ID", "")
    monkeypatch.setenv("SESSION_INFORMATION_ID", "")

    config = get_boomconsole_config()

    assert config["entity_id"] == "12345"
    assert config["user_id"] == 12345
    assert config["url"] == "https://boomconsole.com"
    assert config["access_id"] == 4
    assert config["session_information_id"] == 999


def test_boomconsole_config_respects_explicit_overrides(monkeypatch):
    monkeypatch.setenv("CLIENT_ID", "12345")
    monkeypatch.setenv("CLIENT_SECRET", "secret")
    monkeypatch.setenv("BOOM_ENTITY_ID", "999")
    monkeypatch.setenv("BOOM_USER_ID", "42")

    config = get_boomconsole_config()

    assert config["entity_id"] == "999"
    assert config["user_id"] == 42


def _sample_record():
    return {
        "contact_id": "abc_jewelry__327c3fda",
        "company": "ABC Jewelry",
        "website": "https://abcjewelry.com",
        "email": "info@abcjewelry.com",
        "phone": "+977-1-4123456",
        "location": "Kathmandu",
        "social_links": {"facebook": "https://facebook.com/abcjewelry"},
        "key_people": [{"name": "Jane Doe", "title": "Owner", "linkedin": ""}],
        "decision_makers": [{"name": "Jane Doe", "title": "Owner", "linkedin": None}],
        "lead_score": 0.78,
        "deep_research": {"client_profile": {"industry": "Jewelry retail"}},
        "metadata": {"mode": "lead_generation"},
    }


def test_format_contact_for_sync_produces_expected_shape():
    formatted = format_contact_for_sync(_sample_record())

    assert formatted["contact_id"] == "abc_jewelry__327c3fda"
    assert formatted["name"] == "ABC Jewelry"
    assert formatted["type"] == "contact"
    assert formatted["emails"] == ["info@abcjewelry.com"]
    assert formatted["phone"] == ["+977-1-4123456"]
    assert formatted["addresses"] == ["Kathmandu"]
    assert formatted["social_links"] == [{"name": "facebook", "url": "https://facebook.com/abcjewelry"}]
    assert formatted["industry"] == "Jewelry retail"
    assert formatted["campaign_mode"] == "lead_generation"
    assert formatted["lead_score"] == 0.78


def test_format_contact_for_sync_handles_missing_optional_fields():
    record = {"contact_id": "bare__00000000", "company": "Bare Co"}
    formatted = format_contact_for_sync(record)

    assert formatted["emails"] == []
    assert formatted["phone"] == []
    assert formatted["addresses"] == []
    assert formatted["social_links"] == []
    assert formatted["industry"] is None


def test_sync_contact_to_db_skips_gracefully_when_unconfigured(monkeypatch):
    monkeypatch.setenv("CLIENT_ID", "")
    monkeypatch.setenv("CLIENT_SECRET", "")
    monkeypatch.setenv("BOOM_ENTITY_ID", "")

    result = db_sync.sync_contact_to_db(format_contact_for_sync(_sample_record()))

    assert result["ok"] is False
    assert "error" in result


def test_sync_researched_contact_persists_sync_ready_json_and_status(monkeypatch):
    monkeypatch.setattr(
        contact_sync, "sync_contact_to_db", lambda formatted, entity_id=None: {"ok": True, "concept_id": 42}
    )

    contact, deep_research, evidence, campaign_request = (
        {
            "company": "ABC Jewelry",
            "website": "https://abcjewelry.com",
            "email": "info@abcjewelry.com",
            "phone": "+977-1-4123456",
            "location": "Kathmandu",
            "social_links": {"facebook": "https://facebook.com/abcjewelry"},
            "key_people": [],
            "lead_score": 0.78,
        },
        {"client_profile": {"industry": "Jewelry retail"}, "decision_makers": []},
        [],
        {"query": "jewelry stores", "goal": "Sell our marketing platform"},
    )
    contact_store.save_contact(contact, deep_research, evidence, campaign_request)
    record = contact_store.load_contact("ABC Jewelry", "https://abcjewelry.com")

    result = contact_sync.sync_researched_contact(record)

    assert result == {"ok": True, "concept_id": 42}
    sync_ready_path = contact_store.CONTACTS_DIR / "sync_ready" / f"{record['contact_id']}.json"
    assert sync_ready_path.exists()

    updated = contact_store.get_contact_by_id(record["contact_id"])
    assert updated["metadata"]["db_sync"]["concept_id"] == 42
    assert "synced_at" in updated["metadata"]["db_sync"]


def test_sync_researched_contact_never_raises_on_sync_failure(monkeypatch):
    def _boom(formatted, entity_id=None):
        raise RuntimeError("network down")

    monkeypatch.setattr(contact_sync, "sync_contact_to_db", _boom)

    result = contact_sync.sync_researched_contact(_sample_record())

    assert result["ok"] is False
    assert "network down" in result["error"]
