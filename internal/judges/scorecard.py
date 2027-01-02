"""Daily per-judge scorecard over the clean price record.

Reads the judges' own scoring functions and writes no learned weights and no
portfolio. The weights it reads never repair or save the soul map. Calls are frozen with the day's snapshot
and graded with it by ``internal.council.daily_record``.
"""

from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from internal.council import daily_record
from internal.judges.grading import judge_endorsed, judge_threshold

logger = logging.getLogger(__name__)

JUDGES = ("oracle", "echo", "pulse")
# A "very bad day" ends this far below the median subnet.
BAD_DAY_EXCESS_PCT = -8.0
WINDOWS: Tuple[Tuple[str, Optional[int]], ...] = (("7d", 7), ("30d", 30), ("all", None))
SERIES_DAYS = 60


def judge_calls(
    subnets: List[Dict[str, Any]], *, stats: Optional[Dict[str, Any]] = None
) -> List[daily_record.JudgeCall]:
    """One call per judge for each subnet; a subnet a judge fails on gets none.

    Each judge sees what it would see if the subnet were the day's pick: context
    and audit come from all of ``subnets``, and only priced ones get a call.
    Raises when the market context is unavailable, so no call is frozen on none.
    """
    from internal.council.pick_scheduler import _market_context
    from internal.council.red_team import audit_daily_pick
    from internal.council.scoring_context import enrich_scoring_market_context
    from internal.council.state_vector import (
        attach_council_prediction,
        score_subnet_for_day,
        unpack_score_learning_fields,
    )
    from internal.judges.tracker import evaluate_prediction
    from internal.learning.pick_horizon import day_horizon_hours

    # Read-only: the context carries the weights, and nothing here may repair or save them.
    # The judges weigh experts with the pick's effective weights, regime-adjusted as the pick
    # applies them. Before this change they used the unadjusted weights, so judge-v1 rows from
    # the earlier head are not comparable to these. The pick path also repairs a legacy
    # contrarian key, which this read-only path never does, so the two can differ while it is set.
    ctx = _market_context(subnets, read_only=True)
    if not ctx:
        raise RuntimeError("market context unavailable")
    if "weights" not in ctx:
        raise RuntimeError("market context has no weights")
    ctx = enrich_scoring_market_context(ctx)
    expert_weights = ctx["weights"]
    hours = day_horizon_hours()
    calls: List[daily_record.JudgeCall] = []
    failed = 0
    priced = [sn for sn in subnets if daily_record.current_price(sn) is not None]
    for sn in priced:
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
            mine = []
            for judge in JUDGES:
                value = float(verdicts[judge]["score"])
                mine.append(
                    daily_record.JudgeCall(
                        netuid=int(sn["netuid"]),
                        judge=judge,
                        score=value,
                        threshold=judge_threshold(judge),
                        passed=int(judge_endorsed(value, judge)),
                        direction=prediction["direction"],
                    )
                )
            calls.extend(mine)
        except Exception:
            failed += 1
            logger.debug("scorecard: no call for netuid=%s", sn.get("netuid"), exc_info=True)
    if stats is not None:
        stats.update(priced=len(priced), failed=failed)
    if failed:
        logger.warning("scorecard: no judge call for %d of %d subnets", failed, len(priced))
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


def _calendar(start: str, end: str) -> List[str]:
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    return [(first + timedelta(days=i)).isoformat() for i in range((last - first).days + 1)]


