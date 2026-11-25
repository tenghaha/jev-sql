"""Connectivity graph over tables, built from declared *and* profiled foreign keys.

Nodes are tables; edges are join relations carrying the column pairs and where the
edge came from:

``declared``  ``PRAGMA foreign_key_list`` - the DDL says so;
``profiled``  inferred from the data by :mod:`dbprofile.fkprofile` - the DDL is
              silent (several BIRD databases declare almost nothing), so the edge
              was derived from unique keys + name evidence + value containment.

Both kinds are reported per edge and counted in ``edge_stats``.  The graph is also
reported undirected (adjacency, components, isolated tables) because that is what
the table-selection / join-planning steps consume: "which tables can be reached
from this one, and through which keys".
"""

from __future__ import annotations

__all__ = ["build_graph"]


def build_graph(tables: list[str], fk_by_table: dict[str, list[dict]],
                profiled_edges: list[dict] | None = None) -> dict:
    nodes = list(tables)
    edges: list[dict] = []
    adj: dict[str, set] = {t: set() for t in nodes}
    covered: set[tuple] = set()

    def add(edge: dict) -> None:
        child, parent = edge["from"], edge["to"]
        key = (child, tuple(tuple(p) for p in edge["pairs"]), parent)
        if child not in adj or parent not in adj or key in covered:
            return
        covered.add(key)
        edges.append(edge)
        adj[child].add(parent)
        adj[parent].add(child)

    for child in nodes:
        for fk in fk_by_table.get(child, []):
            pairs = [list(p) for p in fk["pairs"]]
            if not pairs:
                continue
            add({"from": child, "to": fk["to_table"], "pairs": pairs,
                 "source": "declared",
                 "on_delete": fk.get("on_delete"),
                 "on_update": fk.get("on_update")})

    profiled_before = len(edges)
    for edge in profiled_edges or []:
        add({"from": edge["from"], "to": edge["to"],
             "pairs": [list(p) for p in edge["pairs"]],
             "source": "profiled", "rule": edge.get("rule"),
             "key": edge.get("key"),
             "containment": edge.get("containment"),
             "sampled": edge.get("sampled")})
    profiled_added = len(edges) - profiled_before

    adjacency = {t: sorted(adj[t]) for t in nodes}
    return {
        "nodes": nodes,
        # ``edge_source`` keeps its old meaning for readers of earlier artifacts
        "edge_source": "declared+profiled" if profiled_edges else "foreign_key",
        "edges": edges,
        "edge_stats": {"declared": profiled_before, "profiled": profiled_added},
        "adjacency": adjacency,
        "degree": {t: len(adj[t]) for t in nodes},
        "components": _components(nodes, adj),
        "isolated": [t for t in nodes if not adj[t]],
    }


def _components(nodes: list[str], adj: dict[str, set]) -> list[list[str]]:
    """Connected components, largest first (union-find)."""
    parent = {t: t for t in nodes}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a in nodes:
        for b in adj[a]:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

    groups: dict[str, list[str]] = {}
    for t in nodes:
        groups.setdefault(find(t), []).append(t)
    return sorted((sorted(g) for g in groups.values()), key=lambda g: (-len(g), g))
