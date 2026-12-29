"""Subnet names come from the chain sync's file, and no name lookup touches the network."""

import asyncio
import json
import pickle
import struct
import time

import pytest

import internal.subnet_names as sn
from internal.chain_client import ChainClient, _decode_all_alpha_prices, _decode_all_dynamic_info
from tests.test_chain_client_dynamic_info import _compact


def _vec(text):
    raw = text.encode()
    return _compact(len(raw)) + b"".join(_compact(b) for b in raw)


def _info(netuid, name, identity, tao_in=15_000_000_000):
    head = _compact(netuid) + bytes(64) + _vec(name) + _vec("F") + b"".join(_compact(v) for v in (99, 100, 2, 0))
    reserves = b"".join(_compact(v) for v in (3_000_000_000, 2_000_000_000, tao_in))
    rest = b"".join(_compact(v) for v in (1, 2, 3, 4, 0, 1 << 70, 8_938_771))
    if identity is None:
        record = b"\x00"
    else:
        fields = [identity, "https://github.com/x/y", "", "", "", "d" * 300, "", ""]
        record = b"\x01" + b"".join(_compact(len(f.encode())) + f.encode() for f in fields)
    return b"\x01" + head + reserves + rest + record + bytes(16)


def _all(*infos):
    return list(_compact(len(infos)) + b"".join(infos))


CHAIN = _all(
    _info(3, "Teutonic", "Teutonic"),
    b"\x00",
    _info(29, "hoτfloaτ", "hoτfloaτ"),
    _info(33, "SN33", "SN33"),
    _info(59, "agent-arena", None),
    _info(145, "empty pool", "empty pool", tao_in=0),
)


@pytest.fixture
def names_file(monkeypatch, tmp_path):
    path = tmp_path / "chain_subnet_names.json"
    monkeypatch.setattr(sn, "_chain_names_path", lambda: str(path))
    monkeypatch.setattr(sn, "_load_name_overrides", lambda: {"0": "Root"})
    monkeypatch.setattr(sn, "_load_local_registry", lambda: {"3": {"name": "Templar"}, "59": {"name": "Agent Arena"}})
    return path


def test_one_reply_gives_every_pool_and_only_names_owners_set():
    pools, names = _decode_all_dynamic_info(CHAIN)
    assert names == {3: "Teutonic", 29: "hoτfloaτ", 33: "SN33", 59: "", 145: "empty pool"}
    assert sorted(pools) == [3, 29, 33, 59]
    assert pools[59]["total_tao"] == 15.0


PRICES = "0x" + (_compact(3) + b"".join(struct.pack("<HQ", n, p) for n, p in ((3, 21_401_237), (29, 5), (54, 7)))).hex()


@pytest.mark.parametrize("raw", [
    None, [], [0], CHAIN[:-1], CHAIN + [0], CHAIN[:200], [CHAIN[0], 2] + CHAIN[2:],
    _all(_info(3, "A", "A"), _info(3, "B", "B")),
])
def test_changed_layout_is_refused(raw):
    with pytest.raises(ValueError):
        _decode_all_dynamic_info(raw)


def test_chain_answer_wins_and_unset_shows_the_number(names_file):
    sn.save_chain_names(_decode_all_dynamic_info(CHAIN)[1])
    assert sn.name_for_netuid(3) == "Teutonic"
    assert sn.display_name_for_netuid(3, subnet_row={"name": "Templar", "source": "taomarketcap"}, ladder_hint="Templar X") == "Teutonic"
    assert [sn.name_for_netuid(n) for n in (0, 33, 59)] == ["Root", "SN33", "SN59"]
    rows = sn.refresh_stored_names([{"netuid": 59, "name": "Agent Arena", "subnet": {"netuid": 3, "name": "Templar"}}])
    assert (rows[0]["name"], rows[0]["subnet"]["name"]) == ("SN59", "Teutonic")
    assert sn.refresh_stored_names([{"netuid": "bad", "name": "x"}])[0]["name"] == "SN?"


def test_names_file_is_read_once_until_it_changes(names_file, monkeypatch):
    reads = []
    real_load = json.load
    monkeypatch.setattr(sn.json, "load", lambda f: reads.append(1) or real_load(f))
    names_file.write_text('{"3": "Teutonic"}')
    assert [sn.name_for_netuid(3) for _ in range(3)] == ["Teutonic"] * 3
    assert len(reads) == 1
    names_file.write_text('{"3": "Something new"}')
    assert sn.name_for_netuid(3) == "Something new"


def test_row_name_stands_in_until_the_first_sync(names_file):
    assert sn.refresh_stored_names([{"netuid": 54, "name": "Yanez"}])[0]["name"] == "Yanez"
    assert sn.name_for_netuid(3) == "Templar"


def test_failed_read_keeps_names_and_a_removed_name_is_dropped(names_file):
    sn.save_chain_names({3: "Teutonic", 54: "Yanez"})
    sn.save_chain_names({})
    assert json.loads(names_file.read_text()) == {"3": "Teutonic", "54": "Yanez"}
    sn.save_chain_names({3: "Teutonic", 54: ""})
    assert sn.name_for_netuid(54) == "SN54"


def _client(call):
    client = ChainClient.__new__(ChainClient)
    client.is_healthy = lambda: True
    client.get_alpha_price_probed = lambda n: (1.0, "ok") if n != 59 else (None, "rpc_error")
    client._call = call
    return client


