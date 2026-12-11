#!/usr/bin/env python3
"""Metafield plumbing: definitions, batched writes and deletes, money values.

Generic on purpose. What the fields *mean* belongs to the vocabulary module
that owns them (the price fields live in ``pricing``); this module only knows
how Shopify stores and accepts them.
"""
from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation

from .errors import TaskError

# metafieldsSet and metafieldsDelete both take at most 25 entries per call.
BATCH = 25

DEFINITIONS_QUERY = """
query Definitions($ownerType: MetafieldOwnerType!, $namespace: String!, $first: Int!) {
  metafieldDefinitions(first: $first, ownerType: $ownerType, namespace: $namespace) {
    nodes { id key type { name } }
  }
}
"""

# pin: true is what makes a definition show on the admin page beside the
# record. An unpinned one is reachable only through "show all", which defeats
# a house rule of editing the metafields alongside the price.
DEFINITION_CREATE = """
mutation Define($definition: MetafieldDefinitionInput!) {
  metafieldDefinitionCreate(definition: $definition) {
    createdDefinition { id key }
    userErrors { field message code }
  }
}
"""

SET_MUTATION = """
mutation SetMetafields($metafields: [MetafieldsSetInput!]!) {
  metafieldsSet(metafields: $metafields) {
    metafields { id namespace key value }
    userErrors { field message code }
  }
}
"""

DELETE_MUTATION = """
mutation DeleteMetafields($metafields: [MetafieldIdentifierInput!]!) {
  metafieldsDelete(metafields: $metafields) {
    deletedMetafields { ownerId namespace key }
    userErrors { field message }
  }
}
"""

CURRENCY_QUERY = "query Currency { shop { currencyCode } }"


def shop_currency(ctx) -> str:
    return ctx.query(CURRENCY_QUERY)["shop"]["currencyCode"]


# ---------------------------------------------------------------------------
# Money values
# ---------------------------------------------------------------------------

_CENT = Decimal("0.01")


def money_value(amount: Decimal, currency: str) -> str:
    """A ``money`` metafield's value: JSON, amount as a two-place string."""
    return json.dumps({"amount": str(amount.quantize(_CENT)),
                       "currency_code": currency})


def parse_money_value(value: str | None) -> Decimal | None:
    """The amount in a ``money`` metafield's JSON value; None when unset.

    Raises rather than returning None for a malformed value: every caller
    treats None as "not set", and a garbled price read as unset would be
    silently replaced by whatever the caller derives instead.
    """
    if not value:
        return None
    try:
        return Decimal(str(json.loads(value)["amount"]))
    except (ValueError, KeyError, TypeError, InvalidOperation):
        raise TaskError(f"Unreadable money metafield value: {value!r}") from None


# ---------------------------------------------------------------------------
# Definitions
# ---------------------------------------------------------------------------

def missing_definitions(ctx, definitions: list[dict], *, owner_type: str,
                        namespace: str) -> list[dict]:
    """Which of ``definitions`` don't exist yet. A same-key clash is refused.

    Each definition is ``{key, name, type, description}``. A key that exists
    with a different type is an error, not something to paper over: values
    written as one type are rejected by a definition of another.
    """
    nodes = ctx.query(DEFINITIONS_QUERY, {"ownerType": owner_type,
                                          "namespace": namespace,
                                          "first": 100}
                      )["metafieldDefinitions"]["nodes"]
    existing = {n["key"]: n["type"]["name"] for n in nodes}
    clashes = [f"{namespace}.{d['key']} exists as {existing[d['key']]}, "
               f"not {d['type']}"
               for d in definitions
               if d["key"] in existing and existing[d["key"]] != d["type"]]
    if clashes:
        raise TaskError("Metafield definitions clash:\n"
                        + "\n".join(f"  {c}" for c in clashes))
    return [d for d in definitions if d["key"] not in existing]


def create_definitions(ctx, definitions: list[dict], *, owner_type: str,
                       namespace: str) -> None:
    for d in definitions:
        ctx.mutate(DEFINITION_CREATE, {"definition": {
            "namespace": namespace, "key": d["key"], "name": d["name"],
            "type": d["type"], "description": d.get("description", ""),
            "ownerType": owner_type, "pin": True,
        }}, field="metafieldDefinitionCreate",
            describe=f"define {namespace}.{d['key']} ({d['type']}) on {owner_type}")


# ---------------------------------------------------------------------------
# Values
# ---------------------------------------------------------------------------

def set_values(ctx, entries: list[dict], *, describe: str) -> None:
    """Write MetafieldsSetInput entries, 25 at a time."""
    for start in range(0, len(entries), BATCH):
        batch = entries[start:start + BATCH]
        ctx.mutate(SET_MUTATION, {"metafields": batch}, field="metafieldsSet",
                   describe=f"{describe} ({len(batch)} value(s))")


def delete_values(ctx, identifiers: list[dict], *, describe: str) -> None:
    """Delete metafields by ``{ownerId, namespace, key}``, 25 at a time."""
    for start in range(0, len(identifiers), BATCH):
        batch = identifiers[start:start + BATCH]
        ctx.mutate(DELETE_MUTATION, {"metafields": batch}, field="metafieldsDelete",
                   describe=f"{describe} ({len(batch)} value(s))")
