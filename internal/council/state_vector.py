"""
Subnet state vector builder.

Provides a reusable, serializable state vector for a single subnet plus scoring
helpers used by the Selector's top-pick engine.
"""

import json as _json
import math as _math
import os as _os
import uuid as _uuid
from datetime import datetime as _dt, timedelta as _td, timezone as _tz
from typing import Any, Dict, List, Optional

from internal.indicators.price_fetcher import _DERIVED_PRICE_SOURCES, gecko_cache_entry_usable
# Hoisted (not swallowed at the call site) so F8 never fail-opens on a missing
# import; resolver/weights already import it top-level, so no cycle.
from internal.learning.freeze import learning_frozen


# ---------------------------------------------------------------------------
# Paths & constants
# ---------------------------------------------------------------------------
_PRICE_CACHE_PATH = _os.path.join("data", "price_cache.json")
_REGISTRY_PATH = _os.path.join("config", "registry.json")
_SIGNAL_TYPES_PATH = _os.path.join("config", "signal_types.json")


# ---------------------------------------------------------------------------
# Signal type metadata (mirrors server.py defaults)
# ---------------------------------------------------------------------------
def _load_signal_types() -> Dict[str, Any]:
    try:
        with open(_SIGNAL_TYPES_PATH, "r") as f:
            data = _json.load(f)
        return data.get("signal_types", data) or {}
    except Exception:
        return {
            "rsi_crossover": {"half_life_hours": 24, "description": "RSI threshold crossover", "default_direction": "bullish"},
            "macd_cross": {"half_life_hours": 48, "description": "MACD cross", "default_direction": "neutral"},
            "momentum_shift": {"half_life_hours": 12, "description": "Rate of change zero-cross", "default_direction": "neutral"},
            "stochastic_reversal": {"half_life_hours": 8, "description": "Stochastic reversal", "default_direction": "bullish"},
            "whale_accumulation": {"half_life_hours": 72, "description": "Whale accumulation", "default_direction": "bullish"},
            "social_sentiment": {"half_life_hours": 6, "description": "Social sentiment shift", "default_direction": "neutral"},
            "emission_change": {"half_life_hours": 168, "description": "Emission curve change", "default_direction": "neutral"},
            "funding_divergence": {"half_life_hours": 24, "description": "Funding rate divergence", "default_direction": "neutral"},
            "onchain_flow": {"half_life_hours": 48, "description": "On-chain flow anomaly", "default_direction": "neutral"},
        }


SIGNAL_TYPES = _load_signal_types()


# ---------------------------------------------------------------------------
# Price history helper
# ---------------------------------------------------------------------------
_PriceMemoKey = tuple[str, int, int, int]
_price_cache_memo: Optional[tuple[_PriceMemoKey, Dict[str, Any]]] = None


