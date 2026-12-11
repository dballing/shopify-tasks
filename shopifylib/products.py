#!/usr/bin/env python3
"""Finding a product by the title a person types.

An exact title (case-insensitive) wins. Failing that, titles containing every
word given are candidates: a single one is accepted and its full title logged,
several are refused with their ids listed. Two searches, because Shopify's
quoted ``title:"..."`` only matches whole titles ("Amber Spacer" does not find
"Amber Spacer 15", verified on dev), while per-word prefix terms find partial
names but rank the exact one nowhere in particular.
"""
from __future__ import annotations

import re

from . import gid, inventory
from .errors import TaskError

# Run twice: a quoted whole-title search, then per-word prefix terms. Shopify's
# search is fuzzier than either looks, so the real matching happens locally.
SEARCH_QUERY = """
query FindProduct($q: String!) {
  products(first: 50, query: $q) {
    nodes { id title status }
  }
}
"""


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
    """One variant of a product: the only one, or the one ``--variant`` names
    (its option value, exact or unique substring). Refuses with the ids listed
    rather than guessing, since every caller is about to write to it."""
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
