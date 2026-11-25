"""One question -> templates -> JEV slot filling -> SQL, for the step-1 ablation."""

from __future__ import annotations

import json
import os
import sqlite3
import time

from .fill import bind_column_slots, bind_table_slots, fill, rebind_columns
from .joinsynth import attach_joins
from .render import RenderError, to_sql
from .template import generate_templates

__all__ = ["load_db_summary", "load_schema", "run_question", "resolve_best"]


def load_db_summary(path: str) -> dict[str, dict]:
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    return {db["db_id"]: db for db in data["databases"]}


def load_schema(path: str) -> dict[str, dict]:
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    return {db["db_id"]: db for db in data["databases"]}


def run_question(record: dict, summaries: dict, schemas: dict, cfg: dict,
                 question_id=None) -> dict:
    """Run the step-1 pipeline for one question and return its record."""
    started = time.perf_counter()
    db_id = record["db_id"]
    question = record["question"]
    evidence = record.get("evidence") or ""
    question_id = record.get("question_id", question_id)

    summary = summaries.get(db_id)
    schema = schemas.get(db_id)
    if summary is None or schema is None:
        raise KeyError(f"database {db_id} missing from summary/schema artifacts")
    cards = summary["tables"]

    generated = generate_templates(cards, question, evidence, cfg)
    candidates = []
    for bundle in generated["templates"]:
        candidates.append(_fill_one(bundle, cards, schema, summary, db_id, question,
                                    evidence, cfg, started))
    return {
        "question_id": question_id,
        "db_id": db_id,
        "question": question,
        "evidence": evidence,
        "prompts": generated.get("prompts"),

        "candidates": candidates,
        "best": _best_index(candidates),
        "elapsed_seconds": round(time.perf_counter() - started, 2),
    }


def _fill_one(bundle: dict, cards: list[dict], schema: dict, summary: dict,
              db_id: str, question: str, evidence: str, cfg: dict,
              started: float) -> dict:
    """Fill one template bundle; a malformed bundle must not lose the question.

    The template comes from a model, so the compiler can meet shapes the contract
    never described (a one-armed ``AND``, a CTE written as an object, ...).  Those
    used to escape as an exception and abort the *whole* question - including the
    other candidate, which may have been fine.  Now they are recorded as one
    failed candidate.
    """
    out = {"index": bundle["index"], "kind": bundle.get("kind")}
    try:
        return _fill_bundle(out, bundle, cards, schema, summary, db_id, question,
                            evidence, cfg, started)
    except Exception as exc:  # noqa: BLE001 - a bad bundle is data, not a crash
        out.update(sql=None, status="compile_failed",
                   error=f"{type(exc).__name__}: {exc}"[:300])
        return out


