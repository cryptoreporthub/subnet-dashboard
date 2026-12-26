"""Tests for per-judge confidence weights (Oracle/Echo/Pulse learning loop)."""

import pytest

from internal.judges.subnet_judges import score_subnet
from internal.judges.weights import (
    DEFAULT_JUDGE_WEIGHTS,
    _LEARNING_MAX_WEIGHT,
    _LEARNING_MIN_WEIGHT,
    load_judge_weights,
    normalized_judge_weights,
    nudge_judge,
)
from internal.store.soul_map_io import read_soul_map, write_soul_map


def test_default_judge_weights_sum_to_one_and_match_hardcoded_mix():
    assert DEFAULT_JUDGE_WEIGHTS == {"oracle": 0.35, "echo": 0.30, "pulse": 0.35}
    assert sum(DEFAULT_JUDGE_WEIGHTS.values()) == 1.0


def test_judge_nudge_deltas_are_symmetric():
    """Asymmetric +0.02/−0.03 required ~60% win rate to stay flat (weight collapse)."""
    from internal.judges.weights import _LEARNING_DELTA_CORRECT, _LEARNING_DELTA_WRONG

    assert _LEARNING_DELTA_CORRECT == 0.02
    assert _LEARNING_DELTA_WRONG == -0.02
    assert _LEARNING_DELTA_CORRECT == -_LEARNING_DELTA_WRONG


def test_nudge_judge_fifty_fifty_stays_near_start(tmp_path):
    """At 50% win rate, symmetric deltas must not drift to the floor."""
    from internal.judges.weights import _LEARNING_DELTA_CORRECT, save_judge_weights

    soul_path = tmp_path / "soul_map.json"
    start = 1.0
    save_judge_weights(
        {"oracle": start, "echo": start, "pulse": start},
        path=str(soul_path),
    )
    for i in range(100):
        nudge_judge("oracle", i % 2 == 0, path=str(soul_path))
    after = load_judge_weights(path=str(soul_path))["oracle"]
    # 50 wins / 50 losses with ±0.02 cancel; allow rounding noise only
    assert abs(after - start) < 0.05
    assert after > _LEARNING_MIN_WEIGHT + abs(_LEARNING_DELTA_CORRECT)


def test_nudge_judge_emits_weight_change_trail(tmp_path, monkeypatch):
    emitted = []

    def _capture(expert, *, before, after, reason, correct=None, extra=None):
        emitted.append(
            {
                "expert": expert,
                "before": before,
                "after": after,
                "reason": reason,
                "correct": correct,
            }
        )

    monkeypatch.setattr("internal.learning.trail_bus.emit_weight_change", _capture)
    soul_path = tmp_path / "soul_map.json"
    before = load_judge_weights(path=str(soul_path))["echo"]
    after = nudge_judge("echo", True, path=str(soul_path))
    assert after == pytest.approx(before + 0.02)
    assert len(emitted) == 1
    assert emitted[0]["expert"] == "echo"
    assert emitted[0]["before"] == before
    assert emitted[0]["after"] == after
    assert emitted[0]["reason"] == "judge_pnl"
    assert emitted[0]["correct"] is True


def test_nudge_judge_skips_trail_when_clamped_unchanged(tmp_path, monkeypatch):
    from internal.judges.weights import save_judge_weights

    emitted = []
    monkeypatch.setattr(
        "internal.learning.trail_bus.emit_weight_change",
        lambda *a, **k: emitted.append(True),
    )
    soul_path = tmp_path / "soul_map.json"
    save_judge_weights(
        {"oracle": _LEARNING_MIN_WEIGHT, "echo": 1.0, "pulse": 1.0},
        path=str(soul_path),
    )
    after = nudge_judge("oracle", False, path=str(soul_path))
    assert after is None
    assert load_judge_weights(path=str(soul_path))["oracle"] == _LEARNING_MIN_WEIGHT
    assert emitted == []

def test_load_judge_weights_returns_defaults_when_key_missing(tmp_path):
    soul_path = tmp_path / "soul_map.json"
    write_soul_map(lambda blob: blob.update({"unrelated": 1}), path=str(soul_path))
    assert load_judge_weights(path=str(soul_path)) == DEFAULT_JUDGE_WEIGHTS

    missing = tmp_path / "missing.json"
    assert load_judge_weights(path=str(missing)) == DEFAULT_JUDGE_WEIGHTS


def test_nudge_judge_correct_increases_weight_within_bounds(tmp_path):
    soul_path = tmp_path / "soul_map.json"
    prev = load_judge_weights(path=str(soul_path))["oracle"]
    for _ in range(100):
        after = nudge_judge("oracle", True, path=str(soul_path))
        if after is None:
            assert prev == _LEARNING_MAX_WEIGHT
            assert load_judge_weights(path=str(soul_path))["oracle"] == prev
            continue
        assert after >= prev
        assert after <= _LEARNING_MAX_WEIGHT
        prev = after
    assert prev == _LEARNING_MAX_WEIGHT


