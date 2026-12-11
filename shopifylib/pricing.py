#!/usr/bin/env python3
"""Shared vocabulary for sale pricing: what "on sale" means here, and how to change it.

This store marks a product down by moving its current price into
``compareAtPrice`` and setting ``price`` to the sale price; Shopify then draws
the strikethrough. Taking it off sale is the reverse. Three tasks read or write
that convention (list-on-sale, go-on-sale, off-sale), and they have to agree on
the awkward case: a compare-at that is set but **not above** the price.
Shopify ignores that for display -- no strikethrough, no sale -- so it is
leftover junk rather than a markdown, and treating it as "on sale" would let
off-sale "restore" a price that was never the regular one.

Prices are per *variant*, not per product, so everything here works on
variants and the tasks act on every variant of a named product.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from . import gid, inventory, metafields, output
from .errors import TaskError

# A variant's pricing state. See the module docstring for why STALE exists.
ON_SALE = "on sale"
REGULAR = "regular"
STALE = "stale compare-at"

# Variants fetched per product. A product beyond this is refused outright: a
# reprice that silently skipped variant 101 would leave one size at full price.
VARIANTS_PER_PRODUCT = 100

# The canonical price metafields, read with every variant so any task that
# changes a price can keep them in step. Plain object fields, not
# connections, so they add little to a query's cost.
CANON_FIELDS = """
  retailPrice: metafield(namespace: "custom", key: "retail_price") { value }
  salePrice: metafield(namespace: "custom", key: "sale_price") { value }
  consignmentPrice: metafield(namespace: "custom", key: "consignment_price") { value }
"""

VARIANT_FIELDS = """
  nodes { id title displayName price compareAtPrice %s }
  pageInfo { hasNextPage }
