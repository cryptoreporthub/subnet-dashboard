"""Behavioral tests for issue #1797 production chain_rows wiring in SnapshotBuilder.

Uses the real default SnapshotBuilder, ChainReader, ChainClient, and
read_chain_membership with only the HTTP RPC transport (_timed_post) faked.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import struct
import time
from typing import Any, Dict, List, Optional, Tuple

import pytest
import requests

import internal.chain_client as chain_client
from internal.chain_price import storage_keys as sk
from internal.chain_read import ChainRead
import internal.subnet_universe as su
from internal.subnet_universe import (
    SnapshotBuilder,
    UniverseSnapshot,
    _validity_entry,
    universe_snapshot_feed_meta,
)

BLOCK_HASH = "0x9df0d42a11111111111111111111111111111111111111111111111111111111"
OTHER_HASH = "0xdeadbeef22222222222222222222222222222222222222222222222222222222"
CURRENT_BLOCK = 9060887


def _u64_hex(val: int) -> str:
    return "0x" + struct.pack("<Q", int(val)).hex()


def _u16_hex(val: int) -> str:
    return "0x" + struct.pack("<H", int(val)).hex()


class _FakeResponse:
    def __init__(self, payload: Dict[str, Any], status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code
        self.headers: Dict[str, str] = {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self) -> Dict[str, Any]:
        return self._payload


def _make_rpc_transport(
    *,
    members: Dict[int, Dict[str, int]],
    block_hash: str = BLOCK_HASH,
    reserve_echo_hash: Optional[str] = None,
    block_number: int = CURRENT_BLOCK,
    header_status: int = 200,
    hang_on_reserves: bool = False,
):
    """Build a fake _timed_post answering real Substrate JSON-RPC calls."""
    member_ids = sorted(members.keys())
    net_keys = {n: sk.map_key_hex(b"NetworksAdded", n) for n in member_ids}
    total_key = sk.total_networks_key_hex()
    ts_key = sk.timestamp_now_key_hex()

    calls: List[Tuple[str, str, List[Any]]] = []

    def fake_post(
        endpoint: str,
        payload: Dict[str, Any],
        timeout: float,
        *,
        deadline_monotonic: Optional[float] = None,
    ) -> _FakeResponse:
        method = payload["method"]
        params = payload.get("params") or []
        calls.append((endpoint, method, params))

        if method == "chain_getFinalizedHead":
            return _FakeResponse({"jsonrpc": "2.0", "id": payload["id"], "result": block_hash})

        if method == "state_getKeysPaged":
            prefix = params[0]
            start_key = params[2]
            if start_key is not None:
                return _FakeResponse({"jsonrpc": "2.0", "id": payload["id"], "result": []})
            assert prefix == sk.networks_added_prefix_hex()
            return _FakeResponse(
                {
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": [net_keys[n] for n in member_ids],
                }
            )

        if method == "state_queryStorageAt":
            req_keys = params[0]
            at_hash = params[1]
            # Membership batch includes TotalNetworks key; reserve batch includes Timestamp.Now.
            if total_key in req_keys:
                changes = [[net_keys[n], "0x01"] for n in member_ids]
                changes.append([total_key, _u16_hex(len(member_ids) + 1)])
                return _FakeResponse(
                    {
                        "jsonrpc": "2.0",
                        "id": payload["id"],
                        "result": [{"block": at_hash, "changes": changes}],
                    }
                )
            if hang_on_reserves:
                if deadline_monotonic is not None:
                    rem = max(0.0, deadline_monotonic - time.monotonic())
                    time.sleep(min(timeout, rem))
                else:
                    time.sleep(min(timeout, 0.25))
                raise requests.ReadTimeout("simulated slow chain RPC")

            echo = reserve_echo_hash or at_hash
            changes = [[ts_key, _u64_hex(1789328964000)]]
            for n in member_ids:
                info = members[n]
                changes.append([sk.map_key_hex(b"SubnetTAO", n), _u64_hex(info["tao_raw"])])
                changes.append([sk.map_key_hex(b"SubnetAlphaIn", n), _u64_hex(info["alpha_raw"])])
                changes.append(
                    [sk.map_key_hex(b"NetworkRegisteredAt", n), _u64_hex(info["registered_at"])]
                )
            return _FakeResponse(
                {
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": [{"block": echo, "changes": changes}],
                }
            )

        if method == "chain_getHeader":
            if header_status != 200:
                return _FakeResponse({"error": {"code": -32000, "message": "boom"}}, header_status)
            return _FakeResponse(
                {
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {"number": hex(block_number)},
                }
            )

        raise AssertionError(f"Unexpected RPC method called: {method} ({params})")

    return fake_post, calls


@pytest.fixture(autouse=True)
def _clean_rpc_env(monkeypatch):
    monkeypatch.setenv("FINNEY_RPC_URL", "https://finney.test")
    monkeypatch.setenv("BLOCKMACHINE_RPC_URL", "https://bm.test")
    chain_client._RL_UNTIL.clear()
    chain_client._RL_STEP.clear()
    yield
    chain_client._RL_UNTIL.clear()
    chain_client._RL_STEP.clear()


def _prior_with_rows(rows: List[Dict[str, Any]], *, minutes_ago: float = 10.0) -> UniverseSnapshot:
    resolved_at = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
    netuids = tuple(sorted(int(r["netuid"]) for r in rows))
    vmap = {
        str(n): _validity_entry(validity="positive", sources=["taomarketcap", "blockmachine_probe"])
        for n in netuids
    }
    return UniverseSnapshot(
        netuids=netuids,
        rows=tuple(rows),
        resolved_at=resolved_at,
        status="ok",
        degraded=False,
        validity_map=vmap,
        chain=ChainRead.parse(
            {"block_hash": BLOCK_HASH, "netuids": [n for n in netuids if n != 0], "rpc": "finney"}
        ),
    )


def test_default_builder_tmc_outage_cold_boot_uses_pinned_chain_prices_and_honest_meta(monkeypatch):
    """Real default builder (only _timed_post faked): TMC down + cold boot yields chain_only prices."""
    members = {
        1: {"tao_raw": 10_000_000_000_000, "alpha_raw": 1_000_000_000_000_000, "registered_at": 1497824},
        2: {"tao_raw": 5_000_000_000_000, "alpha_raw": 2_000_000_000_000_000, "registered_at": 2734060},
    }
    fake_post, calls = _make_rpc_transport(members=members)
    monkeypatch.setattr(chain_client, "_timed_post", fake_post)

    built = SnapshotBuilder(tmc_fetch=lambda: (set(), {}, False)).build(None).snapshot

    assert built.status == "degraded"
    assert built.degraded is True
    assert built.chain is not None
    assert built.chain.block_hash == BLOCK_HASH
    assert built.chain.rpc == "finney"

    by_id = {int(r["netuid"]): r for r in built.rows}
    sn1 = by_id[1]
    assert sn1["source"] == "chain_only"
    assert sn1["stale"] is True
    assert sn1["price"] == pytest.approx(0.01)
    assert sn1["price_source"] == "finney"
    assert sn1["sources"] == ["finney"]
    assert sn1["registered_at"] == 1497824
    assert sn1["total_tao"] == pytest.approx(10000.0)
    assert sn1["total_alpha"] == pytest.approx(1000000.0)
    assert sn1["liquidity"] == pytest.approx(20000.0)
    assert sn1["tao_reserve_raw"] == 10_000_000_000_000
    assert sn1["alpha_reserve_raw"] == 1_000_000_000_000_000

    sn2 = by_id[2]
    assert sn2["source"] == "chain_only"
    assert sn2["price"] == pytest.approx(0.0025)
    assert sn2["registered_at"] == 2734060

    meta = universe_snapshot_feed_meta(built)
    assert meta["source"] == "chain_only"
    assert "finney" in meta["sources"]

    # Exactly 1 reserve state_queryStorageAt call at the pinned block, 0 header/per-subnet calls.
    methods = [m for _, m, _ in calls]
    assert methods.count("chain_getHeader") == 0
    reserve_calls = [
        p for _, m, p in calls if m == "state_queryStorageAt" and sk.timestamp_now_key_hex() in p[0]
    ]
    assert len(reserve_calls) == 1
    assert reserve_calls[0][1] == BLOCK_HASH


def test_default_builder_healthy_tmc_applies_chain_price_reserves_and_registered_at(monkeypatch):
    """Healthy TMC + healthy chain: chain supplies spot price, reserves, registered_at; TMC keeps deltas."""
    members = {
        1: {"tao_raw": 10_000_000_000_000, "alpha_raw": 500_000_000_000_000, "registered_at": 1497824},
    }
    fake_post, calls = _make_rpc_transport(members=members)
    monkeypatch.setattr(chain_client, "_timed_post", fake_post)

    tmc_rows = {
        0: {"netuid": 0, "name": "Root", "price": 1.0},
        1: {
            "netuid": 1,
            "name": "Apex",
            "price": 0.999,
            "price_change_24h": 4.5,
            "price_change_7d": 12.0,
            "price_change_30d": -3.0,
            "volume": 50000.0,
            "market_cap": 123456.0,
        },
    }
    built = SnapshotBuilder(tmc_fetch=lambda: ({0, 1}, tmc_rows, True)).build(None).snapshot

    assert built.status == "ok"
    assert built.degraded is False
    by_id = {int(r["netuid"]): r for r in built.rows}
    sn1 = by_id[1]
    assert sn1["source"] == "taomarketcap"
    assert sn1["price"] == pytest.approx(0.02)
    assert sn1["price_source"] == "finney"
    assert "finney" in sn1["sources"]
    assert sn1["registered_at"] == 1497824
    assert sn1["total_tao"] == pytest.approx(10000.0)
    assert sn1["total_alpha"] == pytest.approx(500000.0)
    assert sn1["liquidity"] == pytest.approx(20000.0)
    # Fresh TMC deltas & market fields stay intact.
    assert sn1["price_change_24h"] == 4.5
    assert sn1["price_change_7d"] == 12.0
    assert sn1["price_change_30d"] == -3.0
    assert sn1["volume"] == 50000.0
    assert sn1["market_cap"] == 123456.0
    # Root untouched.
    assert by_id[0]["price"] == 1.0
    assert all(m != "chain_getHeader" for _, m, _ in calls)


def test_default_builder_outage_carries_prior_and_overlays_chain_price_clearing_stale_deltas(
    monkeypatch,
):
    """Steady-state outage: prior has registered_at -> 0 header calls, stale_cache gets fresh chain price."""
    members = {
        1: {"tao_raw": 10_000_000_000_000, "alpha_raw": 250_000_000_000_000, "registered_at": 1497824},
    }
    fake_post, calls = _make_rpc_transport(members=members)
    monkeypatch.setattr(chain_client, "_timed_post", fake_post)

    prior = _prior_with_rows(
        [
            {"netuid": 0, "name": "Root", "price": 1.0, "source": "taomarketcap"},
            {
                "netuid": 1,
                "name": "Apex",
                "price": 0.5,
                "price_change_24h": 9.9,
                "price_change_7d": 15.0,
                "price_change_30d": 20.0,
                "registered_at": 1497824,
                "source": "taomarketcap",
            },
        ]
    )
    built = SnapshotBuilder(tmc_fetch=lambda: (set(), {}, False)).build(prior).snapshot
    by_id = {int(r["netuid"]): r for r in built.rows}
    sn1 = by_id[1]
    assert sn1["source"] == "stale_cache"
    assert sn1["stale"] is True
    assert sn1["price"] == pytest.approx(0.04)
    assert sn1["price_source"] == "finney"
    assert "finney" in sn1["sources"]
    assert sn1["price_change_24h"] is None
    assert sn1["price_change_7d"] is None
    assert sn1["price_change_30d"] is None
    assert all(m != "chain_getHeader" for _, m, _ in calls)


def test_first_outage_after_deploy_catches_reregistered_netuid_without_prior_registered_at(
    monkeypatch,
):
    """First outage on pre-deploy LKG (no prior registered_at): catches re-registered & unseeded netuids."""
    members = {
        # Established subnet (registered millions of blocks ago)
        1: {"tao_raw": 10_000_000_000_000, "alpha_raw": 500_000_000_000_000, "registered_at": 1497824},
        # Re-registered 3 blocks before head (within 10-min window since prior snapshot)
        2: {"tao_raw": 4_000_000_000_000, "alpha_raw": 400_000_000_000_000, "registered_at": CURRENT_BLOCK - 3},
        # Re-registered 2 blocks before head AND unseeded pool (0 reserves)
        3: {"tao_raw": 0, "alpha_raw": 0, "registered_at": CURRENT_BLOCK - 2},
    }
    fake_post, calls = _make_rpc_transport(members=members, block_number=CURRENT_BLOCK)
    monkeypatch.setattr(chain_client, "_timed_post", fake_post)

    # Pre-deploy rows intentionally omit registered_at.
    prior = _prior_with_rows(
        [
            {"netuid": 1, "name": "OldApex", "price": 0.5, "volume": 100.0, "source": "taomarketcap"},
            {"netuid": 2, "name": "OldDeadSN2", "price": 0.8, "volume": 200.0, "source": "taomarketcap"},
            {"netuid": 3, "name": "OldDeadSN3", "price": 0.7, "volume": 300.0, "source": "taomarketcap"},
        ],
        minutes_ago=10.0,
    )
    built = SnapshotBuilder(tmc_fetch=lambda: (set(), {}, False)).build(prior).snapshot
    by_id = {int(r["netuid"]): r for r in built.rows}

    # SN1 safely carried with fresh chain price + registered_at stamped for future cycles.
    assert by_id[1]["source"] == "stale_cache"
    assert by_id[1]["name"] == "OldApex"
    assert by_id[1]["price"] == pytest.approx(0.02)
    assert by_id[1]["registered_at"] == 1497824

    # SN2 caught as re-registered: old TMC identity dropped, fresh chain_only price kept.
    assert by_id[2]["source"] == "chain_only"
    assert by_id[2].get("name") != "OldDeadSN2"
    assert by_id[2].get("volume") is None
    assert by_id[2]["price"] == pytest.approx(0.01)
    assert by_id[2]["registered_at"] == CURRENT_BLOCK - 3

    # SN3 caught as re-registered despite 0 reserves: old TMC identity dropped, no fake 1.0 price.
    assert by_id[3]["source"] == "chain_only"
    assert by_id[3].get("name") != "OldDeadSN3"
    assert by_id[3].get("price") is None
    assert by_id[3]["registered_at"] == CURRENT_BLOCK - 2

    assert sum(1 for _, m, _ in calls if m == "chain_getHeader") == 1


def test_first_outage_header_failure_fails_closed_on_unknown_prior_registration(monkeypatch):
    """If chain_getHeader fails on pre-deploy LKG, refuse stale carry but keep live chain prices."""
    members = {
        1: {"tao_raw": 10_000_000_000_000, "alpha_raw": 500_000_000_000_000, "registered_at": 1497824},
    }
    fake_post, _ = _make_rpc_transport(members=members, header_status=500)
    monkeypatch.setattr(chain_client, "_timed_post", fake_post)

    prior = _prior_with_rows(
        [{"netuid": 1, "name": "UnverifiedOldName", "price": 0.5, "source": "taomarketcap"}],
        minutes_ago=10.0,
    )
    built = SnapshotBuilder(tmc_fetch=lambda: (set(), {}, False)).build(prior).snapshot
    by_id = {int(r["netuid"]): r for r in built.rows}
    assert by_id[1]["source"] == "chain_only"
    assert by_id[1].get("name") != "UnverifiedOldName"
    assert by_id[1]["price"] == pytest.approx(0.02)
    assert by_id[1]["registered_at"] == 1497824


def test_pinned_block_echo_mismatch_rejects_chain_rows(monkeypatch):
    """Fail closed when state_queryStorageAt echoes a block hash different from the pinned head."""
    members = {
        1: {"tao_raw": 10_000_000_000_000, "alpha_raw": 500_000_000_000_000, "registered_at": 1497824},
    }
    fake_post, _ = _make_rpc_transport(members=members, reserve_echo_hash=OTHER_HASH)
    monkeypatch.setattr(chain_client, "_timed_post", fake_post)

    built = SnapshotBuilder(tmc_fetch=lambda: (set(), {}, False)).build(None).snapshot
    by_id = {int(r["netuid"]): r for r in built.rows}
    # Poisoned unpinned reserve response must be rejected: no chain price or registered_at stamped.
    assert by_id[1].get("price") is None
    assert by_id[1].get("registered_at") is None

    # Direct defense-in-depth check on a bare reader double without ChainReader._echo_mismatch.
    class _BareMismatchReader:
        def call_fn(self):
            def _call(method, params):
                changes = [
                    [sk.map_key_hex(b"SubnetTAO", 1), _u64_hex(10_000_000_000_000)],
                    [sk.map_key_hex(b"SubnetAlphaIn", 1), _u64_hex(500_000_000_000_000)],
                    [sk.map_key_hex(b"NetworkRegisteredAt", 1), _u64_hex(1497824)],
                ]
                return [{"block": OTHER_HASH, "changes": changes}], "ok"

            return _call

    chain = ChainRead.parse({"block_hash": BLOCK_HASH, "netuids": [1], "rpc": "finney"})
    assert su._read_chain_rows_at_block(_BareMismatchReader(), chain, [1]) == {}


def test_chain_rows_fetch_bounded_by_deadline_with_no_per_subnet_fallback(monkeypatch):
    """Slow/down chain on reserve batch stops at deadline and never issues per-subnet RPCs."""
    members = {
        1: {"tao_raw": 10_000_000_000_000, "alpha_raw": 500_000_000_000_000, "registered_at": 1497824},
        2: {"tao_raw": 5_000_000_000_000, "alpha_raw": 250_000_000_000_000, "registered_at": 2734060},
    }
    fake_post, calls = _make_rpc_transport(members=members, hang_on_reserves=True)
    monkeypatch.setattr(chain_client, "_timed_post", fake_post)

    prior = _prior_with_rows(
        [
            {"netuid": 1, "name": "Apex", "price": 0.5, "registered_at": 1497824, "source": "taomarketcap"},
            {"netuid": 2, "name": "Omron", "price": 0.3, "registered_at": 2734060, "source": "taomarketcap"},
        ]
    )
    t0 = time.monotonic()
    built = SnapshotBuilder(
        tmc_fetch=lambda: (set(), {}, False),
        probe_budget_seconds=0.18,
    ).build(prior).snapshot
    elapsed = time.monotonic() - t0

    assert elapsed < 0.65
    assert built.degraded is True
    by_id = {int(r["netuid"]): r for r in built.rows}
    # Gracefully kept prior rows as stale_cache without crashing.
    assert by_id[1]["source"] == "stale_cache"
    assert by_id[1]["price"] == 0.5

    # Zero per-subnet RPC fallback methods ever called.
    forbidden = {"swap_currentAlphaPrice", "subnetInfo_getDynamicInfo", "subnetInfo_getAllDynamicInfo"}
    called_methods = {m for _, m, _ in calls}
    assert called_methods.isdisjoint(forbidden)

    # Expired deadline guard directly prevents any RPC call.
    called = []

    class _FailIfCalledReader:
        def call_fn(self):
            def _call(method, params):
                called.append(method)
                return None, "rpc_error"

            return _call

    chain = ChainRead.parse({"block_hash": BLOCK_HASH, "netuids": [1], "rpc": "finney"})
    assert su._read_chain_rows_at_block(
        _FailIfCalledReader(), chain, [1], deadline=time.monotonic() - 0.01
    ) == {}
    assert called == []


def test_pinned_provider_fallback_sends_reserve_batch_only_to_head_provider(monkeypatch):
    """When Finney fails the head pin and Blockmachine serves it, reserves stay pinned to Blockmachine."""
    members = {
        1: {"tao_raw": 10_000_000_000_000, "alpha_raw": 500_000_000_000_000, "registered_at": 1497824},
    }
    base_post, calls = _make_rpc_transport(members=members)

    def flaky_finney_post(endpoint, payload, timeout, *, deadline_monotonic=None):
        if endpoint == "https://finney.test":
            calls.append((endpoint, payload["method"], payload.get("params") or []))
            return _FakeResponse({"error": {"code": -32000, "message": "finney down"}}, 503)
        return base_post(endpoint, payload, timeout, deadline_monotonic=deadline_monotonic)

    monkeypatch.setattr(chain_client, "_timed_post", flaky_finney_post)

    built = SnapshotBuilder(tmc_fetch=lambda: (set(), {}, False)).build(None).snapshot
    assert built.chain is not None
    assert built.chain.rpc == "blockmachine"
    by_id = {int(r["netuid"]): r for r in built.rows}
    assert by_id[1]["price"] == pytest.approx(0.02)
    assert by_id[1]["price_source"] == "blockmachine"
    assert by_id[1]["sources"] == ["blockmachine"]

    reserve_endpoints = [
        ep
        for ep, m, p in calls
        if m == "state_queryStorageAt" and sk.timestamp_now_key_hex() in p[0]
    ]
    assert reserve_endpoints == ["https://bm.test"]


def test_one_stale_row_is_dropped_from_the_council_feed_without_blocking_it(monkeypatch):
    from types import SimpleNamespace

    import internal.subnet_universe as universe
    from internal.subnets.feed import get_council_subnet_feed

    rows = [
        {"netuid": 1, "price": 1.0, "source": "taomarketcap"},
        {"netuid": 2, "price": 1.0, "source": "stale_cache", "stale": True},
    ]
    snap = SimpleNamespace(status="ok", degraded=False, rows=rows)
    monkeypatch.setattr(universe, "get_snapshot", lambda: snap)
    assert [r["netuid"] for r in get_council_subnet_feed()[0]] == [1]


def test_partial_tmc_omission_keeps_status_ok_and_marks_only_that_row_stale(tmp_path, monkeypatch):
    import internal.subnet_universe as universe

    def tmc(present):
        rows = {n: {"netuid": n, "price": 1.0, "source": "taomarketcap"} for n in present}
        return lambda: (set(rows), rows, True)

    probe = lambda netuids, deadline: ({n: True for n in netuids}, True)
    first = universe.SnapshotBuilder(tmc_fetch=tmc([1, 2]), probe_fetch=probe).build(None).snapshot
    second = universe.SnapshotBuilder(tmc_fetch=tmc([1]), probe_fetch=probe).build(first).snapshot
    by_netuid = {r["netuid"]: r for r in second.rows}
    assert second.status == "ok"
    assert by_netuid[2]["stale"] is True and not by_netuid[1].get("stale")
