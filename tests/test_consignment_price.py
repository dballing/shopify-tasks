#!/usr/bin/env python3
"""consignment-price: bump to the consignment price, restore from the metafields."""
from __future__ import annotations

import pytest

from shopifylib.errors import TaskError
from tasks import consignment_price as cpr
from tests.conftest import gql
from tests.test_pricing import (make_ctx, product_node, products_response, updated,
                                variant, with_canon)


def args(mode, *names, pids=None, vids=None, all_=False):
    return type("A", (), dict(mode=mode, names=list(names), pids=pids, vids=vids,
                              all=all_))()


def priced(n=1, *, price="20.00", compare_at=None, **canon):
    return with_canon(variant(n, price=price, compare_at=compare_at), **canon)


def writes(client) -> list[dict]:
    return [v for r in client.session.requests
            if "productVariantsBulkUpdate" in r["payload"]["query"]
            for v in r["payload"]["variables"]["variants"]]


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------

def test_bump_sets_consignment_and_clears_compare_at():
    """A leftover compare-at would show the consignment shop a 'sale'."""
    node = product_node(priced(price="15.00", compare_at="20.00", retail="20.00",
                               sale="15.00", consignment="28.00"))
    [change], _, problems, _ = cpr.plan(node, cpr.BUMP)
    assert change == {"id": variant()["id"], "price": "28.00", "compareAtPrice": None}
    assert problems == []


@pytest.mark.parametrize("canon,expected", [
    ({"retail": "20.00", "consignment": "28.00"},
     {"price": "20.00", "compareAtPrice": None}),
    ({"retail": "20.00", "sale": "15.00", "consignment": "28.00"},
     {"price": "15.00", "compareAtPrice": "20.00"}),
])
def test_restore_follows_the_table(canon, expected):
    node = product_node(priced(price="28.00", **canon))
    [change], *_ = cpr.plan(node, cpr.RESTORE)
    assert change == {"id": variant()["id"], **expected}


def test_bump_then_restore_round_trips_a_sale():
    canon = {"retail": "20.00", "sale": "15.00", "consignment": "28.00"}
    [bumped], *_ = cpr.plan(product_node(priced(price="15.00", compare_at="20.00",
                                                **canon)), cpr.BUMP)
    [restored], *_ = cpr.plan(product_node(priced(price=bumped["price"], **canon)),
                              cpr.RESTORE)
    assert (restored["price"], restored["compareAtPrice"]) == ("15.00", "20.00")


def test_variants_already_at_the_target_are_skipped():
    node = product_node(priced(price="28.00", retail="20.00", consignment="28.00"))
    changes, rows, problems, _ = cpr.plan(node, cpr.BUMP)
    assert changes == [] and rows == [] and problems == []


@pytest.mark.parametrize("mode,canon,fragment", [
    (cpr.BUMP, {"retail": "20.00"}, "no consignment_price"),
    (cpr.BUMP, {"consignment": "28.00"}, "no retail_price"),
    (cpr.RESTORE, {}, "no retail_price"),
])
def test_missing_metafields_are_problems(mode, canon, fragment):
    _, _, problems, _ = cpr.plan(product_node(priced(**canon)), mode)
    assert fragment in problems[0]


def test_bump_notes_drift_but_still_bumps():
    """The metafields are the record, so drift warns rather than blocks."""
    node = product_node(priced(price="18.00", retail="20.00", consignment="28.00"))
    [change], _, problems, notes = cpr.plan(node, cpr.BUMP)
    assert change["price"] == "28.00" and problems == []
    assert "shows 18.00, metafields say 20.00" in notes[0]


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("a,fragment", [
    (args(cpr.BUMP), "Name the items"),
    (args(cpr.BUMP, all_=True), "only for restore"),
    (args(cpr.RESTORE, "Bead", all_=True), "not both"),
])
def test_argument_checks(make_client, a, fragment):
    with pytest.raises(TaskError, match=fragment):
        cpr.run(make_ctx(make_client([])), a)


def test_one_item_without_a_consignment_price_writes_nothing(make_client):
    good = product_node(priced(retail="20.00", consignment="28.00"))
    bad = product_node(priced(2, retail="9.00"), title="Other", pid=2)
    client = make_client([products_response(good, bad)], writes_enabled=True)
    with pytest.raises(TaskError, match="Other: no variant has a consignment_price"):
        cpr.run(make_ctx(client), args(cpr.BUMP, pids="1,2"))
    assert writes(client) == []


