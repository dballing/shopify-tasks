#!/usr/bin/env python3
"""Switch items to their consignment price for a consignment transaction, and back.

    ./shopify.sh consignment-price bump "Amber Bead 03" "Coral Candy" --commit
        ... ring up the consignment transaction in POS ...
    ./shopify.sh consignment-price restore "Amber Bead 03" "Coral Candy" --commit

    ./shopify.sh consignment-price bump --pids 123,456 --vids 789
    ./shopify.sh consignment-price restore --all --commit

POS rings up a product's live price, so recording a consignment transaction
at the consignment shop's shelf price (less its 30%) means showing that price
for the minute it takes to ring up. ``bump`` sets each variant's price to its
``custom.consignment_price`` and clears compare-at, so no strikethrough or
"sale" rides along. ``restore`` sets price and compare-at back from the
metafields: ``sale_price`` over ``retail_price`` while marked down, otherwise
``retail_price`` alone. See ``shopifylib.pricing`` for that model.

**Restore never relies on memory.** It derives the prices from the
metafields every time, so it can be re-run at any point, and ``restore --all``
puts back every variant whose live price has drifted from them: the recovery
for a bump that was never restored, and for a price edited in the admin
without its metafields.

Items are named by title, ``--pids`` or ``--vids``, in any mix. ``--vids``
means exactly those variants. A product named by title or id means:

  * for bump, *the* variant with a consignment price. A consignment
    transaction is for one size that sold, so a product with none is refused,
    and one with several is refused with their ids listed (use ``--vids``):
    bumping all of them would be guessing.
  * for restore, every variant. Restore only changes variants that disagree
    with their metafields, so there is nothing to guess, and it also catches a
    variant bumped earlier by ``--vids``.

Everything is checked before anything is written: one refused item stops the
whole run.
"""
from __future__ import annotations

from shopifylib import gid, output, pricing
from shopifylib.products import find_product
from shopifylib.task import task

BUMP, RESTORE = "bump", "restore"


def add_arguments(parser):
    parser.add_argument("mode", choices=[BUMP, RESTORE],
                        help="bump to the consignment price, or restore from "
                             "the retail/sale price metafields")
    parser.add_argument("names", nargs="*", metavar="NAME",
                        help="product titles (exact, or words that pick out one)")
    parser.add_argument("--pids", metavar="A,B,C",
                        help="comma-separated product ids; for bump, the one "
                             "variant with a consignment price")
    parser.add_argument("--vids", metavar="A,B,C",
                        help="comma-separated variant ids; only these")
    parser.add_argument("--all", action="store_true",
                        help="restore only: every variant whose live price "
                             "differs from its metafields")


@task(
    name="consignment-price",
    help="Bump items to their consignment price, or restore them",
    writes=True,
    scopes=["read_products", "write_products"],
)
def run(ctx, args):
    """Bump items to their consignment price, or restore them.

    bump: price <- consignment_price, compare-at cleared.
    restore: price/compare-at <- retail_price/sale_price.
    """
    named = bool(args.names or args.pids or args.vids)
    if args.all and args.mode != RESTORE:
        ctx.fail("--all is only for restore; name what to bump.")
    if args.all == named:
        ctx.fail("Name the items (titles, --pids, --vids) or, for restore, give --all"
                 + ("; not both." if named else "."))

    problems = []
    if args.all:
        products = drifted(ctx)
    else:
        products, problems = load(ctx, args)
    planned, notes = [], []
    for product in products:
        changes, rows, bad, drift = plan(product, args.mode)
        problems += bad
        notes += drift
        if changes:
            planned.append((product, changes, rows))
    pricing.refuse(problems, heading="Nothing was changed:")

    if args.mode == BUMP:
        for note in notes:
            # Not a refusal: the metafields are the record, and restore will
            # set these from them, so the stray live price is lost either way.
            ctx.log.warning("%s; restore will set it from the metafields.", note)

    rows = [r for _, _, rs in planned for r in rs]
    pricing.preview(ctx, rows)
    if not planned:
        ctx.log.info("Nothing to do: every variant is already at its %s price.",
                     "consignment" if args.mode == BUMP else "regular")
    for product, changes, product_rows in planned:
        pricing.apply(ctx, product, changes,
                      describe=f"{args.mode} {product['title']!r}: " + ", ".join(
                          f"{r['now']} -> {r['after']}" for r in product_rows))

    if ctx.json_output:
        output.emit_json({"dry_run": ctx.dry_run, "mode": args.mode, "variants": rows})
    elif planned and args.mode == BUMP and not ctx.dry_run:
        print("At consignment prices now. Ring up the consignment transaction, "
              "then run this again with 'restore' in place of 'bump'.")


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def load(ctx, args) -> tuple[list[dict], list[str]]:
    """(named variants grouped by product, each once; problems)."""
    pids = [find_product(ctx, name)["id"] for name in args.names]
    if args.pids:
        pids += pricing.parse_ids(args.pids, "Product", "--pids")
    nodes, problems = [], []
    for product in pricing.load_products(ctx, list(dict.fromkeys(pids))) if pids else []:
        parent = {k: product[k] for k in ("id", "title", "status")}
        variants = product["variants"]["nodes"]
        if args.mode == BUMP:
            variants, problem = consigned_variant(ctx, product)
            if problem:
                problems.append(problem)
        nodes += [{**v, "product": parent} for v in variants]
    if args.vids:
        for product in pricing.load_variants(
                ctx, pricing.parse_ids(args.vids, "ProductVariant", "--vids")):
            parent = {k: product[k] for k in ("id", "title", "status")}
            nodes += [{**v, "product": parent} for v in product["variants"]["nodes"]]
    unique = {n["id"]: n for n in nodes}
    return pricing.group_by_product(list(unique.values())), problems


