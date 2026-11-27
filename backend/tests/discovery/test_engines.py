"""Offline behaviour corpus for the search-engine layer.

Every fixture below is hand-written markup mimicking the real SERP structure —
nothing here touches the network. The point of the suite is not "does the parser
work on a good day" but "does a bad day stay distinguishable from an empty day":
a rate-limit page must report BLOCKED, a redesigned SERP must report EMPTY, and
neither may raise.
"""

from __future__ import annotations

import asyncio
import base64
import re
from collections.abc import Coroutine
from typing import Any
from unittest import mock

from scrapling.parser import Selector

from app.discovery.engines import registry as registry_module
from app.discovery.engines.base import (
    EngineHealth,
    EngineResult,
    SearchHit,
    answers_the_query,
    clean_result_url,
    dedupe_hits,
)
from app.discovery.engines.bing import BingEngine
from app.discovery.engines.brave import BraveEngine
from app.discovery.engines.duckduckgo import DuckDuckGoEngine
from app.discovery.engines.google import GoogleEngine
from app.discovery.engines.mojeek import MojeekEngine
from app.discovery.engines.registry import (
    BLOCKED_RETIREMENT_SECONDS,
    RETIREMENT_SECONDS,
    EngineHealthStore,
    EngineRegistry,
    fuse_results,
    retirement_reason,
)
from app.discovery.engines.startpage import StartpageEngine
from app.discovery.fetch.result import FetchResult
from app.discovery.fetch.session import FetchSession
from app.discovery.types import FetchStatus, FetchTier

# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class FakeFetchSession:
    """Stands in for ``FetchSession`` with the same ``get()`` signature."""

    def __init__(self, result: FetchResult, *, locations: dict[str, str] | None = None) -> None:
        self._result = result
        self.calls: list[str] = []
        self.expect_selectors: list[str | None] = []
        self.wait_selectors: list[str | None] = []
        self.tiers: list[FetchTier] = []
        self.resolved: list[str] = []
        self._locations = locations or {}

    async def resolve_redirects(self, urls: list[str], *, timeout_s: float | None = None) -> list[str | None]:
        """Stands in for the batched one-hop redirect resolver Google's rows need."""
        self.resolved.extend(urls)
        out: list[str | None] = []
        for url in urls:
            out.append(next((target for token, target in self._locations.items() if token in url), None))
        return out

    async def get(
        self,
        url: str,
        *,
        tier: FetchTier = FetchTier.HTTP,
        escalate: bool = True,
        timeout_s: float | None = None,
        min_html_bytes: int = 2_000,
        expect_selector: str | None = None,
        wait_selector: str | None = None,
        headers: dict[str, str] | None = None,
        use_cache: bool = True,
    ) -> FetchResult:
        self.calls.append(url)
        self.expect_selectors.append(expect_selector)
        self.wait_selectors.append(wait_selector)
        self.tiers.append(tier)
        return self._result


class StubEngine:
    """Engine that replays a scripted sequence of results."""

    def __init__(self, key: str, script: list[EngineResult], *, requires_stealth: bool = False) -> None:
        self.key = key
        self.requires_stealth = requires_stealth
        self._script = script
        self.calls = 0

    async def search(self, fetch: Any, query: str, *, limit: int = 20) -> EngineResult:
        index = min(self.calls, len(self._script) - 1)
        self.calls += 1
        return self._script[index]


class ExplodingEngine:
    key = "boom"
    requires_stealth = False

    async def search(self, fetch: Any, query: str, *, limit: int = 20) -> EngineResult:
        raise RuntimeError("selector library imploded")


def run(coro: Coroutine[Any, Any, Any]) -> Any:
    return asyncio.run(coro)


def ok_page(url: str, html: str) -> FetchResult:
    return FetchResult(
        url=url,
        final_url=url,
        status=FetchStatus.OK,
        http_status=200,
        html=html,
        page=Selector(html),
    )


def engine_result(key: str, urls_and_ranks: list[tuple[str, int]]) -> EngineResult:
    hits = [SearchHit(url=u, title=u, snippet="", engine=key, rank=r) for u, r in urls_and_ranks]
    return EngineResult(engine=key, query="q", hits=hits, health=EngineHealth.OK)


def bing_wrap(target: str) -> str:
    payload = base64.urlsafe_b64encode(target.encode("utf-8")).decode("ascii").rstrip("=")
    return f"https://www.bing.com/ck/a?!&&p=deadbeef&u=a1{payload}&ntb=1"


# ---------------------------------------------------------------------------
# Fixtures — inline markup only, never downloaded
# ---------------------------------------------------------------------------

DDG_HTML = """
<html><body>
<div class="result results_links result--ad">
  <h2 class="result__title"><a class="result__a" href="https://ads.example.com/buy">Sponsored</a></h2>
  <a class="result__snippet">Buy now.</a>
</div>
<div class="result results_links">
  <h2 class="result__title"><a class="result__a"
     href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fgithub.com%2FYigtwxx&amp;rut=abc">Yigt <b>wxx</b> on GitHub</a></h2>
  <a class="result__snippet">Profile page for <b>Yigit</b> Erdogan.</a>
</div>
<div class="result results_links">
  <h2 class="result__title"><a class="result__a"
     href="https://www.linkedin.com/in/yigit-erdogan0/?utm_source=ddg&amp;fbclid=xyz">Yigit Erdogan | LinkedIn</a></h2>
  <a class="result__snippet">Software developer.</a>
</div>
</body></html>
"""

DDG_BLOCKED_HTML = """
<html><body><div id="anomaly-modal">
<p>Unfortunately, bots use DuckDuckGo too. Please complete the challenge.</p>
</div></body></html>
"""

BING_HTML = f"""
<html><body><ol id="b_results">
<li class="b_algo">
  <h2><a href="{bing_wrap("https://github.com/Yigtwxx")}">Yigtwxx (Yigit Erdogan) - GitHub</a></h2>
  <div class="b_caption"><p>People named Yigit Erdogan on GitHub.</p></div>
</li>
<li class="b_algo">
  <h2><a href="https://www.linkedin.com/in/yigit-erdogan0/">Yigit Erdogan - LinkedIn</a></h2>
  <div class="b_caption"><p>Backend developer in Istanbul.</p></div>
</li>
</ol></body></html>
"""

