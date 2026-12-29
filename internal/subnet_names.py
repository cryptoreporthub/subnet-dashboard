"""Canonical subnet name resolution — single source for all API/UI paths."""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

REGISTRY_PATH = os.environ.get("REGISTRY_PATH", "config/registry.json")
OVERRIDES_PATH = os.environ.get("SUBNET_NAME_OVERRIDES_PATH", "config/subnet_name_overrides.json")
_BAD_NAMES = frozenset({"", "unknown", "deprecated", "none", "unnamed", "snnone"})
_CACHE_TTL_SECONDS = int(os.environ.get("SUBNET_NAMES_CACHE_TTL", "300"))

_lock = threading.Lock()
_chain_cache: Dict[str, Any] = {"key": None, "data": {}}


def _is_bad_name(name: Any) -> bool:
    return not name or str(name).strip().lower() in _BAD_NAMES


def _netuid_key(row: Dict[str, Any]) -> Optional[int]:
    for k in ("netuid", "id", "subnet_id"):
        v = row.get(k)
        if v is None:
            continue
        try:
            return int(v)
        except (TypeError, ValueError):
            continue
    return None


def _load_local_registry() -> Dict[str, Any]:
    try:
        with open(REGISTRY_PATH, "r") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_override_cache: Dict[str, Any] = {"at": 0.0, "data": {}}


def _load_name_overrides() -> Dict[str, str]:
    """Curator labels that beat the chain name. Keep this short: the chain is the authority."""
    now = time.time()
    with _lock:
        if now - float(_override_cache.get("at") or 0) < _CACHE_TTL_SECONDS:
            cached = _override_cache.get("data")
            if isinstance(cached, dict):
                return cached
    try:
        with open(OVERRIDES_PATH, "r") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            out: Dict[str, str] = {}
        else:
            out = {str(k): str(v).strip() for k, v in data.items() if v and str(v).strip()}
    except Exception:
        out = {}
    with _lock:
        _override_cache["at"] = now
        _override_cache["data"] = out
    return out


def _chain_names_path() -> str:
    from internal.live_subnets import _cache_path

    return os.path.join(os.path.dirname(_cache_path()), "chain_subnet_names.json")


def _chain_names() -> Dict[int, str]:
    """Names the chain sync saved. "" means the owner has set none. Never touches the network."""
    path = _chain_names_path()
    try:
        st = os.stat(path)
        key = (path, st.st_ino, st.st_mtime_ns, st.st_size)
        if _chain_cache["key"] != key:
            with open(path, encoding="utf-8") as f:
                data = {int(k): str(v) for k, v in json.load(f).items()}
            with _lock:
                _chain_cache.update(key=key, data=data)
        return _chain_cache["data"]
    except FileNotFoundError:
        return {}
    except Exception as exc:
        logger.warning("chain subnet names unreadable: %s", exc)
        return {}


def save_chain_names(owner_set_names: Dict[int, str]) -> None:
    """Replace the saved names with this sync's. An empty (failed) read keeps the last ones."""
    names = {int(n): "" if is_generic_display_name(v, n) else v for n, v in owner_set_names.items()}
    if not names or names == _chain_names():
        return
    from internal.file_utils import safe_write_json

    try:
        safe_write_json(_chain_names_path(), names, indent=None)
    except Exception as exc:
        logger.warning("chain subnet names not saved: %s", exc)


def _known_name(n: int) -> Optional[str]:
    """Override, else the chain's answer. None until the chain sync has seen this subnet."""
    override = _load_name_overrides().get(str(n))
    if override:
        return override
    names = _chain_names()
    return (names[n] or f"SN{n}") if n in names else None


def resolve_subnet_name(
    netuid: int,
    *,
    local: Optional[Dict[str, Any]] = None,
    row_name: Optional[str] = None,
) -> str:
    """Priority: override → name set on chain → SN{n}. Reads local files only.

    Until the chain sync has seen a subnet, the row's own name and then the
    local registry stand in.
    """
    try:
        n = int(netuid)
    except (TypeError, ValueError):
        return "SN?"
    known = _known_name(n)
    if known:
        return known
    if not is_generic_display_name(row_name, n):
        return str(row_name).strip()
    local = local if local is not None else _load_local_registry()
    local_item = local.get(str(n)) if isinstance(local, dict) else None
    if isinstance(local_item, dict) and not _is_bad_name(local_item.get("name")):
        return str(local_item["name"]).strip()
    return f"SN{n}"


def is_generic_display_name(name: Any, netuid: int) -> bool:
    """True when label is empty, bad registry, or bare SN{n} (no human name)."""
    if _is_bad_name(name):
        return True
    label = str(name).strip()
    if not label:
        return True
    return bool(re.match(rf"^SN{int(netuid)}$", label, re.I))


def _subnet_row_name_trustworthy(subnet_row: Dict[str, Any]) -> bool:
    src = str(subnet_row.get("source") or "").lower()
    if src in ("taomarketcap", "blockmachine", "merged"):
        return True
    sources = subnet_row.get("sources")
    if isinstance(sources, list):
        return any(str(s).lower() in ("taomarketcap", "blockmachine") for s in sources)
    return False


