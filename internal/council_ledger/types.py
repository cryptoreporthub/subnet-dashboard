"""Frozen types for the council decision ledger (PR-A, no runtime wiring)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Optional

DecisionKind = Literal[
    "published_long",
    "model_hold",
    "data_hold",
    "scheduler_hold",
    "retraction",
]

TerminalDecisionKind = Literal["published_long", "model_hold"]

AttemptOutcome = Literal[
    "started",
    "committed",
    "data_hold",
    "error",
    "refused_terminal",
    "cancelled",
]

GradeStatus = Literal["hit", "miss", "undetermined", "ungradeable"]


@dataclass(frozen=True)
class DailyDecisionRow:
    pick_date_utc: str
    seq: int
    kind: DecisionKind
    build_id: Optional[str]
    netuid: Optional[int]
    decision_id: str
    retracted_at: Optional[str] = None


@dataclass(frozen=True)
class RecordSchedulerHoldResult:
    recorded: bool
    decision: Optional[DailyDecisionRow]
    reason: str = ""


@dataclass(frozen=True)
class CommitBuildResult:
    ok: bool
    outcome: AttemptOutcome
    decision: Optional[DailyDecisionRow] = None
    error: Optional[str] = None


@dataclass(frozen=True)
class CleanStats:
    correct: int
    wrong: int
    pending: int
    total: int
    accuracy: float
    clean_correct: int
    clean_wrong: int
    clean_pending: int
    clean_total: int
    clean_accuracy: float
    ungradeable_pick_days: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "correct": self.correct,
            "wrong": self.wrong,
            "pending": self.pending,
            "total": self.total,
            "accuracy": self.accuracy,
            "clean_correct": self.clean_correct,
            "clean_wrong": self.clean_wrong,
            "clean_pending": self.clean_pending,
            "clean_total": self.clean_total,
            "clean_accuracy": self.clean_accuracy,
            "ungradeable_pick_days": self.ungradeable_pick_days,
        }


@dataclass(frozen=True)
class ExpertIC:
    expert: str
    ic: float
    n: int


@dataclass(frozen=True)
class ScoringSnapshot:
    """Frozen external inputs for one daily scoring pass (PR-B boundary)."""

    subnets: tuple[dict[str, Any], ...]
    as_of: str
    market_context: dict[str, Any]
    feed_source_raw: str
    snapshot_status: str
    snapshot_degraded: bool
    snapshot_resolved_at: Optional[str]
    publish_gate: float
    resolver_hit_rate: Optional[float]
    weights_raw: dict[str, float]
    weights_applied: dict[str, float]
    signal_weights: dict[str, float]
    impact_strength: float
    day_horizon_hours: int
    red_team_max_haircut: float
    code_sha: Optional[str] = None
    weights_digest: Optional[str] = None
    scorer_digest: Optional[str] = None
    input_hash: Optional[str] = None
    # Replay freeze (PR-C1): pure scorer must not re-read these from disk/env.
    pump_overlay_alpha: Optional[float] = None
    pump_ladder_state: Optional[dict[str, Any]] = None
    telegram_calibration_config: Optional[dict[str, Any]] = None
    soul_map_dispositions_by_netuid: Optional[dict[str, Any]] = None


@dataclass(frozen=True)
class OutcomeGrade:
    grade_status: GradeStatus
    return_pct: Optional[float]
    universe_median_low: Optional[float]
    universe_median_high: Optional[float]
    excess_return_low: Optional[float]
    excess_return_high: Optional[float]
    ungradeable_reason: Optional[str] = None
    entry_lag_s: Optional[float] = None