BING_UNDECODABLE_HTML = """
<html><body><ol id="b_results">
<li class="b_algo">
  <h2><a href="https://www.bing.com/ck/a?!&amp;&amp;p=1&amp;u=a1***notbase64***&amp;ntb=1">Broken redirect</a></h2>
  <div class="b_caption"><p>Should be dropped.</p></div>
</li>
<li class="b_algo">
  <h2><a href="https://mojeek.example/ok">Good result</a></h2>
  <div class="b_caption"><p>Kept.</p></div>
</li>
</ol></body></html>
"""

MOJEEK_HTML = """
<html><body><ul class="results-standard">
<li><a class="ob" href="https://yigit.example/about">About Yigit</a><p class="s">Personal site.</p></li>
<li><a class="ob" href="https://github.com/Yigtwxx">GitHub profile</a><p class="s">Repositories.</p></li>
</ul></body></html>
"""

# Observed live: Mojeek answers a suspicious client with this page under HTTP 200.
MOJEEK_CAPTCHA_HTML = """
<html lang="en"><head><title>Captcha</title></head>
<body data-theme="light" class="home"><div class="header"><a href="/">Mojeek</a></div>
<form action="/captcha"><input name="answer"><button>Continue</button></form>
</body></html>
"""

# Mirrors the live Svelte markup: the title sits in `.search-snippet-title` and the
# description in `.generic-snippet .content`, both alongside hashed utility classes.
BRAVE_HTML = """
<html><body>
<div class="snippet svelte-jmfu5f" data-pos="0" data-type="web">
  <a href="https://github.com/Yigtwxx" class="svelte-14r20fy l1">
    <cite class="snippet-url">github.com &rsaquo; Yigtwxx</cite>
    <div class="title search-snippet-title line-clamp-1">Yigtwxx on GitHub</div>
  </a>
  <div class="generic-snippet"><div class="content">Open source work.</div></div>
</div>
<div class="snippet svelte-jmfu5f" data-pos="1" data-type="web">
  <a href="https://x.com/Yigtwx" class="svelte-14r20fy l1">
    <div class="title search-snippet-title">Yigtwx on X</div>
  </a>
  <div class="generic-snippet"><div class="content">Posts and replies.</div></div>
</div>
</body></html>
"""

# Startpage's live markup, captured through the browser tier on 2026-08-29.
# `.w-gl__result`, which this fixture used to carry, matches nothing on the real
# page any more — the rows are `div.result` with an `a.result-link` and an `h2`.
STARTPAGE_HTML = """
<html><body>
<div class="result">
  <div class="wgl-title-link-container">
    <a class="result-link" href="https://github.com/Yigtwxx"><h2>Yigtwxx - GitHub</h2></a>
  </div>
  <p class="description">Developer profile.</p>
</div>
<div class="result">
  <div class="wgl-title-link-container">
    <a class="result-link" href="https://medium.com/@yigtwx"><h2>Yigit on Medium</h2></a>
  </div>
  <p class="description">Articles.</p>
</div>
</body></html>
"""

# The legacy layout: `/url?q=` carried the target in the page. Kept because some
# locales still serve it, and because it is the one shape that needs no redirect.
GOOGLE_HTML = """
<html><body><div id="search">
<div class="g">
  <a href="/url?q=https%3A%2F%2Fgithub.com%2FYigtwxx&amp;sa=U&amp;ved=2ahUKEw"><h3>Yigtwxx - GitHub</h3></a>
  <div class="VwiC3b">Repositories and contributions.</div>
</div>
<div class="g">
  <a href="/url?q=https%3A%2F%2Fwww.linkedin.com%2Fin%2Fyigit-erdogan0%2F&amp;sa=U"><h3>Yigit Erdogan</h3></a>
  <div class="VwiC3b">LinkedIn profile.</div>
</div>
</div></body></html>
"""

# Google's live markup, captured through the browser tier on 2026-08-29. No
# `div.g`, no `/url?q=`, and class names that rotate — the only stable handle on
# a result is that an anchor wraps a heading. The `/goto?url=` token is opaque
# (105 bytes of high-entropy data, no URL inside), so the address only exists
# behind the redirect.
GOOGLE_LIVE_HTML = """
<html><body><div class="A6K0A">
<div class="wHYlTd Ww4FFb tF2Cxc"><div class="yuRUbf"><div class="b8lM7"><span class="V9tjod">
  <a jsname="UWckNb" class="zReHs" href="/goto?url=CAESZQHrOzAVEUL"><h3 class="LC20lb">Yigtwxx - GitHub</h3></a>
</span></div></div></div>
<div class="wHYlTd Ww4FFb tF2Cxc"><div class="yuRUbf"><div class="b8lM7"><span class="V9tjod">
  <a jsname="UWckNb" class="zReHs" href="/goto?url=CAESZQHrOzAVVBI1k"><h3 class="LC20lb">Yigit Erdogan</h3></a>
</span></div></div></div>
</div></body></html>
"""

GOOGLE_CONSENT_HTML = """
<html><body><div id="captcha-form">
<p>Our systems have detected unusual traffic from your computer network.</p>
</div></body></html>
"""

REDESIGNED_HTML = "<html><body><main><p>Nothing here resembles a result row.</p></main></body></html>"


# ---------------------------------------------------------------------------
# Per-engine parsing
# ---------------------------------------------------------------------------


def test_duckduckgo_parses_organic_rows_and_skips_sponsored_ones() -> None:
    session = FakeFetchSession(ok_page("https://html.duckduckgo.com/html/?q=x", DDG_HTML))
    result = run(DuckDuckGoEngine().search(session, "yigit erdogan"))

    assert result.health is EngineHealth.OK, f"expected OK, got {result.health} ({result.detail})"
    assert len(result.hits) == 2, f"the sponsored row must be skipped, got {[h.url for h in result.hits]}"
    assert result.hits[0].title == "Yigt wxx on GitHub", "nested <b> markup must be flattened into the title"
    assert result.hits[0].snippet == "Profile page for Yigit Erdogan.", "snippet text must be collapsed"
    assert [h.rank for h in result.hits] == [1, 2], "ranks must be 1-based and contiguous"


