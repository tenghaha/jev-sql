"""EM-style loop (v1): JEV initialises and scores, the LLM writes SQL.

Usage (from the repository root):
    python exp_slot_pipeline/scripts/run_em.py --limit 1
    python exp_slot_pipeline/scripts/run_em.py --config exp_slot_pipeline/configs/em_bird_minidev.yaml --limit 5

A config with ``db_id`` restricts the run to one database; without it every
MiniDev question is used.  Each round's SQL is kept, so ``ex@k`` shows what the
loop would have produced had it stopped after ``k`` rounds.  Per-question wall
time and token usage (LLM vs JEV) are recorded in ``records.jsonl`` and
aggregated in ``summary.json``.  ``--debug`` additionally writes
``debug/<question_id>.json``: the checklist prompt, every SQL prompt with its
raw reply, and every JEV state/question set with the raw answers.
"""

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

from slotpipe.config import load_config  # noqa: E402
from slotpipe.em_loop import run_question  # noqa: E402
from slotpipe.gt_eval import evaluate  # noqa: E402


def load(path: str):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _executed(metrics: dict) -> bool:
    return metrics.get("pred_error") is None and metrics.get("ex") is not None


def choose(rows: list[dict], k: int) -> dict | None:
    """Best round up to ``k``: executable, global fit, coverage, earlier round."""
    valid = [row for row in rows if row.get("valid") and row.get("sql") and row["k"] <= k]
    if not valid:
        return None
    return max(valid, key=lambda row: (_executed(row.get("metrics") or {}),
                                       row.get("global_fit") or 0.0,
                                       row.get("coverage") if row.get("coverage") is not None else -1,
                                       -row["k"]))


def _srr(metrics: dict):
    gold = {tuple(x) for x in (metrics.get("column") or {}).get("gold") or []}
    pred = {tuple(x) for x in (metrics.get("column") or {}).get("pred") or []}
    return int(gold <= pred) if gold else None


def _usage_tokens(usage: dict | None) -> tuple[int, int]:
    if not isinstance(usage, dict):
        return 0, 0
    return (int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0),
            int(usage.get("output_tokens") or usage.get("completion_tokens") or 0))


def _tokens(calls: list[dict]) -> dict:
    """Token totals per client; v1 attributes ``requirements`` to the LLM.

    The E-step requirement call shares the stage name with the checklist call,
    so its usage lands in the LLM bucket - kept for parity with v1 artefacts.
    """
    llm_stages = {"requirements", "sql"}
    buckets = {"jev": [0, 0], "llm": [0, 0]}
    for call in calls:
        kind = "llm" if call.get("stage") in llm_stages else "jev"
        sent, received = _usage_tokens(call.get("usage"))
        buckets[kind][0] += sent
        buckets[kind][1] += received
    return {kind: {"input": value[0], "output": value[1]} for kind, value in buckets.items()}


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(q * (len(ordered) - 1)))], 2)


