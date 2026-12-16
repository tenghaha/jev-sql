"""Summarize a run without making any model or API requests."""

import argparse
import collections
import statistics
from pathlib import Path

from .data import load


def report(folder):
    values = collections.defaultdict(list)
    statuses = collections.Counter()
    for file in folder.glob("batch*.json"):
        batch = load(file)
        group = batch["group"]
        values["tables"].append(len(batch["tables"]))
        values["full"].append(batch["full"])
        values["reached_full_after_probe"].append(
            batch["full"] and bool(batch["history"])
        )
        values["expanded"].append(batch["tables"] != batch["initial"])
        values["probe_tokens"].append(
            sum(len(h["probe"]["actions"]) for h in batch["history"])
        )
        values["formal_tokens"].append(sum(len(r["actions"]) for r in group))
        values["seconds"].append(batch["elapsed"])
        if "grad" in batch:
            values["same_execution_score"].append(len({r["e"] for r in group}) == 1)
            for level in range(3):
                values[f"L{level}"].extend(r["level"] == level for r in group)
            values["grad"].append(batch["grad"])
            values["zero_adv"].append(all(not r["adv"] for r in group))
            failed = all(r["level"] != 2 for r in group)
            values["no_L2"].append(failed)
            if failed:
                values["comparable_if_failed"].append(
                    sum(r["level"] == 1 for r in group) >= 2
                )
                values["feedback_if_failed"].append(any(r["adv"] for r in group))
        for r in group:
            statuses[r.get("status", r["stop"])] += 1
            values["mass"].extend(r["alpha"])
            for key in ["e", "s", "kl", "replay_mae"]:
                if r.get(key) is not None:
                    values[key].append(r[key])
            for k, v in r.get("votes", {}).items():
                values["abstain_" + k].append(v == 0)
    print(dict(statuses))
    for k, v in sorted(values.items()):
        if v:
            print(k, len(v), round(statistics.mean(v), 6))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("run", type=Path)
    report(p.parse_args().run)
