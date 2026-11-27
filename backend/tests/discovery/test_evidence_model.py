"""Fingerprint semantics — the definition the whole discovery loop rests on.

These tests are pure: no DB, no network. They pin down what counts as "the same
fact", which decides both what the confidence scorer treats as corroboration and
when the loop decides it has stopped learning anything.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime

import pytest

from app.discovery.evidence.model import Evidence, make_evidence
from app.discovery.types import EvidenceKind, SourceKind

FIXED_TIME = datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC)


def _ev(value: str = "Acme Corp", url: str = "https://www.example.com/profile", **kw: object) -> Evidence:
    """Build an Evidence with everything fixed except what a test varies."""
    defaults: dict[str, object] = {
        "kind": EvidenceKind.EMPLOYER,
        "subject": "employer",
        "value": value,
        "source_url": url,
        "source_kind": SourceKind.PROFILE_PAGE,
        "extractor": "test",
        "confidence": 0.7,
        "observed_at": FIXED_TIME,
    }
    defaults.update(kw)
    return Evidence(**defaults)  # type: ignore[arg-type]


class TestFingerprintDomainKeying:
    def test_same_fact_different_path_same_domain_yields_same_fingerprint(self) -> None:
        """Re-scraping the same site at a different path is NOT new information.

        Both URLs assert the same fact on the same authority. If the path were part
        of the key, every re-crawl would mint a fresh fingerprint, the "no new
        evidence" termination check would never fire, and the loop would never
        converge.
        """
        a = _ev(url="https://www.example.com/profile")
        b = _ev(url="https://www.example.com/about/team/bio?ref=nav")

        assert a.fingerprint == b.fingerprint, "same domain, different path must collapse to one fingerprint"

    def test_same_fact_different_domain_yields_different_fingerprint(self) -> None:
        """A different SITE asserting the same fact IS new information.

        This is corroboration: two independent sources agreeing is the only thing
        that genuinely moves the confidence score. If these two collapsed into a
        single row, independent agreement would be indistinguishable from a single
        source repeating itself, and the score could never rise.
        """
        a = _ev(url="https://www.example.com/profile")
        b = _ev(url="https://linkedin.com/in/jdoe")

        assert a.fingerprint != b.fingerprint, "different domains are corroboration and must stay distinct"

    def test_subdomains_of_one_site_are_the_same_source(self) -> None:
        """``m.``/``www.``/``api.`` are the same authority, not three witnesses."""
        a = _ev(url="https://www.instagram.com/jdoe")
        b = _ev(url="https://m.instagram.com/jdoe/tagged")

        assert a.fingerprint == b.fingerprint


class TestFingerprintNormalization:
    @pytest.mark.parametrize(
        "variant",
        [
            "acme corp",
            "ACME CORP",
            "  Acme Corp  ",
            "Acme   Corp",
            "Acme\tCorp",
            "Acme Corp.",
            '"Acme Corp"',
            "(Acme Corp)",
        ],
    )
    def test_case_whitespace_and_edge_punctuation_do_not_change_fingerprint(self, variant: str) -> None:
        assert _ev(value=variant).fingerprint == _ev(value="Acme Corp").fingerprint, (
            f"'{variant}' should normalize to the same fact as 'Acme Corp'"
        )

    def test_subject_is_normalized_too(self) -> None:
        assert _ev(subject="  Employer ").fingerprint == _ev(subject="employer").fingerprint

    def test_genuinely_different_values_stay_different(self) -> None:
        """Normalization must never merge two different claims."""
        assert _ev(value="Acme Corp").fingerprint != _ev(value="Acme Corporation").fingerprint

    def test_different_kind_same_value_stays_different(self) -> None:
        a = _ev(kind=EvidenceKind.EMPLOYER, subject="x", value="Acme")
        b = _ev(kind=EvidenceKind.SCHOOL, subject="x", value="Acme")
        assert a.fingerprint != b.fingerprint

    def test_fingerprint_is_a_sha256_hexdigest(self) -> None:
        fp = _ev().fingerprint
        assert len(fp) == 64
        assert all(c in "0123456789abcdef" for c in fp)

    def test_fingerprint_is_stable_across_calls(self) -> None:
        ev = _ev()
        assert ev.fingerprint == ev.fingerprint


class TestSourceDomain:
    @pytest.mark.parametrize(
        "url,expected",
        [
            ("https://www.instagram.com/jdoe", "instagram.com"),
            ("https://instagram.com/jdoe", "instagram.com"),
            ("https://m.instagram.com/jdoe", "instagram.com"),
            ("https://api.github.com/users/jdoe", "github.com"),
            ("https://jdoe.tumblr.com/", "tumblr.com"),
            ("https://www.bbc.co.uk/news", "bbc.co.uk"),
            ("https://sub.example.com.tr/path", "example.com.tr"),
        ],
    )
    def test_source_domain_strips_www_and_subdomains(self, url: str, expected: str) -> None:
        assert _ev(url=url).source_domain == expected

    def test_empty_url_yields_empty_domain_not_a_crash(self) -> None:
        assert _ev(url="").source_domain == ""


class TestMakeEvidence:
    def test_make_evidence_stamps_time_and_trims(self) -> None:
        ev = make_evidence(
            EvidenceKind.EMAIL,
            "  email  ",
            "  jdoe@example.com  ",
            source_url="https://example.com/contact",
            source_kind=SourceKind.WEBSITE,
            extractor="regex",
            confidence=0.6,
        )
        assert ev.subject == "email"
        assert ev.value == "jdoe@example.com"
        assert ev.observed_at.tzinfo is not None

    @pytest.mark.parametrize("raw,expected", [(1.7, 1.0), (-0.3, 0.0), (0.42, 0.42)])
    def test_confidence_is_clamped(self, raw: float, expected: float) -> None:
        ev = make_evidence(
            EvidenceKind.BIO,
            "bio",
            "hello",
            source_url="https://example.com/",
            source_kind=SourceKind.PROFILE_PAGE,
            extractor="test",
            confidence=raw,
        )
        assert ev.confidence == expected

    def test_evidence_is_frozen(self) -> None:
        """Evidence is an observation; re-weighting must not rewrite history."""
        ev = _ev()
        with pytest.raises(FrozenInstanceError):
            ev.confidence = 0.9  # type: ignore[misc]
