#!/usr/bin/env python3
"""modify-inventory: resolving one item, the arithmetic and its refusals, the write."""
from __future__ import annotations

import logging

import pytest

from shopifylib import inventory
from shopifylib.errors import TaskError
from shopifylib.task import TaskContext
from tasks import modify_inventory as mod
from tests.conftest import gql

HOME = {"id": "gid://shopify/Location/1", "name": "Home", "isActive": True}
FAIR = {"id": "gid://shopify/Location/2", "name": "Craft Fair", "isActive": True}
SHUT = {"id": "gid://shopify/Location/3", "name": "Old Market", "isActive": False}
LOCATIONS = [HOME, FAIR, SHUT]


def make_ctx(client, *, dry_run=False, json_output=False) -> TaskContext:
    return TaskContext(client=client, shop=client.shop, dry_run=dry_run,
                       log=logging.getLogger("test"), json_output=json_output)


def args(name=None, *, pid=None, vid=None, variant=None, location="Home",
         add=None, subtract=None, reason="correction"):
    return type("A", (), dict(name=name, pid=pid, vid=vid, variant=variant,
                              location=location, add=add, subtract=subtract,
                              reason=reason))()


def variant(n=1, title="Default Title", *, available=3, tracked=True, activated=True,
            product="Bead"):
    level = ({"quantities": [{"name": "available", "quantity": available}]}
             if activated else None)
    return {"id": f"gid://shopify/ProductVariant/{n}", "title": title,
            "displayName": f"{product} - {title}",
            "inventoryItem": {"id": f"gid://shopify/InventoryItem/{n}",
                              "tracked": tracked, "inventoryLevel": level}}


def product(*variants, title="Bead", status="ACTIVE", more=False):
    return {"id": "gid://shopify/Product/1", "title": title, "status": status,
            "variants": {"nodes": list(variants) or [variant()],
                         "pageInfo": {"hasNextPage": more}}}


def hit(n, title, status="ACTIVE"):
    return {"id": f"gid://shopify/Product/{n}", "title": title, "status": status}


def adjusted(errors=()):
    return gql({"inventoryAdjustQuantities": {
        "inventoryAdjustmentGroup": None if errors else {"id": "g"},
        "userErrors": list(errors)}})


def run(make_client, a, responses, *, dry_run=False):
    client = make_client([gql({"locations": {"nodes": LOCATIONS}}), *responses],
                         writes_enabled=not dry_run)
    ctx = make_ctx(client, dry_run=dry_run)
    mod.run(ctx, a)
    return client, ctx


def adjust_vars(client) -> dict:
    [req] = [r for r in client.session.requests
             if "inventoryAdjustQuantities" in r["payload"]["query"]]
    return req["payload"]["variables"]


# ---------------------------------------------------------------------------
# Arithmetic and refusals
# ---------------------------------------------------------------------------

def resolved(**kw):
    v = variant(**kw)
    return {**v, "product": {"id": "p", "title": "Bead", "status": "ACTIVE"}}


def test_add_and_subtract_from_what_is_there():
    assert mod.plan(resolved(available=3), HOME, 2).after == 5
    assert mod.plan(resolved(available=3), HOME, -3).after == 0


def test_subtracting_below_zero_is_refused():
    with pytest.raises(TaskError, match="has 3 available.*below zero"):
        mod.plan(resolved(available=3), HOME, -4)


def test_subtracting_where_not_stocked_is_refused():
    """Not activated is not the same as holding zero -- and neither has stock."""
    with pytest.raises(TaskError, match="not stocked at Home"):
        mod.plan(resolved(activated=False), HOME, -1)


def test_adding_where_not_stocked_needs_activation():
    change = mod.plan(resolved(activated=False), HOME, 2)
    assert change.needs_activation and change.before is None and change.after == 2


def test_activated_empty_needs_no_activation():
    change = mod.plan(resolved(available=0), HOME, 1)
    assert not change.needs_activation and change.before == 0


def test_untracked_is_refused():
    with pytest.raises(TaskError, match="not tracked"):
        mod.plan(resolved(tracked=False), HOME, 1)


def test_label_drops_the_default_title_suffix():
    assert mod.plan(resolved(), HOME, 1).label == "Bead"


# ---------------------------------------------------------------------------
# Naming the product
# ---------------------------------------------------------------------------

def ctx_stub():
    return type("C", (), {"log": logging.getLogger("test")})()


def test_exact_title_wins_over_other_hits():
    hits = [hit(1, "Coral Candy Earrings"), hit(2, "coral candy")]
    assert mod.choose_product(ctx_stub(), "Coral Candy", hits)["id"].endswith("/2")


def test_a_single_hit_is_accepted():
    hits = [hit(1, "Coral Candy Earrings")]
    assert mod.choose_product(ctx_stub(), "Coral Candy", hits)["id"].endswith("/1")


