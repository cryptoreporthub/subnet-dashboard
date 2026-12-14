"""Behavioral and SSR checks for homepage deferred script versioning."""

from __future__ import annotations

import json
import shutil
import subprocess
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

import server as srv
from asgi_entry import app as entry_app
from internal.static_version import _ASSETS, STATIC_V

_VENDOR_SCRIPT = "/static/vendor/uplot/uPlot.iife.min.js"
_EXPECTED_APP_SCRIPTS = (
    "/static/js/uplot_charts.js",
    "/static/js/premium_signals.js",
    "/static/js/subnet_grouping.js",
    "/static/js/premium_scanner.js",
    "/static/js/investigation_panel.js",
    "/static/js/subnet_report.js",
    "/static/js/social_sentiment.js",
)

_NODE_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const sc = input.scenario || {};
const origin = sc.origin !== undefined ? sc.origin : 'https://simivision.example';
const href = sc.href !== undefined ? sc.href : 'https://simivision.example/';

function makeScript(raw) {
  let hasAttr = raw !== null && raw !== undefined;
  let rawSrc = hasAttr ? String(raw) : '';
  return {
    defer: false,
    onload: null,
    onerror: null,
    get src() {
      if (!hasAttr) return '';
      if (!rawSrc) return href || '';
      try {
        return origin && origin !== 'null'
          ? new URL(rawSrc, origin).href
          : new URL(rawSrc).href;
      } catch (e) {
        return rawSrc;
      }
    },
    set src(val) {
      hasAttr = true;
      rawSrc = String(val);
    },
    getAttribute(name) {
      return name === 'src' && hasAttr ? rawSrc : null;
    },
  };
}

const domScripts = (sc.domScripts || []).map(makeScript);
let currentScript = null;
if ('currentScript' in sc) {
  if (sc.currentScript !== null) {
    currentScript = makeScript(sc.currentScript);
    if (sc.attachCurrentScript !== false) domScripts.unshift(currentScript);
  }
}

const appended = [];
const warns = [];
const dclListeners = [];
const drawerHandlers = {};