def test_duckduckgo_unwraps_uddg_redirect_to_target_url() -> None:
    session = FakeFetchSession(ok_page("https://html.duckduckgo.com/html/?q=x", DDG_HTML))
    result = run(DuckDuckGoEngine().search(session, "yigit erdogan"))

    assert result.hits[0].url == "https://github.com/Yigtwxx", (
        f"uddg= wrapper must resolve to the real target, got {result.hits[0].url}"
    )


def test_duckduckgo_strips_tracking_parameters_from_result_urls() -> None:
    session = FakeFetchSession(ok_page("https://html.duckduckgo.com/html/?q=x", DDG_HTML))
    result = run(DuckDuckGoEngine().search(session, "yigit erdogan"))

    assert result.hits[1].url == "https://www.linkedin.com/in/yigit-erdogan0/", (
        f"utm_source/fbclid must be stripped, got {result.hits[1].url}"
    )


def test_duckduckgo_anomaly_page_reports_blocked_with_zero_hits() -> None:
    session = FakeFetchSession(ok_page("https://html.duckduckgo.com/html/?q=x", DDG_BLOCKED_HTML))
    result = run(DuckDuckGoEngine().search(session, "yigit erdogan"))

    assert result.health is EngineHealth.BLOCKED, f"anomaly modal must be BLOCKED, got {result.health}"
    assert result.hits == [], "a blocked page must never yield hits"
    assert result.detail, "BLOCKED must carry a human-readable explanation"


def test_duckduckgo_redesigned_serp_reports_empty_not_an_exception() -> None:
    session = FakeFetchSession(ok_page("https://html.duckduckgo.com/html/?q=x", REDESIGNED_HTML))
    result = run(DuckDuckGoEngine().search(session, "yigit erdogan"))

    assert result.health is EngineHealth.EMPTY, f"a selector change must degrade to EMPTY, got {result.health}"
    assert result.hits == [], "EMPTY must carry no hits"


def test_duckduckgo_sets_expect_selector_so_stubs_trigger_escalation() -> None:
    session = FakeFetchSession(ok_page("https://html.duckduckgo.com/html/?q=x", DDG_HTML))
    run(DuckDuckGoEngine().search(session, "yigit erdogan"))

    assert session.expect_selectors == ["div.result"], (
        f"the fetch must declare its expected marker, got {session.expect_selectors}"
    )


def test_bing_parses_fixture_into_expected_hits() -> None:
    session = FakeFetchSession(ok_page("https://www.bing.com/search?q=x", BING_HTML))
    result = run(BingEngine().search(session, "yigit erdogan"))

    assert result.health is EngineHealth.OK, f"expected OK, got {result.health} ({result.detail})"
    assert len(result.hits) == 2, f"both b_algo rows must parse, got {[h.url for h in result.hits]}"
    assert result.hits[1].snippet == "Backend developer in Istanbul.", "b_caption p must become the snippet"


def test_bing_decodes_ck_a_redirect_to_target_url() -> None:
    session = FakeFetchSession(ok_page("https://www.bing.com/search?q=x", BING_HTML))
    result = run(BingEngine().search(session, "yigit erdogan"))

    assert result.hits[0].url == "https://github.com/Yigtwxx", (
        f"u=a1<base64url> must decode to the real target, got {result.hits[0].url}"
    )


def test_bing_drops_undecodable_ck_a_redirect_without_crashing() -> None:
    session = FakeFetchSession(ok_page("https://www.bing.com/search?q=x", BING_UNDECODABLE_HTML))
    result = run(BingEngine().search(session, "yigit erdogan"))

    assert result.health is EngineHealth.OK, f"one broken row must not fail the engine, got {result.health}"
    assert [h.url for h in result.hits] == ["https://mojeek.example/ok"], (
        f"the undecodable wrapper must be dropped, got {[h.url for h in result.hits]}"
    )


def test_mojeek_parses_fixture_into_expected_hits() -> None:
    session = FakeFetchSession(ok_page("https://www.mojeek.com/search?q=x", MOJEEK_HTML))
    result = run(MojeekEngine().search(session, "yigit erdogan"))

    assert result.health is EngineHealth.OK, f"expected OK, got {result.health} ({result.detail})"
    assert [h.url for h in result.hits] == ["https://yigit.example/about", "https://github.com/Yigtwxx"], (
        f"both list rows must parse in order, got {[h.url for h in result.hits]}"
    )
    assert result.hits[0].snippet == "Personal site.", "p.s must become the snippet"


def test_mojeek_captcha_page_reports_blocked_rather_than_empty() -> None:
    session = FakeFetchSession(ok_page("https://www.mojeek.com/search?q=x", MOJEEK_CAPTCHA_HTML))
    result = run(MojeekEngine().search(session, "yigit erdogan"))

    assert result.health is EngineHealth.BLOCKED, (
        f"a captcha served as HTTP 200 must be BLOCKED, not EMPTY, got {result.health}"
    )
    assert result.hits == [], "a captcha page must never yield hits"


def test_brave_parses_fixture_into_expected_hits() -> None:
    session = FakeFetchSession(ok_page("https://search.brave.com/search?q=x", BRAVE_HTML))
    result = run(BraveEngine().search(session, "yigit erdogan"))

    assert result.health is EngineHealth.OK, f"expected OK, got {result.health} ({result.detail})"
    assert len(result.hits) == 2, f"both web snippets must parse, got {[h.url for h in result.hits]}"
    assert result.hits[0].title == "Yigtwxx on GitHub", (
        f"the title must come from .search-snippet-title, not the whole anchor, got {result.hits[0].title!r}"
    )
    assert result.hits[1].snippet == "Posts and replies.", "the generic-snippet content must become the snippet"
    assert BraveEngine().requires_stealth is False, "Brave must not force a browser tier"


def test_startpage_parses_fixture_and_declares_stealth_requirement() -> None:
    session = FakeFetchSession(ok_page("https://www.startpage.com/sp/search?query=x", STARTPAGE_HTML))
    engine = StartpageEngine()
    result = run(engine.search(session, "yigit erdogan"))

    assert engine.requires_stealth is True, "Startpage is a stealth-only engine"
    assert [h.url for h in result.hits] == ["https://github.com/Yigtwxx", "https://medium.com/@yigtwx"], (
        f"both w-gl rows must parse, got {[h.url for h in result.hits]}"
    )


