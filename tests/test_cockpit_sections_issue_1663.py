"""Issue #1663 — rotation 24h field and cockpit panel exception hygiene."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from internal.cockpit.sections import COCKPIT_SECTION_IDS, get_cockpit_section, get_cockpit_sections

_SECRET = "secret-path"


def test_rotation_top_mover_uses_price_change_24h():
    from internal.cockpit.sections import _build_rotation

    mock_resp = {
        "tokens": [
            {"symbol": "SN1", "name": "Subnet 1", "price_change_24h": 12.5},
            {"symbol": "SN2", "price_change_24h": 1.0},
        ],
        "status": "ok",
        "updated_at": "2026-12-01T00:00:00Z",
    }
    with patch(
        "internal.council.rotation_tokens.build_rotation_tokens_response",
        return_value=mock_resp,
    ):
        section = _build_rotation()
    assert section["status"] == "live"
    assert "+12.50%" in section["summary"]
    assert "SN1" in section["summary"]


_BUILDER_INNER_PATCH: dict[str, str] = {
    "council_picks": "internal.learning.panel_summaries.summarize_picks_lite",
    "judges": "internal.learning.panel_summaries.summarize_judges",
    "learning_loop": "internal.learning.panel_summaries.summarize_learning",
    "predictions": "internal.learning.predictions_store.load_predictions",
    "scenario_memory": "internal.analytics.scenario_state.load_scenario_snapshot",
    "pump_ladder": "internal.pump.summary.summarize_pump",
    "pump_tracker": "internal.pump_tracker.summary.summarize_pump_tracker",
    "trace": "internal.trace.store.load_store",
    "message_intel": "internal.message_intel.summary.summarize_message_intel",
    "mindmap_trail": "internal.learning.mindmap_aggregator.collect_trail_events",
    "rotation": "internal.council.rotation_tokens.build_rotation_tokens_response",
    "soul_map": "internal.council.weights._load_raw",
}


@pytest.mark.parametrize("section_id", COCKPIT_SECTION_IDS)
def test_builder_inner_except_never_leaks_raw_exception(section_id):
    """Each section handler's except block must not echo exception text (12 sites)."""
    target = _BUILDER_INNER_PATCH[section_id]
    with patch(target, side_effect=RuntimeError(_SECRET)):
        section = get_cockpit_section(section_id)
    assert section["status"] == "unavailable"
    assert _SECRET not in section["summary"]
    assert _SECRET not in str(section)


@pytest.mark.parametrize("section_id", COCKPIT_SECTION_IDS)
def test_safe_build_never_leaks_raw_exception(section_id, monkeypatch):
    """_safe_build outer handler must not echo exception text (site 13, per section)."""
    import internal.cockpit.sections as mod

    original = mod._SECTION_BUILDERS[section_id]

    def _boom():
        raise RuntimeError(_SECRET)

    monkeypatch.setitem(mod._SECTION_BUILDERS, section_id, _boom)
    try:
        section = mod.get_cockpit_section(section_id)
        assert section["status"] == "unavailable"
        assert _SECRET not in section["summary"]
        payload = get_cockpit_sections()
        body = str(payload)
        assert _SECRET not in body
    finally:
        monkeypatch.setitem(mod._SECTION_BUILDERS, section_id, original)
