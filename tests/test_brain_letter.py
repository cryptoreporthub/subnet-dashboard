"""§21 L11 — brain letter (RF-2 honest accuracy)."""

from internal.learning.trust_stats import build_trust_banner
from internal.letter.brain_letter import build_brain_letter, _outlook_sentence


def test_brain_letter_uses_trust_banner_not_hardcoded(monkeypatch):
    monkeypatch.setattr(
        "internal.letter.brain_letter._today_pick_block",
        lambda: {
            "date": "2026-07-16",
            "action": "HOLD",
            "published": False,
            "name": None,
            "why": "Gate pending",
            "driver_card": None,
            "outlook": "No sized call this window — watching the desk into resolve.",
        },
    )
    monkeypatch.setattr(
        "internal.letter.brain_letter._trust_block",
        lambda: {
            "trust_banner": build_trust_banner(
                {"correct": 15, "wrong": 19, "expired": 16, "total": 50}
            ),
            "brain_ui_ready": False,
            "watchdog": {"warning": True, "reason": "high expired rate"},
        },
    )
    monkeypatch.setattr(
        "internal.letter.brain_letter._working_block",
        lambda: {"ready": False, "top_price_signals": [], "disclaimer": "test"},
    )
    monkeypatch.setattr(
        "internal.letter.brain_letter._story_block",
        lambda: {"data_available": False, "steps": []},
    )

    out = build_brain_letter()
    assert out["status"] == "ok"
    assert out["brain_ui_ready"] is False
    assert "58%" not in out["markdown"]
    assert out["trust_banner"]["message"] is not None or out["trust_banner"]["headline"] is None
    assert "Resolver backlog" in out["markdown"] or "expired" in out["markdown"].lower()
    assert "audit gate" not in out["markdown"].lower()
    assert out.get("outlook")
    assert "## Next" in out["markdown"]
    assert "## What changed since yesterday" in out["markdown"]
    assert "## How we got here" not in out["markdown"]


def test_brain_letter_shows_real_accuracy_when_ready(monkeypatch):
    monkeypatch.setattr(
        "internal.letter.brain_letter._today_pick_block",
        lambda: {
            "date": "2026-07-16",
            "action": "BUY",
            "published": True,
            "name": "Taoshi",
            "netuid": 8,
            "why": "Momentum",
            "driver_card": {"status": "success", "decomposition": {"yield_trap": True}},
            "resolves_in": "4h",
            "horizon": "24h",
            "outlook": "Into the next 4h we expect follow-through while liquidity holds.",
        },
    )
    banner = build_trust_banner(
        {"correct": 40, "wrong": 35, "expired": 2, "total": 80},
        watchdog={"warning": False},
    )
    monkeypatch.setattr(
        "internal.letter.brain_letter._trust_block",
        lambda: {"trust_banner": banner, "brain_ui_ready": banner["ready"], "watchdog": {}},
    )
    monkeypatch.setattr(
        "internal.letter.brain_letter._working_block",
        lambda: {
            "ready": True,
            "top_price_signals": [{"signal": "delegation_flow", "hit_rate": 0.55, "n": 12}],
            "disclaimer": "",
        },
    )
    monkeypatch.setattr(
        "internal.letter.brain_letter._story_block",
        lambda: {
            "data_available": True,
            "steps": [{"label": "1 · Signals", "title": "delegation flow"}],
        },
    )

    out = build_brain_letter()
    assert banner["ready"] is True
    assert "75%" not in out["markdown"]
    assert "under review" in out["markdown"].lower()
    assert "Taoshi" in out["markdown"]
    assert "delegation" in out["markdown"].lower()
    assert out["outlook"]
    md = out["markdown"]
    assert md.index("## What changed since yesterday") < md.index("## Today")
    assert md.index("## Today") < md.index("## Next")
    assert md.index("## Next") < md.index("## Integrity")


def test_brain_letter_wave3_fields(monkeypatch):
    monkeypatch.setattr(
        "internal.letter.brain_letter._today_pick_block",
        lambda: {
            "date": "2026-07-16",
            "action": "HOLD",
            "published": False,
            "name": "Taoshi",
            "outlook": "No sized call this window — watching the desk into resolve.",
        },
    )
    monkeypatch.setattr(
        "internal.letter.brain_letter._trust_block",
        lambda: {
            "trust_banner": build_trust_banner({"correct": 5, "wrong": 5, "expired": 0, "total": 10}),
            "brain_ui_ready": False,
            "watchdog": {},
        },
    )
    monkeypatch.setattr(
        "internal.letter.brain_letter._working_block",
        lambda: {"ready": False, "top_price_signals": [], "disclaimer": ""},
    )
    monkeypatch.setattr(
        "internal.letter.brain_letter._story_block",
        lambda: {"data_available": False, "steps": []},
    )
    monkeypatch.setattr(
        "internal.letter.brain_letter._yesterday_graded_outcome",
        lambda: "Yesterday · Taoshi · HIT · +2.1% actual",
    )
    monkeypatch.setattr(
        "internal.letter.brain_letter._new_subnet_seed_strip",
        lambda limit=5: [{"netuid": 120, "name": "NewNet", "note": "verify on desk"}],
    )

    out = build_brain_letter()
    assert out["yesterday_outcome"].startswith("Yesterday")
    assert out["seed_strip"][0]["netuid"] == 120
    assert "SimiVision desk" in out["desk_block"]
    assert "Taoshi" in out["desk_block"]


