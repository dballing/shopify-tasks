#!/usr/bin/env python3
"""channel-stock: what counts as sold out, and where it is judged.

The classification rules are the whole task; each one below exists because the
naive version gives a plausible wrong percentage -- store-wide totals hide
stock the channel can't ship, untracked items can't sell out, and published
drafts aren't visible to anyone.
"""
from __future__ import annotations

import json
import logging

import pytest

from shopifylib.errors import TaskError
from shopifylib.task import TaskContext
from tasks import channel_stock as cs
from tests.conftest import gql
from tests.test_list_locations import loc
from tests.test_new_item import publication

HOME = loc(1, "Home", online=True)
MARKET = loc(2, "Market A")
CONSIGN = loc(3, "Consignment")
DISABLED = loc(4, "Old Venue", active=False)

ONLINE = publication(10, "Online Store")
POS = publication(11, "Point of Sale")


def make_ctx(client, *, json_output=False) -> TaskContext:
    return TaskContext(client=client, shop=client.shop, dry_run=False,
                       log=logging.getLogger("test"), json_output=json_output)


def variant(n, *, tracked=True, policy="DENY"):
    return {"id": f"gid://shopify/ProductVariant/{n}", "displayName": f"V{n}",
            "inventoryPolicy": policy,
            "inventoryItem": {"id": f"gid://shopify/InventoryItem/{n}", "tracked": tracked}}


def product(n, title, *variants, status="ACTIVE", more=False):
    return {"id": f"gid://shopify/Product/{n}", "title": title, "status": status,
            "variants": {"nodes": list(variants), "pageInfo": {"hasNextPage": more}}}


def item(n):
    return f"gid://shopify/InventoryItem/{n}"


def report(nodes, stock, counted=("Home",)):
    # build_report reads nothing from the store; it only needs somewhere to warn.
    ctx = type("Ctx", (), {"log": logging.getLogger("test")})()
    return cs.build_report(ctx, "Online Store", nodes, stock, counted=list(counted))


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

def test_in_stock_and_sold_out():
    r = report([product(1, "A", variant(1)), product(2, "B", variant(2))],
               {item(1): {"Home": 3}, item(2): {"Home": 0}})
    assert [p.title for p in r.sold_out] == ["B"]
    assert len(r.counted) == 2


def test_never_activated_at_home_is_sold_out_there():
    """No level at all is still nothing to ship."""
    r = report([product(1, "A", variant(1))], {})
    assert len(r.sold_out) == 1


def test_negative_available_is_sold_out():
    r = report([product(1, "A", variant(1))], {item(1): {"Home": -1}})
    assert len(r.sold_out) == 1


def test_stock_only_elsewhere_is_sold_out_and_says_where():
    """The case that made store-wide totals the wrong measure: 2 on prod."""
    r = report([product(1, "A", variant(1))],
               {item(1): {"Home": 0, "Consignment": 1, "Market A": 2}})
    [p] = r.sold_out
    assert p.elsewhere == {"Consignment": 1, "Market A": 2}


def test_untracked_and_oversellable_never_sell_out():
    r = report([product(1, "Untracked", variant(1, tracked=False)),
                product(2, "Oversell", variant(2, policy="CONTINUE"))], {})
    assert r.sold_out == [] and r.counted == []
    assert r.untrackable == 2


def test_partly_sold_out_counts_as_in_stock():
    r = report([product(1, "Hoops", variant(1), variant(2))],
               {item(1): {"Home": 1}, item(2): {"Home": 0}})
    assert r.sold_out == []
    [p] = r.partly
    assert (p.sold_out, p.variants) == (1, 2)
    assert r.variant_totals == (1, 2)


def test_untracked_sibling_keeps_product_buyable():
    r = report([product(1, "Mixed", variant(1), variant(2, tracked=False))],
               {item(1): {"Home": 0}})
    assert r.sold_out == [] and len(r.partly) == 1


def test_drafts_and_archived_excluded():
    r = report([product(1, "Live", variant(1)),
                product(2, "Draft", variant(2), status="DRAFT"),
                product(3, "Gone", variant(3), status="ARCHIVED")], {})
    assert [p.title for p in r.counted] == ["Live"]
    assert r.inactive == 2


