"""Offline evaluation of step-1 records: schema linking, execution accuracy, error analysis.

Three parts, all driven by the records the pipeline already writes:

1. **schema linking** - compare the tables/columns the *predicted* query uses with
   those the *gold* query uses.  Both sides are extracted the same way (parse the
   SQL, collect every ``Table`` and ``Column`` node including join predicates), so
   the comparison is symmetric.  Reports column SRR (all gold columns recalled),
   column precision/recall/F1 and table precision/recall/F1.
2. **execution (BIRD only)** - run the predicted and the gold SQL on the BIRD
   SQLite file and compare the result rows as an order-insensitive multiset,
   ignoring column names (values are normalised: floats rounded, strings stripped).
3. **error analysis** - for every EX=0 case, diff the linking sets per clause and
   the SQL shape (aggregates, filters, grouping, ordering, limit, join keys) and
   attribute a small set of likely error types.

``evaluate()`` returns the numbers plus per-question details; ``render_report()``
turns them into the markdown report.
"""

from __future__ import annotations

import collections
import json
import os
import sqlite3
import sys
import time

__all__ = ["evaluate", "render_report", "linking_sets", "execute", "ex_match",
           "dedupe_records"]

# ---------------------------------------------------------------------------
# parser (borrowed from exp_ast_slot, the parser of record)
# ---------------------------------------------------------------------------
def _load_parser(root: str):
    """Import ``sqlast.parser.parse_sql`` from the AST experiment."""
    parser_dir = os.path.join(root, "exp_ast_slot")
    if parser_dir not in sys.path:
        sys.path.insert(0, parser_dir)
    from sqlast.parser import parse_sql, ParseError, Unsupported  # noqa: WPS433
    from sqlast.intent import annotate_intent  # noqa: WPS433
    return parse_sql, annotate_intent, (ParseError, Unsupported)


# ---------------------------------------------------------------------------
# AST -> linking sets
# ---------------------------------------------------------------------------
def _schema_index(schema_db: dict | None) -> dict[str, set[str]]:
    """``{table_lower: {column_lower, ...}}`` from the column-level schema."""
    out: dict[str, set[str]] = {}
    for table in (schema_db or {}).get("tables") or []:
        name = str(table.get("name", "")).lower()
        out[name] = {str(c.get("name", "")).lower() for c in table.get("columns") or []}
    return out


def _iter_from(items):
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") in ("Table", "DerivedTable", "Unnest", "TableFunction"):
            yield item
        elif item.get("type") == "Join":
            yield from _iter_from([item.get("left")])
            yield from _iter_from([item.get("right")])
        elif item.get("type") == "ParenQuery":
            yield item


def _table_of(item: dict) -> str | None:
    name = item.get("name") or {}
    parts = name.get("parts") or []
    return str(parts[-1]).lower() if parts else None


