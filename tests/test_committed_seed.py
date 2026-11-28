import json
import subprocess
from pathlib import Path

import pytest

from internal.chain_read import ChainRead
from internal.council.scorer_identity import current_scorer_digest, current_weights_digest
from internal.council.seed_digest_verify import expected_input_digest
from internal.council.seed_quality import validate_shipped_seed
from tests.score_snapshot_gateutil import (
    day_fingerprint,
    dishonest_partial_restamp_fixture,
    hour_fingerprint,
    hour_body_matches_day_copy,
    legacy_digest_only_gate,
    merge_base_ref,
    seed_at_git,
    strengthened_gate_failures,
)

REPO = Path(__file__).resolve().parents[1]
SOUL = REPO / "data_seeds" / "soul_map.json"


def _seed() -> dict:
    return json.loads((REPO / "data_seeds" / "score_snapshots.json").read_text(encoding="utf-8"))


def _base_seed() -> dict:
    ref = merge_base_ref()
    return seed_at_git(ref)


def test_committed_seed_carries_a_parseable_chain_read():
    chain = ChainRead.parse(_seed()["coverage"]["membership"].get("chain"))
    assert chain is not None


def test_committed_seed_rows_are_exactly_its_chain_read():
    seed = _seed()
    chain = ChainRead.parse(seed["coverage"]["membership"].get("chain"))
    assert chain is not None
    day_ids = [row["netuid"] for row in seed["day"]]
    assert sorted(day_ids) == list(chain.netuids)
    assert seed["coverage"]["membership"]["expected_netuids"] == list(chain.netuids)


def test_committed_seed_passes_the_shipped_seed_gate():
    ok, reason = validate_shipped_seed(_seed())
    assert ok, reason


def test_committed_seed_forbids_digest_only_scorer_restamp():
    """Unit 1 gate: post-#1639 scorer bump must rebuild rows+input_digest+hour, not restamp scorer_digest alone."""
    base_seed = _base_seed()
    seed = _seed()
    if seed.get("scorer_digest") == base_seed.get("scorer_digest"):
        pytest.skip("seed still on main-era scorer_digest")
    failures = strengthened_gate_failures(seed, base_seed)
    assert failures == [], failures


def test_committed_seed_input_digest_matches_compute():
    seed = _seed()
    prov = seed.get("provenance") or {}
    assert prov.get("tradable_rows_canon"), "seed missing tradable_rows_canon — rebuild from chain"
    assert isinstance(prov.get("scoring_weights_canon"), dict), "seed missing scoring_weights_canon"
    assert prov.get("weights_digest") == current_weights_digest(str(SOUL))
    expected = expected_input_digest(seed, soul_path=str(SOUL))
    assert expected is not None
    assert prov.get("input_digest") == expected


def test_committed_seed_hour_advances_with_scorer():
    base_seed = _base_seed()
    seed = _seed()
    if seed.get("scorer_digest") == base_seed.get("scorer_digest"):
        pytest.skip("seed still on main-era scorer_digest")
    assert hour_fingerprint(seed) != hour_fingerprint(base_seed)
    assert hour_body_matches_day_copy(seed)


def test_dishonest_partial_restamp_passes_legacy_gate_fails_strengthened():
    base_seed = _base_seed()
    seed = _seed()
    if seed.get("scorer_digest") == base_seed.get("scorer_digest"):
        pytest.skip("seed still on main-era scorer_digest")
    attack = dishonest_partial_restamp_fixture(seed, base_seed)
    legacy_ok, _ = legacy_digest_only_gate(attack, base_seed)
    assert legacy_ok is True
    failures = strengthened_gate_failures(attack, base_seed)
    assert failures, "strengthened gate must reject bogus digest + stale hour"


def test_committed_seed_provenance_names_its_own_chain_read():
    from internal.council.snapshot_coverage import membership_generation

    seed = _seed()
    chain = ChainRead.parse(seed["coverage"]["membership"].get("chain"))
    assert chain is not None
    provenance = seed["provenance"]
    assert provenance["membership_generation"] == membership_generation(chain.netuids)
    assert provenance["membership_block_hash"] == chain.block_hash
    assert provenance["membership_rpc"] == chain.rpc
    assert provenance["weights_digest"] and provenance["input_digest"]


def test_committed_seed_merge_base_available_in_git():
    """B1: gate must resolve merge-base ref (full clone in CI)."""
    ref = merge_base_ref()
    assert len(ref) >= 7
    subprocess.check_call(
        ["git", "cat-file", "-e", f"{ref}^{{commit}}"],
        cwd=REPO,
    )