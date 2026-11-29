#!/usr/bin/env python3
"""What share of a sales channel's products are sold out.

    ./shopify.sh channel-stock                        # Online Store
    ./shopify.sh channel-stock --json                 # for cron / a spreadsheet
    ./shopify.sh channel-stock --channel Shop

**Sold out is judged where the channel ships from**, not store-wide. By
default that is every active location that fulfils online orders (here, just
Home). A product with units only at a venue or a consignment shop shows as in
stock in the admin's total, yet the Online Store cannot sell it -- that gap was
two products on the first live run, which is why the report prints a separate
"stock elsewhere" column rather than folding it in. ``--at`` overrides the
locations, and is required for Point of Sale, which sells from whichever
register location the sale happens at.

Definitions, applied per variant and then rolled up:

  * a variant is **sold out** when its inventory is tracked, overselling is off
    (``inventoryPolicy: DENY``) and it has nothing available at the counted
    locations. An untracked or oversellable variant can always be bought, so
    it never counts as sold out;
  * a product is sold out when **every** variant is; one with some variants
    out is listed as partly sold out but counts as in stock, since a customer
    can still buy it;
  * only **active** products are counted. A draft or archived product can stay
    published to a channel but no customer sees it, so it is reported as
    excluded rather than skewing the percentage;
  * products with no tracked, non-oversellable variant are excluded from the
    percentage too (they cannot sell out) and counted separately.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from shopifylib import catalog, gid, inventory, locations as locs, output
from shopifylib.errors import TaskError
from shopifylib.task import task

DEFAULT_CHANNEL = "Online Store"

# Same shape and sizes as list-inventory's product scan, which is known to sit
# under the 1000-point cap: two connections deep, levels read separately by
# inventory.read_levels and joined locally.
PRODUCT_PAGE = 50
VARIANTS_PER_PRODUCT = 100

CHANNEL_PRODUCTS_QUERY = """
query ChannelProducts($id: ID!, $first: Int!, $after: String, $variants: Int!) {
  publication(id: $id) {
    includedProducts(first: $first, after: $after) {
      nodes {
        id
        title
        status
        variants(first: $variants) {
          nodes {
            id
            displayName
            inventoryPolicy
            inventoryItem { id tracked }
          }
          pageInfo { hasNextPage }
        }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

# Overselling allowed: the variant stays purchasable at zero or below.
CONTINUE = "CONTINUE"


@dataclass
class ProductResult:
    id: str
    title: str
    variants: int
    countable: int              # tracked, DENY variants -- the ones that can sell out
    sold_out: int               # of those, how many have nothing at the counted locations
    elsewhere: dict[str, int] = field(default_factory=dict)  # location -> units, if sold out here

    @property
    def fully_sold_out(self) -> bool:
        # Every variant must be countable and out: an untracked sibling is
        # always buyable, so the product is not sold out.
        return self.countable > 0 and self.sold_out == self.variants

    @property
    def partly_sold_out(self) -> bool:
        return 0 < self.sold_out and not self.fully_sold_out


@dataclass
class Report:
    channel: str
    locations: list[str]
    products: list[ProductResult]
    inactive: int               # published but draft/archived, excluded

    @property
    def counted(self) -> list[ProductResult]:
        return [p for p in self.products if p.countable]

    @property
    def untrackable(self) -> int:
        return sum(1 for p in self.products if not p.countable)

    @property
    def sold_out(self) -> list[ProductResult]:
        return [p for p in self.counted if p.fully_sold_out]

    @property
    def partly(self) -> list[ProductResult]:
        return [p for p in self.counted if p.partly_sold_out]

    @property
    def variant_totals(self) -> tuple[int, int]:
        return (sum(p.sold_out for p in self.counted),
                sum(p.countable for p in self.counted))


def add_arguments(parser):
    parser.add_argument("--channel", default=DEFAULT_CHANNEL, metavar="NAME",
                        help=f"sales channel (default: {DEFAULT_CHANNEL})")
    parser.add_argument("--at", metavar="LOC", action="append",
                        help="count stock only at these locations (repeatable); "
                             "default: active locations that fulfil online orders")


@task(
    name="channel-stock",
    help="Percentage of a sales channel's products that are sold out",
    scopes=["read_products", "read_inventory", "read_locations", "read_publications"],
)
def run(ctx, args):
    """Percentage of a sales channel's products that are sold out.

    Judged at the locations the channel ships from, not store-wide; lists the
    sold-out products and any stock they have elsewhere.
    """
    channels = catalog.load_channels(ctx)
    channel = _one_channel(channels, args.channel)
    known = locs.load(ctx)
    counted = _counted_locations(known, args.at, channel["name"])

    # Read every active location, not just the counted ones, so a sold-out
    # product can say where its stock actually is. Disabled locations hold no
    # records (deactivating removes them), so there is nothing to read there.
    others = [l for l in locs.active(known) if l["id"] not in {c["id"] for c in counted}]
    stock = inventory.read_levels(ctx.client, counted + others,
                                  progress_factory=output.Progress)

    progress = output.Progress(f"reading {channel['name']} products")
    nodes = []
    for node in ctx.paginate(CHANNEL_PRODUCTS_QUERY, "publication.includedProducts",
                             variables={"id": channel["id"],
                                        "variants": VARIANTS_PER_PRODUCT},
                             page_size=PRODUCT_PAGE):
        progress.tick()
        nodes.append(node)
    progress.done()

    report = build_report(ctx, channel["name"], nodes, stock,
                          counted=[l["name"] for l in counted])
    if ctx.json_output:
        output.emit_json(to_json(report))
    else:
        print_report(report)


def _one_channel(channels: list[dict], wanted: str) -> dict:
    matched, problems = catalog.resolve_channels(channels, [wanted])
    if problems:
        raise TaskError("--channel: " + problems[0])
    return matched[0]


def _counted_locations(known: list[dict], wanted: list[str] | None,
                       channel: str) -> list[dict]:
    if wanted:
        chosen = []
        for value in wanted:
            location = locs.resolve(known, value, "--at")
            if location["id"] not in {c["id"] for c in chosen}:
                chosen.append(location)
        return chosen

    if channel.lower() == "point of sale":
        # POS sells from the register's own location, which differs per sale.
        # "Fulfils online orders" says nothing about it, so guessing would
        # produce a confident wrong number.
        raise TaskError("Point of Sale sells from whichever location the register "
                        "is at; say which with --at (e.g. --at \"Market A\").")
    shipping = [l for l in known if l.get("isActive") and l.get("fulfillsOnlineOrders")]
    if not shipping:
        raise TaskError("No active location fulfils online orders, so nothing can "
                        "ship for this channel. Name locations with --at.")
    return sorted(shipping, key=locs.sort_key)


def build_report(ctx, channel: str, nodes: list[dict], stock: dict, *,
                 counted: list[str]) -> Report:
    """Classify every published product. Pure apart from logging warnings."""
    results, inactive = [], 0
    for node in nodes:
        if (node.get("status") or "").upper() != "ACTIVE":
            inactive += 1
            continue
        variants = node["variants"]
        if variants["pageInfo"]["hasNextPage"]:
            ctx.log.warning("%r has more than %d variants; judging the first %d.",
                            node["title"], VARIANTS_PER_PRODUCT, VARIANTS_PER_PRODUCT)

        countable = sold_out = 0
        elsewhere: dict[str, int] = {}
        for variant in variants["nodes"]:
            item = variant.get("inventoryItem") or {}
            if not item.get("tracked") or variant.get("inventoryPolicy") == CONTINUE:
                continue
            countable += 1
            levels = stock.get(item.get("id"), {})
            if sum(levels.get(name, 0) for name in counted) <= 0:
                sold_out += 1
                for name, qty in levels.items():
                    if name not in counted and qty > 0:
                        elsewhere[name] = elsewhere.get(name, 0) + qty

        results.append(ProductResult(
            id=node["id"], title=inventory.clean_label(node["title"]),
            variants=len(variants["nodes"]), countable=countable,
            sold_out=sold_out, elsewhere=elsewhere))

    results.sort(key=lambda p: p.title.lower())
    return Report(channel=channel, locations=counted, products=results,
                  inactive=inactive)


def _pct(part: int, whole: int) -> str:
    return f"{100 * part / whole:.1f}%" if whole else "n/a"


def _elsewhere(product: ProductResult) -> str:
    return ", ".join(f"{qty} at {name}" for name, qty in sorted(product.elsewhere.items()))


def print_report(report: Report) -> None:
    counted = report.counted
    out_variants, all_variants = report.variant_totals
    affected = report.sold_out + report.partly

    if affected:
        rows = [{
            "product": p.title[:40],
            "id": gid.numeric(p.id),
            "sold out": "all" if p.fully_sold_out else f"{p.sold_out}/{p.variants}",
            "stock elsewhere": _elsewhere(p),
        } for p in sorted(affected, key=lambda p: (not p.fully_sold_out, p.title.lower()))]
        print(output.format_table(rows))
        print()

    where = ", ".join(report.locations)
    print(f"{report.channel}, judged at {where}:")
    print(f"  {len(report.sold_out)} of {len(counted)} products sold out "
          f"({_pct(len(report.sold_out), len(counted))})")
    if report.partly:
        print(f"  {len(report.partly)} more partly sold out (some variants), "
              f"counted as in stock")
    print(f"  {out_variants} of {all_variants} variants sold out "
          f"({_pct(out_variants, all_variants)})")
    stranded = [p for p in report.sold_out if p.elsewhere]
    if stranded:
        print(f"  {len(stranded)} sold-out product(s) have stock at other "
              f"locations that {report.channel} can't sell from")
    excluded = []
    if report.inactive:
        excluded.append(f"{report.inactive} draft/archived")
    if report.untrackable:
        excluded.append(f"{report.untrackable} untracked or oversellable")
    if excluded:
        print(f"  not counted: {', '.join(excluded)}")


def to_json(report: Report) -> dict:
    out_variants, all_variants = report.variant_totals
    counted = report.counted
    return {
        "channel": report.channel,
        "locations": report.locations,
        "products": {"counted": len(counted), "sold_out": len(report.sold_out),
                     "partly_sold_out": len(report.partly),
                     "percent_sold_out": round(100 * len(report.sold_out) / len(counted), 1)
                     if counted else None},
        "variants": {"counted": all_variants, "sold_out": out_variants,
                     "percent_sold_out": round(100 * out_variants / all_variants, 1)
                     if all_variants else None},
        "excluded": {"inactive": report.inactive, "untrackable": report.untrackable},
        "sold_out": [{"id": p.id, "title": p.title,
                      "fully": p.fully_sold_out,
                      "variants_sold_out": p.sold_out, "variants": p.variants,
                      "elsewhere": p.elsewhere}
                     for p in report.sold_out + report.partly],
    }
