"""Flatten every FROM clause into a plain list of relations.

The parser builds a ``Join`` tree, which encodes *how* relations are connected
(``ON`` / ``USING`` / ``NATURAL`` predicates and their keys).  That is exactly the
part a schema-free query template must not carry: the connection keys are a
property of the target database, not of the question.  So before an AST is stored
or slotted, each ``Select.from`` is rewritten into a **relation list**:

    FROM a JOIN b ON a.x = b.y LEFT JOIN c ON ...
    ->  [Table(a), Table(b, join="INNER"), Table(c, join="LEFT")]

List order is the accumulation order of a left-deep plan, and only the join
*kind* survives (``INNER`` is the default, so the first relation carries no
``join`` field).  Join predicates are dropped; ``flatten_from`` reports how many
predicates and how many literals inside them were dropped so the fidelity audit
can account for them instead of treating them as losses.

A comma-separated FROM (``a, b JOIN c``) is flattened to the same list: commas
become ``INNER`` items, which is equivalent for inner joins and for outer joins
whose ``ON`` cannot reference the outer relation anyway.
"""

from __future__ import annotations

__all__ = ["flatten_from", "iter_selects", "JOIN_KINDS"]

JOIN_KINDS = ("INNER", "LEFT", "RIGHT", "FULL", "CROSS")
_LITERAL_KINDS = ("string", "number")


def iter_selects(node):
    """Yield every ``Select`` node reachable from ``node``."""
    if isinstance(node, dict):
        if node.get("type") == "Select":
            yield node
        for value in node.values():
            yield from iter_selects(value)
    elif isinstance(node, list):
        for value in node:
            yield from iter_selects(value)


def _count_literals(node) -> int:
    if isinstance(node, dict):
        if node.get("type") in ("Literal", "TypedLiteral") and \
                (node.get("type") == "TypedLiteral"
                 or node.get("kind") in _LITERAL_KINDS):
            return 1
        return sum(_count_literals(v) for v in node.values())
    if isinstance(node, list):
        return sum(_count_literals(v) for v in node)
    return 0


def flatten_from(ast: dict) -> dict:
    """Rewrite ``Select.from`` in place; return the dropped-predicate statistics."""
    stats = {"predicates": 0, "literals": 0, "kinds": {}, "commas": 0}

    def flatten_item(item, out: list, kind: str | None) -> None:
        if isinstance(item, dict) and item.get("type") == "Join":
            flatten_item(item.get("left"), out, kind)
            if item.get("on") is not None or item.get("using") or item.get("natural"):
                stats["predicates"] += 1
                stats["literals"] += _count_literals(item.get("on"))
            join_kind = str(item.get("kind") or "INNER").upper()
            stats["kinds"][join_kind] = stats["kinds"].get(join_kind, 0) + 1
            flatten_item(item.get("right"), out, join_kind)
            return
        if not isinstance(item, dict):
            return
        item.pop("on", None)
        item.pop("using", None)
        item.pop("natural", None)
        if kind:
            item["join"] = kind
        else:
            item.pop("join", None)
        out.append(item)

    for select in iter_selects(ast):
        items = select.get("from")
        if not items:
            continue
        flat: list = []
        for index, item in enumerate(items):
            if index:
                stats["commas"] += 1
            flatten_item(item, flat, None if index == 0 else "INNER")
        select["from"] = flat
    return stats
