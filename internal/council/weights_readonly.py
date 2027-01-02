"""Read-only council weights for callers that must never repair or save the soul map.

Kept out of weights.py: that module's source is part of the score-snapshot seed digest
(scorer_identity._SCORER_SOURCE_FILES), so adding code there changes the digest.
"""

from typing import Any, Dict, Optional

from internal.council import weights as _weights
from internal.council.weights import (
    DEFAULT_WEIGHTS,
    _council_weight_snapshot,
    _load_raw,
    apply_regime_adjustment,
    detect_regime,
    normalize_council_weights,
)


def load_weights_readonly(path: Optional[str] = None) -> Dict[str, float]:
    """Read learned weights without repairing or saving the soul map.

    For read-only callers such as the judge scorecard. load_weights() also replays and
    writes a legacy contrarian key, which a read-only caller must never do.
    """
    # Read the module attribute at call time, so a patched path is honoured.
    path = path or _weights.SOUL_MAP_PATH
    raw_weights = _council_weight_snapshot(_load_raw(path, copy_blob=False))
    if isinstance(raw_weights, dict):
        return normalize_council_weights(raw_weights)
    return dict(DEFAULT_WEIGHTS)


def effective_weights_readonly(market_data: Optional[Dict[str, Any]] = None) -> Dict[str, float]:
    """effective_weights for read-only callers. It never repairs or saves the soul map.

    With a legacy contrarian key and learning unfrozen, load_weights() replays and
    saves; this reads the raw snapshot, so the values can differ from the picks' view.
    """
    base = load_weights_readonly()
    return apply_regime_adjustment(base, detect_regime(market_data))
