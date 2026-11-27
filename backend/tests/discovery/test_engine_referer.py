"""Every engine must ask for its own SERP as if the user came from its own site.

Scrapling's ``stealthy_headers`` stamps ``Referer: https://www.google.com/`` on
any request that does not carry one (``scrapling/engines/static.py:178``). For an
ordinary page that is a plausible arrival. For a *competitor's search results* it
is not, and DuckDuckGo answers the claim with an anti-bot interstitial.

Measured live on 2026-08-29, one session, identical TLS impersonation, requests
6 s apart, only this header varied:

    Referer: https://www.google.com/  ->  HTTP 202, 14 330 bytes, "anomaly-modal"
    Referer: https://duckduckgo.com/  ->  HTTP 200, 31 783 bytes, results
    (no Referer at all)               ->  HTTP 200, 32 039 bytes, results

Before the fix the whole pool retired itself inside 75 seconds and the search ran
on with no web discovery at all, which is exactly the "cannot find the person"
report this suite exists to prevent regressing.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any
from urllib.parse import urlparse

from scrapling.parser import Selector

from app.discovery.engines.duckduckgo import LiteDuckDuckGoEngine
from app.discovery.engines.registry import default_engines
from app.discovery.fetch.result import FetchResult
from app.discovery.types import FetchStatus, FetchTier


class RecordingFetchSession:
    """``FetchSession.get`` stand-in that remembers the headers it was handed."""

    def __init__(self, html: str = "<html><body></body></html>") -> None:
        self.headers: list[dict[str, str] | None] = []
        self.urls: list[str] = []
        self._html = html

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
        self.urls.append(url)
        self.headers.append(headers)
        return FetchResult(
            url=url,
            final_url=url,
            status=FetchStatus.OK,
            http_status=200,
            html=self._html,
            page=Selector(self._html),
        )


def run(coro: Coroutine[Any, Any, Any]) -> Any:
    return asyncio.run(coro)


def _referer_of(session: RecordingFetchSession, index: int = 0) -> str:
    sent = session.headers[index] or {}
    return next((v for k, v in sent.items() if k.lower() == "referer"), "")


def test_engine_serp_request_referer_is_never_google() -> None:
    """A Google referer on a rival's SERP is the tell that gets us refused."""
    for engine in default_engines():
        session = RecordingFetchSession()
        run(engine.search(session, "test query"))
        referer = _referer_of(session)
        assert "google.com" not in referer or "google.com" in urlparse(session.urls[0]).netloc, (
            f"{engine.key} sent Referer={referer!r} to {session.urls[0]!r}; claiming to have "
            "arrived from Google is what triggers the anti-bot interstitial"
        )


def test_engine_serp_request_referer_is_own_origin() -> None:
    """The plausible arrival is the engine's own front page, so send exactly that."""
    for engine in default_engines():
        session = RecordingFetchSession()
        run(engine.search(session, "test query"))
        referer = _referer_of(session)
        request_host = urlparse(session.urls[0]).netloc
        assert referer, f"{engine.key} sent no Referer, so scrapling stamps Google's on it"
        assert urlparse(referer).netloc == request_host, (
            f"{engine.key} sent Referer={referer!r} for a request to {request_host!r}"
        )


def test_duckduckgo_lite_request_referer_is_lite_origin() -> None:
    """The lite endpoint is a different host, so it needs its own referer too."""
    session = RecordingFetchSession()
    run(LiteDuckDuckGoEngine().search(session, "test query"))
    assert urlparse(_referer_of(session)).netloc == "lite.duckduckgo.com"
