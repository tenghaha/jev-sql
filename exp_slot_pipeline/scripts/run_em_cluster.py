"""Run EM v1.3 multi-candidate result clustering."""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from slotpipe.candidate_features import choose_representative  # noqa: E402
from slotpipe.config import load_config  # noqa: E402
from slotpipe.em_cluster_loop import run_question  # noqa: E402
from slotpipe.gt_eval import evaluate_many  # noqa: E402
from slotpipe.result_cluster import archive_score  # noqa: E402


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def usage_tokens(usage):
    if not isinstance(usage, dict):
        return 0, 0
    return (
        int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0),
        int(usage.get("output_tokens") or usage.get("completion_tokens") or 0),
    )


def token_totals(calls):
    llm_stages = {"requirements", "candidate_generation"}
    totals = {"llm": [0, 0], "jev": [0, 0]}
    for call in calls:
        client = "llm" if call.get("stage") in llm_stages else "jev"
        sent, received = usage_tokens(call.get("usage"))
        totals[client][0] += sent
        totals[client][1] += received
    return {
        client: {"input": value[0], "output": value[1]}
        for client, value in totals.items()
    }


def percentile(values, q):
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(q * (len(ordered) - 1)))], 2)


def srr(metrics):
    gold = {tuple(item) for item in (metrics.get("column") or {}).get("gold") or []}
    pred = {tuple(item) for item in (metrics.get("column") or {}).get("pred") or []}
    return int(gold <= pred) if gold else None


def select_up_to(iterations, k):
    rows = [row for row in iterations if row["k"] <= k]
    appearances = Counter(
        cluster["fingerprint"]
        for row in rows
        for cluster in row.get("clusters") or []
    )
    entries = []
    for row in rows:
        candidates = {candidate["id"]: candidate for candidate in row["candidates"]}
        for cluster in row.get("clusters") or []:
            representative = choose_representative(cluster, candidates)
            entries.append({
                "k": row["k"],
                "cluster": cluster,
                "candidate": representative,
                "score": archive_score(cluster, appearances[cluster["fingerprint"]]),
            })
    if entries:
        return max(
            entries,
            key=lambda entry: (
                entry["score"],
                entry["candidate"].get("structure_quality", 0.0),
                -entry["k"],
            ),
        )
    empty = [
        {"k": row["k"], "candidate": candidate}
        for row in rows
        for candidate in row["candidates"]
        if (candidate.get("execution") or {}).get("status") == "empty_result"
    ]
    if empty:
        return max(
            empty,
            key=lambda entry: (
                entry["candidate"].get("structure_quality", 0.0),
                -entry["k"],
            ),
        )
    return None


def attach_offline_metrics(record, db_path, gold, seconds, pool):
    candidates = [
        candidate
        for row in record.get("iterations") or []
        for candidate in row.get("candidates") or []
    ]
    if candidates:
        metrics = pool.submit(
            evaluate_many,
            db_path,
            gold,
            [candidate.get("sql") or "" for candidate in candidates],
            seconds,
        ).result()
        for candidate, result in zip(candidates, metrics):
            candidate["metrics"] = result
    for row in record.get("iterations") or []:
        by_id = {candidate["id"]: candidate for candidate in row["candidates"]}
        for cluster in row.get("clusters") or []:
            member = by_id[cluster["member_ids"][0]]
            cluster["offline_ex"] = member["metrics"]["ex"]

    best = record.get("best")
    selected = None
    if best:
        selected = next(
            (
                candidate
                for row in record["iterations"] if row["k"] == best["k"]
                for candidate in row["candidates"]
                if candidate["id"] == best["candidate_id"]
            ),
            None,
        )
    if selected:
        record["metrics"] = selected["metrics"]
        record["best_k"] = best["k"]
    else:
        record["metrics"] = pool.submit(
            evaluate_many, db_path, gold, [""], seconds
        ).result()[0]
        record["best_k"] = None