def test_several_hits_are_refused_with_ids():
    hits = [hit(11, "Coral Candy Earrings"), hit(12, "Coral Candy Necklace")]
    with pytest.raises(TaskError, match=r"2 products match.*--pid(.|\n)*11  Coral"):
        mod.choose_product(ctx_stub(), "Coral Candy", hits)


def test_duplicate_exact_titles_are_refused_with_status():
    hits = [hit(1, "Bead"), hit(2, "Bead", "ARCHIVED")]
    with pytest.raises(TaskError, match=r"2 products are titled(.|\n)*\(archived\)"):
        mod.choose_product(ctx_stub(), "Bead", hits)


def test_no_hits_is_refused():
    with pytest.raises(TaskError, match="No product titled"):
        mod.choose_product(ctx_stub(), "Nope", [])


def test_hits_missing_a_word_are_not_candidates():
    """Shopify's prefix search is fuzzier than a person's idea of a match."""
    hits = [hit(1, "Amber Spacer 15"), hit(2, "Amber Bead 03")]
    assert mod.choose_product(ctx_stub(), "amber spacer", hits)["id"].endswith("/1")


def searches(client) -> list[str]:
    return [r["payload"]["variables"]["q"] for r in client.session.requests]


def test_exact_title_needs_only_the_quoted_search(make_client):
    client = make_client([gql({"products": {"nodes": [hit(1, "Bead")]}})])
    mod.find_product(make_ctx(client), "bead")
    assert searches(client) == ['title:"bead"']


def test_partial_name_falls_back_to_per_word_prefixes(make_client):
    """Quoted title search matches whole titles only (verified on dev), so
    "Amber Spacer" finds nothing until each word is searched as a prefix."""
    client = make_client([
        gql({"products": {"nodes": []}}),
        gql({"products": {"nodes": [hit(7, "Amber Spacer 15")]}}),
    ])
    found = mod.find_product(make_ctx(client), "Amber Spacer")
    assert searches(client)[1] == "title:amber* title:spacer*"
    assert found["id"].endswith("/7")


def test_prefix_terms_drop_punctuation(make_client):
    """A stray quote or dash in a prefix term would be search syntax, not text."""
    client = make_client([
        gql({"products": {"nodes": []}}),
        gql({"products": {"nodes": [hit(3, 'Chain 16" - Gold')]}}),
    ])
    found = mod.find_product(make_ctx(client), 'chain 16"')
    assert searches(client)[1] == "title:chain* title:16*"
    assert found["id"].endswith("/3")


def test_quotes_in_a_name_are_escaped(make_client):
    client = make_client([gql({"products": {"nodes": [hit(1, 'Chain 16"')]}})])
    mod.find_product(make_ctx(client), 'Chain 16"')
    assert searches(client) == ['title:"Chain 16\\""']


# ---------------------------------------------------------------------------
# Picking the variant
# ---------------------------------------------------------------------------

def test_single_variant_needs_no_flag():
    assert mod.pick_variant(product(variant()), None)["id"].endswith("/1")


def test_multi_variant_without_flag_is_refused_and_lists_them():
    p = product(variant(1, '16"'), variant(2, '18"'))
    with pytest.raises(TaskError, match=r"2 variants(.|\n)*1  16\"(.|\n)*2  18\""):
        mod.pick_variant(p, None)


def test_variant_matches_exactly_then_by_substring():
    p = product(variant(1, "Blue"), variant(2, "Light Blue"), variant(3, "Red"))
    assert mod.pick_variant(p, "blue")["id"].endswith("/1")     # exact beats substring
    assert mod.pick_variant(p, "light")["id"].endswith("/2")


def test_ambiguous_variant_is_refused():
    p = product(variant(1, "Light Blue"), variant(2, "Dark Blue"))
    with pytest.raises(TaskError, match="more than one variant"):
        mod.pick_variant(p, "blue")


def test_unknown_variant_is_refused():
    with pytest.raises(TaskError, match="matches no variant"):
        mod.pick_variant(product(variant(1, "Red")), "green")


# ---------------------------------------------------------------------------
# Argument checks (no product reads happen)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("a,fragment", [
    (args(location="Home", add=1), "Name the item: NAME, --pid or --vid"),
    (args("Bead", pid="1", add=1), "NAME or --pid, not both"),
])
def test_naming_the_item(make_client, a, fragment):
    with pytest.raises(TaskError, match=fragment):
        mod.run(make_ctx(make_client([])), a)


def vid_read(n=7, product_id="gid://shopify/Product/1"):
    return gql({"productVariant": {**variant(n, "Red", available=4),
                                   "product": {**hit(1, "Bead"), "id": product_id}}})


def test_name_plus_vid_is_accepted_when_they_agree(make_client):
    """The variant refusal says to add --vid, so NAME + --vid must work."""
    client, _ = run(make_client, args("Bead", vid="7", add=1), [
        vid_read(), gql({"products": {"nodes": [hit(1, "Bead")]}}), adjusted()])
    assert adjust_vars(client)["input"]["changes"][0]["inventoryItemId"].endswith("/7")


