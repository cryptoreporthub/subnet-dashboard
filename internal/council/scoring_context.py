"""Shared market_context enrichment for council scoring (snapshot + hot paths)."""

from __future__ import annotations

from typing import Any, Dict, Optional


def enrich_scoring_market_context(
    market_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Hoist scenario memory once per scoring batch."""
    ctx = dict(market_context or {})
    if "scenario_memory_scenarios" not in ctx:
        try:
            from internal.council import scenario_memory

            ctx["scenario_memory_scenarios"] = scenario_memory.get_scenarios(limit=300)
        except Exception:
            ctx["scenario_memory_scenarios"] = []
    return ctx
