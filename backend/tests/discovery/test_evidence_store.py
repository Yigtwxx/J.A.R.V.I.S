"""EvidenceStore behaviour against a real (in-memory) SQLite database.

The store is the loop's memory, so these pin the properties the loop depends on:
deduplication is real, "new" means new, superseded rows leave the default view,
prior-session evidence is quarantined, and ``blocked`` is recorded not dropped.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.discovery.evidence.model import Evidence, make_evidence
from app.discovery.platforms.existence import ExistenceResult
from app.discovery.types import EvidenceKind, ExistenceVerdict, FetchTier, SourceKind
from app.models.discovery import EvidenceRecord, PlatformOutcome

TARGET = "john-doe"
SESSION_A = "11111111-1111-1111-1111-111111111111"
SESSION_B = "22222222-2222-2222-2222-222222222222"


def _ev(
    value: str = "Acme Corp",
    *,
    url: str = "https://example.com/profile",
    kind: EvidenceKind = EvidenceKind.EMPLOYER,
    subject: str = "employer",
    confidence: float = 0.8,
) -> Evidence:
    return make_evidence(
        kind,
        subject,
        value,
        source_url=url,
        source_kind=SourceKind.PROFILE_PAGE,
        extractor="test",
        confidence=confidence,
    )


def _outcome(verdict: ExistenceVerdict, detail: str, *, username: str = "jdoe") -> ExistenceResult:
    return ExistenceResult(
        platform="instagram",
        username=username,
        url=f"https://instagram.com/{username}",
        verdict=verdict,
        signals=("HTTP 200",),
        tier_used=FetchTier.HTTP,
        detail=detail,
        checked_at=datetime.now(UTC),
    )


async def _new_session(store, session_id: str, *, anchor: str | None = None) -> None:
    await store.create_session(
        session_id=session_id,
        target_key=TARGET,
        raw_query="john doe",
        entity_type="person",
        depth=5,
        interactive=True,
    )
    if anchor is not None:
        await store.update_session(session_id, anchor_handle=anchor)


class TestDeduplication:
    @pytest.mark.asyncio
    async def test_adding_the_same_evidence_twice_stores_one_row(self, evidence_store, db_engine) -> None:
        ev = _ev()

        assert await evidence_store.add(TARGET, None, ev) is True, "first insert must be new"
        assert await evidence_store.add(TARGET, None, ev) is False, "duplicate fingerprint must report not-new"

        with sessionmaker(bind=db_engine)() as s:
            rows = s.execute(select(EvidenceRecord).where(EvidenceRecord.target_key == TARGET)).scalars().all()
        assert len(rows) == 1, f"expected exactly 1 row, got {len(rows)}"

    @pytest.mark.asyncio
    async def test_same_fact_from_another_domain_is_stored_separately(self, evidence_store) -> None:
        """Corroboration must survive as its own row, not collapse into the first."""
        assert await evidence_store.add(TARGET, None, _ev(url="https://example.com/a")) is True
        assert await evidence_store.add(TARGET, None, _ev(url="https://linkedin.com/in/jdoe")) is True

        assert len(await evidence_store.load(TARGET)) == 2

    @pytest.mark.asyncio
    async def test_add_many_returns_only_the_new_items(self, evidence_store) -> None:
        first = _ev("Acme Corp")
        second = _ev("Globex", url="https://other.com/x")
        third = _ev("Initech", url="https://third.com/x")
        assert len(await evidence_store.add_many(TARGET, None, [first])) == 1

        fresh = await evidence_store.add_many(TARGET, None, [first, second, third])

        values = {e.value for e in fresh}
        assert values == {"Globex", "Initech"}, f"already-seen evidence must not count as new: {values}"

    @pytest.mark.asyncio
    async def test_duplicate_inside_a_batch_does_not_abort_the_rest(self, evidence_store) -> None:
        dupe = _ev("Acme Corp")
        after = _ev("Globex", url="https://other.com/x")

        fresh = await evidence_store.add_many(TARGET, None, [dupe, dupe, after])

        assert len(fresh) == 2, "a duplicate must be skipped, not kill the batch"
        assert len(await evidence_store.load(TARGET)) == 2


class TestLoad:
    @pytest.mark.asyncio
    async def test_load_filters_by_kind(self, evidence_store) -> None:
        await evidence_store.add(TARGET, None, _ev("Acme Corp", kind=EvidenceKind.EMPLOYER, subject="employer"))
        await evidence_store.add(TARGET, None, _ev("jdoe@example.com", kind=EvidenceKind.EMAIL, subject="email"))

        emails = await evidence_store.load(TARGET, kinds=[EvidenceKind.EMAIL])

        assert len(emails) == 1
        assert emails[0].value == "jdoe@example.com"

    @pytest.mark.asyncio
    async def test_superseded_rows_are_hidden_by_default_but_never_deleted(self, evidence_store) -> None:
        stale = _ev("Acme Corp")
        current = _ev("Globex", url="https://other.com/x")
        await evidence_store.add_many(TARGET, None, [stale, current])

        assert await evidence_store.supersede([stale.fingerprint]) == 1

        assert [e.value for e in await evidence_store.load(TARGET)] == ["Globex"]
        assert len(await evidence_store.load(TARGET, include_superseded=True)) == 2, "the row must still exist"

    @pytest.mark.asyncio
    async def test_known_fingerprints_and_set_cluster_address_rows_by_fingerprint(self, evidence_store) -> None:
        a, b = _ev("Acme Corp"), _ev("Globex", url="https://other.com/x")
        await evidence_store.add_many(TARGET, None, [a, b])

        assert await evidence_store.known_fingerprints(TARGET) == {a.fingerprint, b.fingerprint}
        assert await evidence_store.set_cluster([a.fingerprint], "cluster-1") == 1
        assert {e.cluster_id for e in await evidence_store.load(TARGET)} == {"cluster-1", None}


class TestLoadPrior:
    @pytest.mark.asyncio
    async def test_load_prior_excludes_the_current_session(self, evidence_store) -> None:
        await _new_session(evidence_store, SESSION_A, anchor="jdoe")
        await _new_session(evidence_store, SESSION_B, anchor="jdoe")
        await evidence_store.add(TARGET, SESSION_A, _ev("Acme Corp"))
        await evidence_store.add(TARGET, SESSION_B, _ev("Globex", url="https://other.com/x"))

        prior = await evidence_store.load_prior(TARGET, exclude_session=SESSION_B, current_anchor="jdoe")

        assert [e.value for e in prior] == ["Acme Corp"], "the current session's own evidence is not 'prior'"

    @pytest.mark.asyncio
    async def test_conflicting_anchor_halves_confidence(self, evidence_store) -> None:
        """Two people share a target_key when they share a name; halve, don't trust."""
        await _new_session(evidence_store, SESSION_A, anchor="someone_else")
        await _new_session(evidence_store, SESSION_B, anchor="jdoe")
        await evidence_store.add(TARGET, SESSION_A, _ev("Acme Corp", confidence=0.8))

        prior = await evidence_store.load_prior(TARGET, exclude_session=SESSION_B, current_anchor="jdoe")

        assert len(prior) == 1
        assert prior[0].confidence == pytest.approx(0.4), "0.8 * 0.5 anchor-conflict penalty"
        assert prior[0].raw is not None and "prior_anchor_conflict" in prior[0].raw, "the penalty must be noted"

    @pytest.mark.asyncio
    async def test_matching_anchor_keeps_full_confidence(self, evidence_store) -> None:
        await _new_session(evidence_store, SESSION_A, anchor="jdoe")
        await _new_session(evidence_store, SESSION_B, anchor="jdoe")
        await evidence_store.add(TARGET, SESSION_A, _ev("Acme Corp", confidence=0.8))

        prior = await evidence_store.load_prior(TARGET, exclude_session=SESSION_B, current_anchor="jdoe")

        assert prior[0].confidence == pytest.approx(0.8)
        assert prior[0].raw is None or "prior_anchor_conflict" not in prior[0].raw


