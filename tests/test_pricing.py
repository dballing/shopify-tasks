#!/usr/bin/env python3
"""shopifylib.pricing: the on-sale vocabulary, money handling, read and write helpers."""
from __future__ import annotations

import logging
from decimal import Decimal

import pytest

from shopifylib import pricing
from shopifylib.errors import TaskError
from shopifylib.task import TaskContext
from tests.conftest import gql

D = Decimal


def make_ctx(client, *, dry_run=False, json_output=False) -> TaskContext:
    return TaskContext(client=client, shop=client.shop, dry_run=dry_run,
                       log=logging.getLogger("test"), json_output=json_output)


def variant(n=1, *, price="20.00", compare_at=None, name="Bead"):
    return {"id": f"gid://shopify/ProductVariant/{n}",
            "displayName": f"{name} - Default Title" if n == 1 else f"{name} - V{n}",
            "price": price, "compareAtPrice": compare_at}


def product_node(*variants, title="Bead", pid=1, status="ACTIVE", more=False):
    return {"id": f"gid://shopify/Product/{pid}", "title": title, "status": status,
            "variants": {"nodes": list(variants) or [variant()],
                         "pageInfo": {"hasNextPage": more}}}


def products_response(*nodes):
    return gql({"nodes": list(nodes)})


def canon_written(*, deleted=False):
    """The reads and writes record_canon makes after a committed price change:
    the shop currency, one metafieldsSet, and a delete when a sale ended."""
    responses = [gql({"shop": {"currencyCode": "USD"}}),
                 gql({"metafieldsSet": {"metafields": [], "userErrors": []}})]
    if deleted:
        responses.append(gql({"metafieldsDelete": {"deletedMetafields": [],
                                                   "userErrors": []}}))
    return responses


def updated(*variants):
    """A productVariantsBulkUpdate response echoing the stored variants."""
    return gql({"productVariantsBulkUpdate": {
        "productVariants": list(variants), "userErrors": []}})


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("price,compare_at,expected", [
    (D("15"), D("20"), pricing.ON_SALE),
    (D("20"), None, pricing.REGULAR),
    (D("20"), D("0"), pricing.REGULAR),        # zero means unset
    (D("20"), D("20"), pricing.STALE),         # equal: Shopify shows no sale
    (D("20"), D("15"), pricing.STALE),
])
def test_state(price, compare_at, expected):
    assert pricing.state(price, compare_at) == expected


def test_variant_state_reads_api_strings():
    assert pricing.variant_state(variant(price="9.99", compare_at="12.00")) == pricing.ON_SALE


# ---------------------------------------------------------------------------
# Money
# ---------------------------------------------------------------------------

def test_money_round_trips_without_float():
    assert pricing.parse_money("0.10") + pricing.parse_money("0.20") == D("0.30")
    assert pricing.format_money(D("12.5")) == "12.50"
    assert pricing.parse_money(None) is None
    assert pricing.format_money(None) == ""


@pytest.mark.parametrize("text", ["0", "-1", "12.345", "abc", "", "nan", "inf"])
def test_bad_price_args_are_refused(text):
    with pytest.raises(TaskError):
        pricing.parse_price_arg(text)


def test_good_price_arg_is_normalised():
    assert pricing.parse_price_arg(" 15 ") == D("15.00")
    assert str(pricing.parse_price_arg("9.9")) == "9.90"


def test_parse_ids_dedupe_and_coerce():
    assert pricing.parse_ids("1, gid://shopify/Product/1,2", "Product", "--pids") == [
        "gid://shopify/Product/1", "gid://shopify/Product/2"]
    with pytest.raises(TaskError, match="--pids was empty"):
        pricing.parse_ids(" , ", "Product", "--pids")


def test_parse_ids_refuses_a_product_gid_as_a_variant():
    with pytest.raises(Exception, match="Expected a ProductVariant id"):
        pricing.parse_ids("gid://shopify/Product/1", "ProductVariant", "--vids")


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def test_load_products_refuses_an_unknown_id(make_client):
    ctx = make_ctx(make_client([products_response(None)]))
    with pytest.raises(TaskError, match="No such product: 7"):
        pricing.load_products(ctx, ["gid://shopify/Product/7"])


def test_load_products_refuses_a_partial_read(make_client):
    """Repricing the first 100 variants and leaving the rest at full price is
    worse than not running."""
    ctx = make_ctx(make_client([products_response(product_node(more=True))]))
    with pytest.raises(TaskError, match="more than 100 variants"):
        pricing.load_products(ctx, ["gid://shopify/Product/1"])


