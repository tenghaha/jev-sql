import base64
import json
from collections import deque
from concurrent.futures import ThreadPoolExecutor

import apsw
from sqlglot.errors import SqlglotError

from .api import Client, ReviewFailed
from .data import append, digest, execute, lines, schema, snapshot
from .verifier import QUESTIONS, mask


def encode(rows):
    return [
        [
            {"blob": base64.b64encode(v).decode()} if isinstance(v, bytes) else v
            for v in row
        ]
        for row in rows
    ]


def decode(rows):
    return [
        tuple(
            base64.b64decode(v["blob"], validate=True) if isinstance(v, dict) else v
            for v in row
        )
        for row in rows
    ]


def identity(x):
    return dict(
        qid=x["qid"],
        db_id=x["db_id"],
        source=digest([x[k] for k in ("question", "evidence", "gold")]),
    )


def check(r, x):
    if "source" in r and r["source"] != identity(x)["source"]:
        raise ValueError("review mismatch")
    verdicts = r["verdicts"]
    if (
        r["qid"] != x["qid"]
        or r["db_id"] != x["db_id"]
        or len(verdicts) != 2
        or not all(type(v) == bool for v in verdicts)
        or r["keep"] is not any(verdicts)
    ):
        raise ValueError("review mismatch")


def _ordered(fn, items, workers):
    if workers == 1:
        yield from map(fn, items)
        return
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = deque()
        for item in items:
            pending.append(pool.submit(fn, item))
            if len(pending) == workers:
                yield pending.popleft().result()
        while pending:
            yield pending.popleft().result()


def prepare(args, data):
    if not data or len({x["qid"] for x in data}) != len(data):
        raise ValueError("empty data or duplicate question ID")
    out = args.output
    source = out / "source.json"
    meta = dict(
        skip=args.skip,
        reuse=snapshot(args.reuse) if args.reuse else None,
        dataset=digest([identity(x) for x in data]),
    )
    if source.exists():
        if json.loads(source.read_text()) != meta:
            raise ValueError("use a separate output for different inputs")
    else:
        with source.open("x") as f:
            json.dump(meta, f)
    workers = getattr(args, "workers", 1)
    rpm = getattr(args, "rpm", None)
    if workers < 1 or (rpm is not None and rpm < 1):
        raise ValueError("workers and rpm must be positive")
    if workers > 1 and rpm is None:
        rpm = 30
    api = Client(out / "review-cache.jsonl", max_calls=args.max_calls, rpm=rpm)
    old = list(lines(out / "train_annotations.jsonl"))
    reviews = list(lines(args.reuse or out / "reviews.jsonl"))
    recorded = {v["qid"] for v in lines(out / "reviews.jsonl")}
    if args.reuse and len(reviews) != len(data):
        raise ValueError("coverage")
    byid = {r["qid"]: r for r in reviews}
    if len(byid) != len(reviews):
        raise ValueError("duplicate review")
    if args.reuse:
        for x in data:
            check(byid[x["qid"]], x)
    if len(old) > len(data):
        raise ValueError("limit")
    for i, prev in enumerate(old):
        x = data[i]
        if any(prev[k] != v for k, v in identity(x).items()) or (
            "snapshot" in prev and prev["snapshot"] != snapshot(x["path"])
        ):
            raise ValueError("changed data")

    def inspect_sample(x):
        rec = identity(x)
        rec.update(version=1, accepted=False)
        try:
            ddl, _ = schema(x["path"])
            rec["snapshot"] = snapshot(x["path"])
        except (FileNotFoundError, apsw.CantOpenError):
            return dict(**rec, status="missing_db"), None, None
        # Validate Gold locally before spending any reviewer calls.
        try:
            if not isinstance(x["gold"], str) or not x["gold"].strip():
                raise ValueError("missing SQL")
            rec["mask"] = mask(x["gold"])
        except (ValueError, SqlglotError, RecursionError):
            return dict(**rec, status="parse"), None, None
        status, rows = execute(x["path"], x["gold"], ddl, seconds=30)
        if status != "ok" or not rows:
            rec["status"] = status if status != "ok" else "gold_empty"
            return rec, None, None
        review = byid.get(x["qid"])
        if not args.skip and review is None:
            try:
                votes = [api.review(j, x, ddl)["correct"] for j in (1, 2)]
            except ReviewFailed as exc:
                rec.update(status="review_failed", error=str(exc))
                return rec, None, None
            review = dict(
                **identity(x), verdicts=votes, keep=any(votes),
                disagree=votes[0] != votes[1],
            )
        if review is not None:
            check(review, x)
            if not review["keep"]:
                return dict(**rec, status="rejected"), None, review
        return rec, rows, review

    def save_result(i, rec, rows):
        content = encode(rows)
        path = out / f"{i}.jsonl"
        if path.exists():
            if list(lines(path)) != content:
                raise ValueError("orphan mismatch")
        else:
            partial = path.with_suffix(".partial")
            with partial.open("w") as f:
                for row in content:
                    print(json.dumps(row), file=f)
            partial.replace(path)
        rec.update(
            status="ok", accepted=True, n=len(rows), cols=len(rows[0]), result=digest(content)
        )

    # Keep at most one result per worker in memory. Only the coordinator
    # commits annotations, so a restart always sees a contiguous prefix.
    for i, (rec, rows, review) in enumerate(
        _ordered(inspect_sample, data[len(old):], workers), start=len(old)
    ):
        if review is not None and rec["qid"] not in recorded:
            append(out / "reviews.jsonl", review)
        if rows is not None:
            save_result(i, rec, rows)
        append(out / "train_annotations.jsonl", rec)
        print(rec["qid"], rec["status"], rec.get("error", ""), api.stats.copy(), flush=True)
    records = list(lines(out / "train_annotations.jsonl"))
    manifest = dict(
        version=1,
        checksum=digest(records),
        indices=[i for i, r in enumerate(records) if r["accepted"]],
    )
    path = out / "manifest.json"
    if not path.exists():
        with path.open("x") as f:
            json.dump(manifest, f)
    elif json.loads(path.read_text()) != manifest:
        raise ValueError("manifest mismatch")


def training(data, out):
    entries = list(lines(out / "train_annotations.jsonl"))
    manifest = json.loads((out / "manifest.json").read_text())
    if len(entries) != len(data) or manifest != dict(
        version=1,
        checksum=digest(entries),
        indices=[i for i, r in enumerate(entries) if r["accepted"]],
    ):
        raise ValueError("manifest")
    for i in manifest["indices"]:
        x, r = data[i], entries[i]
        path = out / f"{i}.jsonl"
        content = list(lines(path))
        if (
            r["version"] != 1
            or any(r[k] != v for k, v in identity(x).items())
            or snapshot(x["path"]) != r["snapshot"]
            or not content
            or len(content) != r["n"]
            or any(len(row) != r["cols"] for row in content)
            or digest(content) != r["result"]
            or not set(r["mask"]) <= QUESTIONS.keys()
            or not r["mask"]
        ):
            raise ValueError("annotation mismatch")
        yield dict(
            {k: v for k, v in x.items() if k != "gold"},
            mask=r["mask"],
            rows=decode(content),
        )
