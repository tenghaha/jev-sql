"""一次调用生成多条 SQL 候选，并评测候选池的成本与上限。"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from slotpipe.config import load_config  # noqa: E402
from slotpipe.em_graph import build_view  # noqa: E402
from slotpipe.em_loop import inspect, normalized, parse_sql  # noqa: E402
from slotpipe.gt_eval import evaluate_many, prf  # noqa: E402
from slotpipe.llm import chat_usage, extract_json  # noqa: E402


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def usage_tokens(usage):
    if not isinstance(usage, dict):
        return 0, 0
    return (
        int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0),
        int(usage.get("output_tokens") or usage.get("completion_tokens") or 0),
    )


def percentile(values, q):
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(q * (len(ordered) - 1)))], 3)


def make_prompt(item, view, count):
    schema = json.dumps(view, ensure_ascii=False, separators=(",", ":"))
    return (
        f"Generate exactly {count} independent candidate SQLite SELECT queries for the "
        "database question below.\n\n"
        f"QUESTION:\n{item['question']}\n\n"
        f"EVIDENCE:\n{item.get('evidence') or '(none)'}\n\n"
        f"FULL SCHEMA GRAPH:\n{schema}\n\n"
        "Rules:\n"
        "- every candidate must be exactly one read-only SELECT statement;\n"
        "- use only listed tables, columns, and join column pairs;\n"
        "- copy literal values from the question or evidence; never invent values;\n"
        "- each candidate must independently attempt to answer the whole question;\n"
        "- explore genuinely different plausible interpretations or SQL structures when "
        "possible, rather than changing only aliases or formatting;\n"
        "- do not include explanations or markdown.\n\n"
        f'Return only JSON: {{"candidates": [{{"sql": "..."}}, ...]}} with exactly '
        f"{count} candidates."
    )


def parse_candidates(answer, count, index, tables):
    if not answer:
        return [], "empty model output"
    try:
        items = extract_json(answer).get("candidates")
        if not isinstance(items, list):
            raise ValueError("missing candidates list")
        candidates = []
        for position, item in enumerate(items[:count], start=1):
            sql = str(item.get("sql") if isinstance(item, dict) else item or "").strip()
            candidate = {"index": position, "sql": sql, "valid": False, "problems": []}
            try:
                tree = parse_sql(sql)
                report = inspect(tree, index, tables)
                if report["problems"]:
                    raise ValueError("; ".join(report["problems"]))
                candidate.update(
                    sql=normalized(tree),
                    valid=True,
                    tables=report["tables"],
                    columns=report["columns"],
                )
            except ValueError as exc:
                candidate["problems"] = [str(exc)]
            candidates.append(candidate)
        return candidates, None
    except ValueError as exc:
        return [], str(exc)


def metric_mean(metrics, level, key):
    return round(sum(item[level][key] for item in metrics) / len(metrics), 4) if metrics else None


def linking_summary(metrics):
    return {
        f"{level}_{key}": metric_mean(metrics, level, key)
        for level in ("table", "column")
        for key in ("precision", "recall", "f1")
    }


def union_metric(record):
    candidates = record["candidates"]
    reference = ((candidates[0].get("metrics") if candidates else None)
                 or record["fallback_metrics"])
    result = {"ex": int(any((c.get("metrics") or {}).get("ex") for c in candidates))}
    for level in ("table", "column"):
        pred = {
            tuple(value)
            for candidate in candidates
            for value in (candidate.get("metrics") or {}).get(level, {}).get("pred", [])
        }
        gold = {tuple(value) for value in reference[level]["gold"]}
        result[level] = dict(prf(pred, gold), pred=sorted(pred), gold=sorted(gold))
    return result


def summarize(records, counts, question_ids):
    groups = {}
    for count in counts:
        rows = [row for row in records if row["candidate_count"] == count]
        candidates = [candidate for row in rows for candidate in row["candidates"]]
        candidate_metrics = [candidate["metrics"] for candidate in candidates]
        top1 = [
            (row["candidates"][0]["metrics"] if row["candidates"]
             else row["fallback_metrics"])
            for row in rows
        ]
        oracle = [
            (max((candidate["metrics"] for candidate in row["candidates"]),
                 key=lambda item: (item["ex"], item["column"]["f1"], item["table"]["f1"]))
             if row["candidates"] else row["fallback_metrics"])
            for row in rows
        ]
        unions = [union_metric(row) for row in rows]
        input_tokens, output_tokens = zip(*(usage_tokens(row.get("usage")) for row in rows))
        elapsed = [row["generation_seconds"] for row in rows]
        hits = sum(metric["ex"] for metric in candidate_metrics)
        questions_with_hit = sum(any(c["metrics"]["ex"] for c in row["candidates"])
                                 for row in rows)
        unique_hits = sum(
            len({c["sql"] for c in row["candidates"] if c["metrics"]["ex"]})
            for row in rows
        )
        unique_candidates = sum(len({c["sql"] for c in row["candidates"]}) for row in rows)
        groups[str(count)] = {
            "questions": len(rows),
            "requested_candidates": len(rows) * count,
            "returned_candidates": len(candidates),
            "unique_candidates": unique_candidates,
            "valid_sql_candidates": sum(bool(item.get("valid")) for item in candidates),
            "execution_error_candidates": sum(
                bool((item.get("metrics") or {}).get("pred_error")) for item in candidates
            ),
            "response_failures": sum(bool(row.get("response_error")) for row in rows),
            "generation_seconds": {
                "total": round(sum(elapsed), 3),
                "mean": round(sum(elapsed) / len(elapsed), 3) if elapsed else None,
                "p50": percentile(elapsed, 0.5),
                "p95": percentile(elapsed, 0.95),
            },
            "tokens": {
                "input": sum(input_tokens),
                "output": sum(output_tokens),
                "mean_input_per_question": (
                    round(sum(input_tokens) / len(rows), 1) if rows else None
                ),
                "mean_output_per_question": (
                    round(sum(output_tokens) / len(rows), 1) if rows else None
                ),
            },
            "execution": {
                "candidate_hits": hits,
                "unique_candidate_hits": unique_hits,
                "candidate_hit_rate": round(hits / len(candidates), 4) if candidates else None,
                "questions_with_hit": questions_with_hit,
                "oracle_ex": round(questions_with_hit / len(rows), 4) if rows else None,
                "top1_ex": round(sum(item["ex"] for item in top1) / len(rows), 4)
                if rows else None,
            },
            "schema_linking": {
                "candidate_macro": linking_summary(candidate_metrics),
                "top1_macro": linking_summary(top1),
                "union_macro": linking_summary(unions),
                "oracle_best_macro": linking_summary(oracle),
            },
        }
    return {
        "sample_size": len(question_ids),
        "question_ids": question_ids,
        "candidate_counts": counts,
        "groups": groups,
    }


def render_report(summary):
    lines = [
        "# 多候选一次性生成实验",
        "",
        f"固定样本：{summary['sample_size']} 题。",
        "",
        "## 生成成本",
        "",
        "| 候选数 | 总时长(s) | 平均时长(s) | P50 | P95 | 输入 token | 输出 token | 返回/请求 |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for count in summary["candidate_counts"]:
        group = summary["groups"][str(count)]
        seconds = group["generation_seconds"]
        tokens = group["tokens"]
        lines.append(
            f"| {count} | {seconds['total']} | {seconds['mean']} | "
            f"{seconds['p50']} | {seconds['p95']} | "
            f"{tokens['input']} | {tokens['output']} | "
            f"{group['returned_candidates']}/{group['requested_candidates']} |"
        )
    lines += [
        "",
        "## EX 与命中",
        "",
        "| 候选数 | 本地校验通过 | 执行错误 | 命中候选/总候选 | 候选命中率 | 命中题数/20 | "
        "Oracle EX | Top-1 EX |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for count in summary["candidate_counts"]:
        group = summary["groups"][str(count)]
        execution = group["execution"]
        lines.append(
            f"| {count} | {group['valid_sql_candidates']} | "
            f"{group['execution_error_candidates']} | "
            f"{execution['candidate_hits']}/{group['returned_candidates']} | "
            f"{execution['candidate_hit_rate']} | "
            f"{execution['questions_with_hit']}/{group['questions']} | "
            f"{execution['oracle_ex']} | {execution['top1_ex']} |"
        )
    lines += [
        "",
        "## Schema Linking",
        "",
        "| 候选数 | 口径 | 表 P | 表 R | 表 F1 | 列 P | 列 R | 列 F1 |",
        "|---:|---|---:|---:|---:|---:|---:|---:|",
    ]
    for count in summary["candidate_counts"]:
        linking = summary["groups"][str(count)]["schema_linking"]
        for label, key in (
                ("候选平均", "candidate_macro"),
                ("候选并集", "union_macro"),
                ("GT Oracle 最优", "oracle_best_macro")):
            values = linking[key]
            lines.append(
                f"| {count} | {label} | {values['table_precision']} | "
                f"{values['table_recall']} | {values['table_f1']} | "
                f"{values['column_precision']} | {values['column_recall']} | "
                f"{values['column_f1']} |"
            )
    lines += [
        "",
        "说明：Oracle EX 表示每题只要任一候选与 gold 执行结果一致就算命中；"
        "Top-1 EX 只看返回的第一条候选。“候选平均”对所有返回候选取宏平均；"
        "“候选并集”先合并同题全部候选引用的表列；“GT Oracle 最优”仅用于分析上限。",
    ]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description="一次调用生成多条 SQL 候选并评测")
    parser.add_argument(
        "--config",
        default=ROOT / "configs/multicandidate_bird_minidev.yaml",
    )
    parser.add_argument("--limit", type=int)
    parser.add_argument("--counts", help="逗号分隔，例如 1,4,8,16")
    args = parser.parse_args()

    cfg = load_config(args.config)
    experiment = cfg["experiment"]
    counts = (
        [int(value) for value in args.counts.split(",")]
        if args.counts else [int(value) for value in experiment["candidate_counts"]]
    )
    sample_size = int(args.limit or experiment["sample_size"])
    questions = load(cfg["questions_path"])
    rng = random.Random(int(experiment["seed"]))
    selected = rng.sample(questions, min(sample_size, len(questions)))
    schemas = {item["db_id"]: item for item in load(cfg["schema_path"])["databases"]}
    summaries = {item["db_id"]: item for item in load(cfg["db_summary_path"])["databases"]}
    indexes = {
        db_id: {
            str(table["name"]).casefold(): {
                str(column["name"]).casefold(): column
                for column in table.get("columns") or []
            }
            for table in schema.get("tables") or []
        }
        for db_id, schema in schemas.items()
    }

    out = Path(cfg["output_dir"]) / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    out.mkdir(parents=True)
    print(
        f"config={Path(args.config).name} questions={len(selected)} "
        f"counts={counts} output={out}",
        flush=True,
    )

    records, pending = [], []
    workers = int(experiment.get("eval_workers", 4))
    with ProcessPoolExecutor(max_workers=workers) as pool:
        total = len(selected) * len(counts)
        done = 0
        for count in counts:
            for item in selected:
                db_id = item["db_id"]
                table_names = [table["name"] for table in schemas[db_id].get("tables") or []]
                view = build_view(
                    summaries[db_id],
                    schemas[db_id],
                    table_names,
                    int(experiment.get("sample_chars", 80)),
                )
                prompt = make_prompt(item, view, count)
                started = time.perf_counter()
                answer, usage = chat_usage(prompt, cfg)
                elapsed = round(time.perf_counter() - started, 3)
                candidates, response_error = parse_candidates(
                    answer, count, indexes[db_id], table_names,
                )
                record = {
                    "question_id": item["question_id"],
                    "db_id": db_id,
                    "question": item["question"],
                    "candidate_count": count,
                    "generation_seconds": elapsed,
                    "usage": usage,
                    "prompt_chars": len(prompt),
                    "response_error": response_error,
                    "returned_candidates": len(candidates),
                    "candidates": candidates,
                }
                predictions = [candidate["sql"] for candidate in candidates] or [""]
                db_path = Path(cfg["databases_dir"]) / db_id / f"{db_id}.sqlite"
                future = pool.submit(
                    evaluate_many,
                    db_path,
                    item["SQL"],
                    predictions,
                    float(experiment["exec_seconds"]),
                )
                records.append(record)
                pending.append((record, future))
                done += 1
                sent, received = usage_tokens(usage)
                print(
                    f"[{done}/{total}] qid={item['question_id']} n={count} "
                    f"returned={len(candidates)} generation={elapsed}s "
                    f"tokens={sent}+{received}",
                    flush=True,
                )

        for record, future in pending:
            metrics = future.result()
            if record["candidates"]:
                for candidate, result in zip(record["candidates"], metrics):
                    candidate["metrics"] = result
                record["fallback_metrics"] = None
            else:
                record["fallback_metrics"] = metrics[0]

    question_ids = [item["question_id"] for item in selected]
    summary = summarize(records, counts, question_ids)
    summary.update(
        config=Path(args.config).name,
        seed=int(experiment["seed"]),
        schema="full",
        generation="one_call_per_question_and_candidate_count",
    )
    with (out / "records.jsonl").open("x", encoding="utf-8") as file:
        for record in records:
            file.write(json.dumps(record, ensure_ascii=False) + "\n")
    (out / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (out / "report.md").write_text(render_report(summary), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
