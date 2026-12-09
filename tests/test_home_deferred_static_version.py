"""Source-level check that homepage deferred scripts carry STATIC_V.

The repo has no JS runner. These tests read the served home_deferred.js
source and the rendered k3-hold HTML. They do not execute the IIFE.
"""

from __future__ import annotations

import re

from fastapi.testclient import TestClient

import server as srv
from asgi_entry import app as entry_app
from internal.static_version import STATIC_V

_DEFERRED_PATHS = re.compile(r"'(/static/[^']+)'")
_IIFE_OPEN = re.compile(r"\(function\s*\(\s*\)\s*\{")


def _home_deferred_source(client: TestClient) -> str:
    resp = client.get("/static/js/home_deferred.js")
    assert resp.status_code == 200
    return resp.text


def _iife_prefix_before_dom_ready(source: str) -> str:
    match = _IIFE_OPEN.search(source)
    assert match is not None
    ready = source.find("DOMContentLoaded", match.end())
    assert ready != -1
    return source[match.end() : ready]


def test_home_deferred_tokenizes_app_scripts_from_current_script():
    with TestClient(entry_app) as client:
        source = _home_deferred_source(client)

    prefix = _iife_prefix_before_dom_ready(source)
    assert "document.currentScript" in prefix
    assert 'script[src*="/static/js/home_deferred.js"]' in prefix

    try_block = re.search(
        r"try\s*\{(.*?)catch",
        prefix,
        re.DOTALL,
    )
    assert try_block is not None
    assert "searchParams.get('v')" in try_block.group(1)

    with_v = re.search(r"function withV\s*\(\s*src\s*\)\s*\{(.*?)\}", source, re.DOTALL)
    assert with_v is not None
    body = with_v.group(1)
    assert "/static/js/" in body
    assert "?v=" in body
    assert "indexOf('/static/js/')" in body
    assert "!== 0" in body or "=== 0" in body

    deferred = re.search(r"var DEFERRED\s*=\s*\[(.*?)\]", source, re.DOTALL)
    assert deferred is not None
    list_body = deferred.group(1)
    after_list = source[deferred.end() : deferred.end() + 40]
    assert ".map(withV)" in after_list

    paths = _DEFERRED_PATHS.findall(list_body)
    app_paths = [p for p in paths if p.startswith("/static/js/")]
    vendor_paths = [p for p in paths if p.startswith("/static/vendor/")]
    assert app_paths
    assert vendor_paths
    for path in app_paths:
        assert "?v=" not in path
    for path in vendor_paths:
        assert "?v=" not in path
        assert "withV(" not in path


def test_k3_hold_watchlist_alerts_carries_static_v():
    srv._prime_emergency_home_html()
    srv._warm_homepage_cache(None)
    with TestClient(entry_app) as client:
        resp = client.get("/preview/k3-hold")
    assert resp.status_code == 200
    assert f"/static/js/watchlist_alerts.js?v={STATIC_V}" in resp.text
