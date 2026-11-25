"""Connect the template's relations with a graph search over the schema graph.

The template only lists relations (judged from table cards); the keys and the
paths come from the database.  This module answers one question: *can these
relations be connected, and how* - using the declared foreign keys of the
stage-1 summary (``graph.edges``) as an undirected graph.

Rules implemented here:

* **any connected graph** - a path may pass through tables the template did not
  list (they become *bridges* and are added to the FROM);
* **drop what cannot be reached** - a relation whose connected component has no
  overlap with the first relation's component is dropped, not fatal;
* the join kind of a relation comes from the template (``"join"``), a relation
  the template did not describe (bridge) gets ``default_kind``.

Shortest paths keep the number of bridges minimal; ties break on table name so
plans are reproducible.
"""

from __future__ import annotations

import collections

__all__ = ["build_graph", "components", "resolve_joins"]


def build_graph(db: dict) -> dict[str, dict[str, list[list[tuple[str, str]]]]]:
    """Undirected adjacency, one entry per declared foreign-key constraint.

    ``graph[a][b] = [[(col_a, col_b), ...], ...]`` - the inner list is one FK's
    column pairs (usually one; two or more means a composite key).  Keeping the
    constraints apart matters: two tables can be linked by *several* independent
    FKs (``Match`` has 22 FKs to ``Player``), and those are alternatives, never a
    conjunction.
    """
    graph: dict[str, dict[str, list[list[tuple[str, str]]]]] = {}
    for edge in (db.get("graph") or {}).get("edges") or []:
        child, parent = edge.get("from"), edge.get("to")
        if not child or not parent:
            continue
        pairs = [tuple(p) for p in edge.get("pairs") or [] if len(p) == 2]
        if not pairs:
            continue
        forward = graph.setdefault(child, {}).setdefault(parent, [])
        if list(pairs) not in [[list(p) for p in c] for c in forward]:
            forward.append(list(pairs))
        backward = graph.setdefault(parent, {}).setdefault(child, [])
        reversed_pairs = [(parent_col, child_col) for child_col, parent_col in pairs]
        if [list(p) for p in reversed_pairs] not in [[list(p) for p in c] for c in backward]:
            backward.append(reversed_pairs)
    return graph


def components(nodes: list[str],
               graph: dict[str, dict]) -> dict[str, int]:
    """Connected-component id per node (isolated nodes get their own)."""
    component: dict[str, int] = {}
    current = 0
    for start in nodes:
        if start in component:
            continue
        queue = collections.deque([start])
        component[start] = current
        while queue:
            node = queue.popleft()
            for neighbour in graph.get(node, {}):
                if neighbour not in component:
                    component[neighbour] = current
                    queue.append(neighbour)
        current += 1
    return component


def _shortest_path(graph: dict, start: str, goal: str,
                   allowed: set[str] | None = None) -> list[str] | None:
    """BFS path ``start -> goal``; ``allowed`` restricts the visited tables."""
    if start == goal:
        return [start]
    queue = collections.deque([[start]])
    seen = {start}
    while queue:
        path = queue.popleft()
        for neighbour in sorted(graph.get(path[-1], {})):
            if neighbour in seen:
                continue
            if allowed is not None and neighbour not in allowed and neighbour != goal:
                continue
            if neighbour == goal:
                return path + [neighbour]
            seen.add(neighbour)
            queue.append(path + [neighbour])
    return None


def _pick_constraint(constraints: list[list[tuple[str, str]]],
                     preferred: object = None) -> list[tuple[str, str]]:
    """One FK constraint out of several alternatives for the same table pair.

    Deterministic: the first declared constraint wins (composite keys stay whole).
    """
    if not constraints:
        return []
    return constraints[0]


def resolve_joins(tables: list[str], kinds: list[str | None], db: dict,
                  default_kind: str = "INNER", max_bridges: int = 4) -> dict:
    """Plan the FROM of one query block.

    Returns ``{"ok", "problems", "plan", "tables", "bases", "bridges",
    "dropped", "reordered"}``.  ``plan`` is a list of attachment steps in the
    order they must be applied (each step joins ``right_table`` onto the
    already-built left side).
    """
    if not tables:
        return {"ok": False, "problems": ["empty FROM list"], "plan": [],
                "tables": [], "bases": [], "bridges": [], "dropped": [],
                "reordered": False}

    graph = build_graph(db)
    masters = list(dict.fromkeys(tables))            # dedupe, keep order
    comp = components(masters, graph)

    base = masters[0]
    main_component = comp[base]
    dropped = [t for t in masters[1:] if comp[t] != main_component]
    kept = [t for t in masters if comp[t] == main_component]

    kinds_by_table = {t: (kinds[i] if i < len(kinds) else None)
                      for i, t in enumerate(tables)}
    plan: list[dict] = []
    bridges: list[str] = []
    problems: list[str] = []
    placed = {base}

    for table in kept[1:]:
        path = _shortest_path(graph, table, base) or _shortest_path(graph, base, table)
        if path is None:                              # cannot happen in one component
            dropped.append(table)
            continue
        if path[0] != base:
            path = list(reversed(path))               # walk from the placed side
        for near, far in zip(path, path[1:]):
            if far in placed:
                continue
            if far not in kept and far not in bridges:
                if len(bridges) >= max_bridges:
                    problems.append(f"connecting {table} needs more than "
                                    f"{max_bridges} bridge tables")
                    break
                bridges.append(far)
            pairs = _pick_constraint(graph[near][far], preferred=kinds_by_table.get(far))
            kind = str(kinds_by_table.get(far) or default_kind).upper()
            if far == base:
                kind = "INNER"                        # the base cannot be re-joined
            plan.append({"left_table": near, "right_table": far, "kind": kind,
                         "pairs": [[col_far, col_near] for col_near, col_far in pairs],
                         "bridge": far not in kinds_by_table})
            placed.add(far)

    # the first relation is the base; it is not "joined" onto anything
    plan = [step for step in plan if step["right_table"] != base]
    ok = bool(placed) and not problems
    return {"ok": ok, "problems": problems, "plan": plan, "tables": kept,
            "base": base, "bridges": bridges, "dropped": dropped,
            "reordered": [t for t in kept] != kept}