def linking_sets(ast: dict, schema_db: dict | None = None) -> dict:
    """Tables and ``table.column`` pairs one AST references, per clause.

    ``*`` / ``t.*`` expand to the columns of the referenced tables (using
    ``schema_db``); a bare column is attributed when exactly one relation in scope
    has it, otherwise it is kept as ``*.column`` and matched by name only.
    """
    tables: set[str] = set()
    clauses: dict[str, set[str]] = collections.defaultdict(set)
    unresolved = collections.Counter()
    wildcards = 0
    schema = _schema_index(schema_db)

    def resolve_column(parts: list, scope: list[dict], clause: str) -> None:
        nonlocal unresolved
        if not parts:
            return
        name = str(parts[-1]).lower()
        if len(parts) > 1:
            qualifier = str(parts[-2]).lower()
            table = None
            for frame in reversed(scope):
                if qualifier in frame:
                    table = frame[qualifier]
                    break
            if table is None:
                unresolved[f"{qualifier}.{name}"] += 1
                clauses[clause].add(f"{qualifier}.{name}")
                return
            clauses[clause].add(f"{table}.{name}")
            return
        owners = [t for frame in scope for t in frame.values()
                  if not schema or name in schema.get(t, set())]
        if len(set(owners)) == 1:
            clauses[clause].add(f"{owners[0]}.{name}")
        else:
            unresolved[name] += 1
            clauses[clause].add(f"*.{name}")

    def visit(node, clause: str, scope: list[dict]) -> None:
        if isinstance(node, list):
            for value in node:
                visit(value, clause, scope)
            return
        if not isinstance(node, dict):
            return
        kind = node.get("type")
        if kind == "Query":
            visit(node.get("with") or [], clause, scope)
            visit(node.get("body"), clause, scope)
            visit(node.get("order_by") or [], "order", scope)
            visit(node.get("limit"), "limit", scope)
            visit(node.get("offset"), "limit", scope)
            return
        if kind == "Select":
            frame: dict[str, str] = {}
            for item in _iter_from(node.get("from") or []):
                table = _table_of(item)
                if table:
                    tables.add(table)
                    frame[str(item.get("alias") or table).lower()] = table
            inner = scope + [frame]
            for item in node.get("items") or []:
                star = item.get("star")
                if isinstance(star, dict):
                    nonlocal_wildcards = star.get("qualifier")
                    qualifier = str(nonlocal_wildcards).lower() if nonlocal_wildcards else None
                    for alias, table in (frame.items() if qualifier is None
                                         else [(qualifier, frame.get(qualifier))]):
                        if not table:
                            continue
                        for column in sorted(schema.get(table, set())):
                            clauses["select"].add(f"{table}.{column}")
                        wildcards_local[0] += 1
                    continue
                visit(item, "select", inner)
            visit(node.get("from") or [], "from", inner)
            for key in ("where", "having", "qualify"):
                if node.get(key) is not None:
                    visit(node[key], key, inner)
            visit(node.get("group_by") or [], "group", inner)
            return
        if kind == "Join":
            for value in (node.get("left"), node.get("right")):
                visit(value, clause, scope)
            if node.get("on") is not None:
                visit(node["on"], "join", scope)
            for name in node.get("using") or []:
                for alias, table in (scope[-1] if scope else {}).items():
                    if not schema or str(name).lower() in schema.get(table, set()):
                        clauses["join"].add(f"{table}.{str(name).lower()}")
            return
        if kind == "Column":
            resolve_column(node.get("parts") or [], scope, clause)
            return
        for value in node.values():
            visit(value, clause, scope)

    wildcards_local = [0]
    visit(ast, "select", [])
    wildcards = wildcards_local[0]

    columns = set().union(*clauses.values()) if clauses else set()
    return {"tables": tables, "columns": columns,
            "by_clause": {k: set(v) for k, v in clauses.items()},
            "unresolved": dict(unresolved), "wildcards": wildcards}


# ---------------------------------------------------------------------------
# metrics
# ---------------------------------------------------------------------------
def _prf(pred: set, gold: set) -> dict:
    if not pred and not gold:
        return {"precision": 1.0, "recall": 1.0, "f1": 1.0, "tp": 0}
    tp = len(pred & gold)
    precision = tp / len(pred) if pred else 0.0
    recall = tp / len(gold) if gold else 0.0
    f1 = 0.0 if precision + recall == 0 else 2 * precision * recall / (precision + recall)
    return {"precision": precision, "recall": recall, "f1": f1, "tp": tp}


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


# ---------------------------------------------------------------------------
# execution
# ---------------------------------------------------------------------------
def execute(sql: str, db_path: str, timeout: float = 20.0,
            max_rows: int = 10000) -> dict:
    """Run one statement read-only; returns ``{"ok", "rows"|"error", "seconds"}``."""
    if not sql:
        return {"ok": False, "error": "empty sql"}
    if not os.path.exists(db_path):
        return {"ok": False, "error": f"missing database {db_path}"}
    started = time.perf_counter()
    box = {"aborted": False}

    def guard():
        if time.perf_counter() - started > timeout:
            box["aborted"] = True
            return 1
        return 0

    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10.0)
        try:
            con.set_progress_handler(guard, 10000)
            rows = con.execute(sql).fetchmany(max_rows + 1)
        finally:
            con.close()
    except Exception as exc:  # noqa: BLE001 - any SQL error is a signal
        return {"ok": False, "aborted": box["aborted"],
                "error": f"{type(exc).__name__}: {exc}"[:300],
                "seconds": round(time.perf_counter() - started, 3)}
    return {"ok": True, "rows": rows, "truncated": len(rows) > max_rows,
            "seconds": round(time.perf_counter() - started, 3)}


