import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from internal.chain_read import ChainRead
from internal.council.seed_quality import validate_shipped_seed

REPO = Path(__file__).resolve().parents[1]
MAIN_PIN = "3be1818b37ec03ad5e3c7536fa600c0991d484c5"


def _day_fingerprint(snap: dict) -> str:
    return hashlib.sha256(
        json.dumps(snap["day"], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _seed_at_git(ref: str) -> dict:
    raw = subprocess.check_output(
        ["git", "show", f"{ref}:data_seeds/score_snapshots.json"],
        cwd=REPO,
        stderr=subprocess.DEVNULL,
    )
    return json.loads(raw)


def _seed() -> dict:
    return json.loads((REPO / "data_seeds" / "score_snapshots.json").read_text(encoding="utf-8"))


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
    """Unit 1 gate: post-#1639 scorer bump must rebuild rows+input_digest, not restamp scorer_digest alone."""
    main_seed = _seed_at_git(MAIN_PIN)
    seed = _seed()
    if seed.get("scorer_digest") == main_seed.get("scorer_digest"):
        pytest.skip("seed still on main-era scorer_digest")
    assert seed["provenance"]["input_digest"] != main_seed["provenance"]["input_digest"], (
        "scorer_digest advanced without input_digest refresh (digest-only restamp)"
    )
    assert _day_fingerprint(seed) != _day_fingerprint(main_seed), (
        "scorer_digest advanced but day scores byte-identical to main"
    )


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
