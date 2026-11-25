"""Turn a flat FROM relation list into a left-deep join chain with real keys.

The template never says how to connect its relations; ``resolve_joins`` derives
that from the schema graph (shortest paths, bridges allowed) and this module
writes the result back into the AST as ordinary ``Join`` nodes with concrete
``a.col = b.col`` predicates, so ``fill`` and ``render`` keep working unchanged.

Every relation of every ``Select`` is handled, including those inside subqueries
and CTEs.  Aliases are assigned here (``t1..tn`` per SELECT, keeping the ones the
template already carries) because the predicates must reference them.

Relations the graph cannot reach are dropped from the FROM list and reported in
``dropped``; bridges (tables the template did not list but the path needs) are
added as plain ``Table`` nodes, so the final FROM is always a connected tree.
"""

from __future__ import annotations

import copy

from .joincheck import resolve_joins

__all__ = ["attach_joins", "table_slot_name"]


def table_slot_name(item: dict, table_bindings: dict) -> str | None:
    """Resolve a FROM item's TABLE slot to a table name."""
    name = item.get("name") or {}
    if isinstance(name, dict) and name.get("type") == "Slot":
        sid = name.get("sid")
        if sid in table_bindings:
            return table_bindings[sid]
        return table_bindings.get(str(sid))
    parts = name.get("parts") or []
    return parts[0] if parts else None


def _column(alias: str, name: str) -> dict:
    return {"type": "Column", "parts": [alias, name]}


def _equality(predicate: dict | None, left: dict, right: dict) -> dict:
    """One ``left = right`` predicate; composite keys are AND-ed together."""
    pair = {"type": "BinaryOp", "op": "=", "l": left, "r": right}
    if predicate is None:
        return pair
    return {"type": "Logical", "op": "AND", "l": predicate, "r": pair}


def _bridge_node(table: str) -> dict:
    return {"type": "Table", "name": {"parts": [table]}, "alias": None,
            "_bridge": True}


def attach_joins(template: dict, table_bindings: dict, db: dict,
                 default_kind: str = "INNER", max_bridges: int = 4) -> dict:
    """Rewrite every multi-relation FROM in ``template`` into a join chain.

    Returns ``{"ok", "problems", "plans", "template", "dropped", "bridges"}``; the
    returned template always has a connected FROM (unreachable relations removed).
    """
    work = copy.deepcopy(template)
    plans: list[dict] = []
    problems: list[str] = []
    dropped_all: list[str] = []
    bridges_all: list[str] = []

    def walk(node, path: str) -> None:
        if isinstance(node, dict):
            if node.get("type") == "Select":
                _rewrite_from(node, path)
            for key, value in node.items():
                walk(value, f"{path}.{key}" if path else key)
        elif isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, f"{path}[{index}]")

    def _rewrite_from(select: dict, path: str) -> None:
        items = select.get("from") or []
        if not items:
            return
        names = [table_slot_name(item, table_bindings) for item in items]
        if any(name is None for name in names):
            problems.append(f"{path}: a FROM item has no bound table")
            return

        # the same relation listed twice cannot be told apart by the linkage data
        kept_items, kept_names, duplicates = [], [], []
        seen: set[str] = set()
        for item, name in zip(items, names):
            if name in seen:
                duplicates.append(name)
                continue
            seen.add(name)
            kept_items.append(item)
            kept_names.append(name)

        kinds = [item.get("join") for item in kept_items]
        plan = resolve_joins(kept_names, kinds, db, default_kind=default_kind,
                             max_bridges=max_bridges)
        plan["dropped_duplicates"] = duplicates
        plans.append({"path": path, **plan})
        if not plan["ok"]:
            problems.extend(f"{path}: {p}" for p in plan["problems"])
            return
        dropped_all.extend(plan["dropped"])
        bridges_all.extend(plan["bridges"])

        if len(kept_items) < 2:
            select["from"] = [kept_items[0]] if kept_items else []
            return

        # nodes: every surviving relation, plus the bridges the path needs
        nodes: dict[str, dict] = {name: item for item, name in zip(kept_items, kept_names)}
        for bridge in plan["bridges"]:
            nodes.setdefault(bridge, _bridge_node(bridge))
        for table in plan["dropped"]:
            nodes.pop(table, None)

        # stable aliases: template order first, bridges afterwards
        order = [n for n in kept_names if n in nodes] + \
                [b for b in plan["bridges"] if b in nodes]
        aliases: dict[str, str] = {}
        used: set[str] = set()
        for table in order:
            alias = nodes[table].get("alias")
            if not alias or alias in used:
                alias = f"t{len(used) + 1}"
                while alias in used:
                    alias = f"t{len(used) + 2}"
            nodes[table]["alias"] = alias
            used.add(alias)
            aliases[table] = alias

        chain = nodes[plan["base"]]
        for step in plan["plan"]:
            target = step["right_table"]
            node = nodes.get(target)
            if node is None:                      # dropped mid-flight: skip the step
                continue
            predicate = None
            for column_right, column_left in step["pairs"]:
                predicate = _equality(predicate,
                                      _column(aliases[step["left_table"]], column_left),
                                      _column(aliases[target], column_right))
            chain = {"type": "Join", "kind": step["kind"], "left": chain,
                     "right": node, "on": predicate}
            node.pop("join", None)
        select["from"] = [chain]

    walk(work, "")

    def clean(node):
        if isinstance(node, dict):
            node.pop("_table", None)
            node.pop("_bridge", None)
            for value in node.values():
                clean(value)
        elif isinstance(node, list):
            for value in node:
                clean(value)

    clean(work)
    return {"ok": not problems, "problems": problems, "plans": plans,
            "template": work, "dropped": dropped_all, "bridges": bridges_all}
