"""Extract SQL decisions and project candidate responsibility onto them."""

from __future__ import annotations

from collections import defaultdict

from sqlglot import exp

from .em_loop import inspect


def _sql(node) -> str:
    return node.sql(dialect="sqlite", pretty=False)


def _split_and(node):
    if isinstance(node, exp.And):
        yield from _split_and(node.this)
        yield from _split_and(node.expression)
    elif node is not None:
        yield node


def extract_decisions(tree, index: dict, allowed_tables: list[str]) -> dict:
    report = inspect(tree, index, allowed_tables)
    features = set()
    tables = {str(table).casefold() for table in report["tables"]}
    columns = {
        (str(table).casefold(), str(column).casefold())
        for table, column in report["columns"]
    }
    features.update(f"table:{table}" for table in tables)
    features.update(f"column:{table}.{column}" for table, column in columns)

    for select in tree.find_all(exp.Select):
        for expression in select.expressions:
            features.add("select:" + _sql(expression))
        if select.args.get("distinct"):
            features.add("distinct")
    for join in tree.find_all(exp.Join):
        features.add("join:" + _sql(join))
    for where in tree.find_all(exp.Where):
        features.update("where:" + _sql(item) for item in _split_and(where.this))
    for having in tree.find_all(exp.Having):
        features.update("having:" + _sql(item) for item in _split_and(having.this))
    for group in tree.find_all(exp.Group):
        features.update("group:" + _sql(item) for item in group.expressions)
    for order in tree.find_all(exp.Order):
        features.update("order:" + _sql(item) for item in order.expressions)
    for limit in tree.find_all(exp.Limit):
        features.add("limit:" + _sql(limit.expression))
    for aggregate in tree.find_all(exp.AggFunc):
        features.add("aggregate:" + _sql(aggregate))
    if any(True for _ in tree.find_all(exp.CTE)):
        features.add("uses:cte")
    if any(True for _ in tree.find_all(exp.Subquery)):
        features.add("uses:subquery")
    if any(True for _ in tree.find_all(exp.Window)):
        features.add("uses:window")

    return {
        "tables": sorted(tables),
        "columns": sorted(columns),
        "decisions": sorted(features),
        "ast_nodes": sum(1 for _ in tree.walk()),
        "problems": report["problems"],
    }


def project_responsibility(candidates: list[dict], clusters: list[dict]) -> dict:
    """Project posterior candidate mass and absolute class quality to decisions."""
    quality = {
        cluster["id"]: float(cluster.get("absolute_quality", 0.0))
        for cluster in clusters
    }
    decisions, tables, columns = defaultdict(float), defaultdict(float), defaultdict(float)
    for candidate in candidates:
        cluster_id = candidate.get("cluster_id")
        if not cluster_id:
            continue
        effective = float(candidate.get("responsibility", 0.0)) * quality[cluster_id]
        features = candidate.get("features") or {}
        for feature in features.get("decisions") or []:
            decisions[feature] += effective
        for table in features.get("tables") or []:
            tables[str(table).casefold()] += effective
        for table, column in features.get("columns") or []:
            columns[(str(table).casefold(), str(column).casefold())] += effective
    return {
        "decisions": dict(decisions),
        "tables": dict(tables),
        "columns": dict(columns),
    }


def feedback_groups(decisions: dict[str, float], preserve=0.70, avoid=0.20) -> dict:
    return {
        "preserve": sorted(
            ({"decision": key, "responsibility": round(value, 4)}
             for key, value in decisions.items() if value >= float(preserve)),
            key=lambda item: (-item["responsibility"], item["decision"]),
        ),
        "explore": sorted(
            ({"decision": key, "responsibility": round(value, 4)}
             for key, value in decisions.items()
             if float(avoid) < value < float(preserve)),
            key=lambda item: (-item["responsibility"], item["decision"]),
        ),
        "avoid": sorted(
            ({"decision": key, "responsibility": round(value, 4)}
             for key, value in decisions.items() if value <= float(avoid)),
            key=lambda item: (item["responsibility"], item["decision"]),
        ),
    }


def class_feature_union(cluster: dict, candidates_by_id: dict[str, dict]) -> set[str]:
    return {
        feature
        for candidate_id in cluster.get("member_ids") or []
        for feature in (candidates_by_id[candidate_id].get("features") or {}).get(
            "decisions", []
        )
    }


def cluster_contrast(
        top: dict,
        runner_up: dict | None,
        candidates_by_id: dict[str, dict],
        limit=20,
) -> dict:
    if not runner_up:
        return {"top_only": [], "runner_up_only": []}
    top_features = class_feature_union(top, candidates_by_id)
    other_features = class_feature_union(runner_up, candidates_by_id)
    return {
        "top_only": sorted(top_features - other_features)[:int(limit)],
        "runner_up_only": sorted(other_features - top_features)[:int(limit)],
    }


def choose_representative(cluster: dict, candidates_by_id: dict[str, dict]) -> dict:
    return max(
        (candidates_by_id[candidate_id] for candidate_id in cluster["member_ids"]),
        key=lambda candidate: (
            float(candidate.get("structure_quality", 0.0)),
            -int((candidate.get("features") or {}).get("ast_nodes", 10**9)),
            -int(candidate.get("position", 10**9)),
        ),
    )