def test_bump_by_name(make_client, capsys):
    node = product_node(priced(retail="20.00", consignment="28.00"))
    client = make_client([
        gql({"products": {"nodes": [{"id": node["id"], "title": "Bead",
                                     "status": "ACTIVE"}]}}),
        products_response(node),
        updated({"id": variant()["id"], "price": "28.00", "compareAtPrice": None}),
    ], writes_enabled=True)
    cpr.run(make_ctx(client), args(cpr.BUMP, "bead"))
    assert writes(client) == [{"id": variant()["id"], "price": "28.00",
                               "compareAtPrice": None}]
    assert "with 'restore'" in capsys.readouterr().out


def test_a_variant_named_twice_is_written_once(make_client):
    node = product_node(priced(retail="20.00", consignment="28.00"))
    client = make_client([
        products_response(node),
        gql({"nodes": [{**priced(retail="20.00", consignment="28.00"),
                        "product": {k: node[k] for k in ("id", "title", "status")}}]}),
        updated({"id": variant()["id"], "price": "28.00", "compareAtPrice": None}),
    ], writes_enabled=True)
    cpr.run(make_ctx(client), args(cpr.BUMP, pids="1", vids="1"))
    assert len(writes(client)) == 1


def test_restore_all_touches_only_drifted_variants(make_client):
    parent = {"id": "gid://shopify/Product/1", "title": "Bead", "status": "ACTIVE"}
    page = {"pageInfo": {"hasNextPage": False, "endCursor": None}}
    client = make_client([
        gql({"productVariants": {"nodes": [
            {**priced(1, price="28.00", retail="20.00", consignment="28.00"),
             "product": parent},                                   # never restored
            {**priced(2, price="9.00", retail="9.00"), "product": parent},  # fine
            {**priced(3, price="5.00"), "product": parent},        # no record
        ], **page}}),
        updated({"id": variant(1)["id"], "price": "20.00", "compareAtPrice": None}),
    ], writes_enabled=True)
    cpr.run(make_ctx(client), args(cpr.RESTORE, all_=True))
    assert writes(client) == [{"id": variant(1)["id"], "price": "20.00",
                               "compareAtPrice": None}]


def test_dry_run_writes_nothing(make_client):
    node = product_node(priced(retail="20.00", consignment="28.00"))
    client = make_client([products_response(node)])
    ctx = make_ctx(client, dry_run=True)
    cpr.run(ctx, args(cpr.BUMP, pids="1"))
    assert writes(client) == [] and ctx.writes_skipped == 1


# ---------------------------------------------------------------------------
# Which variant a named product means for bump
# ---------------------------------------------------------------------------

def picked(make_client, node, mode=cpr.BUMP, **kw):
    client = make_client([products_response(node)])
    a = args(mode, pids="1", **kw)
    return cpr.load(make_ctx(client), a)


def test_bump_picks_the_only_consigned_variant(make_client, caplog):
    caplog.set_level("INFO")
    node = product_node(priced(1, retail="66.00", consignment="90.00"),
                        priced(2, retail="76.00"))
    [product], problems = picked(make_client, node)
    assert [v["id"] for v in product["variants"]["nodes"]] == [variant(1)["id"]]
    assert problems == []
    assert "Bumping Bead, the only variant of 'Bead' with a consignment price" in caplog.text


def test_bump_refuses_several_consigned_variants_listing_them(make_client):
    """A consignment transaction is for the size that sold; bumping both guesses."""
    node = product_node(priced(1, retail="66.00", consignment="90.00"),
                        priced(2, retail="76.00", consignment="100.00"),
                        priced(3, retail="80.00"))
    products, [problem] = picked(make_client, node)
    assert products == []
    assert "2 variants have a consignment_price" in problem and "--vids" in problem
    assert "    1  Bead" in problem and "    2  Bead - V2" in problem
    assert "    3" not in problem


def test_bump_refuses_a_product_with_no_consigned_variant(make_client):
    _, [problem] = picked(make_client, product_node(priced(1, retail="66.00")))
    assert problem == "Bead: no variant has a consignment_price"


def test_restore_by_product_covers_every_variant(make_client):
    node = product_node(priced(1, retail="66.00", consignment="90.00"),
                        priced(2, retail="76.00"))
    [product], problems = picked(make_client, node, mode=cpr.RESTORE)
    assert len(product["variants"]["nodes"]) == 2 and problems == []


def test_vids_bypass_the_rule(make_client):
    """A named variant is exact: two consigned sizes are fine by --vids."""
    parent = {"id": "gid://shopify/Product/1", "title": "Bead", "status": "ACTIVE"}
    client = make_client([gql({"nodes": [
        {**priced(2, retail="76.00", consignment="100.00"), "product": parent}]})])
    [product], problems = cpr.load(make_ctx(client), args(cpr.BUMP, vids="2"))
    assert [v["id"] for v in product["variants"]["nodes"]] == [variant(2)["id"]]
