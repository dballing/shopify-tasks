#!/usr/bin/env python3
"""Add a variant to an existing product, converting a single-variant one.

    ./shopify.sh add-variant "Coral Candy" --option Style \\
        --default-variant-name "Type A" --variant-name "Type B" --retail 20
    ./shopify.sh add-variant --pid 123 --variant-name "Type C" --retail 22 \\
        --consignment 30 --stock Home=2 --commit

**Converting.** A single-variant product has one hidden option, "Title",
valued "Default Title". Adding a variant to it needs a real option name
(``--option``, e.g. Style) and a name for the existing variant
(``--default-variant-name``); otherwise POS and the storefront would show
"Title: Type A". Both flags are refused on a product that already has
variants, where the new value simply joins the existing option.

**The trap this task exists to avoid.** ``productVariantsBulkCreate``'s default
strategy *deletes* the standalone "Default Title" variant when it creates a
new one (Shopify's own schema description, read on dev). That variant holds
the stock, the sales history and the price metafields. So the existing
option and value are renamed first with ``productOptionUpdate`` (which keeps
the variant's id and everything attached to it), and the create passes
``PRESERVE_STANDALONE_VARIANT`` explicitly as well -- either alone would do;
losing the variant is not a mistake worth one safeguard.

**The new variant** gets ``--retail`` as its price and ``custom.retail_price``
(and ``--consignment`` as ``custom.consignment_price``) in the same write, so
the price record is in step from the start. It copies tracking, shipping,
taxable and the out-of-stock policy from the existing variant, and is
stocked only where ``--stock`` says -- or, with no ``--stock``, at the
default location with 0 (Shopify's choice, verified on dev).

Afterwards the product is read back: the original variant must still be
there (renamed, when converting) and the new one must show its price.
"""
from __future__ import annotations

from shopifylib import gid, inventory, locations, metafields, output, pricing
from shopifylib.errors import TaskError
from shopifylib.products import find_product
from shopifylib.task import task
from tasks.new_item import parse_stocks

# Beyond this the product isn't read whole, and a duplicate-name check over
# a partial list would be a guess.
VARIANTS_PER_PRODUCT = 100

# Option and value ids are what productOptionUpdate takes. options is a plain
# list, not a connection, so this stays one connection deep.
PRODUCT_QUERY = """
query AddVariantProduct($id: ID!, $variants: Int!) {
  product(id: $id) {
    id title status
    options { id name optionValues { id name } }
    variants(first: $variants) {
      nodes {
        id title price taxable inventoryPolicy
        inventoryItem { tracked requiresShipping }
      }
      pageInfo { hasNextPage }
    }
  }
}
"""

OPTION_UPDATE = """
mutation RenameOption($productId: ID!, $option: OptionUpdateInput!,
                      $values: [OptionValueUpdateInput!]) {
  productOptionUpdate(productId: $productId, option: $option,
                      optionValuesToUpdate: $values) {
    product { id }
    userErrors { field message code }
  }
}
"""

# PRESERVE_STANDALONE_VARIANT is load-bearing; see the module docstring.
CREATE = """
mutation AddVariant($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
  productVariantsBulkCreate(productId: $productId, variants: $variants,
                            strategy: PRESERVE_STANDALONE_VARIANT) {
    productVariants { id title price }
    userErrors { field message code }
  }
}
"""


def add_arguments(parser):
    parser.add_argument("name", nargs="?", metavar="NAME",
                        help="product title: exact, or words that pick out just one")
    parser.add_argument("--pid", help="product id instead of NAME")
    parser.add_argument("--variant-name", required=True, metavar="VALUE",
                        help="the new variant's option value, e.g. \"Type B\"")
    parser.add_argument("--retail", required=True, metavar="AMOUNT",
                        help="the new variant's price (and custom.retail_price)")
    parser.add_argument("--consignment", metavar="AMOUNT",
                        help="the new variant's custom.consignment_price")
    parser.add_argument("--option", metavar="NAME",
                        help="converting a single-variant product: the option's "
                             "name, e.g. Style (replaces Shopify's hidden 'Title')")
    parser.add_argument("--default-variant-name", metavar="VALUE",
                        help="converting a single-variant product: the existing "
                             "variant's new name, e.g. \"Type A\"")
    parser.add_argument("--stock", action="append", metavar="LOCATION=QTY",
                        help="stock the new variant here (repeatable); =0 "
                             "activates it empty")


