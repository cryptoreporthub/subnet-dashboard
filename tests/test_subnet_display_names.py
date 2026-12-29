"""Tests for display_name_for_netuid and pump desk feed."""

from unittest.mock import patch

from internal.subnet_names import display_name_for_netuid, is_generic_display_name
from internal.subnets.feed import load_subnets_for_display



def test_is_generic_display_name():
    assert is_generic_display_name("SN78", 78)
    assert is_generic_display_name("Unknown", 78)
    assert not is_generic_display_name("Loosh", 78)







def test_display_name_prefers_enriched_row(monkeypatch):
    monkeypatch.setattr("internal.subnet_names._load_name_overrides", lambda: {})
    row = {"netuid": 40, "name": "Chunking", "source": "taomarketcap"}
    name = display_name_for_netuid(40, subnet_row=row)
    assert name == "Chunking"



def test_display_name_override_wins_over_trustworthy_live(monkeypatch):
    """A deliberate override beats a 'trustworthy' live feed name (Blockmachine/TMC).

    Regression for the live hero label flipping back off the curated name when the
    source is live rather than degraded/snapshot.
    """
    monkeypatch.setattr(
        "internal.subnet_names._load_name_overrides",
        lambda: {"40": "ralph"},
    )
    name = display_name_for_netuid(
        40,
        subnet_row={"netuid": 40, "name": "Chunking", "source": "blockmachine"},
    )
    assert name == "ralph"


def test_canonical_display_override_wins(monkeypatch):
    """Override also wins via canonical display used by picks/horizon enrichment."""
    monkeypatch.setattr(
        "internal.subnet_names._load_name_overrides",
        lambda: {"40": "ralph"},
    )
    from internal.subnet_names import canonical_subnet_display

    out = canonical_subnet_display({"netuid": 40, "name": "Chunking"})
    assert out["name"] == "ralph"


def test_load_subnets_for_display_uses_council_feed(monkeypatch):
    monkeypatch.setattr(
        "internal.subnets.feed.load_subnets_source",
        lambda timeout=None: [{"netuid": 16, "name": "BitKoop", "source": "taomarketcap"}],
    )
    monkeypatch.setattr("internal.subnets.feed.registry_subnet_rows", lambda: [])
    rows = load_subnets_for_display()
    assert rows[0]["name"] == "BitKoop"
    assert rows[0]["source"] == "taomarketcap"



def test_load_subnets_for_display_registry_fallback(monkeypatch):
    monkeypatch.setattr("internal.subnets.feed.load_subnets_source", lambda timeout=None: [])
    with patch("internal.subnet_names.enrich_subnet_rows") as enrich:
        enrich.return_value = [{"netuid": 1, "name": "Alpha"}]
        rows = load_subnets_for_display()
    assert rows[0]["name"] == "Alpha"
