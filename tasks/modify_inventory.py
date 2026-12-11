#!/usr/bin/env python3
"""Add or subtract stock of one item at one location.

    ./shopify.sh modify-inventory "Coral Candy" --location Home --add 1
    ./shopify.sh modify-inventory "Coral Candy" --variant 16 --location Fair --subtract 2
    ./shopify.sh modify-inventory --pid 123 --location Home --add 3 --commit
    ./shopify.sh modify-inventory --vid 456 --location Home --subtract 1 --commit

The everyday counterpart to move-inventory: a found box, a breakage, a miscount.
Exactly one item is changed per run. It is named by product title, product id
or variant id, and resolves to a single variant before anything is written.

**Naming.** An exact title (case-insensitive) wins. Failing that, titles
containing every word given are candidates: a single one is accepted and its
full title logged, several are refused with their ids listed. Two searches,
because Shopify's quoted ``title:"..."`` only matches whole titles ("Amber
Spacer" does not find "Amber Spacer 15", verified on dev), while per-word
prefix terms find partial names but rank the exact one nowhere in particular.
Archived products are searched too, with a warning, because naming one is
deliberate.

**Variants.** A product with more than one variant needs ``--variant`` (its
option value, e.g. ``16"``, matched exactly or by unique substring) or a
``--vid``. Applying "+1" to every size at once is never what a count
correction means, so the task refuses to guess.

**What changes.** ``available``, the sellable count, which is the figure the
admin shows and the one move-inventory moves. The write carries
``changeFromQuantity``, the figure just read, so a sale landing between read
and write is rejected rather than lost. Re-running then reads the new figure.

**Refusals.** Subtracting below zero, subtracting from a location the item
isn't stocked at, untracked items and disabled locations. ``--add`` at a
location the item isn't stocked at activates it there first, as move-inventory
does.
"""
from __future__ import annotations

import argparse
import re
import uuid
from dataclasses import dataclass

from shopifylib import gid, inventory, locations, output
from shopifylib.errors import TaskError
from shopifylib.task import task

# Recorded in the store's adjustment history. "correction" is what the admin's
# own manual edit records, which is what this task stands in for.
DEFAULT_REASON = "correction"

# Variants read per product. A product beyond this is refused rather than
# matched against a partial list, where --variant could miss the real one.
VARIANTS_PER_PRODUCT = 100

# Run twice: a quoted whole-title search, then per-word prefix terms. Shopify's
# search is fuzzier than either looks, so the real matching happens locally.
SEARCH_QUERY = """
query FindProduct($q: String!) {
  products(first: 50, query: $q) {
    nodes { id title status }
  }
}
"""

# The level is read through the item's own inventoryLevel(locationId:), not a
# connection, so a null cleanly means "not activated here". One connection deep.
_ITEM_FIELDS = """
  inventoryItem {
    id
    tracked
    inventoryLevel(locationId: $locationId) {
      quantities(names: ["available"]) { name quantity }
    }
  }
"""

PRODUCT_QUERY = """
query ProductStock($id: ID!, $locationId: ID!, $variants: Int!) {
  product(id: $id) {
    id
    title
    status
    variants(first: $variants) {
      nodes { id title displayName %s }
      pageInfo { hasNextPage }
    }
  }
}
""" % _ITEM_FIELDS

VARIANT_QUERY = """
query VariantStock($id: ID!, $locationId: ID!) {
  productVariant(id: $id) {
    id title displayName
    product { id title status }
    %s
  }
}
""" % _ITEM_FIELDS


@dataclass
class Change:
    """One planned adjustment, computed entirely from reads."""

    item_id: str
    variant_id: str
    label: str
    location: dict
    before: int | None          # None: not activated at the location
    delta: int

    @property
    def needs_activation(self) -> bool:
        return self.before is None

    @property
    def after(self) -> int:
        return (self.before or 0) + self.delta


