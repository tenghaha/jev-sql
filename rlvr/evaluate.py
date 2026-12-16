"""Independent BIRD EX. Use SQLite default DQS and set equality."""

import argparse
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from .data import load, sample_id, samples


def bmk(path, sql, gold, timeout=30):
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout)
    ) as db:
        db.execute("pragma query_only=on")
        end = time.monotonic() + timeout
        db.set_progress_handler(lambda: time.monotonic() > end, 1000)
        db.set_authorizer(
            lambda op, *_: (
                sqlite3.SQLITE_OK
                if op
                in (
                    sqlite3.SQLITE_SELECT,
                    sqlite3.SQLITE_FUNCTION,
                    sqlite3.SQLITE_READ,
                    sqlite3.SQLITE_RECURSIVE,
                )
                else sqlite3.SQLITE_DENY
            )
        )
        try:
            return int(set(db.execute(sql)) == set(db.execute(gold)))
        except (sqlite3.Error, UnicodeError):
            return 0


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("run", type=Path)
    p.add_argument("--root", default="BIRD")
    p.add_argument("--limit", type=int, default=1)
    a = p.parse_args()
    run = load(a.run / "run.json")
    if run["task"] != "infer":
        raise ValueError("inference only")
    if not 0 < a.limit <= run["count"]:
        raise ValueError("evaluation limit outside inference run")
    first = passed = total = 0
    for i, x in enumerate(samples(a.root, run["split"], a.limit)):
        batch = load(a.run / f"batch{i}.json")
        if (
            batch["sample_id"] != sample_id(x)
            or len(batch["group"]) != run["cfg"]["group"]
        ):
            raise ValueError("identity mismatch")
        values = [bmk(x["path"], r["sql"], x["gold"]) for r in batch["group"]]
        first += values[0]
        passed += any(values)
        total += 1
    if total != a.limit:
        raise ValueError("incomplete evaluation split")
    print(dict(n=total, EX=first / total, pass_at_k=passed / total))