""" % CANON_FIELDS

PRODUCTS_BY_ID_QUERY = """
query PricedProducts($ids: [ID!]!, $variants: Int!) {
  nodes(ids: $ids) {
    ... on Product {
      id
      title
      status
      variants(first: $variants) { %s }
    }
  }
}
""" % VARIANT_FIELDS

# Variants named directly, each carrying its product. Flat -- no connection at
# all -- because the caller already knows exactly which variants it wants.
VARIANTS_BY_ID_QUERY = """
query PricedVariants($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on ProductVariant {
      id title displayName price compareAtPrice %s
      product { id title status }
    }
  }
}
""" % CANON_FIELDS

# Every variant in the store, flat. Flat because a products -> variants walk
# multiplies two connection costs; this is one, and a few hundred variants
# is a handful of pages.
ALL_VARIANTS_QUERY = """
query AllVariants($first: Int!, $after: String) {
  productVariants(first: $first, after: $after) {
    nodes {
      id displayName price compareAtPrice %s
      product { id title status }
    }
    pageInfo { hasNextPage endCursor }
  }
}
""" % CANON_FIELDS

# No compare-and-swap here, unlike inventory: productVariantsBulkUpdate takes no
# expected-value argument. Absolute prices make that tolerable -- a retried
# write sets the same values again rather than applying a delta twice -- and
# the tasks read prices immediately before writing, so the window is one run.
UPDATE_MUTATION = """
mutation Reprice($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
  productVariantsBulkUpdate(productId: $productId, variants: $variants) {
    productVariants { id price compareAtPrice }
    userErrors { field message code }
  }
}
"""


# ---------------------------------------------------------------------------
# Money
# ---------------------------------------------------------------------------

_CENT = Decimal("0.01")


def parse_money(value: str | None) -> Decimal | None:
    """An API money string as a Decimal; None stays None. Never float."""
    if value is None or value == "":
        return None
    return Decimal(str(value))


def format_money(value: Decimal | None) -> str:
    """Two places, as the API takes prices and as a person reads them."""
    return "" if value is None else str(value.quantize(_CENT))


def parse_price_arg(text: str) -> Decimal:
    """Validate a price given on the command line.

    Refuses sub-cent values rather than rounding them: "12.345" is more likely
    a typo than an intent, and a silently rounded price is one nobody checked.
    """
    try:
        value = Decimal(text.strip())
    except (InvalidOperation, AttributeError):
        raise TaskError(f"--price {text!r} is not a number.") from None
    if not value.is_finite() or value <= 0:
        raise TaskError(f"--price must be greater than zero (got {text}).")
    if value != value.quantize(_CENT):
        raise TaskError(f"--price {text} has more than two decimal places.")
    return value.quantize(_CENT)


def state(price: Decimal | None, compare_at: Decimal | None) -> str:
    """ON_SALE, REGULAR or STALE for one variant.

    A 0.00 compare-at counts as unset. That is defensive rather than observed:
    CSV imports are known to leave zeros in optional price columns, and a zero
    could never be a meaningful "was" price.
    """
    if compare_at is None or compare_at == 0:
        return REGULAR
    if price is not None and compare_at > price:
        return ON_SALE
    return STALE


def variant_state(variant: dict) -> str:
    return state(parse_money(variant.get("price")),
                 parse_money(variant.get("compareAtPrice")))


def label(variant: dict, product: dict | None = None) -> str:
    name = variant.get("displayName") or (product or {}).get("title") or variant["id"]
    return inventory.clean_label(name)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def load_products(ctx, ids: list[str]) -> list[dict]:
    """Product nodes with their variants' prices, in the order asked for.

    Strict, because every caller is about to write: an id that resolves to
    nothing, or a product too big to read whole, stops the run rather than
    being skipped -- a cron job that reprices four of five products and exits 0
    is worse than one that refuses.
    """
    products: list[dict] = []
    for chunk in (ids[i:i + 25] for i in range(0, len(ids), 25)):
        data = ctx.query(PRODUCTS_BY_ID_QUERY,
                         {"ids": chunk, "variants": VARIANTS_PER_PRODUCT})
        for requested, node in zip(chunk, data["nodes"]):
            if node is None:
                raise TaskError(
                    f"No such product: {gid.numeric(requested)} "
                    f"(or that id is not a product).")
            if node["variants"]["pageInfo"]["hasNextPage"]:
                raise TaskError(
                    f"{node['title']!r} has more than {VARIANTS_PER_PRODUCT} "
                    f"variants; refusing to reprice only some of them.")
            _warn_if_archived(ctx, node)
            products.append(node)
    return products


def load_variants(ctx, ids: list[str]) -> list[dict]:
    """Named variants, grouped into product-shaped nodes holding only those.

    The grouping is what the write needs -- productVariantsBulkUpdate takes one
    product per call -- and keeping the same shape as load_products means the
    tasks validate and plan a --vids run with exactly the code a --pids run
    uses. Strict for the same reason load_products is.
    """
    nodes: list[dict] = []
    for chunk in (ids[i:i + 50] for i in range(0, len(ids), 50)):
        data = ctx.query(VARIANTS_BY_ID_QUERY, {"ids": chunk})
        for requested, node in zip(chunk, data["nodes"]):
            # A product id given as a variant id resolves to nothing rather
            # than to the wrong record, so this one check covers both cases.
            if not node:
                raise TaskError(
                    f"No such variant: {gid.numeric(requested)} "
                    f"(or that id is not a variant -- list-on-sale's vid column).")
            nodes.append(node)
    products = group_by_product(nodes)
    for product in products:
        _warn_if_archived(ctx, product)
    return products


def load_all_variants(ctx) -> list[dict]:
    """Every variant in the store, archived included, each with its product."""
    return list(ctx.paginate(ALL_VARIANTS_QUERY, "productVariants", page_size=100))


def group_by_product(variant_nodes: list[dict]) -> list[dict]:
    """Variants carrying ``product`` -> product-shaped nodes holding only them.

    productVariantsBulkUpdate takes one product per call, and the product
    shape is what every planning function here walks.
    """
    products: dict[str, dict] = {}
    for node in variant_nodes:
        parent = node["product"]
        if parent["id"] not in products:
            products[parent["id"]] = {**parent, "variants": {
                "nodes": [], "pageInfo": {"hasNextPage": False}}}
        products[parent["id"]]["variants"]["nodes"].append(node)
    return list(products.values())


def _warn_if_archived(ctx, product: dict) -> None:
    if inventory.is_archived(product.get("status")):
        ctx.log.warning("%r is archived; repricing it anyway since it "
                        "was named explicitly.", product["title"])


def parse_ids(text: str, resource: str, flag: str) -> list[str]:
    ids = [gid.coerce(p, resource) for p in text.split(",") if p.strip()]
    if not ids:
        raise TaskError(f"{flag} was empty.")
    # Order-preserving dedupe: naming a record twice must not write it twice.
    return list(dict.fromkeys(ids))


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def apply(ctx, product: dict, changes: list[dict], *, describe: str) -> dict:
    """Write one product's variant prices, then check they landed.

    ``changes`` are ProductVariantsBulkInput dicts. Leaving ``compareAtPrice``
    out of one leaves it untouched; sending it as None clears it.

    The read-back compares what Shopify returned with what was sent, so a write
    that came back clean but stored something else is an error rather than a
    success line in the log.
    """
    result = ctx.mutate(UPDATE_MUTATION,
                        {"productId": product["id"], "variants": changes},
                        field="productVariantsBulkUpdate", describe=describe)
    if not result:          # dry run
        return result

    stored = {v["id"]: v for v in result.get("productVariants") or []}
    for change in changes:
        got = stored.get(change["id"])
        if got is None:
            raise TaskError(f"{product['title']!r}: Shopify did not return "
                            f"variant {gid.numeric(change['id'])} after updating it.")
        for key in ("price", "compareAtPrice"):
            if key not in change:
                continue
            want, have = parse_money(change[key]), parse_money(got.get(key))
            if want != have and not (want is None and have == 0):
                raise TaskError(
                    f"{product['title']!r}: {key} for variant "
                    f"{gid.numeric(change['id'])} is {format_money(have) or 'unset'} "
                    f"after the update, expected {format_money(want) or 'unset'}.")
    return result


def refuse(problems: list[str], *, heading: str) -> None:
    """Raise one TaskError listing every problem, so a run is all-or-nothing."""
    if problems:
        raise TaskError(heading + "\n" + "\n".join(f"  {p}" for p in problems))


def preview(ctx, rows: list[dict]) -> None:
    """The before/after table a run prints ahead of writing (or not writing)."""
    if ctx.json_output or not rows:
        return
    print(output.format_table(rows))
    print()


# ---------------------------------------------------------------------------
# Canonical prices (variant metafields)
# ---------------------------------------------------------------------------
#
# Shopify's price and compare-at are *derived* here, not the record. The
# record is three money metafields on every variant:
#
#   custom.retail_price       the regular price; always set
#   custom.sale_price         set only while the variant is marked down
#   custom.consignment_price  the shelf price given to a consignment shop
#
# Why the record can't be price/compare-at: Shopify's own processes read and
# write those fields, and a consignment transaction must briefly replace them
# with the consignment price. Anything that only lived there for that minute
# would be lost. House rule: a price edited by hand in the admin gets its
# metafields edited alongside (they are pinned on the same page). The tasks
# here keep both in step themselves.

NAMESPACE = "custom"
RETAIL_KEY = "retail_price"
SALE_KEY = "sale_price"
CONSIGNMENT_KEY = "consignment_price"
OWNER_TYPE = "PRODUCTVARIANT"

# drift()'s answer for a variant that has no record to compare against.
NO_RETAIL = "no retail_price"

DEFINITIONS = [
    {"key": RETAIL_KEY, "name": "Retail price", "type": "money",
     "description": "Regular price. The live price and compare-at are set "
                    "from this; edit it together with the price."},
    {"key": SALE_KEY, "name": "Sale price", "type": "money",
     "description": "Set only while marked down: price = sale, compare-at = "
                    "retail. Empty means not on sale."},
    {"key": CONSIGNMENT_KEY, "name": "Consignment price", "type": "money",
     "description": "Shelf price at the consignment shop, before its 30%."},
]


@dataclass(frozen=True)
class Canon:
    retail: Decimal | None
    sale: Decimal | None
    consignment: Decimal | None


def canon(variant: dict) -> Canon:
    """The three canonical prices from a variant read with CANON_FIELDS."""
    def read(alias):
        return metafields.parse_money_value((variant.get(alias) or {}).get("value"))
    return Canon(read("retailPrice"), read("salePrice"), read("consignmentPrice"))


def live_from_canon(c: Canon) -> tuple[Decimal, Decimal | None]:
    """(price, compareAtPrice) the metafields say the variant should show.

    Callers check ``c.retail`` first; without it there is nothing to derive.
    """
    if c.sale is not None:
        return c.sale, c.retail
    return c.retail, None


def canon_from_live(price: Decimal, compare_at: Decimal | None) -> tuple[Decimal, Decimal | None]:
    """(retail, sale) describing a live price/compare-at pair.

    The inverse of live_from_canon, decided by ``state`` so it agrees with
    list-on-sale: on sale means compare-at is the regular price; a stale
    compare-at is not a sale, so the price is the regular one.
    """
    if state(price, compare_at) == ON_SALE:
        return compare_at, price
    return price, None


def drift(variant: dict) -> str | None:
    """Why the live price disagrees with the metafields, or None if it doesn't."""
    c = canon(variant)
    if c.retail is None:
        return NO_RETAIL
    want_price, want_compare = live_from_canon(c)
    have_price = parse_money(variant.get("price"))
    have_compare = parse_money(variant.get("compareAtPrice"))
    if have_compare == 0:
        have_compare = None           # a 0.00 compare-at counts as unset
    if (have_price, have_compare) == (want_price, want_compare):
        return None
    return (f"shows {_pair(have_price, have_compare)}, "
            f"metafields say {_pair(want_price, want_compare)}")


