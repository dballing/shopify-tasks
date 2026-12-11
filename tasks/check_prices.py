#!/usr/bin/env python3
"""Audit live prices against the canonical price metafields.

    ./shopify.sh check-prices
    ./shopify.sh check-prices --consignment     # also list missing consignment prices

Read-only. Lists every variant whose price and compare-at differ from what
its ``custom.retail_price`` / ``sale_price`` say they should be, and every
variant with no ``retail_price`` at all. A mismatch usually means a price was
edited in the admin without its metafields, or a consignment transaction
was never restored. The metafields are the record either way:
``consignment-price restore --all`` puts every listed variant back to them.

Exits 1 when anything is listed, so it can run from cron.
"""
from __future__ import annotations

from shopifylib import gid, inventory, output, pricing
from shopifylib.task import task


def add_arguments(parser):
    parser.add_argument("--consignment", action="store_true",
                        help="also list variants with no consignment_price")
    parser.add_argument("--include-archived", action="store_true",
                        help="also check archived products (skipped by default)")


@task(
    name="check-prices",
    help="List variants whose price disagrees with the price metafields",
    writes=False,
    scopes=["read_products"],
)
def run(ctx, args):
    """List variants whose price disagrees with the price metafields."""
    rows = findings(pricing.load_all_variants(ctx),
                    consignment=args.consignment,
                    include_archived=args.include_archived)

    if ctx.json_output:
        output.emit_json({"findings": rows})
    elif rows:
        print(output.format_table(rows))
        print()
    if rows:
        ctx.log.info("%d variant(s) need attention.", len(rows))
        return 1
    ctx.log.info("Every price matches its metafields.")
    return 0


def findings(variants: list[dict], *, consignment: bool,
             include_archived: bool) -> list[dict]:
    rows = []
    for variant in variants:
        product = variant.get("product") or {}
        if not include_archived and inventory.is_archived(product.get("status")):
            continue
        problems = []
        why = pricing.drift(variant)
        if why:
            problems.append(why)
        if consignment and pricing.canon(variant).consignment is None:
            problems.append("no consignment_price")
        if problems:
            rows.append({"variant": pricing.label(variant, product)[:58],
                         "vid": gid.numeric(variant["id"]),
                         "problem": "; ".join(problems)})
    return rows
