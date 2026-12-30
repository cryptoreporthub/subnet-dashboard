"""Shared market_context enrichment for council scoring (snapshot + hot paths)."""

from __future__ import annotations

import copy
from typing import Any, Dict, Optional


def enrich_scoring_market_context(
    market_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Hoist scenario memory and read-only soul_map dials once per scoring batch."""
    ctx = dict(market_context or {})
    if "scenario_memory_scenarios" not in ctx:
        try:
            from internal.council import scenario_memory

            ctx["scenario_memory_scenarios"] = scenario_memory.get_scenarios(limit=300)
        except Exception:
            ctx["scenario_memory_scenarios"] = []
    if "impact_strength" not in ctx:
        try:
            from internal.council.weights import load_impact_strength

            ctx["impact_strength"] = float(load_impact_strength())
        except Exception:
            ctx["impact_strength"] = 1.0
    if "signal_weights" not in ctx:
        try:
            from internal.council.weights import SOUL_MAP_PATH, load_signal_weights

            ctx["signal_weights"] = load_signal_weights(SOUL_MAP_PATH)
        except Exception:
            pass
    if "soul_map_dispositions_by_netuid" not in ctx:
        dispositions: Dict[str, Any] = {}
        try:
            from internal.council.weights import SOUL_MAP_PATH, _load_raw

            raw = _load_raw(SOUL_MAP_PATH, copy_blob=False)
            sms = raw.get("soul_map_state") or raw.get("adversarial_state") or {}
            for block_key in ("message_intel_dispositions", "pump_dispositions"):
                block = sms.get(block_key)
                if not isinstance(block, dict):
                    continue
                for key, payload in block.items():
                    if isinstance(payload, dict):
                        dispositions.setdefault(str(key), copy.deepcopy(payload))
        except Exception:
            dispositions = {}
        ctx["soul_map_dispositions_by_netuid"] = dispositions
    return ctx
