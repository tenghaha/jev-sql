"""Evaluate a step-1 run: schema linking, EX (BIRD) and error analysis.

Usage
-----
    python scripts/evaluate.py --config configs/step1_bird_dev.yaml \
        --records outputs/runs/step1_bird_minidev/step1_records.jsonl

    # point at another question set / database directory
    python scripts/evaluate.py --config configs/step1_bird_dev.yaml \
        --records outputs/runs/dev_check_graph.json \
        --questions BIRD/dev_20240627/dev.json \
        --db-dir BIRD/dev_20240627/dev_databases --limit 10

    # a resumed run appends a second record for every question it retried
    python scripts/evaluate.py --config ... --records ... --dedupe last|any|none

Config fields used (``configs/*.yaml``):
    questions_path, schema_path, databases_dir  - as for the pipeline
    eval.sqlite_dir   - BIRD database directory (defaults to databases_dir)
    eval.exec_seconds - per-statement execution budget (default 20)
    eval.max_rows     - rows fetched per statement (default 10000)
    eval.report_file / eval.details_file - artifact paths (relative to this experiment)

Outputs: the markdown report and a JSON with every per-question detail.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from slotpipe.config import load_config, PROJECT_ROOT  # noqa: E402
from slotpipe.evaluate import evaluate, render_report  # noqa: E402


def _read_records(path: str) -> list[dict]:
    text = Path(path).read_text(encoding="utf-8").strip()
    if text.startswith("["):
        return json.loads(text)
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def main() -> int:
    ap = argparse.ArgumentParser(description="Step-1 evaluation.")
    ap.add_argument("--config", required=True)
    ap.add_argument("--records", required=True, help="step1_records.jsonl (or a JSON array)")
    ap.add_argument("--questions", help="override questions_path")
    ap.add_argument("--db-dir", help="override eval.sqlite_dir")
    ap.add_argument("--limit", type=int, default=0, help="evaluate the first N records")
    ap.add_argument("--dedupe", choices=("last", "any", "none"), default="last",
                    help="one record per question (a resumed run appends retries)")
    ap.add_argument("--exec-seconds", type=float,
                    help="per-statement execution budget (overrides eval.exec_seconds)")
    ap.add_argument("--report", help="override eval.report_file")
    ap.add_argument("--details", help="override eval.details_file")
    args = ap.parse_args()

    cfg = load_config(args.config)
    eval_cfg = cfg.setdefault("eval", {})
    if args.questions:
        cfg["questions_path"] = (args.questions if os.path.isabs(args.questions)
                                 else os.path.join(PROJECT_ROOT, args.questions))
    if args.db_dir:
        eval_cfg["sqlite_dir"] = (args.db_dir if os.path.isabs(args.db_dir)
                                  else os.path.join(PROJECT_ROOT, args.db_dir))
    if args.exec_seconds:
        eval_cfg["exec_seconds"] = args.exec_seconds
    eval_cfg.setdefault("sqlite_dir", cfg["databases_dir"])
    if not os.path.isabs(eval_cfg["sqlite_dir"]):
        eval_cfg["sqlite_dir"] = os.path.join(PROJECT_ROOT, eval_cfg["sqlite_dir"])

    records = _read_records(args.records)
    with open(cfg["questions_path"], "r", encoding="utf-8") as fh:
        questions = json.load(fh)

    def progress(done: int, total: int, qid: str, ex: int) -> None:
        if done == 1 or done % 25 == 0 or done == total:
            print(f"[eval] {done}/{total} qid={qid} ex={ex}", flush=True)

    result = evaluate(records, questions, cfg, limit=args.limit, progress=progress,
                      dedupe=args.dedupe)
    report = render_report(result, dataset=f"{cfg.get('dataset')}/{cfg.get('split')}",
                           records_path=args.records)

    report_path = Path(args.report or eval_cfg.get("report_file")
                       or "outputs/reports/eval_report.md")
    if not report_path.is_absolute():
        report_path = Path(cfg["exp_dir"]) / report_path
    details_path = Path(args.details or eval_cfg.get("details_file")
                        or "outputs/reports/eval_details.json")
    if not details_path.is_absolute():
        details_path = Path(cfg["exp_dir"]) / details_path
    report_path.parent.mkdir(parents=True, exist_ok=True)
    details_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(report, encoding="utf-8")
    details_path.write_text(json.dumps(result, ensure_ascii=False, indent=1),
                            encoding="utf-8")

    s = result["summary"]
    print(f"[eval] questions={s['questions']} skipped={s['skipped']}")
    print(f"[eval] EX={s['ex']:.4f} | column SRR={s['column_srr']:.4f} "
          f"P={s['column_precision']:.4f} R={s['column_recall']:.4f} F1={s['column_f1']:.4f} "
          f"| table P={s['table_precision']:.4f} R={s['table_recall']:.4f} F1={s['table_f1']:.4f}")
    if s["error_types"]:
        top = ", ".join(f"{k}={v}" for k, v in list(s["error_types"].items())[:6])
        print(f"[eval] error types: {top}")
    print(f"[eval] report -> {report_path}")
    print(f"[eval] details -> {details_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
