"""
Council Weights — load / save / regime-aware adjustment of expert weights.

Weights persist in data/soul_map.json under `adversarial_state.council_weights`
(the canonical location read by MindmapBridge.get_expert_weights() and the
Selector). This keeps the learning loop's weight updates flowing straight
into the next pick generation.

Signal weights (per-signal, per-horizon) are also stored in the same file under
`adversarial_state.signal_weights` and are nudged individually when predictions
resolve (Option C — two-tier weighted scoring architecture).
"""

from __future__ import annotations

import copy
import json
import logging
import os
from typing import Any, Dict, List, Optional

from internal.learning.freeze import learning_frozen, log_skip

logger = logging.getLogger(__name__)

DEFAULT_WEIGHTS = {"quant": 1.0, "hype": 1.0, "dark_horse": 1.0, "technical": 1.0}
SOUL_MAP_PATH = os.path.join("data", "soul_map.json")

# Signal weight learning constants (shared with resolver.py)
_LEARNING_DELTA_CORRECT = 0.02
_LEARNING_DELTA_WRONG = -0.03
_LEARNING_MIN_WEIGHT = 0.1
_LEARNING_MAX_WEIGHT = 2.0

# Market-impact tilt: 0 = ignore size, 1 = default, 2 = aggressive small-cap bias.
DEFAULT_IMPACT_STRENGTH = 1.0
_IMPACT_STRENGTH_MIN = 0.0
_IMPACT_STRENGTH_MAX = 2.0
_IMPACT_STRENGTH_DELTA = 0.02


class ConcurrentWeightUpdate(RuntimeError):
    """A full-map replacement observed a newer weight map than its snapshot."""


# Per-signal, per-horizon default weights
DEFAULT_SIGNAL_WEIGHTS: Dict[str, Dict[str, float]] = {
    "hour": {
        "rsi_crossover": 1.0,
        "macd_cross": 1.0,
        "stochastic_reversal": 1.0,
        "momentum_shift": 1.0,
        "bollinger_squeeze": 1.0,
        "mfi_flow": 1.0,
        "cci_divergence": 1.0,
        "williams_r": 1.0,
        "keltner_channel": 1.0,
        "delegation_flow": 1.0,
        "staking_conviction": 1.0,
        "emission_momentum": 1.0,
        "registration_cost": 1.0,
    },
    "day": {
        "rsi_crossover": 1.0,
        "macd_cross": 1.0,
        "stochastic_reversal": 1.0,
        "momentum_shift": 1.0,
        "bollinger_squeeze": 1.0,
        "mfi_flow": 1.0,
        "cci_divergence": 1.0,
        "williams_r": 1.0,
        "keltner_channel": 1.0,
        "delegation_flow": 1.0,
        "staking_conviction": 1.0,
        "emission_momentum": 1.0,
        "registration_cost": 1.0,
    },
}

# Regime -> per-expert multiplier. >1 boosts, <1 dampens.
REGIME_ADJUSTMENTS: Dict[str, Dict[str, float]] = {
    "risk_on": {"quant": 1.05, "hype": 1.10, "dark_horse": 0.95, "technical": 1.05},
    "risk_off": {"quant": 1.05, "hype": 0.85, "dark_horse": 1.10, "technical": 1.05},
    "chop": {"quant": 1.00, "hype": 0.95, "dark_horse": 1.00, "technical": 1.00},
    "high_volatility": {
        "quant": 0.95,
        "hype": 1.05,
        "dark_horse": 0.95,
        "technical": 1.10,
    },
}


def _load_raw(path: str = SOUL_MAP_PATH, *, copy_blob: bool = True) -> Dict[str, Any]:
    from internal.store.soul_map_io import read_soul_map

    return read_soul_map(path, copy_blob=copy_blob)


def _persist_ok(outcome: Any) -> bool:
    """True when the serialized blob now matches intent (applied or canonical no-op)."""
    from internal.store.soul_map_io import WriteOutcome

    return outcome in (WriteOutcome.APPLIED, WriteOutcome.DECLINED)


def _persist_applied(outcome: Any) -> bool:
    """True only when bytes on disk changed."""
    from internal.store.soul_map_io import WriteOutcome

    return outcome is WriteOutcome.APPLIED


def _write_mutate(mutator: Any, path: str) -> tuple[bool, bool]:
    from internal.store.soul_map_io import write_soul_map

    result = write_soul_map(mutator, path, raise_on_lock_timeout=False)
    return _persist_ok(result.outcome), _persist_applied(result.outcome)


def _save_raw(data: Dict[str, Any], path: str = SOUL_MAP_PATH) -> bool:
    """Replace the serialized blob; callers intentionally provide full-blob state."""
    from internal.store.soul_map_io import write_soul_map

    result = write_soul_map(
        lambda blob: (blob.clear(), blob.update(data)),
        path,
        raise_on_lock_timeout=False,
    )
    return _persist_ok(result.outcome)


def _mutate_raw(mutator: Any, path: str = SOUL_MAP_PATH) -> bool:
    """Apply a mutation to the latest serialized blob under the store lock."""
    ok, _ = _write_mutate(mutator, path)
    return ok


def normalize_council_weights(raw: Dict[str, float]) -> Dict[str, float]:
    """Merge legacy ``contrarian`` into ``dark_horse``; return canonical experts only.

    When both keys exist, prefer ``dark_horse`` (the actively nudged slot). The old
    ``max(contrarian, dark_horse)`` merge pinned stale high contrarian values and
    masked downward learning on dark_horse.
    """
    merged: Dict[str, float] = {}
    contrarian = 0.0
    for key, val in (raw or {}).items():
        name = str(key).lower().strip()
        try:
            fval = float(val)
        except (TypeError, ValueError):
            continue
        if name == "contrarian":
            contrarian = max(contrarian, fval)
            continue
        if name in ("darkhorse", "dark_horse"):
            name = "dark_horse"
        merged[name] = fval
    if contrarian and "dark_horse" not in merged:
        merged["dark_horse"] = contrarian
    out = dict(DEFAULT_WEIGHTS)
    for name in DEFAULT_WEIGHTS:
        if name in merged:
            out[name] = merged[name]
    return out