def test_nudge_judge_wrong_decreases_weight_within_bounds(tmp_path):
    soul_path = tmp_path / "soul_map.json"
    prev = load_judge_weights(path=str(soul_path))["oracle"]
    for _ in range(100):
        after = nudge_judge("oracle", False, path=str(soul_path))
        if after is None:
            assert prev == _LEARNING_MIN_WEIGHT
            assert load_judge_weights(path=str(soul_path))["oracle"] == prev
            continue
        assert after <= prev
        assert after >= _LEARNING_MIN_WEIGHT
        prev = after
    assert prev == _LEARNING_MIN_WEIGHT


def test_nudge_judge_invalid_name_returns_none(tmp_path):
    soul_path = tmp_path / "soul_map.json"
    write_soul_map(lambda blob: blob.update({"seed": True}), path=str(soul_path))
    result = nudge_judge("nonexistent", True, path=str(soul_path))
    assert result is None
    data = read_soul_map(str(soul_path))
    assert "judge_weights" not in data
    assert data.get("seed") is True


def test_nudge_judge_preserves_unrelated_soul_map_keys(tmp_path):
    soul_path = tmp_path / "soul_map.json"
    write_soul_map(
        lambda blob: blob.update({"some_other_key": {"foo": 1}}),
        path=str(soul_path),
    )
    nudge_judge("echo", True, path=str(soul_path))
    data = read_soul_map(str(soul_path))
    assert data.get("some_other_key") == {"foo": 1}
    assert "judge_weights" in data


def test_normalized_judge_weights_sums_to_one(tmp_path):
    soul_path = tmp_path / "soul_map.json"
    nudge_judge("oracle", True, path=str(soul_path))
    nudge_judge("oracle", True, path=str(soul_path))
    nudge_judge("pulse", False, path=str(soul_path))
    normed = normalized_judge_weights(path=str(soul_path))
    assert abs(sum(normed.values()) - 1.0) < 1e-9


@pytest.fixture
def _mock_judge_scores(monkeypatch):
    """Fixed per-judge scores for consensus tests."""
    monkeypatch.setattr(
        "internal.judges.subnet_judges.ORACLE.evaluate",
        lambda *_a, **_k: {"score": 0.8, "confidence": 0.7},
    )
    monkeypatch.setattr(
        "internal.judges.subnet_judges.ECHO.evaluate",
        lambda *_a, **_k: {"score": 0.5, "confidence": 0.6},
    )
    monkeypatch.setattr(
        "internal.judges.subnet_judges.PULSE.evaluate",
        lambda *_a, **_k: {"score": 0.2, "confidence": 0.4},
    )


@pytest.mark.parametrize("exclude", [None, ""])
def test_score_subnet_consensus_default_weights_when_judge_weights_absent(
    monkeypatch, tmp_path, _mock_judge_scores, exclude
):
    # Default excludes Echo from consensus (2026-10-12); JUDGE_CONSENSUS_EXCLUDE="" restores the 3-way blend.
    if exclude is not None:
        monkeypatch.setenv("JUDGE_CONSENSUS_EXCLUDE", exclude)
    else:
        monkeypatch.delenv("JUDGE_CONSENSUS_EXCLUDE", raising=False)
    soul_path = tmp_path / "soul_map.json"
    monkeypatch.setattr("internal.judges.weights.SOUL_MAP_PATH", str(soul_path))

    subnet = {
        "netuid": 10,
        "name": "WeightsAbsent",
        "price": 10.0,
        "apy": 0.5,
        "emission": 100.0,
        "stake": 1000.0,
        "volume": 500000.0,
        "price_change_24h": 5.0,
        "social_mentions": 10,
        "social_sentiment": 0.6,
    }
    result = score_subnet(10, subnet)

    oracle_score, echo_score, pulse_score = 0.8, 0.5, 0.2
    oracle_conf, echo_conf, pulse_conf = 0.7, 0.6, 0.4
    w = {"oracle": 0.35, "echo": 0.0 if exclude is None else 0.30, "pulse": 0.35}
    total = sum(w.values())
    expected_score = (
        oracle_score * w["oracle"] + echo_score * w["echo"] + pulse_score * w["pulse"]
    ) / total
    expected_conf = (
        oracle_conf * w["oracle"] + echo_conf * w["echo"] + pulse_conf * w["pulse"]
    ) / total
    assert result["consensus"]["score"] == pytest.approx(round(expected_score, 4))
    assert result["consensus"]["confidence"] == pytest.approx(round(expected_conf, 4))