def _norm_value(value):
    if value is None:
        return ("null",)
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, (int, float)):
        return ("num", round(float(value), 6))
    return ("str", str(value).strip())


def ex_match(pred_rows, gold_rows) -> bool:
    """Order- and column-name-insensitive multiset comparison of result rows."""
    def bag(rows):
        return collections.Counter(tuple(_norm_value(v) for v in row) for row in rows)

    return bag(pred_rows) == bag(gold_rows)


# ---------------------------------------------------------------------------
# SQL shape, for error attribution
# ---------------------------------------------------------------------------
def _shape(ast: dict) -> dict:
    aggregates: collections.Counter = collections.Counter()
    features = {"distinct": False, "group_by": 0, "having": False,
                "order": 0, "order_desc": False, "limit": None,
                "predicates": 0, "aggregates": aggregates}

    def walk(node, clause="select"):
        if isinstance(node, list):
            for value in node:
                walk(value, clause)
            return
        if not isinstance(node, dict):
            return
        kind = node.get("type")
        if kind == "Select":
            if node.get("distinct"):
                features["distinct"] = True
            features["group_by"] = max(features["group_by"], len(node.get("group_by") or []))
            features["having"] = features["having"] or bool(node.get("having"))
            for item in _iter_from(node.get("from") or []):
                walk(item, "from")
            for key in ("where", "having", "qualify"):
                if node.get(key) is not None:
                    features["predicates"] += _count_predicates(node[key])
                    walk(node[key], key)
            walk(node.get("items") or [], "select")
            walk(node.get("group_by") or [], "group")
            return
        if kind == "Query":
            features["order"] = max(features["order"],
                                    len(node.get("order_by") or []))
            for item in node.get("order_by") or []:
                if item.get("desc"):
                    features["order_desc"] = True
            limit = (node.get("limit") or {}).get("expr") if isinstance(node.get("limit"), dict) else None
            if isinstance(limit, dict) and limit.get("kind") == "number":
                features["limit"] = limit.get("value")
            walk(node.get("body"), clause)
            walk(node.get("with") or [], clause)
            return
        if kind == "Func":
            name = str(node.get("name", "")).upper()
            if name in ("COUNT", "SUM", "AVG", "MIN", "MAX", "TOTAL"):
                aggregates[name] += 1
        if kind == "Join" and node.get("on") is not None:
            features["predicates"] += 1
        for value in node.values():
            walk(value, clause)

    walk(ast)
    return features


def _count_predicates(node) -> int:
    if isinstance(node, list):
        return sum(_count_predicates(v) for v in node)
    if not isinstance(node, dict):
        return 0
    if node.get("type") == "Logical":
        return _count_predicates(node.get("l")) + _count_predicates(node.get("r"))
    if node.get("type") in ("BinaryOp", "Between", "In", "Like", "IsTest", "Exists"):
        return 1
    return sum(_count_predicates(v) for v in node.values())


