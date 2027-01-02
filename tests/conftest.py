"""
Root conftest — shared fixtures for the full test suite.

The most important fixture here is ``_isolate_message_intel_db``: it redirects
``MESSAGE_INTEL_DB`` to a per-test temporary file so no test can accidentally
write synthetic data into the real ``data/message_intel.db`` that the running
app and proof dashboard depend on.

Tests that supply their own DB fixture (e.g. ``monkeypatch.setenv("MESSAGE_INTEL_DB",
str(tmp_path / "message_intel.db"))``) simply override the env-var again after this
fixture runs — that's fine, because the lru_cache has already been cleared.
"""

from __future__ import annotations

import atexit
import inspect
import os
import shutil
import tempfile
import time

import pytest

# Late background writers (SimiVision refresh, price-cache normalise) resolve these paths at import,
# so the scratch copies must exist before any internal module loads. Assigned, not setdefault, so a
# shell or CI value can never point a late writer back at the real data/ files.
_SCRATCH_SEEDS = {
    "ALERTS_PATH": "alerts.json",
    "ANALYTICS_TRAIL_CURSOR_PATH": "analytics_trail_cursor.json",
    "CAUTION_CELLS_SEEN_PATH": "caution_cells_seen.json",
    "CONVICTION_INDEX_PATH": "conviction_index.json",
    "PICK_HISTORY_PATH": "pick_history.json",
    "PRICE_CACHE_PATH": "price_cache.json",
    "SIGNALS_PATH": "signals.json",
}
_SCRATCH_DIR = tempfile.mkdtemp(prefix="pytest_runtime_data_")
atexit.register(shutil.rmtree, _SCRATCH_DIR, ignore_errors=True)
_REPO_DATA = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
for _env, _name in _SCRATCH_SEEDS.items():
    _seed = os.path.join(_REPO_DATA, _name)
    if os.path.exists(_seed):
        shutil.copyfile(_seed, os.path.join(_SCRATCH_DIR, _name))
    os.environ[_env] = os.path.join(_SCRATCH_DIR, _name)

import internal.simivision.caution_cells as caution_cells


def _redirect_path_defaults(mp, module, old, new):
    """Rebind a path that module functions capture as a default argument at import."""
    for fn in vars(module).values():
        fn = inspect.unwrap(fn)
        if inspect.isfunction(fn) and fn.__module__ == module.__name__ and fn.__defaults__ and old in fn.__defaults__:
            mp.setattr(fn, "__defaults__", tuple(new if d == old else d for d in fn.__defaults__))


@pytest.fixture(scope="session")
def redirect_path_defaults():
    """Hand the helper to test modules, which must not import conftest."""
    return _redirect_path_defaults


@pytest.fixture(scope="session", autouse=True)
def _isolate_price_reference_cache():
    """price_reference hardcodes data/price_cache.json and binds it as a default argument."""
    import internal.council.price_reference as price_reference
    import internal.council.resolver as resolver

    old = price_reference.PRICE_CACHE_PATH
    new = os.environ["PRICE_CACHE_PATH"]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(price_reference, "PRICE_CACHE_PATH", new)
        # The resolver keeps its own copy and passes it to price_reference as an explicit cache_path.
        mp.setattr(resolver, "PRICE_CACHE_PATH", new)
        _redirect_path_defaults(mp, price_reference, old, new)
        yield