def test_score_subnet_consensus_reflects_nudged_weights(
    monkeypatch, tmp_path, _mock_judge_scores
):
    soul_path = tmp_path / "soul_map.json"
    monkeypatch.setattr("internal.judges.weights.SOUL_MAP_PATH", str(soul_path))

    subnet = {
        "netuid": 11,
        "name": "WeightsNudged",
        "price": 10.0,
        "apy": 0.5,
        "emission": 100.0,
        "stake": 1000.0,
        "volume": 500000.0,
        "price_change_24h": 5.0,
        "social_mentions": 10,
        "social_sentiment": 0.6,
    }
    baseline = score_subnet(11, subnet)
    old_consensus = baseline["consensus"]["score"]
    oracle_score = 0.8

    for _ in range(20):
        nudge_judge("oracle", True, path=str(soul_path))
    for _ in range(20):
        nudge_judge("pulse", False, path=str(soul_path))

    nudged = score_subnet(11, subnet)
    new_consensus = nudged["consensus"]["score"]

    assert abs(new_consensus - oracle_score) < abs(old_consensus - oracle_score)
    assert new_consensus > old_consensus


def test_tracker_on_prediction_resolved_nudges_all_three_judges_independently(
    monkeypatch, tmp_path
):
    from internal.judges import judges as judges_mod
    from internal.judges.tracker import on_prediction_resolved

    soul_path = tmp_path / "soul_map.json"
    monkeypatch.setattr("internal.judges.weights.SOUL_MAP_PATH", str(soul_path))

    before = load_judge_weights(path=str(soul_path))

    def _close(_prediction, actual_pct=None, outcome=None):
        return {"pnl_pct": 1.0}

    monkeypatch.setattr(judges_mod.ORACLE, "close_position", _close)
    monkeypatch.setattr(judges_mod.ECHO, "close_position", _close)
    monkeypatch.setattr(judges_mod.PULSE, "close_position", _close)
    monkeypatch.setattr(judges_mod.ORACLE, "record_postmortem", lambda *a, **k: None)
    monkeypatch.setattr(judges_mod.ECHO, "record_postmortem", lambda *a, **k: None)
    monkeypatch.setattr(judges_mod.PULSE, "record_postmortem", lambda *a, **k: None)

    # Council miss (down move); Echo abstains (good), Oracle/Pulse endorse (bad).
    prediction = {
        "id": "judge-weight-test",
        "direction": "up",
        "correct": False,
        "outcome": "miss",
        "reference_price": 10.0,
        "resolved_price": 9.0,
        "judge_scores_at_creation": {
            "oracle": {"score": 0.8},
            "echo": {"score": 0.45},
            "pulse": {"score": 0.6},
        },
    }
    on_prediction_resolved(prediction)

    after = load_judge_weights(path=str(soul_path))
    assert after["oracle"] < before["oracle"]
    assert after["echo"] > before["echo"]
    assert after["pulse"] < before["pulse"]


def test_tracker_same_pnl_diverges_on_selective_grading(monkeypatch, tmp_path):
    from internal.judges import judges as judges_mod
    from internal.judges.tracker import on_prediction_resolved

    soul_path = tmp_path / "soul_map.json"
    monkeypatch.setattr("internal.judges.weights.SOUL_MAP_PATH", str(soul_path))
    before = load_judge_weights(path=str(soul_path))

    def _close(_prediction, actual_pct=None, outcome=None):
        return {"pnl_pct": 5.0}

    for judge in (judges_mod.ORACLE, judges_mod.ECHO, judges_mod.PULSE):
        monkeypatch.setattr(judge, "close_position", _close)
        monkeypatch.setattr(judge, "record_postmortem", lambda *a, **k: None)

    prediction = {
        "id": "same-pnl-diverge",
        "direction": "up",
        "correct": True,
        "outcome": "hit",
        "actual_pct": 5.0,
        "judge_scores_at_creation": {
            "oracle": {"score": 0.9},
            "echo": {"score": 0.4},
            "pulse": {"score": 0.7},
        },
    }
    on_prediction_resolved(prediction)

    after = load_judge_weights(path=str(soul_path))
    assert after["oracle"] > before["oracle"]
    assert after["echo"] < before["echo"]
    assert after["pulse"] > before["pulse"]


