#!/usr/bin/env python3
"""add-variant: converting without losing the original variant, and its refusals."""
from __future__ import annotations

import logging

import pytest

from shopifylib.errors import TaskError
from shopifylib.task import TaskContext
from tasks import add_variant as av
from tests.conftest import gql

PID = "gid://shopify/Product/1"
HOME = {"id": "gid://shopify/Location/1", "name": "Home", "isActive": True}
SHUT = {"id": "gid://shopify/Location/3", "name": "Old Market", "isActive": False}


def make_ctx(client, *, dry_run=False, json_output=False) -> TaskContext:
    return TaskContext(client=client, shop=client.shop, dry_run=dry_run,
                       log=logging.getLogger("test"), json_output=json_output)


def args(name=None, *, pid="1", variant_name="Type B", retail="20", consignment=None,
         option=None, default_variant_name=None, stock=None):
    return type("A", (), dict(name=name, pid=None if name else pid,
                              variant_name=variant_name, retail=retail,
                              consignment=consignment, option=option,
                              default_variant_name=default_variant_name,
                              stock=stock))()


def v(n, title, price="18.00"):
    return {"id": f"gid://shopify/ProductVariant/{n}", "title": title, "price": price,
            "taxable": False, "inventoryPolicy": "CONTINUE",
            "inventoryItem": {"tracked": True, "requiresShipping": False}}


def product(*variants, option="Title", more=False):
    variants = list(variants) or [v(1, "Default Title")]
    return {"id": PID, "title": "Bead", "status": "ACTIVE",
            "options": [{"id": "gid://shopify/ProductOption/7", "name": option,
                         "optionValues": [{"id": f"gid://shopify/ProductOptionValue/{i}",
                                           "name": x["title"]}
                                          for i, x in enumerate(variants, 1)]}],
            "variants": {"nodes": variants, "pageInfo": {"hasNextPage": more}}}


STANDALONE = product()
TYPED = product(v(1, "Type A"), v(2, "Type B", "20.00"), option="Style")

CONVERT = dict(option="Style", default_variant_name="Type A")
CURRENCY = gql({"shop": {"currencyCode": "USD"}})
RENAMED = gql({"productOptionUpdate": {"product": {"id": PID}, "userErrors": []}})


def created(n=2, price="20.00", title="Type B"):
    return gql({"productVariantsBulkCreate": {
        "productVariants": [{"id": f"gid://shopify/ProductVariant/{n}", "title": title,
                             "price": price}], "userErrors": []}})


def sent(client, field) -> list[dict]:
    return [r["payload"]["variables"] for r in client.session.requests
            if field + "(" in r["payload"]["query"]]


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------

def test_standalone_is_recognised():
    assert av.is_standalone(STANDALONE)
    assert not av.is_standalone(TYPED)
    # One variant with a real option value is not Shopify's placeholder.
    assert not av.is_standalone(product(v(1, "Small"), option="Size"))


def test_converting_needs_both_names():
    with pytest.raises(TaskError, match="needs --option and --default-variant-name"):
        av.make_plan(STANDALONE, args())
    with pytest.raises(TaskError, match="needs --default-variant-name"):
        av.make_plan(STANDALONE, args(option="Style"))


def test_converting_plan():
    assert av.make_plan(STANDALONE, args(**CONVERT)) == {
        "option": "Style", "rename": "Type A", "new_value": "Type B"}


def test_placeholder_option_name_is_refused():
    with pytest.raises(TaskError, match="placeholder"):
        av.make_plan(STANDALONE, args(option="title", default_variant_name="Type A"))


def test_same_name_for_both_is_refused():
    with pytest.raises(TaskError, match="both 'Type B'"):
        av.make_plan(STANDALONE, args(option="Style", default_variant_name="type b"))


def test_existing_option_is_joined_without_renaming():
    plan = av.make_plan(product(v(1, "Type A"), option="Style"), args(variant_name="Type C"))
    assert plan == {"option": "Style", "rename": None, "new_value": "Type C"}


def test_convert_flags_refused_on_a_product_with_variants():
    with pytest.raises(TaskError, match="already has variants.*drop --option"):
        av.make_plan(TYPED, args(variant_name="Type C", option="Style"))


def test_duplicate_variant_name_is_refused():
    with pytest.raises(TaskError, match="already has a Style variant 'type b'"):
        av.make_plan(TYPED, args(variant_name="type b"))


def test_multi_option_products_are_refused():
    p = product(v(1, "Gold / 16"), option="Metal")
    p["options"].append({"id": "o2", "name": "Length", "optionValues": []})
    with pytest.raises(TaskError, match="2 options"):
        av.make_plan(p, args())


def test_too_many_variants_is_refused():
    with pytest.raises(TaskError, match="more than 100"):
        av.make_plan(product(v(1, "A"), option="Style", more=True), args())


