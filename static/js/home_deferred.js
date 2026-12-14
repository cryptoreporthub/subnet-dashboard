/** §34-1 — heavy drawer tools only; above-fold data scripts are static in scripts.html */
(function () {
  'use strict';

  function baseOrigin() {
    return typeof location !== 'undefined' && location.origin && location.origin !== 'null'
      ? location.origin
      : null;
  }

  function parseUrl(raw) {
    var origin = baseOrigin();
    return origin ? new URL(raw, origin) : new URL(raw);
  }

  var s = document.currentScript || document.querySelector('script[src*="/static/js/home_deferred.js"]');
  var v = null;
  try {
    var attr = s && s.getAttribute ? s.getAttribute('src') : null;
    var rawSrc = attr === '' ? '' : (s && s.src) || attr;
    if (rawSrc) {
      v = parseUrl(rawSrc).searchParams.get('v');
    }
  } catch (e) {}

  function withV(src) {
    if (!v || src.indexOf('/static/js/') !== 0 || /[?&]v=/.test(src)) return src;
    return src + (src.indexOf('?') === -1 ? '?v=' : '&v=') + encodeURIComponent(v);
  }

  function hasScript(src) {
    var wantPath = src.split(/[?#]/)[0];
    if (document.querySelectorAll) {
      var nodes = document.querySelectorAll('script[src]');
      var origin = baseOrigin();
      for (var i = 0; i < nodes.length; i++) {
        var raw = (nodes[i].getAttribute && nodes[i].getAttribute('src')) || nodes[i].src || '';
        if (!raw) continue;
        try {
          var u = parseUrl(raw);
          if (origin && u.origin !== origin) continue;
          if (u.pathname === wantPath) return true;
        } catch (e) {
          if (raw.split(/[?#]/)[0] === wantPath) return true;
        }
      }
      return false;
    }
    return !!document.querySelector('script[src="' + src + '"]');
  }

  var loaded = {};

  var DEFERRED = [
    '/static/vendor/uplot/uPlot.iife.min.js',
    '/static/js/uplot_charts.js',
    '/static/js/premium_signals.js',
    '/static/js/subnet_grouping.js',
    '/static/js/premium_scanner.js',
    '/static/js/investigation_panel.js',
    '/static/js/subnet_report.js',
    '/static/js/social_sentiment.js',
  ].map(withV);

  function loadScript(src) {
    if (loaded[src]) return loaded[src];
    if (hasScript(src)) {
      loaded[src] = Promise.resolve();
      return loaded[src];
    }
    loaded[src] = new Promise(function (resolve, reject) {
      var el = document.createElement('script');
      el.src = src;
      el.defer = true;
      el.onload = function () { resolve(); };
      el.onerror = function () { reject(new Error('load failed: ' + src)); };
      document.body.appendChild(el);
    });
    return loaded[src];
  }

  function loadList(list) {
    return list.reduce(function (chain, src) {
      return chain
        .then(function () { return loadScript(src); })
        .catch(function (err) {
          console.warn('[home_deferred] skip', src, err);
        });
    }, Promise.resolve());
  }

  function loadDeferred() {
    return loadList(DEFERRED);
  }

  function bindDrawer(id) {
    var el = document.getElementById(id);
    if (!el) return;
    el.addEventListener('toggle', function () {
      if (el.open) loadDeferred().catch(function () {});
    });
  }

  document.addEventListener('DOMContentLoaded', function () {
    bindDrawer('pro-cockpit');
    bindDrawer('market-drawer');
    bindDrawer('intel-ribs');
    var idle = window.requestIdleCallback
      || function (cb) { setTimeout(cb, 2500); };
    idle(function () { loadDeferred().catch(function () {}); }, { timeout: 2500 });
  });

  window.HomeDeferredScripts = { load: loadDeferred, loadDeferred: loadDeferred };
})();
