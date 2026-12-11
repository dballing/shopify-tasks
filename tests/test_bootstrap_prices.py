#!/usr/bin/env python3
"""bootstrap-prices: seeding the price metafields from what Shopify shows."""
from __future__ import annotations

from decimal import Decimal

from tasks import bootstrap_prices as bp
from tests.conftest import gql
from tests.test_pricing import make_ctx, variant, with_canon

D = Decimal


def node(v, title="Bead"):
    return {**v, "product": {"id": "gid://shopify/Product/1", "title": title,
                             "status": "ACTIVE"}}


def test_regular_price_becomes_retail():
    [seed], skipped = bp.plan([node(variant(price="20.00"))])
    assert (seed["retail"], seed["sale"], seed["stale"]) == (D("20.00"), None, False)
    assert skipped == 0


def test_on_sale_splits_into_retail_and_sale():
    [seed], _ = bp.plan([node(variant(price="15.00", compare_at="20.00"))])
    assert (seed["retail"], seed["sale"]) == (D("20.00"), D("15.00"))


def test_stale_compare_at_is_regular_and_flagged():
    [seed], _ = bp.plan([node(variant(price="20.00", compare_at="18.00"))])
    assert (seed["retail"], seed["sale"], seed["stale"]) == (D("20.00"), None, True)


def test_variants_with_a_retail_price_are_left_alone():
    """A re-run must never overwrite a value edited since."""
    seeds, skipped = bp.plan([node(with_canon(variant(price="18.00"), retail="20.00")),
                              node(variant(2, price="9.00"))])
    assert [s["variant"]["id"] for s in seeds] == [variant(2)["id"]] and skipped == 1


def test_consignment_price_is_never_seeded():
    [seed], _ = bp.plan([node(variant(price="15.00", compare_at="20.00"))])
    assert [e["key"] for e in bp.entries(seed, "USD")] == ["retail_price", "sale_price"]


def all_variants(*nodes):
    return gql({"productVariants": {"nodes": list(nodes),
                                    "pageInfo": {"hasNextPage": False, "endCursor": None}}})


def run(make_client, responses, *, dry_run=False, limit=None):
    client = make_client(responses, writes_enabled=not dry_run)
    ctx = make_ctx(client, dry_run=dry_run)
    bp.run(ctx, type("A", (), {"limit": limit})())
    return client, ctx


def test_dry_run_reads_only(make_client, capsys):
    client, ctx = run(make_client, [
        gql({"metafieldDefinitions": {"nodes": []}}),
        all_variants(node(variant(price="15.00", compare_at="20.00"))),
        gql({"shop": {"currencyCode": "USD"}}),
    ], dry_run=True)
    assert ctx.writes_performed == 0
    assert ctx.writes_skipped == 4          # three definitions + one value batch
    assert "20.00" in capsys.readouterr().out


def test_commit_defines_what_is_missing_then_seeds(make_client):
    defined = gql({"metafieldDefinitionCreate": {"createdDefinition": {"id": "d"},
                                                 "userErrors": []}})
    client, ctx = run(make_client, [
        gql({"metafieldDefinitions": {"nodes": [
            {"id": "d1", "key": "retail_price", "type": {"name": "money"}}]}}),
        defined, defined,
        all_variants(node(variant(price="20.00"))),
        gql({"shop": {"currencyCode": "USD"}}),
        gql({"metafieldsSet": {"metafields": [], "userErrors": []}}),
    ])
    created = [r["payload"]["variables"]["definition"]["key"]
               for r in client.session.requests
               if "metafieldDefinitionCreate" in r["payload"]["query"]]
    assert created == ["sale_price", "consignment_price"]
    [entry] = client.session.variables[-1]["metafields"]
    assert entry["key"] == "retail_price" and entry["ownerId"] == variant()["id"]


def test_nothing_to_seed_writes_no_values(make_client):
    client, ctx = run(make_client, [
        gql({"metafieldDefinitions": {"nodes": [
            {"id": f"d{i}", "key": k, "type": {"name": "money"}}
            for i, k in enumerate(("retail_price", "sale_price", "consignment_price"))]}}),
        all_variants(node(with_canon(variant(), retail="20.00"))),
    ])
    assert ctx.writes_performed == 0 and len(client.session.requests) == 2