def _pair(price: Decimal | None, compare_at: Decimal | None) -> str:
    text = format_money(price) or "no price"
    return f"{text} (compare-at {format_money(compare_at)})" if compare_at else text


def record_canon(ctx, written: list[tuple[dict, Decimal, Decimal | None]]) -> None:
    """Make the metafields describe what a pricing task just wrote.

    ``written`` holds (variant as read, new price, new compare-at). Used by
    go-on-sale and off-sale, which act on the live price and then record the
    result, so a later consignment restore puts back what they set rather
    than what was there before. The consignment price is never touched.
    """
    if not written:
        return
    if ctx.dry_run:
        ctx.mutate(metafields.SET_MUTATION, None,
                   describe=f"record retail/sale price metafields for "
                            f"{len(written)} variant(s)")
        return

    sets, deletes = [], []
    currency = metafields.shop_currency(ctx)
    for variant, price, compare_at in written:
        retail, sale = canon_from_live(price, compare_at)
        entry = {"ownerId": variant["id"], "namespace": NAMESPACE, "type": "money"}
        sets.append({**entry, "key": RETAIL_KEY,
                     "value": metafields.money_value(retail, currency)})
        if sale is not None:
            sets.append({**entry, "key": SALE_KEY,
                         "value": metafields.money_value(sale, currency)})
        elif canon(variant).sale is not None:
            deletes.append({"ownerId": variant["id"], "namespace": NAMESPACE,
                            "key": SALE_KEY})
    if sets:
        metafields.set_values(ctx, sets, describe="record retail/sale price metafields")
    if deletes:
        metafields.delete_values(ctx, deletes, describe="clear sale_price metafields")


def written_by(product: dict, changes: list[dict]) -> list[tuple[dict, Decimal, Decimal | None]]:
    """(variant, new price, new compare-at) for each change, for record_canon.

    A change that leaves compareAtPrice out leaves it untouched, so the
    variant's existing compare-at is what it will show.
    """
    by_id = {v["id"]: v for v in product["variants"]["nodes"]}
    written = []
    for change in changes:
        variant = by_id[change["id"]]
        compare = change["compareAtPrice"] if "compareAtPrice" in change \
            else variant.get("compareAtPrice")
        written.append((variant, parse_money(change["price"]), parse_money(compare)))
    return written


def warn_on_drift(ctx, products: list[dict]) -> None:
    """Name variants whose metafields disagreed with the price before a write."""
    for product in products:
        for variant in product["variants"]["nodes"]:
            why = drift(variant)
            if why and why != NO_RETAIL:
                ctx.log.warning("%s: %s; the metafields will be updated to match "
                                "this change.", label(variant, product), why)
