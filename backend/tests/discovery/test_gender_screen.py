"""The avatar-gender screen: what it removes, and everything it refuses to remove.

The screen is the only part of the pipeline that can take an account *out* of an
answer on the strength of a picture, so almost every test here asserts that it
did **nothing**. That asymmetry is deliberate: a missed exclusion costs the user
one extra row to read, a wrong exclusion costs them the person they were looking
for.

It is also the only place the pipeline looks at a picture of a person, so the
boundary matters: this describes an image, it never compares two faces.
"""

from __future__ import annotations

import asyncio
import io
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from app.discovery.brief.apply import DISCOVERED_VIA_USER_SUPPLIED, build_brief_anchor, build_terms, seed_state
from app.discovery.brief.parse import parse_brief
from app.discovery.loop.round import DiscoveryRound
from app.discovery.loop.state import DiscoveryState, RoundBudget
from app.discovery.matching.candidate import MatchScore, ProfileCandidate, ScoreReason
from app.discovery.matching.scoring import finalize
from app.discovery.media.gender import AvatarGenderReading
from app.discovery.media.store import AvatarStore
from app.discovery.types import EntityType, EvidenceKind, ExistenceVerdict, Gender, MatchBand

QUERY = "Eylul Akduman, kız"


def run(coro: Coroutine[Any, Any, Any]) -> Any:
    return asyncio.run(coro)


def png_bytes(colour: tuple[int, int, int]) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), colour).save(buffer, format="PNG")
    return buffer.getvalue()