def report(
    *, path: Optional[str] = None, today: Optional[date] = None, now: Optional[datetime] = None
) -> Dict[str, Any]:
    """Counts and rolling results per judge. Empty until a day has been graded.

    Windows end on ``today`` (UTC), so a stalled capture shows as an empty window.
    """
    now = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
    today = today or now.date()
    path = path or daily_record.db_path()
    last_pass = daily_record.judge_pass_state()
    if not os.path.exists(path):
        # No record here (e.g. a web process without the worker's volume): say so,
        # rather than report empty windows that look like a stalled capture.
        return {
            "status": "unavailable",
            "reason": "no_daily_record_db",
            "grader_version": daily_record.JUDGE_GRADER_VERSION,
            "last_judge_pass": {**last_pass, "scope": "in_process"},
            "judges": {},
        }
    graded: List[Dict[str, Any]] = []
    first_day, days_saved = None, 0
    first_day = daily_record.first_clean_day(path=path)
    days_saved = daily_record.rows("SELECT COUNT(*) AS n FROM days", path=path)[0]["n"]
    graded = daily_record.rows(
        "SELECT j.day, j.judge, j.status, j.hit, c.passed, g.move_pct, g.excess_pct "
        "FROM judge_grades j "
        "JOIN judge_calls c ON c.day = j.day AND c.netuid = j.netuid AND c.judge = j.judge "
        "JOIN grades g ON g.day = j.day AND g.netuid = j.netuid "
        "WHERE j.grader_version = ? AND c.grader_version = j.grader_version AND j.day <= ?",
        (daily_record.JUDGE_GRADER_VERSION, today.isoformat()),
        path=path,
    )
    day_rows = (
        daily_record.rows(
            "SELECT day, judge_pass_status FROM days WHERE day <= ?", (today.isoformat(),), path=path
        )
        if os.path.exists(path)
        else []
    )
    first_saved = min((d["day"] for d in day_rows), default=None)
    # Days that actually have frozen calls. Taken from judge_calls, so a day captured before
    # the status column still counts when its calls exist.
    call_days = {
        r["day"] for r in daily_record.rows(
            "SELECT DISTINCT day FROM judge_calls WHERE day <= ? AND grader_version = ?",
            (today.isoformat(), daily_record.JUDGE_GRADER_VERSION),
            path=path,
        )
    } if os.path.exists(path) else set()
    captured_today = any(d["day"] == today.isoformat() for d in day_rows)
    # Today is closed once its capture window has passed, so a day that was never captured
    # shows as missing right away. Before that, today is not yet missing: the calendar ends
    # yesterday. A day later than the clock is never closed.
    closed = today < now.date() or (today == now.date() and now.time() >= daily_record.CAPTURE_UNTIL)
    end = today if (captured_today or closed) else today - timedelta(days=1)
    graded_days = sorted({r["day"] for r in graded if r["status"] == "graded"})
    judges = {}
    for judge in JUDGES:
        rows = [r for r in graded if r["judge"] == judge]
        scored = [r for r in rows if r["status"] == "graded"]
        windows = {}
        for name, length in WINDOWS:
            if length:
                start = (today - timedelta(days=length - 1)).isoformat()
            else:
                start = first_saved
            inside = [r for r in rows if start is None or r["day"] >= start]
            in_window = [d for d in day_rows if start is None or d["day"] >= start]
            status_of = {d["day"]: d["judge_pass_status"] for d in in_window}
            with_calls = [d for d in in_window if d["judge_pass_status"] in ("ok", "partial")]
            partial = [d for d in in_window if d["judge_pass_status"] == "partial"]
            # Every calendar day in the window that has no judge calls, including days never
            # captured. Missing days make the window incomplete, so its hit rate is withheld.
            calendar = _calendar(start, end.isoformat()) if start and start <= end.isoformat() else []
            missing = [day for day in calendar if day not in call_days]
            stats = _stats([r for r in inside if r["status"] == "graded"])
            # A partial day has some calls missing, so the window is not complete and its hit
            # rate is withheld, the same as a window with missing days.
            if missing or partial:
                stats["hit_rate"] = None
                stats["hit_rate_withheld"] = "missing days" if missing else "partial days"
            windows[name] = {
                "start_day": start,
                "end_day": end.isoformat(),
                **stats,
                "calls_ungraded": sum(r["status"] == "skipped" for r in inside),
                "coverage": {
                    "days": len(calendar),
                    "days_with_calls": len(with_calls),
                    "days_without_calls": sum(
                        1 for d in in_window
                        if d["judge_pass_status"] is not None
                        and d["judge_pass_status"] not in ("ok", "partial")
                    ),
                    "unrecorded": sum(1 for d in in_window if d["judge_pass_status"] is None),
                    "never_captured": sum(1 for day in calendar if day not in status_of),
                    "partial_days": len(partial),
                },
                "missing_days": missing,
                "complete": not missing and not partial,
                "partial_coverage": bool(partial),
            }
        judges[judge] = {"windows": windows, "daily": _by_day(scored)}
    return {
        "grader_version": daily_record.JUDGE_GRADER_VERSION,
        "first_clean_day": first_day,
        "days_saved": days_saved,
        "days_graded": len(graded_days),
        "last_graded_day": graded_days[-1] if graded_days else None,
        "bad_day_excess_pct": BAD_DAY_EXCESS_PCT,
        "last_judge_pass": {**last_pass, "scope": "in_process"},
        "judges": judges,
    }
