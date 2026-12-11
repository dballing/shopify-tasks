#!/usr/bin/env python3
"""Seed the canonical price metafields from the prices shown today.

    ./shopify.sh bootstrap-prices
    ./shopify.sh bootstrap-prices --commit

One-time setup for the price model in ``shopifylib.pricing``. First it creates
the three variant metafield definitions (``custom.retail_price``, ``sale_price``
and ``consignment_price``), pinned so they show beside the price in the admin.
Then, for every variant, archived included:

  * on sale (compare-at above price): retail_price <- compare-at,
    sale_price <- price
  * otherwise: retail_price <- price

A stale compare-at (set but not above the price) is not a sale, so it counts
as a regular price. Those variants are listed, because Shopify draws nothing
for them and the compare-at is probably junk to clear.

``consignment_price`` is never set here: it is a price given to a shop, not
one derivable from anything in Shopify. Variants that already have a
``retail_price`` are skipped, so a re-run touches only what is new and never
overwrites a value someone has since edited.
"""
from __future__ import annotations

from shopifylib import metafields, output, pricing
from shopifylib.task import task


def add_arguments(parser):
    parser.add_argument("--limit", type=int, metavar="N",
                        help="only seed the first N variants that need it "
                             "(for trying things out)")


@task(
    name="bootstrap-prices",
    help="Create the price metafields and seed them from current prices",
    writes=True,
    scopes=["read_products", "write_products"],
)
def run(ctx, args):
    """Create the price metafields and seed them from current prices.

    Skips variants that already have custom.retail_price.
    """
    missing = metafields.missing_definitions(
        ctx, pricing.DEFINITIONS, owner_type=pricing.OWNER_TYPE,
        namespace=pricing.NAMESPACE)
    metafields.create_definitions(ctx, missing, owner_type=pricing.OWNER_TYPE,
                                  namespace=pricing.NAMESPACE)

    seeds, skipped = plan(pricing.load_all_variants(ctx))
    if args.limit:
        seeds = seeds[:args.limit]

    preview(ctx, seeds, skipped)
    if seeds:
        currency = metafields.shop_currency(ctx)
        metafields.set_values(ctx, [e for s in seeds for e in entries(s, currency)],
                              describe="seed retail/sale price metafields")
        ctx.log.info("%s %d variant(s); %d already had a retail price.",
                     "Would seed" if ctx.dry_run else "Seeded", len(seeds), skipped)
    else:
        ctx.log.info("Nothing to seed; %d variant(s) already have a retail price.",
                     skipped)

    if ctx.json_output:
        output.emit_json({"dry_run": ctx.dry_run, "skipped": skipped,
                          "definitions_created": [d["key"] for d in missing],
                          "seeded": [_row(s) for s in seeds]})


def plan(variants: list[dict]) -> tuple[list[dict], int]:
    """(seeds, number skipped). A seed is the variant plus what to write."""
    seeds, skipped = [], 0
    for variant in variants:
        if pricing.canon(variant).retail is not None:
            skipped += 1
            continue
        price = pricing.parse_money(variant["price"])
        compare_at = pricing.parse_money(variant["compareAtPrice"])
        retail, sale = pricing.canon_from_live(price, compare_at)
        seeds.append({"variant": variant, "retail": retail, "sale": sale,
                      "stale": pricing.state(price, compare_at) == pricing.STALE})
    return seeds, skipped


def entries(seed: dict, currency: str) -> list[dict]:
    """MetafieldsSetInput entries for one seed."""
    base = {"ownerId": seed["variant"]["id"], "namespace": pricing.NAMESPACE,
            "type": "money"}
    out = [{**base, "key": pricing.RETAIL_KEY,
            "value": metafields.money_value(seed["retail"], currency)}]
    if seed["sale"] is not None:
        out.append({**base, "key": pricing.SALE_KEY,
                    "value": metafields.money_value(seed["sale"], currency)})
    return out


def _row(seed: dict) -> dict:
    variant = seed["variant"]
    return {
        "variant": pricing.label(variant, variant.get("product"))[:58],
        "price": variant["price"],
        "compare-at": variant["compareAtPrice"] or "",
        "retail_price": pricing.format_money(seed["retail"]),
        "sale_price": pricing.format_money(seed["sale"]),
        "note": "stale compare-at" if seed["stale"] else "",
    }


def preview(ctx, seeds: list[dict], skipped: int) -> None:
    if ctx.json_output or not seeds:
        return
    rows = [_row(s) for s in seeds]
    if not any(r["note"] for r in rows):
        for r in rows:
            del r["note"]
    print(output.format_table(rows))
    stale = sum(1 for s in seeds if s["stale"])
    if stale:
        print(f"\n{stale} variant(s) have a compare-at that isn't above the price. "
              f"Shopify shows no sale for those, so they are seeded as regular; "
              f"the compare-at is probably worth clearing.")
    print()
