"""Search-engine requests leave one at a time, spaced, but still overlap in flight.

Reported live 2026-08-30, five of six engines lost inside one search::

    Searching on DuckDuckGo
    Searching on Bing
    Searching on Brave
    brave is rate-limiting us - paused for 1800s
    Searching on Mojeek
    mojeek served a challenge - paused for 1800s
    duckduckgo served a challenge - paused for 600s
    ...

The per-domain limiter was not the problem and was already correct: it starts
each domain with a full bucket, so the *first* request to every engine is allowed
immediately. `search()` then fanned all engines out through `asyncio.gather` and
`search_many` ran three of those waves at once, so the opening instant of a
search put up to nine requests on the wire from one residential IP. Nothing
spaced two *different* hosts.

Two properties are pinned here, and the second matters as much as the first:

1. no two requests are launched in the same instant;
2. requests still overlap **in flight**.

Serialising the whole call is the obvious fix and it is the wrong one. The six
per-domain limiters can then no longer overlap, so a round costs their sum
instead of their maximum: measured at depth 7, +825 s per round against an
1800 s budget for the entire search. Pacing that turns a search into a timeout
has not solved the timeout.
"""

from __future__ import annotations

import asyncio
from typing import Any

from app.discovery.engines.base import EngineHealth, EngineResult, SearchEngine
from app.discovery.engines.registry import EngineRegistry

GAP = 0.05
CLOCK_SLACK = 0.01
"""Windows timer resolution is ~15 ms, so `asyncio.sleep(GAP)` can return a few
milliseconds early against `loop.time()`. The assertions want to catch a gap
that was not applied at all, not to measure the scheduler."""


class _TracingEngine(SearchEngine):
    """Records when it was entered and left, so both spacing and overlap show."""

    requires_stealth = False

    def __init__(self, key: str, ledger: list[tuple[str, str, float]], *, hold: float = 0.0) -> None:
        self.key = key
        self._ledger = ledger
        self._hold = hold

    async def search(self, fetch: Any, query: str, *, limit: int = 20) -> EngineResult:
        loop = asyncio.get_running_loop()
        self._ledger.append(("enter", self.key, loop.time()))
        if self._hold:
            await asyncio.sleep(self._hold)
        self._ledger.append(("exit", self.key, loop.time()))
        return EngineResult(engine=self.key, query=query, hits=[], health=EngineHealth.OK)


def _peak_concurrency(ledger: list[tuple[str, str, float]]) -> int:
    live = peak = 0
    for event, _, _ in sorted(ledger, key=lambda row: row[2]):
        live += 1 if event == "enter" else -1
        peak = max(peak, live)
    return peak


def _launch_gaps(ledger: list[tuple[str, str, float]]) -> list[float]:
    starts = sorted(row[2] for row in ledger if row[0] == "enter")
    return [b - a for a, b in zip(starts, starts[1:], strict=False)]


def _run(registry: EngineRegistry, queries: list[str] | None = None) -> float:
    async def main() -> float:
        loop = asyncio.get_running_loop()
        start = loop.time()
        if queries is None:
            await registry.search(fetch=None, query="Yigit Erdogan", engine_count=3)
        else:
            await registry.search_many(fetch=None, queries=queries, engine_count=3)
        return loop.time() - start

    return asyncio.run(main())


def test_no_two_requests_leave_in_the_same_instant() -> None:
    """The burst is the bot signal the engines were charging us for."""
    ledger: list[tuple[str, str, float]] = []
    engines = [_TracingEngine(k, ledger, hold=0.02) for k in ("duckduckgo", "bing", "brave")]

    _run(EngineRegistry(engines, request_gap_s=GAP))

    gaps = _launch_gaps(ledger)
    assert gaps, "three engines must produce two inter-launch gaps"
    assert min(gaps) >= GAP - CLOCK_SLACK, f"requests were launched {min(gaps):.4f}s apart, closer than the {GAP}s gap"


def test_requests_still_overlap_in_flight() -> None:
    """Guards the fix that costs more than the bug.

    Holding the turnstile across the request serialises the pool. Each engine
    then waits out every other engine's network time on top of its own, which is
    where the +825 s/round in this module's docstring came from.
    """
    ledger: list[tuple[str, str, float]] = []
    # Held far longer than the gap, so overlap is the only way they can share time.
    engines = [_TracingEngine(k, ledger, hold=0.3) for k in ("duckduckgo", "bing", "brave")]

    _run(EngineRegistry(engines, request_gap_s=0.01))

    assert _peak_concurrency(ledger) > 1, (
        "engine requests were fully serialised; a round now costs the sum of the "
        "per-domain waits rather than their maximum"
    )


def test_the_first_request_is_not_delayed() -> None:
    """Pacing must slow the pool, not add dead time to the front of every search."""
    ledger: list[tuple[str, str, float]] = []

    elapsed = _run(EngineRegistry([_TracingEngine("duckduckgo", ledger)], request_gap_s=0.5))

    assert elapsed < 0.4, f"a single-engine search paid {elapsed:.3f}s of gap it did not need"


def test_the_gap_survives_several_queries() -> None:
    """`search_many` used to multiply the wave by its query concurrency."""
    ledger: list[tuple[str, str, float]] = []
    engines = [_TracingEngine(k, ledger, hold=0.02) for k in ("duckduckgo", "bing", "brave")]

    _run(EngineRegistry(engines, request_gap_s=GAP), queries=["a", "b", "c"])

    gaps = _launch_gaps(ledger)
    assert len(gaps) == 8, f"three queries across three engines must launch nine requests, saw {len(gaps) + 1}"
    assert min(gaps) >= GAP - CLOCK_SLACK, f"queries overlapped the gap: closest launches {min(gaps):.4f}s apart"


def test_a_zero_gap_restores_the_old_behaviour() -> None:
    """The knob has to be able to switch pacing off for a measurement run."""
    ledger: list[tuple[str, str, float]] = []
    engines = [_TracingEngine(k, ledger, hold=0.02) for k in ("duckduckgo", "bing", "brave")]

    elapsed = _run(EngineRegistry(engines, request_gap_s=0.0))

    assert elapsed < 0.2, f"a zero gap still cost {elapsed:.3f}s"
