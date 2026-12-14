from __future__ import annotations

import json

import pytest

from internal.learning import predictions_store


def _stale_payload() -> dict:
    return {
        "predictions": [
            {
                "id": "stale-migration-row",
                "netuid": 29,
                "status": "pending",
                "phase_at_prediction": "MARKUP",
                "expert": "contrarian",
                "pick_source": "council",
                "evidence_population": "stale_population",
                "evidence_source": "stale_source",
            }
        ],
        "resolved": [],
        "stats": {},
    }


def _write_stale_payload(path) -> bytes:
    original = json.dumps(_stale_payload(), indent=2).encode("utf-8")
    path.write_bytes(original)
    return original


def test_load_predictions_migrates_in_memory_without_rewriting(tmp_path, monkeypatch):
    path = tmp_path / "predictions.json"
    original = _write_stale_payload(path)
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(path))
    before_mtime_ns = path.stat().st_mtime_ns

    loaded = predictions_store.load_predictions()

    row = loaded["predictions"][0]
    assert row["phase_at_prediction"] == "EARLY"
    assert row["expert"] == "dark_horse"
    assert row["evidence_population"] == "council_published"
    assert row["evidence_source"] == "council"
    assert path.read_bytes() == original
    assert path.stat().st_mtime_ns == before_mtime_ns
    assert not path.with_name(path.name + ".tmp").exists()


def test_load_predictions_persist_true_writes_migrations(tmp_path, monkeypatch):
    path = tmp_path / "predictions.json"
    _write_stale_payload(path)
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(path))

    predictions_store.load_predictions(persist=True)

    stored = json.loads(path.read_text(encoding="utf-8"))
    row = stored["predictions"][0]
    assert row["phase_at_prediction"] == "EARLY"
    assert row["expert"] == "dark_horse"
    assert row["evidence_population"] == "council_published"
    assert row["evidence_source"] == "council"


def test_writer_save_persists_in_memory_migrations_with_mutation(tmp_path, monkeypatch):
    path = tmp_path / "predictions.json"
    _write_stale_payload(path)
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(path))

    loaded = predictions_store.load_predictions()
    loaded["predictions"][0]["status"] = "resolved"
    predictions_store.save_predictions(loaded)

    stored = json.loads(path.read_text(encoding="utf-8"))
    row = stored["predictions"][0]
    assert row["status"] == "resolved"
    assert row["phase_at_prediction"] == "EARLY"
    assert row["expert"] == "dark_horse"
    assert row["evidence_population"] == "council_published"
    assert row["evidence_source"] == "council"

def test_load_predictions_persist_lock_timeout_raises_file_lock_timeout(tmp_path, monkeypatch):
    import fcntl

    path = tmp_path / "predictions.json"
    _write_stale_payload(path)
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(path))
    monkeypatch.setattr(predictions_store, "PREDICTIONS_LOCK_PATH", str(tmp_path / "predictions.json.lock"))
    real_lock = predictions_store.locked_predictions_file

    def short_wait(timeout_seconds=5.0, *, path=None):
        return real_lock(timeout_seconds=0.2, path=path)

    monkeypatch.setattr(predictions_store, "locked_predictions_file", short_wait)

    with open(predictions_store._predictions_lock_path(str(path)), "a+", encoding="utf-8") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
        with pytest.raises(predictions_store.FileLockTimeout):
            predictions_store.load_predictions(persist=True)