def test_new_variant_copies_settings_and_carries_metafields():
    plan = av.make_plan(STANDALONE, args(**CONVERT))
    from decimal import Decimal
    sent_ = av.variant_input(STANDALONE, plan, Decimal("20.00"), Decimal("28.00"),
                             [(HOME, 2)], "USD")
    assert sent_["optionValues"] == [{"optionName": "Style", "name": "Type B"}]
    assert (sent_["price"], sent_["compareAtPrice"]) == ("20.00", None)
    assert (sent_["taxable"], sent_["inventoryPolicy"]) == (False, "CONTINUE")
    assert sent_["inventoryItem"] == {"tracked": True, "requiresShipping": False}
    assert sent_["inventoryQuantities"] == [
        {"locationId": HOME["id"], "availableQuantity": 2}]
    assert [(m["key"], m["value"]) for m in sent_["metafields"]] == [
        ("retail_price", '{"amount": "20.00", "currency_code": "USD"}'),
        ("consignment_price", '{"amount": "28.00", "currency_code": "USD"}')]


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------

def test_convert_renames_first_then_creates_preserving(make_client):
    after = product(v(1, "Type A"), v(2, "Type B", "20.00"), option="Style")
    client = make_client([gql({"product": STANDALONE}), CURRENCY, RENAMED, created(),
                          gql({"product": after})], writes_enabled=True)
    av.run(make_ctx(client), args(**CONVERT))

    queries = [r["payload"]["query"] for r in client.session.requests]
    rename_at = next(i for i, q in enumerate(queries) if "productOptionUpdate(" in q)
    create_at = next(i for i, q in enumerate(queries) if "productVariantsBulkCreate(" in q)
    assert rename_at < create_at, "the rename is what keeps the original variant"
    assert "PRESERVE_STANDALONE_VARIANT" in queries[create_at]
    [rename] = sent(client, "productOptionUpdate")
    assert rename["option"] == {"id": "gid://shopify/ProductOption/7", "name": "Style"}
    assert rename["values"] == [{"id": "gid://shopify/ProductOptionValue/1",
                                 "name": "Type A"}]


def test_adding_to_an_existing_option_does_not_rename(make_client):
    after = product(v(1, "Type A"), v(2, "Type B", "20.00"), v(3, "Type C", "22.00"),
                    option="Style")
    client = make_client([gql({"product": TYPED}), CURRENCY,
                          created(3, "22.00", "Type C"), gql({"product": after})],
                         writes_enabled=True)
    av.run(make_ctx(client), args(variant_name="Type C", retail="22"))
    assert sent(client, "productOptionUpdate") == []


def test_losing_the_original_variant_is_an_error(make_client):
    """What DEFAULT strategy would do; the read-back must catch it."""
    after = product(v(2, "Type B", "20.00"), option="Style")
    client = make_client([gql({"product": STANDALONE}), CURRENCY, RENAMED, created(),
                          gql({"product": after})], writes_enabled=True)
    with pytest.raises(TaskError, match="original variant \\(vid 1\\) is gone"):
        av.run(make_ctx(client), args(**CONVERT))


def test_wrong_price_after_create_is_an_error(make_client):
    after = product(v(1, "Type A"), v(2, "Type B", "19.00"), option="Style")
    client = make_client([gql({"product": STANDALONE}), CURRENCY, RENAMED,
                          created(price="19.00"), gql({"product": after})],
                         writes_enabled=True)
    with pytest.raises(TaskError, match="shows 19.00, expected 20.00"):
        av.run(make_ctx(client), args(**CONVERT))


def test_refusals_happen_before_any_write(make_client):
    client = make_client([gql({"product": STANDALONE})], writes_enabled=True)
    with pytest.raises(TaskError):
        av.run(make_ctx(client), args())
    assert len(client.session.requests) == 1


def test_bad_amounts_are_refused_before_any_read(make_client):
    client = make_client([])
    with pytest.raises(TaskError, match="--retail '12.345'"):
        av.run(make_ctx(client), args(retail="12.345"))
    assert client.session.requests == []


def test_disabled_stock_location_is_refused(make_client):
    client = make_client([gql({"product": STANDALONE}),
                          gql({"locations": {"nodes": [HOME, SHUT]}})])
    with pytest.raises(TaskError, match="'Old Market' is disabled"):
        av.run(make_ctx(client), args(**CONVERT, stock=["Old Market=1"]))


def test_name_and_pid_are_exclusive(make_client):
    a = args("Bead")
    a.pid = "1"
    with pytest.raises(TaskError, match="exactly one of NAME or --pid"):
        av.run(make_ctx(make_client([])), a)


def test_dry_run_writes_nothing(make_client, capsys):
    client = make_client([gql({"product": STANDALONE}), CURRENCY])
    ctx = make_ctx(client, dry_run=True)
    av.run(ctx, args(**CONVERT))
    assert ctx.writes_performed == 0 and ctx.writes_skipped == 2
    out = capsys.readouterr().out
    assert "renamed from Default Title" in out and "default location with 0" in out


def test_a_failed_create_after_the_rename_says_how_to_resume(make_client, caplog):
    failed = gql({"productVariantsBulkCreate": {"productVariants": [], "userErrors": [
        {"field": ["variants", "0"], "message": "nope", "code": "INVALID"}]}})
    client = make_client([gql({"product": STANDALONE}), CURRENCY, RENAMED, failed],
                         writes_enabled=True)
    with pytest.raises(Exception, match="nope"):
        av.run(make_ctx(client), args(**CONVERT))
    assert "re-run WITHOUT --option and --default-variant-name" in caplog.text
