"""#1729: daily read paths never create, regenerate or write a pick.

A persistent data hold regenerates on every ``get_or_create_today_pick`` call, so an
HTTP read that reaches the engine would re-score and rewrite ``daily_picks.json`` on
each request. Each read path is hit twice, on a missing row and on a stored LONG that
fails the gate (the case a naive fix would "repair" by regenerating).
"""

from __future__ import annotations

import pytest

import server as srv
from tests.fail_closed_testutil import install_daily_picks, published_row, valid_pick


def _hydrate():
    return srv._hydrate_daily_pick_lite({})


def _shell():
    return srv._read_shell_daily_pick()


def _mindmap_story():
    from internal.learning.routes import _load_today_pick_payload_lite
    from internal.learning.story_path import build_story_path

    _load_today_pick_payload_lite()
    return build_story_path()


def _dashboard():
    from internal.learning.dashboard_context import _pick_sections

    return _pick_sections([], {})


READ_PATHS = [
    pytest.param(_hydrate, id="hydrate-lite"),
    pytest.param(_shell, id="ssr-shell"),
    pytest.param(_mindmap_story, id="mindmap-story"),
    pytest.param(_dashboard, id="dashboard"),
]

ROWS = [
    pytest.param(lambda: [], id="no-row"),
    pytest.param(
        lambda: [published_row(valid_pick(audit={"approved": False, "concerns": ["x"]}))],
        id="unapproved-long",
    ),
]


@pytest.mark.parametrize("make_rows", ROWS)
@pytest.mark.parametrize("read", READ_PATHS)
def test_daily_read_paths_never_select_create_or_write(
    read, make_rows, tmp_path, monkeypatch
):
    import internal.council.daily_pick_engine as engine

    path = install_daily_picks(tmp_path, monkeypatch, make_rows())
    before = path.read_bytes() if path.exists() else None

    calls = []

    def spy(name):
        def _spy(*_a, **_k):
            calls.append(name)
            raise AssertionError(f"{name} called on a read path")

        return _spy

    monkeypatch.setattr(engine, "select_daily_pick", spy("select_daily_pick"))
    monkeypatch.setattr(engine, "get_or_create_today_pick", spy("get_or_create_today_pick"))
    monkeypatch.setattr(srv, "get_or_create_today_pick", spy("srv.get_or_create_today_pick"))
    monkeypatch.setattr(engine, "_save", spy("_save"))
    monkeypatch.setattr(srv, "_enrich_daily_pick_payload_lite", lambda p: dict(p))
    monkeypatch.setattr(srv, "_ordered_hour_picks", lambda *a, **k: [])

    read()
    read()

    assert calls == []
    after = path.read_bytes() if path.exists() else None
    assert after == before
