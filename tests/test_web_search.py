import requests

from app.tools import web_search
from app.tools.web_search import extract_emails_and_phones, search_web


class _FakeResponse:
    def __init__(self, text: str, status_ok: bool = True):
        self.text = text
        self._status_ok = status_ok

    def raise_for_status(self):
        if not self._status_ok:
            raise requests.HTTPError("bad status")


_DDG_HTML = """
<html><body>
  <div class="result">
    <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Facme.example.com%2F">
      Acme Co — Official Site
    </a>
    <div class="result__snippet">Contact us at hello@acme.example.com or (555) 123-4567.</div>
  </div>
  <div class="result">
    <a class="result__a" href="https://reviews.example.com/acme">Acme Reviews</a>
    <div class="result__snippet">Great service, highly recommend.</div>
  </div>
</body></html>
"""


def test_search_web_duckduckgo_parses_and_decodes(monkeypatch):
    monkeypatch.setenv("SEARCH_PROVIDER", "duckduckgo")
    monkeypatch.setattr(requests, "get", lambda *a, **k: _FakeResponse(_DDG_HTML))

    results = search_web("Acme Co reviews", max_results=5)

    assert len(results) == 2
    assert results[0]["url"] == "https://acme.example.com/"
    assert "hello@acme.example.com" in results[0]["snippet"]
    assert results[1]["title"] == "Acme Reviews"


def test_search_web_respects_max_results(monkeypatch):
    monkeypatch.setenv("SEARCH_PROVIDER", "duckduckgo")
    monkeypatch.setattr(requests, "get", lambda *a, **k: _FakeResponse(_DDG_HTML))

    results = search_web("Acme Co reviews", max_results=1)

    assert len(results) == 1


def test_search_web_fails_gracefully_on_request_exception(monkeypatch):
    monkeypatch.setenv("SEARCH_PROVIDER", "duckduckgo")

    def _raise(*args, **kwargs):
        raise requests.ConnectionError("boom")

    monkeypatch.setattr(requests, "get", _raise)

    assert search_web("anything", max_results=5) == []


def test_search_web_stub_provider_is_deterministic(monkeypatch):
    monkeypatch.setenv("SEARCH_PROVIDER", "stub")

    results = search_web("Hotel Himalaya reviews", max_results=3)

    assert len(results) == 3
    assert all("Hotel Himalaya reviews" in r["title"] for r in results)


def test_search_web_returns_empty_for_empty_query():
    assert search_web("", max_results=5) == []


class _FakeAnnotation:
    def __init__(self, title, url, start_index, end_index):
        self.type = "url_citation"
        self.title = title
        self.url = url
        self.start_index = start_index
        self.end_index = end_index


class _FakeContent:
    def __init__(self, text, annotations):
        self.text = text
        self.annotations = annotations


class _FakeMessage:
    def __init__(self, content):
        self.type = "message"
        self.content = content


class _FakeResponses:
    def __init__(self, output=None, by_query=None):
        self._output = output or []
        self._by_query = by_query or {}
        self.calls: list[str] = []

    def create(self, **kwargs):
        from types import SimpleNamespace

        query = kwargs.get("input", "")
        self.calls.append(query)
        output = self._by_query.get(query, self._output if not self._by_query else [])
        return SimpleNamespace(output=output)


class _FakeOpenAIClient:
    def __init__(self, output=None, by_query=None, **kwargs):
        self.responses = _FakeResponses(output=output, by_query=by_query)


