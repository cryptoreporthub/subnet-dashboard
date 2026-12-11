"""Backfill missing council expert labels on prediction ledger rows."""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Dict

from internal.council.expert_attribution import CANONICAL_EXPERTS, resolve_expert_attribution
from internal.learning.predictions_store import (
    PersistOutcome,
    load_predictions,
    merge_ledger_changes,
)


def backfill_expert_attribution(*, dry_run: bool = True) -> Dict[str, Any]:
    """Re-derive expert labels from signal_impact / pick metadata (expert fields only)."""
    data = load_predictions(fail_closed=True)
    before = deepcopy(data)
    would_update = 0
    updated = 0
    still_unknown = 0
    skipped_conflicts = 0
    by_source: Dict[str, int] = {}

    for bucket in ("predictions", "resolved"):
        for row in data.get(bucket) or []:
            if not isinstance(row, dict):
                continue
            expert, source = resolve_expert_attribution(row)
            if not expert:
                still_unknown += 1
                continue
            current = str(row.get("expert") or "").lower().strip()
            if current == expert and current in CANONICAL_EXPERTS:
                continue
            would_update += 1
            by_source[source] = by_source.get(source, 0) + 1
            if dry_run:
                continue
            row["expert"] = expert
            if source != "existing":
                row["expert_attribution_source"] = source
            updated += 1

    if not dry_run and updated > 0:
        # Only expert labels change here, so keep the stored stats block as it was.
        result = merge_ledger_changes(
            before, data, caller="expert_backfill", trigger="expert_backfill",
            stats_fn=lambda fresh: fresh.get("stats") or {},
        )
        if result.outcome is not PersistOutcome.APPLIED:
            reason = result.reason.value if result.reason is not None else "persist_refused"
            return {"ok": False, "reason": reason, "updated": 0}
        updated = len(result.committed_keys)
        skipped_conflicts = len(result.conflicts)

    return {
        "dry_run": bool(dry_run),
        "would_update": would_update,
        "updated": updated,
        "still_unknown": still_unknown,
        "skipped_conflicts": skipped_conflicts,
        "by_source": by_source,
    }