def attribute(gold: dict, pred: dict, gold_shape: dict, pred_shape: dict,
              pred_exec: dict) -> list[str]:
    """Likely error types, most structural first."""
    tags: list[str] = []
    if not pred.get("sql"):
        tags.append("no_predicted_sql")
    if pred_exec and pred_exec.get("ok") is False:
        tags.append("pred_sql_error")
    missing_tables = gold["tables"] - pred["tables"]
    extra_tables = pred["tables"] - gold["tables"]
    if missing_tables:
        tags.append("table_missing")
    if extra_tables:
        tags.append("table_extra")
    for clause, label in (("select", "select_column"), ("where", "filter_column"),
                          ("having", "filter_column"), ("group", "group_by_column"),
                          ("order", "sort_column"), ("join", "join_key")):
        g = gold["by_clause"].get(clause, set())
        p = pred["by_clause"].get(clause, set())
        if g - p:
            tags.append(f"{label}_missing")
        if p - g:
            tags.append(f"{label}_extra")
    if gold_shape["aggregates"] != pred_shape["aggregates"]:
        tags.append("aggregate_diff")
    if gold_shape["predicates"] != pred_shape["predicates"]:
        tags.append("filter_count_diff")
    if bool(gold_shape["group_by"]) != bool(pred_shape["group_by"]):
        tags.append("group_by_diff")
    if bool(gold_shape["having"]) != bool(pred_shape["having"]):
        tags.append("having_diff")
    if gold_shape["distinct"] != pred_shape["distinct"]:
        tags.append("distinct_diff")
    if (gold_shape["order"] != pred_shape["order"]
            or gold_shape["order_desc"] != pred_shape["order_desc"]):
        tags.append("sort_diff")
    if gold_shape["limit"] != pred_shape["limit"]:
        tags.append("limit_diff")
    return tags or ["semantic_mismatch"]


def dedupe_records(records: list[dict], how: str = "last") -> list[dict]:
    """One record per question.

    A resumed run appends a second record for the questions that failed, so the
    same ``question_id`` can appear twice (a crashed attempt and the retry).  With
    ``last`` the newest attempt wins (that is what the run actually produced last);
    ``any`` keeps the newest attempt that solved the question.
    """
    if how in (None, "none"):
        return list(records)
    grouped: dict[str, list[dict]] = {}
    for record in records:
        grouped.setdefault(str(record.get("question_id")), []).append(record)
    out: list[dict] = []
    for group in grouped.values():
        if how == "any":
            solved = [r for r in group if _ran(r)]
            out.append(solved[-1] if solved else group[-1])
        else:
            out.append(group[-1])
    return out


def _ran(record: dict) -> bool:
    """Did any candidate of this record execute?"""
    return any((c.get("exec") or {}).get("ok") for c in record.get("candidates") or [])


