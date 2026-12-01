"""Shared committed-seed gate helpers (fingerprints, attacks, legacy gate)."""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from internal.council.seed_digest_verify import expected_input_digest

REPO = Path(__file__).resolve().parents[1]


def day_fingerprint(snap: dict) -> str:
    return hashlib.sha256(
        json.dumps(snap["day"], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def hour_fingerprint(snap: dict) -> str:
    return hashlib.sha256(
        json.dumps(snap["hour"], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def seed_at_git(ref: str) -> dict:
    raw = subprocess.check_output(
        ["git", "show", f"{ref}:data_seeds/score_snapshots.json"],
        cwd=REPO,
        stderr=subprocess.DEVNULL,
    )
    return json.loads(raw)


def merge_base_ref() -> str:
    try:
        out = subprocess.check_output(
            ["git", "merge-base", "HEAD", "origin/main"],
            cwd=REPO,
            stderr=subprocess.DEVNULL,
        )
        return out.decode().strip()
    except subprocess.CalledProcessError:
        return "3be1818b37ec03ad5e3c7536fa600c0991d484c5"


def hour_body_matches_day_copy(seed: dict) -> bool:
    cov = seed.get("coverage") or {}
    hour_cov = cov.get("hour") if isinstance(cov, dict) else {}
    if not (isinstance(hour_cov, dict) and hour_cov.get("hour_copied_from_day")):
        return True
    day_scores = {int(r["netuid"]): r.get("total_score") for r in seed.get("day") or []}
    for row in seed.get("hour") or []:
        nu = int(row["netuid"])
        if day_scores.get(nu) != row.get("total_score"):
            return False
        if row.get("source") != "copied_from_day":
            return False
    return True


def legacy_digest_only_gate(seed: dict, base_seed: dict) -> Tuple[bool, str]:
    """Pre-strengthening gate (day + input_digest vs base only)."""
    if seed.get("scorer_digest") == base_seed.get("scorer_digest"):
        return True, "skip_same_scorer"
    if seed["provenance"]["input_digest"] == base_seed["provenance"]["input_digest"]:
        return False, "input_digest unchanged"
    if day_fingerprint(seed) == day_fingerprint(base_seed):
        return False, "day_fp unchanged"
    return True, "ok"


def strengthened_gate_failures(seed: dict, base_seed: dict) -> List[str]:
    failures: List[str] = []
    if seed.get("scorer_digest") == base_seed.get("scorer_digest"):
        return failures
    prov = seed.get("provenance") or {}
    base_prov = base_seed.get("provenance") or {}
    if prov.get("input_digest") == base_prov.get("input_digest"):
        failures.append("input_digest_unchanged_vs_base")
    if day_fingerprint(seed) == day_fingerprint(base_seed):
        failures.append("day_fp_unchanged_vs_base")
    if hour_fingerprint(seed) == hour_fingerprint(base_seed):
        failures.append("hour_fp_unchanged_vs_base")
    if not hour_body_matches_day_copy(seed):
        failures.append("hour_stale_vs_day")
    expected = expected_input_digest(seed)
    if expected is None:
        failures.append("missing_tradable_rows_canon")
    elif prov.get("input_digest") != expected:
        failures.append("input_digest_mismatch_compute")
    return failures


def dishonest_partial_restamp_fixture(seed: dict, base_seed: dict) -> dict:
    attack = copy.deepcopy(seed)
    attack["hour"] = copy.deepcopy(base_seed["hour"])
    attack["provenance"]["input_digest"] = "f" * 64
    if attack.get("day"):
        attack["day"][0]["total_score"] = float(attack["day"][0]["total_score"]) + 0.01
    return attack