#!/usr/bin/env python3
"""Set a variant's price metafields, then reconcile its live price from them.

    ./shopify.sh set-price "Coral Candy" --variant 16 --retail 68
    ./shopify.sh set-price --vid 123 --sale 55 --commit
    ./shopify.sh set-price --pid 456 --no-sale --consignment 95 --commit

The way to change a price under the model in ``shopifylib.pricing``: the
metafields are the record, and price/compare-at are derived from them, so
this edits the record and re-derives in one step instead of asking anyone
to keep two places in sync by hand.

  --retail / --sale / --consignment   set that metafield
  --no-sale / --no-consignment        clear it (ending a sale, leaving the shop)

Afterwards price/compare-at become ``sale_price`` over ``retail_price`` while a
sale price is set, otherwise ``retail_price`` alone. **Never the consignment
price**: only ``consignment-price bump`` shows that, and only for the minute
of a consignment transaction. A variant that is bumped when this runs is
un-bumped by the reconcile, with a warning.

**Order.** Metafields first, then the price. If the price write fails, the
record is already right and ``consignment-price restore --all`` (or a re-run)
finishes the job. The other order would leave the record wrong.

**Refused:** a sale price at or above the retail price (Shopify shows no sale
for that, see ``pricing.state``), and a sale price with no retail price.
"""
from __future__ import annotations

from decimal import Decimal

from shopifylib import gid, metafields, output, pricing
from shopifylib.errors import TaskError
from shopifylib.products import find_product, pick_variant
from shopifylib.task import task


def add_arguments(parser):
    parser.add_argument("name", nargs="?", metavar="NAME",
                        help="product title: exact, or words that pick out just one")
    parser.add_argument("--pid", help="product id instead of NAME")
    parser.add_argument("--vid", help="variant id instead of NAME; picks the "
                                      "variant directly")
    parser.add_argument("--variant", metavar="OPTION",
                        help="which variant of a multi-variant product, by its "
                             "option value (exact or unique substring)")
    parser.add_argument("--retail", metavar="AMOUNT", help="set custom.retail_price")
    sale = parser.add_mutually_exclusive_group()
    sale.add_argument("--sale", metavar="AMOUNT",
                      help="set custom.sale_price (marks it down)")
    sale.add_argument("--no-sale", action="store_true",
                      help="clear custom.sale_price (ends the sale)")
    consignment = parser.add_mutually_exclusive_group()
    consignment.add_argument("--consignment", metavar="AMOUNT",
                             help="set custom.consignment_price")
    consignment.add_argument("--no-consignment", action="store_true",
                             help="clear custom.consignment_price")


@task(
    name="set-price",
    help="Set a variant's price metafields and reconcile its price from them",
    writes=True,
    scopes=["read_products", "write_products"],
)
def run(ctx, args):
    """Set a variant's price metafields and reconcile its price from them.

    Never shows the consignment price; that is consignment-price bump's job.
    """
    given = [f for f, v in (("NAME", args.name), ("--pid", args.pid),
                            ("--vid", args.vid)) if v]
    if len(given) != 1:
        ctx.fail("Name the item with exactly one of NAME, --pid or --vid"
                 + (f" (got {', '.join(given)})." if given else "."))
    if args.vid and args.variant:
        ctx.fail("--variant picks a variant of a product; --vid already names one.")
    edits = parse_edits(args)          # offline, before any read

    product, variant = find(ctx, args)
    old = pricing.canon(variant)
    new = apply_edits(old, edits)
    check(new, pricing.label(variant, product))

    price, compare_at = pricing.live_from_canon(new)
    before = _live(variant)
    sets, deletes = metafield_writes(variant["id"], old, new,
                                     metafields.shop_currency(ctx))

    preview(ctx, product, variant, old, new, before, (price, compare_at))
    if before != pricing.live_from_canon(old) and old.retail is not None:
        # Showing something the record doesn't explain: most likely a bump
        # mid-transaction, or a price edited without its metafields.
        ctx.log.warning("%s was showing %s, not what its metafields said; it "
                        "will show %s.", pricing.label(variant, product),
                        _shown(*before), _shown(price, compare_at))

    label = pricing.label(variant, product)
    if not sets and not deletes and before == (price, compare_at):
        ctx.log.info("Nothing to change.")
    if sets:
        metafields.set_values(ctx, sets, describe=f"set price metafields on {label}")
    if deletes:
        metafields.delete_values(ctx, deletes, describe=f"clear price metafields on {label}")
    if before != (price, compare_at):
        pricing.apply(ctx, product, [{
            "id": variant["id"], "price": pricing.format_money(price),
            # None clears compare-at; omitting it would keep a stale one.
            "compareAtPrice": pricing.format_money(compare_at) or None,
        }], describe=f"show {label} at {_shown(price, compare_at)}")

    if ctx.json_output:
        output.emit_json({"dry_run": ctx.dry_run, "variant_id": gid.numeric(variant["id"]),
                          "label": label, **_json(new),
                          "price": pricing.format_money(price),
                          "compare_at": pricing.format_money(compare_at) or None})
    return 0