# ---------------------------------------------------------------------------
# driver
# ---------------------------------------------------------------------------
def evaluate(records: list[dict], questions: list[dict], cfg: dict,
             limit: int = 0, progress=None, dedupe: str = "last") -> dict:
    """Compute linking metrics, EX and error attribution for every record."""
    root = cfg.get("root") or os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))
    parse_sql, annotate_intent, parse_errors = _load_parser(root)
    from .pipeline import resolve_best          # local: keeps this module's imports light
    eval_cfg = cfg.get("eval") or {}
    db_dir = eval_cfg.get("sqlite_dir") or cfg["databases_dir"]
    timeout = float(eval_cfg.get("exec_seconds", 20))
    max_rows = int(eval_cfg.get("max_rows", 10000))

    schemas: dict[str, dict] = {}
    schema_path = cfg.get("schema_path")
    if schema_path and os.path.exists(schema_path):
        with open(schema_path, "r", encoding="utf-8") as fh:
            schemas = {db["db_id"]: db for db in json.load(fh)["databases"]}

    gold_by_id = {}
    for item in questions:
        gold_by_id[str(item.get("question_id"))] = item
    records = dedupe_records(records, dedupe)
    if limit:
        records = records[:limit]

    rows: list[dict] = []
    total = len(records)
    for index, record in enumerate(records):
        qid = str(record.get("question_id"))
        gold_item = gold_by_id.get(qid)
        if gold_item is None:
            continue
        gold_sql = gold_item.get("SQL") or gold_item.get("sql") or ""
        db_id = record.get("db_id") or gold_item.get("db_id")
        db_path = os.path.join(db_dir, db_id, f"{db_id}.sqlite")
        schema_db = schemas.get(db_id)

        try:
            gold_ast, _ = parse_sql(gold_sql, "sqlite", flatten=False)
            annotate_intent(gold_ast)
            gold_sets = linking_sets(gold_ast, schema_db)
            gold_shape = _shape(gold_ast)
        except parse_errors as exc:                     # unparsable gold: skip
            rows.append({"question_id": qid, "db_id": db_id, "status": "gold_parse_error",
                         "error": str(exc)[:200]})
            continue

        pred = resolve_best(record.get("candidates") or [], record.get("best"))
        pred_sql = (pred or {}).get("sql") or ""
        pred_sets = {"tables": set(), "columns": set(), "by_clause": {}}
        pred_shape = _shape({"type": "Script", "stmts": []})
        if pred_sql:
            try:
                pred_ast, _ = parse_sql(pred_sql, "sqlite", flatten=False)
                annotate_intent(pred_ast)
                pred_sets = linking_sets(pred_ast, schema_db)
                pred_shape = _shape(pred_ast)
            except parse_errors:
                pred_sets = {"tables": set(), "columns": set(), "by_clause": {}}

        gold_exec = execute(gold_sql, db_path, timeout, max_rows)
        pred_exec = execute(pred_sql, db_path, timeout, max_rows) if pred_sql else {"ok": False, "error": "no sql"}
        ex = 0
        if gold_exec.get("ok") and pred_exec.get("ok"):
            ex = 1 if ex_match(pred_exec["rows"], gold_exec["rows"]) else 0

        table_prf = _prf(pred_sets["tables"], gold_sets["tables"])
        column_prf = _prf(pred_sets["columns"], gold_sets["columns"])
        srr = 1 if gold_sets["columns"] and gold_sets["columns"] <= pred_sets["columns"] else (
            0 if gold_sets["columns"] else None)
        tags = [] if ex else attribute(gold_sets, {**pred_sets, "sql": pred_sql},
                                       gold_shape, pred_shape, pred_exec)
        if progress:
            progress(index + 1, total, qid, ex)
        rows.append({
            "question_id": qid, "db_id": db_id, "status": "ok",
            "question": record.get("question") or gold_item.get("question"),
            "gold_sql": gold_sql, "pred_sql": pred_sql, "pred_kind": (pred or {}).get("kind"),
            "ex": ex, "column_srr": srr,
            "tables": {"pred": sorted(pred_sets["tables"]), "gold": sorted(gold_sets["tables"]),
                       "missing": sorted(gold_sets["tables"] - pred_sets["tables"]),
                       "extra": sorted(pred_sets["tables"] - gold_sets["tables"]),
                       **table_prf},
            "columns": {"pred": sorted(pred_sets["columns"]), "gold": sorted(gold_sets["columns"]),
                        "missing": sorted(gold_sets["columns"] - pred_sets["columns"]),
                        "extra": sorted(pred_sets["columns"] - gold_sets["columns"]),
                        **column_prf},
            "exec": {"gold": {k: v for k, v in gold_exec.items() if k != "rows"},
                     "pred": {k: v for k, v in pred_exec.items() if k != "rows"}},
            "error_types": tags,
            "join_plan": (pred or {}).get("join_plan"),
            "shape": {"gold": {k: v for k, v in gold_shape.items() if k != "aggregates"},
                      "pred": {k: v for k, v in pred_shape.items() if k != "aggregates"}},
        })

    ok_rows = [r for r in rows if r["status"] == "ok"]
    errors: collections.Counter = collections.Counter()
    for row in ok_rows:
        for tag in row["error_types"]:
            errors[tag] += 1
    n = len(ok_rows)
    summary = {
        "questions": n,
        "skipped": len(rows) - n,
        "ex": round(_mean([r["ex"] for r in ok_rows]), 4),
        "column_srr": round(_mean([r["column_srr"] for r in ok_rows
                                   if r["column_srr"] is not None]), 4),
        "column_precision": round(_mean([r["columns"]["precision"] for r in ok_rows]), 4),
        "column_recall": round(_mean([r["columns"]["recall"] for r in ok_rows]), 4),
        "column_f1": round(_mean([r["columns"]["f1"] for r in ok_rows]), 4),
        "table_precision": round(_mean([r["tables"]["precision"] for r in ok_rows]), 4),
        "table_recall": round(_mean([r["tables"]["recall"] for r in ok_rows]), 4),
        "table_f1": round(_mean([r["tables"]["f1"] for r in ok_rows]), 4),
        "error_types": dict(errors.most_common()),
    }
    by_db: dict[str, dict] = {}
    for db_id in sorted({r["db_id"] for r in ok_rows}):
        subset = [r for r in ok_rows if r["db_id"] == db_id]
        by_db[db_id] = {"questions": len(subset),
                        "ex": round(_mean([r["ex"] for r in subset]), 4),
                        "column_f1": round(_mean([r["columns"]["f1"] for r in subset]), 4),
                        "table_f1": round(_mean([r["tables"]["f1"] for r in subset]), 4)}
    return {"summary": summary, "by_database": by_db, "per_question": rows}


