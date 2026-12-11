#!/usr/bin/env python3
"""check-prices: the drift audit."""
from __future__ import annotations

from tasks import check_prices as cp
from tests.conftest import gql
from tests.test_pricing import make_ctx, variant, with_canon


def node(v, status="ACTIVE"):
    return {**v, "product": {"id": "gid://shopify/Product/1", "title": "Bead",
                             "status": status}}


def test_matching_variants_are_not_listed():
    assert cp.findings([node(with_canon(variant(price="20.00"), retail="20.00"))],
                       consignment=False, include_archived=False) == []


def test_drift_and_missing_retail_are_listed():
    rows = cp.findings([node(with_canon(variant(price="28.00"), retail="20.00")),
                        node(variant(2, price="9.00"))],
                       consignment=False, include_archived=False)
    assert [r["vid"] for r in rows] == ["1", "2"]
    assert "metafields say 20.00" in rows[0]["problem"]
    assert rows[1]["problem"] == "no retail_price"


def test_missing_consignment_price_only_when_asked():
    v = node(with_canon(variant(price="20.00"), retail="20.00"))
    assert cp.findings([v], consignment=False, include_archived=False) == []
    [row] = cp.findings([v], consignment=True, include_archived=False)
    assert row["problem"] == "no consignment_price"


def test_archived_skipped_unless_asked():
    v = node(variant(price="20.00"), status="ARCHIVED")
    assert cp.findings([v], consignment=False, include_archived=False) == []
    assert cp.findings([v], consignment=False, include_archived=True)


def test_exit_status_reflects_findings(make_client):
    """It runs from cron, where the status is the only signal."""
    page = {"pageInfo": {"hasNextPage": False, "endCursor": None}}
    args = type("A", (), {"consignment": False, "include_archived": False})()
    clean = make_client([gql({"productVariants": {
        "nodes": [node(with_canon(variant(), retail="20.00"))], **page}})])
    assert cp.run(make_ctx(clean), args) == 0
    drifted = make_client([gql({"productVariants": {
        "nodes": [node(variant())], **page}})])
    assert cp.run(make_ctx(drifted), args) == 1