def test_google_unwraps_url_q_redirect_to_target_url() -> None:
    session = FakeFetchSession(ok_page("https://www.google.com/search?q=x", GOOGLE_HTML))
    result = run(GoogleEngine().search(session, "yigit erdogan"))

    assert result.health is EngineHealth.OK, f"expected OK, got {result.health} ({result.detail})"
    assert [h.url for h in result.hits] == [
        "https://github.com/Yigtwxx",
        "https://www.linkedin.com/in/yigit-erdogan0/",
    ], f"/url?q= wrappers must resolve to real targets, got {[h.url for h in result.hits]}"


def test_google_consent_interstitial_reports_blocked_with_zero_hits() -> None:
    session = FakeFetchSession(ok_page("https://www.google.com/search?q=x", GOOGLE_CONSENT_HTML))
    result = run(GoogleEngine().search(session, "yigit erdogan"))

    assert result.health is EngineHealth.BLOCKED, f"the unusual-traffic page must be BLOCKED, got {result.health}"
    assert result.hits == [], "a blocked page must never yield hits"


def test_engine_reports_error_when_fetch_layer_fails() -> None:
    failure = FetchResult.failure(
        "https://www.mojeek.com/search?q=x",
        FetchStatus.ERROR,
        tier=FetchTier.HTTP,
        error="connection reset",
    )
    result = run(MojeekEngine().search(FakeFetchSession(failure), "yigit erdogan"))

    assert result.health is EngineHealth.ERROR, f"a failed fetch must be ERROR, got {result.health}"
    assert "connection reset" in result.detail, f"the detail must explain the failure, got {result.detail!r}"


def test_engine_reports_blocked_when_fetch_layer_reports_blocked() -> None:
    blocked = FetchResult.failure(
        "https://www.mojeek.com/search?q=x",
        FetchStatus.BLOCKED,
        tier=FetchTier.HTTP,
        http_status=429,
        block_signal="http_refused",
    )
    result = run(MojeekEngine().search(FakeFetchSession(blocked), "yigit erdogan"))

    assert result.health is EngineHealth.BLOCKED, f"HTTP 429 must be BLOCKED, got {result.health}"
    assert result.hits == [], "a blocked fetch must never yield hits"


# ---------------------------------------------------------------------------
# URL cleaning and de-duplication
# ---------------------------------------------------------------------------


def test_clean_result_url_rejects_javascript_and_fragment_anchors() -> None:
    base = "https://html.duckduckgo.com/html/"
    for junk in ("javascript:void(0)", "mailto:a@b.com", "#results", "tel:+900000"):
        assert clean_result_url(junk, base=base) is None, f"{junk!r} must be rejected"


def test_clean_result_url_resolves_relative_hrefs_against_base() -> None:
    cleaned = clean_result_url("/wiki/Ankara", base="https://tr.wikipedia.org/wiki/Main")

    assert cleaned == "https://tr.wikipedia.org/wiki/Ankara", f"relative href must resolve, got {cleaned}"


def test_clean_result_url_unwraps_yahoo_style_ru_path_segment() -> None:
    raw = "https://r.search.yahoo.com/_ylt=abc/RU=https%3a%2f%2fexample.org%2fbio/RK=2/RS=xyz"
    cleaned = clean_result_url(raw, base="https://search.yahoo.com/")

    assert cleaned == "https://example.org/bio", f"RU= segment must be unwrapped, got {cleaned}"


def test_dedupe_hits_collapses_www_and_trailing_slash_variants() -> None:
    hits = [
        SearchHit(url="http://www.x.com/a/", title="second", snippet="", engine="bing", rank=2),
        SearchHit(url="https://x.com/a", title="first", snippet="", engine="duckduckgo", rank=1),
    ]
    deduped = dedupe_hits(hits)

    assert len(deduped) == 1, f"the two URLs are the same page, got {[h.url for h in deduped]}"
    assert deduped[0].rank == 1, f"the best (lowest) rank must win, got rank {deduped[0].rank}"
    assert deduped[0].engine == "duckduckgo", "the hit kept must be the one that ranked it highest"


# ---------------------------------------------------------------------------
# Reciprocal Rank Fusion
# ---------------------------------------------------------------------------


def test_rrf_ranks_url_agreed_by_two_engines_above_single_engine_top_hit() -> None:
    agreed = "https://github.com/Yigtwxx"
    solo = "https://example.org/other"
    fused = fuse_results(
        [
            engine_result("duckduckgo", [(agreed, 1)]),
            engine_result("bing", [(agreed, 1)]),
            engine_result("mojeek", [(solo, 1)]),
        ]
    )

    assert [h.url for h in fused] == [agreed, solo], (
        f"two engines agreeing must outrank one engine's #1, got {[h.url for h in fused]}"
    )


def test_rrf_keeps_the_hit_from_the_engine_that_ranked_it_highest() -> None:
    url = "https://github.com/Yigtwxx"
    fused = fuse_results([engine_result("bing", [(url, 7)]), engine_result("mojeek", [(url, 2)])])

    assert len(fused) == 1, f"the same URL must fuse into one hit, got {len(fused)}"
    assert fused[0].engine == "mojeek", f"the best-ranking engine must be credited, got {fused[0].engine}"
    assert fused[0].rank == 2, f"the best rank must be preserved, got {fused[0].rank}"


# ---------------------------------------------------------------------------
# Registry: circuit breaker and failure containment
# ---------------------------------------------------------------------------


def blocked_result(key: str) -> EngineResult:
    return EngineResult(engine=key, query="q", hits=[], health=EngineHealth.BLOCKED, detail="HTTP 429")


def ok_result(key: str) -> EngineResult:
    return engine_result(key, [("https://example.org/hit", 1)])


def error_result(key: str) -> EngineResult:
    """A failure on our side — a timeout, a parser that threw — not a refusal."""
    return EngineResult(engine=key, query="q", hits=[], health=EngineHealth.ERROR, detail="parse failed")