def render_report(result: dict, dataset: str = "", records_path: str = "") -> str:
    s = result["summary"]
    lines = ["# Step-1 evaluation: schema linking, EX and error analysis", ""]
    if dataset:
        lines.append(f"- dataset: `{dataset}`")
    if records_path:
        lines.append(f"- records: `{records_path}`")
    lines += [
        f"- questions: **{s['questions']}**" + (f" (skipped {s['skipped']})" if s["skipped"] else ""),
        "", "## Metrics", "",
        "| metric | value |", "|---|---:|",
        f"| **EX** (execution accuracy) | **{s['ex']:.4f}** |",
        f"| column SRR (strict recall) | {s['column_srr']:.4f} |",
        f"| column precision | {s['column_precision']:.4f} |",
        f"| column recall | {s['column_recall']:.4f} |",
        f"| column F1 | {s['column_f1']:.4f} |",
        f"| table precision | {s['table_precision']:.4f} |",
        f"| table recall | {s['table_recall']:.4f} |",
        f"| table F1 | {s['table_f1']:.4f} |",
        "",
        "Definition notes: both sides are parsed and compared as sets of "
        "`table.column`; a bare column is attributed when exactly one relation in "
        "scope has it, otherwise it is matched by name (`*.column`); `*` expands to "
        "the referenced tables' columns. EX compares result rows as an "
        "order-insensitive multiset, ignoring column names; numbers are rounded to "
        "1e-6 and strings stripped.",
        "",
    ]
    if result["by_database"]:
        lines += ["## By database", "", "| database | questions | EX | column F1 | table F1 |",
                  "|---|---:|---:|---:|---:|"]
        for db_id, item in result["by_database"].items():
            lines.append(f"| {db_id} | {item['questions']} | {item['ex']:.4f} | "
                         f"{item['column_f1']:.4f} | {item['table_f1']:.4f} |")
        lines.append("")
    if s["error_types"]:
        lines += ["## Error types (EX=0 cases)", "", "| type | count |", "|---|---:|"]
        for tag, count in s["error_types"].items():
            lines.append(f"| `{tag}` | {count} |")
        lines += ["", "Attribution order: no/erroneous predicted SQL -> table diffs -> "
                      "per-clause column diffs (select / filter / group / sort / join) -> "
                      "aggregate -> filter count -> group by / having / distinct -> "
                      "sort / limit -> `semantic_mismatch`.", ""]
    wrong = [r for r in result["per_question"] if r["status"] == "ok" and not r["ex"]]
    if wrong:
        lines += ["## EX=0 cases", ""]
        for row in wrong[:20]:
            lines.append(f"### qid {row['question_id']} · `{row['db_id']}` · {row['error_types']}")
            lines.append("")
            if row.get("question"):
                lines.append(f"- Q: {str(row['question'])[:300]}")
            lines.append(f"- gold tables: {row['tables']['gold']} · missing: "
                         f"{row['tables']['missing']} · extra: {row['tables']['extra']}")
            lines.append(f"- gold columns missing: {row['columns']['missing'][:8]}"
                         f" · extra: {row['columns']['extra'][:8]}")
            lines.append(f"- pred exec: {row['exec']['pred']}")
            lines.append("")
            lines.append("```sql")
            lines.append("-- gold")
            lines.append(str(row["gold_sql"]).strip())
            lines.append("-- predicted")
            lines.append(str(row["pred_sql"]).strip())
            lines.append("```")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"
