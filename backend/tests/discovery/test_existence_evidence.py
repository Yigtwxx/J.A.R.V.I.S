"""An account proven to exist must leave evidence behind.

Only the profile *page* used to produce evidence. When the page could not be
parsed — or was never fetched at all, which is the normal outcome once the search
engines refuse us — a verified account joined its cluster carrying nothing. The
biography then reported "No verified information could be established for this
target" while the account list sat directly beside it, which is the exact
complaint this suite exists to prevent.

"We asked the platform and the handle is taken" is a fact about the target with a
source. It is recorded as one, and deliberately as a different assertion from the
page read so the two never collide on a fingerprint.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine, Sequence
from typing import Any

from app.discovery.engines.queries import build_query_terms
from app.discovery.identity.anchor import build_anchor
from app.discovery.loop import seeds
from app.discovery.loop.round import DiscoveryRound
from app.discovery.loop.state import DiscoveryState, RoundBudget
from app.discovery.platforms.existence import ExistenceResult
from app.discovery.platforms.registry import get_core_registry
from app.discovery.session.bus import SessionEventBus
from app.discovery.types import EntityType, EvidenceKind, ExistenceVerdict


class _FakeStore:
    def __init__(self) -> None:
        self.added: list[Any] = []
        self.outcomes: list[Any] = []

    async def add_many(self, target_key: str, session_id: str, evidence: list[Any]) -> list[Any]:
        self.added.extend(evidence)
        return list(evidence)

    async def record_platform_outcome(self, session_id: str, result: Any) -> None:
        self.outcomes.append(result)


class _FakeChecker:
    """Replays scripted verdicts; the real checker needs a live fetch session."""

    def __init__(self, results: Sequence[ExistenceResult]) -> None:
        self._results = list(results)

    async def check_many(self, pairs: Any, *, concurrency: int = 6, stealth_allowed: bool = False) -> list[Any]:
        return list(self._results)


def run(coro: Coroutine[Any, Any, Any]) -> Any:
    return asyncio.run(coro)


def _round(store: _FakeStore, results: Sequence[ExistenceResult]) -> DiscoveryRound:
    round_runner = DiscoveryRound(
        fetch=None,
        engines=None,
        registry=get_core_registry(),
        store=store,
        bus=SessionEventBus("s1"),
        avatars=None,
    )
    round_runner._checker = _FakeChecker(results)
    return round_runner


def _state() -> DiscoveryState:
    state = DiscoveryState(
        session_id="s1",
        target_key="yigit-erdogan:person",
        entity=EntityType.PERSON,
        terms=build_query_terms("Yigit Erdogan", EntityType.PERSON),
        anchor=build_anchor("Yigit Erdogan", EntityType.PERSON),
        budget=RoundBudget(),
    )
    # `_verify` returns before it checks anything when there is nothing to probe.
    seeds.seed_usernames(state)
    return state


def _result(verdict: ExistenceVerdict) -> ExistenceResult:
    return ExistenceResult(
        platform="github",
        username="Yigtwxx",
        url="https://github.com/Yigtwxx",
        verdict=verdict,
        signals=("HTTP 200",),
    )


def test_a_verified_account_produces_evidence() -> None:
    store = _FakeStore()
    state = _state()

    run(_round(store, [_result(ExistenceVerdict.EXISTS)])._verify(state))

    username_evidence = [e for e in state.evidence if e.kind is EvidenceKind.USERNAME]
    assert username_evidence, "an account proven to exist must leave evidence its cluster can carry"
    assert username_evidence[0].source_url == "https://github.com/Yigtwxx", "the evidence must name its source"


def test_a_blocked_platform_produces_no_evidence() -> None:
    """Being refused says nothing about the target, so it asserts nothing."""
    store = _FakeStore()
    state = _state()

    run(_round(store, [_result(ExistenceVerdict.BLOCKED)])._verify(state))

    assert state.evidence == [], f"a refusal is not a finding, got {state.evidence}"


def test_a_missing_account_produces_no_positive_evidence() -> None:
    store = _FakeStore()
    state = _state()

    run(_round(store, [_result(ExistenceVerdict.NOT_FOUND)])._verify(state))

    assert [e for e in state.evidence if e.kind is EvidenceKind.USERNAME] == [], (
        "an absent account must not be recorded as a username the target holds"
    )


def test_existence_evidence_does_not_displace_the_richer_page_read() -> None:
    """The two assert different things, so their fingerprints must differ.

    Evidence is deduplicated on (kind, subject, value, source domain) and the
    first one recorded wins. Existence runs before enrichment, so a colliding
    fingerprint would have quietly replaced the parsed profile's 0.9 confidence
    with this check's 0.5 on every candidate that was read successfully.
    """
    from app.discovery.evidence.model import make_evidence
    from app.discovery.types import SourceKind

    store = _FakeStore()
    state = _state()
    run(_round(store, [_result(ExistenceVerdict.EXISTS)])._verify(state))

    page_read = make_evidence(
        EvidenceKind.PROFILE,
        "github:yigtwxx",
        "https://github.com/Yigtwxx",
        source_url="https://github.com/Yigtwxx",
        source_kind=SourceKind.PROFILE_PAGE,
        extractor="profile",
        confidence=0.9,
        platform="github",
    )
    existing = {e.fingerprint for e in state.evidence}

    assert page_read.fingerprint not in existing, (
        "the page read must still be recordable after an existence check on the same account"
    )
