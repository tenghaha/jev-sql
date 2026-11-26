"""Batched JEV relevance decisions and offline set evaluation."""
import sqlite3
from contextlib import closing
from pathlib import Path

from .gt_eval import prf
from .llm import jev_call


def _noul(answer, key):
    score = answer.get("noul", answer.get("yes"))
    if type(score) not in (int, float) or not 0 <= score <= 1:
        raise ValueError(f"invalid noul score for {key}")
    return score


def predict(state, cards, schema, cfg, record, call=jev_call, trace=None):
    settings = cfg["relevance"]
    bidirectional = bool(settings.get("bidirectional", False))

    def stage(level, candidates):
        threshold = settings[level + "_threshold"]
        if not 0 <= threshold <= 1:
            raise ValueError(f"invalid {level} threshold")
        options = {f"{level[0]}{i}": c for i, c in enumerate(candidates)}
        questions = {}
        for key, card in options.items():
            name = card["name"] if level == "table" else f"{card['table']}.{card['name']}"
            questions[key] = {"type": "noul", "instructions":
                              f"Is the {level} {name} potentially applicable to answering the question?"}
            if bidirectional:
                # reverse phrasing: positive means the candidate is unrelated
                questions[key + "r"] = {"type": "noul", "instructions":
                                        f"Is the {level} {name} completely unrelated to the question?"}
        selected = []
        if questions:
            payload = {**state, "candidates": options, "task":
                       "Identify all relevant schema elements, including those needed for joins, "
                       "filters, grouping and ordering. Judge each candidate independently."}
            result = call(payload, questions, cfg)
            if trace is not None:
                trace.append({"stage": level, "state": payload, "questions": questions,
                              "answers": result["answers"], "usage": result.get("usage")})
            record["calls"].append({"stage": level, "questions": len(questions),
                                    "usage": result.get("usage")})
            for key, card in options.items():
                forward = _noul(result["answers"][key], key)
                if not bidirectional:
                    record["scores"][level].append({**card, "score": forward})
                    if forward >= threshold:
                        selected.append(card)
                    continue
                reverse = _noul(result["answers"][key + "r"], key + "r")
                # only drop when both signals agree: reverse says unrelated and
                # forward says not applicable; a single negative is not enough
                keep = forward >= threshold or reverse < threshold
                record["scores"][level].append({**card, "forward": forward,
                                                "reverse": reverse, "kept": keep})
                if keep:
                    selected.append(card)
        return selected

    tables = stage("table", [{k: t.get(k) for k in ("name", "summary", "neighbours", "rows", "n_columns")}
                             for t in cards["tables"]])
    chosen = {t["name"] for t in tables}
    record["tables"] = sorted(chosen)
    columns = stage("column", [
        {"table": t["name"], "name": c["name"], "type": c["type"],
         "sample": str(c["sample"] if c.get("sample") is not None else "")[:settings["sample_chars"]]}
        for t in schema["tables"] if t["name"] in chosen for c in t["columns"]])
    record["columns"] = sorted((c["table"], c["name"]) for c in columns)


def evaluate_links(path, sql, record):
    gold_tables, gold_columns = set(), set()

    def auth(action, table, column, db, trigger):
        if action == sqlite3.SQLITE_READ and table:
            gold_tables.add(table.casefold())
            if column:
                gold_columns.add((table.casefold(), column.casefold()))
        return sqlite3.SQLITE_OK

    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.set_authorizer(auth)
        db.execute("EXPLAIN " + sql).close()
    tables = {t.casefold() for t in record["tables"]}
    cols = {(t.casefold(), c.casefold()) for t, c in record["columns"]}
    return {"table": dict(prf(tables, gold_tables), gold=sorted(gold_tables)),
            "column": dict(prf(cols, gold_columns), gold=sorted(gold_columns)),
            "column_srr": int(gold_columns <= cols) if gold_columns else None}
