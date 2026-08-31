import pytest

from app.tools import contact_store


@pytest.fixture(autouse=True)
def _isolate_store(monkeypatch, tmp_path):
    monkeypatch.setattr(contact_store, "CONTACTS_DIR", tmp_path)


def _sample_contact():
    contact = {
        "company": "ABC Jewelry",
        "website": "https://abcjewelry.com",
        "email": "info@abcjewelry.com",
        "phone": "+977-1-4123456",
        "location": "Kathmandu",
        "social_links": {"facebook": "https://facebook.com/abcjewelry"},
        "key_people": [{"name": "Jane Doe", "title": "Owner", "linkedin": ""}],
        "lead_score": 0.78,
    }
    deep_research = {
        "client_profile": {"company_name": "ABC Jewelry", "location": "Kathmandu"},
        "online_presence": {"facebook": "https://facebook.com/abcjewelry"},
        "decision_makers": [{"name": "Jane Doe", "title": "Owner", "linkedin": None}],
    }
    evidence = [{"source_type": "official_website", "title": "Homepage", "url": "https://abcjewelry.com", "content": "..."}]
    campaign_request = {"query": "jewelry stores in Kathmandu", "goal": "Sell our marketing platform"}
    return contact, deep_research, evidence, campaign_request


def test_save_and_load_contact_round_trips_all_fields():
    contact, deep_research, evidence, campaign_request = _sample_contact()

    contact_store.save_contact(contact, deep_research, evidence, campaign_request)
    loaded = contact_store.load_contact("ABC Jewelry", "https://abcjewelry.com")

    assert loaded["company"] == "ABC Jewelry"
    assert loaded["email"] == "info@abcjewelry.com"
    assert loaded["phone"] == "+977-1-4123456"
    assert loaded["social_links"] == {"facebook": "https://facebook.com/abcjewelry"}
    assert loaded["key_people"] == [{"name": "Jane Doe", "title": "Owner", "linkedin": ""}]
    assert loaded["decision_makers"] == [{"name": "Jane Doe", "title": "Owner", "linkedin": None}]
    assert loaded["deep_research"] == deep_research
    assert loaded["evidence"] == evidence
    assert loaded["metadata"]["campaign_query"] == "jewelry stores in Kathmandu"
    assert loaded["metadata"]["mode"] == "lead_generation"


def test_load_contact_returns_none_when_missing():
    assert contact_store.load_contact("Nonexistent Co") is None


def test_save_contact_overwrites_rather_than_duplicates():
    contact, deep_research, evidence, campaign_request = _sample_contact()

    contact_store.save_contact(contact, deep_research, evidence, campaign_request)
    contact_store.save_contact(contact, deep_research, evidence, campaign_request)

    assert len(contact_store.list_contacts()) == 1


def test_list_contacts_returns_all_saved_records():
    contact, deep_research, evidence, campaign_request = _sample_contact()
    contact_store.save_contact(contact, deep_research, evidence, campaign_request)

    other = {**contact, "company": "XYZ Traders", "website": "https://xyztraders.com"}
    contact_store.save_contact(other, deep_research, evidence, campaign_request)

    companies = {record["company"] for record in contact_store.list_contacts()}
    assert companies == {"ABC Jewelry", "XYZ Traders"}


def test_save_contact_records_its_own_id():
    contact, deep_research, evidence, campaign_request = _sample_contact()
    path = contact_store.save_contact(contact, deep_research, evidence, campaign_request)

    loaded = contact_store.get_contact_by_id(loaded_id := path.stem.rsplit("__", 1)[0])
    assert loaded["contact_id"] == loaded_id
    assert path.stem.startswith(f"{loaded_id}__")
    assert loaded["company"] == "ABC Jewelry"


def test_save_contact_refreshes_filename_timestamp_without_duplicating():
    contact, deep_research, evidence, campaign_request = _sample_contact()

    first_path = contact_store.save_contact(contact, deep_research, evidence, campaign_request)
    second_path = contact_store.save_contact(contact, deep_research, evidence, campaign_request)

    assert not first_path.exists() or first_path == second_path
    assert second_path.exists()
    assert len(list(contact_store.CONTACTS_DIR.glob("*.json"))) == 1


def test_get_contact_by_id_returns_none_when_missing():
    assert contact_store.get_contact_by_id("does_not_exist__00000000") is None


def test_resave_without_email_preserves_previously_saved_email():
    contact, deep_research, evidence, campaign_request = _sample_contact()
    contact_store.save_contact(contact, deep_research, evidence, campaign_request)

    contact_without_email = {**contact, "email": None, "phone": None}
    contact_store.save_contact(contact_without_email, deep_research, evidence, campaign_request)

    loaded = contact_store.load_contact("ABC Jewelry", "https://abcjewelry.com")
    assert loaded["email"] == "info@abcjewelry.com"
    assert loaded["phone"] == "+977-1-4123456"


def test_resave_unions_key_people_instead_of_replacing():
    contact, deep_research, evidence, campaign_request = _sample_contact()
    contact_store.save_contact(contact, deep_research, evidence, campaign_request)

    second_contact = {
        **contact,
        "key_people": [{"name": "John Smith", "title": "CFO", "linkedin": ""}],
    }
    contact_store.save_contact(second_contact, deep_research, evidence, campaign_request)

    loaded = contact_store.load_contact("ABC Jewelry", "https://abcjewelry.com")
    names = {person["name"] for person in loaded["key_people"]}
    assert names == {"Jane Doe", "John Smith"}


def test_resave_unions_evidence_instead_of_replacing():
    contact, deep_research, evidence, campaign_request = _sample_contact()
    contact_store.save_contact(contact, deep_research, evidence, campaign_request)

    new_evidence = [
        {"source_type": "review", "title": "Reviews", "url": "https://reviews.example.com", "content": "..."}
    ]
    contact_store.save_contact(contact, deep_research, new_evidence, campaign_request)

    loaded = contact_store.load_contact("ABC Jewelry", "https://abcjewelry.com")
    urls = {e["url"] for e in loaded["evidence"]}
    assert urls == {"https://abcjewelry.com", "https://reviews.example.com"}