def test_multiple_counted_locations_sum():
    r = report([product(1, "A", variant(1))],
               {item(1): {"Home": 0, "Warehouse": 1}}, counted=("Home", "Warehouse"))
    assert r.sold_out == []


def test_more_variants_than_read_warns(caplog):
    with caplog.at_level(logging.WARNING):
        report([product(1, "Huge", variant(1), more=True)], {item(1): {"Home": 1}})
    assert "more than 100 variants" in caplog.text


# ---------------------------------------------------------------------------
# Which locations count
# ---------------------------------------------------------------------------

def test_default_is_active_online_fulfilling_locations():
    other_online = loc(5, "Warehouse", online=True)
    offline_online = loc(6, "Shut", online=True, active=False)
    got = cs._counted_locations([HOME, MARKET, other_online, offline_online], None,
                                "Online Store")
    assert [l["name"] for l in got] == ["Home", "Warehouse"]


def test_point_of_sale_requires_at():
    with pytest.raises(TaskError, match="--at"):
        cs._counted_locations([HOME, MARKET], None, "Point of Sale")


def test_at_overrides():
    got = cs._counted_locations([HOME, MARKET], ["market", "Market A"], "Point of Sale")
    assert [l["name"] for l in got] == ["Market A"]


def test_no_shipping_location():
    with pytest.raises(TaskError, match="fulfils online orders"):
        cs._counted_locations([MARKET], None, "Online Store")


# ---------------------------------------------------------------------------
# The whole run
# ---------------------------------------------------------------------------

def levels_at(*rows):
    return gql({"location": {"inventoryLevels": {
        "nodes": [{"item": {"id": item(n)},
                   "quantities": [{"name": "available", "quantity": q}]} for n, q in rows],
        "pageInfo": {"hasNextPage": False, "endCursor": None}}}})


def scripted():
    return [
        gql({"publications": {"nodes": [ONLINE, POS]}}),
        gql({"locations": {"nodes": [HOME, MARKET, CONSIGN, DISABLED]}}),
        levels_at((1, 2), (2, 0)),            # Home
        levels_at((2, 3)),                    # Market A
        levels_at(),                          # Consignment
        gql({"publication": {"includedProducts": {
            "nodes": [product(1, "Opal Wings", variant(1)),
                      product(2, "Sun Hoops", variant(2)),
                      product(3, "Hidden", variant(3), status="DRAFT")],
            "pageInfo": {"hasNextPage": False, "endCursor": None}}}}),
    ]


def test_run_prints_percentage_and_list(make_client, capsys):
    client = make_client(scripted())
    cs.run(make_ctx(client), type("A", (), {"channel": "online store", "at": None})())
    out = capsys.readouterr().out
    assert "Online Store, judged at Home:" in out
    assert "1 of 2 products sold out (50.0%)" in out
    assert "Sun Hoops" in out and "3 at Market A" in out
    assert "Opal Wings" not in out                 # in stock: not listed
    assert "not counted: 1 draft/archived" in out
    # The disabled venue was never read: it can hold no records.
    assert len(client.session.requests) == 6


def test_run_json(make_client, capsys):
    client = make_client(scripted())
    cs.run(make_ctx(client, json_output=True),
           type("A", (), {"channel": "Online Store", "at": None})())
    data = json.loads(capsys.readouterr().out)
    assert data["products"] == {"counted": 2, "sold_out": 1, "partly_sold_out": 0,
                                "percent_sold_out": 50.0}
    assert data["sold_out"][0]["elsewhere"] == {"Market A": 3}


def test_unknown_channel(make_client):
    client = make_client([gql({"publications": {"nodes": [ONLINE]}})])
    with pytest.raises(TaskError, match="--channel: no sales channel matches 'Etsy'"):
        cs.run(make_ctx(client), type("A", (), {"channel": "Etsy", "at": None})())


def test_empty_report_has_no_percentage():
    r = cs.Report(channel="X", locations=["Home"], products=[], inactive=0)
    assert cs.to_json(r)["products"]["percent_sold_out"] is None