def test_tracker_can_skip_historical_judge_nudges(monkeypatch):
    from internal.judges import judges as judges_mod
    from internal.judges import weights as weights_mod
    from internal.judges.tracker import on_prediction_resolved

    calls = []
    monkeypatch.setattr(weights_mod, "nudge_judge", lambda *args, **kwargs: calls.append(args))
    for judge in (judges_mod.ORACLE, judges_mod.ECHO, judges_mod.PULSE):
        monkeypatch.setattr(
            judge,
            "close_position",
            lambda _prediction, actual_pct=None, outcome=None: {"pnl_pct": 1.0},
        )
        monkeypatch.setattr(judge, "record_postmortem", lambda *a, **k: None)

    on_prediction_resolved(
        {
            "direction": "up",
            "correct": True,
            "outcome": "hit",
            "reference_price": 100.0,
            "resolved_price": 101.0,
        },
        apply_judge_nudge=False,
    )
    assert calls == []


def test_learning_stats_exposes_judge_weights():
    from fastapi.testclient import TestClient

    from server import app

    resp = TestClient(app).get("/api/learning/stats")
    assert resp.status_code == 200
    jw = resp.json()["data"]["judge_weights"]
    assert set(jw) == {"oracle", "echo", "pulse"}
    assert all(isinstance(v, (int, float)) for v in jw.values())
    assert abs(sum(jw.values()) - 1.0) < 1e-6


def test_learning_stats_exposes_judge_and_council_last5():
    from fastapi.testclient import TestClient

    from server import app

    resp = TestClient(app).get("/api/learning/stats")
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert "judge_weight_deltas" in data
    assert isinstance(data["judge_weight_deltas"], dict)
    assert "judge_last5" in data
    assert "council_last5" in data
    assert set(data["judge_last5"]) == {"oracle", "echo", "pulse"}
    for ticks in data["judge_last5"].values():
        assert isinstance(ticks, list)
        assert len(ticks) == 5
    assert isinstance(data["council_last5"], list)
    assert len(data["council_last5"]) == 5


def test_build_last5_from_resolved_pads_and_filters():
    from internal.learning.routes import _build_last5_from_resolved

    payload = {
        "resolved": [
            {
                "outcome": "hit",
                "correct": True,
                "judge_scores_at_creation": {"oracle": {"score": 0.9}, "echo": {"score": 0.2}},
            },
            {
                "outcome": "miss",
                "correct": False,
                "judge_scores_at_creation": {"echo": {"score": 0.8}, "oracle": {"score": 0.1}},
            },
            {"outcome": "duplicate", "correct": True},
            {"outcome": "hit", "correct": True, "shadow": True},
        ]
    }
    out = _build_last5_from_resolved(payload)
    assert out["council_last5"] == [None, None, None, True, False]
    # oracle: endorsed the hit (0.9 >= 0.55) right; abstained the miss (0.1) right
    assert out["judge_last5"]["oracle"] == [None, None, None, True, True]
    # echo: abstained the hit (0.2 < 0.5) wrong; endorsed the miss (0.8) wrong
    assert out["judge_last5"]["echo"] == [None, None, None, False, False]
    # pulse: no scores recorded -> no ticks
    assert out["judge_last5"]["pulse"] == [None, None, None, None, None]


def test_build_last5_includes_shadow_records_with_real_attribution():
    """Shadow/counterfactual replays carry the only genuine judge calls; their
    graded outcomes count for per-judge ticks (but never for council ticks)."""
    from internal.learning.routes import _build_last5_from_resolved

    payload = {
        "resolved": [
            {"outcome": "hit", "correct": True},
            {
                "outcome": "hit",
                "correct": True,
                "shadow": True,
                "counterfactual": True,
                "judge_scores_at_creation": {"pulse": {"score": 0.4}},
            },
            {
                "outcome": "miss",
                "correct": False,
                "shadow": True,
                "judge_scores_at_creation": {"pulse": {"score": 0.3}},
            },
        ]
    }
    out = _build_last5_from_resolved(payload)
    # council ignores shadow replays entirely
    assert out["council_last5"] == [None, None, None, None, True]
    # pulse abstained both (0.4/0.3 < 0.55): bad abstain on hit, good on miss
    assert out["judge_last5"]["pulse"] == [None, None, None, False, True]


def test_judge_last5_excludes_retracted_shadow():
    from internal.learning.routes import _build_last5_from_resolved

    payload = {
        "resolved": [
            {
                "outcome": "hit",
                "correct": True,
                "judge_scores_at_creation": {
                    "oracle": {"score": 0.9},
                    "echo": {"score": 0.9},
                    "pulse": {"score": 0.9},
                },
            },
            {
                "outcome": "miss",
                "correct": False,
                "shadow": True,
                "shadow_reason": "retracted",
                "judge_scores_at_creation": {
                    "oracle": {"score": 0.9},
                    "echo": {"score": 0.9},
                    "pulse": {"score": 0.9},
                },
            },
        ]
    }
    out = _build_last5_from_resolved(payload)
    assert out["council_last5"] == [None, None, None, None, True]
    for judge in ("oracle", "echo", "pulse"):
        assert out["judge_last5"][judge] == [None, None, None, None, True]