def test_circuit_breaker_disables_a_broken_engine_after_three_consecutive_failures() -> None:
    engine = StubEngine("duckduckgo", [error_result("duckduckgo")])
    registry = EngineRegistry([engine])
    session = FakeFetchSession(ok_page("https://example.org/", REDESIGNED_HTML))

    for _ in range(3):
        run(registry.search(session, "q", engine_count=1))

    assert registry.health()["duckduckgo"] == "disabled", (
        f"three consecutive errors must retire the engine, got {registry.health()}"
    )
    assert registry.healthy_engines(3) == [], "a retired engine must not be scheduled again"
    assert run(registry.search(session, "q", engine_count=1)) == [], "a dead pool must return no hits, not raise"
    assert engine.calls == 3, f"the engine must not be called after retirement, got {engine.calls} calls"


def test_a_refusal_retires_the_engine_on_the_first_one() -> None:
    """A refusal is an answer, not a blip, and asking again does not change it.

    Measured from this machine on 2026-08-29: brave replied HTTP 429, mojeek
    served a captcha page, startpage served a proof-of-work challenge. Retrying
    a 429 is worse than useless — it is more traffic into the limiter that just
    refused us. Three strikes across those three engines burned nine requests
    per round and wrote nine warnings into the live feed.
    """
    engine = StubEngine("brave", [blocked_result("brave")])
    registry = EngineRegistry([engine])
    session = FakeFetchSession(ok_page("https://example.org/", REDESIGNED_HTML))

    run(registry.search(session, "q", engine_count=1))

    assert registry.health()["brave"] == "disabled", (
        f"one refusal must be enough to retire the engine, got {registry.health()}"
    )
    assert engine.calls == 1, f"a refused engine must not be asked again, got {engine.calls} calls"


def test_circuit_breaker_success_resets_the_failure_counter() -> None:
    script = [
        error_result("duckduckgo"),
        error_result("duckduckgo"),
        ok_result("duckduckgo"),
        error_result("duckduckgo"),
        error_result("duckduckgo"),
    ]
    registry = EngineRegistry([StubEngine("duckduckgo", script)])
    session = FakeFetchSession(ok_page("https://example.org/", REDESIGNED_HTML))

    for _ in range(len(script)):
        run(registry.search(session, "q", engine_count=1))

    assert registry.health()["duckduckgo"] == "error", (
        f"the success in the middle must reset the counter, got {registry.health()}"
    )
    assert len(registry.healthy_engines(1)) == 1, "the engine must still be schedulable"


def test_registry_never_raises_when_an_engine_explodes() -> None:
    registry = EngineRegistry([ExplodingEngine()])
    session = FakeFetchSession(ok_page("https://example.org/", REDESIGNED_HTML))

    assert run(registry.search(session, "q", engine_count=1)) == [], "an exploding engine must yield no hits, not raise"
    assert registry.health()["boom"] == "error", f"the explosion must be reported as ERROR, got {registry.health()}"


def test_registry_excludes_stealth_engines_when_stealth_is_not_allowed() -> None:
    registry = EngineRegistry(allow_stealth=False)
    keys = [engine.key for engine in registry.healthy_engines(6)]

    assert "startpage" not in keys and "google" not in keys, f"stealth engines must be excluded, got {keys}"
    # Bing ranks below Brave and Mojeek on purpose: verified live, it answers 200
    # with well-formed rows whose content is unrelated to the query, which the
    # circuit breaker cannot detect because it is not an error or a block.
    assert keys == ["duckduckgo", "brave", "mojeek", "bing"], f"preference order must hold, got {keys}"
    assert registry.health()["google"] == "disabled", "health() must explain why Google is unavailable"


def test_registry_orders_engines_by_preference_regardless_of_input_order() -> None:
    registry = EngineRegistry([GoogleEngine(), MojeekEngine(), DuckDuckGoEngine()])

    assert [engine.key for engine in registry.healthy_engines(3)] == ["duckduckgo", "mojeek", "google"], (
        "the registry must impose its own preference order"
    )


def test_search_many_dedupes_the_union_across_queries() -> None:
    shared = "https://github.com/Yigtwxx"
    engine = StubEngine("duckduckgo", [engine_result("duckduckgo", [(shared, 1), ("https://x.com/Yigtwx", 2)])])
    registry = EngineRegistry([engine])
    session = FakeFetchSession(ok_page("https://example.org/", REDESIGNED_HTML))

    hits = run(registry.search_many(session, ['"a b" site:x.com', 'site:x.com "a b"', "other query"], engine_count=1))

    assert engine.calls == 2, f"the two orderings of one dork must collapse into one query, got {engine.calls}"
    assert sorted(h.url for h in hits) == ["https://github.com/Yigtwxx", "https://x.com/Yigtwx"], (
        f"the union must be deduped, got {[h.url for h in hits]}"
    )


def test_registry_retries_a_retired_engine_after_the_cooldown() -> None:
    """A retired engine must get another chance inside one long search.

    Measured live on 2026-08-29: four engines were retired within 75 seconds of a
    search that then ran for another quarter of an hour with no web discovery at
    all. Retirement was permanent because only an `OK` result reset the counter
    and a retired engine is never called, so it could never produce one.
    """
    now = [0.0]
    script = [blocked_result("duckduckgo"), ok_result("duckduckgo")]
    registry = EngineRegistry([StubEngine("duckduckgo", script)], clock=lambda: now[0])
    session = FakeFetchSession(ok_page("https://example.org/", REDESIGNED_HTML))

    run(registry.search(session, "q", engine_count=1))
    assert registry.healthy_engines(1) == [], "a refusal must retire the engine"

    # A refusal now sits out `BLOCKED_RETIREMENT_SECONDS`, not the base: a 429
    # is the remote asking us to slow down, and three minutes is not slowing down.
    now[0] += BLOCKED_RETIREMENT_SECONDS + 1
    assert len(registry.healthy_engines(1)) == 1, "after the cooldown the engine must be offered a probe"

    run(registry.search(session, "q", engine_count=1))
    assert registry.health()["duckduckgo"] == "ok", (
        f"a successful probe must restore the engine, got {registry.health()}"
    )


