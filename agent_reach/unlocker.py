# -*- coding: utf-8 -*-
"""Open-source escalating web fetcher — the "unlocker".

Walks an ordered ladder of backends until one returns real content that is
not a bot-wall challenge page:

  1. ``curl_cffi``      local fetch impersonating a real Chrome (TLS/JA3 + HTTP2
                        fingerprint). Beats user-agent and fingerprint filters.
  2. ``Jina Reader``    free JS-rendering relay (r.jina.ai); good when a page
                        only renders content after JavaScript.
  3. ``stealth-browser`` lazy headless browser for live JS challenges (tier-2,
                        not yet implemented — reserved slot in the ladder).

This runs from the user's own IP at personal volume, which sidesteps the
residential-proxy pools that commercial unlockers (Bright Data, Browserbase)
charge for. It is therefore personal-grade, not a scale tool. Interactive
CAPTCHA / Turnstile (e.g. DataDome) is the honest ceiling and needs tier-2 or
a human in the loop.
"""

from __future__ import annotations

import re
import urllib.request
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

#: Default ladder order. curl_cffi first keeps the URL local + private and is
#: the strongest single backend; Jina is the JS-rendering fallback; the browser
#: tier handles live challenges.
DEFAULT_BACKENDS: List[str] = ["curl_cffi", "Jina Reader", "stealth-browser"]

_UA_REAL = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

#: A response containing one of these is a block / challenge page, not content.
#: NOTE: match block-PAGE phrases, never vendor names — legit pages embed bot
#: sensor scripts (e.g. Zillow ships the PerimeterX sensor on its real homepage).
_BLOCK_PHRASES = (
    "just a moment...",
    "enable javascript and cookies to continue",
    "checking your browser before accessing",
    "attention required! | cloudflare",
    "/cdn-cgi/challenge-platform",
    "_cf_chl_opt",
    "press & hold",
    "access to this page has been denied",
    "verify you are human",
    "please verify you are a human",
    "request unsuccessful. incapsula incident",
    "captcha-delivery.com",
    "target url returned error",  # Jina relay's HTTP-200 wrapper around an upstream block
)

_MIN_CHARS = 500


@dataclass
class FetchResult:
    backend: str
    text: str
    status: Optional[int]


@dataclass
class UnlockerError(Exception):
    url: str
    attempts: List[Tuple[str, str]] = field(default_factory=list)

    def __str__(self) -> str:
        rungs = "; ".join(f"{b}: {why}" for b, why in self.attempts)
        return f"all backends failed for {self.url} -> {rungs}"


def normalize(url: str) -> str:
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    return url


def looks_blocked(status: Optional[int], text: str) -> Optional[str]:
    """Return a short reason if the response is a hard block/challenge page, else None.

    Only HTTP errors and known challenge phrases count as blocked. Short-but-real
    content is NOT a block (example.com is tiny yet valid); the fetch ladder treats a
    thin extraction as a reason to escalate, then falls back to the best result.
    """
    if status is None:
        return "no-response"
    if status >= 400:
        return f"http-{status}"
    head = (text or "")[:8192].lower()
    for phrase in _BLOCK_PHRASES:
        if phrase in head:
            return "challenge"
    return None