@task(
    name="add-variant",
    help="Add a variant to a product, converting a single-variant one",
    writes=True,
    scopes=["read_products", "write_products", "read_inventory", "write_inventory",
            "read_locations"],
)
def run(ctx, args):
    """Add a variant to a product, converting a single-variant one.

    Converting needs --option and --default-variant-name. The existing
    variant is renamed, never replaced.
    """
    if bool(args.name) == bool(args.pid):
        ctx.fail("Name the product with exactly one of NAME or --pid.")
    retail = _amount(args.retail, "--retail")
    consignment = _amount(args.consignment, "--consignment") if args.consignment else None
    stock_specs, problems = parse_stocks(args.stock or [], has_variants=False)
    pricing.refuse(problems, heading="Nothing was changed:")

    pid = gid.coerce(args.pid, "Product") if args.pid else find_product(ctx, args.name)["id"]
    product = read_product(ctx, pid)
    plan = make_plan(product, args)
    stock = resolve_stock(ctx, stock_specs) if stock_specs else []
    currency = metafields.shop_currency(ctx)       # every read before any write

    preview(ctx, product, plan, retail, consignment, stock)

    if plan["rename"]:
        ctx.mutate(OPTION_UPDATE, rename_variables(product, plan),
                   field="productOptionUpdate",
                   describe=f"rename {product['title']!r}'s option to "
                            f"{plan['option']}: {plan['rename']}")
    try:
        created = ctx.mutate(
            CREATE, {"productId": product["id"], "variants": [variant_input(
                product, plan, retail, consignment, stock, currency)]},
            field="productVariantsBulkCreate",
            describe=f"add {plan['option']}: {plan['new_value']} to "
                     f"{product['title']!r} at {pricing.format_money(retail)}")
    except Exception:
        if plan["rename"] and not ctx.dry_run:
            # Harmless, but the next run must be told: the product is no
            # longer single-variant, so the convert flags would be refused.
            ctx.log.error("The rename went through: %r now has one variant, "
                          "%s: %s, unchanged otherwise. Fix the error below and "
                          "re-run WITHOUT --option and --default-variant-name.",
                          product["title"], plan["option"], plan["rename"])
        raise

    if ctx.dry_run:
        return 0
    new_id = ((created.get("productVariants") or [{}])[0]).get("id")
    verify(read_product(ctx, pid), product, plan, new_id, retail)

    if ctx.json_output:
        output.emit_json({"product_id": gid.numeric(product["id"]),
                          "variant_id": gid.numeric(new_id), "option": plan["option"],
                          "variant": args.variant_name,
                          "renamed_existing_to": plan["rename"],
                          "retail_price": pricing.format_money(retail)})
    else:
        print(f"Added {args.variant_name!r} (vid {gid.numeric(new_id)}) to "
              f"{product['title']!r}.")
    return 0


def _amount(text, flag):
    try:
        return pricing.parse_price_arg(text)
    except TaskError:
        raise TaskError(f"{flag} {text!r}: give a positive amount with at most "
                        f"two decimal places.") from None


# ---------------------------------------------------------------------------
# Planning (reads only)
# ---------------------------------------------------------------------------

def read_product(ctx, pid: str) -> dict:
    product = ctx.query(PRODUCT_QUERY, {"id": pid, "variants": VARIANTS_PER_PRODUCT})["product"]
    if not product:
        raise TaskError(f"No such product: {gid.numeric(pid)} (or that id is not a product).")
    return product


def is_standalone(product: dict) -> bool:
    """One variant under Shopify's hidden Title / Default Title option."""
    options, variants = product["options"], product["variants"]["nodes"]
    return (len(options) == 1 and options[0]["name"] == inventory.DEFAULT_OPTION
            and len(variants) == 1
            and variants[0]["title"] == inventory.DEFAULT_OPTION_VALUE)


def make_plan(product: dict, args) -> dict:
    """What to rename and which option the new value joins; refuses bad input.

    Every refusal here happens before any write.
    """
    title = product["title"]
    if product["variants"]["pageInfo"]["hasNextPage"]:
        raise TaskError(f"{title!r} has more than {VARIANTS_PER_PRODUCT} variants.")
    if len(product["options"]) > 1:
        raise TaskError(f"{title!r} has {len(product['options'])} options "
                        f"({', '.join(o['name'] for o in product['options'])}); this "
                        f"task only handles single-option products.")
    new_value = args.variant_name.strip()
    if not new_value:
        raise TaskError("--variant-name is empty.")

    if is_standalone(product):
        missing = [f for f, v in (("--option", args.option),
                                  ("--default-variant-name", args.default_variant_name))
                   if not (v or "").strip()]
        if missing:
            raise TaskError(f"{title!r} is a single-variant product; converting it "
                            f"needs {' and '.join(missing)} (e.g. --option Style "
                            f"--default-variant-name \"Type A\").")
        option, existing = args.option.strip(), args.default_variant_name.strip()
        if existing.lower() == new_value.lower():
            raise TaskError(f"--default-variant-name and --variant-name are both "
                            f"{new_value!r}.")
        if option.lower() == inventory.DEFAULT_OPTION.lower():
            raise TaskError(f"--option {option!r} is Shopify's placeholder name; "
                            f"pick a real one (Style, Size, Metal...).")
        return {"option": option, "rename": existing, "new_value": new_value}

    given = [f for f, v in (("--option", args.option),
                            ("--default-variant-name", args.default_variant_name)) if v]
    if given:
        raise TaskError(f"{title!r} already has variants under its "
                        f"{product['options'][0]['name']!r} option; drop "
                        f"{' and '.join(given)}.")
    option = product["options"][0]
    values = [v["name"] for v in option["optionValues"]]
    if new_value.lower() in (v.lower() for v in values):
        raise TaskError(f"{title!r} already has a {option['name']} variant "
                        f"{new_value!r}.")
    return {"option": option["name"], "rename": None, "new_value": new_value}