def _prefer_ladder_hint(hint: Optional[str], canon: str, netuid: int) -> bool:
    """True when a pump-ladder label is a live, more-specific form of canon (not stale meme)."""
    if not hint or _is_bad_name(hint) or is_generic_display_name(hint, netuid):
        return False
    h = str(hint).strip()
    c = str(canon).strip()
    if is_generic_display_name(c, netuid):
        return True
    if h.lower() == c.lower():
        return True
    hl, cl = h.lower(), c.lower()
    return hl.startswith(cl + " ") or hl.startswith(cl + "-") or hl.startswith(cl + "·")


def display_name_for_netuid(
    netuid: int,
    *,
    subnet_row: Optional[Dict[str, Any]] = None,
    ladder_hint: Optional[str] = None,
) -> str:
    """Canonical display name for UI cards (pump desk, picks, trail)."""
    try:
        n = int(netuid)
    except (TypeError, ValueError):
        return "SN?"

    known = _known_name(n)
    if known:
        return known

    row_name = subnet_row.get("name") if isinstance(subnet_row, dict) else None
    canon = resolve_subnet_name(n)

    hint = ladder_hint
    if not hint and isinstance(subnet_row, dict):
        hint = subnet_row.get("name")
    if hint and _is_bad_name(hint):
        hint = None

    if hint and _prefer_ladder_hint(hint, canon, n):
        if not isinstance(subnet_row, dict) or not _subnet_row_name_trustworthy(subnet_row):
            return str(hint).strip()

    if row_name and not is_generic_display_name(row_name, n):
        if isinstance(subnet_row, dict) and _subnet_row_name_trustworthy(subnet_row):
            return str(row_name).strip()
        if not is_generic_display_name(canon, n) and str(row_name).strip() != canon:
            return canon

    return resolve_subnet_name(n, row_name=hint)


def enrich_subnet_row(row: Dict[str, Any], **kwargs: Any) -> Dict[str, Any]:
    """Return a copy with canonical ``name`` (and ``symbol`` when missing)."""
    out = dict(row)
    netuid = _netuid_key(out)
    if netuid is None:
        return out
    out["netuid"] = netuid
    kwargs.setdefault("row_name", out.get("name"))
    resolved = resolve_subnet_name(netuid, **kwargs)
    if str(resolved).lower() in {"snnone", "none"} or resolved.startswith("SNNone"):
        resolved = f"SN{netuid}"
    out["name"] = resolved
    if not out.get("symbol"):
        out["symbol"] = str(out["name"])[:6].upper() if out["name"] else f"SN{netuid}"
    return out


def enrich_subnet_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    local = _load_local_registry()
    return [enrich_subnet_row(r, local=local) for r in (rows or [])]


def name_for_netuid(netuid: Any) -> str:
    return resolve_subnet_name(netuid)


def canonical_subnet_display(sn: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Return netuid/name/symbol with canonical name resolution (picks, horizon, shortlist)."""
    if not isinstance(sn, dict):
        return None
    netuid = sn.get("netuid")
    if netuid is None:
        netuid = sn.get("id")
    if netuid is None:
        return None
    try:
        row = enrich_subnet_row(
            {"netuid": int(netuid), "name": sn.get("name"), "symbol": sn.get("symbol")}
        )
    except Exception:
        row = {"netuid": int(netuid), "name": name_for_netuid(netuid), "symbol": sn.get("symbol")}
    return {
        "netuid": row.get("netuid"),
        "name": row.get("name"),
        "symbol": row.get("symbol"),
    }


def refresh_daily_pick_names(payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Re-resolve pick/candidate subnet names from netuid (stale TMC/cache labels)."""
    base = dict(payload) if isinstance(payload, dict) else {}
    for key in ("pick", "candidate"):
        block = base.get(key)
        if not isinstance(block, dict):
            continue
        sn = block.get("subnet")
        if not isinstance(sn, dict):
            continue
        canon = canonical_subnet_display(sn)
        if not canon:
            continue
        updated = dict(block)
        updated["subnet"] = {**sn, **canon}
        base[key] = updated

    hv = base.get("horizon_views")
    if isinstance(hv, dict) and isinstance(hv.get("views"), dict):
        views = dict(hv["views"])
        for chip_id, view in views.items():
            if not isinstance(view, dict):
                continue
            sn = view.get("subnet")
            if not isinstance(sn, dict):
                continue
            canon = canonical_subnet_display(sn)
            if not canon:
                continue
            views[chip_id] = {**view, "subnet": {**sn, **canon}}
        base["horizon_views"] = {**hv, "views": views}
    return base


def refresh_stored_names(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Re-resolve ``name`` from netuid on read for persisted predictions/signals/trail rows."""
    out: List[Dict[str, Any]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            out.append(row)
            continue
        item = dict(row)
        netuid = item.get("netuid")
        if netuid is None:
            netuid = item.get("subnet_id") or item.get("id")
        if netuid is not None:
            item["name"] = resolve_subnet_name(netuid, row_name=item.get("name"))
        subnet = item.get("subnet")
        if isinstance(subnet, dict) and subnet.get("netuid") is not None:
            item["subnet"] = {**subnet, "name": resolve_subnet_name(subnet["netuid"], row_name=subnet.get("name"))}
        out.append(item)
    return out