def test_name_plus_vid_of_another_product_is_refused(make_client):
    with pytest.raises(TaskError, match="--vid 7 is a variant of 'Bead', not of 'Other'"):
        run(make_client, args("Other", vid="7", add=1), [
            vid_read(), gql({"products": {"nodes": [hit(2, "Other")]}})])


def test_pid_plus_vid_of_another_product_is_refused(make_client):
    with pytest.raises(TaskError, match="not of --pid 2"):
        run(make_client, args(pid="2", vid="7", add=1), [vid_read()])


def test_vid_and_variant_together_are_refused(make_client):
    with pytest.raises(TaskError, match="--vid already names one"):
        mod.run(make_ctx(make_client([])), args(vid="5", variant="Red", add=1))


def test_disabled_location_is_refused(make_client):
    with pytest.raises(TaskError, match="disabled. Run enable-location"):
        run(make_client, args("Bead", location="Old Market", add=1), [])


def test_amounts_must_be_positive():
    import argparse
    with pytest.raises(argparse.ArgumentTypeError):
        mod._positive("0")
    with pytest.raises(argparse.ArgumentTypeError):
        mod._positive("-2")
    assert mod._positive("3") == 3


# ---------------------------------------------------------------------------
# End to end
# ---------------------------------------------------------------------------

def test_name_add_writes_a_guarded_delta(make_client):
    client, _ = run(make_client, args("Bead", location="Craft", add=2), [
        gql({"products": {"nodes": [hit(1, "Bead")]}}),
        gql({"product": product(variant(available=3))}),
        adjusted(),
    ])
    v = adjust_vars(client)
    assert v["input"]["name"] == "available"
    assert v["input"]["reason"] == "correction"
    assert v["input"]["changes"] == [{
        "inventoryItemId": "gid://shopify/InventoryItem/1",
        "locationId": FAIR["id"], "delta": 2, "changeFromQuantity": 3}]
    assert len(v["key"]) == 36


def test_subtract_by_vid_sends_a_negative_delta(make_client):
    client, _ = run(make_client, args(vid="7", subtract=1), [
        gql({"productVariant": {**variant(7, "Red", available=4),
                                "product": hit(1, "Bead")}}),
        adjusted(),
    ])
    reads = client.session.requests[1]["payload"]["variables"]
    assert reads == {"id": "gid://shopify/ProductVariant/7", "locationId": HOME["id"]}
    assert adjust_vars(client)["input"]["changes"][0]["delta"] == -1


def test_pid_with_variant(make_client):
    client, _ = run(make_client, args(pid="1", variant="18", add=1), [
        gql({"product": product(variant(1, '16"'), variant(2, '18"', available=0))}),
        adjusted(),
    ])
    change = adjust_vars(client)["input"]["changes"][0]
    assert change["inventoryItemId"].endswith("/2") and change["changeFromQuantity"] == 0


def test_add_where_not_stocked_activates_first(make_client):
    client, _ = run(make_client, args(pid="1", add=1), [
        gql({"product": product(variant(activated=False))}),
        gql({"inventoryActivate": {"inventoryLevel": {"id": "l"}, "userErrors": []}}),
        adjusted(),
    ])
    queries = [r["payload"]["query"] for r in client.session.requests]
    assert "inventoryActivate" in queries[2] and "@idempotent" in queries[2]
    assert adjust_vars(client)["input"]["changes"][0]["changeFromQuantity"] == 0


def test_lost_compare_and_swap_explains_itself(make_client):
    stale = {"field": ["input", "changes", "0", "changeFromQuantity"],
             "message": "The changeFromQuantity argument no longer matches the "
                        "persisted quantity.", "code": inventory.STALE_CODE}
    with pytest.raises(TaskError, match="changed since it was read.*Re-run"):
        run(make_client, args(pid="1", add=1), [
            gql({"product": product()}), adjusted([stale])])


def test_other_user_errors_surface(make_client):
    with pytest.raises(TaskError, match="bad reason"):
        run(make_client, args(pid="1", add=1, reason="nonsense"), [
            gql({"product": product()}),
            adjusted([{"field": ["input", "reason"], "message": "bad reason",
                       "code": "INVALID"}])])


def test_too_many_variants_is_refused(make_client):
    with pytest.raises(TaskError, match="more than 100 variants"):
        run(make_client, args(pid="1", add=1), [gql({"product": product(more=True)})])


def test_dry_run_writes_nothing(make_client, capsys):
    client, ctx = run(make_client, args(pid="1", add=1), [
        gql({"product": product(variant(activated=False))})], dry_run=True)
    assert len(client.session.requests) == 2, "reads only"
    assert ctx.writes_performed == 0 and ctx.writes_skipped == 2   # activate + adjust
    out = capsys.readouterr().out
    assert "-- -> 1" in out and "activated there first" in out