def main():
    parser = argparse.ArgumentParser(description="EM v1.3 result-cluster loop")
    parser.add_argument(
        "--config",
        default=ROOT / "configs/em13_cluster_bird_minidev.yaml",
    )
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--iterations", type=int)
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()

    cfg = load_config(args.config)
    if args.iterations:
        cfg["em_cluster"]["max_iterations"] = args.iterations
    db_filter = cfg.get("db_id")
    questions = [
        item for item in load(cfg["questions_path"])
        if not db_filter or item["db_id"] == db_filter
    ]
    questions = questions[args.offset:][:args.limit]
    schemas, summaries = (
        {item["db_id"]: item for item in load(cfg[key])["databases"]}
        for key in ("schema_path", "db_summary_path")
    )

    out = Path(cfg["output_dir"]) / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    out.mkdir(parents=True)
    print(
        f"config={Path(args.config).name} db={db_filter or 'all'} "
        f"rounds={cfg['em_cluster']['max_iterations']} questions={len(questions)} "
        f"debug={args.debug} output={out}",
        flush=True,
    )

    counts = Counter()
    totals = Counter()
    stop_counts = Counter()
    candidate_counts = Counter()
    execution_statuses = Counter()
    escalation_reasons_seen = Counter()
    per_round: dict[int, Counter] = {}
    ex_at = Counter()
    transitions = Counter()
    seconds_seen = []
    token_sum = {"llm": [0, 0], "jev": [0, 0]}
    evaluated = covered = oracle_hits = escalated_questions = stable_questions = 0
    cluster_total = top_gamma_total = entropy_total = top_alignment_total = 0.0
    posterior_rounds = entropy_rounds = 0

    with (out / "records.jsonl").open("x", encoding="utf-8") as file, \
            ProcessPoolExecutor(1) as pool:
        for position, item in enumerate(questions, start=1):
            started = time.perf_counter()
            record = {
                "question_id": item["question_id"],
                "db_id": item["db_id"],
                "question": item["question"],
                "calls": [],
                "iterations": [],
            }
            debug = (
                {"question_id": item["question_id"], "db_id": item["db_id"]}
                if args.debug else None
            )
            try:
                run_question(
                    item,
                    summaries[item["db_id"]],
                    schemas[item["db_id"]],
                    cfg,
                    record,
                    debug=debug,
                )
                db_path = (
                    Path(cfg["databases_dir"]) / item["db_id"]
                    / f"{item['db_id']}.sqlite"
                )
                attach_offline_metrics(
                    record,
                    db_path,
                    item["SQL"],
                    float(cfg["eval"]["exec_seconds"]),
                    pool,
                )
            except Exception as exc:  # noqa: BLE001 - keep a limited batch alive
                record.update(status="failed", error=f"{type(exc).__name__}: {exc}")

            if record.get("status") == "ok":
                evaluated += 1
                metrics = record["metrics"]
                totals["ex"] += metrics["ex"]
                for level in ("table", "column"):
                    for key in ("precision", "recall", "f1"):
                        totals[f"{level}_{key}"] += metrics[level][key]
                value = srr(metrics)
                if value is not None:
                    totals["column_srr"] += value
                    covered += 1
                stop_counts[record.get("stopped") or "unknown"] += 1
                oracle = int(any(
                    candidate.get("metrics", {}).get("ex")
                    for row in record["iterations"]
                    for candidate in row["candidates"]
                ))
                oracle_hits += oracle
                selected_ex = []
                for k in range(1, int(cfg["em_cluster"]["max_iterations"]) + 1):
                    selected = select_up_to(record["iterations"], k)
                    value = (
                        selected["candidate"].get("metrics", {}).get("ex", 0)
                        if selected else 0
                    )
                    ex_at[k] += value
                    selected_ex.append(value)
                for left, right in zip(selected_ex, selected_ex[1:]):
                    transitions[f"{left}->{right}"] += 1
            counts[record.get("status", "failed")] += 1

            question_escalated = False
            top_fingerprints = []
            for row in record.get("iterations") or []:
                stats = per_round.setdefault(row["k"], Counter())
                stats["questions"] += 1
                candidate_counts[row["candidate_count"]] += 1
                stats[f"candidates_{row['candidate_count']}"] += 1
                for candidate in row["candidates"]:
                    status = (candidate.get("execution") or {}).get("status", "unknown")
                    execution_statuses[status] += 1
                    stats[status] += 1
                clusters = row.get("clusters") or []
                cluster_total += len(clusters)
                stats["clusters"] += len(clusters)
                if clusters:
                    top = max(clusters, key=lambda value: value["responsibility"])
                    top_gamma_total += top["responsibility"]
                    top_alignment_total += top["alignment"]
                    posterior_rounds += 1
                    top_fingerprints.append(top["fingerprint"])
                entropy = (row.get("posterior") or {}).get("entropy")
                if entropy is not None:
                    entropy_total += entropy
                    entropy_rounds += 1
                for reason in row.get("escalation_reasons") or []:
                    escalation_reasons_seen[reason] += 1
                if row["candidate_count"] == 8:
                    question_escalated = True
            escalated_questions += int(question_escalated)
            stable_questions += int(any(
                left == right for left, right in zip(top_fingerprints, top_fingerprints[1:])
            ))

            record["tokens"] = token_totals(record.get("calls") or [])
            for client in ("llm", "jev"):
                token_sum[client][0] += record["tokens"][client]["input"]
                token_sum[client][1] += record["tokens"][client]["output"]
            record["seconds"] = round(time.perf_counter() - started, 2)
            seconds_seen.append(record["seconds"])
            if debug is not None:
                debug_dir = out / "debug"
                debug_dir.mkdir(exist_ok=True)
                debug.update({
                    "status": record.get("status"),
                    "stopped": record.get("stopped"),
                    "best": record.get("best"),
                    "metrics": record.get("metrics"),
                    "seconds": record["seconds"],
                    "tokens": record["tokens"],
                })
                (debug_dir / f"{item['question_id']}.json").write_text(
                    json.dumps(debug, ensure_ascii=False, indent=1),
                    encoding="utf-8",
                )
            file.write(json.dumps(record, ensure_ascii=False) + "\n")
            file.flush()
            print(
                f"[{position}/{len(questions)}] qid={item['question_id']} "
                f"status={record.get('status')} best_k={record.get('best_k')} "
                f"ex={record.get('metrics', {}).get('ex')} "
                f"rounds={len(record.get('iterations') or [])} "
                f"{record['seconds']}s",
                flush=True,
            )

    def mean(key, denominator):
        return round(totals[key] / denominator, 4) if denominator else None

    summary = {
        "config": Path(args.config).name,
        "db_id": db_filter or "all",
        "questions": len(questions),
        "evaluated": evaluated,
        "status": dict(counts),
        "rounds": cfg["em_cluster"]["max_iterations"],
        "ex_at": {
            f"ex@{k}": round(ex_at[k] / evaluated, 4) if evaluated else None
            for k in range(1, int(cfg["em_cluster"]["max_iterations"]) + 1)
        },
        "macro": {
            **{
                f"{level}_{key}": mean(f"{level}_{key}", evaluated)
                for level in ("table", "column")
                for key in ("precision", "recall", "f1")
            },
            "ex": mean("ex", evaluated),
            "column_srr": mean("column_srr", covered),
            "oracle_ex": round(oracle_hits / evaluated, 4) if evaluated else None,
        },
        "diagnostics": {
            "stop_reasons": dict(stop_counts),
            "candidate_rounds": dict(candidate_counts),
            "escalated_questions": escalated_questions,
            "escalation_reasons": dict(escalation_reasons_seen),
            "execution_statuses": dict(execution_statuses),
            "stable_top_result_questions": stable_questions,
            "mean_clusters_per_round": (
                round(cluster_total / sum(item["questions"] for item in per_round.values()), 4)
                if per_round else None
            ),
            "mean_top_responsibility": (
                round(top_gamma_total / posterior_rounds, 4)
                if posterior_rounds else None
            ),
            "mean_top_alignment": (
                round(top_alignment_total / posterior_rounds, 4)
                if posterior_rounds else None
            ),
            "mean_entropy": (
                round(entropy_total / entropy_rounds, 4) if entropy_rounds else None
            ),
            "round_transitions": dict(transitions),
            "per_round": {
                str(k): dict(value) for k, value in sorted(per_round.items())
            },
        },
        "seconds": {
            "total": round(sum(seconds_seen), 2),
            "mean": round(sum(seconds_seen) / len(seconds_seen), 2)
            if seconds_seen else None,
            "p50": percentile(seconds_seen, 0.5),
            "p95": percentile(seconds_seen, 0.95),
            "max": round(max(seconds_seen), 2) if seconds_seen else None,
        },
        "tokens": {
            "llm": {"input": token_sum["llm"][0], "output": token_sum["llm"][1]},
            "jev": {"input": token_sum["jev"][0], "output": token_sum["jev"][1]},
            "total": {
                "input": token_sum["llm"][0] + token_sum["jev"][0],
                "output": token_sum["llm"][1] + token_sum["jev"][1],
            },
        },
        "debug": bool(args.debug),
    }
    (out / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return int(bool(counts.get("failed")))


if __name__ == "__main__":
    raise SystemExit(main())
