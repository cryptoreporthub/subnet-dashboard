"""Per-judge (Oracle/Echo/Pulse) confidence weights.

Closes the judges learning loop: each judge's selective endorsement grade
(score gate vs council outcome) nudges its own weight, read back into the
consensus blend in subnet_judges.py.
"""

import logging
import os
from typing import Any, Dict, Optional

from internal.learning.freeze import learning_frozen, log_skip

logger = logging.getLogger(__name__)

SOUL_MAP_PATH = os.path.join("data", "soul_map.json")

DEFAULT_JUDGE_WEIGHTS: Dict[str, float] = {
    "oracle": 0.35,
    "echo": 0.30,
    "pulse": 0.35,
}

# Symmetric steps — asymmetric +0.02/−0.03 required ~60% win rate just to stay
# flat and collapsed all three judges to the floor (equal 33% after normalize).
# See docs/sciweave-answers-phase-j.md Q5.
_LEARNING_DELTA_CORRECT = 0.02
_LEARNING_DELTA_WRONG = -0.02
_LEARNING_MIN_WEIGHT = 0.1
_LEARNING_MAX_WEIGHT = 2.0


def normalize_judge_weights(raw: Any) -> Dict[str, float]:
    out = dict(DEFAULT_JUDGE_WEIGHTS)
    if not isinstance(raw, dict):
        return out
    for key in DEFAULT_JUDGE_WEIGHTS:
        if key in raw:
            try:
                out[key] = float(raw[key])
            except (TypeError, ValueError):
                pass
    return out


def load_judge_weights(path: Optional[str] = None) -> Dict[str, float]:
    from internal.store.soul_map_io import read_soul_map

    resolved = path or SOUL_MAP_PATH
    data = read_soul_map(resolved)
    return normalize_judge_weights(data.get("judge_weights"))


def save_judge_weights(weights: Dict[str, float], path: Optional[str] = None) -> bool:
    if learning_frozen():
        log_skip("save_judge_weights", "judge_weights", path or SOUL_MAP_PATH)
        return False
    from internal.store.soul_map_io import WriteOutcome, write_soul_map

    canonical = normalize_judge_weights(weights)
    rounded = {k: round(float(v), 4) for k, v in canonical.items()}

    def _mutate(blob: Dict[str, Any]) -> None:
        blob["judge_weights"] = rounded

    result = write_soul_map(
        _mutate, path=path or SOUL_MAP_PATH, raise_on_lock_timeout=False
    )
    return result.outcome in (WriteOutcome.APPLIED, WriteOutcome.DECLINED)


def nudge_judge(
    judge_name: Optional[str],
    correct: bool,
    path: Optional[str] = None,
    *,
    delta_correct: Optional[float] = None,
    delta_wrong: Optional[float] = None,
    scale: float = 1.0,
    actual_pct: Optional[float] = None,
    extra: Optional[Dict[str, Any]] = None,
    raise_on_refused: bool = False,
) -> Optional[float]:
    """Nudge one judge weight. A clamped no-op (DECLINED) returns None. A refused write
    returns None, or raises ``SoulMapWriteRefused`` with ``raise_on_refused``."""
    if not judge_name or judge_name not in DEFAULT_JUDGE_WEIGHTS:
        return None
    resolved_path = path or SOUL_MAP_PATH
    if learning_frozen():
        log_skip("nudge_judge", judge_name, resolved_path)
        return None
    from internal.store.soul_map_io import WriteOutcome, write_soul_map

    move_scale = max(0.0, float(scale))
    base = (
        (delta_correct if delta_correct is not None else _LEARNING_DELTA_CORRECT)
        if correct
        else (delta_wrong if delta_wrong is not None else _LEARNING_DELTA_WRONG)
    )
    delta = round(base * move_scale, 4)
    updated: Dict[str, float] = {}

    def _mutate(blob: Dict[str, Any]) -> None:
        weights = normalize_judge_weights(blob.get("judge_weights"))
        before = weights[judge_name]
        after = round(max(_LEARNING_MIN_WEIGHT, min(_LEARNING_MAX_WEIGHT, before + delta)), 4)
        weights[judge_name] = after
        blob["judge_weights"] = weights
        updated.update(before=before, after=after)

    result = write_soul_map(_mutate, path=resolved_path, raise_on_lock_timeout=False)
    if result.outcome is WriteOutcome.DECLINED:
        return None
    if result.outcome is not WriteOutcome.APPLIED:
        logger.warning("nudge_judge refused judge=%s outcome=%s", judge_name, result.outcome)
        if raise_on_refused:
            from internal.council.weights import SoulMapWriteRefused

            raise SoulMapWriteRefused(f"judge weight nudge refused: {result.outcome.value}")
        return None
    before, after = updated["before"], updated["after"]
    if after != before:
        try:
            from internal.learning.trail_bus import emit_weight_change

            emit_weight_change(
                judge_name,
                before=before,
                after=after,
                reason="judge_pnl",
                correct=correct,
                extra={
                    "scale": move_scale,
                    "actual_pct": actual_pct,
                    **(extra or {}),
                },
            )
        except Exception:
            logger.exception("nudge_judge: emit_weight_change failed")
    return after


def normalized_judge_weights(path: Optional[str] = None) -> Dict[str, float]:
    weights = load_judge_weights(path)
    total = sum(weights.values())
    if not total or total <= 0:
        return dict(DEFAULT_JUDGE_WEIGHTS)
    return {k: v / total for k, v in weights.items()}


# Judges kept out of the consensus blend, verdict and agreement. Echo is excluded
# by the 2026-10-12 "Judge Layer Rebuild Decisions" (reversible): its score
# predicts returns worse than chance (AUC 0.40, 95% CI 0.34-0.47). The judge is
# still scored, graded and nudged, so it can earn its way back. Set
# JUDGE_CONSENSUS_EXCLUDE to a comma list to change it; empty re-enables all.
DEFAULT_CONSENSUS_EXCLUDED = "echo"


def consensus_excluded_judges() -> frozenset:
    raw = os.environ.get("JUDGE_CONSENSUS_EXCLUDE", DEFAULT_CONSENSUS_EXCLUDED)
    return frozenset(
        n for n in (p.strip().lower() for p in raw.split(",")) if n in DEFAULT_JUDGE_WEIGHTS
    )


def consensus_judge_weights(path: Optional[str] = None) -> Dict[str, float]:
    """Learned weights with excluded judges at 0, renormalised to sum to 1."""
    excluded = consensus_excluded_judges()
    learned = normalized_judge_weights(path)
    masked = {k: (0.0 if k in excluded else v) for k, v in learned.items()}
    total = sum(masked.values())
    if total <= 0:
        masked = {k: (0.0 if k in excluded else v) for k, v in DEFAULT_JUDGE_WEIGHTS.items()}
        total = sum(masked.values())
    if total <= 0:
        return dict(DEFAULT_JUDGE_WEIGHTS)
    return {k: v / total for k, v in masked.items()}