def test_registry_re_retires_an_engine_whose_probe_fails() -> None:
    """The probe is one request, not an amnesty: a still-blocked engine sits back down."""
    now = [0.0]
    script = [blocked_result("duckduckgo")] * 5
    registry = EngineRegistry([StubEngine("duckduckgo", script)], clock=lambda: now[0])
    session = FakeFetchSession(ok_page("https://example.org/", REDESIGNED_HTML))

    for _ in range(3):
        run(registry.search(session, "q", engine_count=1))
    now[0] += RETIREMENT_SECONDS + 1
    run(registry.search(session, "q", engine_count=1))

    assert registry.healthy_engines(1) == [], "a failed probe must retire the engine again"
    assert registry.health()["duckduckgo"] == "disabled"


def test_a_refused_engine_waits_longer_than_a_broken_one() -> None:
    """A 429 is the remote asking us to back off; a parse error is our problem.

    Treating them the same made the breaker a metronome — retire, revive, be
    refused, retire again — for the length of the search.
    """
    now = [0.0]
    refused = EngineRegistry([StubEngine("brave", [blocked_result("brave")] * 9)], clock=lambda: now[0])
    broken = EngineRegistry([StubEngine("brave", [error_result("brave")] * 9)], clock=lambda: now[0])
    session = FakeFetchSession(ok_page("https://example.org/", REDESIGNED_HTML))

    for registry in (refused, broken):
        for _ in range(3):
            run(registry.search(session, "q", engine_count=1))

    now[0] += RETIREMENT_SECONDS + 1
    assert len(broken.healthy_engines(1)) == 1, "a broken engine should be probed again quickly"
    assert refused.healthy_engines(1) == [], "a refused engine must not be probed after the short cooldown"


def test_each_repeated_retirement_doubles_the_cooldown() -> None:
    """Otherwise the same engine is refused on the same schedule all search long."""
    now = [0.0]
    registry = EngineRegistry([StubEngine("brave", [blocked_result("brave")] * 30)], clock=lambda: now[0])
    session = FakeFetchSession(ok_page("https://example.org/", REDESIGNED_HTML))

    def retire_once() -> None:
        while registry.healthy_engines(1):
            run(registry.search(session, "q", engine_count=1))

    retire_once()
    # Just short of double the base: still out under the new schedule, and the
    # assertion would fail against a fixed cooldown.
    now[0] += BLOCKED_RETIREMENT_SECONDS + 1
    retire_once()
    now[0] += BLOCKED_RETIREMENT_SECONDS + 1

    assert registry.healthy_engines(1) == [], "the second retirement must last longer than the first, not the same"
    now[0] += BLOCKED_RETIREMENT_SECONDS * 2
    assert len(registry.healthy_engines(1)) == 1, "the cooldown must still expire eventually"


def test_a_working_engine_forgets_its_earlier_retirements() -> None:
    """A recovered engine starts from the base again, not from where it left off."""
    now = [0.0]
    script = [blocked_result("brave"), ok_result("brave"), blocked_result("brave")]
    registry = EngineRegistry([StubEngine("brave", script)], clock=lambda: now[0])
    session = FakeFetchSession(ok_page("https://example.org/", REDESIGNED_HTML))

    run(registry.search(session, "q", engine_count=1))
    now[0] += BLOCKED_RETIREMENT_SECONDS + 1
    run(registry.search(session, "q", engine_count=1))  # the probe succeeds
    assert registry.health()["brave"] == "ok", f"got {registry.health()}"

    run(registry.search(session, "q", engine_count=1))
    now[0] += BLOCKED_RETIREMENT_SECONDS + 1

    assert len(registry.healthy_engines(1)) == 1, "after a success the next cooldown must start from the base again"


# ---------------------------------------------------------------------------
# Registry: saying *why* an engine was retired
# ---------------------------------------------------------------------------


def test_retirement_reason_separates_a_rate_limit_from_a_captcha_from_a_bug() -> None:
    """Three causes that need three different reactions, measured live.

    "not answering" covered all of them, which reads as "the engine is down".
    A 429 means back off, a challenge means this machine cannot use that engine
    at all right now, and an error means we broke — the user cannot judge the
    search without knowing which.
    """
    rate_limited = retirement_reason(EngineHealth.BLOCKED, "blocked (http_refused, HTTP 429) via http")
    challenge = retirement_reason(EngineHealth.BLOCKED, "anti-bot interstitial (HTTP 200 via http)")
    refused = retirement_reason(EngineHealth.BLOCKED, "blocked (forbidden) via http")
    broken = retirement_reason(EngineHealth.ERROR, "parser raised ValueError: boom")

    assert rate_limited.startswith("rate_limited"), rate_limited
    assert challenge.startswith("challenge"), challenge
    assert refused.startswith("refused"), refused
    assert broken.startswith("failed"), broken
    assert len({rate_limited, challenge, refused, broken}) == 4, "each cause must read differently"


def test_retirement_reason_keeps_the_raw_detail_for_whoever_reads_the_terminal() -> None:
    reason = retirement_reason(EngineHealth.BLOCKED, "blocked (http_refused, HTTP 429) via http")

    assert "HTTP 429" in reason, f"the token alone is not diagnosable in a terminal: {reason}"


def test_retirement_reason_survives_an_engine_that_gave_no_detail() -> None:
    assert retirement_reason(EngineHealth.BLOCKED) == "refused", "a missing detail must not produce empty parentheses"


def test_the_retirement_warning_names_the_engine_the_delay_and_the_cause() -> None:
    """The live console parses this exact line, so its shape is a contract.

    `frontend/lib/liveStatusPresenter.ts` matches
    ``Search engine '<key>' retired for <n>s — <token>`` and renders a
    translated sentence per token. A format change here silently degrades that
    to the raw jargon line.
    """
    written: list[str] = []
    registry = EngineRegistry([StubEngine("brave", [blocked_result("brave")])])
    session = FakeFetchSession(ok_page("https://example.org/", REDESIGNED_HTML))

    with mock.patch.object(registry_module.logger, "log_warning", side_effect=written.append):
        run(registry.search(session, "q", engine_count=1))

    assert len(written) == 1, f"exactly one warning per retirement, got {written}"
    assert re.match(r"^Search engine 'brave' retired for \d+s — rate_limited", written[0]), (
        f"the console presenter cannot read this line: {written[0]!r}"
    )