def test_sync_asks_twice_for_every_price_pool_and_name():
    replies = {"state_call": PRICES, "subnetInfo_getAllDynamicInfo": CHAIN}
    calls = []
    client = _client(lambda method, params: calls.append(method) or replies[method])
    client.get_alpha_price_probed = client.get_pool_state = None
    batch = client.get_subnet_price_rows_batch([3, 29, 59])
    assert sorted(calls) == sorted(replies)
    assert [(r["netuid"], r["price"], r["total_tao"]) for r in batch["rows"]] == [(3, 0.021401237, 15.0), (29, 5e-9, 15.0)]
    assert batch["netuid_outcomes"] == {3: "ok", 29: "ok", 59: "no_price"}
    assert batch["owner_set_names"][59] == ""


@pytest.mark.parametrize("raw", [None, "0x", "0x00", PRICES[:-2], PRICES + "00"])
def test_changed_price_layout_is_refused(raw):
    with pytest.raises(ValueError):
        _decode_all_alpha_prices(raw)


def test_fetch_child_passes_the_names_on(monkeypatch):
    from internal import live_subnets_fetch_child as child

    replies = {"state_call": PRICES, "subnetInfo_getAllDynamicInfo": CHAIN}
    monkeypatch.setenv("LIVE_SUBNETS_FETCH_MODE", "lite")
    monkeypatch.setenv("LIVE_SUBNETS_TEST_REQUESTED_NETUIDS", "[3, 59]")
    monkeypatch.setattr("internal.chain_client.get_default_client", lambda: _client(lambda method, _params: replies[method]))
    rows, _requested, meta = child.collect_chain_rows()
    assert [r["netuid"] for r in rows] == [3]
    names = pickle.loads(pickle.dumps(meta))["owner_set_names"]
    assert (names[3], names[59]) == ("Teutonic", "")


def test_sync_falls_back_to_one_call_per_subnet():
    def call(method, params):
        raise RuntimeError("method not found")

    client = _client(call)
    client.get_pool_state = lambda n: {"total_tao": float(n)}
    batch = client.get_subnet_price_rows_batch([3, 29])
    assert [r["total_tao"] for r in batch["rows"]] == [3.0, 29.0]
    assert batch["owner_set_names"] == {}


@pytest.mark.parametrize("rows", [[{"netuid": 3, "price": 1.0}, {"netuid": 54, "name": "SN54", "price": 2.0}], []])
def test_sync_saves_names_even_without_prices(names_file, monkeypatch, tmp_path, rows):
    from internal import live_subnets as ls

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(ls, "_sync_owner_process", lambda: True)
    monkeypatch.setattr(ls, "registry_ready", lambda: True)
    monkeypatch.setattr(ls, "_registry_list", lambda: [{"netuid": 3, "name": "Templar"}])
    fetch = {"rows": rows, "owner_set_names": {3: "Teutonic", 54: "Yanez"}}
    monkeypatch.setattr(ls, "_fetch_chain_data", lambda: fetch)
    assert ls._sync_once() is bool(rows)
    assert sn.name_for_netuid(54) == "Yanez"
    if rows:
        saved = json.loads((tmp_path / "live_subnets.json").read_text())["subnets"]
        assert [r["name"] for r in saved] == ["Teutonic", "Yanez"]


def test_every_reader_shows_the_chain_name(names_file, monkeypatch):
    from fetchers.taomarketcap import _overlay_market_fields
    from internal.dev_radar.service import build_dev_radar_rows
    from internal.pump import state
    from internal.share_pages import search

    sn.save_chain_names({3: "Teutonic"})
    old = {"netuid": 3, "name": "Templar"}
    assert _overlay_market_fields([], [old])[0]["name"] == "Teutonic"
    assert build_dev_radar_rows([old])[0]["name"] == "Teutonic"
    ladder = {"subnets": {"3": {**old, "transitions": [{"from_phase": "a", "to_phase": "b"}]}}}
    monkeypatch.setattr(state, "load_state", lambda path=None: ladder)
    assert state.get_top_movers()["movers"][0]["name"] == "Teutonic"
    monkeypatch.setattr("server.load_data", lambda path: {"3": old})
    assert [r["label"] for r in search.global_search("teuton")] == ["Teutonic (SN3)"]
    monkeypatch.setattr(search, "_predictions_data", lambda: {"resolved": [{**old, "id": "abcdef1234567890"}]})
    assert search.global_search("abcdef12")[-1]["label"].startswith("Teutonic ")


def test_names_file_survives_a_missing_folder_and_a_full_disk(names_file, monkeypatch, tmp_path):
    path = tmp_path / "new" / "chain_subnet_names.json"
    monkeypatch.setattr(sn, "_chain_names_path", lambda: str(path))
    sn.save_chain_names({3: "Teutonic", 54: "SN54"})
    assert json.loads(path.read_text()) == {"3": "Teutonic", "54": ""}

    def _full(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("internal.file_utils.json.dump", _full)
    sn.save_chain_names({3: "Other"})
    assert [p.name for p in path.parent.iterdir()] == [path.name]
    assert sn.name_for_netuid(3) == "Teutonic"


def test_predictions_page_leaves_the_event_loop_free(names_file, monkeypatch):
    from internal.learning import routes

    def _slow_ledger(**_kwargs):
        time.sleep(0.3)
        return {"predictions": [{"netuid": 54, "name": "Yanez"}], "resolved": []}

    monkeypatch.setattr(routes, "load_predictions", _slow_ledger)

    async def _run():
        task, ticks = asyncio.create_task(routes.api_predictions()), 0
        while not task.done():
            await asyncio.sleep(0.02)
            ticks += 1
        return ticks, task.result()

    ticks, response = asyncio.run(_run())
    assert ticks >= 5
    assert json.loads(response.body)["predictions"][0]["name"] == "Yanez"