def _fill_bundle(out: dict, bundle: dict, cards: list[dict], schema: dict,
                 summary: dict, db_id: str, question: str, evidence: str,
                 cfg: dict, started: float) -> dict:
    if "error" in bundle:
        out.update(status="template_failed", error=bundle["error"], sql=None)
        return out
    template = bundle["template"]
    values = bundle["values"]
    out.update(template=template, values=values, rounds=bundle.get("rounds"))

    tables = bind_table_slots(template, cards, db_id, question, evidence, cfg)
    out["tables"] = tables
    if not tables.get("ok"):
        out.update(sql=None, status="table_fill_failed")
        return out

    column_result = bind_column_slots(template, tables["selected"], schema, cards,
                                      db_id, question, evidence, cfg, values)
    columns = column_result
    out["columns"] = columns
    if not columns.get("ok"):
        out.update(sql=None, status="column_fill_failed")
        return out

    # the template lists relations only: derive the connections from the database
    strategy = str((cfg.get("fill") or {}).get("join_strategy", "synth")).lower()
    default_kind = str((cfg.get("fill") or {}).get("default_join", "INNER")).upper()
    max_bridges = int((cfg.get("fill") or {}).get("max_bridges", 4))
    attach = {"ok": True, "problems": [], "plans": [], "template": template,
              "dropped": [], "bridges": []}
    if strategy == "synth":
        attach = attach_joins(template, tables["selected"], summary,
                              default_kind=default_kind, max_bridges=max_bridges)
        if attach["dropped"]:
            columns = rebind_columns(columns, attach["dropped"])
            out["columns"] = columns
    out["join_plan"] = {"strategy": strategy, "default_kind": default_kind,
                        "ok": attach["ok"], "problems": attach["problems"],
                        "dropped_tables": attach["dropped"],
                        "bridges": attach["bridges"],
                        "plans": [{"path": plan.get("path"),
                                   "base": plan.get("base"),
                                   "tables": plan.get("tables"),
                                   "edges": plan.get("plan"),
                                   "bridges": plan.get("bridges"),
                                   "dropped": plan.get("dropped"),
                                   "dropped_duplicates": plan.get("dropped_duplicates")}
                                  for plan in attach["plans"]]}
    mode = str((cfg.get("fill") or {}).get("join_check", "strict")).lower()
    if strategy == "synth" and mode == "strict" and not attach["ok"]:
        out.update(sql=None, status="join_invalid")
        return out

    filled, unresolved = fill(attach["template"], values, tables["selected"],
                              columns["selected"])
    out["unresolved_sids"] = unresolved
    if unresolved:
        out.update(sql=None, status="unresolved_slots")
        return out

    sql = to_sql(filled)
    out["sql"] = sql
    out["filled_ast"] = filled
    out["exec"] = _execute(sql, cfg, db_id)
    out["status"] = "ok"
    out["fill_seconds"] = round(time.perf_counter() - started, 2)
    return out


def _execute(sql: str, cfg: dict, db_id: str) -> dict:
    """Run the statement read-only to record validity and the row count.

    A wall-clock budget aborts pathological statements (a cartesian product over
    two large tables measured 699 s before this guard existed).
    """
    db_path = os.path.join(cfg["databases_dir"], db_id, f"{db_id}.sqlite")
    if not os.path.exists(db_path):
        return {"ok": None, "error": "database file not found"}
    budget = float((cfg.get("fill") or {}).get("exec_seconds", 20))
    limit = int((cfg.get("fill") or {}).get("max_rows", 1000))
    started = time.perf_counter()
    box = {"aborted": False}

    def guard():
        if time.perf_counter() - started > budget:
            box["aborted"] = True
            return 1                      # non-zero aborts the statement
        return 0

    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10.0)
        try:
            con.set_progress_handler(guard, 10000)
            cur = con.execute(sql)
            rows = cur.fetchmany(limit + 1)
        finally:
            con.close()
    except Exception as exc:  # noqa: BLE001 - any SQL error is a signal here
        if box["aborted"]:
            return {"ok": False, "aborted": True, "reason": "budget",
                    "seconds": round(time.perf_counter() - started, 2),
                    "error": f"aborted after {budget:.0f}s budget"}
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}
    return {"ok": True, "rows": min(len(rows), limit),
            "truncated": len(rows) > limit,
            "seconds": round(time.perf_counter() - started, 2)}


def _best_candidate(candidates: list[dict]) -> dict | None:
    """Prefer a runnable candidate with at least one row, else any runnable one."""
    for want_rows in (True, False):
        for cand in candidates:
            exec_ = cand.get("exec") or {}
            if exec_.get("ok") and (not want_rows or (exec_.get("rows") or 0) > 0):
                return cand
    return None


def _best_index(candidates: list[dict]) -> int | None:
    cand = _best_candidate(candidates)
    return None if cand is None else cand["index"]


def resolve_best(candidates: list[dict], best) -> dict | None:
    """The candidate a record points at, tolerating records written before the
    candidate indices were renumbered.

    A record written by an old run gives every successful candidate ``index: 1``,
    so ``best`` can match two candidates (or a candidate that produced no SQL while
    the other one ran).  In those cases fall back to the runnable-first rule.
    """
    candidates = candidates or []
    matches = [c for c in candidates if c.get("index") == best]
    chosen = matches[0] if len(matches) == 1 else None
    if chosen is not None and (chosen.get("exec") or {}).get("ok"):
        return chosen
    fallback = _best_candidate(candidates)
    if fallback is not None:
        return fallback
    return chosen if chosen is not None else (matches[0] if matches else None)