# ---------------------------------------------------------------------------
# Google and Startpage: the browser tier, and the redirect Google hides behind
# ---------------------------------------------------------------------------


def test_google_extracts_rows_from_the_live_obfuscated_markup() -> None:
    """`div.g` matched zero nodes on the real page; an anchor wrapping a heading matched every row."""
    session = FakeFetchSession(
        ok_page("https://www.google.com/search?q=x", GOOGLE_LIVE_HTML),
        locations={
            "CAESZQHrOzAVEUL": "https://github.com/Yigtwxx",
            "CAESZQHrOzAVVBI1k": "https://www.linkedin.com/in/yigit-erdogan0/",
        },
    )

    result = run(GoogleEngine().search(session, "yigit erdogan"))

    assert result.health is EngineHealth.OK, f"expected OK, got {result.health} ({result.detail})"
    assert [h.url for h in result.hits] == [
        "https://github.com/Yigtwxx",
        "https://www.linkedin.com/in/yigit-erdogan0/",
    ], f"the opaque redirect must be resolved to the real target, got {[h.url for h in result.hits]}"
    assert [h.title for h in result.hits] == ["Yigtwxx - GitHub", "Yigit Erdogan"]


def test_google_drops_a_row_whose_redirect_cannot_be_resolved() -> None:
    """A hit pointing at google.com is not a finding — it corroborates nothing.

    The pipeline matches candidates on host, so an unresolved row would put the
    search engine itself into the evidence as though it were a source.
    """
    session = FakeFetchSession(
        ok_page("https://www.google.com/search?q=x", GOOGLE_LIVE_HTML),
        locations={"CAESZQHrOzAVEUL": "https://github.com/Yigtwxx"},
    )

    result = run(GoogleEngine().search(session, "yigit erdogan"))

    assert [h.url for h in result.hits] == ["https://github.com/Yigtwxx"], (
        f"the unresolvable row must be dropped, got {[h.url for h in result.hits]}"
    )
    assert not any("google.com/goto" in h.url for h in result.hits), "a google.com URL must never reach the results"


def test_google_still_reads_the_legacy_url_q_layout_without_a_redirect_hop() -> None:
    """Some locales still serve it, and it needs no resolution at all."""
    session = FakeFetchSession(ok_page("https://www.google.com/search?q=x", GOOGLE_HTML))

    result = run(GoogleEngine().search(session, "yigit erdogan"))

    assert [h.url for h in result.hits] == [
        "https://github.com/Yigtwxx",
        "https://www.linkedin.com/in/yigit-erdogan0/",
    ], f"got {[h.url for h in result.hits]}"
    assert session.resolved == [], "a page that already carries real URLs must cost no redirect requests"


def test_google_and_startpage_go_straight_to_the_browser_tier() -> None:
    """Both serve a challenge or a JavaScript shell over plain HTTP, every time.

    Measured 2026-08-29: google answered HTTP 200 with a 91 KB script shell and
    one `href`; startpage answered with an Anubis proof-of-work interstitial.
    Starting at HTTP is not a cheap first try, it is a guaranteed wasted request.
    """
    for engine, html in ((GoogleEngine(), GOOGLE_LIVE_HTML), (StartpageEngine(), STARTPAGE_HTML)):
        session = FakeFetchSession(ok_page("https://example.org/", html))
        run(engine.search(session, "yigit erdogan"))

        assert session.tiers == [FetchTier.STEALTH], (
            f"{engine.key} must start at the browser tier, asked for {session.tiers}"
        )


def test_startpage_parses_the_live_result_rows() -> None:
    session = FakeFetchSession(ok_page("https://www.startpage.com/sp/search?query=x", STARTPAGE_HTML))

    result = run(StartpageEngine().search(session, "yigit erdogan"))

    assert result.health is EngineHealth.OK, f"expected OK, got {result.health} ({result.detail})"
    assert [h.url for h in result.hits] == [
        "https://github.com/Yigtwxx",
        "https://medium.com/@yigtwx",
    ], f"got {[h.url for h in result.hits]}"
    assert result.hits[0].title == "Yigtwxx - GitHub", f"got {result.hits[0].title!r}"


# ---------------------------------------------------------------------------
# A confident wrong answer is worse than a refusal
# ---------------------------------------------------------------------------

# Bing's live behaviour, measured 2026-08-29: HTTP 200, the query echoed in its
# own <title>, ten well-formed `li.b_algo` rows — none of which has anything to
# do with the query, and a different unrelated set on each run.
BING_POISONED_HTML = """
<html><body><ol id="b_results">
<li class="b_algo"><h2><a href="https://support.google.com/youtube/answer/7682560">Upload videos</a></h2>
  <div class="b_caption"><p>Help with uploading.</p></div></li>
<li class="b_algo"><h2><a href="https://www.zhihu.com/question/1945629068">如何评价</a></h2>
  <div class="b_caption"><p>Discussion thread.</p></div></li>
<li class="b_algo"><h2><a href="https://www.online.fnb.co.za/">FNB Online Banking</a></h2>
  <div class="b_caption"><p>Bank login.</p></div></li>
<li class="b_algo"><h2><a href="https://www.microsoft.com/en-us">Microsoft</a></h2>
  <div class="b_caption"><p>Home page.</p></div></li>
<li class="b_algo"><h2><a href="https://account.microsoft.com/account">Account</a></h2>
  <div class="b_caption"><p>Sign in.</p></div></li>
<li class="b_algo"><h2><a href="https://myaccount.microsoft.com/">My account</a></h2>
  <div class="b_caption"><p>Manage.</p></div></li>
</ol></body></html>
"""