def _load_price_cache() -> Dict[str, Any]:
    global _price_cache_memo
    from internal.store.soul_map_io import read_blob_checked

    path = _PRICE_CACHE_PATH
    try:
        st = _os.stat(path)
        key: Optional[_PriceMemoKey] = (path, st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    if key is None:
        _price_cache_memo = None
        return {}
    if _price_cache_memo is not None and _price_cache_memo[0] == key:
        return _price_cache_memo[1]
    checked = read_blob_checked(_PRICE_CACHE_PATH)
    if checked.kind == "missing":
        _price_cache_memo = None
        return {}
    if checked.kind == "unreadable":
        prev = (
            _price_cache_memo[1]
            if _price_cache_memo is not None and _price_cache_memo[0][0] == _PRICE_CACHE_PATH
            else {}
        )
        _price_cache_memo = (key, prev)
        return prev
    if checked.kind == "transient":
        if _price_cache_memo is not None and _price_cache_memo[0][0] == _PRICE_CACHE_PATH:
            return _price_cache_memo[1]
        return {}
    data = checked.blob if isinstance(checked.blob, dict) else {}
    _price_cache_memo = (key, data)
    return data


def _empty_price_history() -> Dict[str, Any]:
    return {
        "closes": [],
        "highs": [],
        "lows": [],
        "volumes": [],
        "timestamps": [],
        "source": "unavailable",
    }


def _history_from_candles(candles: List[Dict[str, Any]], source: str) -> Dict[str, Any]:
    """Parse OHLCV rows; honest-empty when fewer than 30 closes."""
    closes: List[float] = []
    highs: List[float] = []
    lows: List[float] = []
    volumes: List[float] = []
    timestamps: List[str] = []
    for c in candles:
        cl = c.get("close")
        if cl is None:
            continue
        closes.append(float(cl))
        highs.append(float(c.get("high", cl)))
        lows.append(float(c.get("low", cl)))
        volumes.append(float(c.get("volume", 0) or 0))
        timestamps.append(c.get("timestamp", ""))
    if len(closes) < 30:
        return _empty_price_history()
    return {
        "closes": closes,
        "highs": highs,
        "lows": lows,
        "volumes": volumes,
        "timestamps": timestamps,
        "source": source,
    }


def _lazy_fill_price_candles(netuid: Any) -> List[Dict[str, Any]]:
    """On-demand OHLCV fetch when price_cache is cold (audit #16 / STATUS optional lever)."""
    try:
        from internal.indicators.price_fetcher import fetch_ohlcv

        candles = fetch_ohlcv(
            str(netuid),
            use_cache=True,
            allow_synthetic=False,
            cache_path=_PRICE_CACHE_PATH,
        )
        return candles if isinstance(candles, list) else []
    except Exception:
        return []


def _get_price_history(
    netuid: Any,
    sn: Dict[str, Any],
    *,
    allow_hydration: bool = True,
    market_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Return {closes, highs, lows, volumes, timestamps, source} for a subnet."""
    if isinstance(netuid, dict):
        netuid = netuid.get("id") or netuid.get("netuid") or netuid.get("subnet") or 0
    try:
        netuid_key: Any = int(netuid)
    except (TypeError, ValueError):
        netuid_key = str(netuid)

    mc = market_context or {}
    cache = mc.get("_price_cache_override")
    if not isinstance(cache, dict):
        cache = _load_price_cache()
    raw = cache.get(str(netuid_key)) or (
        cache.get(netuid_key) if isinstance(netuid_key, int) else None
    )
    if raw and isinstance(raw, dict):
        source = raw.get("source", "cached")
        # Derived candles are TAO/USD scaled by one alpha price: TAO's chart, not the subnet's.
        if source == "synthetic" or source in _DERIVED_PRICE_SOURCES:
            return _empty_price_history()
        if not gecko_cache_entry_usable(raw):
            raw = None
        if raw:
            hist = _history_from_candles(raw.get("candles") or [], source)
            if hist["closes"]:
                return hist

    if not allow_hydration:
        return _empty_price_history()

    candles = _lazy_fill_price_candles(netuid_key)
    if candles:
        cache = _load_price_cache()
        raw = cache.get(str(netuid_key)) or (
            cache.get(netuid_key) if isinstance(netuid_key, int) else None
        )
        if raw is None:
            return _history_from_candles(candles, "lazy_fill")
        if not isinstance(raw, dict):
            return _history_from_candles(candles, "lazy_fill")
        if raw.get("source") == "synthetic" or raw.get("source") in _DERIVED_PRICE_SOURCES:
            return _empty_price_history()
        if not gecko_cache_entry_usable(raw):
            return _empty_price_history()
        source = raw.get("source", "lazy_fill")
        return _history_from_candles(raw.get("candles") or candles, source)

    return _empty_price_history()


# ---------------------------------------------------------------------------
# Technical indicator helpers
# ---------------------------------------------------------------------------
def _sma(values: List[float], period: int) -> float:
    if len(values) < period or period <= 0:
        return 0.0
    return sum(values[-period:]) / period


def _ema(values: List[float], period: int) -> float:
    if not values:
        return 0.0
    k = 2 / (period + 1)
    ema = values[0]
    for v in values[1:]:
        ema = v * k + ema * (1 - k)
    return ema


def _compute_rsi_series(closes: List[float], period: int = 14) -> float:
    if len(closes) < period + 1:
        return 50.0
    gains, losses = 0.0, 0.0
    for i in range(1, period + 1):
        diff = closes[i] - closes[i - 1]
        if diff >= 0:
            gains += diff
        else:
            losses += -diff
    avg_gain = gains / period
    avg_loss = losses / period
    for i in range(period + 1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gain = diff if diff >= 0 else 0.0
        loss = -diff if diff < 0 else 0.0
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
    if avg_gain == 0 and avg_loss == 0:
        return 50.0
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100 - (100 / (1 + rs)), 1)


def _compute_rsi(price_changes: List[float], period: int = 14) -> float:
    if len(price_changes) < period:
        return 50.0
    gains, losses = 0, 0
    for c in price_changes[-period:]:
        if c >= 0:
            gains += c
        else:
            losses += abs(c)
    avg_gain = gains / period
    avg_loss = losses / period
    if avg_gain == 0 and avg_loss == 0:
        return 50.0
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100 - (100 / (1 + rs)), 1)


def _compute_stochastic(highs: List[float], lows: List[float], closes: List[float], period: int = 14) -> Dict[str, Any]:
    if len(closes) < period:
        return {"k": 50.0, "d": 50.0, "signal": "neutral"}
    hh = max(highs[-period:])
    ll = min(lows[-period:])
    close = closes[-1]
    if hh - ll == 0:
        k = 50.0
    else:
        k = ((close - ll) / (hh - ll)) * 100
    ks = []
    for j in range(3, 0, -1):
        end = len(closes) - j + 1
        start = end - period
        if start < 0:
            ks.append(k)
            continue
        h = max(highs[start:end])
        l = min(lows[start:end])
        c = closes[end - 1]
        ks.append(((c - l) / (h - l)) * 100 if (h - l) != 0 else 50.0)
    d = sum(ks) / len(ks)
    sig = "oversold" if k < 20 else "overbought" if k > 80 else "neutral"
    return {"k": round(k, 1), "d": round(d, 1), "signal": sig}


def _compute_bollinger(closes: List[float], period: int = 20, num_std: float = 2.0) -> Dict[str, Any]:
    if len(closes) < period:
        return {"upper": 0, "middle": 0, "lower": 0, "width": 0, "signal": "neutral"}
    window = closes[-period:]
    mid = sum(window) / period
    variance = sum((x - mid) ** 2 for x in window) / period
    sd = _math.sqrt(variance)
    upper = mid + num_std * sd
    lower = mid - num_std * sd
    price = closes[-1]
    sig = "overbought" if price > upper else "oversold" if price < lower else "neutral"
    return {"upper": round(upper, 4), "middle": round(mid, 4), "lower": round(lower, 4), "width": round(upper - lower, 4), "signal": sig}


def _compute_mfi(highs: List[float], lows: List[float], closes: List[float], volumes: List[float], period: int = 14) -> Dict[str, Any]:
    if len(closes) < period + 1:
        return {"value": 50.0, "signal": "neutral"}
    typical = [(highs[i] + lows[i] + closes[i]) / 3.0 for i in range(len(closes))]
    pos_flow, neg_flow = 0.0, 0.0
    for i in range(1, period + 1):
        rmf = typical[-i] * volumes[-i]
        prev = typical[-i - 1]
        if typical[-i] > prev:
            pos_flow += rmf
        elif typical[-i] < prev:
            neg_flow += rmf
    if neg_flow == 0:
        mfi = 100.0
    else:
        mfi = 100 - (100 / (1 + pos_flow / neg_flow))
    sig = "oversold" if mfi < 20 else "overbought" if mfi > 80 else "neutral"
    return {"value": round(mfi, 1), "signal": sig}


def _compute_cci(highs: List[float], lows: List[float], closes: List[float], period: int = 20) -> Dict[str, Any]:
    if len(closes) < period:
        return {"value": 0.0, "signal": "neutral"}
    typical = [(highs[i] + lows[i] + closes[i]) / 3.0 for i in range(len(closes))]
    window = typical[-period:]
    sma_t = sum(window) / period
    mean_dev = sum(abs(x - sma_t) for x in window) / period
    if mean_dev == 0:
        cci = 0.0
    else:
        cci = (typical[-1] - sma_t) / (0.015 * mean_dev)
    sig = "oversold" if cci < -100 else "overbought" if cci > 100 else "neutral"
    return {"value": round(cci, 1), "signal": sig}


def _compute_williams_r(highs: List[float], lows: List[float], closes: List[float], period: int = 14) -> Dict[str, Any]:
    if len(closes) < period:
        return {"value": -50.0, "signal": "neutral"}
    hh = max(highs[-period:])
    ll = min(lows[-period:])
    if hh - ll == 0:
        wr = -50.0
    else:
        wr = ((hh - closes[-1]) / (hh - ll)) * -100
    sig = "oversold" if wr < -80 else "overbought" if wr > -20 else "neutral"
    return {"value": round(wr, 1), "signal": sig}


def _compute_keltner(closes: List[float], highs: List[float], lows: List[float], period: int = 20, mult: float = 2.0) -> Dict[str, Any]:
    if len(closes) < period:
        return {"upper": 0, "middle": 0, "lower": 0, "signal": "neutral"}
    ema = _ema(closes[-period * 3:], period)
    trs = []
    for i in range(1, min(len(closes), period * 2)):
        tr = max(highs[-i] - lows[-i], abs(highs[-i] - closes[-i - 1]), abs(lows[-i] - closes[-i - 1]))
        trs.append(tr)
    atr = sum(trs) / len(trs) if trs else 0.0
    upper = ema + mult * atr
    lower = ema - mult * atr
    price = closes[-1]
    sig = "overbought" if price > upper else "oversold" if price < lower else "neutral"
    return {"upper": round(upper, 4), "middle": round(ema, 4), "lower": round(lower, 4), "signal": sig}


def _compute_macd_series(closes: List[float]) -> Dict[str, Any]:
    if len(closes) < 26:
        return {"macd": 0, "signal": 0, "histogram": 0, "crossover": "neutral"}
    ema12 = _ema(closes[-50:], 12)
    ema26 = _ema(closes[-60:], 26)
    macd_line = ema12 - ema26
    signal = macd_line * 0.9
    histogram = macd_line - signal
    crossover = "bullish" if histogram > 0 else "bearish" if histogram < 0 else "neutral"
    return {"macd": round(macd_line, 4), "signal": round(signal, 4), "histogram": round(histogram, 4), "crossover": crossover}


def _compute_ma_cross(prices: List[float]) -> Dict[str, Any]:
    if len(prices) < 25:
        return {"ma7": 0, "ma25": 0, "signal": "neutral"}
    ma7 = sum(prices[-7:]) / 7
    ma25_val = sum(prices[-25:]) / 25
    signal = "bullish" if ma7 > ma25_val else "bearish" if ma7 < ma25_val else "neutral"
    return {"ma7": round(ma7, 4), "ma25": round(ma25_val, 4), "signal": signal}


# ---------------------------------------------------------------------------
# Per-signal scoring helpers (0.0 = bearish, 0.5 = neutral, 1.0 = bullish)
# ---------------------------------------------------------------------------

def _score_rsi(rsi_raw: Any) -> float:
    """Score RSI: <30 oversold=bullish, >70 overbought=bearish, 30-70 linear."""
    if isinstance(rsi_raw, dict):
        val = float(rsi_raw.get("value", 50))
    else:
        val = float(rsi_raw) if rsi_raw else 50.0
    if val < 30:
        return round(0.7 + (30 - val) / 30.0 * 0.3, 4)
    elif val > 70:
        return round(0.3 - (val - 70) / 30.0 * 0.3, 4)
    else:
        return round(0.3 + (val - 30) / 40.0 * 0.4, 4)


def _score_macd(macd_raw: Dict[str, Any]) -> float:
    """Score MACD: bullish cross=0.7-1.0, bearish cross=0.0-0.3, neutral=0.5."""
    if not isinstance(macd_raw, dict):
        return 0.5
    crossover = macd_raw.get("crossover", "neutral")
    hist = float(macd_raw.get("histogram", 0) or 0)
    if crossover == "bullish":
        return round(min(1.0, 0.7 + abs(hist) * 0.5), 4)
    elif crossover == "bearish":
        return round(max(0.0, 0.3 - abs(hist) * 0.5), 4)
    return 0.5


def _score_stochastic(stoch_raw: Dict[str, Any]) -> float:
    """Score Stochastic: K<20 & K>D = bullish, K>80 & K<D = bearish."""
    if not isinstance(stoch_raw, dict):
        return 0.5
    k = float(stoch_raw.get("k", 50))
    d = float(stoch_raw.get("d", 50))
    if k < 20 and k > d:
        return round(0.7 + (20 - k) / 20.0 * 0.3, 4)
    elif k > 80 and k < d:
        return round(0.3 - (k - 80) / 20.0 * 0.3, 4)
    return 0.5


def _score_bollinger(boll_raw: Dict[str, Any]) -> float:
    """Score Bollinger: price below lower band=bullish, above upper= bearish."""
    if not isinstance(boll_raw, dict):
        return 0.5
    sig = boll_raw.get("signal", "neutral")
    if sig == "oversold":
        return 0.85
    elif sig == "overbought":
        return 0.15
    return 0.5


def _score_mfi(mfi_raw: Dict[str, Any]) -> float:
    """Score MFI: <20 oversold=bullish, >80 overbought=bearish, 20-80 linear."""
    if not isinstance(mfi_raw, dict):
        return 0.5
    val = float(mfi_raw.get("value", 50))
    if val < 20:
        return round(0.7 + (20 - val) / 20.0 * 0.3, 4)
    elif val > 80:
        return round(0.3 - (val - 80) / 20.0 * 0.3, 4)
    else:
        return round(0.3 + (val - 20) / 60.0 * 0.4, 4)


def _score_cci(cci_raw: Dict[str, Any]) -> float:
    """Score CCI: <-100 oversold=bullish, >100 overbought=bearish, -100-100 linear."""
    if not isinstance(cci_raw, dict):
        return 0.5
    val = float(cci_raw.get("value", 0))
    if val < -100:
        return round(0.7 + min(100, abs(val) - 100) / 100.0 * 0.3, 4)
    elif val > 100:
        return round(0.3 - min(100, val - 100) / 100.0 * 0.3, 4)
    else:
        return round(0.5 + val / 200.0, 4)


def _score_williams(williams_raw: Dict[str, Any]) -> float:
    """Score Williams %R: <-80 oversold=bullish, >-20 overbought=bearish."""
    if not isinstance(williams_raw, dict):
        return 0.5
    val = float(williams_raw.get("value", -50))
    if val < -80:
        return round(0.7 + min(20, abs(val) - 80) / 20.0 * 0.3, 4)
    elif val > -20:
        return round(0.3 - (val + 20) / 80.0 * 0.3, 4)
    else:
        return round(0.5 + (val + 50) / 60.0 * 0.2, 4)


def _score_keltner(keltner_raw: Dict[str, Any]) -> float:
    """Score Keltner: price below lower band=bullish, above upper=bearish."""
    if not isinstance(keltner_raw, dict):
        return 0.5
    sig = keltner_raw.get("signal", "neutral")
    if sig == "oversold":
        return 0.85
    elif sig == "overbought":
        return 0.15
    return 0.5


# ---------------------------------------------------------------------------
# On-chain scoring helpers (TaoStats signals)
# ---------------------------------------------------------------------------

def _score_delegation_flow(sn: Dict[str, Any]) -> float:
    """Score net delegation flow over 24h.
    
    Positive net flow (incoming > outgoing) = bullish.
    Negative net flow = bearish.
    Falls back to 0.5 (neutral) when no flow data is available.
    """
    incoming = float(sn.get("delegation_incoming_24h", 0) or 0)
    outgoing = float(sn.get("delegation_outgoing_24h", 0) or 0)
    net = incoming - outgoing
    if net > 0:
        return round(min(1.0, 0.6 + net / (incoming + outgoing + 1) * 0.4), 4)
    elif net < 0:
        return round(max(0.0, 0.4 - abs(net) / (incoming + outgoing + 1) * 0.4), 4)
    return 0.5


def _score_staking_conviction(sn: Dict[str, Any]) -> float:
    """Score average staking conviction (lockup duration).
    
    Increasing average conviction = holders locking longer = bullish.
    Decreasing = holders exiting = bearish.
    Falls back to 0.5 when no conviction data is available.
    """
    current_conviction = float(sn.get("avg_conviction_current", 0) or 0)
    prev_conviction = float(sn.get("avg_conviction_prev", 0) or 0)
    if current_conviction > 0 and prev_conviction > 0:
        change = (current_conviction - prev_conviction) / prev_conviction
        if change > 0.01:
            return round(min(1.0, 0.6 + change * 0.4), 4)
        elif change < -0.01:
            return round(max(0.0, 0.4 - abs(change) * 0.4), 4)
    return 0.5


def _score_emission_momentum(sn: Dict[str, Any]) -> float:
    """Score current emission rate vs 7-day average.
    
    Accelerating emission = more capital flowing to subnet = bullish.
    Decelerating = bearish.
    Falls back to 0.5 when no emission data is available.
    """
    current = float(sn.get("emission", 0) or 0)
    ema_7d = float(sn.get("emission_ema_7d", 0) or 0)
    if current > 0 and ema_7d > 0:
        ratio = current / ema_7d
        if ratio > 1.02:
            return round(min(1.0, 0.6 + (ratio - 1.02) * 0.4), 4)
        elif ratio < 0.98:
            return round(max(0.0, 0.4 - (0.98 - ratio) * 0.4), 4)
    return 0.5


def _score_registration_cost(sn: Dict[str, Any]) -> float:
    """Score registration cost trend.
    
    Rising registration cost = increasing demand to mine = bullish.
    Falling registration cost = decreasing demand = bearish.
    Falls back to 0.5 when no registration cost data is available.
    """
    current_cost = float(sn.get("registration_cost_current", 0) or 0)
    prev_cost = float(sn.get("registration_cost_prev", 0) or 0)
    if current_cost > 0 and prev_cost > 0:
        change = (current_cost - prev_cost) / prev_cost
        if change > 0.01:
            return round(min(1.0, 0.6 + change * 0.4), 4)
        elif change < -0.01:
            return round(max(0.0, 0.4 - abs(change) * 0.4), 4)
    return 0.5


def _degraded_technical_indicators(hist: Dict[str, Any]) -> Dict[str, Any]:
    """Honest-empty technical payload when history is unavailable (SciWeave Q6)."""
    neutral = 0.5
    return {
        "rsi": {"value": 50.0, "signal": "neutral"},
        "stochastic": {"k": 50.0, "d": 50.0, "signal": "neutral"},
        "bollinger": {"upper": 0.0, "middle": 0.0, "lower": 0.0, "width": 0.0, "signal": "neutral"},
        "mfi": {"value": 50.0, "signal": "neutral"},
        "cci": {"value": 0.0, "signal": "neutral"},
        "williams": {"value": -50.0, "signal": "neutral"},
        "keltner": {"upper": 0.0, "middle": 0.0, "lower": 0.0, "signal": "neutral"},
        "macd": {"macd": 0.0, "signal": 0.0, "histogram": 0.0, "crossover": "neutral"},
        "ma_cross": {"signal": "neutral"},
        "history_source": hist.get("source", "unavailable"),
        "history_length": len(hist.get("closes") or []),
        "degraded": True,
        "rsi_crossover": neutral,
        "macd_cross": neutral,
        "stochastic_reversal": neutral,
        "bollinger_squeeze": neutral,
        "mfi_flow": neutral,
        "cci_divergence": neutral,
        "williams_r": neutral,
        "keltner_channel": neutral,
    }


def _compute_technical_indicators(
    sn: Dict[str, Any],
    *,
    allow_hydration: bool = True,
    price_history: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Compute all 8 indicators and return per-signal scores."""
    hist = price_history if price_history is not None else _get_price_history(
        sn.get("netuid"),
        sn,
        allow_hydration=allow_hydration,
    )
    closes = hist.get("closes", [])
    if hist.get("source") in ("synthetic", "unavailable") or len(closes) < 30:
        return _degraded_technical_indicators(hist)
    highs = hist.get("highs", closes)
    lows = hist.get("lows", closes)
    volumes = hist.get("volumes", [])

    rsi_raw = _compute_rsi_series(closes, 14)

    macd_raw = _compute_macd_series(closes)
    stoch_raw = _compute_stochastic(highs, lows, closes)
    boll_raw = _compute_bollinger(closes)
    mfi_raw = _compute_mfi(highs, lows, closes, volumes)
    cci_raw = _compute_cci(highs, lows, closes)
    williams_raw = _compute_williams_r(highs, lows, closes)
    keltner_raw = _compute_keltner(closes, highs, lows)

    return {
        "rsi": {"value": rsi_raw, "signal": "overbought" if rsi_raw > 70 else "oversold" if rsi_raw < 30 else "neutral"},
        "stochastic": stoch_raw,
        "bollinger": boll_raw,
        "mfi": mfi_raw,
        "cci": cci_raw,
        "williams": williams_raw,
        "keltner": keltner_raw,
        "macd": macd_raw,
        "ma_cross": _compute_ma_cross(closes),
        "history_source": hist.get("source"),
        "history_length": len(closes),
        # Per-signal scores for weighted scoring
        "rsi_crossover": _score_rsi(rsi_raw),
        "macd_cross": _score_macd(macd_raw),
        "stochastic_reversal": _score_stochastic(stoch_raw),
        "bollinger_squeeze": _score_bollinger(boll_raw),
        "mfi_flow": _score_mfi(mfi_raw),
        "cci_divergence": _score_cci(cci_raw),
        "williams_r": _score_williams(williams_raw),
        "keltner_channel": _score_keltner(keltner_raw),
    }


def _compute_technical_score(
    sn: Dict[str, Any],
    horizon_type: str = "day",
    indicators: Optional[Dict[str, Any]] = None,
    market_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Compute weighted technical score for a specific horizon type.

    Uses per-signal, per-horizon weights from soul_map.json to produce a
    single technical score (0.0-1.0), signal contributions, and the set of
    active signals that deviated meaningfully from neutral.
    """
    from internal.council.weights import load_signal_weights

    if indicators is None:
        indicators = _compute_technical_indicators(sn, allow_hydration=False)
    if indicators.get("degraded"):
        return {
            "technical_score": 0.5,
            "signal_contributions": {},
            "active_signals": [],
            "horizon_type": horizon_type,
            "degraded": True,
            "history_source": indicators.get("history_source", "unavailable"),
            "history_length": indicators.get("history_length", 0),
        }

    signal_weights = market_context.get("signal_weights") if isinstance(market_context, dict) else None
    if not isinstance(signal_weights, dict):
        signal_weights = load_signal_weights()
    horizon_weights = signal_weights.get(horizon_type, signal_weights.get("day", {}))

    signal_names = [
        "rsi_crossover", "macd_cross", "stochastic_reversal",
        "bollinger_squeeze", "mfi_flow", "cci_divergence",
        "williams_r", "keltner_channel",
    ]

    weighted_sum = 0.0
    total_weight = 0.0
    contributions: Dict[str, Any] = {}

    for signal_name in signal_names:
        score = float(indicators.get(signal_name, 0.5))
        weight = float(horizon_weights.get(signal_name, 1.0))
        contributions[signal_name] = {
            "score": round(score, 4),
            "weight": round(weight, 4),
            "contribution": round(score * weight, 4),
        }
        weighted_sum += score * weight
        total_weight += weight

    tech_score = weighted_sum / total_weight if total_weight > 0 else 0.5

    return {
        "technical_score": round(tech_score, 4),
        "signal_contributions": contributions,
        "active_signals": [
            k for k, v in contributions.items()
            if v.get("score", 0.5) > 0.55 or v.get("score", 0.5) < 0.45
        ],
        "horizon_type": horizon_type,
    }


# ---------------------------------------------------------------------------
# Convergence detection
# ---------------------------------------------------------------------------
def _detect_oversold_convergence(indicators: Dict[str, Any]) -> Dict[str, Any]:
    keys = ["rsi", "stochastic", "mfi", "williams", "cci", "bollinger", "keltner"]
    hits = []
    for k in keys:
        v = indicators.get(k, {})
        if isinstance(v, dict) and v.get("signal") == "oversold":
            hits.append(k)
    return {
        "type": "oversold",
        "direction": "bullish",
        "count": len(hits),
        "total": len(keys),
        "agreement": round(len(hits) / len(keys), 2),
        "indicators": hits,
        "convergent": len(hits) >= 3,
    }


def _detect_overbought_convergence(indicators: Dict[str, Any]) -> Dict[str, Any]:
    keys = ["rsi", "stochastic", "mfi", "williams", "cci", "bollinger", "keltner"]
    hits = []
    for k in keys:
        v = indicators.get(k, {})
        if isinstance(v, dict) and v.get("signal") == "overbought":
            hits.append(k)
    return {
        "type": "overbought",
        "direction": "bearish",
        "count": len(hits),
        "total": len(keys),
        "agreement": round(len(hits) / len(keys), 2),
        "indicators": hits,
        "convergent": len(hits) >= 3,
    }


# ---------------------------------------------------------------------------
# HOT / SELL signal engine
# ---------------------------------------------------------------------------
def _compute_hot_signals(sn: Dict[str, Any], indicators: Dict[str, Any], convergence: Dict[str, Any]) -> Dict[str, Any]:
    score = 0
    reasons = []
    chg = float(sn.get("price_change_24h", 0) or 0)
    apy = float(sn.get("apy", 0) or 0)
    emission = float(sn.get("emission", 0) or 0)

    if convergence.get("type") == "oversold" and convergence.get("convergent"):
        score += 3
        reasons.append(f"Oversold convergence ({convergence.get('count')}/{convergence.get('total')} oscillators)")
    rsi = indicators.get("rsi", {})
    if isinstance(rsi, dict) and rsi.get("signal") == "oversold":
        score += 2
        reasons.append("RSI oversold reversal zone")
    macd = indicators.get("macd", {})
    if isinstance(macd, dict) and macd.get("crossover") == "bullish":
        score += 2
        reasons.append("MACD bullish crossover")
    if chg > 5:
        score += 2
        reasons.append(f"Strong 24h momentum (+{chg:.1f}%)")
    if apy > 30:
        score += 1
        reasons.append(f"High yield ({apy:.1f}% APY)")
    if emission > 3:
        score += 1
        reasons.append(f"Strong emission ({emission:.2f} TAO/day)")

    active = score >= 5
    return {
        "active": active,
        "score": score,
        "reasons": reasons or ["No strong bullish setup"],
        "label": "HOT" if active else None,
    }


def _compute_sell_signals(sn: Dict[str, Any], indicators: Dict[str, Any], convergence: Dict[str, Any]) -> Dict[str, Any]:
    score = 0
    reasons = []
    chg = float(sn.get("price_change_24h", 0) or 0)
    if convergence.get("type") == "overbought" and convergence.get("convergent"):
        score += 3
        reasons.append(f"Overbought convergence ({convergence.get('count')}/{convergence.get('total')} oscillators)")
    rsi = indicators.get("rsi", {})
    if isinstance(rsi, dict) and rsi.get("signal") == "overbought":
        score += 2
        reasons.append("RSI overbought distribution zone")
    macd = indicators.get("macd", {})
    if isinstance(macd, dict) and macd.get("crossover") == "bearish":
        score += 2
        reasons.append("MACD bearish crossover")
    if chg < -5:
        score += 2
        reasons.append(f"Sharp 24h drawdown ({chg:.1f}%)")
    if sn.get("is_overvalued"):
        score += 2
        reasons.append("Flagged overvalued")

    active = score >= 5
    return {
        "active": active,
        "score": score,
        "reasons": reasons or ["No strong bearish setup"],
        "label": "SELL ALERT" if active else None,
    }


# ---------------------------------------------------------------------------
# Signal impact engine
# ---------------------------------------------------------------------------
_SIGNAL_WEIGHT_ALIAS = {
    "cci_extreme": "cci_divergence",
    "williams_r_reversal": "williams_r",
    "emission_change": "emission_momentum",
    "mfi_divergence": "mfi_flow",
}


def _signal_weight_for_impact(
    signal_type: str,
    horizon_weights: Dict[str, float],
) -> float:
    key = _SIGNAL_WEIGHT_ALIAS.get(signal_type, signal_type)
    try:
        return float(horizon_weights.get(key, 1.0))
    except (TypeError, ValueError):
        return 1.0


def _compute_signal_impact(
    sn: Dict[str, Any],
    indicators: Dict[str, Any],
    hot: Dict[str, Any],
    sell: Dict[str, Any],
    *,
    horizon_type: str = "day",
    market_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    impacts: List[Dict[str, Any]] = []
    chg = float(sn.get("price_change_24h", 0) or 0)
    apy = float(sn.get("apy", 0) or 0)
    emission = float(sn.get("emission", 0) or 0)

    def _freshness(half_life_hours: float, age_hours: float = 1.0) -> float:
        if half_life_hours <= 0:
            return 1.0
        return round(0.5 ** (age_hours / half_life_hours), 3)

    def _add(signal_type: str, direction: str, magnitude_pct: float, horizon_hours: int, confidence: int, description: str) -> None:
        mag = round(abs(magnitude_pct), 2)
        impacts.append({
            "signal_type": signal_type,
            "description": description,
            "direction": direction,
            "magnitude_pct": mag,
            "confidence": confidence,
            "freshness": _freshness(horizon_hours),
            "predicted_move": f"predicted to move {'+' if direction == 'bullish' else '-' if direction == 'bearish' else ''}{mag:.1f}% within {horizon_hours} hours",
        })

    if indicators.get("degraded"):
        _add("rsi_crossover", "neutral", 0.0, 24, 0, "RSI unavailable (no price history)")
        _add("macd_cross", "neutral", 0.0, 48, 0, "MACD unavailable (no price history)")
        _add("stochastic_reversal", "neutral", 0.0, 8, 0, "Stochastic unavailable (no price history)")
        _add("bollinger_squeeze", "neutral", 0.0, 24, 0, "Bollinger unavailable (no price history)")
        _add("mfi_divergence", "neutral", 0.0, 16, 0, "MFI unavailable (no price history)")
        _add("cci_extreme", "neutral", 0.0, 12, 0, "CCI unavailable (no price history)")
        _add("williams_r_reversal", "neutral", 0.0, 10, 0, "Williams %R unavailable (no price history)")
    else:
        rsi = indicators.get("rsi", {})
        rsi_val = float(rsi.get("value", 50) if isinstance(rsi, dict) else rsi)
        if rsi_val < 30:
            _add("rsi_crossover", "bullish", (30 - rsi_val) * 0.12, 24, 75, f"RSI {rsi_val:.1f} oversold — mean-reversion bounce")
        elif rsi_val > 70:
            _add("rsi_crossover", "bearish", (rsi_val - 70) * 0.12, 24, 75, f"RSI {rsi_val:.1f} overbought — pullback risk")
        else:
            _add("rsi_crossover", "neutral", 0.8, 24, 50, f"RSI {rsi_val:.1f} neutral — no edge")

        macd = indicators.get("macd", {})
        if isinstance(macd, dict):
            macd_hist = float(macd.get("histogram", 0))
            crossover = macd.get("crossover", "neutral")
            direction = crossover if crossover in ("bullish", "bearish") else ("bullish" if macd_hist > 0 else "bearish" if macd_hist < 0 else "neutral")
            _add("macd_cross", direction, abs(macd_hist) * 8 + 0.5, 48, 70, f"MACD histogram {macd_hist:+.2f} ({crossover})")
        else:
            _add("macd_cross", "neutral", 0.5, 48, 50, "MACD unavailable")

        stoch = indicators.get("stochastic", {})
        if isinstance(stoch, dict):
            k = float(stoch.get("k", 50))
            signal = stoch.get("signal", "neutral")
            direction = "bullish" if signal == "oversold" else "bearish" if signal == "overbought" else "neutral"
            _add("stochastic_reversal", direction, abs(50 - k) * 0.08, 8, 65, f"Stochastic %K {k:.1f} ({signal})")
        else:
            _add("stochastic_reversal", "neutral", 0.5, 8, 50, "Stochastic unavailable")

        boll = indicators.get("bollinger", {})
        if isinstance(boll, dict):
            boll_signal = boll.get("signal", "neutral")
            direction = "bullish" if boll_signal == "oversold" else "bearish" if boll_signal == "overbought" else "neutral"
            _add("bollinger_squeeze", direction, 1.2 if direction != "neutral" else 0.4, 24, 60, f"Bollinger {boll_signal} (width {boll.get('width', 0):.2f})")
        else:
            _add("bollinger_squeeze", "neutral", 0.4, 24, 50, "Bollinger unavailable")

        mfi = indicators.get("mfi", {})
        if isinstance(mfi, dict):
            mfi_val = float(mfi.get("value", 50))
            if mfi_val < 30:
                _add("mfi_divergence", "bullish", (30 - mfi_val) * 0.1, 16, 62, f"MFI {mfi_val:.1f} oversold")
            elif mfi_val > 70:
                _add("mfi_divergence", "bearish", (mfi_val - 70) * 0.1, 16, 62, f"MFI {mfi_val:.1f} overbought")
            else:
                _add("mfi_divergence", "neutral", 0.5, 16, 50, f"MFI {mfi_val:.1f} neutral")
        else:
            _add("mfi_divergence", "neutral", 0.5, 16, 50, "MFI unavailable")

        cci = indicators.get("cci", {})
        if isinstance(cci, dict):
            cci_val = float(cci.get("value", 0))
            if cci_val < -100:
                _add("cci_extreme", "bullish", abs(cci_val + 100) * 0.02, 12, 60, f"CCI {cci_val:.1f} deeply oversold")
            elif cci_val > 100:
                _add("cci_extreme", "bearish", (cci_val - 100) * 0.02, 12, 60, f"CCI {cci_val:.1f} deeply overbought")
            else:
                _add("cci_extreme", "neutral", 0.5, 12, 50, f"CCI {cci_val:.1f} neutral")
        else:
            _add("cci_extreme", "neutral", 0.5, 12, 50, "CCI unavailable")

        wr = indicators.get("williams", {})
        if isinstance(wr, dict):
            wr_val = float(wr.get("value", -50))
            if wr_val < -80:
                _add("williams_r_reversal", "bullish", abs(wr_val + 80) * 0.06, 10, 63, f"Williams %R {wr_val:.1f} oversold")
            elif wr_val > -20:
                _add("williams_r_reversal", "bearish", (wr_val + 20) * 0.06, 10, 63, f"Williams %R {wr_val:.1f} overbought")
            else:
                _add("williams_r_reversal", "neutral", 0.5, 10, 50, f"Williams %R {wr_val:.1f} neutral")
        else:
            _add("williams_r_reversal", "neutral", 0.5, 10, 50, "Williams %R unavailable")

    if abs(chg) >= 5:
        direction = "bullish" if chg > 0 else "bearish"
        _add("momentum_shift", direction, abs(chg) * 0.5, 12, 72, f"24h change {chg:+.1f}% momentum")
    else:
        _add("momentum_shift", "neutral", 0.5, 12, 50, f"24h change {chg:+.1f}% muted")

    if emission > 1 and apy > 20:
        _add("emission_change", "bullish", emission * 0.3 + apy * 0.02, 168, 68, f"Emission {emission:.2f} TAO/day + {apy:.1f}% APY")
    elif emission < 0.05 or apy < 0:
        _add("emission_change", "bearish", 1.0, 168, 55, f"Weak emission {emission:.2f} / APY {apy:.1f}%")
    else:
        _add("emission_change", "neutral", 0.5, 168, 50, f"Emission {emission:.2f} TAO/day / APY {apy:.1f}%")

    mentions = int(sn.get("social_mentions", 0) or 0)
    if mentions > 1000:
        _add("social_sentiment", "bullish" if chg >= 0 else "bearish", 1.0, 6, 55, f"Social volume {mentions} mentions")
    elif mentions > 0:
        _add("social_sentiment", "neutral", 0.4, 6, 50, f"Social volume {mentions} mentions")

    if len(impacts) < 6:
        _add("market_breadth", "bullish" if chg >= 0 else "bearish", 0.6, 24, 50, "Market breadth filler")

    from internal.council.weights import load_signal_weights

    signal_weights = market_context.get("signal_weights") if isinstance(market_context, dict) else None
    if not isinstance(signal_weights, dict):
        signal_weights = load_signal_weights()
    horizon_weights = signal_weights.get(horizon_type, signal_weights.get("day", {}))
    net = 0.0
    for impact in impacts:
        direction = impact.get("direction")
        sign = 1.0 if direction == "bullish" else -1.0 if direction == "bearish" else 0.0
        mag = float(impact.get("magnitude_pct", 0) or 0)
        w = _signal_weight_for_impact(str(impact.get("signal_type", "")), horizon_weights)
        impact["learned_weight"] = round(w, 4)
        net += mag * sign * w
    # Same absolute signals move thin names more than large caps (Chutes vs micro).
    try:
        from internal.subnets.impact import impact_profile, scale_move_by_impact

        strength = _impact_strength_from_market_context(market_context)
        net_adj = scale_move_by_impact(net, sn, strength)
        impact_meta = impact_profile(sn, strength=strength)
    except Exception:
        net_adj = net
        impact_meta = {}
    return {
        "impacts": impacts[:12],
        "net_predicted_pct": round(net_adj, 2),
        "net_predicted_pct_raw": round(net, 2),
        "net_direction": "bullish" if net_adj > 0 else "bearish" if net_adj < 0 else "neutral",
        "hot_active": bool(hot.get("active")),
        "sell_active": bool(sell.get("active")),
        "dominant": "SELL ALERT" if sell.get("active") else ("HOT" if hot.get("active") else None),
        "market_impact": impact_meta,
    }


# ---------------------------------------------------------------------------
# Prediction helper (pure, no persistence)
# ---------------------------------------------------------------------------
def _expert_from_signal_source(source: Optional[str]) -> str:
    """Map signal labels to canonical Council experts (exclusive table)."""
    from internal.council.signal_expert import expert_from_signal_source

    return expert_from_signal_source(source)


def _expert_from_signal_impact(signal_impact: Optional[Dict[str, Any]]) -> str:
    from internal.council.signal_expert import expert_from_signal_impact

    return expert_from_signal_impact(signal_impact)


def _dominant_signal_label(signal_impact: Optional[Dict[str, Any]]) -> Optional[str]:
    from internal.council.signal_expert import dominant_signal_label

    return dominant_signal_label(signal_impact)





def clamp_prediction_horizon(
    horizon: int,
    predicted_pct: Optional[float] = None,
    *,
    horizon_type: str = "day",
    day_horizon_cap: Optional[int] = None,
) -> int:
    """Clamp prediction horizon — hour picks ≤4h; day picks use ``day_horizon_hours()``."""
    if horizon_type == "hour":
        cap = 4
    elif day_horizon_cap is not None:
        cap = int(day_horizon_cap)
    else:
        from internal.learning.pick_horizon import day_horizon_hours

        cap = day_horizon_hours()
    return max(1, min(int(horizon), cap))


def build_prediction_statement(
    sn: Dict[str, Any],
    predicted_pct: float,
    horizon: int,
    ref_price: float,
    signal_source: str,
    expert: str,
    now: _dt,
    signal_contributions: Optional[Dict[str, Any]] = None,
    horizon_type: str = "hour",
    active_signals: Optional[List[str]] = None,
    day_horizon_cap: Optional[int] = None,
) -> Dict[str, Any]:
    """Build a predictive forecast dict without persisting it."""
    horizon = clamp_prediction_horizon(
        horizon, predicted_pct, horizon_type=horizon_type, day_horizon_cap=day_horizon_cap
    )
    stamp = now.replace(tzinfo=_tz.utc) if now.tzinfo is None else now.astimezone(_tz.utc)
    stamp_z = stamp.isoformat().replace("+00:00", "Z")
    resolve_z = (stamp + _td(hours=horizon)).isoformat().replace("+00:00", "Z")
    prediction: Dict[str, Any] = {
        "id": _uuid.uuid4().hex[:10],
        "netuid": sn.get("netuid"),
        "name": sn.get("name"),
        "direction": "up" if predicted_pct >= 0 else "down",
        "predicted_pct": round(predicted_pct, 2),
        "horizon_hours": horizon,
        "reference_price": ref_price,
        "created_at": stamp_z,
        "resolve_at": resolve_z,
        "status": "pending",
        "signal_source": signal_source,
        "expert": expert,
        "statement": f"predicted to move {'+' if predicted_pct >= 0 else ''}{predicted_pct:.1f}% within {horizon} hours",
        "horizon_type": horizon_type,
    }
    if signal_contributions:
        prediction["signal_contributions"] = signal_contributions
    if active_signals:
        prediction["active_signals"] = list(active_signals)
    return prediction


def unpack_score_learning_fields(score_payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Pull tech signal stamps out of the nested score payload shape."""
    score_payload = score_payload if isinstance(score_payload, dict) else {}
    ec = score_payload.get("expert_contributions") or {}
    if not isinstance(ec, dict):
        ec = {}
    experts = {
        k: float(v)
        for k, v in ec.items()
        if k in ("quant", "hype", "dark_horse", "technical") and isinstance(v, (int, float))
    }
    signal_contributions = ec.get("signal_contributions")
    if not isinstance(signal_contributions, dict):
        signal_contributions = None
    active_signals = ec.get("active_signals")
    if not isinstance(active_signals, list):
        active_signals = []
    signal_impact = score_payload.get("signal_impact")
    if not isinstance(signal_impact, dict):
        signal_impact = None
    score_breakdown = score_payload.get("score_breakdown")
    if not isinstance(score_breakdown, dict):
        score_breakdown = None
    return {
        "experts": experts,
        "signal_contributions": signal_contributions,
        "active_signals": active_signals,
        "signal_impact": signal_impact,
        "score_breakdown": score_breakdown,
    }


def predicted_pct_from_score(
    score_payload: Optional[Dict[str, Any]],
    sn: Dict[str, Any],
    pick_conf: float,
    *,
    impact_strength: Optional[float] = None,
) -> float:
    """Prefer signal-impact move; else market momentum (not confidence×5)."""
    _ = pick_conf  # retained for call-site compat; unused (§17.S2)
    si = (score_payload or {}).get("signal_impact") if isinstance(score_payload, dict) else None
    if isinstance(si, dict):
        raw = si.get("net_predicted_pct")
        try:
            if raw is not None and float(raw) != 0.0:
                return float(raw)
        except (TypeError, ValueError):
            pass
    try:
        chg = float(sn.get("price_change_24h", 0) or 0)
    except (TypeError, ValueError):
        chg = 0.0
    if abs(chg) >= 0.5:
        mag = max(0.5, abs(chg) * 0.5)
        signed = mag if chg >= 0 else -mag
    else:
        signed = 1.0
    try:
        from internal.subnets.impact import scale_move_by_impact

        return scale_move_by_impact(signed, sn, impact_strength)
    except Exception:
        return round(signed, 4)


def attach_council_prediction(
    candidate: Dict[str, Any],
    score_payload: Optional[Dict[str, Any]],
    final_confidence: float,
    *,
    horizon_type: str = "day",
    horizon_hours: Optional[int] = None,
    day_horizon_cap: Optional[int] = None,
    impact_strength: Optional[float] = None,
) -> Dict[str, Any]:
    """Display/learning prediction for a published or candidate council pick."""
    fields = unpack_score_learning_fields(score_payload)
    ref = float(candidate.get("price", 0) or 0)
    predicted_pct = predicted_pct_from_score(
        score_payload, candidate, final_confidence, impact_strength=impact_strength
    )
    si = fields["signal_impact"] or {}
    source = _dominant_signal_label(si) or si.get("net_direction") or f"council_{horizon_type}_pick"
    from internal.learning.pick_horizon import day_horizon_hours

    hours = horizon_hours if horizon_hours is not None else (
        1 if horizon_type == "hour" else day_horizon_hours()
    )
    prediction = build_prediction_statement(
        sn=candidate,
        predicted_pct=predicted_pct,
        horizon=hours,
        ref_price=ref,
        signal_source=str(source),
        expert=_expert_from_signal_impact(si),
        now=_dt.now(_tz.utc),
        signal_contributions=fields["signal_contributions"],
        horizon_type=horizon_type,
        active_signals=fields["active_signals"] or None,
        day_horizon_cap=day_horizon_cap,
    )
    prediction["pick_source"] = "council"
    if fields["score_breakdown"]:
        # Stored on the ledger row so adjuster lift can be measured against graded outcomes.
        prediction["score_breakdown"] = fields["score_breakdown"]
    from internal.learning.evidence import stamp_evidence

    stamp_evidence(prediction)
    return prediction


# ---------------------------------------------------------------------------
# Social sentiment
# ---------------------------------------------------------------------------
def _classify_sentiment(text: str) -> str:
    if not text:
        return "neutral"
    t = text.lower()
    pos = sum(1 for w in ("bullish", "moon", "pump", "buy", "strong", "upgrade", "growth", "rally", "breakout") if w in t)
    neg = sum(1 for w in ("bearish", "dump", "sell", "crash", "scam", "overvalued", "downgrade", "risk", "drop", "fud") if w in t)
    if pos > neg:
        return "bullish"
    if neg > pos:
        return "bearish"
    return "neutral"


def _compute_social_sentiment(sn: Dict[str, Any]) -> Dict[str, Any]:
    mentions = int(sn.get("social_mentions", 0) or 0)
    chg = float(sn.get("price_change_24h", 0) or 0)
    chg7 = float(sn.get("price_change_7d", 0) or 0)
    chg30 = float(sn.get("price_change_30d", 0) or 0)
    apy = float(sn.get("apy", 0) or 0)
    emission = float(sn.get("emission", 0) or 0)
    volume = float(sn.get("volume", 0) or 0)
    name = str(sn.get("name", "SN"))
    netuid = sn.get("netuid")

    rsi_val = _compute_rsi([chg, chg7 / 7.0, chg30 / 30.0], 14)
    rsi_state = "overbought" if rsi_val > 70 else "oversold" if rsi_val < 30 else "neutral"

    if chg > 5 or rsi_val > 65:
        bias = "bullish"
    elif chg < -5 or rsi_val < 35:
        bias = "bearish"
    else:
        bias = "neutral"
    score = 50 + (20 if bias == "bullish" else -20 if bias == "bearish" else 0) + int(chg)
    score = max(0, min(100, score))

    momentum_word = "accelerating" if chg7 > chg else "cooling" if chg7 < chg else "flat"
    if rsi_state == "overbought":
        rsi_note = f"RSI {rsi_val:.0f} flags overbought conditions"
    elif rsi_state == "oversold":
        rsi_note = f"RSI {rsi_val:.0f} sits in oversold territory"
    else:
        rsi_note = f"RSI {rsi_val:.0f} holds in neutral range"

    yield_note = f"{apy:.1f}% APY rewards stakers" if apy > 0 else "yield compression noted"
    emit_note = f"emission {emission:.0f} TAO/day" if emission > 0 else "no fresh emission"

    tw_text = f"${name} {momentum_word} — {chg:+.1f}% 24h / {chg7:+.1f}% 7d; {rsi_note}"
    discord_text = f"Validators weigh {emit_note} vs {yield_note}; 30d trend {chg30:+.1f}%"
    reddit_text = f"Volume {'surging' if volume > 0 else 'thin'} on SN{netuid} as momentum traders eye the {chg7:+.1f}% weekly move"

    feed = [
        {"source": "twitter", "sentiment": bias, "text": tw_text, "mentions": mentions},
        {"source": "discord", "sentiment": bias, "text": discord_text, "mentions": max(0, mentions // 2)},
        {"source": "reddit", "sentiment": bias if bias != "neutral" else "neutral", "text": reddit_text, "mentions": max(0, mentions // 3)},
    ]
    return {"score": score, "label": bias, "mentions": mentions, "feed": feed}


# ---------------------------------------------------------------------------
# Registry helper
# ---------------------------------------------------------------------------
def _load_registry() -> Dict[str, Any]:
    try:
        with open(_REGISTRY_PATH, "r") as f:
            return _json.load(f)
    except Exception:
        return {}


def _registry_info_for(netuid: Any, registry: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not registry:
        return {}
    return registry.get(str(netuid)) or registry.get(int(netuid) if str(netuid).isdigit() else netuid) or {}


# ---------------------------------------------------------------------------
# State vector builder
# ---------------------------------------------------------------------------
def build_subnet_state_vector(netuid: int, subnets: List[dict], registry: Optional[dict] = None) -> Optional[dict]:
    """Build a reusable, serializable state vector for a single subnet."""
    sn = None
    for s in subnets:
        if s.get("netuid") == netuid:
            sn = s
            break
    if sn is None:
        return None

    if registry is None:
        registry = _load_registry()
    reg = _registry_info_for(netuid, registry)

    price_history = _get_price_history(sn.get("netuid"), sn, allow_hydration=False)
    indicators = _compute_technical_indicators(sn, price_history=price_history)
    from internal.council.recovery_context import build_recovery_context

    recovery_context = build_recovery_context(
        sn,
        indicators,
        price_history,
    )
    oversold = _detect_oversold_convergence(indicators)
    overbought = _detect_overbought_convergence(indicators)
    convergence = oversold if oversold.get("count", 0) >= overbought.get("count", 0) else overbought

    hot = _compute_hot_signals(sn, indicators, convergence)
    sell = _compute_sell_signals(sn, indicators, convergence)
    if sell.get("active"):
        hot = {**hot, "active": False, "label": None, "suppressed_by": "SELL ALERT"}

    signal_impact = _compute_signal_impact(sn, indicators, hot, sell)
    pred_source = _dominant_signal_label(signal_impact) or signal_impact.get("net_direction", "neutral")
    prediction = build_prediction_statement(
        sn=sn,
        predicted_pct=signal_impact.get("net_predicted_pct", 0) or 1.5,
        horizon=24,
        ref_price=float(sn.get("price", 0) or 0) or 1.0,
        signal_source=pred_source,
        expert=_expert_from_signal_impact(signal_impact),
        now=_dt.now(_tz.utc),
    )
    social_sentiment = _compute_social_sentiment(sn)

    consensus_score = round((hot.get("score", 0) - sell.get("score", 0) + 5) / 10, 2)
    consensus_action = "accumulate" if consensus_score >= 0.75 else "reduce" if consensus_score <= 0.4 else "hold"

    return {
        "netuid": netuid,
        "name": sn.get("name"),
        "status": sn.get("status", "unknown"),
        "sector": sn.get("sector", reg.get("sector", "Unknown")),
        "metrics": {
            "emission": float(sn.get("emission", 0) or 0),
            "apy": float(sn.get("apy", 0) or 0),
            "price": float(sn.get("price", 0) or 0),
            "price_change_24h": float(sn.get("price_change_24h", 0) or 0),
            "price_change_7d": float(sn.get("price_change_7d", 0) or 0),
            "price_change_30d": float(sn.get("price_change_30d", 0) or 0),
            "volume": float(sn.get("volume", 0) or 0),
            "market_cap": float(sn.get("market_cap", 0) or 0),
            "total_stake": float(sn.get("total_stake", 0) or reg.get("total_stake", 0) or 0),
            "social_mentions": int(sn.get("social_mentions", 0) or 0),
            "is_overvalued": bool(sn.get("is_overvalued", False)),
            "risk_flags": sn.get("risk_flags", []),
        },
        "technical_indicators": indicators,
        "convergence": convergence,
        "hot": hot,
        "sell": sell,
        "signal_impact": signal_impact,
        "recovery_context": recovery_context,
        "prediction": prediction,
        "social_sentiment": social_sentiment,
        "consensus": {"action": consensus_action, "score": consensus_score},
        "timestamp": _dt.now(_tz.utc).isoformat() + "Z",
    }


# ---------------------------------------------------------------------------
# Council expert scoring
# ---------------------------------------------------------------------------
def _compute_onchain_quant_score(sn: Dict[str, Any]) -> float:
    """Compute quant expert score from on-chain fundamentals.

    Combines emission_momentum, staking_conviction, and registration_cost
    into a single quant score. These are fundamental economics — not price-based.
    """
    weights = {"emission_momentum": 0.4, "staking_conviction": 0.3, "registration_cost": 0.3}
    score = 0.0
    total_w = 0.0

    emission = _score_emission_momentum(sn)
    conviction = _score_staking_conviction(sn)
    reg_cost = _score_registration_cost(sn)

    for name, val in [("emission_momentum", emission), ("staking_conviction", conviction), ("registration_cost", reg_cost)]:
        w = weights.get(name, 1.0)
        score += val * w
        total_w += w

    return round(score / total_w, 4) if total_w > 0 else 0.5


def _compute_hype_score(sn: Dict[str, Any]) -> float:
    """Compute hype expert score from delegation flow.

    Delegation flow (capital moving in/out of a subnet) is a pure sentiment/momentum
    signal — delegators voting with their TAO. Belongs to Hype, not Quant.
    """
    return _score_delegation_flow(sn)


def _compute_dark_horse_score(sn: Dict[str, Any]) -> float:
    """Compute Dark Horse expert score — crash-tail + on-chain flow.

    Martin & Shi (2024) crash-probability framing via downside-tail proxies,
    blended with TAO pool depth, supply contraction, and price/emission ratio.
    Falls back to 0.5 (neutral) when data is unavailable.
    """
    from internal.council.dark_horse_crash import dark_horse_crash_score

    crash_score = dark_horse_crash_score(sn)
    # TAO pool depth — ratio of subnet TAO pool to total stake
    tao_pool = float(sn.get("tao_pool", 0) or 0)
    total_stake = float(sn.get("total_stake", 0) or 1)
    pool_ratio = tao_pool / total_stake if total_stake > 0 else 0
    # Higher ratio = more conviction = bullish
    pool_score = 0.5
    if pool_ratio > 0.1:
        pool_score = min(1.0, 0.5 + pool_ratio * 2.0)
    elif pool_ratio > 0.05:
        pool_score = 0.6
    elif pool_ratio > 0.01:
        pool_score = 0.55

    # Supply contraction — circulating supply change
    circ_supply = float(sn.get("circulating_supply", 0) or 0)
    prev_supply = float(sn.get("circulating_supply_prev", 0) or 0)
    supply_score = 0.5
    if circ_supply > 0 and prev_supply > 0:
        supply_change = (circ_supply - prev_supply) / prev_supply
        if supply_change < -0.01:  # contracting supply = accumulation
            supply_score = min(1.0, 0.6 + abs(supply_change) * 5.0)
        elif supply_change > 0.01:  # expanding supply = dilution
            supply_score = max(0.0, 0.4 - supply_change * 5.0)

    # Price/emission ratio — undervaluation signal
    price = float(sn.get("price", 0) or 0)
    emission = float(sn.get("emission", 0) or 1)
    if price > 0 and emission > 0:
        pe_ratio = price / emission
        # Compare to market average — below average = undervalued
        # We'll normalize relative to a reasonable range
        if pe_ratio < 0.5:
            pe_score = 0.8  # significantly undervalued
        elif pe_ratio < 1.0:
            pe_score = 0.65
        elif pe_ratio < 2.0:
            pe_score = 0.5
        elif pe_ratio < 5.0:
            pe_score = 0.4
        else:
            pe_score = 0.3  # overvalued
    else:
        pe_score = 0.5

    # Crash-tail blend (v1.2.0): stress/recovery + on-chain conviction
    dark_horse_score = (
        crash_score * 0.30
        + pool_score * 0.22
        + supply_score * 0.22
        + pe_score * 0.26
    )
    return round(dark_horse_score, 4)


_DEFAULT_WEIGHTS = {
    "quant": 0.30,
    "hype": 0.25,
    "dark_horse": 0.20,
    "technical": 0.25,
}


def _impact_strength_from_market_context(
    market_context: Optional[Dict[str, Any]],
) -> float:
    try:
        return float((market_context or {}).get("impact_strength"))
    except (TypeError, ValueError):
        pass
    try:
        from internal.council.weights import load_impact_strength

        return float(load_impact_strength())
    except Exception:
        return 1.0


def _expert_contributions(
    sn: Dict[str, Any],
    indicators: Dict[str, Any],
    signal_impact: Dict[str, Any],
    hot: Dict[str, Any],
    sell: Dict[str, Any],
    *,
    impact_strength: Optional[float] = None,
) -> Dict[str, float]:
    """Return deterministic 0-1 scores for the four council experts."""
    from internal.subnets.apy import subnet_apy_percent
    from internal.subnets.impact import impact_scale_factor, relative_flow
    from internal.subnets.tradable import subnet_volume

    emission = float(sn.get("emission", 0) or 0)
    apy_pct = subnet_apy_percent(sn)
    if apy_pct is None:
        try:
            apy_pct = float(sn.get("apy", 0) or 0)
        except (TypeError, ValueError):
            apy_pct = 0.0
    apy = float(apy_pct or 0)
    volume = subnet_volume(sn)
    flow = relative_flow(sn)
    mentions = int(sn.get("social_mentions", 0) or 0)
    chg24 = float(sn.get("price_change_24h", 0) or 0)
    chg7 = float(sn.get("price_change_7d", 0) or 0)

    rsi = indicators.get("rsi", {}) if isinstance(indicators.get("rsi"), dict) else {"value": 50}
    macd = indicators.get("macd", {}) if isinstance(indicators.get("macd"), dict) else {}
    ma = indicators.get("ma_cross", {}) if isinstance(indicators.get("ma_cross"), dict) else {}

    # Quant: yield + relative turnover (vol/mcap), not absolute mega-cap size.
    quant = 0.42
    quant += min(0.20, emission * 0.06)
    quant += min(0.16, apy * 0.005)
    quant += min(0.14, flow * 2.0)
    if volume > 500:
        quant += 0.04  # some absolute activity still matters for fills
    quant = min(1.0, max(0.0, quant))

    # Hype: social + momentum, amplified when the name is impact-sensitive (thin).
    try:
        hype_sens = impact_scale_factor(sn, strength=impact_strength)
    except Exception:
        hype_sens = 1.0
    hype = 0.45
    hype += min(0.30, mentions / 5_000.0)
    mom = min(0.20, abs(chg24) / 20.0 + abs(chg7) / 60.0)
    hype += mom * min(1.5, 0.5 + 0.5 * hype_sens)  # large-cap momentum counts less
    hype = min(1.0, max(0.0, hype))

    # Dark Horse: uncorrelated on-chain flow — prefer impact-sensitive names
    dark_horse = _compute_dark_horse_score(sn)
    dark_horse = min(1.0, max(0.0, dark_horse * (0.75 + 0.25 * min(hype_sens, 2.0))))

    # Technical: indicator consensus
    technical = 0.50
    if macd.get("crossover") == "bullish":
        technical += 0.15
    elif macd.get("crossover") == "bearish":
        technical -= 0.15
    if ma.get("signal") == "bullish":
        technical += 0.10
    elif ma.get("signal") == "bearish":
        technical -= 0.10
    if hot.get("active"):
        technical += 0.10
    if sell.get("active"):
        technical -= 0.20
    technical = min(1.0, max(0.0, technical))

    return {
        "quant": round(quant, 4),
        "hype": round(hype, 4),
        "dark_horse": round(dark_horse, 4),
        "technical": round(technical, 4),
    }


def _scenario_tags(
    sn: Dict[str, Any],
    indicators: Dict[str, Any],
    market_context: Optional[Dict[str, Any]],
) -> Dict[str, str]:
    """Derive granular regime, RSI, volume and price-direction scenario tags.

    Volume buckets are tuned to per-subnet USD turnover rather than the old
    network-wide thresholds: ``very_low`` (<$500), ``low`` ($500-$5k),
    ``medium`` ($5k-$50k), ``high`` (>$50k). RSI bands are tightened so the
    neutral band is narrower (oversold <35, neutral 35-65, overbought >65),
    giving the learning loop more signal to separate from noise. When the
    regime is neutral it is further split by the sign of the 24h change
    (``neutral_bullish`` / ``neutral_bearish`` / ``neutral``) so flat-but-
    trending markets are still distinguishable. A ``price_direction`` field
    captures the raw up/down move for downstream scenario matching.
    """
    market_context = market_context or {}
    tao_chg = float(market_context.get("tao_change_24h", 0) or 0)
    if tao_chg > 3:
        regime = "bullish"
    elif tao_chg < -3:
        regime = "bearish"
    else:
        # Neutral regime: sub-classify by the sign of the 24h change so the
        # learning loop can still tell a flat-but-rising market from a
        # flat-but-falling one.
        if tao_chg > 0:
            regime = "neutral_bullish"
        elif tao_chg < 0:
            regime = "neutral_bearish"
        else:
            regime = "neutral"

    rsi_val = 50.0
    rsi = indicators.get("rsi", {})
    if isinstance(rsi, dict):
        rsi_val = float(rsi.get("value", 50))
    if rsi_val < 35:
        rsi_tag = "oversold"
    elif rsi_val > 65:
        rsi_tag = "overbought"
    else:
        rsi_tag = "neutral"

    volume = float(sn.get("volume", 0) or 0)
    if volume < 500:
        volume_tag = "very_low"
    elif volume < 5_000:
        volume_tag = "low"
    elif volume < 50_000:
        volume_tag = "medium"
    else:
        volume_tag = "high"

    price_change_24h = float(sn.get("price_change_24h", 0) or 0)
    price_direction = "up" if price_change_24h >= 0 else "down"

    from internal.subnets.apy import undervalued_verdict

    return {
        "regime": regime,
        "rsi": rsi_tag,
        "volume": volume_tag,
        "price_direction": price_direction,
        "valuation": undervalued_verdict(sn),
    }


_HIT_RATE_CACHE: Dict[str, Any] = {"key": None, "min_n": None, "value": None}


def _resolver_hit_rate(min_n: int = 30) -> Optional[float]:
    """Return historical resolver accuracy when enough graded outcomes exist.

    ponytail: cache by predictions file mtime+size — ``_compute_confidence`` runs
    once per subnet in a scoring pass (~30–40 JSON reads per pick without this).

    LEDGER-0 F8: while ``learning_frozen()`` the hit rate returns ``None`` (the
    existing no-history path), so frozen exposure does not move with live grades.
    """
    global _HIT_RATE_CACHE
    if learning_frozen():
        return None
    try:
        from internal.council.resolver import PREDICTIONS_PATH

        st = _os.stat(PREDICTIONS_PATH)
        cache_key = (st.st_mtime, st.st_size)
    except Exception:
        return None

    cached = _HIT_RATE_CACHE
    if cached.get("key") == cache_key and cached.get("min_n") == min_n:
        return cached.get("value")

    try:
        with open(PREDICTIONS_PATH, "r") as f:
            data = _json.load(f)
    except Exception:
        return None

    resolved = data.get("resolved", [])
    from internal.council.resolver import is_grade_eligible

    graded = [p for p in resolved if is_grade_eligible(p)]
    if len(graded) < min_n:
        result: Optional[float] = None
    else:
        hits = sum(1 for p in graded if p.get("correct") is True)
        result = hits / len(graded)

    _HIT_RATE_CACHE = {"key": cache_key, "min_n": min_n, "value": result}
    return result


def clear_resolver_hit_rate_cache() -> None:
    """Test helper — drop cached resolver hit rate."""
    global _HIT_RATE_CACHE
    _HIT_RATE_CACHE = {"key": None, "min_n": None, "value": None}



# Re-export cold-start for tests; canonical value lives in confidence_calibration.
from internal.council.confidence_calibration import COLD_START_PRIOR as _COLD_START_PRIOR  # noqa: E402


def _compute_confidence(
    sn: Dict[str, Any],
    indicators: Dict[str, Any],
    expert_contributions: Dict[str, float],
    total_score: Optional[float] = None,
    market_context: Optional[Dict[str, Any]] = None,
) -> float:
    """Return a 0-1 publishability confidence, calibrated against resolver history.

    Do **not** multiply by raw hit rate (~0.45 with current n). That collapse
    forced HOLD on high-score candidates. See ``confidence_calibration.py``.
    """
    from internal.council.confidence_calibration import (
        blended_prior,
        reliability_factor,
        score_boost,
    )
    from internal.subnets.tradable import subnet_volume

    mc = market_context or {}
    if "resolver_hit_rate" in mc:
        hit = mc.get("resolver_hit_rate")
    else:
        hit = _resolver_hit_rate()
    prior = blended_prior(hit)

    vol = subnet_volume(sn)
    required = ("netuid", "name", "price")
    missing = sum(1 for f in required if sn.get(f) is None or sn.get(f) == "")
    # buy+sell volume counts — same as RedTeam / TMC overlay (not only `volume` key)
    if vol <= 0 and (sn.get("volume") is None or sn.get("volume") == ""):
        missing += 1
    completeness = 1.0 - missing * 0.15

    hist_len = int(indicators.get("history_length", 0) or 0)
    if hist_len < 15:
        completeness -= 0.15
    elif hist_len < 30:
        completeness -= 0.05

    if vol <= 0:
        completeness -= 0.10

    completeness = min(1.0, max(0.0, completeness))

    scores = [
        float(v) for v in expert_contributions.values()
        if isinstance(v, (int, float))
    ]
    if scores:
        dispersion = max(scores) - min(scores)
        agreement = max(0.0, 1.0 - dispersion)
    else:
        agreement = 0.5

    confidence = (
        prior * completeness * (0.75 + 0.25 * agreement) * reliability_factor(hit)
        + score_boost(total_score)
    )
    return round(min(1.0, max(0.0, confidence)), 4)


def score_subnet_for_hour(
    subnet_data: Dict[str, Any],
    market_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Short-horizon score (0-100) emphasizing momentum and immediate signals."""
    sn = subnet_data or {}
    price_history = _get_price_history(
        sn.get("netuid"),
        sn,
        allow_hydration=False,
        market_context=market_context,
    )
    indicators = _compute_technical_indicators(sn, price_history=price_history)
    from internal.council.recovery_context import build_recovery_context

    recovery_context = build_recovery_context(
        sn,
        indicators,
        price_history,
    )
    convergence = _detect_oversold_convergence(indicators)
    hot = _compute_hot_signals(sn, indicators, convergence)
    sell = _compute_sell_signals(sn, indicators, convergence)
    signal_impact = _compute_signal_impact(
        sn, indicators, hot, sell, horizon_type="hour", market_context=market_context
    )

    experts = _expert_contributions(sn, indicators, signal_impact, hot, sell)
    try:
        from internal.signal_hub.overlay import apply_hub_overlay

        netuid = sn.get("netuid") or sn.get("id")
        hub_map = (market_context or {}).get("hub_overlay") or {}
        overlay = hub_map.get(int(netuid)) if netuid is not None else None
        experts = apply_hub_overlay(experts, overlay)
    except Exception:
        pass
    weights = dict(_DEFAULT_WEIGHTS)
    if market_context and isinstance(market_context.get("weights"), dict):
        weights.update(market_context["weights"])

    # Hour lens: overweight hype/technical, underweight dark_horse
    hour_weights = {
        "quant": weights.get("quant", 0.30) * 0.90,
        "hype": weights.get("hype", 0.25) * 1.20,
        "dark_horse": weights.get("dark_horse", 0.20) * 0.80,
        "technical": weights.get("technical", 0.25) * 1.10,
    }
    total_weight = sum(hour_weights.values()) or 1.0
    hour_weights = {k: v / total_weight for k, v in hour_weights.items()}

    weighted = sum(experts[k] * hour_weights[k] for k in experts)
    chg24 = float(sn.get("price_change_24h", 0) or 0)
    # Short-horizon: impact-weighted momentum (thin names move more per TAO).
    try:
        from internal.subnets.impact import impact_scale_factor

        mom_scale = min(1.5, 0.55 + 0.45 * impact_scale_factor(sn))
    except Exception:
        mom_scale = 1.0
    momentum_boost = max(-0.10, min(0.10, (chg24 / 100.0) * mom_scale))
    try:
        from internal.council.memory_scoring import (
            disposition_score_adjustment,
            scenario_outcome_adjustment,
        )

        dispositions_map = (market_context or {}).get("soul_map_dispositions_by_netuid")
        memory_adj = disposition_score_adjustment(
            sn, dispositions_by_netuid=dispositions_map if isinstance(dispositions_map, dict) else None
        ) + scenario_outcome_adjustment(sn, market_context)
    except Exception:
        memory_adj = 0.0
    total = round((weighted + momentum_boost) * 100 + memory_adj, 2)
    total = min(100.0, max(0.0, total))
    breakdown: Dict[str, Any] = {
        "base_pts": round((weighted + momentum_boost) * 100, 2),
        "memory_pts": round(float(memory_adj), 2),
        "after_memory": total,
    }
    pump_overlay = None
    if not (market_context or {}).get("skip_pump_overlay"):
        try:
            from internal.council.pump_overlay import apply_pump_score_overlay

            pump_state = (market_context or {}).get("pump_ladder_state")
            overlay_alpha = (market_context or {}).get("pump_overlay_alpha")
            total, pump_overlay = apply_pump_score_overlay(
                total,
                sn,
                pump_ladder_state=pump_state,
                alpha=float(overlay_alpha) if overlay_alpha is not None else None,
            )
        except Exception:
            pass
    breakdown["pump_pts"] = round(total - breakdown["after_memory"], 2)
    breakdown["final_total"] = total

    confidence = _compute_confidence(sn, indicators, experts, total_score=total)
    tags = _scenario_tags(sn, indicators, market_context)

    # Compute weighted technical score for hour horizon
    tech_score = _compute_technical_score(sn, "hour", indicators, market_context)

    return {
        "total_score": total,
        "expert_contributions": {
            **experts,
            "signal_contributions": tech_score["signal_contributions"],
            "active_signals": tech_score["active_signals"],
            "technical_score": tech_score["technical_score"],
        },
        "confidence": confidence,
        "scenario_tags": tags,
        "horizon": "hour",
        "horizon_type": "hour",
        "weights_used": hour_weights,
        "signal_impact": signal_impact,
        "recovery_context": recovery_context,
        "pump_overlay": pump_overlay,
        "score_breakdown": breakdown,
    }


def selection_weights(weights: Dict[str, Any]) -> Dict[str, float]:
    """Normalized Day Lens weights for mathematical day selection.

    These multipliers choose the subnet score inside ``score_subnet_for_day``.
    They are not the UI or learning leader. That path is signal-first in
    ``expert_display.leading_expert_for_pick`` and does not apply 1.05, 0.90,
    or 1.08.
    """
    day_weights = {
        "quant": weights.get("quant", 0.30) * 1.05,
        "hype": weights.get("hype", 0.25) * 0.90,
        "dark_horse": weights.get("dark_horse", 0.20) * 1.08,
        "technical": weights.get("technical", 0.25) * 1.05,
    }
    total_weight = sum(day_weights.values()) or 1.0
    return {k: v / total_weight for k, v in day_weights.items()}


def score_subnet_for_day(
    subnet_data: Dict[str, Any],
    market_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """24h score (0-100) emphasizing yield, trend, and lower volatility.

    The expert mix uses ``selection_weights`` (Day Lens, then renormalized).
    The badge and resolver credit use ``expert_display`` and can name a
    different expert.
    """
    sn = subnet_data or {}
    # Daily picks run on the request/scheduler critical path.  Technical
    # history is cache-only here; the recovery worker may hydrate cold rows
    # separately without holding up pick publication.
    price_history = _get_price_history(
        sn.get("netuid"),
        sn,
        allow_hydration=False,
        market_context=market_context,
    )
    indicators = _compute_technical_indicators(
        sn, allow_hydration=False, price_history=price_history
    )
    from internal.council.recovery_context import build_recovery_context
    recovery_context = build_recovery_context(
        sn,
        indicators,
        price_history,
    )
    convergence = _detect_oversold_convergence(indicators)
    hot = _compute_hot_signals(sn, indicators, convergence)
    sell = _compute_sell_signals(sn, indicators, convergence)
    signal_impact = _compute_signal_impact(
        sn, indicators, hot, sell, horizon_type="day", market_context=market_context
    )

    strength = _impact_strength_from_market_context(market_context)
    experts = _expert_contributions(
        sn, indicators, signal_impact, hot, sell, impact_strength=strength
    )
    try:
        from internal.signal_hub.overlay import apply_hub_overlay

        netuid = sn.get("netuid") or sn.get("id")
        hub_map = (market_context or {}).get("hub_overlay") or {}
        overlay = hub_map.get(int(netuid)) if netuid is not None else None
        experts = apply_hub_overlay(experts, overlay)
    except Exception:
        pass
    weights = dict(_DEFAULT_WEIGHTS)
    if market_context and isinstance(market_context.get("weights"), dict):
        weights.update(market_context["weights"])

    # Day Lens selection mix only. Display attribution does not read this dict.
    day_weights = selection_weights(weights)

    weighted = sum(experts[k] * day_weights[k] for k in experts)
    from internal.subnets.apy import undervalued_score
    from internal.subnets.impact import impact_sensitivity, relative_flow

    value_gap = undervalued_score(sn)
    if value_gap is None:
        value_gap = 0.0
    # Reward yield ahead of 24h price (lagging price = undervalued), not 7d/30d momentum.
    value_boost = max(-0.10, min(0.10, value_gap / 100.0))
    # Day lens: relative flow favors names where capital actually moves the float.
    # ``impact_strength`` dial scales how hard we tilt (0=flat, 1=default, 2=aggressive).
    flow_boost = max(-0.05, min(0.08, relative_flow(sn) * 0.15)) * strength
    # Large caps stay eligible but score dampens vs mid/small for the same signals.
    size_tilt = max(-0.06, min(0.06, (impact_sensitivity(sn) - 1.0) * 0.04)) * strength
    try:
        from internal.council.memory_scoring import (
            disposition_score_adjustment,
            scenario_outcome_adjustment,
        )

        dispositions_map = (market_context or {}).get("soul_map_dispositions_by_netuid")
        memory_adj = disposition_score_adjustment(
            sn, dispositions_by_netuid=dispositions_map if isinstance(dispositions_map, dict) else None
        ) + scenario_outcome_adjustment(sn, market_context)
    except Exception:
        memory_adj = 0.0
    total = round((weighted + value_boost + flow_boost + size_tilt) * 100 + memory_adj, 2)
    total = min(100.0, max(0.0, total))
    # Per-step score trail so each adjuster's effect can be evaluated against outcomes later.
    breakdown: Dict[str, Any] = {
        "base_pts": round((weighted + value_boost + flow_boost + size_tilt) * 100, 2),
        "memory_pts": round(float(memory_adj), 2),
        "after_memory": total,
    }
    telegram_calibration = None
    breakdown["telegram_pts"] = 0.0
    try:
        # Lazy, read-only boundary: Telegram history never changes council weights
        # and is default-off until operators explicitly enable it.
        from internal.message_intel.calibration import calibration_for_subnet

        conviction_rows = (market_context or {}).get("telegram_conviction_rows")
        frozen_cfg = (market_context or {}).get("telegram_calibration_config")
        telegram_calibration = calibration_for_subnet(
            sn.get("netuid") or sn.get("id"),
            conviction_rows=conviction_rows,
            calibration_health_snapshot=(market_context or {}).get(
                "telegram_calibration_health"
            ),
            conviction_index=(market_context or {}).get("telegram_conviction_index"),
            config_snapshot=frozen_cfg if isinstance(frozen_cfg, dict) else None,
        )
        total = min(100.0, max(0.0, round(total + telegram_calibration["adjustment_points"], 2)))
        breakdown["telegram_pts"] = round(float(telegram_calibration.get("adjustment_points") or 0.0), 2)
    except Exception:
        telegram_calibration = {
            "active": False, "applied": False, "adjustment_points": 0.0,
            "withheld_reasons": ["calibration_unavailable"],
        }
    pump_overlay = None
    breakdown["after_telegram"] = total
    if not (market_context or {}).get("skip_pump_overlay"):
        try:
            from internal.council.pump_overlay import apply_pump_score_overlay

            pump_state = (market_context or {}).get("pump_ladder_state")
            overlay_alpha = (market_context or {}).get("pump_overlay_alpha")
            total, pump_overlay = apply_pump_score_overlay(
                total,
                sn,
                pump_ladder_state=pump_state,
                alpha=float(overlay_alpha) if overlay_alpha is not None else None,
            )
        except Exception:
            pass
    breakdown["pump_pts"] = round(total - breakdown["after_telegram"], 2)

    # Long-pick guard: distinguish recovery from correction.  A subnet with a
    # prolonged downtrend, lower lows, bearish technicals, and no positive flow
    # takes an explicit risk haircut; genuine mean-reversion candidates
    # (>=2 recovery evidence cells) keep their full score.
    from internal.council.recovery_context import recovery_risk_adjustment

    risk_adjustment = recovery_risk_adjustment(recovery_context)
    if risk_adjustment["applied"]:
        risk_adjustment["score_before"] = total
        total = round(max(0.0, total * (1.0 - risk_adjustment["haircut"])), 2)
        risk_adjustment["score_after"] = total
    breakdown["recovery_haircut"] = (
        round(float(risk_adjustment["haircut"]), 4) if risk_adjustment["applied"] else 0.0
    )
    breakdown["final_total"] = total

    confidence = _compute_confidence(
        sn, indicators, experts, total_score=total, market_context=market_context
    )
    tags = _scenario_tags(sn, indicators, market_context)

    # Compute weighted technical score for day horizon
    tech_score = _compute_technical_score(sn, "day", indicators, market_context)

    return {
        "total_score": total,
        "value_boost": value_boost,
        "flow_boost": flow_boost,
        "size_tilt": size_tilt,
        "memory_adj": memory_adj,
        "expert_contributions": {
            **experts,
            "signal_contributions": tech_score["signal_contributions"],
            "active_signals": tech_score["active_signals"],
            "technical_score": tech_score["technical_score"],
        },
        "confidence": confidence,
        "scenario_tags": tags,
        "horizon": "day",
        "horizon_type": "day",
        "weights_used": day_weights,
        "signal_impact": signal_impact,
        "recovery_context": recovery_context,
        "recovery_risk_adjustment": risk_adjustment,
        "pump_overlay": pump_overlay,
        "telegram_evidence_calibration": telegram_calibration,
        "score_breakdown": breakdown,
    }


# ---------------------------------------------------------------------------
# Top-pick formatter
# ---------------------------------------------------------------------------
def format_top_pick(state_vector: Dict[str, Any], rank: int) -> Dict[str, Any]:
    """Convert a state vector into the public top-pick shape."""
    metrics = state_vector.get("metrics", {})
    return {
        "rank": rank,
        "netuid": state_vector.get("netuid"),
        "name": state_vector.get("name"),
        "score": state_vector.get("_score", 0.0),
        "emission": metrics.get("emission"),
        "apy": metrics.get("apy"),
        "price_change_24h": metrics.get("price_change_24h"),
        "signal_impact": state_vector.get("signal_impact"),
        "recovery_context": state_vector.get("recovery_context"),
        "hot": state_vector.get("hot"),
        "sell": state_vector.get("sell"),
        "technical_indicators": state_vector.get("technical_indicators"),
        "timestamp": state_vector.get("timestamp"),
    }


def _signal_impact_reason_lines(
    signal_impact: Optional[Dict[str, Any]],
    max_n: int = 2,
) -> List[str]:
    """Top live signal descriptions (skip neutral / filler / unavailable)."""
    if not isinstance(signal_impact, dict):
        return []
    impacts = [i for i in (signal_impact.get("impacts") or []) if isinstance(i, dict)]
    directional = []
    for item in impacts:
        direction = str(item.get("direction") or "").lower()
        desc = str(item.get("description") or "").strip()
        if direction not in ("bullish", "bearish") or not desc:
            continue
        low = desc.lower()
        if "unavailable" in low or "filler" in low or "neutral" in low:
            continue
        mag = float(item.get("magnitude_pct") or 0)
        conf = float(item.get("confidence") or 50)
        directional.append((mag * conf / 100.0, desc, direction, mag))
    directional.sort(key=lambda t: t[0], reverse=True)

    lines: List[str] = []
    seen: set = set()
    for _score, desc, direction, mag in directional:
        if desc in seen:
            continue
        seen.add(desc)
        if mag >= 0.5 and "%" not in desc:
            sign = "+" if direction == "bullish" else "-"
            desc = f"{desc} ({sign}{mag:.1f}% edge)"
        lines.append(desc)
        if len(lines) >= max_n:
            break

    try:
        net = float(signal_impact.get("net_predicted_pct"))
    except (TypeError, ValueError):
        net = 0.0
    if abs(net) >= 0.5 and len(lines) < max_n:
        raw = signal_impact.get("net_predicted_pct_raw")
        try:
            raw_f = float(raw) if raw is not None else None
        except (TypeError, ValueError):
            raw_f = None
        if raw_f is not None and abs(raw_f - net) >= 0.15:
            lines.append(f"Impact-scaled edge {net:+.1f}% (raw {raw_f:+.1f}%)")
        else:
            lines.append(f"Net signal edge {net:+.1f}%")
    return lines


def _compute_simivision_reasons(
    sn: Dict[str, Any],
    indicators: Dict[str, Any],
    hot: Dict[str, Any],
    signal_impact: Optional[Dict[str, Any]] = None,
    *,
    impact_strength: Optional[float] = None,
) -> List[str]:
    """Generate a short list of reasons for a SimiVision / council pick."""
    from internal.subnets.apy import subnet_apy_percent

    reasons: List[str] = []
    # Lead with live signal-impact lines when available (call content quality).
    for line in _signal_impact_reason_lines(signal_impact, max_n=2):
        reasons.append(line)

    emission = float(sn.get("emission", 0) or 0)
    apy_pct = subnet_apy_percent(sn)
    if apy_pct is None:
        apy_pct = float(sn.get("apy", 0) or 0)
    chg = float(sn.get("price_change_24h", 0) or 0)
    fallback: List[str] = []
    if emission > 3:
        fallback.append(f"Strong emission {emission:.2f} TAO/day")
    if apy_pct and apy_pct > 30:
        fallback.append(f"High yield {apy_pct:.1f}% APY")
    rsi = indicators.get("rsi", {})
    if isinstance(rsi, dict) and rsi.get("signal") == "oversold":
        fallback.append("RSI oversold — reversal setup")
    macd = indicators.get("macd", {})
    if isinstance(macd, dict) and macd.get("crossover") == "bullish":
        fallback.append("MACD bullish crossover")
    if chg > 5:
        fallback.append(f"Bullish 24h momentum +{chg:.1f}%")
    elif chg < -5:
        fallback.append(f"24h pullback {chg:.1f}% — mean-reversion watch")
    if hot.get("active"):
        hot_reasons = hot.get("reasons") or []
        if hot_reasons:
            fallback.append(str(hot_reasons[0]))
        else:
            fallback.append("HOT signal triggered")

    # Fill remaining slots from fallbacks that aren't already covered by signal text.
    joined = " ".join(reasons).lower()
    for line in fallback:
        if len(reasons) >= 3:
            break
        token = line.split("—")[0].split("(")[0].strip().lower()
        if token and token[:12] in joined:
            continue
        if line in reasons:
            continue
        reasons.append(line)

    try:
        from internal.subnets.impact import impact_reason

        ir = impact_reason(sn, strength=impact_strength)
        if ir and ir not in reasons:
            # Keep one float-share line; prefer after signal edges when present.
            if len(reasons) >= 3:
                reasons[-1] = ir
            else:
                reasons.append(ir)
    except Exception:
        pass
    if not reasons:
        reasons.append("Balanced metrics — accumulation phase")
    return reasons[:3]


def pick_reasons(
    sn: Dict[str, Any],
    signal_impact: Optional[Dict[str, Any]] = None,
    *,
    allow_hydration: bool = False,
    impact_strength: Optional[float] = None,
) -> List[str]:
    """Public helper: compute display reasons for a subnet row."""
    sn = sn or {}
    indicators = _compute_technical_indicators(sn, allow_hydration=allow_hydration)
    convergence = _detect_oversold_convergence(indicators)
    hot = _compute_hot_signals(sn, indicators, convergence)
    if signal_impact is None:
        sell = _compute_sell_signals(sn, indicators, convergence)
        signal_impact = _compute_signal_impact(sn, indicators, hot, sell)
    return _compute_simivision_reasons(
        sn, indicators, hot, signal_impact, impact_strength=impact_strength
    )