def test_search_web_openai_parses_url_citations(monkeypatch):
    monkeypatch.setenv("SEARCH_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    text = "Acme Co is a great jewelry store. Sita Jewellery is another option."
    annotations = [
        _FakeAnnotation("Acme Co", "https://acme.example.com/?utm_source=openai", 0, 27),
        _FakeAnnotation("Sita Jewellery", "https://sita.example.com/", 29, 68),
    ]
    output = [_FakeMessage([_FakeContent(text, annotations)])]

    import openai

    monkeypatch.setattr(openai, "OpenAI", lambda **kwargs: _FakeOpenAIClient(output))

    results = search_web("jewelry stores", max_results=5)

    assert len(results) == 2
    assert results[0] == {
        "title": "Acme Co",
        "url": "https://acme.example.com/",
        "snippet": text[0:27].strip(),
    }
    assert results[1]["url"] == "https://sita.example.com/"


def test_search_web_openai_falls_back_to_duckduckgo_when_empty(monkeypatch):
    monkeypatch.setenv("SEARCH_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    import openai

    monkeypatch.setattr(openai, "OpenAI", lambda **kwargs: _FakeOpenAIClient([]))
    monkeypatch.setattr(requests, "get", lambda *a, **k: _FakeResponse(_DDG_HTML))

    results = search_web("Acme Co reviews", max_results=5)

    assert len(results) == 2
    assert results[0]["url"] == "https://acme.example.com/"


def test_search_web_openai_missing_key_returns_empty(monkeypatch):
    monkeypatch.setenv("SEARCH_PROVIDER", "openai")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(requests, "get", lambda *a, **k: _FakeResponse("<html></html>"))

    assert web_search._search_openai("anything", max_results=5) == []


def _annotation_output(items):
    """Build a `_FakeResponses`-style output list from (title, url, text) tuples."""
    annotations = [
        _FakeAnnotation(title, url, 0, len(text)) for title, url, text in items
    ]
    text = " ".join(t for _, _, t in items) or "no results"
    return [_FakeMessage([_FakeContent(text, annotations)])]


def test_search_web_fanout_merges_results_across_sub_queries(monkeypatch):
    monkeypatch.setenv("SEARCH_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    query = "jewelry stores in Austin"
    by_query = {
        query: _annotation_output(
            [
                ("Acme Jewelry", "https://acme.example.com/", "Acme Jewelry is great."),
                ("Beta Gems", "https://beta.example.com/", "Beta Gems is nice."),
            ]
        ),
        f"{query} directory": _annotation_output(
            [("Gamma Rings", "https://gamma.example.com/", "Gamma Rings directory listing.")]
        ),
    }

    import openai

    monkeypatch.setattr(openai, "OpenAI", lambda **kwargs: _FakeOpenAIClient(by_query=by_query))

    results = search_web(query, max_results=10, fanout=True)

    urls = {r["url"] for r in results}
    assert urls == {
        "https://acme.example.com/",
        "https://beta.example.com/",
        "https://gamma.example.com/",
    }


def test_search_web_fanout_dedupes_urls_across_sub_queries(monkeypatch):
    monkeypatch.setenv("SEARCH_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    query = "jewelry stores in Austin"
    shared = ("Acme Jewelry", "https://acme.example.com/", "Acme Jewelry is great.")
    by_query = {
        query: _annotation_output([shared]),
        f"{query} directory": _annotation_output([shared]),
    }

    import openai

    monkeypatch.setattr(openai, "OpenAI", lambda **kwargs: _FakeOpenAIClient(by_query=by_query))

    results = search_web(query, max_results=10, fanout=True)

    assert len(results) == 1
    assert results[0]["url"] == "https://acme.example.com/"


def test_search_web_fanout_stops_once_max_results_reached(monkeypatch):
    monkeypatch.setenv("SEARCH_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    query = "jewelry stores in Austin"
    output = _annotation_output(
        [
            ("Acme Jewelry", "https://acme.example.com/", "Acme Jewelry is great."),
            ("Beta Gems", "https://beta.example.com/", "Beta Gems is nice."),
        ]
    )
    fake_client = _FakeOpenAIClient(output=output)

    import openai

    monkeypatch.setattr(openai, "OpenAI", lambda **kwargs: fake_client)

    results = search_web(query, max_results=2, fanout=True)

    assert len(results) == 2
    assert len(fake_client.responses.calls) == 1


def test_search_web_fanout_respects_sub_query_cap(monkeypatch):
    monkeypatch.setenv("SEARCH_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    fake_client = _FakeOpenAIClient(output=_annotation_output([]))

    import openai

    monkeypatch.setattr(openai, "OpenAI", lambda **kwargs: fake_client)

    results = search_web("jewelry stores in Austin", max_results=50, fanout=True)

    assert results == []
    assert len(fake_client.responses.calls) == web_search.OPENAI_FANOUT_MAX_QUERIES


def test_search_web_fanout_false_by_default_makes_single_call(monkeypatch):
    monkeypatch.setenv("SEARCH_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    fake_client = _FakeOpenAIClient(
        output=_annotation_output(
            [("Acme Jewelry", "https://acme.example.com/", "Acme Jewelry is great.")]
        )
    )

    import openai

    monkeypatch.setattr(openai, "OpenAI", lambda **kwargs: fake_client)

    results = search_web("jewelry stores in Austin", max_results=5)

    assert len(results) == 1
    assert len(fake_client.responses.calls) == 1


def test_search_web_duckduckgo_ignores_fanout_flag(monkeypatch):
    monkeypatch.setenv("SEARCH_PROVIDER", "duckduckgo")
    calls = []

    def _get(*args, **kwargs):
        calls.append(1)
        return _FakeResponse(_DDG_HTML)

    monkeypatch.setattr(requests, "get", _get)

    results = search_web("Acme Co reviews", max_results=5, fanout=True)

    assert len(results) == 2
    assert len(calls) == 1


def test_search_web_stub_ignores_fanout_flag(monkeypatch):
    monkeypatch.setenv("SEARCH_PROVIDER", "stub")

    results = search_web("Hotel Himalaya reviews", max_results=3, fanout=True)

    assert len(results) == 3
    assert all("Hotel Himalaya reviews" in r["title"] for r in results)


def test_resolve_provider_defaults_to_openai_when_key_present(monkeypatch):
    monkeypatch.delenv("SEARCH_PROVIDER", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    assert web_search._resolve_provider() == "openai"


def test_resolve_provider_defaults_to_duckduckgo_without_key(monkeypatch):
    monkeypatch.delenv("SEARCH_PROVIDER", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    assert web_search._resolve_provider() == "duckduckgo"


def test_extract_emails_and_phones():
    text = "Reach us at info@example.com or call +1 555-987-6543 for details."
    emails, phones = extract_emails_and_phones(text)

    assert emails == ["info@example.com"]
    assert phones