class ScreenOnlyRound(DiscoveryRound):
    """Only the avatar-gender screen, with its collaborators replaced.

    ``__init__`` is deliberately not called: the real one builds an existence
    checker, an extractor and a fetch session, none of which this phase touches.
    """

    def __init__(self, avatars: AvatarStore, *, enabled: bool = True, max_checks: int = 12) -> None:
        self._avatars = avatars
        self._gender_screen_enabled = enabled
        self._max_gender_checks = max_checks
        self._gender_min_confidence = 0.75
        self._gender_model = "test-vision"
        self._gender_keep_alive = "30s"
        self._bus = NullBus()
        self.stored: list[Any] = []

    async def _progress(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def _store_evidence(self, state: DiscoveryState, evidence: list[Any]) -> None:
        self.stored.extend(evidence)


class NullBus:
    """The session event bus, reduced to the one method this phase calls."""

    async def publish(self, *args: Any, **kwargs: Any) -> None:
        return None


class FakeVision:
    """Stands in for the vision model, and counts how often it was asked."""

    def __init__(self, reading: AvatarGenderReading | None) -> None:
        self.reading = reading
        self.calls = 0

    async def __call__(self, data: bytes, **_kwargs: Any) -> AvatarGenderReading | None:
        self.calls += 1
        return self.reading


@pytest.fixture
def avatars(tmp_path: Path) -> AvatarStore:
    return AvatarStore(tmp_path / "avatars")


def build_state(query: str = QUERY) -> DiscoveryState:
    brief = parse_brief(query)
    state = DiscoveryState(
        session_id="s",
        target_key="eylul-akduman:person",
        entity=EntityType.PERSON,
        terms=build_terms(brief, query),
        anchor=build_brief_anchor(brief, query),
        budget=RoundBudget(),
        brief=brief,
    )
    seed_state(state)
    return state


def add_candidate(
    state: DiscoveryState,
    avatars: AvatarStore,
    *,
    username: str,
    colour: tuple[int, int, int] = (10, 20, 30),
    score: int = 65,
    platform: str = "x",
    user_confirmed: bool = False,
    discovered_via: str = "serp",
) -> ProfileCandidate:
    stored = avatars.save_bytes(png_bytes(colour), platform=platform, username=username)
    assert stored is not None
    candidate = ProfileCandidate(
        platform=platform,
        username=username,
        url=f"https://{platform}.com/{username}",
        verdict=ExistenceVerdict.EXISTS,
        user_confirmed=user_confirmed,
        discovered_via=discovered_via,
    )
    candidate.avatar_sha256 = stored.sha256
    candidate.avatar_dhash = stored.dhash
    candidate.avatar_local_url = stored.local_url
    candidate.score = MatchScore(value=score, band=MatchBand.LIKELY, reasons=())
    state.upsert_candidate(candidate)
    return candidate


CLEAR_MAN = AvatarGenderReading(has_face=True, face_count=1, gender=Gender.MALE, confidence=0.92)
CLEAR_WOMAN = AvatarGenderReading(has_face=True, face_count=1, gender=Gender.FEMALE, confidence=0.92)


class TestItRemoves:
    def test_a_clear_contradiction_leaves_the_identity(
        self, avatars: AvatarStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        state = build_state()
        candidate = add_candidate(state, avatars, username="eylul_b")
        monkeypatch.setattr("app.discovery.loop.round.read_avatar_gender", FakeVision(CLEAR_MAN))

        run(ScreenOnlyRound(avatars)._gender_screen(state))

        assert candidate.excluded_by == "photo_gender_conflict"
        assert candidate.score.band is MatchBand.REJECTED
        assert candidate.avatar_gender is Gender.MALE

    def test_the_reason_is_written_next_to_the_account(
        self, avatars: AvatarStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A wrong exclusion has to be visible, or nobody can correct it."""
        state = build_state()
        candidate = add_candidate(state, avatars, username="eylul_b")
        monkeypatch.setattr("app.discovery.loop.round.read_avatar_gender", FakeVision(CLEAR_MAN))

        run(ScreenOnlyRound(avatars)._gender_screen(state))

        reason = next(r for r in candidate.score.reasons if r.code == "photo_gender_conflict")
        assert "a man" in reason.text
        assert candidate.is_live, "the account still exists; only its attribution was withdrawn"

    def test_the_reading_is_recorded_as_evidence(self, avatars: AvatarStore, monkeypatch: pytest.MonkeyPatch) -> None:
        state = build_state()
        add_candidate(state, avatars, username="eylul_b")
        monkeypatch.setattr("app.discovery.loop.round.read_avatar_gender", FakeVision(CLEAR_MAN))
        screen = ScreenOnlyRound(avatars)

        run(screen._gender_screen(state))

        item = next(e for e in screen.stored if e.kind is EvidenceKind.GENDER)
        assert item.extractor == "vision_avatar_gender"
        assert item.raw == {"has_face": True, "face_count": 1}

    def test_an_agreeing_picture_never_removes_anything(
        self, avatars: AvatarStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        state = build_state()
        candidate = add_candidate(state, avatars, username="eylul_a")
        monkeypatch.setattr("app.discovery.loop.round.read_avatar_gender", FakeVision(CLEAR_WOMAN))

        run(ScreenOnlyRound(avatars)._gender_screen(state))

        assert candidate.excluded_by == ""
        assert candidate.avatar_gender is Gender.FEMALE


class TestItRefusesToRemove:
    @pytest.mark.parametrize(
        ("label", "reading"),
        [
            ("two faces", AvatarGenderReading(has_face=True, face_count=2, gender=Gender.MALE, confidence=0.99)),
            ("no face", AvatarGenderReading(has_face=False, face_count=0, gender=Gender.MALE, confidence=0.99)),
            ("unsure", AvatarGenderReading(has_face=True, face_count=1, gender=Gender.MALE, confidence=0.60)),
            ("cannot tell", AvatarGenderReading(has_face=True, face_count=1, gender=Gender.UNKNOWN, confidence=0.99)),
        ],
    )
    def test_an_unusable_reading_changes_nothing(
        self, avatars: AvatarStore, monkeypatch: pytest.MonkeyPatch, label: str, reading: AvatarGenderReading
    ) -> None:
        state = build_state()
        candidate = add_candidate(state, avatars, username="eylul_b")
        monkeypatch.setattr("app.discovery.loop.round.read_avatar_gender", FakeVision(reading))

        run(ScreenOnlyRound(avatars)._gender_screen(state))

        assert candidate.excluded_by == "", f"{label} is not grounds to remove an account"
        assert candidate.score.band is MatchBand.LIKELY

    def test_a_silent_model_changes_nothing(self, avatars: AvatarStore, monkeypatch: pytest.MonkeyPatch) -> None:
        """An outage must never be read as a finding."""
        state = build_state()
        candidate = add_candidate(state, avatars, username="eylul_b")
        monkeypatch.setattr("app.discovery.loop.round.read_avatar_gender", FakeVision(None))

        run(ScreenOnlyRound(avatars)._gender_screen(state))

        assert candidate.excluded_by == ""

    def test_an_account_the_user_gave_is_never_screened(
        self, avatars: AvatarStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """They told us it is theirs. A picture does not outrank that."""
        state = build_state("Eylul Akduman, kız, instagram.com/eylulakduman")
        supplied = state.candidates["instagram:eylulakduman"]
        stored = avatars.save_bytes(png_bytes((1, 2, 3)), platform="instagram", username="eylulakduman")
        assert stored is not None
        supplied.avatar_sha256 = stored.sha256
        supplied.avatar_local_url = stored.local_url
        supplied.score = MatchScore(value=90, band=MatchBand.CONFIRMED, reasons=())
        vision = FakeVision(CLEAR_MAN)
        monkeypatch.setattr("app.discovery.loop.round.read_avatar_gender", vision)

        run(ScreenOnlyRound(avatars)._gender_screen(state))

        assert vision.calls == 0
        assert supplied.excluded_by == ""
        assert supplied.discovered_via == DISCOVERED_VIA_USER_SUPPLIED

    def test_nothing_runs_when_no_gender_was_stated(
        self, avatars: AvatarStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        state = build_state("Eylul Akduman")
        add_candidate(state, avatars, username="eylul_b")
        vision = FakeVision(CLEAR_MAN)
        monkeypatch.setattr("app.discovery.loop.round.read_avatar_gender", vision)

        run(ScreenOnlyRound(avatars)._gender_screen(state))

        assert vision.calls == 0, "no constraint was given, so there is nothing to contradict"

    def test_nothing_runs_when_the_screen_is_switched_off(
        self, avatars: AvatarStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        state = build_state()
        add_candidate(state, avatars, username="eylul_b")
        vision = FakeVision(CLEAR_MAN)
        monkeypatch.setattr("app.discovery.loop.round.read_avatar_gender", vision)

        run(ScreenOnlyRound(avatars, enabled=False)._gender_screen(state))

        assert vision.calls == 0


class TestBudget:
    def test_an_account_out_of_contention_is_never_read(
        self, avatars: AvatarStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        state = build_state()
        weak = add_candidate(state, avatars, username="eylul_weak", score=10)
        vision = FakeVision(CLEAR_MAN)
        monkeypatch.setattr("app.discovery.loop.round.read_avatar_gender", vision)

        run(ScreenOnlyRound(avatars)._gender_screen(state))

        assert vision.calls == 0, "a candidate below `weak` is not going into the answer either way"
        assert weak.excluded_by == ""

    def test_one_picture_is_read_once_however_many_accounts_use_it(
        self, avatars: AvatarStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        state = build_state()
        for index in range(3):
            add_candidate(state, avatars, username=f"eylul_{index}", platform="x", colour=(7, 7, 7))
        vision = FakeVision(CLEAR_MAN)
        monkeypatch.setattr("app.discovery.loop.round.read_avatar_gender", vision)

        run(ScreenOnlyRound(avatars)._gender_screen(state))

        assert vision.calls == 1, "the same avatar file must not cost three vision calls"
        assert all(c.excluded_by for c in state.candidates.values() if c.username.startswith("eylul_"))

    def test_the_call_budget_is_a_hard_ceiling(self, avatars: AvatarStore, monkeypatch: pytest.MonkeyPatch) -> None:
        state = build_state()
        for index in range(5):
            add_candidate(state, avatars, username=f"eylul_{index}", colour=(index * 40, 5, 5))
        vision = FakeVision(CLEAR_WOMAN)
        monkeypatch.setattr("app.discovery.loop.round.read_avatar_gender", vision)

        run(ScreenOnlyRound(avatars, max_checks=2)._gender_screen(state))

        assert vision.calls == 2
        assert state.gender_checks_used == 2

    def test_the_budget_is_not_refunded_on_a_later_round(
        self, avatars: AvatarStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        state = build_state()
        for index in range(4):
            add_candidate(state, avatars, username=f"eylul_{index}", colour=(index * 40, 9, 9))
        vision = FakeVision(CLEAR_WOMAN)
        monkeypatch.setattr("app.discovery.loop.round.read_avatar_gender", vision)
        screen = ScreenOnlyRound(avatars, max_checks=2)

        run(screen._gender_screen(state))
        run(screen._gender_screen(state))

        assert vision.calls == 2, "the cap is per search, not per round"


def test_a_standing_exclusion_survives_being_rescored(avatars: AvatarStore) -> None:
    """`score_profile` is pure and knows nothing about a vision reading.

    Without the re-application in `_score`, the next round's re-score would
    quietly hand the excluded account its band back.
    """
    state = build_state()
    candidate = add_candidate(state, avatars, username="eylul_b")
    candidate.excluded_by = "photo_gender_conflict"
    candidate.avatar_gender = Gender.MALE

    fresh = finalize(
        [
            ScoreReason(code="display_name_exact", text="…", points=16.0),
            ScoreReason(code="exact_username_anchor", text="…", points=18.0),
            ScoreReason(code="reciprocal_link", text="…", points=30.0),
        ]
    )
    assert fresh.band is MatchBand.LIKELY, "a re-score starts from the evidence, with no memory of the exclusion"

    from app.discovery.matching.scoring import demote_on_brief_conflict

    reapplied = demote_on_brief_conflict(fresh, code=candidate.excluded_by, other="a man")
    assert reapplied.band is MatchBand.REJECTED
