import collections
import statistics

import sqlglot
from sqlglot import exp as E
from sqlglot.errors import SqlglotError

from .data import execute

QUESTIONS = dict(
    entity="Are the target business entities correct?",
    select="Are the projected expressions correct?",
    join="Are table relationships and multiplicities correct?",
    field="Are the right attributes filtered?",
    predicate="Are values, operators and boundaries correct?",
    agg="Are aggregates and DISTINCT correct?",
    group="Is the grouping granularity correct?",
    rank="Are ordering, extrema and limits correct?",
    logic="Are nested, boolean and set operations correct?",
)


def parse(sql):
    trees = [t for t in sqlglot.parse(sql, read="sqlite") if t is not None]
    if (
        len(trees) != 1
        or not isinstance(trees[0], E.Query)
        or not trees[0].find(E.Select)
        or any(not select.expressions for select in trees[0].find_all(E.Select))
    ):
        raise ValueError("Expected one query")
    return trees[0]


def mask(sql):
    tree = parse(sql)

    def has(*kinds):
        return tree.find(*kinds) is not None

    flags = {"entity", "select"}
    if has(E.Join):
        flags.add("join")
    if has(E.AggFunc, E.Distinct, E.Union, E.Intersect, E.Except):
        flags.add("agg")
    if has(E.Group) or any(w.args.get("partition_by") for w in tree.find_all(E.Window)):
        flags.add("group")
    if has(E.Order, E.Limit, E.Max, E.Min, E.Rank, E.DenseRank, E.RowNumber):
        flags.add("rank")
    if (
        has(E.Subquery, E.SetOperation, E.Not, E.And, E.Or, E.Case, E.CTE, E.Exists)
        or len(list(tree.find_all(E.Select))) > 1
    ):
        flags.add("logic")
    for part in tree.find_all(E.Join, E.Where, E.Having, E.Filter, E.Qualify):
        cond = part.args.get("on") if isinstance(part, E.Join) else part.this
        if cond is None:
            continue
        predicates = list(cond.find_all(E.Predicate))
        if not predicates:
            flags.add("field")
        for p in predicates:
            a, b = p.this, p.expression
            if (
                isinstance(a, E.Column)
                and isinstance(b, E.Column)
                and a.table
                and b.table
                and a.table != b.table
            ):
                flags.add("join")
            else:
                flags.update(["field", "predicate"])
    return [k for k in QUESTIONS if k in flags]


def compare(rows, gold, ordered):
    if len(rows) != len(gold):
        return 0
    return int(
        rows == gold
        if ordered
        else collections.Counter(rows) == collections.Counter(gold)
    )


def verify(x, r, tables):
    if not r["complete"]:
        return dict(level=0, status="generation", e=-0.5)
    status, rows = execute(x["path"], r["sql"], tables, len(x["rows"]) + 1)
    if status == "ok":
        return dict(
            level=2,
            status=status if rows else "empty",
            e=compare(rows, x["rows"], "rank" in x["mask"]),
        )
    try:
        parse(r["sql"])
    except (SqlglotError, ValueError, RecursionError):
        level = 0
    else:
        level = 1
    return dict(level=level, status=status, e=-0.5)


def advantages(group, weight):
    if not 0 <= weight <= 0.2:
        raise ValueError("invalid weight")
    es = [r["e"] for r in group]
    mean, sd = statistics.mean(es), statistics.pstdev(es)
    valid = [r["s"] for r in group if r.get("s") is not None]
    for r in group:
        ex = (r["e"] - mean) / (sd + 1e-6)
        sem = (
            r["s"] - statistics.mean(valid)
            if r.get("s") is not None and len(valid) > 1
            else 0
        )
        r.update(ex_adv=ex, sem_adv=sem, adv=ex + weight * sem)


def reward(x, group, tables, api, ddl, cfg):
    for r in group:
        r.update(verify(x, r, tables), s=None)
    valid = [r for r in group if r["level"]]
    weight = cfg["weight"]
    if weight and len(valid) >= 2:
        qs = QUESTIONS if cfg.get("all_dims") else {k: QUESTIONS[k] for k in x["mask"]}
        for r in valid:
            probs = api.score(x, ddl, qs, r["sql"])
            hi, lo = (0.5, 0.5) if cfg.get("binary") else (0.9, 0.1)
            votes = {
                k: 1 if v >= hi else -1 if v <= lo else 0 for k, v in probs.items()
            }
            r.update(probs=probs, votes=votes, s=statistics.mean(votes.values()))
    advantages(group, weight)
