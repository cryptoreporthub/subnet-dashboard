"""A scoring pass reads scenario memory once, not once per subnet."""

from __future__ import annotations

import json

import pytest

from internal.council import scenario_memory
from internal.council.hourly_pick import clear_hourly_pick_cache, select_hourly_pick
from internal.council.state_vector import score_subnet_for_hour

SUBNETS = [
    {"netuid": n, "name": f"Subnet {n}", "price": 0.05, "price_change_24h": n % 9 - 4,
     "volume": 1000.0 * n, "market_cap": 1e5 * n, "emission": 1.2}
    for n in range(1, 13)
]


@pytest.fixture
def loads(tmp_path, monkeypatch):
    """Subnet 1 won every time, the rest lost. Returns one entry per read of the file."""
    path = tmp_path / "scenario_memory.json"
    rows = [
        {"features": {"netuid": n}, "outcome": "correct" if n == 1 else "wrong"}
        for n in range(1, 13) for _ in range(3)
    ]
    path.write_text(json.dumps({"scenarios": rows}))
    monkeypatch.setattr(scenario_memory, "SCENARIO_MEMORY_PATH", str(path))
    seen, real = [], scenario_memory._load
    monkeypatch.setattr(scenario_memory, "_load", lambda *a: seen.append(1) or real(*a))
    clear_hourly_pick_cache()
    yield seen
    clear_hourly_pick_cache()


def test_hour_pick_reads_scenario_memory_once(loads):
    pick = select_hourly_pick(SUBNETS, {"weights": {}}, feed_source="live")
    assert len(loads) == 1
    best = next(sn for sn in SUBNETS if sn["netuid"] == pick["subnet"]["netuid"])
    assert pick["score"] == score_subnet_for_hour(best, {"weights": {}})["total_score"]


def test_signal_pass_reads_scenario_memory_once(loads, monkeypatch):
    from internal.signals import pipeline

    monkeypatch.setattr(pipeline, "load_subnets", lambda: SUBNETS)
    out = pipeline.generate_signals(persist=False)
    assert len(loads) == 1
    alone = [pipeline.build_signal(sn, pipeline._market_context())["total_score"] for sn in SUBNETS]
    assert [row["total_score"] for row in out["signals"]] == alone
    assert None not in alone