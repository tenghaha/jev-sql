"""Offline only. Select tau on a held-out subset excluded from training."""

import argparse
from pathlib import Path

from dotenv import load_dotenv
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from .api import Client
from .data import link, samples, schema
from .rollout import scores
from .verifier import parse


def gold_tables(sql):
    return {
        source.name.lower()
        for s in traverse_scope(parse(sql))
        for source in s.sources.values()
        if isinstance(source, exp.Table)
    }


if __name__ == "__main__":
    load_dotenv()
    p = argparse.ArgumentParser()
    p.add_argument("--root", default="BIRD")
    p.add_argument("--limit", type=int, default=2)
    p.add_argument("--output", type=Path, required=True)
    a = p.parse_args()
    a.output.mkdir(parents=True, exist_ok=True)
    api = Client(a.output / "cache.jsonl")
    stats = {i / 100: [0, 0] for i in range(101)}
    n = 0
    for x in samples(a.root, "train", a.limit):
        ddl, g = schema(x["path"])
        pr = scores(api, x, ddl)
        gold = gold_tables(x["gold"])
        n += 1
        for tau, v in stats.items():
            chosen = link(g, pr, tau)
            v[0] += not gold.issubset(t.lower() for t in chosen)
            v[1] += len(chosen)
    best = min((v[1], -tau, v[0]) for tau, v in stats.items() if v[0] <= 0.02 * n)
    print(
        dict(tau=-best[1], miss=best[2] / n, mean_tables=best[0] / n, exclude_first=n)
    )