def resolve_stock(ctx, specs) -> list[tuple[dict, int]]:
    known = locations.load(ctx)
    resolved, problems = [], []
    for spec in specs:
        try:
            location = locations.resolve(known, spec.location, "--stock")
        except TaskError as exc:
            problems.append(str(exc))
            continue
        if not location.get("isActive", True):
            problems.append(f"--stock {spec.text!r}: {location['name']!r} is disabled. "
                            f"Run enable-location first.")
        elif any(location["id"] == l["id"] for l, _ in resolved):
            problems.append(f"--stock {spec.text!r}: {location['name']!r} is given twice.")
        else:
            resolved.append((location, spec.quantity))
    pricing.refuse(problems, heading="Nothing was changed:")
    return resolved


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def rename_variables(product: dict, plan: dict) -> dict:
    option = product["options"][0]
    [value] = option["optionValues"]
    return {"productId": product["id"],
            "option": {"id": option["id"], "name": plan["option"]},
            "values": [{"id": value["id"], "name": plan["rename"]}]}


def variant_input(product, plan, retail, consignment, stock, currency) -> dict:
    """The new variant, settings copied from the existing first variant."""
    model = product["variants"]["nodes"][0]
    item = model.get("inventoryItem") or {}
    fields = [{"namespace": pricing.NAMESPACE, "key": pricing.RETAIL_KEY, "type": "money",
               "value": metafields.money_value(retail, currency)}]
    if consignment is not None:
        fields.append({"namespace": pricing.NAMESPACE, "key": pricing.CONSIGNMENT_KEY,
                       "type": "money",
                       "value": metafields.money_value(consignment, currency)})
    return {
        "optionValues": [{"optionName": plan["option"], "name": plan["new_value"]}],
        "price": pricing.format_money(retail),
        "compareAtPrice": None,
        "taxable": model.get("taxable", True),
        "inventoryPolicy": model.get("inventoryPolicy") or "DENY",
        "inventoryItem": {"tracked": item.get("tracked", True),
                          "requiresShipping": item.get("requiresShipping", True)},
        # InventoryLevelInput, not productSet's quantity shape: just location and
        # availableQuantity (a first live run sent productSet's and was refused).
        "inventoryQuantities": [{"locationId": loc["id"], "availableQuantity": qty}
                                for loc, qty in stock],
        "metafields": fields,
    }


def verify(after: dict, before: dict, plan: dict, new_id: str | None, retail) -> None:
    """The original variant survived (renamed if converting); the new one is priced."""
    original = before["variants"]["nodes"][0]
    by_id = {v["id"]: v for v in after["variants"]["nodes"]}
    problems = []
    kept = by_id.get(original["id"])
    if kept is None:
        problems.append(f"the original variant (vid {gid.numeric(original['id'])}) is "
                        f"gone -- check its stock and price metafields")
    elif plan["rename"] and kept["title"] != plan["rename"]:
        problems.append(f"the original variant is titled {kept['title']!r}, "
                        f"expected {plan['rename']!r}")
    new = by_id.get(new_id) if new_id else None
    if new is None:
        problems.append("the new variant was not found after creating it")
    elif pricing.parse_money(new["price"]) != retail:
        problems.append(f"the new variant shows {new['price']}, expected "
                        f"{pricing.format_money(retail)}")
    if len(after["variants"]["nodes"]) != len(before["variants"]["nodes"]) + 1:
        problems.append(f"{len(after['variants']['nodes'])} variants afterwards, "
                        f"expected {len(before['variants']['nodes']) + 1}")
    if problems:
        raise TaskError(f"{before['title']!r} after adding the variant:\n"
                        + "\n".join(f"  {p}" for p in problems))


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def preview(ctx, product, plan, retail, consignment, stock) -> None:
    if ctx.json_output:
        return
    rows = []
    for variant in product["variants"]["nodes"]:
        name = plan["rename"] if plan["rename"] else variant["title"]
        rows.append({plan["option"]: name, "price": variant["price"],
                     "": "renamed from Default Title" if plan["rename"] else ""})
    rows.append({plan["option"]: plan["new_value"], "price": pricing.format_money(retail),
                 "": "new" + (f", consignment {pricing.format_money(consignment)}"
                              if consignment is not None else "")})
    print(f"{product['title']}")
    print(output.format_table(rows))
    where = ", ".join(f"{loc['name']}={qty}" for loc, qty in stock)
    # Verified on dev: with no inventoryQuantities, productVariantsBulkCreate
    # activates the variant at the default location with 0, as productSet does.
    print(f"\nNew variant stocked at: {where or 'no --stock given: Shopify activates it at the default location with 0'}\n")