class TestSessions:
    @pytest.mark.asyncio
    async def test_create_and_get_session_roundtrip(self, evidence_store) -> None:
        await _new_session(evidence_store, SESSION_A)

        row = await evidence_store.get_session(SESSION_A)

        assert row is not None and row["target_key"] == TARGET and row["status"] == "running"
        assert await evidence_store.get_session("no-such-session") is None

    @pytest.mark.asyncio
    async def test_abandon_stale_sessions_sweeps_live_rows_and_counts_them(self, evidence_store) -> None:
        """After a restart the in-memory question futures are gone; the rows are zombies."""
        await _new_session(evidence_store, SESSION_A)
        await _new_session(evidence_store, SESSION_B)
        await evidence_store.update_session(SESSION_B, status="awaiting_answer")

        done = "33333333-3333-3333-3333-333333333333"
        await _new_session(evidence_store, done)
        await evidence_store.update_session(done, status="completed")

        assert await evidence_store.abandon_stale_sessions() == 2

        assert (await evidence_store.get_session(SESSION_A))["status"] == "abandoned"
        assert (await evidence_store.get_session(SESSION_B))["status"] == "abandoned"
        assert (await evidence_store.get_session(done))["status"] == "completed", "finished runs are untouched"
        assert await evidence_store.abandon_stale_sessions() == 0, "sweeping twice must be a no-op"