# ---------------------------------------------------------------------------
# Edits (offline)
# ---------------------------------------------------------------------------

UNCHANGED = object()       # an edit not given, as distinct from "clear it" (None)


def parse_edits(args) -> dict:
    """{field: Decimal | None | UNCHANGED} from the flags; refuses bad amounts."""
    def amount(text, flag):
        try:
            return pricing.parse_price_arg(text)
        except TaskError:
            raise TaskError(f"{flag} {text!r}: give a positive amount with at most "
                            f"two decimal places.") from None

    edits = {
        "retail": amount(args.retail, "--retail") if args.retail else UNCHANGED,
        "sale": (None if args.no_sale else
                 amount(args.sale, "--sale") if args.sale else UNCHANGED),
        "consignment": (None if args.no_consignment else
                        amount(args.consignment, "--consignment")
                        if args.consignment else UNCHANGED),
    }
    if all(v is UNCHANGED for v in edits.values()):
        raise TaskError("Nothing to set: give --retail, --sale/--no-sale or "
                        "--consignment/--no-consignment.")
    return edits


def apply_edits(old: pricing.Canon, edits: dict) -> pricing.Canon:
    def pick(field):
        value = edits[field]
        return getattr(old, field) if value is UNCHANGED else value
    return pricing.Canon(pick("retail"), pick("sale"), pick("consignment"))


def check(new: pricing.Canon, label: str) -> None:
    if new.retail is None:
        raise TaskError(f"{label} has no retail_price; give --retail.")
    if new.sale is not None and new.sale >= new.retail:
        raise TaskError(f"{label}: sale price {pricing.format_money(new.sale)} is not "
                        f"below the retail price {pricing.format_money(new.retail)}, "
                        f"so Shopify would show no sale.")


# ---------------------------------------------------------------------------
# Reading and writing
# ---------------------------------------------------------------------------

def find(ctx, args) -> tuple[dict, dict]:
    """(product, variant), the variant read with its prices and metafields."""
    if args.vid:
        [product] = pricing.load_variants(ctx, [gid.coerce(args.vid, "ProductVariant")])
        return product, product["variants"]["nodes"][0]
    pid = gid.coerce(args.pid, "Product") if args.pid else find_product(ctx, args.name)["id"]
    [product] = pricing.load_products(ctx, [pid])
    return product, pick_variant(product, args.variant)


_KEYS = {"retail": pricing.RETAIL_KEY, "sale": pricing.SALE_KEY,
         "consignment": pricing.CONSIGNMENT_KEY}


def metafield_writes(variant_id: str, old: pricing.Canon, new: pricing.Canon,
                     currency: str) -> tuple[list[dict], list[dict]]:
    """(metafieldsSet entries, metafieldsDelete identifiers) for what changed."""
    sets, deletes = [], []
    for field, key in _KEYS.items():
        was, now = getattr(old, field), getattr(new, field)
        if now == was:
            continue
        ident = {"ownerId": variant_id, "namespace": pricing.NAMESPACE, "key": key}
        if now is None:
            deletes.append(ident)
        else:
            sets.append({**ident, "type": "money",
                         "value": metafields.money_value(now, currency)})
    return sets, deletes


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def _live(variant: dict) -> tuple[Decimal | None, Decimal | None]:
    compare_at = pricing.parse_money(variant.get("compareAtPrice"))
    return (pricing.parse_money(variant.get("price")),
            None if compare_at == 0 else compare_at)


def _shown(price, compare_at) -> str:
    text = pricing.format_money(price)
    return f"{text} (was {pricing.format_money(compare_at)})" if compare_at else text


def _json(c: pricing.Canon) -> dict:
    return {f"{field}_price": pricing.format_money(getattr(c, field)) or None
            for field in _KEYS}


def preview(ctx, product, variant, old, new, before, after) -> None:
    if ctx.json_output:
        return
    rows = [{"": f"{field}_price",
             "now": pricing.format_money(getattr(old, field)) or "-",
             "after": pricing.format_money(getattr(new, field)) or "-"}
            for field in _KEYS]
    rows.append({"": "shows", "now": _shown(*before), "after": _shown(*after)})
    print(f"{pricing.label(variant, product)}  (vid {gid.numeric(variant['id'])})")
    print(output.format_table(rows))
    print()
