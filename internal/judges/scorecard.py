"""Daily per-judge scorecard over the clean price record.

Reads the judges' own scoring functions and changes nothing they use: no
weight, portfolio or ledger write. Calls are frozen with the day's snapshot
and graded with it by ``internal.council.daily_record``.
"""

from __future__ import annotations

import logging
import os
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

from internal.council import daily_record
from internal.judges.grading import judge_endorsed, judge_threshold

logger = logging.getLogger(__name__)

JUDGES = ("oracle", "echo", "pulse")
# A "very bad day" ends this far below the median subnet.
BAD_DAY_EXCESS_PCT = -8.0
WINDOWS: Tuple[Tuple[str, Optional[int]], ...] = (("7d", 7), ("30d", 30), ("all", None))
SERIES_DAYS = 60


def judge_calls(subnets: List[Dict[str, Any]]) -> List[tuple]:
    """``(netuid, judge, score, threshold, passed, direction)`` for each subnet.

    Each judge sees what it would see if the subnet were the day's pick.
    """
    from internal.council.daily_pick import _weights_for_context
    from internal.council.pick_scheduler import _market_context
    from internal.council.red_team import audit_daily_pick
    from internal.council.scoring_context import enrich_scoring_market_context
    from internal.council.state_vector import (
        attach_council_prediction,
        score_subnet_for_day,
        unpack_score_learning_fields,
    )
    from internal.council.weights import load_weights
    from internal.judges.tracker import evaluate_prediction
    from internal.learning.pick_horizon import day_horizon_hours

    ctx = _market_context(subnets)
    ctx.setdefault("weights", _weights_for_context(ctx))
    ctx = enrich_scoring_market_context(ctx)
    expert_weights = load_weights()
    hours = day_horizon_hours()
    calls: List[tuple] = []
    failed = 0
    for sn in subnets:
        try:
            score = score_subnet_for_day(sn, ctx)
            audit = audit_daily_pick({**sn, "confidence": score["confidence"]}, subnets)
            prediction = attach_council_prediction(
                sn, score, audit["adjusted_confidence"], horizon_type="day", horizon_hours=hours
            )
            verdicts = evaluate_prediction(
                prediction,
                signal_impact=unpack_score_learning_fields(score)["signal_impact"],
                subnet=sn,
                expert_weights=expert_weights,
            )
            for judge in JUDGES:
                value = float(verdicts[judge]["score"])
                calls.append(
                    (
                        int(sn["netuid"]), judge, value, judge_threshold(judge),
                        int(judge_endorsed(value, judge)), prediction["direction"],
                    )
                )
        except Exception:
            failed += 1
            logger.debug("scorecard: no call for netuid=%s", sn.get("netuid"), exc_info=True)
    if failed:
        logger.warning("scorecard: no judge call for %d of %d subnets", failed, len(subnets))
    return calls


def _group(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    n = len(rows)
    if not n:
        return {"n": 0, "mean_excess_pct": None, "up_rate": None, "bad_day_rate": None}
    return {
        "n": n,
        "mean_excess_pct": round(sum(r["excess_pct"] for r in rows) / n, 4),
        "up_rate": round(sum(r["move_pct"] > 0 for r in rows) / n, 4),
        "bad_day_rate": round(sum(r["excess_pct"] <= BAD_DAY_EXCESS_PCT for r in rows) / n, 4),
    }


def _stats(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    hits = sum(r["hit"] for r in rows)
    return {
        "calls": len(rows),
        "hits": hits,
        "misses": len(rows) - hits,
        "hit_rate": round(hits / len(rows), 4) if rows else None,
        "passed": _group([r for r in rows if r["passed"]]),
        "flagged": _group([r for r in rows if not r["passed"]]),
    }


def _by_day(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    days: Dict[str, List[int]] = {}
    for r in rows:
        days.setdefault(r["day"], []).append(r["hit"])
    return [
        {"day": day, "calls": len(hits), "hits": sum(hits)}
        for day, hits in sorted(days.items())[-SERIES_DAYS:]
    ]


def report(*, path: Optional[str] = None) -> Dict[str, Any]:
    """Counts and rolling results per judge. Empty until a day has been graded."""
    path = path or daily_record.db_path()
    graded: List[Dict[str, Any]] = []
    first_day, days_saved = None, 0
    if os.path.exists(path):
        first_day = daily_record.first_clean_day(path=path)
        days_saved = daily_record.rows("SELECT COUNT(*) AS n FROM days", path=path)[0]["n"]
        graded = daily_record.rows(
            "SELECT j.day, j.judge, j.hit, c.passed, g.move_pct, g.excess_pct "
            "FROM judge_grades j "
            "JOIN judge_calls c ON c.day = j.day AND c.netuid = j.netuid AND c.judge = j.judge "
            "JOIN grades g ON g.day = j.day AND g.netuid = j.netuid "
            "WHERE j.grader_version = ?",
            (daily_record.JUDGE_GRADER_VERSION,),
            path=path,
        )
    days = sorted({r["day"] for r in graded})
    judges = {}
    for judge in JUDGES:
        rows = [r for r in graded if r["judge"] == judge]
        windows = {}
        for name, length in WINDOWS:
            since = ""
            if length and days:
                since = (date.fromisoformat(days[-1]) - timedelta(days=length - 1)).isoformat()
            windows[name] = _stats([r for r in rows if r["day"] >= since])
        judges[judge] = {"windows": windows, "daily": _by_day(rows)}
    return {
        "grader_version": daily_record.JUDGE_GRADER_VERSION,
        "first_clean_day": first_day,
        "days_saved": days_saved,
        "days_graded": len(days),
        "last_graded_day": days[-1] if days else None,
        "bad_day_excess_pct": BAD_DAY_EXCESS_PCT,
        "judges": judges,
    }
