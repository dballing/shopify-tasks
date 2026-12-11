#!/usr/bin/env python3
"""set-price: edit the price metafields, then derive price/compare-at from them."""
from __future__ import annotations

from decimal import Decimal

import pytest

from shopifylib import pricing
from shopifylib.errors import TaskError
from tasks import set_price as sp
from tests.conftest import gql
from tests.test_pricing import (make_ctx, product_node, products_response, updated,
                                variant, with_canon)

D = Decimal
C = pricing.Canon


def args(name=None, *, pid="1", vid=None, variant=None, retail=None, sale=None,
         no_sale=False, consignment=None, no_consignment=False):
    return type("A", (), dict(name=name, pid=None if (name or vid) else pid, vid=vid,
                              variant=variant, retail=retail, sale=sale,
                              no_sale=no_sale, consignment=consignment,
                              no_consignment=no_consignment))()


def priced(n=1, *, price="20.00", compare_at=None, **canon):
    v = with_canon(variant(n, price=price, compare_at=compare_at), **canon)
    v["title"] = "Default Title" if n == 1 else f"V{n}"
    return v


CURRENCY = gql({"shop": {"currencyCode": "USD"}})
SET_OK = gql({"metafieldsSet": {"metafields": [], "userErrors": []}})
DELETE_OK = gql({"metafieldsDelete": {"deletedMetafields": [], "userErrors": []}})


def run(make_client, node, a, writes=(), *, dry_run=False):
    client = make_client([products_response(node), CURRENCY, *writes],
                         writes_enabled=not dry_run)
    ctx = make_ctx(client, dry_run=dry_run)
    sp.run(ctx, a)
    return client, ctx


def sent(client, field) -> list[dict]:
    return [r["payload"]["variables"] for r in client.session.requests
            if field + "(" in r["payload"]["query"]]


def money(amount):
    return f'{{"amount": "{amount}", "currency_code": "USD"}}'


# ---------------------------------------------------------------------------
# Offline: edits and checks
# ---------------------------------------------------------------------------

def test_edits_distinguish_unchanged_from_clear():
    edits = sp.parse_edits(args(retail="68", no_sale=True))
    assert edits["retail"] == D("68.00") and edits["sale"] is None
    assert edits["consignment"] is sp.UNCHANGED


def test_nothing_to_set_is_refused():
    with pytest.raises(TaskError, match="Nothing to set"):
        sp.parse_edits(args())


def test_bad_amount_names_the_flag():
    with pytest.raises(TaskError, match="--consignment '12.345'"):
        sp.parse_edits(args(consignment="12.345"))


def test_apply_edits_keeps_what_was_not_given():
    old = C(D("20"), D("15"), D("28"))
    new = sp.apply_edits(old, sp.parse_edits(args(retail="22")))
    assert new == C(D("22.00"), D("15"), D("28"))


def test_sale_must_be_below_retail():
    with pytest.raises(TaskError, match="not below the retail price 20.00"):
        sp.check(C(D("20"), D("20"), None), "Bead")


def test_retail_is_required():
    with pytest.raises(TaskError, match="no retail_price; give --retail"):
        sp.check(C(None, D("15"), None), "Bead")


def test_metafield_writes_only_what_changed():
    sets, deletes = sp.metafield_writes("v", C(D("20"), D("15"), D("28")),
                                        C(D("20"), None, D("30")), "USD")
    assert [(e["key"], e["value"]) for e in sets] == [("consignment_price", money("30.00"))]
    assert deletes == [{"ownerId": "v", "namespace": "custom", "key": "sale_price"}]


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------

def test_new_retail_moves_the_price(make_client):
    node = product_node(priced(retail="20.00"))
    client, _ = run(make_client, node, args(retail="22"), [
        SET_OK, updated({"id": variant()["id"], "price": "22.00", "compareAtPrice": None})])
    [s] = sent(client, "metafieldsSet")
    assert [(e["key"], e["value"]) for e in s["metafields"]] == [("retail_price", money("22.00"))]
    [u] = sent(client, "productVariantsBulkUpdate")
    assert u["variants"] == [{"id": variant()["id"], "price": "22.00", "compareAtPrice": None}]


def test_metafields_are_written_before_the_price(make_client):
    """If the price write fails, the record is right and restore finishes it."""
    node = product_node(priced(retail="20.00"))
    client, _ = run(make_client, node, args(retail="22"), [
        SET_OK, updated({"id": variant()["id"], "price": "22.00", "compareAtPrice": None})])
    queries = [r["payload"]["query"] for r in client.session.requests]
    assert queries.index(next(q for q in queries if "metafieldsSet(" in q)) < \
        queries.index(next(q for q in queries if "productVariantsBulkUpdate(" in q))


