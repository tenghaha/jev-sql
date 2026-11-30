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


def _execution_rank(row: dict) -> int:
    status = (row.get("execution_check") or {}).get("status")
    if status == "normal_result":
        return 2
    if status in (None, "empty_result"):
        return 1
    return 0


def choose(rows: list[dict], k: int) -> dict | None:
    """Best round up to ``k``: checker, executable, JEV scores, earlier round."""
    valid = [row for row in rows if row.get("valid") and row.get("sql") and row["k"] <= k]
    if not valid:
        return None
    return max(valid, key=lambda row: (_execution_rank(row),
                                       _executed(row.get("metrics") or {}),
                                       row.get("execution_score") or 0.0,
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
    """Token totals per client; checklist/SQL use the LLM, other stages use JEV."""
    llm_stages = {"requirements", "requirement_expansion", "sql"}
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


def _problem_type(problem: str) -> str:
    message = str(problem).casefold()
    if "parse error" in message or "empty sql" in message or "exactly one statement" in message:
        return "syntax_error"
    if any(text in message for text in (
            "unknown column", "unknown alias", "ambiguous column",
            "not in the allowed set", "no from relation")):
        return "semantic_error"
    if "empty model output" in message or "no json object" in message:
        return "model_output_error"
    return "other"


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
    stop_counts, stop_ex = Counter(), Counter()
    best_k_counts, checker_statuses = Counter(), Counter()
    transition_counts, problem_types = Counter(), Counter()
    round_diagnostics: dict[int, Counter] = {}
    execution_score_total = execution_score_count = 0
    no_valid_sql = no_normal_result = execution_rescued = 0
    expansion_attempts = expansion_failures = requirements_added = 0
    expansion_questions = questions_with_additions = 0
    initial_requirements_total = final_requirements_total = 0
    execution_enabled = bool((cfg["em"].get("execution_check") or {}).get("enabled", False))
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
            initial_requirements_total += len(record.get("initial_requirements") or [])
            final_requirements_total += len(record.get("requirements") or [])
            db_path = Path(cfg["databases_dir"]) / item["db_id"] / (item["db_id"] + ".sqlite")
            seconds = float(cfg["eval"]["exec_seconds"])
            question_expanded = question_added = False
            for row in record["iterations"]:
                rounds_total += 1
                round_stats = round_diagnostics.setdefault(row["k"], Counter())
                round_stats["attempted"] += 1
                if row.get("valid") and row.get("sql"):
                    valid_rounds += 1
                    round_stats["valid_sql"] += 1
                    row["metrics"] = pool.submit(evaluate, db_path, item["SQL"], row["sql"], {},
                                                 seconds).result()
                else:
                    row["metrics"] = {"ex": 0}
                    for problem in row.get("problems") or []:
                        problem_types[_problem_type(problem)] += 1
                round_stats["ex"] += row["metrics"].get("ex", 0)
                check = row.get("execution_check") or {}
                status = check.get("status")
                if status:
                    checker_statuses[status] += 1
                    round_stats[status] += 1
                if row.get("execution_score") is not None:
                    execution_score_total += float(row["execution_score"])
                    execution_score_count += 1
                expansion = row.get("requirement_expansion") or {}
                if expansion.get("triggered"):
                    expansion_attempts += 1
                    question_expanded = True
                    if not expansion.get("ok"):
                        expansion_failures += 1
                added_count = len(row.get("requirements_added") or [])
                if added_count:
                    requirements_added += added_count
                    question_added = True
                    round_stats["requirements_added"] += added_count
            expansion_questions += int(question_expanded)
            questions_with_additions += int(question_added)
            valid_sequence = [row for row in record["iterations"]
                              if row.get("valid") and row.get("sql")]
            for previous, current in zip(valid_sequence, valid_sequence[1:]):
                transition_counts[
                    f"{previous['metrics'].get('ex', 0)}->{current['metrics'].get('ex', 0)}"
                ] += 1
            statuses = [(row.get("execution_check") or {}).get("status")
                        for row in record["iterations"]]
            statuses = [status for status in statuses if status]
            if statuses and statuses[0] != "normal_result" and "normal_result" in statuses[1:]:
                execution_rescued += 1
            if not valid_sequence:
                no_valid_sql += 1
            if execution_enabled and "normal_result" not in statuses:
                no_normal_result += 1
            if record.get("status") == "ok":
                final = choose(record["iterations"], cfg["em"]["max_iterations"])
                record["best_k"] = final["k"] if final else None
                record["sql"] = final["sql"] if final else None
                metrics = final["metrics"] if final else pool.submit(
                    evaluate, db_path, item["SQL"], "", {}, seconds).result()
                record["metrics"] = metrics
                evaluated += 1
                stop = record.get("stopped") or "unknown"
                stop_counts[stop] += 1
                stop_ex[stop] += metrics["ex"]
                best_k_counts[str(record["best_k"]) if record["best_k"] is not None else "none"] += 1
                totals["ex"] += metrics["ex"]
                for level in ("table", "column"):
                    for key in ("precision", "recall", "f1"):
                        totals[f"{level}_{key}"] += metrics[level][key]
                value = _srr(metrics)
                if value is not None:
                    totals["column_srr"] += value
                    covered += 1
                for k in range(1, int(cfg["em"]["max_iterations"]) + 1):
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
        "ex_at": {
            f"ex@{k}": round(ex_at[k] / evaluated, 4) if evaluated else None
            for k in range(1, int(cfg["em"]["max_iterations"]) + 1)
        },
        "macro": {f"{level}_{key}": mean(f"{level}_{key}", evaluated)
                  for level in ("table", "column") for key in ("precision", "recall", "f1")} | {
            "ex": mean("ex", evaluated), "column_srr": mean("column_srr", covered),
            "requirement_coverage": mean("coverage", evaluated)},
        "valid_sql_rate": round(valid_rounds / rounds_total, 4) if rounds_total else None,
        "mean_rounds": round(rounds_total / len(questions), 2) if questions else None,
        "jev_questions": jev_questions,
        "diagnostics": {
            "stop_reasons": {
                key: {"questions": stop_counts[key],
                      "ex": round(stop_ex[key] / stop_counts[key], 4)}
                for key in sorted(stop_counts)
            },
            "best_k": dict(sorted(best_k_counts.items())),
            "no_valid_sql": no_valid_sql,
            "m_step_problem_types": dict(problem_types),
            "round_transitions": dict(transition_counts),
            "per_round": {
                str(k): {
                    **dict(stats),
                    "valid_sql_rate": round(stats["valid_sql"] / stats["attempted"], 4)
                    if stats["attempted"] else None,
                    "ex_rate": round(stats["ex"] / stats["attempted"], 4)
                    if stats["attempted"] else None,
                }
                for k, stats in sorted(round_diagnostics.items())
            },
            "execution_check": {
                "enabled": execution_enabled,
                "statuses": dict(checker_statuses),
                "normal_result_rate": (
                    round(checker_statuses["normal_result"] / sum(checker_statuses.values()), 4)
                    if checker_statuses else None
                ),
                "mean_jev_score": (
                    round(execution_score_total / execution_score_count, 4)
                    if execution_score_count else None
                ),
                "rescued_questions": execution_rescued,
                "questions_without_normal_result": no_normal_result,
            },
            "requirement_expansion": {
                "enabled": bool(
                    (cfg["em"].get("requirement_expansion") or {}).get("enabled", False)
                ),
                "attempts": expansion_attempts,
                "questions_triggered": expansion_questions,
                "failures": expansion_failures,
                "requirements_added": requirements_added,
                "questions_with_additions": questions_with_additions,
                "initial_mean": (
                    round(initial_requirements_total / len(questions), 4)
                    if questions else None
                ),
                "final_mean": (
                    round(final_requirements_total / len(questions), 4)
                    if questions else None
                ),
            },
        },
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
