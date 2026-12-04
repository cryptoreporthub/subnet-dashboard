"""``is_complete_snapshot`` must not raise when provenance canon is corrupt (#1645 item 2)."""

from internal.council.score_snapshots import is_complete_snapshot
from internal.council.scorer_identity import current_scorer_digest, stamp_scorer_fields
from tests.score_snapshot_testutil import complete_snapshot_payload


def test_is_complete_snapshot_rejects_tradable_row_missing_netuid_without_raising():
    snap = stamp_scorer_fields(complete_snapshot_payload(day_rows=[{"netuid": 1, "total_score": 1.0}]))
    prov = dict(snap.get("provenance") or {})
    prov["tradable_rows_canon"] = [{"name": "orphan", "emission": 1.0}]
    prov["scoring_weights_canon"] = {}
    prov["input_digest"] = "a" * 64
    prov["membership_generation"] = prov.get("membership_generation") or "mg1:test"
    snap["provenance"] = prov
    snap["scorer_digest"] = current_scorer_digest()
    assert is_complete_snapshot(snap) is False


def test_is_complete_snapshot_still_accepts_honest_committed_seed_shape():
    from pathlib import Path
    import json

    path = Path(__file__).resolve().parents[1] / "data_seeds" / "score_snapshots.json"
    snap = json.loads(path.read_text(encoding="utf-8"))
    assert is_complete_snapshot(snap) is True