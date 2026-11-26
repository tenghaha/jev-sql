"""Compact schema graph for the EM loop: tables, columns, join edges, bridges.

Only reads the stage-1 artifacts (``db_summary`` cards + column schema); the
graph itself comes from ``joincheck.build_graph``, so the loop and the earlier
experiments see the same foreign-key facts.
"""

from __future__ import annotations

from .joincheck import _shortest_path, build_graph

__all__ = ["adjacency", "closure", "build_view", "column_index"]


def adjacency(summary_db: dict) -> dict:
    """Undirected table graph, one entry per declared foreign-key constraint."""
    return build_graph(summary_db)


def column_index(schema_db: dict) -> dict[str, dict[str, dict]]:
    """``{table_lower: {column_lower: column}}`` for identifier validation."""
    return {str(t.get("name", "")).casefold():
            {str(c.get("name", "")).casefold(): c for c in t.get("columns") or []}
            for t in schema_db.get("tables") or []}


def closure(graph: dict, tables: list[str], max_bridges: int = 4) -> dict:
    """Add the shortest-path bridges between ``tables``; report what cannot join.

    Returns ``{"tables", "bridges", "disconnected"}``.  A table lands in
    ``disconnected`` when no path exists to the base table, or when connecting it
    would exceed ``max_bridges``; it stays in ``tables`` so the model may still
    mention it, but the loop reports that it has no legal join.

    Graph nodes keep their declared case while the loop tracks lowercase names,
    so the adjacency is normalised here and the returned names are lowercase.
    The base relation is the best-connected table of the set - taking the first
    one would make every other relation look unreachable when that table is an
    isolated node.
    """
    neighbours = {str(left).casefold(): {str(right).casefold(): pairs
                                         for right, pairs in edges.items()}
                  for left, edges in graph.items()}
    ordered = list(dict.fromkeys(str(t).casefold() for t in tables if t))
    if not ordered:
        return {"tables": [], "bridges": [], "disconnected": []}
    degree = {name: len(neighbours.get(name, {})) for name in ordered}
    top = max(degree.values())
    base = min(name for name in ordered if degree[name] == top)
    placed = {base}
    bridges: list[str] = []
    disconnected: list[str] = []
    for table in ordered:
        if table == base:
            continue
        path = (_shortest_path(neighbours, table, base)
                or _shortest_path(neighbours, base, table))
        if path is None:
            disconnected.append(table)
            continue
        extra = [node for node in path if node not in placed and node not in ordered]
        if len(bridges) + len(extra) > max_bridges:
            disconnected.append(table)
            continue
        for node in path:
            if node in placed:
                continue
            placed.add(node)
            if node not in ordered:
                bridges.append(node)
    return {"tables": ordered + bridges, "bridges": bridges, "disconnected": disconnected}


def build_view(summary_db: dict, schema_db: dict, tables: list[str],
               sample_chars: int = 80, keep=None) -> dict:
    """Serialisable graph shown to the language model.

    ``edges`` carries column pairs, so the prompt can state the only legal join
    keys instead of letting the model invent them.  ``keep`` optionally limits
    the listed columns to the current working set; ``None`` lists every column.
    """
    wanted = {t.casefold() for t in tables}
    cards = {str(t.get("name", "")).casefold(): t for t in summary_db.get("tables") or []}
    views = []
    for name in tables:
        card = cards.get(name.casefold()) or {}
        schema_table = None
        for table in schema_db.get("tables") or []:
            if str(table.get("name", "")).casefold() == name.casefold():
                schema_table = table
                break
        columns = []
        for column in (schema_table or {}).get("columns") or []:
            if keep is not None and (name.casefold(), str(column.get("name", "")).casefold()) not in keep:
                continue
            sample = column.get("sample")
            columns.append({"name": column.get("name"), "type": column.get("type"),
                            "sample": "" if sample is None else str(sample)[:sample_chars]})
        views.append({"name": card.get("name") or name,
                      "summary": str(card.get("summary") or "").strip(),
                      "rows": card.get("rows"),
                      "columns": columns})
    edges = []
    for edge in (summary_db.get("graph") or {}).get("edges") or []:
        left, right = edge.get("from"), edge.get("to")
        if not left or not right:
            continue
        if left.casefold() not in wanted or right.casefold() not in wanted:
            continue
        for pair in edge.get("pairs") or []:
            if len(pair) != 2:
                continue
            edges.append({"left": f"{left}.{pair[0]}", "right": f"{right}.{pair[1]}"})
    return {"tables": views, "edges": edges}
