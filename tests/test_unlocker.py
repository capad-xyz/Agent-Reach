# -*- coding: utf-8 -*-
"""Unit tests for the escalating open-source unlocker (no network)."""

import pytest

from agent_reach import unlocker
from agent_reach.unlocker import FetchResult, UnlockerError, fetch, html_to_text, looks_blocked


# ── looks_blocked ────────────────────────────────────────────────────────────

def test_looks_blocked_ok_content():
    assert looks_blocked(200, "x" * 1000) is None


def test_looks_blocked_http_error():
    assert looks_blocked(403, "whatever") == "http-403"
    assert looks_blocked(503, "") == "http-503"


def test_looks_blocked_no_response():
    assert looks_blocked(None, "x") == "no-response"


def test_looks_blocked_challenge_phrase():
    assert looks_blocked(200, "<html><body>Just a moment...</body></html>") == "challenge"
    assert looks_blocked(200, "Please enable JavaScript and cookies to continue") == "challenge"


def test_looks_blocked_jina_upstream_error_wrapper():
    # Jina returns HTTP 200 with an error notice when the upstream blocks it;
    # that wrapper is not real content and must be treated as blocked.
    body = "Title: g2.com\nWarning: Target URL returned error 403: Forbidden\n"
    assert looks_blocked(200, body) == "challenge"


def test_looks_blocked_ignores_vendor_sensor_name():
    # Legit pages embed bot-sensor scripts (Zillow ships PerimeterX). Vendor names
    # must NOT be treated as a block — only block-page phrases are.
    body = "window.px = {}; // perimeterx sensor\n" + "real content " * 100
    assert looks_blocked(200, body) is None


# ── html_to_text ─────────────────────────────────────────────────────────────

def test_html_to_text_strips_markup_and_keeps_text():
    html = (
        "<html><head><style>.x{}</style></head><body>"
        "<article><h1>Heading</h1><p>" + ("distinctiveword " * 60) + "</p></article>"
        "<script>evil()</script></body></html>"
    )
    out = html_to_text(html, "https://example.com/a")
    assert isinstance(out, str) and out.strip()
    assert "distinctiveword" in out
    assert "<script" not in out and "evil()" not in out


# ── fetch ladder (backends mocked) ───────────────────────────────────────────

@pytest.fixture
def stub_extract(monkeypatch):
    """Make html_to_text deterministic: return the body verbatim."""
    monkeypatch.setattr(unlocker, "html_to_text", lambda body, url=None: body)


def _set(monkeypatch, *, curl=None, jina=None, stealth=None):
    if curl is not None:
        monkeypatch.setattr(unlocker, "_fetch_curl_cffi", lambda url, timeout=30: curl)
    if jina is not None:
        monkeypatch.setattr(unlocker, "_fetch_jina", lambda url, timeout=40: jina)
    if stealth is not None:
        monkeypatch.setattr(unlocker, "_fetch_stealth", lambda url, timeout=60: stealth)


def test_fetch_clean_curl_win(monkeypatch, stub_extract):
    _set(monkeypatch, curl=(200, "C" * 800))
    r = fetch("https://site.test")
    assert isinstance(r, FetchResult)
    assert r.backend == "curl_cffi"
    assert r.status == 200
    assert len(r.text) == 800


def test_fetch_escalates_on_http_error(monkeypatch, stub_extract):
    _set(monkeypatch, curl=(403, "denied"), jina=(200, "J" * 700))
    r = fetch("https://site.test")
    assert r.backend == "Jina Reader"
    assert r.text == "J" * 700


def test_fetch_escalates_on_challenge(monkeypatch, stub_extract):
    _set(monkeypatch, curl=(200, "Just a moment..."), jina=(200, "J" * 700))
    r = fetch("https://site.test")
    assert r.backend == "Jina Reader"


def test_fetch_thin_then_richer_backend(monkeypatch, stub_extract):
    # curl returns real-but-thin; Jina renders the full page.
    _set(monkeypatch, curl=(200, "short"), jina=(200, "J" * 700))
    r = fetch("https://site.test")
    assert r.backend == "Jina Reader"


def test_fetch_all_thin_returns_longest_best_effort(monkeypatch, stub_extract):
    def boom(url, timeout=60):
        raise NotImplementedError("no tier-2")
    _set(monkeypatch, curl=(200, "aaa"), jina=(200, "bb"), stealth=None)
    monkeypatch.setattr(unlocker, "_fetch_stealth", boom)
    r = fetch("https://site.test")
    # No clean win anywhere -> return the richest non-blocked candidate (curl "aaa").
    assert r.backend == "curl_cffi"
    assert r.text == "aaa"


def test_fetch_all_blocked_raises(monkeypatch, stub_extract):
    def boom(url, timeout=60):
        raise NotImplementedError("no tier-2")
    _set(monkeypatch, curl=(403, ""), jina=(503, ""))
    monkeypatch.setattr(unlocker, "_fetch_stealth", boom)
    with pytest.raises(UnlockerError) as ei:
        fetch("https://site.test")
    msg = str(ei.value)
    assert "curl_cffi" in msg and "Jina Reader" in msg


def test_fetch_respects_backend_order(monkeypatch, stub_extract):
    _set(monkeypatch, curl=(200, "C" * 800), jina=(200, "J" * 800))
    r = fetch("https://site.test", backends=["Jina Reader", "curl_cffi"])
    assert r.backend == "Jina Reader"


def test_normalize_adds_scheme():
    assert unlocker.normalize("example.com") == "https://example.com"
    assert unlocker.normalize("http://x.test") == "http://x.test"