def test_sale_marks_it_down_over_retail(make_client):
    node = product_node(priced(retail="20.00"))
    client, _ = run(make_client, node, args(sale="15"), [
        SET_OK, updated({"id": variant()["id"], "price": "15.00", "compareAtPrice": "20.00"})])
    [u] = sent(client, "productVariantsBulkUpdate")
    assert u["variants"][0] == {"id": variant()["id"], "price": "15.00",
                                "compareAtPrice": "20.00"}


def test_no_sale_ends_it(make_client):
    node = product_node(priced(price="15.00", compare_at="20.00", retail="20.00",
                               sale="15.00"))
    client, _ = run(make_client, node, args(no_sale=True), [
        DELETE_OK, updated({"id": variant()["id"], "price": "20.00", "compareAtPrice": None})])
    assert sent(client, "metafieldsSet") == []
    assert sent(client, "metafieldsDelete")[0]["metafields"][0]["key"] == "sale_price"
    assert sent(client, "productVariantsBulkUpdate")[0]["variants"][0]["price"] == "20.00"


def test_consignment_change_never_touches_the_price(make_client):
    """Only consignment-price bump shows the consignment price."""
    node = product_node(priced(retail="20.00", consignment="28.00"))
    client, _ = run(make_client, node, args(consignment="30"), [SET_OK])
    assert sent(client, "productVariantsBulkUpdate") == []


def test_a_bumped_variant_is_reconciled_back_with_a_warning(make_client, caplog):
    node = product_node(priced(price="28.00", retail="20.00", consignment="28.00"))
    client, _ = run(make_client, node, args(consignment="30"), [
        SET_OK, updated({"id": variant()["id"], "price": "20.00", "compareAtPrice": None})])
    assert sent(client, "productVariantsBulkUpdate")[0]["variants"][0]["price"] == "20.00"
    assert "was showing 28.00, not what its metafields said" in caplog.text


def test_first_retail_price_on_an_unseeded_variant(make_client):
    node = product_node(priced(price="20.00"))
    client, _ = run(make_client, node, args(retail="20"), [SET_OK])
    assert sent(client, "productVariantsBulkUpdate") == []     # already showing 20


def test_unchanged_writes_nothing(make_client):
    node = product_node(priced(retail="20.00"))
    client, ctx = run(make_client, node, args(retail="20"))
    assert ctx.writes_performed == 0


def test_refusals_happen_before_any_write(make_client):
    node = product_node(priced(retail="20.00"))
    client = make_client([products_response(node)], writes_enabled=True)
    with pytest.raises(TaskError, match="not below the retail price"):
        sp.run(make_ctx(client), args(sale="25"))
    assert len(client.session.requests) == 1


def test_multi_variant_product_needs_a_variant(make_client):
    node = product_node(priced(1, retail="66.00"), priced(2, retail="76.00"))
    client = make_client([products_response(node)])
    with pytest.raises(TaskError, match="pick one with --variant or --vid"):
        sp.run(make_ctx(client), args(retail="70"))


def test_variant_by_option_value(make_client):
    node = product_node(priced(1, retail="66.00"), priced(2, price="76.00", retail="76.00"))
    client, _ = run(make_client, node, args(variant="v2", retail="78"), [
        SET_OK, updated({"id": variant(2)["id"], "price": "78.00", "compareAtPrice": None})])
    assert sent(client, "metafieldsSet")[0]["metafields"][0]["ownerId"] == variant(2)["id"]


@pytest.mark.parametrize("a,fragment", [
    (args("Bead", pid="1", vid="2", retail="1"), "NAME or --pid, not both"),
    (args(vid="2", variant="x", retail="1"), "--vid already names one"),
])
def test_argument_checks(make_client, a, fragment):
    a.pid = "1" if "not both" in fragment else None
    with pytest.raises(TaskError, match=fragment):
        sp.run(make_ctx(make_client([])), a)


def test_dry_run_writes_nothing(make_client, capsys):
    node = product_node(priced(retail="20.00"))
    client, ctx = run(make_client, node, args(retail="22", consignment="30"), dry_run=True)
    assert ctx.writes_performed == 0 and ctx.writes_skipped == 2   # metafields + price
    out = capsys.readouterr().out
    assert "retail_price" in out and "22.00" in out


def test_name_plus_vid_is_accepted_when_they_agree(make_client):
    node = product_node(priced(2, price="76.00", retail="76.00"))
    variant_read = gql({"nodes": [{**node["variants"]["nodes"][0],
                                   "product": {k: node[k] for k in ("id", "title", "status")}}]})
    client = make_client([
        variant_read,
        gql({"products": {"nodes": [{"id": node["id"], "title": "Bead", "status": "ACTIVE"}]}}),
        CURRENCY, SET_OK,
        updated({"id": variant(2)["id"], "price": "78.00", "compareAtPrice": None}),
    ], writes_enabled=True)
    sp.run(make_ctx(client), args("Bead", vid="2", retail="78"))
    assert sent(client, "metafieldsSet")[0]["metafields"][0]["ownerId"] == variant(2)["id"]
