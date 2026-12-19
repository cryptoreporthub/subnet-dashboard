"""Keep PR-C1 council_ledger tests off repo ``data/`` files."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict

from internal.council import daily_pick_engine as dpe
from internal.judges import portfolios
from internal.learning import predictions_store


def isolate_ledger_data_paths(tmp_path: Path, monkeypatch) -> Dict[str, str]:
    """Pin daily picks, predictions, and judge portfolios under ``tmp_path``."""
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    preds = data / "predictions.json"
    preds.write_text(json.dumps({"predictions": [], "resolved": [], "stats": {}}), encoding="utf-8")
    picks = data / "daily_picks.json"
    picks.write_text("[]", encoding="utf-8")
    pf = data / "judge_portfolios.json"
    pf.write_text(
        json.dumps(
            {
                "oracle": {"open_positions": [], "closed_positions": [], "summary": {}},
                "echo": {"open_positions": [], "closed_positions": [], "summary": {}},
                "pulse": {"open_positions": [], "closed_positions": [], "summary": {}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("DAILY_PICKS_PATH", str(picks))
    monkeypatch.setattr(dpe, "DAILY_PICKS_PATH", str(picks))
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(preds))
    monkeypatch.setattr(portfolios, "PORTFOLIOS_PATH", str(pf))
    return {
        "predictions": str(preds),
        "picks": str(picks),
        "portfolios": str(pf),
    }