def main() -> int:
    parser = argparse.ArgumentParser(description="EM-style SQL loop (single database).")
    parser.add_argument("--config", default=ROOT / "configs/em_minidev_student_club.yaml")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--iterations", type=int)
    parser.add_argument("--debug", action="store_true",
                        help="also write debug/<question_id>.json with the requirement prompt, "
                             "per-round SQL prompts and every JEV question set with raw answers")
    args = parser.parse_args()

    cfg = load_config(args.config)
    if args.iterations:
        cfg["em"]["max_iterations"] = args.iterations
    db_filter = cfg.get("db_id")
    questions = [q for q in load(cfg["questions_path"])
                 if not db_filter or q["db_id"] == db_filter]
    questions = questions[args.offset:][:args.limit]
    schemas, summaries = ({d["db_id"]: d for d in load(cfg[key])["databases"]}
                          for key in ("schema_path", "db_summary_path"))

    out = Path(cfg["output_dir"]) / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    out.mkdir(parents=True)
    print(f"config={Path(args.config).name} db={db_filter or 'all'} "
          f"rounds={cfg['em']['max_iterations']} questions={len(questions)} "
          f"debug={args.debug} output={out}", flush=True)

    counts, totals = Counter(), Counter()
    ex_at = Counter()
    rounds_total = valid_rounds = covered = evaluated = 0
    jev_questions = 0
    seconds_seen: list[float] = []
    token_totals = {"jev": [0, 0], "llm": [0, 0]}
    with (out / "records.jsonl").open("x", encoding="utf-8") as fh, ProcessPoolExecutor(1) as pool:
        for index, item in enumerate(questions):
            started = time.perf_counter()
            record = {"question_id": item["question_id"], "db_id": item["db_id"],
                      "question": item.get("question"), "calls": [], "iterations": []}
            debug = ({"question_id": item["question_id"], "db_id": item["db_id"]}
                     if args.debug else None)
            inference_started = time.perf_counter()
            try:
                run_question(item, summaries[item["db_id"]], schemas[item["db_id"]], cfg,
                             record, debug=debug)
            except Exception as exc:  # noqa: BLE001 - keep the batch alive
                record.update(status="failed", error=f"{type(exc).__name__}: {exc}")
            record["inference_seconds"] = round(time.perf_counter() - inference_started, 2)
            db_path = Path(cfg["databases_dir"]) / item["db_id"] / (item["db_id"] + ".sqlite")
            seconds = float(cfg["eval"]["exec_seconds"])
            for row in record["iterations"]:
                rounds_total += 1
                if row.get("valid") and row.get("sql"):
                    valid_rounds += 1
                    row["metrics"] = pool.submit(evaluate, db_path, item["SQL"], row["sql"], {},
                                                 seconds).result()
                else:
                    row["metrics"] = {"ex": 0}
            if record.get("status") == "ok":
                final = choose(record["iterations"], cfg["em"]["max_iterations"])
                record["best_k"] = final["k"] if final else None
                record["sql"] = final["sql"] if final else None
                metrics = final["metrics"] if final else pool.submit(
                    evaluate, db_path, item["SQL"], "", {}, seconds).result()
                record["metrics"] = metrics
                evaluated += 1
                totals["ex"] += metrics["ex"]
                for level in ("table", "column"):
                    for key in ("precision", "recall", "f1"):
                        totals[f"{level}_{key}"] += metrics[level][key]
                value = _srr(metrics)
                if value is not None:
                    totals["column_srr"] += value
                    covered += 1
                for k in (1, 2):
                    picked = choose(record["iterations"], k)
                    ex_at[k] += (picked["metrics"]["ex"] if picked else 0)
                if final and final.get("coverage") is not None:
                    totals["coverage"] += final["coverage"]
                    record["coverage"] = final["coverage"]
            jev_questions += sum(call.get("questions", 0) for call in record["calls"])
            record["tokens"] = _tokens(record["calls"])
            for kind in ("jev", "llm"):
                token_totals[kind][0] += record["tokens"][kind]["input"]
                token_totals[kind][1] += record["tokens"][kind]["output"]
            record["seconds"] = round(time.perf_counter() - started, 2)
            seconds_seen.append(record["seconds"])
            if debug is not None:
                debug_dir = out / "debug"
                debug_dir.mkdir(exist_ok=True)
                debug.update({"status": record.get("status"), "best_k": record.get("best_k"),
                              "final_sql": record.get("sql"),
                              "requirements_ok": record.get("requirements_ok"),
                              "metrics": record.get("metrics"),
                              "seconds": record["seconds"], "tokens": record["tokens"]})
                (debug_dir / f"{item['question_id']}.json").write_text(
                    json.dumps(debug, ensure_ascii=False, indent=1), encoding="utf-8")
            counts[record.get("status", "failed")] += 1
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            fh.flush()
            print(f"[{index + 1}/{len(questions)}] qid={item['question_id']} "
                  f"status={record.get('status')} best_k={record.get('best_k')} "
                  f"ex={record.get('metrics', {}).get('ex')} rounds={len(record['iterations'])} "
                  f"{record['seconds']}s tokens={record['tokens']['jev']['input'] + record['tokens']['llm']['input']}"
                  f"+{record['tokens']['jev']['output'] + record['tokens']['llm']['output']}",
                  flush=True)

    def mean(key: str, denominator: int) -> float | None:
        return round(totals[key] / denominator, 4) if denominator else None

    summary = {
        "config": Path(args.config).name, "db_id": db_filter or "all",
        "rounds": cfg["em"]["max_iterations"], "questions": len(questions),
        "status": dict(counts), "evaluated": evaluated,
        "ex_at": {f"ex@{k}": round(ex_at[k] / evaluated, 4) if evaluated else None for k in (1, 2)},
        "macro": {f"{level}_{key}": mean(f"{level}_{key}", evaluated)
                  for level in ("table", "column") for key in ("precision", "recall", "f1")} | {
            "ex": mean("ex", evaluated), "column_srr": mean("column_srr", covered),
            "requirement_coverage": mean("coverage", evaluated)},
        "valid_sql_rate": round(valid_rounds / rounds_total, 4) if rounds_total else None,
        "mean_rounds": round(rounds_total / len(questions), 2) if questions else None,
        "jev_questions": jev_questions,
        "debug": bool(args.debug),
        "seconds": {"total": round(sum(seconds_seen), 2),
                    "mean": round(sum(seconds_seen) / len(seconds_seen), 2) if seconds_seen else None,
                    "p50": _percentile(seconds_seen, 0.50),
                    "p95": _percentile(seconds_seen, 0.95),
                    "max": round(max(seconds_seen), 2) if seconds_seen else None},
        "tokens": {
            "jev": {"input": token_totals["jev"][0], "output": token_totals["jev"][1]},
            "llm": {"input": token_totals["llm"][0], "output": token_totals["llm"][1]},
            "total": {"input": token_totals["jev"][0] + token_totals["llm"][0],
                      "output": token_totals["jev"][1] + token_totals["llm"][1]},
            "mean_per_question": {
                "input": round((token_totals["jev"][0] + token_totals["llm"][0]) / len(questions), 1)
                if questions else None,
                "output": round((token_totals["jev"][1] + token_totals["llm"][1]) / len(questions), 1)
                if questions else None},
        },
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(summary)
    return int(bool(counts.get("failed") or counts.get("eval_failed")))


if __name__ == "__main__":
    raise SystemExit(main())
