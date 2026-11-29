"""#1645 TL follow-ups F1–F3: canon verify skip vs bind (#7247533511)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from internal.council.score_snapshots import is_complete_snapshot, publish_complete_snapshot
from internal.council.scorer_identity import stamp_scorer_fields
from internal.council.seed_digest_verify import expected_input_digest, provenance_values_match
from internal.council.seed_quality import validate_shipped_seed
from tests.score_snapshot_testutil import complete_snapshot_payload


def test_empty_tradable_rows_canon_with_bogus_digest_fails_complete():
    snap = complete_snapshot_payload()
    prov = dict(snap["provenance"])
    prov["tradable_rows_canon"] = []
    prov["input_digest"] = "f" * 64
    snap["provenance"] = prov
    assert is_complete_snapshot(snap) is False


def test_missing_tradable_rows_canon_skips_digest_verify_on_read():
  snap = complete_snapshot_payload()
  prov = dict(snap["provenance"])
  del prov["tradable_rows_canon"]
  del prov["scoring_weights_canon"]
  prov["input_digest"] = "f" * 64
  snap["provenance"] = prov
  assert is_complete_snapshot(snap) is True


def test_publish_refuses_canon_stripped_payload(tmp_path):
    good = complete_snapshot_payload()
    stripped = copy.deepcopy(good)
    del stripped["provenance"]["tradable_rows_canon"]
    del stripped["provenance"]["scoring_weights_canon"]
    result = publish_complete_snapshot(stripped, str(tmp_path / "volume.json"))
    assert result["published"] is False


def test_validate_shipped_seed_rejects_missing_canon():
    snap = json.loads(
        (Path(__file__).resolve().parents[1] / "data_seeds" / "score_snapshots.json").read_text()
    )
    snap = copy.deepcopy(snap)
    snap["provenance"].pop("tradable_rows_canon", None)
    assert validate_shipped_seed(snap) == (False, "missing_canon_fields")


def test_write_full_universe_snapshot_still_publishes(tmp_path, monkeypatch):
    from tests.test_snapshot_membership_provenance import _producer_env, _universe

    from internal.council import score_snapshots as snaps

    universe = _universe([1, 2], block="ab", rpc="finney")
    volume, _, _ = _producer_env(tmp_path, monkeypatch, universe)
    assert snaps.write_full_universe_snapshot()["published"] is True
    prov = json.loads(volume.read_text())["provenance"]
    assert isinstance(prov.get("tradable_rows_canon"), list) and prov["tradable_rows_canon"]
    assert isinstance(prov.get("scoring_weights_canon"), dict)


@pytest.mark.parametrize("bad_weights", ["x", [], 0, True], ids=repr)
def test_non_dict_scoring_weights_canon_fail_closed(bad_weights):
    snap = complete_snapshot_payload()
    prov = dict(snap["provenance"])
    prov["scoring_weights_canon"] = bad_weights
    snap["provenance"] = prov
    assert expected_input_digest(snap) is None
    assert provenance_values_match(snap) is False
    assert is_complete_snapshot(snap) is False


def test_scoring_weights_canon_absent_uses_soul_fallback(tmp_path, monkeypatch):
    from internal.council.seed_digest_verify import expected_input_digest
    from tests.score_snapshot_testutil import install_soul_map

    install_soul_map(tmp_path, monkeypatch)
    snap = complete_snapshot_payload()
    prov = dict(snap["provenance"])
    del prov["scoring_weights_canon"]
    snap["provenance"] = prov
    expected = expected_input_digest(snap)
    assert expected is not None
    prov["input_digest"] = expected
    snap["provenance"] = prov
    assert is_complete_snapshot(snap) is True