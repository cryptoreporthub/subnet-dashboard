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
# so the scratch copies must exist before any internal module loads.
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
    os.environ.setdefault(_env, os.path.join(_SCRATCH_DIR, _name))

import internal.simivision.caution_cells as caution_cells


def _redirect_path_defaults(mp, module, old, new):
    """Rebind a path that module functions capture as a default argument at import."""
    for fn in vars(module).values():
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


@pytest.fixture(scope="session", autouse=True)
def _isolate_predictions_ledger():
    """data/predictions.json is untracked and written through module constants and default arguments.

    Each module binds its own copy, so the constant is patched on every one, and the default
    arguments that captured it at import are rebound. predictions.json starts absent in the scratch dir.
    """
    import internal.calibration.pipeline as pipeline
    import internal.council.price_reference as price_reference
    import internal.council.replay as replay
    import internal.council.resolver as resolver
    import internal.learning.loop_health as loop_health
    import internal.learning.predictions_store as predictions_store
    import internal.learning.pump_lead_recover as pump_lead_recover
    import internal.learning.pump_lead_train as pump_lead_train

    old = predictions_store.PREDICTIONS_PATH
    new = os.path.join(_SCRATCH_DIR, "predictions.json")
    modules = (
        pipeline, price_reference, replay, resolver, loop_health, predictions_store, pump_lead_recover, pump_lead_train,
    )
    with pytest.MonkeyPatch.context() as mp:
        for module in modules:
            if hasattr(module, "PREDICTIONS_PATH"):
                mp.setattr(module, "PREDICTIONS_PATH", new)
            _redirect_path_defaults(mp, module, old, new)
        mp.setattr(predictions_store, "PREDICTIONS_LOCK_PATH", new + ".lock")
        yield


@pytest.fixture(scope="session")
def drain_simivision_refresh():
    """Wait for the SimiVision background refresh thread to finish; False if it outlives the timeout."""
    import server as srv

    def _drain(timeout: float = 10.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline and srv._SIMIVISION_BG_REFRESHING:
            time.sleep(0.02)
        return not srv._SIMIVISION_BG_REFRESHING

    return _drain


@pytest.fixture
def _private_simivision_cache(drain_simivision_refresh):
    """Give a test its own SimiVision cache so stubs never leak into other modules.

    Owns its MonkeyPatch so the real cache comes back when this fixture tears down, after the
    fixtures it was requested before (such as _reset_daily_pick_flight) have drained.
    """
    import server as srv

    if not drain_simivision_refresh(10):
        pytest.fail("simivision refresh still running before test setup")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(srv, "_SIMIVISION_CACHE", {"at": 0.0, "payload": None})
        mp.setattr(srv, "_SIMIVISION_BG_REFRESHING", False)
        yield
        assert drain_simivision_refresh(5), "simivision refresh still running at teardown"


@pytest.fixture
def _reset_daily_pick_flight():
    """Rank-1 coalesce reuses a process-global Future; don't leak hangs across tests."""
    import server as srv

    srv._DAILY_PICK_FLIGHT = None
    srv._DAILY_PICK_STASH = {}
    yield
    flight = srv._DAILY_PICK_FLIGHT
    if flight is not None:
        try:
            flight.result(timeout=5.0)
        except Exception:
            pass
    srv._DAILY_PICK_FLIGHT = None
    srv._DAILY_PICK_STASH = {}


@pytest.fixture(autouse=True)
def _isolate_caution_cells_seen(tmp_path, monkeypatch):
    """Warm homepage thread writes caution_cells_seen — keep it off repo data/."""
    caution_path = str(tmp_path / "caution_cells_seen.json")
    monkeypatch.setenv("CAUTION_CELLS_SEEN_PATH", caution_path)
    monkeypatch.setattr(caution_cells, "SEEN_PATH", caution_path)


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