def variant_node(n, *, pid=1, title="Bead", price="15.00", compare_at="20.00",
                 status="ACTIVE"):
    """A ProductVariant from VARIANTS_BY_ID_QUERY: a variant carrying its product."""
    return {**variant(n, price=price, compare_at=compare_at, name=title),
            "product": {"id": f"gid://shopify/Product/{pid}", "title": title,
                        "status": status}}


def variants_response(*nodes):
    return gql({"nodes": list(nodes)})


def test_load_variants_groups_by_product_keeping_only_those_named(make_client):
    """One product per write, and only the named variants in it -- naming one
    size must not drag its siblings along."""
    ctx = make_ctx(make_client([variants_response(
        variant_node(1, pid=1), variant_node(3, pid=2, title="Other"),
        variant_node(2, pid=1))]))
    products = pricing.load_variants(ctx, [f"gid://shopify/ProductVariant/{n}"
                                           for n in (1, 3, 2)])
    assert [p["id"] for p in products] == ["gid://shopify/Product/1",
                                           "gid://shopify/Product/2"]
    assert [v["id"][-1] for v in products[0]["variants"]["nodes"]] == ["1", "2"]
    assert "product" in products[0]["variants"]["nodes"][0]  # harmless extra


def test_load_variants_refuses_an_unknown_id(make_client):
    """Also what a product number passed to --vids looks like: it builds a
    variant GID that resolves to nothing, not to the wrong record."""
    ctx = make_ctx(make_client([variants_response(None)]))
    with pytest.raises(TaskError, match="No such variant: 9"):
        pricing.load_variants(ctx, ["gid://shopify/ProductVariant/9"])


def test_load_variants_query_has_no_connection():
    assert "first:" not in pricing.VARIANTS_BY_ID_QUERY


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def test_apply_checks_what_was_stored(make_client):
    """A clean response that stored a different price is an error, not a success."""
    client = make_client([updated({"id": variant()["id"], "price": "19.00",
                                   "compareAtPrice": "20.00"})], writes_enabled=True)
    with pytest.raises(TaskError, match="price for variant 1 is 19.00"):
        pricing.apply(make_ctx(client), product_node(),
                      [{"id": variant()["id"], "price": "15.00",
                        "compareAtPrice": "20.00"}], describe="x")


def test_apply_accepts_a_cleared_compare_at(make_client):
    client = make_client([updated({"id": variant()["id"], "price": "20.00",
                                   "compareAtPrice": None})], writes_enabled=True)
    pricing.apply(make_ctx(client), product_node(),
                  [{"id": variant()["id"], "price": "20.00", "compareAtPrice": None}],
                  describe="x")


def test_apply_ignores_fields_it_did_not_send(make_client):
    """Deep discount omits compareAtPrice, so its value must not be compared."""
    client = make_client([updated({"id": variant()["id"], "price": "12.00",
                                   "compareAtPrice": "20.00"})], writes_enabled=True)
    pricing.apply(make_ctx(client), product_node(),
                  [{"id": variant()["id"], "price": "12.00"}], describe="x")


def test_apply_sends_nothing_on_a_dry_run(make_client):
    client = make_client([])
    pricing.apply(make_ctx(client, dry_run=True), product_node(),
                  [{"id": variant()["id"], "price": "12.00"}], describe="x")
    assert client.session.requests == []


# ---------------------------------------------------------------------------
# Canonical prices
# ---------------------------------------------------------------------------

def money(amount):
    return {"value": f'{{"amount": "{amount}", "currency_code": "USD"}}'}


def with_canon(v, *, retail=None, sale=None, consignment=None):
    """A variant carrying the CANON_FIELDS aliases, as the API returns them."""
    return {**v, "retailPrice": money(retail) if retail else None,
            "salePrice": money(sale) if sale else None,
            "consignmentPrice": money(consignment) if consignment else None}


def test_canon_reads_all_three_and_treats_missing_as_none():
    c = pricing.canon(with_canon(variant(), retail="20.00", consignment="28.00"))
    assert c == pricing.Canon(D("20.00"), None, D("28.00"))
    assert pricing.canon(variant()) == pricing.Canon(None, None, None)


def test_live_from_canon():
    """The table: sale over retail while marked down, retail alone otherwise."""
    assert pricing.live_from_canon(pricing.Canon(D("20"), D("15"), None)) == (D("15"), D("20"))
    assert pricing.live_from_canon(pricing.Canon(D("20"), None, D("28"))) == (D("20"), None)


