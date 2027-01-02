"""Public accuracy is withheld from API output while the headline is under review."""

from __future__ import annotations

from internal.learning import routes
from internal.learning.trust_stats import (
    build_trust_banner,
    public_accuracy,
    public_banner,
)


def _qualified_banner() -> dict:
    return build_trust_banner(
        {"correct": 35, "wrong": 25, "expired": 5, "total": 70},
        watchdog={"warning": False},
    )


def _snap(banner: dict) -> dict:
    return {
        "engine_stats": {},
        "resolver_stats": {"accuracy": 0.453, "correct": 35, "wrong": 25},
        "watchdog": {},
        "trust_banner": banner,
        "recent": [],
    }


def test_public_accuracy_hides_value_when_under_review():
    assert public_accuracy(0.453, _qualified_banner()) is None


def test_public_accuracy_keeps_value_for_cold_banner():
    cold = build_trust_banner({"correct": 5, "wrong": 4, "expired": 0, "total": 9})
    assert public_accuracy(0.453, cold) == 0.453


def test_public_banner_nulls_accuracy_but_keeps_internal_copy():
    banner = _qualified_banner()
    out = public_banner(banner)
    assert out["accuracy"] is None
    assert out["ready"] is True
    assert banner["accuracy"] is not None  # internal dict is not mutated


def test_learning_metrics_payload_withholds_accuracy_under_review():
    metrics = routes._compute_learning_metrics(_snap(_qualified_banner()))
    assert metrics["accuracy"] is None
    assert metrics["trust_banner"]["accuracy"] is None


def test_learning_metrics_payload_keeps_accuracy_for_cold_banner():
    cold = build_trust_banner({"correct": 5, "wrong": 4, "expired": 0, "total": 9})
    metrics = routes._compute_learning_metrics(_snap(cold))
    assert metrics["accuracy"] == 0.453