const doc = {
  get currentScript() { return currentScript; },
  set currentScript(val) { currentScript = val; },
  querySelector(sel) {
    let m = sel.match(/^script\[src\*="([^"]*)"\]$/);
    if (m) {
      return domScripts.find((e) => {
        const attr = e.getAttribute('src');
        return attr !== null && attr.includes(m[1]);
      }) || null;
    }
    m = sel.match(/^script\[src="([^"]*)"\]$/);
    if (m) {
      if (/[\\"]/.test(m[1])) throw new SyntaxError('invalid selector');
      return domScripts.find((e) => e.getAttribute('src') === m[1]) || null;
    }
    throw new SyntaxError('unsupported selector: ' + sel);
  },
  getElementById(id) {
    return {
      open: false,
      addEventListener(ev, fn) {
        drawerHandlers[id] = drawerHandlers[id] || [];
        drawerHandlers[id].push({ ev, fn });
      },
    };
  },
  createElement(tag) {
    if (tag !== 'script') throw new Error('unexpected tag: ' + tag);
    return makeScript(null);
  },
  body: {
    appendChild(el) {
      domScripts.push(el);
      appended.push(el.getAttribute('src'));
      setImmediate(() => { if (el.onload) el.onload(); });
    },
  },
  addEventListener(ev, fn) {
    if (ev === 'DOMContentLoaded') dclListeners.push(fn);
  },
};

if (!sc.noQuerySelectorAll) {
  doc.querySelectorAll = (sel) => {
    if (sel !== 'script[src]') throw new SyntaxError('unexpected sel: ' + sel);
    return domScripts.filter((e) => e.getAttribute('src') !== null);
  };
}

const ctx = {
  document: doc,
  location: { origin, href },
  URL,
  encodeURIComponent,
  Promise,
  Error,
  console: { warn: (...args) => warns.push(args.join(' ')) },
  setTimeout: (fn) => { fn(); return 1; },
};
ctx.window = ctx;

vm.runInNewContext(input.source, ctx);

if (sc.clearCurrentScriptAfterEval) {
  const loader = currentScript;
  currentScript = null;
  const idx = domScripts.indexOf(loader);
  if (idx !== -1) domScripts.splice(idx, 1);
}

(async () => {
  dclListeners.forEach((fn) => fn());
  if (sc.reloadTwice) {
    await Promise.all([
      ctx.window.HomeDeferredScripts.load(),
      ctx.window.HomeDeferredScripts.loadDeferred(),
    ]);
    await ctx.window.HomeDeferredScripts.load();
  } else {
    await ctx.window.HomeDeferredScripts.load();
  }
  process.stdout.write(JSON.stringify({ appended, warns }));
})().catch((err) => {
  process.stderr.write(String(err && err.stack || err));
  process.exit(1);
});
"""


def _home_deferred_source() -> str:
    with TestClient(entry_app) as client:
        resp = client.get("/static/js/home_deferred.js")
    assert resp.status_code == 200
    return resp.text


def _run_loader(js_source: str, scenario: dict) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.fail("node is required for this test")
    payload = json.dumps({"source": js_source, "scenario": scenario})
    result = subprocess.run(
        [node, "-e", _NODE_HARNESS],
        input=payload,
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


def test_home_deferred_tags_app_scripts_and_leaves_vendor_bare():
    source = _home_deferred_source()
    out = _run_loader(
        source,
        {
            "currentScript": f"/static/js/home_deferred.js?v={STATIC_V}",
            "clearCurrentScriptAfterEval": True,
            "reloadTwice": True,
        },
    )
    assert out["warns"] == []
    expected = [_VENDOR_SCRIPT] + [
        f"{path}?v={STATIC_V}" for path in _EXPECTED_APP_SCRIPTS
    ]
    assert out["appended"] == expected

    asset_paths = {f"/static/{directory}/{name}" for directory, name in _ASSETS}
    for path in _EXPECTED_APP_SCRIPTS:
        assert path in asset_paths


def test_home_deferred_queryselector_fallback_and_opaque_origin():
    source = _home_deferred_source()
    expected = [_VENDOR_SCRIPT] + [
        f"{path}?v={STATIC_V}" for path in _EXPECTED_APP_SCRIPTS
    ]

    fallback = _run_loader(
        source,
        {
            "currentScript": None,
            "domScripts": [f"/static/js/home_deferred.js?v={STATIC_V}"],
        },
    )
    assert fallback["warns"] == []
    assert fallback["appended"] == expected

    opaque = _run_loader(
        source,
        {
            "origin": "null",
            "href": "file:///index.html",
            "currentScript": (
                f"https://simivision.example/static/js/home_deferred.js?v={STATIC_V}"
            ),
        },
    )
    assert opaque["warns"] == []
    assert opaque["appended"] == expected


def test_home_deferred_fails_open_without_token_and_encodes_special_v():
    source = _home_deferred_source()
    bare_expected = [_VENDOR_SCRIPT, *_EXPECTED_APP_SCRIPTS]

    for scenario in (
        {"currentScript": "/static/js/home_deferred.js"},
        {"currentScript": "/static/js/home_deferred.js?v="},
        {"currentScript": None, "domScripts": []},
        {
            "currentScript": "",
            "href": "https://simivision.example/?v=leaked",
        },
    ):
        out = _run_loader(source, scenario)
        assert out["warns"] == []
        assert out["appended"] == bare_expected

    raw_token = '"\\&a=b'
    encoded_token = quote(raw_token, safe="")
    special_expected = [_VENDOR_SCRIPT] + [
        f"{path}?v={encoded_token}" for path in _EXPECTED_APP_SCRIPTS
    ]
    for no_qsa in (False, True):
        out = _run_loader(
            source,
            {
                "currentScript": f"/static/js/home_deferred.js?v={encoded_token}",
                "noQuerySelectorAll": no_qsa,
            },
        )
        assert out["warns"] == []
        assert out["appended"] == special_expected


def test_home_deferred_dedupes_existing_bare_and_other_version_scripts():
    source = _home_deferred_source()
    out = _run_loader(
        source,
        {
            "currentScript": f"/static/js/home_deferred.js?v={STATIC_V}",
            "domScripts": [
                "/static/js/uplot_charts.js",
                "/static/js/premium_signals.js?v=oldtoken",
                "https://simivision.example/static/js/subnet_report.js?v=oldtoken",
                "https://other.example/static/js/social_sentiment.js",
            ],
        },
    )
    assert out["warns"] == []
    assert out["appended"] == [
        _VENDOR_SCRIPT,
        f"/static/js/subnet_grouping.js?v={STATIC_V}",
        f"/static/js/premium_scanner.js?v={STATIC_V}",
        f"/static/js/investigation_panel.js?v={STATIC_V}",
        f"/static/js/social_sentiment.js?v={STATIC_V}",
    ]


def test_homepage_serves_home_deferred_loader_with_static_v(monkeypatch):
    monkeypatch.setattr(srv, "_EMERGENCY_HOME_HTML", "")
    monkeypatch.setattr(srv, "_HOMEPAGE_HTML_CACHE", {"html": "", "at": 0.0})
    srv._prime_emergency_home_html()
    with TestClient(entry_app) as client:
        resp = client.get("/")
    assert resp.status_code == 200
    assert f"/static/js/home_deferred.js?v={STATIC_V}" in resp.text


def test_k3_hold_watchlist_alerts_carries_static_v():
    with TestClient(entry_app) as client:
        resp = client.get("/preview/k3-hold")
    assert resp.status_code == 200
    assert f"/static/js/watchlist_alerts.js?v={STATIC_V}" in resp.text
