"""DuckDuckGo's internal retry against the lite endpoint.

``html.duckduckgo.com`` and ``lite.duckduckgo.com`` are throttled separately, so
a refusal from one is not a refusal from the other — verified live, with the lite
endpoint answering normally while the main one served its rate-limit page.

The reason this is a retry *inside* one engine rather than a second engine is the
pipeline's third invariant. Reciprocal Rank Fusion treats each ``engine.key`` as an
independent opinion; registering the same operator over the same index twice would
manufacture agreement out of a single source. So the tests below check the yield
*and* check that the disguise is not accidentally dropped.

Markup is a hand-written copy of the real lite layout. Nothing here touches the
network.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any

from scrapling.parser import Selector

from app.discovery.engines.base import EngineHealth
from app.discovery.engines.duckduckgo import DuckDuckGoEngine, LiteDuckDuckGoEngine
from app.discovery.engines.registry import default_engines
from app.discovery.fetch.result import FetchResult
from app.discovery.types import FetchStatus, FetchTier

# The real layout: results live in a bare table, hrefs are protocol-relative
# redirect wrappers, and the class attributes use single quotes.
LITE_HTML = """
<html><body><table border="0">
  <tr><td valign="top">1.&nbsp;</td><td>
    <a rel="nofollow" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fen.wikipedia.org%2Fwiki%2FLinus_Torvalds&amp;rut=abc" class='result-link'>Linus Torvalds - Wikipedia</a>
  </td></tr>
  <tr><td>&nbsp;</td><td class='result-snippet'>Finnish and American software engineer.</td></tr>
  <tr><td valign="top">2.&nbsp;</td><td>
    <a rel="nofollow" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fgithub.com%2Ftorvalds&amp;rut=def" class='result-link'>Linus Torvalds - GitHub</a>
  </td></tr>
  <tr><td>&nbsp;</td><td class='result-snippet'>torvalds has 12 repositories available.</td></tr>
</table></body></html>
"""

RATE_LIMIT_HTML = """
<html><body><div class="anomaly-modal__title">Unfortunately, bots use DuckDuckGo too.</div></body></html>
"""

EMPTY_HTML = "<html><body><table border='0'></table></body></html>"


def run(coro: Coroutine[Any, Any, Any]) -> Any:
    return asyncio.run(coro)


def page(url: str, html: str) -> FetchResult:
    return FetchResult(
        url=url,
        final_url=url,
        status=FetchStatus.OK,
        http_status=200,
        html=html,
        page=Selector(html),
        tier=FetchTier.HTTP,
    )


class RoutedFetchSession:
    """Serves a different body per host, so the two endpoints can disagree."""

    def __init__(self, *, main: str, lite: str) -> None:
        self._main = main
        self._lite = lite
        self.calls: list[str] = []

    async def get(self, url: str, **_kwargs: Any) -> FetchResult:
        self.calls.append(url)
        return page(url, self._lite if "lite.duckduckgo.com" in url else self._main)


def test_lite_parser_reads_the_real_table_layout() -> None:
    fetch = RoutedFetchSession(main=RATE_LIMIT_HTML, lite=LITE_HTML)

    result = run(LiteDuckDuckGoEngine().search(fetch, "Linus Torvalds", limit=10))

    assert result.health is EngineHealth.OK, result.detail
    urls = [hit.url for hit in result.hits]
    assert urls == ["https://en.wikipedia.org/wiki/Linus_Torvalds", "https://github.com/torvalds"], (
        f"the redirect wrapper was not unwrapped: {urls}"
    )
    assert result.hits[0].title == "Linus Torvalds - Wikipedia"
    assert result.hits[0].snippet.startswith("Finnish and American")


def test_a_refused_main_endpoint_falls_through_to_lite() -> None:
    fetch = RoutedFetchSession(main=RATE_LIMIT_HTML, lite=LITE_HTML)

    result = run(DuckDuckGoEngine().search(fetch, "Linus Torvalds", limit=10))

    assert result.health is EngineHealth.OK, "the rate-limit page ended the query instead of triggering the retry"
    assert any("lite.duckduckgo.com" in url for url in fetch.calls)
    assert len(result.hits) == 2


def test_the_fallback_still_reports_itself_as_one_engine() -> None:
    """Invariant 3: RRF must not read one operator's opinion as two."""
    fetch = RoutedFetchSession(main=RATE_LIMIT_HTML, lite=LITE_HTML)

    result = run(DuckDuckGoEngine().search(fetch, "Linus Torvalds", limit=10))

    assert result.engine == "duckduckgo"
    assert {hit.engine for hit in result.hits} == {"duckduckgo"}


def test_the_lite_endpoint_is_not_registered_as_its_own_engine() -> None:
    keys = [engine.key for engine in default_engines()]
    assert keys.count("duckduckgo") == 1, f"duckduckgo appears twice in the pool: {keys}"
    assert not any(isinstance(engine, LiteDuckDuckGoEngine) for engine in default_engines())


def test_an_empty_result_does_not_earn_a_retry() -> None:
    """EMPTY means DuckDuckGo answered and had nothing; the same index will agree."""
    fetch = RoutedFetchSession(main=EMPTY_HTML, lite=LITE_HTML)

    result = run(DuckDuckGoEngine().search(fetch, "Linus Torvalds", limit=10))

    assert result.health is EngineHealth.EMPTY
    assert not any("lite.duckduckgo.com" in url for url in fetch.calls), "an empty SERP triggered a pointless retry"


def test_both_endpoints_refused_still_reports_blocked() -> None:
    """The circuit breaker must see a block, not an empty page."""
    fetch = RoutedFetchSession(main=RATE_LIMIT_HTML, lite=RATE_LIMIT_HTML)

    result = run(DuckDuckGoEngine().search(fetch, "Linus Torvalds", limit=10))

    assert result.health is EngineHealth.BLOCKED
    assert result.hits == []
