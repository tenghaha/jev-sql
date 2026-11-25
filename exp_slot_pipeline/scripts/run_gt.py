"""BIRD MiniDev: table and column relevance with optional AST context."""
import argparse
import json
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from slotpipe.config import load_config
from slotpipe.gt_ast import mask
from slotpipe.relevance import evaluate_links, predict


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config", default=ROOT / "configs/gt_relevance_no_ast_minidev.yaml")
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--limit", type=int)
    args = p.parse_args()
    cfg = load_config(args.config)
    questions = load(cfg["questions_path"])[args.offset:][:args.limit]
    schemas, summaries = ({d["db_id"]: d for d in load(cfg[key])["databases"]}
                          for key in ("schema_path", "db_summary_path"))
    out = Path(cfg["output_dir"]) / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    out.mkdir(parents=True)
    settings = cfg["relevance"]
    print(f"config={Path(args.config).name} relevance={settings} output={out}", flush=True)
    counts, totals = Counter(), Counter()
    evaluated = srr_count = 0
    with (out / "records.jsonl").open("x", encoding="utf-8") as fh, ProcessPoolExecutor(1) as pool:
        for item in questions:
            db = item["db_id"]
            row = {"question_id": item["question_id"], "db_id": db, "calls": [],
                   "tables": [], "columns": [], "scores": {"table": [], "column": []},
                   "status": "ok"}
            try:
                state = {"question": item["question"], "evidence": item.get("evidence") or ""}
                if settings["include_slot_ast"]:
                    state["slot_ast"] = mask(item["SQL"], schemas[db]).template
                predict(state, summaries[db], schemas[db], cfg, row)
            except Exception as exc:
                row.update(status="failed", error=f"{type(exc).__name__}: {exc}")
            try:
                db_path = Path(cfg["databases_dir"]) / db / (db + ".sqlite")
                metrics = pool.submit(evaluate_links, db_path, item["SQL"],
                                      {"tables": row["tables"], "columns": row["columns"]}).result()
                row["metrics"] = metrics
                evaluated += 1
                if metrics["column_srr"] is not None:
                    totals["column_srr"] += metrics["column_srr"]
                    srr_count += 1
                for level in ("column", "table"):
                    for key in ("precision", "recall", "f1"):
                        totals[f"{level}_{key}"] += metrics[level][key]
            except Exception as exc:
                row.update(status="eval_failed", eval_error=f"{type(exc).__name__}: {exc}")
            counts[row["status"]] += 1
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()
    macro = {f"{level}_{k}": totals[f"{level}_{k}"] / evaluated if evaluated else None
             for level in ("table", "column") for k in ("precision", "recall", "f1")}
    macro["column_srr"] = totals["column_srr"] / srr_count if srr_count else None
    summary = {"config": Path(args.config).name, "relevance": settings,
               "questions": len(questions), "status": counts, "evaluated": evaluated,
               "srr_denominator": srr_count, "macro": macro}
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(summary)
    return int(bool(counts["failed"] or counts["eval_failed"]))


if __name__ == "__main__":
    raise SystemExit(main())
