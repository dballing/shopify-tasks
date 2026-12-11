#!/usr/bin/env python3
"""shopifylib.metafields: money values, definitions, batched writes."""
from __future__ import annotations

import json
from decimal import Decimal

import pytest

from shopifylib import metafields
from shopifylib.errors import TaskError
from tests.conftest import gql
from tests.test_pricing import make_ctx

DEFS = [{"key": "retail_price", "name": "Retail price", "type": "money"},
        {"key": "sale_price", "name": "Sale price", "type": "money"}]


def test_money_value_is_shopifys_json_shape():
    assert json.loads(metafields.money_value(Decimal("12.5"), "USD")) == {
        "amount": "12.50", "currency_code": "USD"}


def test_money_value_round_trips():
    value = metafields.money_value(Decimal("0.10"), "USD")
    assert metafields.parse_money_value(value) == Decimal("0.10")
    assert metafields.parse_money_value(None) is None
    assert metafields.parse_money_value("") is None


@pytest.mark.parametrize("bad", ["12.00", '{"currency_code": "USD"}', '{"amount": "x"}'])
def test_garbled_money_is_an_error_not_unset(bad):
    """Read as unset, a garbled price would be silently replaced."""
    with pytest.raises(TaskError, match="Unreadable money"):
        metafields.parse_money_value(bad)


def definitions(*nodes):
    return gql({"metafieldDefinitions": {"nodes": [
        {"id": f"gid://shopify/MetafieldDefinition/{i}", "key": k, "type": {"name": t}}
        for i, (k, t) in enumerate(nodes, 1)]}})


def test_only_missing_definitions_are_returned(make_client):
    client = make_client([definitions(("retail_price", "money"))])
    missing = metafields.missing_definitions(make_ctx(client), DEFS,
                                             owner_type="PRODUCTVARIANT",
                                             namespace="custom")
    assert [d["key"] for d in missing] == ["sale_price"]
    assert client.session.variables[0]["ownerType"] == "PRODUCTVARIANT"


def test_a_same_key_definition_of_another_type_is_refused(make_client):
    client = make_client([definitions(("retail_price", "number_decimal"))])
    with pytest.raises(TaskError, match="custom.retail_price exists as number_decimal"):
        metafields.missing_definitions(make_ctx(client), DEFS,
                                       owner_type="PRODUCTVARIANT", namespace="custom")


def test_definitions_are_created_pinned(make_client):
    """Pinned is what puts them beside the price in the admin."""
    client = make_client([gql({"metafieldDefinitionCreate": {
        "createdDefinition": {"id": "d", "key": "sale_price"}, "userErrors": []}})],
        writes_enabled=True)
    metafields.create_definitions(make_ctx(client), DEFS[1:],
                                  owner_type="PRODUCTVARIANT", namespace="custom")
    sent = client.session.variables[0]["definition"]
    assert sent["pin"] is True and sent["ownerType"] == "PRODUCTVARIANT"
    assert (sent["namespace"], sent["key"], sent["type"]) == ("custom", "sale_price", "money")


def test_values_are_written_25_at_a_time(make_client):
    ok = gql({"metafieldsSet": {"metafields": [], "userErrors": []}})
    client = make_client([ok, ok], writes_enabled=True)
    entries = [{"ownerId": f"v{i}", "namespace": "custom", "key": "k",
                "type": "money", "value": "{}"} for i in range(30)]
    metafields.set_values(make_ctx(client), entries, describe="x")
    assert [len(v["metafields"]) for v in client.session.variables] == [25, 5]


def test_set_user_errors_raise(make_client):
    client = make_client([gql({"metafieldsSet": {"metafields": [], "userErrors": [
        {"field": ["metafields", "0", "value"], "message": "bad money",
         "code": "INVALID"}]}})], writes_enabled=True)
    with pytest.raises(Exception, match="bad money"):
        metafields.set_values(make_ctx(client), [{"ownerId": "v"}], describe="x")