def consigned_variant(ctx, product: dict) -> tuple[list[dict], str | None]:
    """The one variant of a named product to bump: ([variant], None) or ([], why)."""
    variants = product["variants"]["nodes"]
    consigned = [v for v in variants if pricing.canon(v).consignment is not None]
    if len(consigned) == 1:
        if len(variants) > 1:
            # Picked rather than named, so say which.
            ctx.log.info("Bumping %s, the only variant of %r with a consignment "
                         "price.", pricing.label(consigned[0], product), product["title"])
        return consigned, None
    if not consigned:
        return [], f"{product['title']}: no variant has a consignment_price"
    return [], (f"{product['title']}: {len(consigned)} variants have a "
                f"consignment_price; name the one that sold with --vids:\n"
                + "\n".join(f"    {gid.numeric(v['id'])}  {pricing.label(v, product)}"
                             for v in consigned))


def drifted(ctx) -> list[dict]:
    """Variants whose live price differs from their metafields.

    Variants with no retail_price are left out: there is nothing to restore
    them to, and check-prices lists them.
    """
    nodes = [v for v in pricing.load_all_variants(ctx)
             if pricing.drift(v) not in (None, pricing.NO_RETAIL)]
    return pricing.group_by_product(nodes)


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------

def plan(product: dict, mode: str):
    """(changes, preview rows, problems, drift notes) for one product."""
    changes, rows, problems, notes = [], [], [], []
    for variant in product["variants"]["nodes"]:
        name = pricing.label(variant, product)
        c = pricing.canon(variant)
        if c.retail is None:
            problems.append(f"{name}: no retail_price (run bootstrap-prices, or "
                            f"set it in the admin)")
            continue
        if mode == BUMP:
            if c.consignment is None:
                problems.append(f"{name}: no consignment_price")
                continue
            why = pricing.drift(variant)
            if why:
                notes.append(f"{name}: {why}")
            target = (c.consignment, None)
        else:
            target = pricing.live_from_canon(c)

        current = _live(variant)
        if current == target:
            continue
        price, compare_at = target
        changes.append({"id": variant["id"], "price": pricing.format_money(price),
                        # None clears compare-at; omitting it would keep it.
                        "compareAtPrice": pricing.format_money(compare_at) or None})
        rows.append({"variant": name[:58], "vid": gid.numeric(variant["id"]),
                     "now": _shown(*current), "after": _shown(price, compare_at)})
    return changes, rows, problems, notes


def _live(variant: dict):
    compare_at = pricing.parse_money(variant.get("compareAtPrice"))
    return (pricing.parse_money(variant.get("price")),
            None if compare_at == 0 else compare_at)


def _shown(price, compare_at) -> str:
    text = pricing.format_money(price)
    return f"{text} (was {pricing.format_money(compare_at)})" if compare_at else text
