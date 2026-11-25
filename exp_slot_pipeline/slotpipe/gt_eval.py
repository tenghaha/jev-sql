"""Read-only SQLite evaluation; run in a separate process from inference."""
import sqlite3
import time
from collections import Counter
from contextlib import closing
from pathlib import Path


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
