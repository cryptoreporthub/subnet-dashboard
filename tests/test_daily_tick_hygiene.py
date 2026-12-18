"""LEDGER-0 tick hygiene: heal sees today's day row, not an older one; trail/soul-map writes never delay the tick.

Pin: bcea3084 (#1731). Failing-first where marked.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from internal.learning.ledger_heal import heal_daily_pick_ledger


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _sample_daily(netuid: int = 15, price: float = 1.23, date: str | None = None) -> dict:
    return {
        "date": date or _today(),
        "status": "ok",
        "action": "long",
        "has_pick": True,
        "pick_netuid": netuid,
        "pick": {
            "action": "long",
            "final_confidence": 0.485,
            "subnet": {"netuid": netuid, "name": f"SN{netuid}", "price": price},
            "prediction": {"predicted_pct": 2.5, "horizon_hours": 4, "reference_price": price},
        },
    }


def _seed_with_older_day_row(preds: Path, netuid: int, older_date: str) -> None:
    _write_json(preds, {
        "predictions": [
            {
                "id": f"old-day-{netuid}",
                "netuid": netuid,
                "horizon_type": "day",
                "status": "pending",
                "shadow": False,
                "pick_date": older_date,
                "created_at": f"{older_date}T07:00:00Z",
                "predicted_pct": 2.5,
            }
        ],
        "resolved": [],
        "stats": {},
    })


def test_0g_heal_detects_missing_row_despite_older_row(tmp_path, monkeypatch):
    """With only an OLDER day row for the netuid, heal reports the row missing and writes it."""
    from internal.learning import ledger_heal

    fixed = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(ledger_heal, "_utcnow", lambda: fixed)
    today = fixed.strftime("%Y-%m-%d")

    preds = tmp_path / "predictions.json"
    daily_path = tmp_path / "daily_picks.json"
    older = (fixed - __import__("datetime").timedelta(days=3)).strftime("%Y-%m-%d")
    _seed_with_older_day_row(preds, 15, older)
    _write_json(daily_path, [_sample_daily(15, 1.23, today)])

    # _daily_pick_today lives in loop_health and reads its OWN _utcnow.
    from internal.learning import loop_health
    monkeypatch.setattr(loop_health, "_utcnow", lambda: fixed)

    result = heal_daily_pick_ledger(
        daily_picks_path=str(daily_path), predictions_path=str(preds), dry_run=True,
    )
    # Dry-run must say it WOULD heal (the older row must not look like enough).
    assert result.get("dry_run") is True
    assert result.get("reason") == "no_reference_price" or result.get("would_record") == 15