@pytest.fixture(scope="session")
def drain_simivision_refresh():
    """Wait for the SimiVision background refresh to finish; False if it outlives the timeout."""
    import threading

    import server as srv

    def _busy() -> bool:
        return srv._SIMIVISION_BG_REFRESHING or any(
            t.name == "simivision-cache-refresh" and t.is_alive() for t in threading.enumerate()
        )

    def _drain(timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and _busy():
            time.sleep(0.02)
        return not _busy()

    return _drain


@pytest.fixture
def daily_pick_sweep(monkeypatch):
    """Make the judge sweep that follows a daily pick something a test can wait for.

    The sweep takes the heavy-job slot on its own thread once the pick future is done, so a test
    that needs the slot (or ticks again) right after ``future.result()`` races it. Returns a
    callable that blocks until the sweep has run and the gate is free again.
    """
    import threading

    from internal import heavy_job_gate
    from internal.council import pick_scheduler

    swept = threading.Event()
    monkeypatch.setattr(pick_scheduler, "_reconcile_judge_positions_for_tick", lambda _r: swept.set())
    # The real prewarm does I/O inside the tick timeout. It is stubbed here so the test waits only on the gate.
    monkeypatch.setattr(pick_scheduler, "_prewarm_tmc_before_daily_snapshot", lambda: None)

    def _wait() -> None:
        # Longer than JUDGE_SWEEP_GATE_RETRY_SECONDS, in case the sweep was deferred once.
        assert swept.wait(timeout=45.0), "judge sweep never ran"
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline and (
            heavy_job_gate.current_holder() is not None
            or pick_scheduler._JUDGE_RECONCILE_LOCK.locked()
        ):
            time.sleep(0.01)
        assert heavy_job_gate.current_holder() is None, "judge sweep still holds the heavy-job slot"
        assert not pick_scheduler._JUDGE_RECONCILE_LOCK.locked(), "judge sweep still running"
        swept.clear()

    return _wait


@pytest.fixture
def _private_simivision_cache(drain_simivision_refresh):
    """Give a test its own SimiVision cache so stubs never leak into other modules.

    Owns its MonkeyPatch so the real cache comes back when this fixture tears down, after the
    fixtures that depend on it (such as _reset_daily_pick_flight) have drained.
    """
    import server as srv

    if not drain_simivision_refresh(10):
        pytest.fail("simivision refresh still running before test setup")
    assert srv._SIMIVISION_BG_REFRESHING is False
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(srv, "_SIMIVISION_CACHE", {"at": 0.0, "payload": None})
        yield
        assert drain_simivision_refresh(5), "simivision refresh still running at teardown"


@pytest.fixture
def _reset_daily_pick_flight(_private_simivision_cache):
    """Rank-1 coalesce reuses a process-global Future; don't leak hangs across tests.

    The _private_simivision_cache parameter orders teardown. The flight drains before the real cache returns.
    """
    import server as srv

    def _drain_then_reset(when: str) -> None:
        with srv._DAILY_PICK_FLIGHT_LOCK:
            flight = srv._DAILY_PICK_FLIGHT
        try:
            if flight is not None:
                try:
                    flight.result(timeout=5.0)
                except Exception:
                    # A flight that finished with its own error (even a TimeoutError) is not a drain failure.
                    if not flight.done():
                        pytest.fail(f"daily-pick hydrate flight still running at {when}")
        finally:
            with srv._DAILY_PICK_FLIGHT_LOCK:
                srv._DAILY_PICK_FLIGHT = None
                srv._DAILY_PICK_STASH = {}

    _drain_then_reset("setup")
    yield
    _drain_then_reset("teardown")


@pytest.fixture(autouse=True)
def _isolate_caution_cells_seen(tmp_path, monkeypatch):
    """Warm homepage thread writes caution_cells_seen — keep it off repo data/."""
    caution_path = str(tmp_path / "caution_cells_seen.json")
    monkeypatch.setenv("CAUTION_CELLS_SEEN_PATH", caution_path)
    monkeypatch.setattr(caution_cells, "SEEN_PATH", caution_path)


@pytest.fixture(scope="session", autouse=True)
def _predictions_file_reaches_the_store():
    """Tests seed the ledger as predictions.json. Production imports that file at boot and on a save."""
    from internal.learning import predictions_db

    real_ready, stamps = predictions_db.ready, {}

    def ready(ledger_path):
        try:
            info = os.stat(ledger_path)
        except FileNotFoundError:
            return real_ready(ledger_path)
        stamp = (info.st_ino, info.st_mtime_ns, info.st_size)
        if stamps.get(ledger_path) != stamp or not os.path.exists(predictions_db.db_path(ledger_path)):
            try:
                predictions_db.import_if_changed(ledger_path)
                stamps[ledger_path] = stamp
            except ValueError:  # A broken file on a first boot: nothing was imported.
                with predictions_db.write_conn(predictions_db.db_path(ledger_path)) as conn:
                    conn.execute("DELETE FROM ledger_meta")
        return real_ready(ledger_path)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(predictions_db, "ready", ready)
        yield


@pytest.fixture(autouse=True)
def _close_sqlite_connections_a_test_opened():
    """``fetchers._sqlite`` keeps one open connection per path for the life of the process.

    Production has a few fixed paths. Tests have one per tmp_path, about three descriptors each,
    and the full suite would run past 1024.
    """
    from fetchers import _sqlite

    before = set(_sqlite._conns)
    yield
    for path in set(_sqlite._conns) - before:
        with _sqlite._lock_for(path):
            _sqlite._conns.pop(path).close()
            with _sqlite._meta_lock:
                _sqlite._schema_ready.discard(path)


@pytest.fixture(autouse=True)
def _isolate_message_intel_db(tmp_path, monkeypatch):
    """Redirect message-intel DB to a per-test temp file (prevents live-DB pollution)."""
    db_path = str(tmp_path / "test_message_intel.db")
    monkeypatch.setenv("MESSAGE_INTEL_DB", db_path)
    # Clear the cached DB handle so the redirected path takes effect.
    try:
        from internal.message_intel.store import reset_db_cache

        reset_db_cache()
    except Exception:
        pass
    yield
    # Reset again after the test so the next test starts clean.
    try:
        from internal.message_intel.store import reset_db_cache

        reset_db_cache()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _isolate_learning_effect_receipts(tmp_path, monkeypatch):
    """The resolver writes effect receipts, so no test may share the repo's journal.

    A receipt left by one run makes the next run skip that effect.
    """
    monkeypatch.setenv(
        "LEARNING_EFFECT_RECEIPTS_PATH", str(tmp_path / "learning_effect_receipts.json")
    )


@pytest.fixture(autouse=True)
def _isolate_readiness_cache():
    """Prevent readiness cache/refresher state leaking between tests."""
    try:
        from internal.ops.readiness_cache import reset_readiness_cache

        reset_readiness_cache()
    except Exception:
        pass
    yield
    try:
        from internal.ops.readiness_cache import reset_readiness_cache

        reset_readiness_cache()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _isolate_mindmap_state_cache():
    """Prevent mindmap _STATE_CACHE / last-good leaking between tests."""
    from internal.learning.mindmap_aggregator import reset_mindmap_state_cache

    reset_mindmap_state_cache()
    try:
        yield
    finally:
        reset_mindmap_state_cache()


def _clear_pump_overlay_memo() -> None:
    import sys

    overlay = sys.modules.get("internal.council.pump_overlay")
    # A thread may still be importing the module. It is in sys.modules before its top level has run.
    lock = getattr(overlay, "_ladder_memo_lock", None)
    memo = getattr(overlay, "_ladder_memo", None)
    if lock is not None and memo is not None:
        with lock:
            memo["key"] = None
            memo["data"] = None


@pytest.fixture(autouse=True)
def _reset_pump_overlay_memo():
    """Start and end each test with an empty pump-ladder memo.

    A memo filled by an earlier test would bypass a test's load_state patch. Look the module up
    without importing it, since a module nobody loaded has no memo to reset.
    """
    _clear_pump_overlay_memo()
    yield
    _clear_pump_overlay_memo()


def _clear_price_source_cooldowns() -> None:
    import sys

    mod = sys.modules.get("internal.indicators.price_fetcher")
    reset_fn = getattr(mod, "reset_source_cooldowns", None)
    if callable(reset_fn):
        reset_fn()


@pytest.fixture(autouse=True)
def _reset_price_source_cooldowns():
    """Start and end each test with empty process-wide provider cooldowns."""
    _clear_price_source_cooldowns()
    yield
    _clear_price_source_cooldowns()


@pytest.fixture(autouse=True)
def _cancel_background_jobs_armed_by_test():
    """Drop shared-scheduler jobs a test armed and never cancelled.

    A leaked resolver timer fires during a later test and takes the
    process-wide heavy-job slot, so that test sees ``heavy_job_busy``.
    """
    from internal import job_scheduler

    def _jobs():
        sched = job_scheduler._scheduler
        if sched is None:
            return None, set()
        try:
            return sched, {job.id for job in sched.get_jobs()}
        except Exception:
            return None, set()

    _, before = _jobs()
    yield
    sched, after = _jobs()
    for job_id in after - before:
        try:
            sched.remove_job(job_id)
        except Exception:
            pass
    try:
        from internal import heavy_job_gate

        heavy_job_gate.reset_for_tests()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _clear_message_intel_load_cache():
    try:
        from internal.message_intel.load_guard import clear_message_intel_load_cache

        clear_message_intel_load_cache()
    except ImportError:
        pass
    yield
    try:
        from internal.message_intel.load_guard import clear_message_intel_load_cache

        clear_message_intel_load_cache()
    except ImportError:
        pass


@pytest.fixture
def liveness_real_soul_map(tmp_path, monkeypatch):
    """Route internal.liveness soul_map I/O through the real primitive on a temp file."""
    from internal import liveness as _liv_mod
    from internal.store import soul_map_io as smio

    sm_path = tmp_path / "liveness_soul_map.json"

    def _write(mutator, path=None):
        target = str(sm_path) if path is None else path
        return smio.write_soul_map(mutator, target)

    def _read(path=None, **kwargs):
        target = str(sm_path) if path is None else path
        return smio.read_soul_map(target, **kwargs)

    monkeypatch.setattr(_liv_mod, "write_soul_map", _write)
    monkeypatch.setattr(_liv_mod, "read_soul_map", _read)
    return sm_path


@pytest.fixture
def usable_soul_map(tmp_path, monkeypatch):
    """A valid soul_map for tests that run the real snapshot producer.

    A missing or corrupt soul_map means "weights unknown", so a build cannot publish without one,
    and a clean checkout has none. Use via ``pytestmark = pytest.mark.usefixtures("usable_soul_map")``.
    """
    from tests.score_snapshot_testutil import install_soul_map

    return install_soul_map(tmp_path, monkeypatch)


@pytest.fixture(autouse=True)
def _learning_freeze_off_by_default(monkeypatch):
    """Learning tests keep testing learning. Freeze tests set LEARNING_FREEZE=on themselves."""
    monkeypatch.setenv("LEARNING_FREEZE", "off")


@pytest.fixture(scope="session", autouse=True)
def _isolate_tmc_sqlite_cache():
    """Keep TaoMarketCap SQLite cache in scratch storage so tests never read or write data/subnets.db."""
    import fetchers.taomarketcap as tmc

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(tmc, "DB_PATH", os.path.join(_SCRATCH_DIR, "subnets.db"))
        yield


@pytest.fixture
def expired_tmc_cache(tmp_path, monkeypatch):
    """TaoMarketCap is down and its own cache holds one expired row for netuid 1 (#1797)."""
    import fetchers.taomarketcap as tmc
    from fetchers._sqlite import db_conn

    monkeypatch.setattr(tmc, "DB_PATH", str(tmp_path / "tmc.db"))
    monkeypatch.setattr(tmc, "fetch_all_subnets_from_api", lambda: None)
    monkeypatch.setattr("internal.live_subnets.get_live_subnets", lambda: [])
    tmc.init_db()
    tmc.set_cache("all_subnets", {"subnets": [
        {"netuid": 1, "name": "SN1", "price": 0.99, "volume": 9.0, "emission": 5.0, "price_change_24h": 50.0}]})
    with db_conn(tmc.DB_PATH) as conn:
        conn.execute("UPDATE subnets_cache SET last_updated = '2026-01-01T00:00:00'")
        conn.commit()


@pytest.fixture(autouse=True)
def _cancel_judge_gate_retry():
    """A sweep deferred by the heavy-job gate leaves a retry timer, and a sweep thread can still
    be running. After each test, cancel the timer, wait for any sweep to finish, then reset the
    module-level sweep state. A left-over pending flag would start a catch-up sweep in the next
    test, and left-over outcomes would show up in its reports, so neither may carry over."""
    yield
    try:
        from internal.council import pick_scheduler
    except Exception:
        return
    retry = getattr(pick_scheduler, "_JUDGE_GATE_RETRY", None)
    if retry is not None:
        retry.cancel()
        pick_scheduler._JUDGE_GATE_RETRY = None
    deadline = time.monotonic() + 20.0
    while pick_scheduler._JUDGE_RECONCILE_LOCK.locked() and time.monotonic() < deadline:
        time.sleep(0.01)
    pick_scheduler._JUDGE_SWEEP_PENDING.clear()
    with pick_scheduler._JUDGE_RECONCILE_LAST_LOCK:
        pick_scheduler._JUDGE_RECONCILE_LAST.clear()
        pick_scheduler._JUDGE_RECONCILE_LAST_REAL.clear()
