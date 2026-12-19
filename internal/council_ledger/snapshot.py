"""Resolve external scoring inputs once into a ScoringSnapshot."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence


@dataclass(frozen=True)
class ScoringSnapshot:
    subnets: Sequence[Mapping[str, Any]]
    as_of: str
    feed_source_raw: Optional[str] = None
    snapshot_status: Optional[str] = None
    snapshot_degraded: bool = False
    snapshot_resolved_at: Optional[str] = None
    market_context: Dict[str, Any] = field(default_factory=dict)
    extras: Dict[str, Any] = field(default_factory=dict)


def resolve_scoring_snapshot(
    subnets: Sequence[Mapping[str, Any]],
    feed_meta: Mapping[str, Any],
    *,
    as_of: str,
) -> ScoringSnapshot:
    """Single feed read — status/degraded carried from feed_meta (#1737)."""
    return ScoringSnapshot(
        subnets=list(subnets),
        as_of=as_of,
        feed_source_raw=feed_meta.get("feed_source_raw") or feed_meta.get("source"),
        snapshot_status=feed_meta.get("snapshot_status") or feed_meta.get("status"),
        snapshot_degraded=bool(feed_meta.get("snapshot_degraded") or feed_meta.get("degraded")),
        snapshot_resolved_at=feed_meta.get("snapshot_resolved_at") or feed_meta.get("resolved_at"),
        market_context=dict(feed_meta.get("market_context") or {}),
        extras=dict(feed_meta),
    )