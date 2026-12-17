import hashlib
import itertools
import json
import re
import time
from contextlib import closing
from functools import lru_cache
from pathlib import Path

import apsw
import networkx as nx


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def snapshot(path):
    stat = path.stat()
    return _file_hash(path, stat.st_size, stat.st_mtime_ns)


@lru_cache(128)
def _file_hash(path, size, modified):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def load(path):
    return json.loads(path.read_text(encoding="utf8"))


def lines(path):
    if path.exists():
        with path.open(encoding="utf8") as f:
            for line in f:
                yield json.loads(line)


def append(path, obj):
    with path.open("a", encoding="utf8") as f:
        print(json.dumps(obj, ensure_ascii=False), file=f)


def sample_id(x):
    return digest(
        [x["db_id"], x["qid"], x["question"], x["evidence"], snapshot(x["path"])]
    )


def samples(root, split, limit, *, include_gold=True):
    if limit <= 0:
        raise ValueError("limit must be positive")
    folder, stem, sub = {
        "train": ("train", "train", "train_databases"),
        "mini": ("MINIDEV", "mini_dev_sqlite", "dev_databases"),
        "dev": ("dev_20240627", "dev", "dev_databases"),
    }[split]
    base = Path(root) / folder
    p = base / (stem + ".json")
    if not p.exists() and not p.with_suffix(".jsonl").exists():
        raise FileNotFoundError(p)
    data = load(p) if p.exists() else lines(p.with_suffix(".jsonl"))
    for i, r in enumerate(itertools.islice(data, limit)):
        name = r["db_id"]
        item = dict(
            qid=r.get("question_id", i),
            db_id=name,
            question=r["question"],
            evidence=r.get("evidence") or "",
            path=base / sub / name / (name + ".sqlite"),
        )
        if include_gold:
            item["gold"] = r.get("SQL") if split == "train" else r["SQL"]
        yield item


def connect(path):
    db = apsw.Connection(
        str(path), flags=apsw.SQLITE_OPEN_READONLY, statementcachesize=0
    )
    db.config(apsw.SQLITE_DBCONFIG_DQS_DML, 0)
    db.execute("pragma query_only=on")
    return db


@lru_cache(16)
def schema(path):
    with closing(connect(path)) as db:
        ddl = dict(
            db.execute(
                "select name,sql from sqlite_schema where type='table' and name not glob 'sqlite_*' order by name"
            )
        )
        graph = nx.Graph()
        graph.add_nodes_from(ddl)
        names = {t.lower(): t for t in ddl}
        keys = {}
        columns = {}
        for t in ddl:
            columns[t] = list(
                db.execute("select name,type,pk from pragma_table_info(?)", (t,))
            )
            graph.nodes[t]["compact"] = (
                t
                + "("
                + ", ".join(
                    f"{name} {kind}" + (" PK" if pk else "")
                    for name, kind, pk in columns[t]
                )
                + ")"
            )
            for parent, col, target in db.execute(
                'select "table","from","to" from pragma_foreign_key_list(?)', (t,)
            ):
                other = names.get(parent.lower())
                if other and t != other:
                    graph.nodes[t]["compact"] += f" {col}->{other}.{target or 'PK'}"
                    graph.add_edge(t, other, kind="fk", cost=1)
                    keys.setdefault((other, (target or "").lower()), set()).add(t)
        for key, children in keys.items():
            for a, b in itertools.combinations(sorted(children), 2):
                if not graph.has_edge(a, b):
                    graph.add_edge(a, b, kind="shared", parent=key, cost=1.5)
        # Weak naming evidence is useful on BIRD databases without declared FKs.
        primary = {}
        for t, cols in columns.items():
            for name, _, pk in cols:
                if pk and name.lower().endswith("id") and len(name) > 3:
                    primary.setdefault(name.lower(), []).append(t)
        for t, cols in columns.items():
            for name, _, pk in cols:
                parents = primary.get(name.lower(), [])
                if (
                    not pk
                    and len(parents) == 1
                    and t != parents[0]
                    and not graph.has_edge(t, parents[0])
                ):
                    graph.add_edge(
                        t, parents[0], kind="inferred", column=name, cost=2.5
                    )
        return ddl, graph


def link(graph, scores, tau):
    from networkx.algorithms.approximation import steiner_tree

    chosen = {k for k, v in scores.items() if v >= tau} or {max(scores, key=scores.get)}
    g = graph.copy()
    for a, b, e in g.edges(data=True):
        e["weight"] = e["cost"] + 1 - (scores[a] + scores[b]) / 2
    for nodes in nx.connected_components(g):
        ends = nodes & chosen
        if len(ends) > 1:
            chosen.update(steiner_tree(g.subgraph(nodes), sorted(ends)))
    return chosen


def expand(graph, scores, chosen):
    def priority(k):
        return -scores[k] - max(
            (0.15 / graph[k][j]["cost"] for j in chosen if j in graph[k]), default=0
        ), k

    return chosen | set(sorted(scores.keys() - chosen, key=priority)[:2])


def execute(path, sql, tables, cap=None, seconds=5):
    """cap is the first sufficient row count (N+1 for Training EX)."""
    if not re.match(r"(?is)^\s*(?:select|with)\b", sql) or "\0" in sql:
        return "syntax", []
    allowed = {t.lower() for t in tables}
    denied = []

    def auth(op, a, b, base, source):
        if op == apsw.SQLITE_READ:
            if base in ("main", None) and a.lower() in allowed:
                return apsw.SQLITE_OK
            denied.append(a)
        if op in (apsw.SQLITE_SELECT, apsw.SQLITE_RECURSIVE) or (
            op == apsw.SQLITE_FUNCTION
            and b.lower() not in ("load_extension", "readfile", "writefile")
        ):
            return apsw.SQLITE_OK
        return apsw.SQLITE_DENY

    with closing(connect(path)) as db:
        end = time.monotonic() + seconds
        db.set_progress_handler(lambda: time.monotonic() > end, 1000)
        db.authorizer = auth
        db.limit(apsw.SQLITE_LIMIT_LENGTH, 64 * 1024 * 1024)
        phase = "compile"
        try:
            from apsw import ext

            info = ext.query_info(db, sql)
            if info.query_remaining or not info.is_readonly or info.bindings_count:
                return "syntax", []
            list(db.execute("EXPLAIN " + sql))
            phase = "runtime"
            return "ok", list(itertools.islice(db.execute(sql), cap))
        except apsw.InterruptError:
            return "timeout", []
        except (
            apsw.SQLError,
            apsw.AuthError,
            apsw.TooBigError,
            apsw.MismatchError,
            UnicodeDecodeError,
        ):
            return ("scope" if denied else phase), []