def html_to_text(html: str, url: Optional[str] = None) -> str:
    """Extract clean main-content markdown from raw HTML (trafilatura, with fallback)."""
    try:
        import trafilatura
        out = trafilatura.extract(
            html, url=url, output_format="markdown",
            include_links=True, include_tables=True, favor_recall=True,
        )
        if out and out.strip():
            return out.strip()
    except Exception:
        pass
    # Fallback: crude tag strip so we never hard-fail on extraction.
    import html as _html
    t = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", html)
    t = re.sub(r"(?s)<[^>]+>", "\n", t)
    t = _html.unescape(t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n\s*\n+", "\n\n", t)
    return t.strip()


# ── backend fetchers: each returns (status, body) or raises ──────────────────

def _fetch_curl_cffi(url: str, timeout: int = 30) -> Tuple[int, str]:
    from curl_cffi import requests as cr
    r = cr.get(url, impersonate="chrome", timeout=timeout,
               headers={"Accept-Language": "en-US,en;q=0.9"})
    return r.status_code, r.text


def _fetch_jina(url: str, timeout: int = 40) -> Tuple[int, str]:
    req = urllib.request.Request(
        "https://r.jina.ai/" + url,
        headers={"User-Agent": _UA_REAL, "Accept": "text/plain"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8", "replace")


def _fetch_stealth(url: str, timeout: int = 60) -> Tuple[Optional[int], str]:
    """Tier-2: render with an undetected headless Chromium (patchright).

    Lazy by construction — patchright is imported and the browser launched only
    when this backend is reached, then torn down immediately, so it costs memory
    only on the hard pages that tier-1 could not crack (keeps a 16GB box happy).

    Auto-resolves non-interactive JS / Cloudflare "managed" challenges by letting
    the page execute and polling until the challenge markup clears. Interactive
    CAPTCHA (DataDome, Turnstile click-to-verify) is the honest ceiling and will
    still come back as a challenge page.
    """
    try:
        from patchright.sync_api import sync_playwright
    except ImportError as e:  # pragma: no cover - environment dependent
        raise RuntimeError(
            "stealth-browser backend needs patchright: "
            "pip install patchright && patchright install chromium"
        ) from e

    ms = int(timeout * 1000)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(
                user_agent=_UA_REAL, locale="en-US",
                viewport={"width": 1280, "height": 800},
            )
            page = ctx.new_page()
            resp = page.goto(url, wait_until="domcontentloaded", timeout=ms)
            init_status = resp.status if resp else None
            html = page.content()
            # Wait (bounded) for a managed JS challenge to auto-resolve.
            waited = 0
            while waited < 15000 and looks_blocked(200, html) == "challenge":
                page.wait_for_timeout(1500)
                waited += 1500
                try:
                    html = page.content()
                except Exception:  # noqa: BLE001 - page may navigate mid-read
                    break
            # If the challenge cleared, the real status is 200 regardless of the
            # initial challenge response; otherwise keep the original status.
            status = 200 if looks_blocked(200, html) is None else init_status
            return status, html
        finally:
            browser.close()


# ── the ladder ───────────────────────────────────────────────────────────────

def fetch(url: str, backends: Optional[List[str]] = None,
          min_chars: int = _MIN_CHARS) -> FetchResult:
    """Fetch `url` as agent-readable text, escalating through `backends`.

    Returns the first FetchResult that yields real content; raises UnlockerError
    with a per-backend breakdown if every rung fails.
    """
    url = normalize(url)
    order = backends or DEFAULT_BACKENDS
    attempts: List[Tuple[str, str]] = []
    best: Optional[FetchResult] = None  # richest non-blocked but thin result so far

    for backend in order:
        try:
            if backend == "curl_cffi":
                status, body = _fetch_curl_cffi(url)
                reason = looks_blocked(status, body)
                if reason:
                    attempts.append((backend, reason))
                    continue
                text = html_to_text(body, url)
            elif backend == "Jina Reader":
                status, body = _fetch_jina(url)
                reason = looks_blocked(status, body)
                if reason:
                    attempts.append((backend, reason))
                    continue
                text = body  # Jina already returns markdown
            elif backend == "stealth-browser":
                status, body = _fetch_stealth(url)
                reason = looks_blocked(status, body)
                if reason:
                    attempts.append((backend, reason))
                    continue
                text = html_to_text(body, url)
            else:
                attempts.append((backend, "unknown-backend"))
                continue

            text = text or ""
            if len(text) >= min_chars:
                return FetchResult(backend, text, status)  # clean win, stop here
            # Real but thin (e.g. JS-rendered or genuinely short): keep as a
            # fallback and escalate in case a richer backend renders more.
            attempts.append((backend, f"thin-{len(text)}b"))
            if best is None or len(text) > len(best.text):
                best = FetchResult(backend, text, status)
        except Exception as e:  # noqa: BLE001 — any backend failure escalates
            attempts.append((backend, f"{type(e).__name__}: {e}"))
            continue

    if best is not None:
        return best  # best-effort real content beats reporting a false block
    raise UnlockerError(url, attempts)