@pytest.mark.parametrize("price,compare_at,expected", [
    (D("15"), D("20"), (D("20"), D("15"))),     # on sale
    (D("20"), None, (D("20"), None)),           # regular
    (D("20"), D("18"), (D("20"), None)),        # stale compare-at: not a sale
    (D("20"), D("0"), (D("20"), None)),
])
def test_canon_from_live(price, compare_at, expected):
    assert pricing.canon_from_live(price, compare_at) == expected


def test_canon_from_live_inverts_live_from_canon():
    for c in (pricing.Canon(D("20"), D("15"), None), pricing.Canon(D("20"), None, None)):
        retail, sale = pricing.canon_from_live(*pricing.live_from_canon(c))
        assert (retail, sale) == (c.retail, c.sale)


def test_no_drift_when_live_matches():
    assert pricing.drift(with_canon(variant(price="20.00"), retail="20.00")) is None
    assert pricing.drift(with_canon(variant(price="15.00", compare_at="20.00"),
                                    retail="20.00", sale="15.00")) is None


def test_zero_compare_at_is_no_compare_at():
    assert pricing.drift(with_canon(variant(price="20.00", compare_at="0.00"),
                                    retail="20.00")) is None


@pytest.mark.parametrize("v,canon_kw,fragment", [
    (variant(price="18.00"), {"retail": "20.00"}, "shows 18.00, metafields say 20.00"),
    (variant(price="28.00"), {"retail": "20.00", "consignment": "28.00"},
     "shows 28.00"),                                         # a bump never restored
    (variant(price="15.00", compare_at="20.00"), {"retail": "20.00"},
     "shows 15.00 (compare-at 20.00), metafields say 20.00"),  # sale not recorded
    (variant(price="20.00"), {}, pricing.NO_RETAIL),
])
def test_drift_is_described(v, canon_kw, fragment):
    assert fragment in pricing.drift(with_canon(v, **canon_kw))


def test_written_by_keeps_an_omitted_compare_at():
    """--deep-discount omits compareAtPrice; the variant keeps its own."""
    node = product_node(variant(price="15.00", compare_at="20.00"))
    [(v, price, compare)] = pricing.written_by(node, [{"id": variant()["id"],
                                                       "price": "12.00"}])
    assert (price, compare) == (D("12.00"), D("20.00"))
    [(_, _, cleared)] = pricing.written_by(node, [{"id": variant()["id"],
                                                   "price": "20.00",
                                                   "compareAtPrice": None}])
    assert cleared is None


def test_record_canon_writes_retail_and_sale(make_client):
    client = make_client(canon_written(), writes_enabled=True)
    pricing.record_canon(make_ctx(client), [(variant(), D("15.00"), D("20.00"))])
    entries = client.session.variables[1]["metafields"]
    assert {e["key"]: e["value"] for e in entries} == {
        "retail_price": '{"amount": "20.00", "currency_code": "USD"}',
        "sale_price": '{"amount": "15.00", "currency_code": "USD"}'}
    assert all(e["type"] == "money" and e["ownerId"] == variant()["id"] for e in entries)


def test_record_canon_clears_a_recorded_sale_that_ended(make_client):
    client = make_client(canon_written(deleted=True), writes_enabled=True)
    v = with_canon(variant(), retail="20.00", sale="15.00")
    pricing.record_canon(make_ctx(client), [(v, D("20.00"), None)])
    assert [e["key"] for e in client.session.variables[1]["metafields"]] == ["retail_price"]
    assert client.session.variables[2]["metafields"] == [
        {"ownerId": variant()["id"], "namespace": "custom", "key": "sale_price"}]


def test_record_canon_deletes_nothing_that_was_never_set(make_client):
    client = make_client(canon_written(), writes_enabled=True)
    pricing.record_canon(make_ctx(client), [(variant(), D("20.00"), None)])
    assert len(client.session.requests) == 2


def test_record_canon_in_a_dry_run_reads_and_writes_nothing(make_client):
    client = make_client([])
    ctx = make_ctx(client, dry_run=True)
    pricing.record_canon(ctx, [(variant(), D("15.00"), D("20.00"))])
    assert client.session.requests == [] and ctx.writes_skipped == 1


def test_group_by_product_keeps_order_and_parents():
    nodes = [{"id": "v1", "product": {"id": "p1", "title": "A", "status": "ACTIVE"}},
             {"id": "v2", "product": {"id": "p2", "title": "B", "status": "ACTIVE"}},
             {"id": "v3", "product": {"id": "p1", "title": "A", "status": "ACTIVE"}}]
    grouped = pricing.group_by_product(nodes)
    assert [(p["id"], [v["id"] for v in p["variants"]["nodes"]]) for p in grouped] == [
        ("p1", ["v1", "v3"]), ("p2", ["v2"])]