def test_brain_letter_api_omits_story_path(monkeypatch):
    monkeypatch.setattr(
        "internal.letter.brain_letter._today_pick_block",
        lambda: {
            "date": "2026-07-26",
            "action": "HOLD",
            "published": False,
            "name": "Taoshi",
            "outlook": "No sized call this window — watching the desk into resolve.",
        },
    )
    monkeypatch.setattr(
        "internal.letter.brain_letter._trust_block",
        lambda: {
            "trust_banner": build_trust_banner({"correct": 5, "wrong": 5, "expired": 0, "total": 10}),
            "brain_ui_ready": False,
            "watchdog": {},
        },
    )
    monkeypatch.setattr(
        "internal.letter.brain_letter._working_block",
        lambda: {"ready": False, "top_price_signals": [], "disclaimer": ""},
    )
    out = build_brain_letter()
    assert "story_path" not in out
    assert out.get("outlook")


    outlook = _outlook_sentence(
        {
            "action": "HOLD",
            "published": False,
            "name": "Taoshi",
            "resolves_in": "4h",
            "trigger": "conviction clears 45%",
        }
    )
    assert "stay flat" in outlook.lower()
    assert "4h" in outlook
    assert len(outlook) <= 140


def test_outlook_quiet_desk():
    outlook = _outlook_sentence({"action": "HOLD", "published": False, "name": None})
    assert outlook == "No sized call this window — watching the desk into resolve."


def test_brain_letter_surfaces_scenario_tags_and_streak_whisper(monkeypatch):
    """learned_price_drivers() already computes top_scenario_tags, and
    build_trust_banner() already computes streak_whisper — both used to be
    silently dropped before reaching the letter's JSON/markdown."""
    monkeypatch.setattr(
        "internal.letter.brain_letter._today_pick_block",
        lambda: {
            "date": "2026-07-31",
            "action": "HOLD",
            "published": False,
            "name": "Taoshi",
            "outlook": "No sized call this window — watching the desk into resolve.",
        },
    )
    banner = build_trust_banner({"correct": 5, "wrong": 5, "expired": 0, "total": 10})
    banner["streak_whisper"] = "Quant · 4 in a row"
    monkeypatch.setattr(
        "internal.letter.brain_letter._trust_block",
        lambda: {"trust_banner": banner, "brain_ui_ready": False, "watchdog": {}},
    )
    monkeypatch.setattr(
        "internal.letter.brain_letter._working_block",
        lambda: {
            "ready": True,
            "top_price_signals": [],
            "top_scenario_tags": [{"tag": "yield_trap:True", "hit_rate": 0.62, "n": 9}],
            "disclaimer": "",
        },
    )

    out = build_brain_letter()
    assert out["working"]["top_scenario_tags"] == [{"tag": "yield_trap:True", "hit_rate": 0.62, "n": 9}]
    assert "yield_trap:True" in out["markdown"]
    assert "Quant · 4 in a row" in out["markdown"]


def _seed_strip_rows(monkeypatch, registry):
    import server
    from internal.letter.brain_letter import _new_subnet_seed_strip

    monkeypatch.setattr(server, "load_data", lambda path: registry)
    return _new_subnet_seed_strip(limit=10)


def test_new_subnet_seed_strip_netuid_and_id_only_agree(monkeypatch):
    """Both mapping shapes must resolve the same netuid (id-only is the regression)."""
    expected = 120
    rows_netuid = _seed_strip_rows(
        monkeypatch, {"120": {"netuid": expected, "name": "NewNet"}}
    )
    rows_id = _seed_strip_rows(
        monkeypatch, {"120": {"id": expected, "name": "NewNet"}}
    )
    assert [r["netuid"] for r in rows_netuid] == [expected]
    assert [r["netuid"] for r in rows_id] == [expected]
    assert rows_id == rows_netuid


def test_new_subnet_seed_strip_counter_parity_every_status(monkeypatch):
    """netuid-key vs id-only counters must match for every status, not one crashed case."""
    from collections import Counter

    statuses = ("active", "inactive", "crashed", "unknown", "deregistered")

    def counters(key):
        registry = {
            str(i): {key: 100 + i, "name": status, "status": status}
            for i, status in enumerate(statuses)
        }
        rows = _seed_strip_rows(monkeypatch, registry)
        return Counter(r["netuid"] for r in rows)

    by_netuid = counters("netuid")
    by_id = counters("id")
    assert by_netuid == by_id
    assert by_netuid == Counter(100 + i for i in range(len(statuses)))
