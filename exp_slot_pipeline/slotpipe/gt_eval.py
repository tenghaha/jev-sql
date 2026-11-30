"""Read-only SQLite evaluation; run in a separate process from inference."""
import sqlite3
import time
from collections import Counter
from contextlib import closing
from pathlib import Path


def _execution_error_status(error: str) -> str:
    """Map SQLite errors to stable checker categories."""
    message = error.casefold()
    if any(text in message for text in (
            "syntax error", "incomplete input", "unrecognized token",
            "near ", "misuse of aggregate")):
        return "syntax_error"
    if any(text in message for text in (
            "no such table", "no such column", "ambiguous column",
            "has no column named")):
        return "semantic_error"
    return "runtime_error"


def check_prediction(path, sql, seconds, max_rows=1000):
    """Compile and run one predicted SELECT on a read-only SQLite database.

    This checker uses no gold SQL.  It returns only bounded result metadata so
    the inference trace does not contain full database results.
    """
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    result = {
        "status": "runtime_error",
        "ok": False,
        "executed": False,
        "row_count": None,
        "truncated": False,
        "columns": [],
        "error": None,
    }
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=seconds)) as con:
            con.execute("PRAGMA query_only = ON").close()
            end = time.monotonic() + seconds
            con.set_progress_handler(lambda: int(time.monotonic() >= end), 1000)
            try:
                con.execute("EXPLAIN " + sql).close()
            except sqlite3.Error as exc:
                error = str(exc)
                result.update(status=_execution_error_status(error), error=error)
                return result
            try:
                with closing(con.execute(sql)) as cursor:
                    rows = cursor.fetchmany(int(max_rows) + 1)
                    truncated = len(rows) > int(max_rows)
                    count = min(len(rows), int(max_rows))
                    status = "normal_result" if rows else "empty_result"
                    result.update(
                        status=status,
                        ok=status == "normal_result",
                        executed=True,
                        row_count=count,
                        truncated=truncated,
                        columns=[str(item[0]) for item in (cursor.description or [])],
                    )
            except sqlite3.Error as exc:
                error = str(exc)
                result.update(status=_execution_error_status(error), error=error)
    except sqlite3.Error as exc:
        result["error"] = str(exc)
    return result


def prf(pred, gold):
    tp = len(pred & gold)
    p = tp / len(pred) if pred else float(not gold)
    r = tp / len(gold) if gold else float(not pred)
    return {"precision": p, "recall": r, "f1": 2*p*r/(p+r) if p+r else 0.0}


def evaluate(path, gold, pred, links, seconds):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    result = {"ex": 0}
    with closing(sqlite3.connect(uri, uri=True, timeout=seconds)) as con:
        def read(sql, side, run):
            tables, cols = set(), set()
            def auth(action, table, col, db, trigger):
                if action == sqlite3.SQLITE_READ and table:
                    tables.add(table.casefold())
                    if col:
                        cols.add((table.casefold(), col.casefold()))
                return sqlite3.SQLITE_OK
            con.set_authorizer(auth)
            end = time.monotonic() + seconds
            con.set_progress_handler(lambda: int(time.monotonic() >= end), 1000)
            rows = None
            try:
                con.execute("EXPLAIN " + sql).close()
                if run:
                    rows = Counter(con.execute(sql))
            except sqlite3.Error as exc:
                result[side + "_error"] = str(exc)
            return tables, cols, rows

        gt, gc, gold_rows = read(gold, "gold", bool(pred))
        if pred:
            pt, pc, pred_rows = read(pred, "pred", True)
            result["ex"] = int(gold_rows is not None and pred_rows == gold_rows)
        else:
            pt = {t.casefold() for t in links.get("tables", [])}
            pc = {(t.casefold(), c.casefold()) for t, c in links.get("columns", [])}
        for label, p, g in (("table", pt, gt), ("column", pc, gc)):
            result[label] = dict(prf(p, g), pred=sorted(p), gold=sorted(g))
    return result


def evaluate_many(path, gold, predictions, seconds):
    """同一道题只执行一次 gold，并按现有口径评测多条候选 SQL。"""
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=seconds)) as con:
        con.execute("PRAGMA query_only = ON").close()

        def read(sql, run):
            tables, cols = set(), set()

            def auth(action, table, col, db, trigger):
                if action == sqlite3.SQLITE_READ and table:
                    tables.add(table.casefold())
                    if col:
                        cols.add((table.casefold(), col.casefold()))
                return sqlite3.SQLITE_OK

            con.set_authorizer(auth)
            end = time.monotonic() + seconds
            con.set_progress_handler(lambda: int(time.monotonic() >= end), 1000)
            rows, error = None, None
            try:
                con.execute("EXPLAIN " + sql).close()
                if run:
                    rows = Counter(con.execute(sql))
            except sqlite3.Error as exc:
                error = str(exc)
            return tables, cols, rows, error

        gt, gc, gold_rows, gold_error = read(gold, True)
        results = []
        for pred in predictions:
            result = {"ex": 0}
            if gold_error:
                result["gold_error"] = gold_error
            if pred:
                pt, pc, pred_rows, pred_error = read(pred, True)
                if pred_error:
                    result["pred_error"] = pred_error
                result["ex"] = int(
                    gold_rows is not None and pred_rows is not None and pred_rows == gold_rows
                )
            else:
                pt, pc = set(), set()
            for label, predicted, expected in (
                    ("table", pt, gt), ("column", pc, gc)):
                result[label] = dict(
                    prf(predicted, expected),
                    pred=sorted(predicted),
                    gold=sorted(expected),
                )
            results.append(result)
    return results