def _positive(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def add_arguments(parser):
    parser.add_argument("name", nargs="?", metavar="NAME",
                        help="product title: exact, or words that pick out just one")
    parser.add_argument("--pid", help="product id (numeric, GID or admin URL) "
                                      "instead of NAME")
    parser.add_argument("--vid", help="variant id instead of NAME; picks the "
                                      "variant directly")
    parser.add_argument("--variant", metavar="OPTION",
                        help="which variant of a multi-variant product, by its "
                             "option value (exact or unique substring)")
    parser.add_argument("--location", required=True, metavar="LOC",
                        help="location name or id")
    amount = parser.add_mutually_exclusive_group(required=True)
    amount.add_argument("--add", type=_positive, metavar="N",
                        help="increase available by N")
    amount.add_argument("--subtract", type=_positive, metavar="N",
                        help="decrease available by N (refused below zero)")
    parser.add_argument("--reason", default=DEFAULT_REASON,
                        help=f"adjustment reason recorded in the inventory history: "
                             f"e.g. correction, received, damaged, shrinkage, "
                             f"restock, other (default: {DEFAULT_REASON})")


@task(
    name="modify-inventory",
    help="Add or subtract stock of one item at one location",
    writes=True,
    scopes=["read_products", "read_locations", "read_inventory", "write_inventory"],
)
def run(ctx, args):
    """Add or subtract stock of one item at one location.

    Name the item by title, --pid or --vid; multi-variant products also need
    --variant. Refuses to go below zero.
    """
    given = [f for f, v in (("NAME", args.name), ("--pid", args.pid),
                            ("--vid", args.vid)) if v]
    if len(given) != 1:
        ctx.fail("Name the item with exactly one of NAME, --pid or --vid"
                 + (f" (got {', '.join(given)})." if given else "."))
    if args.vid and args.variant:
        ctx.fail("--variant picks a variant of a product; --vid already names one.")

    location = locations.resolve(locations.load(ctx), args.location, "--location")
    if not location.get("isActive", True):
        ctx.fail(f"{location['name']} is disabled. Run enable-location first.")

    variant = find_variant(ctx, args, location["id"])
    change = plan(variant, location, args.add or -args.subtract)

    preview(ctx, change)
    if not ctx.dry_run:
        apply(ctx, change, reason=args.reason)
    else:
        if change.needs_activation:
            ctx.mutate(inventory.ACTIVATE_MUTATION, None,
                       describe=f"activate {change.label} at {location['name']}")
        ctx.mutate(inventory.ADJUST_MUTATION, None, describe=describe(change))

    if ctx.json_output:
        output.emit_json(row(change) | {"committed": not ctx.dry_run})
    elif not ctx.dry_run:
        ctx.log.info("%s at %s is now %d.", change.label, location["name"], change.after)


# ---------------------------------------------------------------------------
# Resolving the item
# ---------------------------------------------------------------------------

def find_variant(ctx, args, location_id: str) -> dict:
    """The one variant to change, with its product and inventory item attached."""
    if args.vid:
        node = ctx.query(VARIANT_QUERY, {"id": gid.coerce(args.vid, "ProductVariant"),
                                         "locationId": location_id})["productVariant"]
        if not node:
            raise TaskError(f"No such variant: {args.vid} (or that id is not a variant).")
        _warn_if_archived(ctx, node["product"])
        return node

    product_id = (gid.coerce(args.pid, "Product") if args.pid
                  else find_product(ctx, args.name)["id"])
    product = ctx.query(PRODUCT_QUERY, {"id": product_id, "locationId": location_id,
                                        "variants": VARIANTS_PER_PRODUCT})["product"]
    if not product:
        raise TaskError(f"No such product: {args.pid} (or that id is not a product).")
    if product["variants"]["pageInfo"]["hasNextPage"]:
        raise TaskError(f"{product['title']!r} has more than {VARIANTS_PER_PRODUCT} "
                        f"variants; name the one you mean with --vid.")
    _warn_if_archived(ctx, product)

    variant = pick_variant(product, args.variant)
    return {**variant, "product": {k: product[k] for k in ("id", "title", "status")}}


def find_product(ctx, name: str) -> dict:
    """Resolve a title to one product, or refuse with the candidates listed."""
    wanted = name.strip()
    words = re.findall(r"\w+", wanted.lower())
    if not words:
        raise TaskError("NAME was empty.")

    escaped = wanted.replace("\\", "\\\\").replace('"', '\\"')
    hits = ctx.query(SEARCH_QUERY, {"q": f'title:"{escaped}"'})["products"]["nodes"]
    if not any(_same_title(h, wanted) for h in hits):
        hits = ctx.query(SEARCH_QUERY, {"q": " ".join(f"title:{w}*" for w in words)}
                         )["products"]["nodes"]
    return choose_product(ctx, wanted, hits)


def _same_title(hit: dict, wanted: str) -> bool:
    return hit["title"].strip().lower() == wanted.lower()


def choose_product(ctx, wanted: str, hits: list[dict]) -> dict:
    exact = [h for h in hits if _same_title(h, wanted)]
    if len(exact) == 1:
        return exact[0]
    # Every word must appear in the title: Shopify's prefix search also
    # matches on stems and other fields, which a person would not call a match.
    words = re.findall(r"\w+", wanted.lower())
    candidates = exact or [h for h in hits
                           if all(w in h["title"].lower() for w in words)]
    if len(candidates) == 1:
        # Not an exact match, so say what was actually picked: the preview
        # shows it too, but a --commit run writes straight after.
        ctx.log.info("%r matched %r.", wanted, candidates[0]["title"])
        return candidates[0]
    if not candidates:
        raise TaskError(f"No product titled {wanted!r}. Check the spelling, or "
                        f"use --pid.")
    lines = [f"  {gid.numeric(h['id'])}  {h['title']}"
             + (f"  ({h['status'].lower()})" if inventory.status_label(h["status"]) else "")
             for h in candidates]
    more = "\n  (search capped at 50; be more specific)" if len(hits) >= 50 and not exact else ""
    which = "products are titled" if exact else "products match"
    raise TaskError(f"{len(candidates)} {which} {wanted!r}; use --pid:\n"
                    + "\n".join(lines) + more)


def pick_variant(product: dict, wanted: str | None) -> dict:
    variants = product["variants"]["nodes"]
    if not variants:
        raise TaskError(f"{product['title']!r} has no variants.")
    if wanted is None:
        if len(variants) == 1:
            return variants[0]
        raise TaskError(f"{product['title']!r} has {len(variants)} variants; "
                        f"pick one with --variant or --vid:\n" + _variant_list(variants))

    text = wanted.strip().lower()
    exact = [v for v in variants if v["title"].strip().lower() == text]
    if len(exact) == 1:
        return exact[0]
    partial = exact or [v for v in variants if text in v["title"].lower()]
    if len(partial) == 1:
        return partial[0]
    problem = "matches more than one" if partial else "matches no"
    raise TaskError(f"--variant {wanted!r} {problem} variant of {product['title']!r}; "
                    f"use --vid:\n" + _variant_list(partial or variants))


def _variant_list(variants: list[dict]) -> str:
    return "\n".join(f"  {gid.numeric(v['id'])}  {v['title']}" for v in variants)


def _warn_if_archived(ctx, product: dict) -> None:
    if inventory.is_archived(product.get("status")):
        ctx.log.warning("%r is archived; changing its stock anyway since it was "
                        "named explicitly.", product["title"])


# ---------------------------------------------------------------------------
# Planning and writing
# ---------------------------------------------------------------------------

def plan(variant: dict, location: dict, delta: int) -> Change:
    """Turn a resolved variant into a Change, refusing anything unwritable."""
    item = variant["inventoryItem"]
    level = item.get("inventoryLevel")
    label = inventory.clean_label(variant.get("displayName")
                                  or variant["product"]["title"])
    if not item.get("tracked"):
        raise TaskError(f"{label}: inventory is not tracked, so there is no "
                        f"quantity to change. Turn on tracking in the admin first.")

    change = Change(item_id=item["id"], variant_id=variant["id"], label=label,
                    location=location,
                    before=None if level is None else inventory.available_at(level),
                    delta=delta)
    if delta < 0 and change.needs_activation:
        raise TaskError(f"{label} is not stocked at {location['name']}, so there "
                        f"is nothing to subtract.")
    if change.after < 0:
        raise TaskError(f"{label} has {change.before} available at "
                        f"{location['name']}; subtracting {-delta} would go "
                        f"below zero.")
    return change


def describe(change: Change) -> str:
    verb = "add" if change.delta > 0 else "subtract"
    return (f"{verb} {abs(change.delta)} x {change.label} at "
            f"{change.location['name']} ({change.before or 0} -> {change.after})")


def apply(ctx, change: Change, *, reason: str) -> None:
    if change.needs_activation:
        ctx.mutate(
            inventory.ACTIVATE_MUTATION,
            {"inventoryItemId": change.item_id, "locationId": change.location["id"],
             "key": str(uuid.uuid4())},
            field="inventoryActivate",
            describe=f"activate {change.label} at {change.location['name']}",
        )

    payload = ctx.mutate(
        inventory.ADJUST_MUTATION,
        {"input": {"reason": reason, "name": inventory.AVAILABLE, "changes": [{
            "inventoryItemId": change.item_id,
            "locationId": change.location["id"],
            "delta": change.delta,
            # A freshly activated level holds 0, which is what was planned on.
            "changeFromQuantity": change.before or 0,
         }]},
         "key": str(uuid.uuid4())},
        field="inventoryAdjustQuantities",
        describe=describe(change),
        # Owned here so a lost compare-and-swap gets its own explanation
        # instead of Shopify's opaque wording.
        check_errors=False,
    )
    errors = payload.get("userErrors") or []
    if any(e.get("code") == inventory.STALE_CODE for e in errors):
        raise TaskError(f"{change.label} at {change.location['name']} changed since "
                        f"it was read (a sale?); nothing was written. Re-run to "
                        f"apply the change to the new figure.")
    if errors:
        raise TaskError("; ".join(e.get("message", "?") for e in errors))


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def row(change: Change) -> dict:
    return {
        "variant_id": gid.numeric(change.variant_id),
        "label": change.label,
        "location": change.location["name"],
        "before": change.before,
        "delta": change.delta,
        "after": change.after,
        "activated": change.needs_activation,
    }


def preview(ctx, change: Change) -> None:
    if ctx.json_output:
        return
    before = inventory.NOT_ACTIVATED if change.needs_activation else change.before
    print(output.format_table([{
        "item": change.label[:58],
        "vid": gid.numeric(change.variant_id),
        "change": f"{change.delta:+d}",
        change.location["name"][:24]: f"{before} -> {change.after}",
    }]))
    if change.needs_activation:
        print(f"\n(not yet stocked at {change.location['name']}; it will be "
              f"activated there first)")
    print()