def test_a_full_page_of_unrelated_results_is_reported_as_empty_not_ok() -> None:
    """Reported as EMPTY, because pretending it answered is the worse failure.

    An engine that returns confident, well-formed, unrelated rows poisons a
    pipeline whose whole promise is that every claim traces to evidence — and it
    does it while looking healthy to the circuit breaker.
    """
    session = FakeFetchSession(ok_page("https://www.bing.com/search?q=x", BING_POISONED_HTML))

    result = run(BingEngine().search(session, "Yagmur Ozgan instagram"))

    assert result.health is EngineHealth.EMPTY, f"expected EMPTY, got {result.health} ({result.detail})"
    assert result.hits == [], "unrelated rows must not reach the pipeline"
    assert "unrelated" in result.detail, f"the reason must say what happened, got {result.detail!r}"


def test_a_handle_that_shares_no_letters_with_the_name_still_counts_as_an_answer() -> None:
    """The exact result this pipeline exists to find must survive the check.

    Searching "Yigit Erdogan" and landing on `github.com/Yigtwxx` is a success.
    Substring relevance would call it noise, so the check does not run at all
    until a full page has come back with nothing related on it.
    """
    assert answers_the_query(
        [SearchHit("https://github.com/Yigtwxx", "Yigtwxx", "", engine="ddg", rank=1)],
        "yigit erdogan",
    ), "a short result set must never be second-guessed on substrings"


def test_one_related_row_is_enough_to_accept_the_whole_page() -> None:
    hits = [SearchHit(f"https://example.com/{i}", "Unrelated", "", engine="bing", rank=i + 1) for i in range(7)]
    hits.append(SearchHit("https://instagram.com/yagmurozzkan", "Yagmur", "", engine="bing", rank=8))

    assert answers_the_query(hits, "Yagmur Ozgan instagram"), "one genuine hit means the engine answered us"


def test_a_batch_of_redirects_is_paced_once_not_once_per_link() -> None:
    """Eight redirect lookups are the tail of one page fetch, not eight visits.

    Paced individually they inherited google.com's full 8 s spacing and landed
    8 s apart — measured 2026-08-29, 56 s to finish work that takes 0.4 s, on
    top of a page fetch that takes 4.
    """
    acquisitions: list[str] = []

    class CountingLimiter:
        async def acquire(self, url: str) -> float:
            acquisitions.append(url)
            return 0.0

    class OneRedirect:
        headers = {"location": "https://github.com/Yigtwxx"}

    class PoolStub:
        async def get(self, url: str, **_kwargs: Any) -> Any:
            return OneRedirect()

    session = FetchSession(rate_limiter=CountingLimiter(), stealth_enabled=False)
    session._http = PoolStub()

    targets = [f"https://www.google.com/goto?url=token{i}" for i in range(8)]
    locations = run(session.resolve_redirects(targets))

    assert len(locations) == 8, f"every link must get an answer slot, got {len(locations)}"
    assert len(acquisitions) == 1, f"the batch must be paced once, not {len(acquisitions)} times"


class TestRefusalOutlivesTheSearch:
    """A refusal describes the engine, not the search that ran into it.

    `EngineRegistry` is rebuilt by `runner.run` for every search, and the circuit
    breaker's state used to live on it. So the 600 s cooldown was discarded the
    moment the run ended: each new search re-probed Brave (17 s of HTTP 429) and
    Mojeek (an ALTCHA page), re-learned the identical refusal, and wrote the
    identical warning into the live feed. The user's word for it was "yine" —
    again. The doubling could not fire either; a streak cannot survive a reset.

    The state now lives in `EngineHealthStore`, held process-wide by
    `dependencies.get_engine_health`.
    """

    @staticmethod
    def _search(registry: EngineRegistry) -> None:
        run(registry.search(FakeFetchSession(ok_page("https://example.org/", REDESIGNED_HTML)), "q", engine_count=1))

    def test_a_second_search_does_not_re_probe_a_refused_engine(self) -> None:
        now = [0.0]
        shared = EngineHealthStore(clock=lambda: now[0])
        first = StubEngine("brave", [blocked_result("brave")] * 4)

        self._search(EngineRegistry([first], clock=lambda: now[0], health=shared))
        assert first.calls == 1, "the first search probes it once and learns it is refused"

        # A new search: new registry, same process, well inside the cooldown.
        now[0] += 60.0
        second = StubEngine("brave", [blocked_result("brave")] * 4)
        registry = EngineRegistry([second], clock=lambda: now[0], health=shared)

        assert registry.healthy_engines(1) == [], "the refusal was forgotten between searches"
        self._search(registry)
        assert second.calls == 0, f"the next search paid for the same refusal again ({second.calls} probes)"

    def test_the_engine_still_comes_back_once_the_cooldown_expires(self) -> None:
        """Remembering must not become giving up: the block usually lifts."""
        now = [0.0]
        shared = EngineHealthStore(clock=lambda: now[0])
        self._search(
            EngineRegistry([StubEngine("brave", [blocked_result("brave")])], clock=lambda: now[0], health=shared)
        )

        now[0] += BLOCKED_RETIREMENT_SECONDS + 1
        later = StubEngine("brave", [ok_result("brave")])
        registry = EngineRegistry([later], clock=lambda: now[0], health=shared)

        assert len(registry.healthy_engines(1)) == 1, "a cooled-down engine must be offered a probe"
        self._search(registry)
        assert registry.health()["brave"] == "ok", "and a working probe must clear it"

    def test_each_registry_is_isolated_unless_a_store_is_shared(self) -> None:
        """The default has to stay per-registry, or one test would leak into the next."""
        now = [0.0]
        self._search(EngineRegistry([StubEngine("brave", [blocked_result("brave")])], clock=lambda: now[0]))

        fresh = StubEngine("brave", [ok_result("brave")])
        assert len(EngineRegistry([fresh], clock=lambda: now[0]).healthy_engines(1)) == 1

    def test_the_live_feed_still_announces_each_engine_once_per_search(self) -> None:
        """`_announced` is the one piece of state that is genuinely per search.

        Sharing it along with the health would have said "Searching DuckDuckGo"
        on the first search of the process and never again.
        """
        now = [0.0]
        shared = EngineHealthStore(clock=lambda: now[0])
        first = EngineRegistry([StubEngine("duckduckgo", [ok_result("duckduckgo")])], health=shared)
        self._search(first)

        second = EngineRegistry([StubEngine("duckduckgo", [ok_result("duckduckgo")])], health=shared)
        assert second._announced == set(), "a new search starts with nothing announced"