def _council_weight_snapshot(data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Return the canonical serialized council map used for CAS/read fallback."""
    adv = data.get("adversarial_state")
    if isinstance(adv, dict) and isinstance(adv.get("council_weights"), dict):
        return adv["council_weights"]
    sms = data.get("soul_map_state")
    if isinstance(sms, dict) and isinstance(sms.get("expert_weights"), dict):
        return sms["expert_weights"]
    root = data.get("expert_weights")
    return root if isinstance(root, dict) else None


def _raw_has_legacy_contrarian(data: Dict[str, Any]) -> bool:
    """True when soul_map still stores a separate contrarian weight key."""
    for slot in (
        (data.get("adversarial_state") or {}).get("council_weights"),
        data.get("expert_weights"),
        (data.get("soul_map_state") or {}).get("expert_weights"),
    ):
        if not isinstance(slot, dict):
            continue
        if any(str(k).lower().strip() == "contrarian" for k in slot):
            return True
    return False


ARCHIVE_REPLAY_MIN_CURRENT = 5
PREDICTIONS_ARCHIVE_DIR = os.environ.get(
    "PREDICTIONS_ARCHIVE_DIR", "data/predictions_archive"
)
# ponytail: ±6% from 1.0 still reads as EVEN in UI after a single nudge (e.g. quant 1.04)
NEAR_FLAT_MAX_DEVIATION = 0.06


def _row_replay_key(row: Dict[str, Any]) -> str:
    rid = row.get("id")
    if rid is not None and str(rid).strip():
        return str(rid)
    return f"{row.get('netuid')}-{row.get('created_at')}-{row.get('resolved_at')}"


def _load_predictions_blob(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except Exception:
        data = {}
    return data if isinstance(data, dict) else {}


def _replay_rows_from_blob(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    from internal.council.grading import is_excluded_from_learning_eval
    from internal.council.grading import is_pump_desk_claim

    rows = [
        row
        for row in (data.get("resolved") or [])
        if isinstance(row, dict)
        and row.get("correct") is not None
        and row.get("outcome") not in _SKIP_OUTCOMES
        and not is_pump_desk_claim(row)
        and not is_excluded_from_learning_eval(row)
    ]
    rows.sort(
        key=lambda row: str(row.get("resolved_at") or row.get("created_at") or "")
    )
    return rows


def _archive_replay_rows(archive_dir: Optional[str] = None) -> List[Dict[str, Any]]:
    """Load pre-epoch archive resolved rows for weight replay when current epoch is thin."""
    root = archive_dir or PREDICTIONS_ARCHIVE_DIR
    try:
        from scripts.measure_accuracy_archive import load_archive

        blob = load_archive(root)
        for error in blob.get("archive_errors", []):
            logger.warning("archive replay skipped %s: %s", error.get("file"), error.get("error"))
    except Exception:
        logger.exception("archive replay could not load %s", root)
        return []
    return _replay_rows_from_blob(blob)


def merged_replay_rows(
    predictions_path: Optional[str] = None,
    *,
    include_archive: bool = True,
    archive_dir: Optional[str] = None,
    min_current_for_archive: int = ARCHIVE_REPLAY_MIN_CURRENT,
) -> tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Current-epoch rows plus archive backfill when graded count is below threshold."""
    path = predictions_path
    if path is None:
        from internal.learning.predictions_store import PREDICTIONS_PATH

        path = PREDICTIONS_PATH
    current = _replay_rows_from_blob(_load_predictions_blob(path))
    meta: Dict[str, Any] = {
        "current_graded": len(current),
        "archive_graded": 0,
        "archive_used": False,
        "total_graded": len(current),
    }
    if not include_archive or len(current) >= min_current_for_archive:
        return current, meta

    archive_rows = _archive_replay_rows(archive_dir)
    meta["archive_graded"] = len(archive_rows)
    if not archive_rows:
        return current, meta

    seen = {_row_replay_key(row) for row in current}
    merged = list(current)
    for row in archive_rows:
        key = _row_replay_key(row)
        if key in seen:
            continue
        seen.add(key)
        merged.append(row)
    merged.sort(
        key=lambda row: str(row.get("resolved_at") or row.get("created_at") or "")
    )
    meta["archive_used"] = True
    meta["total_graded"] = len(merged)
    return merged, meta


def count_merged_replay_rows(
    predictions_path: Optional[str] = None,
    *,
    include_archive: bool = True,
) -> int:
    """Graded replay row count, including archive when current epoch is thin."""
    _, meta = merged_replay_rows(predictions_path, include_archive=include_archive)
    return int(meta.get("total_graded") or 0)


def replay_weights_from_predictions(
    predictions_path: Optional[str] = None,
    *,
    include_archive: bool = True,
) -> Dict[str, float]:
    """Rebuild council weights by replaying graded prediction nudges from defaults."""
    from internal.council.capture import (
        BAND_HIT,
        BAND_MISS,
        BAND_NEAR_HIT,
        capture_from_row,
        capture_mode_enabled,
    )
    from internal.council.signal_expert import expert_for_replay_row

    rows, _ = merged_replay_rows(predictions_path, include_archive=include_archive)
    weights = dict(DEFAULT_WEIGHTS)
    capture_on = capture_mode_enabled()
    for row in rows:
        expert = expert_for_replay_row(row)
        if not expert or expert not in weights:
            continue
        if capture_on:
            cap = capture_from_row(row)
            if cap.band == BAND_HIT:
                delta = _LEARNING_DELTA_CORRECT
            elif cap.band == BAND_NEAR_HIT:
                delta = _LEARNING_DELTA_CORRECT * float(cap.capture_capped or 0.0)
            elif cap.band == BAND_MISS:
                delta = _LEARNING_DELTA_WRONG
            else:
                continue
        else:
            delta = (
                _LEARNING_DELTA_CORRECT if row.get("correct") else _LEARNING_DELTA_WRONG
            )
        weights[expert] = round(
            max(
                _LEARNING_MIN_WEIGHT,
                min(_LEARNING_MAX_WEIGHT, float(weights[expert]) + delta),
            ),
            4,
        )
    return weights


def soft_blend_weights(
    replayed: Dict[str, float],
    *,
    prior: Optional[Dict[str, float]] = None,
    replay_share: float = 0.7,
) -> Dict[str, float]:
    """Soft reset: blend replayed weights with prior (defaults when omitted)."""
    base = prior if prior is not None else dict(DEFAULT_WEIGHTS)
    share = max(0.0, min(1.0, float(replay_share)))
    out: Dict[str, float] = {}
    for name in DEFAULT_WEIGHTS:
        r = float(replayed.get(name, DEFAULT_WEIGHTS[name]))
        p = float(base.get(name, DEFAULT_WEIGHTS[name]))
        out[name] = round(share * r + (1.0 - share) * p, 4)
    return normalize_council_weights(out)


def apply_rebase_guards(
    proposed: Dict[str, float],
    rows: List[Dict[str, Any]],
    *,
    now_iso: Optional[str] = None,
) -> Dict[str, float]:
    """§2.4 cert-gated rebase: data-derived targets, no-evidence-no-leverage, stale decay.

    - Expert may not leave ±25% of 1.0 without ≥10 published graded rows.
    - Stale (no published graded row within GRADING_STALE_DAYS=14) decays 50%
      of remaining distance toward 1.0 per rebalance cycle.
    - Empty evidence population clamps straight to 1.0.
    """
    from datetime import datetime, timedelta, timezone

    from internal.accuracy_lift.populations import is_council_trust_row

    stale_days = int(_env_int("GRADING_STALE_DAYS", 14))
    now = datetime.now(timezone.utc)
    if now_iso:
        try:
            now = datetime.fromisoformat(str(now_iso).replace("Z", "+00:00"))
        except ValueError:
            pass
    cutoff = now - timedelta(days=stale_days)

    counts: Dict[str, int] = {name: 0 for name in DEFAULT_WEIGHTS}
    last_ts: Dict[str, datetime] = {}
    for row in rows:
        if not isinstance(row, dict) or not is_council_trust_row(row):
            continue
        from internal.council.signal_expert import expert_for_replay_row

        expert = expert_for_replay_row(row)
        if expert not in counts:
            continue
        counts[expert] += 1
        ts_raw = row.get("resolved_at") or row.get("created_at")
        if ts_raw:
            try:
                ts = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
                prev = last_ts.get(expert)
                if prev is None or ts > prev:
                    last_ts[expert] = ts
            except ValueError:
                pass

    out = dict(DEFAULT_WEIGHTS)
    for name in DEFAULT_WEIGHTS:
        target = float(proposed.get(name, 1.0))
        n = counts[name]
        if n == 0:
            out[name] = 1.0
            continue
        if n < 10:
            target = max(0.75, min(1.25, target))
        last = last_ts.get(name)
        if last is None or last < cutoff:
            # 50% of remaining distance toward 1.0
            target = target + 0.5 * (1.0 - target)
        out[name] = round(
            max(_LEARNING_MIN_WEIGHT, min(_LEARNING_MAX_WEIGHT, target)), 4
        )
    return out


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return default


def rebalance_council_weights(
    *,
    predictions_path: Optional[str] = None,
    soul_map_path: Optional[str] = None,
    replay_share: float = 0.7,
    save: bool = True,
) -> Dict[str, Any]:
    """Slice R — replay ledger with re-attribution, soft-blend, optional persist."""
    from internal.council.grading import is_pump_desk_claim
    from internal.council.signal_expert import expert_for_replay_row

    path = predictions_path
    if path is None:
        from internal.learning.predictions_store import PREDICTIONS_PATH

        path = PREDICTIONS_PATH
    soul = soul_map_path or SOUL_MAP_PATH
    before = load_weights(soul)
    frozen_save = save and learning_frozen()
    if frozen_save:
        log_skip("rebalance_council_weights", "save", soul)
        save = False
    merged_rows, merge_meta = merged_replay_rows(path)
    replayed = replay_weights_from_predictions(path)
    blended = soft_blend_weights(
        replayed, prior=dict(DEFAULT_WEIGHTS), replay_share=replay_share
    )

    rows_skipped_pump = 0
    try:
        data = _load_predictions_blob(path)
        for row in (data.get("resolved") or []) if isinstance(data, dict) else []:
            if not isinstance(row, dict) or row.get("correct") is None:
                continue
            if row.get("outcome") in _SKIP_OUTCOMES:
                continue
            if is_pump_desk_claim(row):
                rows_skipped_pump += 1
    except Exception:
        pass

    rows_replayed = sum(1 for row in merged_rows if expert_for_replay_row(row))

    trail_emit_planned = 0
    trail_emit_committed = 0
    warnings: List[str] = []
    saved_ok = not save
    if save:
        if os.environ.get("GRADING_REBASE", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }:
            blended = apply_rebase_guards(blended, merged_rows)
        saved_ok, saved_applied = save_weights(
            blended, soul, expected_weights=before, return_outcome=True
        )
        if saved_ok and saved_applied:
            from internal.learning.trail_bus import emit_weight_change

            for name in DEFAULT_WEIGHTS:
                if abs(float(blended.get(name, 0)) - float(before.get(name, 0))) > 0.001:
                    trail_emit_planned += 1
                    try:
                        outcome = emit_weight_change(
                            name,
                            before=float(before.get(name, 1.0)),
                            after=float(blended.get(name, 1.0)),
                            reason="council_rebalance",
                        )
                        if getattr(outcome, "kind", None) == "committed":
                            trail_emit_committed += 1
                        else:
                            warnings.append("emit_weight_change")
                    except Exception:
                        logger.exception("rebalance_council_weights: emit_weight_change failed")
                        warnings.append("emit_weight_change")

    result = {
        "ok": saved_ok and trail_emit_committed == trail_emit_planned and not frozen_save,
        "saved": saved_ok if save else False,
        "trail_emitted": trail_emit_committed > 0,
        "trail_emit_planned": trail_emit_planned,
        "trail_emit_committed": trail_emit_committed,
        "warnings": warnings,
        "replay_share": replay_share,
        "rows_replayed": len(merged_rows),
        "rows_skipped_pump": rows_skipped_pump,
        "archive_used": bool(merge_meta.get("archive_used")),
        "current_graded": int(merge_meta.get("current_graded") or 0),
        "archive_graded": int(merge_meta.get("archive_graded") or 0),
        "before": before,
        "replayed": replayed,
        "after": blended,
    }
    if frozen_save:
        result["skipped"] = "learning_frozen"
    return result


def repair_stale_contrarian_weights(
    path: str = SOUL_MAP_PATH,
    predictions_path: Optional[str] = None,
) -> bool:
    """Drop legacy contrarian slot and replay learned weights from the ledger."""
    if learning_frozen():
        return False
    data = _load_raw(path, copy_blob=False)
    if not _raw_has_legacy_contrarian(data):
        return False
    if predictions_path is None:
        base = os.path.dirname(path) or "data"
        predictions_path = os.path.join(base, "predictions.json")
    weights = replay_weights_from_predictions(predictions_path)
    raw_weights = _council_weight_snapshot(data)
    return save_weights(
        weights, path, expected_weights=normalize_council_weights(raw_weights or {})
    )


def load_weights(path: Optional[str] = None) -> Dict[str, float]:
    """Read learned weights from soul_map.json, defaulting to DEFAULT_WEIGHTS."""
    path = path or SOUL_MAP_PATH
    for attempt in range(2):
        try:
            repair_stale_contrarian_weights(path)
            break
        except ConcurrentWeightUpdate as exc:
            if attempt == 1:
                raise ConcurrentWeightUpdate(
                    "legacy weight repair did not settle after bounded retries"
                ) from exc
    data = _load_raw(path, copy_blob=False)
    raw_weights = _council_weight_snapshot(data)
    if isinstance(raw_weights, dict):
        return normalize_council_weights(raw_weights)
    return dict(DEFAULT_WEIGHTS)


def load_weights_readonly(path: Optional[str] = None) -> Dict[str, float]:
    """Read learned weights without repairing or saving the soul map.

    For read-only callers such as the judge scorecard. load_weights() also replays and
    writes a legacy contrarian key, which a read-only caller must never do.
    """
    path = path or SOUL_MAP_PATH
    raw_weights = _council_weight_snapshot(_load_raw(path, copy_blob=False))
    if isinstance(raw_weights, dict):
        return normalize_council_weights(raw_weights)
    return dict(DEFAULT_WEIGHTS)


def load_weights_for_ui(path: Optional[str] = None) -> Dict[str, Any]:
    """split_v2 web — read council weights from worker volume when local data is absent.

    Proxy failure must not look like learned 1.0 weights. Callers map
    ``_proxy_degraded`` to the Part 0 degraded payload.
    """
    from internal.data_volume import needs_worker_volume_proxy

    if needs_worker_volume_proxy():
        try:
            from internal.worker_proxy import fetch_learning_stats_sync

            data = fetch_learning_stats_sync()
            expert_weights = data.get("expert_weights")
            if isinstance(expert_weights, dict) and expert_weights:
                return normalize_council_weights(expert_weights)
            return {"_proxy_degraded": True}
        except Exception:
            return {"_proxy_degraded": True}
    return load_weights(path)


def weights_are_default_flat(weights: Optional[Dict[str, float]] = None) -> bool:
    """True when every expert is still at the neutral 1.0 baseline."""
    src = weights if isinstance(weights, dict) else load_weights()
    return all(
        abs(float(src.get(name, 1.0)) - DEFAULT_WEIGHTS[name]) < 0.001
        for name in DEFAULT_WEIGHTS
    )


def weights_are_near_flat(
    weights: Optional[Dict[str, float]] = None,
    *,
    max_deviation: float = NEAR_FLAT_MAX_DEVIATION,
) -> bool:
    """True when all experts are within max_deviation of the 1.0 baseline."""
    src = weights if isinstance(weights, dict) else load_weights()
    band = max(0.0, float(max_deviation))
    return all(
        abs(float(src.get(name, 1.0)) - DEFAULT_WEIGHTS[name]) <= band
        for name in DEFAULT_WEIGHTS
    )


def maybe_rebalance_council_weights_on_boot() -> Optional[Dict[str, Any]]:
    """One-shot archive-aware rebalance on the volume owner (worker / inline volume).

    Runs when weights still look EVEN (near-flat) and the merged ledger has enough
    graded rows — including archive backfill when the current epoch is thin.
    """
    from internal.data_volume import data_dir_is_mounted_volume, has_local_volume_data
    from internal.run_mode import is_worker_mode

    owns_volume = is_worker_mode() or (
        data_dir_is_mounted_volume() and has_local_volume_data()
    )
    if not owns_volume:
        return None

    if learning_frozen():
        log_skip("maybe_rebalance_council_weights_on_boot", "boot", SOUL_MAP_PATH)
        return {"skipped": "learning_frozen"}

    flag = os.environ.get("COUNCIL_WEIGHT_REBALANCE_ON_BOOT", "off").strip().lower()
    force = flag in ("1", "true", "yes", "on")

    _, merge_meta = merged_replay_rows()
    graded = int(merge_meta.get("total_graded") or 0)
    if graded < 5:
        return None

    if not force:
        if not weights_are_near_flat():
            return None
        current = load_weights()
        replayed = replay_weights_from_predictions()
        blended = soft_blend_weights(
            replayed, prior=dict(DEFAULT_WEIGHTS), replay_share=0.7
        )
        if all(
            abs(float(blended.get(name, 1.0)) - float(current.get(name, 1.0))) < 0.02
            for name in DEFAULT_WEIGHTS
        ):
            return None

    return rebalance_council_weights(save=True)


def save_weights(
    weights: Dict[str, float],
    path: Optional[str] = None,
    *,
    expected_weights: Optional[Dict[str, float]] = None,
    return_outcome: bool = False,
):
    """Replace the full council weight map and mirror it to the root compatibility map.

    The replacement is applied to the latest locked blob, so unrelated keys are
    retained and a same-key caller wins by serialized write order. Callers that
    computed a map from a prior snapshot may pass ``expected_weights``; a newer
    map then raises ``ConcurrentWeightUpdate`` instead of silently overwriting it.

    With ``return_outcome=True``, returns ``(persist_ok, bytes_applied)`` for
    callers that must skip side effects when nothing was written.
    """
    outcome = _save_weights_outcome(
        weights, path, expected_weights=expected_weights
    )
    if return_outcome:
        return outcome
    return outcome[0]


def _save_weights_outcome(
    weights: Dict[str, float],
    path: Optional[str] = None,
    *,
    expected_weights: Optional[Dict[str, float]] = None,
) -> tuple[bool, bool]:
    """Like save_weights but returns (persist_ok, bytes_applied)."""
    path = path or SOUL_MAP_PATH
    if learning_frozen():
        log_skip("_save_weights_outcome", "council_weights", path)
        return False, False
    canonical = normalize_council_weights(weights)
    expected = (
        normalize_council_weights(expected_weights)
        if expected_weights is not None
        else None
    )

    def replace_weights(data: Dict[str, Any]) -> None:
        if expected is not None:
            current_raw = _council_weight_snapshot(data)
            current = normalize_council_weights(current_raw or {})
            if current != expected:
                raise ConcurrentWeightUpdate("weight map changed before replacement")
        current_raw = _council_weight_snapshot(data)
        current = normalize_council_weights(current_raw or {})
        rounded = {k: round(float(v), 4) for k, v in canonical.items()}
        root = data.get("expert_weights")
        root_norm = (
            normalize_council_weights(root) if isinstance(root, dict) else {}
        )
        # A legacy key in the two slots this write normalizes must be removed, even when the
        # normalized maps match. The soul_map_state slot is not rewritten here, as at base.
        def _has_contrarian(slot: Any) -> bool:
            return isinstance(slot, dict) and any(str(k).lower().strip() == "contrarian" for k in slot)

        adv_state = data.get("adversarial_state")
        council_slot = adv_state.get("council_weights") if isinstance(adv_state, dict) else None
        stale_slot = _has_contrarian(council_slot) or _has_contrarian(data.get("expert_weights"))
        if current == canonical and root_norm == canonical and not stale_slot:
            return
        adv = data.setdefault("adversarial_state", {})
        if not isinstance(adv, dict):
            adv = {}
            data["adversarial_state"] = adv
        adv["council_weights"] = rounded
        adv["last_weight_update"] = _now_iso()
        # Mirror to root expert_weights so legacy readers always see learned values.
        data["expert_weights"] = dict(rounded)

    return _write_mutate(replace_weights, path)


class SoulMapWriteRefused(RuntimeError):
    """The soul_map write behind a weight nudge did not apply."""


def nudge_expert(
    expert: Optional[str],
    correct: bool,
    path: Optional[str] = None,
    *,
    delta_correct: Optional[float] = None,
    delta_wrong: Optional[float] = None,
    scale: float = 1.0,
    raise_on_refused: bool = False,
) -> Optional[float]:
    """Single nudge path for resolver + feedback (§27-4). Returns new weight.

    None means no new weight: no expert, an expert missing from the map, or a refused
    write. A caller that must tell a refused write apart passes ``raise_on_refused``."""
    if not expert:
        return None
    path = path or SOUL_MAP_PATH
    if learning_frozen():
        log_skip("nudge_expert", expert, path)
        return None
    # Preserve the legacy contrarian-ledger repair that load_weights() used to
    # trigger before applying a nudge; the repair produces a fresh full map.
    try:
        repair_stale_contrarian_weights(path)
    except ConcurrentWeightUpdate:
        # Another same-process nudge repaired the legacy map first; the delta
        # below recomputes from that latest serialized state.
        pass
    base = (
        (delta_correct if delta_correct is not None else _LEARNING_DELTA_CORRECT)
        if correct
        else (delta_wrong if delta_wrong is not None else _LEARNING_DELTA_WRONG)
    )
    delta = round(base * max(0.0, float(scale)), 4)
    desired: Optional[float] = None

    def apply_delta(data: Dict[str, Any]) -> None:
        nonlocal desired
        adv = data.get("adversarial_state")
        raw = adv.get("council_weights") if isinstance(adv, dict) else None
        if not isinstance(raw, dict):
            sms = data.get("soul_map_state")
            raw = sms.get("expert_weights") if isinstance(sms, dict) else None
        if not isinstance(raw, dict):
            raw = data.get("expert_weights")
        weights = normalize_council_weights(raw if isinstance(raw, dict) else {})
        if expert not in weights:
            return
        before = float(weights[expert])
        desired = round(
            max(_LEARNING_MIN_WEIGHT, min(_LEARNING_MAX_WEIGHT, before + delta)),
            4,
        )
        weights[expert] = desired
        canonical = {k: round(float(v), 4) for k, v in weights.items()}
        adv = data.setdefault("adversarial_state", {})
        if not isinstance(adv, dict):
            adv = {}
            data["adversarial_state"] = adv
        adv["council_weights"] = canonical
        adv["last_weight_update"] = _now_iso()
        data["expert_weights"] = dict(canonical)

    if not _mutate_raw(apply_delta, path):
        logger.warning("council weight nudge skipped: soul_map write did not apply")
        if raise_on_refused:
            raise SoulMapWriteRefused("council weight nudge refused")
        return None
    return desired


def detect_regime(market_data: Optional[Dict[str, Any]] = None) -> str:
    """Classify the market regime from aggregate market intelligence."""
    market_data = market_data or {}
    avg_change = float(market_data.get("avg_change_24h", 0) or 0)
    breadth = str(market_data.get("breadth", "neutral")).lower()
    volatility = float(market_data.get("volatility", 0) or 0)
    gainers = int(market_data.get("gainers", 0) or 0)
    losers = int(market_data.get("losers", 0) or 0)

    if volatility >= 8 or abs(avg_change) >= 8:
        return "high_volatility"
    if breadth == "bullish" or (gainers > losers * 1.5 and avg_change > 2):
        return "risk_on"
    if breadth == "bearish" or (losers > gainers * 1.5 and avg_change < -2):
        return "risk_off"
    return "chop"


def apply_regime_adjustment(weights: Dict[str, float], regime: str) -> Dict[str, float]:
    """Apply regime multipliers to a weight dict (does not normalize)."""
    adj = learned_regime_adjustment(regime)
    adjusted = {}
    for name, w in weights.items():
        adjusted[name] = w * adj.get(name, 1.0)
    return adjusted


_MIN_REGIME_SAMPLES = 5
_SKIP_OUTCOMES = frozenset({"duplicate", "expired", "ungradeable"})


def _expert_hits_by_regime() -> Dict[str, Dict[str, List[bool]]]:
    """Map regime → expert → graded correct flags from resolved predictions."""
    out: Dict[str, Dict[str, List[bool]]] = {}
    try:
        from internal.learning.predictions_store import load_predictions

        from internal.council.grading import is_excluded_from_learning_eval

        data = load_predictions()
        for pred in data.get("resolved") or []:
            if not isinstance(pred, dict):
                continue
            if pred.get("outcome") in _SKIP_OUTCOMES:
                continue
            correct = pred.get("correct")
            if correct is None:
                continue
            if is_excluded_from_learning_eval(pred):
                continue
            raw = pred.get("expert")
            if not isinstance(raw, str) or not raw.strip():
                continue
            expert = raw.lower().strip()
            if expert == "contrarian":
                expert = "dark_horse"
            # Skip catch-all / unknown — do not bake into any expert's hit rate.
            if expert == "unclassified" or expert not in DEFAULT_WEIGHTS:
                continue
            snap = (
                pred.get("subnet_snapshot")
                if isinstance(pred.get("subnet_snapshot"), dict)
                else {}
            )
            regime = detect_regime(snap) if snap else "chop"
            out.setdefault(regime, {}).setdefault(expert, []).append(bool(correct))
    except Exception:
        pass
    return out


def learned_regime_adjustment(regime: str) -> Dict[str, float]:
    """Blend static REGIME_ADJUSTMENTS with per-expert hit rates in this regime (§21 L7)."""
    static = dict(REGIME_ADJUSTMENTS.get(regime, {}))
    if learning_frozen():
        return static
    hits = _expert_hits_by_regime().get(regime, {})
    acc: Dict[str, float] = {}
    for name, rows in hits.items():
        if len(rows) >= _MIN_REGIME_SAMPLES:
            acc[name] = sum(rows) / len(rows)
    if not acc:
        return static
    baseline = sum(acc.values()) / len(acc)
    learned: Dict[str, float] = {}
    for name in DEFAULT_WEIGHTS:
        static_m = static.get(name, 1.0)
        if name in acc:
            # ponytail: ±10% cap on learned nudge vs static regime table
            delta = max(-0.10, min(0.10, acc[name] - baseline))
            learned[name] = round(static_m * (1.0 + delta), 4)
        else:
            learned[name] = static_m
    return learned


def effective_weights(
    market_data: Optional[Dict[str, Any]] = None,
    path: str = SOUL_MAP_PATH,
) -> Dict[str, float]:
    """Load learned weights and apply regime adjustment without persisting."""
    base = load_weights(path)
    regime = detect_regime(market_data)
    return apply_regime_adjustment(base, regime)


def effective_weights_readonly(market_data: Optional[Dict[str, Any]] = None) -> Dict[str, float]:
    """effective_weights for read-only callers. It never repairs or saves the soul map.

    With a legacy contrarian key and learning unfrozen, load_weights() replays and
    saves; this reads the raw snapshot, so the values can differ from the picks' view.
    """
    base = load_weights_readonly()
    return apply_regime_adjustment(base, detect_regime(market_data))


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Signal weights (per-signal, per-horizon)
# ---------------------------------------------------------------------------


def load_signal_weights(path: str = SOUL_MAP_PATH) -> Dict[str, Dict[str, float]]:
    """Read learned signal weights from soul_map.json, defaulting to DEFAULT_SIGNAL_WEIGHTS."""
    signal_weights = copy.deepcopy(DEFAULT_SIGNAL_WEIGHTS)
    data = _load_raw(path, copy_blob=False)
    adv = data.get("adversarial_state")
    if isinstance(adv, dict) and isinstance(adv.get("signal_weights"), dict):
        raw = adv["signal_weights"]
        for horizon in ("hour", "day"):
            if isinstance(raw.get(horizon), dict):
                for signal_name, default_val in DEFAULT_SIGNAL_WEIGHTS[horizon].items():
                    signal_weights[horizon][signal_name] = float(
                        raw[horizon].get(signal_name, default_val)
                    )
        return signal_weights
    return signal_weights


def save_signal_weights(
    signal_weights: Dict[str, Dict[str, float]],
    path: str = SOUL_MAP_PATH,
) -> None:
    """Replace the full signal-weight map against the latest locked blob."""
    if learning_frozen():
        log_skip("save_signal_weights", "signal_weights", path)
        return

    def replace_signal_weights(data: Dict[str, Any]) -> None:
        adv = data.setdefault("adversarial_state", {})
        if not isinstance(adv, dict):
            adv = {}
            data["adversarial_state"] = adv
        adv["signal_weights"] = {
            horizon: {k: round(float(v), 4) for k, v in weights.items()}
            for horizon, weights in signal_weights.items()
        }

    if not _mutate_raw(replace_signal_weights, path):
        raise RuntimeError("signal weight persist refused")


def nudge_signal_weight(
    horizon_type: str,
    signal_name: str,
    correct: bool,
    path: str = SOUL_MAP_PATH,
    *,
    scale: float = 1.0,
    extra: Optional[Dict[str, Any]] = None,
    raise_on_refused: bool = False,
) -> Optional[float]:
    """Nudge a single signal weight up (correct) or down (wrong), clamped to [0.1, 2.0].

    A refused write returns None, or raises ``SoulMapWriteRefused`` with ``raise_on_refused``."""
    base = _LEARNING_DELTA_CORRECT if correct else _LEARNING_DELTA_WRONG
    if learning_frozen():
        log_skip("nudge_signal_weight", f"{horizon_type}:{signal_name}", path)
        return None
    delta = base * max(0.0, float(scale))
    before = 1.0
    new_val = 1.0

    def apply_signal_delta(data: Dict[str, Any]) -> None:
        nonlocal before, new_val
        signal_weights = copy.deepcopy(DEFAULT_SIGNAL_WEIGHTS)
        adv = data.get("adversarial_state")
        raw = adv.get("signal_weights") if isinstance(adv, dict) else None
        if isinstance(raw, dict):
            for raw_horizon, raw_weights in raw.items():
                if isinstance(raw_weights, dict):
                    clean_weights = {}
                    for key, value in raw_weights.items():
                        try:
                            clean_weights[key] = float(value)
                        except (TypeError, ValueError):
                            continue
                    signal_weights.setdefault(raw_horizon, {}).update(clean_weights)
        horizon_weights = signal_weights.setdefault(horizon_type, {})
        before = float(horizon_weights.get(signal_name, 1.0))
        new_val = max(_LEARNING_MIN_WEIGHT, min(_LEARNING_MAX_WEIGHT, before + delta))
        horizon_weights[signal_name] = round(new_val, 4)
        target = data.setdefault("adversarial_state", {})
        if not isinstance(target, dict):
            target = {}
            data["adversarial_state"] = target
        target["signal_weights"] = {
            raw_horizon: {
                key: round(float(value), 4) for key, value in raw_weights.items()
            }
            for raw_horizon, raw_weights in signal_weights.items()
        }

    ok, applied = _write_mutate(apply_signal_delta, path)
    if not ok:
        logger.warning("signal weight nudge skipped: soul_map write did not apply")
        if raise_on_refused:
            raise SoulMapWriteRefused("signal weight nudge refused")
        return None
    if applied and abs(float(new_val) - before) > 0.0001:
        try:
            from internal.learning.trail_bus import emit_weight_change

            payload = {"horizon_type": horizon_type, "signal_name": signal_name}
            if extra:
                payload.update(extra)
            emit_weight_change(
                f"{horizon_type}:{signal_name}",
                before=before,
                after=float(new_val),
                reason="signal_resolve",
                correct=correct,
                extra=payload,
            )
        except Exception:
            pass
    return float(new_val)


def replay_signal_weights_from_predictions(
    predictions_path: Optional[str] = None,
    *,
    include_archive: bool = True,
) -> Dict[str, Dict[str, float]]:
    """Replay per-signal nudges. Capture mode uses stored/derived band+capture."""
    from internal.council.capture import (
        BAND_HIT,
        BAND_MISS,
        BAND_NEAR_HIT,
        capture_from_row,
        capture_mode_enabled,
    )

    rows, _ = merged_replay_rows(predictions_path, include_archive=include_archive)
    signal_weights = copy.deepcopy(DEFAULT_SIGNAL_WEIGHTS)
    capture_on = capture_mode_enabled()
    for row in rows:
        contrib = row.get("signal_contributions")
        if not isinstance(contrib, dict):
            continue
        horizon = str(row.get("horizon_type") or "hour")
        if horizon not in signal_weights:
            signal_weights[horizon] = {}
        if capture_on:
            cap = capture_from_row(row)
            if cap.band == BAND_HIT:
                delta = _LEARNING_DELTA_CORRECT
            elif cap.band == BAND_NEAR_HIT:
                delta = _LEARNING_DELTA_CORRECT * float(cap.capture_capped or 0.0)
            elif cap.band == BAND_MISS:
                delta = _LEARNING_DELTA_WRONG
            else:
                continue
        else:
            delta = (
                _LEARNING_DELTA_CORRECT if row.get("correct") else _LEARNING_DELTA_WRONG
            )
        names = row.get("active_signals") or list(contrib.keys())
        for signal_name in names:
            current = float(signal_weights[horizon].get(signal_name, 1.0))
            signal_weights[horizon][signal_name] = round(
                max(_LEARNING_MIN_WEIGHT, min(_LEARNING_MAX_WEIGHT, current + delta)),
                4,
            )
    return signal_weights


def load_impact_strength(path: Optional[str] = None) -> float:
    """Learned impact tilt from soul_map (default 1.0). Env IMPACT_STRENGTH overrides."""
    path = path or SOUL_MAP_PATH
    env = os.environ.get("IMPACT_STRENGTH")
    if env is not None and str(env).strip() != "":
        try:
            return max(_IMPACT_STRENGTH_MIN, min(_IMPACT_STRENGTH_MAX, float(env)))
        except (TypeError, ValueError):
            pass
    data = _load_raw(path, copy_blob=False)
    adv = data.get("adversarial_state")
    if isinstance(adv, dict) and adv.get("impact_strength") is not None:
        try:
            return max(
                _IMPACT_STRENGTH_MIN,
                min(_IMPACT_STRENGTH_MAX, float(adv["impact_strength"])),
            )
        except (TypeError, ValueError):
            pass
    return DEFAULT_IMPACT_STRENGTH


def save_impact_strength(strength: float, path: Optional[str] = None) -> float:
    """Persist impact_strength under adversarial_state for SimiVision learning."""
    path = path or SOUL_MAP_PATH
    if learning_frozen():
        log_skip("save_impact_strength", "impact_strength", path)
        return load_impact_strength(path)
    clamped = max(_IMPACT_STRENGTH_MIN, min(_IMPACT_STRENGTH_MAX, float(strength)))

    def replace_impact_strength(data: Dict[str, Any]) -> None:
        adv = data.setdefault("adversarial_state", {})
        if not isinstance(adv, dict):
            adv = {}
            data["adversarial_state"] = adv
        adv["impact_strength"] = round(clamped, 4)
        adv["last_impact_strength_update"] = _now_iso()

    if not _mutate_raw(replace_impact_strength, path):
        raise RuntimeError("impact strength persist refused")
    return clamped


def nudge_impact_strength(
    correct: bool,
    tier: Optional[str] = None,
    path: Optional[str] = None,
    *,
    raise_on_refused: bool = False,
) -> float:
    """Nudge impact strength after a resolved pick.

    Small/mid correct → strengthen tilt (thin names deserved the edge).
    Small/mid wrong → weaken (over-correction toward micros).
    Large correct → weaken (large caps still work; tilt was too harsh).
    Large wrong → strengthen (should have dampened large caps more).

    No-op when IMPACT_STRENGTH env override is set (manual dial locked).
    A refused write returns the loaded value, or raises ``SoulMapWriteRefused`` with ``raise_on_refused``.
    """
    path = path or SOUL_MAP_PATH
    if os.environ.get("IMPACT_STRENGTH", "").strip() != "":
        return load_impact_strength(path)
    if learning_frozen():
        log_skip("nudge_impact_strength", tier or "impact_strength", path)
        return load_impact_strength(path)
    tier_l = str(tier or "").lower()
    if tier_l == "large":
        delta = -_IMPACT_STRENGTH_DELTA if correct else _IMPACT_STRENGTH_DELTA
    else:
        # small / mid / unknown
        delta = _IMPACT_STRENGTH_DELTA if correct else -_IMPACT_STRENGTH_DELTA
    new_value = DEFAULT_IMPACT_STRENGTH

    def apply_impact_delta(data: Dict[str, Any]) -> None:
        nonlocal new_value
        adv = data.get("adversarial_state")
        current = DEFAULT_IMPACT_STRENGTH
        if isinstance(adv, dict) and adv.get("impact_strength") is not None:
            try:
                current = float(adv["impact_strength"])
            except (TypeError, ValueError):
                pass
        new_value = max(
            _IMPACT_STRENGTH_MIN, min(_IMPACT_STRENGTH_MAX, current + delta)
        )
        target = data.setdefault("adversarial_state", {})
        if not isinstance(target, dict):
            target = {}
            data["adversarial_state"] = target
        target["impact_strength"] = round(new_value, 4)
        target["last_impact_strength_update"] = _now_iso()

    if not _mutate_raw(apply_impact_delta, path):
        logger.warning("impact strength nudge skipped: soul_map write did not apply")
        if raise_on_refused:
            raise SoulMapWriteRefused("impact strength nudge refused")
        return load_impact_strength(path)
    return new_value


def compute_weighted_signal_score(
    signal_values: Dict[str, float],
    horizon_type: str,
    signal_weights: Dict[str, Dict[str, float]],
) -> float:
    """Compute weighted average of signal values using per-horizon signal weights."""
    horizon_weights = signal_weights.get(horizon_type, signal_weights.get("day", {}))
    weighted_sum = 0.0
    total_weight = 0.0
    for signal_name, value in signal_values.items():
        weight = horizon_weights.get(signal_name, 1.0)
        weighted_sum += value * weight
        total_weight += weight
    return round(weighted_sum / total_weight, 4) if total_weight > 0 else 0.5
