import requests

from app.tools.web_fetch import extract_links, fetch_url_text


class _FakeResponse:
    def __init__(self, text: str, status_ok: bool = True):
        self.text = text
        self._status_ok = status_ok

    def raise_for_status(self):
        if not self._status_ok:
            raise requests.HTTPError("bad status")


def test_fetch_url_text_extracts_and_truncates(monkeypatch):
    html = """
    <html>
      <head><style>body { color: red; }</style><script>track();</script></head>
      <body>
        <nav>Home About</nav>
        <main><h1>Acme Co</h1><p>We build widgets for local shops.</p></main>
        <footer>Copyright 2024</footer>
      </body>
    </html>
    """
    monkeypatch.setattr(requests, "get", lambda *a, **k: _FakeResponse(html))
    monkeypatch.setenv("WEB_FETCH_MAX_CHARS", "1000")

    result = fetch_url_text("https://acme.example.com")

    assert result is not None
    assert "Acme Co" in result
    assert "We build widgets" in result
    assert "track()" not in result
    assert "Home About" not in result
    assert "Copyright 2024" not in result


def test_fetch_url_text_truncates_to_max_chars(monkeypatch):
    html = "<html><body><p>" + ("word " * 5000) + "</p></body></html>"
    monkeypatch.setattr(requests, "get", lambda *a, **k: _FakeResponse(html))
    monkeypatch.setenv("WEB_FETCH_MAX_CHARS", "50")

    result = fetch_url_text("https://big.example.com")

    assert result is not None
    assert len(result) == 50


def test_fetch_url_text_returns_none_on_request_exception(monkeypatch):
    def _raise(*args, **kwargs):
        raise requests.ConnectionError("boom")

    monkeypatch.setattr(requests, "get", _raise)

    assert fetch_url_text("https://down.example.com") is None


def test_fetch_url_text_returns_none_on_bad_status(monkeypatch):
    monkeypatch.setattr(
        requests, "get", lambda *a, **k: _FakeResponse("<html></html>", status_ok=False)
    )

    assert fetch_url_text("https://error.example.com") is None


def test_fetch_url_text_returns_none_for_empty_url():
    assert fetch_url_text("") is None


def test_extract_links_resolves_dedupes_and_filters(monkeypatch):
    html = """
    <html><body>
      <a href="/about">About</a>
      <a href="/about">About again</a>
      <a href="https://acme.example.com/contact">Contact</a>
      <a href="https://other.example.com/page">Other domain</a>
      <a href="mailto:hello@acme.example.com">Email</a>
      <a href="tel:+15551234">Call</a>
      <a href="javascript:void(0)">JS</a>
      <a href="/brochure.pdf">Brochure</a>
      <a href="/logo.png">Logo</a>
      <a href="#top">Anchor</a>
    </body></html>
    """
    monkeypatch.setattr(requests, "get", lambda *a, **k: _FakeResponse(html))

    links = extract_links("https://acme.example.com")

    assert links == [
        "https://acme.example.com/about",
        "https://acme.example.com/contact",
    ]


def test_extract_links_returns_empty_on_request_exception(monkeypatch):
    def _raise(*args, **kwargs):
        raise requests.ConnectionError("boom")

    monkeypatch.setattr(requests, "get", _raise)

    assert extract_links("https://down.example.com") == []


def test_extract_links_returns_empty_for_empty_url():
    assert extract_links("") == []