class TestPlatformOutcomes:
    @pytest.mark.asyncio
    async def test_recording_the_same_platform_twice_updates_one_row(self, evidence_store, db_engine) -> None:
        await _new_session(evidence_store, SESSION_A)

        await evidence_store.record_platform_outcome(SESSION_A, _outcome(ExistenceVerdict.BLOCKED, "first"))
        await evidence_store.record_platform_outcome(SESSION_A, _outcome(ExistenceVerdict.EXISTS, "second"))

        with sessionmaker(bind=db_engine)() as s:
            rows = s.execute(select(PlatformOutcome)).scalars().all()

        assert len(rows) == 1, f"uq_platform_outcome must collapse re-checks, got {len(rows)} rows"
        assert rows[0].status == "exists", "the latest verdict wins"
        assert rows[0].detail == "second"

    @pytest.mark.asyncio
    async def test_blocked_is_stored_as_a_first_class_status(self, evidence_store, db_engine) -> None:
        """``blocked`` means "we were refused" — neither found nor absent.

        It must survive to the UI. Dropping it would let the report imply the
        account does not exist when in truth we never got to look.
        """
        await _new_session(evidence_store, SESSION_A)

        await evidence_store.record_platform_outcome(
            SESSION_A, _outcome(ExistenceVerdict.BLOCKED, "refused - says nothing about existence")
        )

        with sessionmaker(bind=db_engine)() as s:
            row = s.execute(select(PlatformOutcome)).scalars().one()

        assert row.status == "blocked", "blocked must never be silently dropped or coerced to not_found"
        assert row.signals == ["HTTP 200"]
        assert row.tier_used == "http"


class TestQuestionsAndAnswers:
    @pytest.mark.asyncio
    async def test_question_then_answer_roundtrip(self, evidence_store) -> None:
        await _new_session(evidence_store, SESSION_A)
        await evidence_store.record_question(
            SESSION_A,
            TARGET,
            question_id="q1",
            kind="disambiguation",
            text="Which of these is you?",
            options=[{"id": "o1", "label": "Acme"}],
        )
        await evidence_store.record_answer(
            SESSION_A, "q1", option_ids=["o1"], text=None, skipped=False, timed_out=False, unknown=False
        )

        answers = await evidence_store.load_answers(TARGET)

        assert len(answers) == 1
        assert answers[0]["answer_option_ids"] == ["o1"]
        assert answers[0]["answered_at"] is not None

    @pytest.mark.asyncio
    async def test_unknown_and_timed_out_are_recorded_separately(self, evidence_store) -> None:
        """ "I don't know" is information about the target; a timeout is not."""
        await _new_session(evidence_store, SESSION_A)
        await evidence_store.record_question(SESSION_A, TARGET, question_id="q1", kind="k", text="?", options=None)
        await evidence_store.record_answer(
            SESSION_A, "q1", option_ids=None, text=None, skipped=False, timed_out=False, unknown=True
        )

        answer = (await evidence_store.load_answers(TARGET))[0]

        assert answer["unknown"] is True
        assert answer["timed_out"] is False
        assert answer["skipped"] is False


class TestNeverRaises:
    @pytest.mark.asyncio
    async def test_a_db_error_is_swallowed_not_propagated(self, evidence_store) -> None:
        """Losing one row must not kill a 20-minute search."""

        def _explode():
            raise RuntimeError("database is gone")

        evidence_store._session_factory = _explode

        assert await evidence_store.add(TARGET, None, _ev()) is False
        assert await evidence_store.load(TARGET) == []
        assert await evidence_store.known_fingerprints(TARGET) == set()
        assert await evidence_store.abandon_stale_sessions() == 0
