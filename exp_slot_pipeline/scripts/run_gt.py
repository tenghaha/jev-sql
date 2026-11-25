"""BIRD SQLite structure-oracle ablation; defaults to the MiniDev config."""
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
from slotpipe.gt_eval import evaluate
from slotpipe.gt_fill import fill


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config", default=ROOT / "configs/gt_slot_choice_minidev.yaml")
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--limit", type=int)
    p.add_argument("--prepare-only", action="store_true", help="extract templates; no JEV or EX")
    args = p.parse_args()
    cfg = load_config(args.config)
    questions = load(cfg["questions_path"])[args.offset:][:args.limit]
    schemas, summaries = ({d["db_id"]: d for d in load(cfg[key])["databases"]}
                          for key in ("schema_path", "db_summary_path"))
    out = Path(cfg["output_dir"]) / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    out.mkdir(parents=True)
    direction = cfg["fill"].get("direction", "column_to_slot")
    print(f"config={Path(args.config).name} direction={direction} output={out}", flush=True)
    counts, totals = Counter(), Counter()
    repeated = 0
    with (out / "records.jsonl").open("x", encoding="utf-8") as fh, ProcessPoolExecutor(1) as pool:
        for item in questions:
            db, gold = item["db_id"], item["SQL"]
            row = {"question_id": item["question_id"], "db_id": db, "calls": []}
            links = {}
            try:
                m = mask(gold, schemas[db])
                row.update(template=m.template, slots=m.slots, status="prepared")
                collision = len(set(m.physical_columns)) < len(m.physical_columns)
                repeated += int(collision)
                row["offline"] = {"labels": m.offline_labels, "values": m.values,
                                  "repeat_physical_column": collision}
                if not args.prepare_only:
                    links = fill(item["question"], item.get("evidence"), m.template, m.slots,
                                 summaries[db], schemas[db], cfg, row["calls"])
                    row.update(links=links, status="unfilled" if links["missing"] else "filled")
                    if not links["missing"]:
                        restored = m.restore(links["bindings"], links["owners"])
                        row.update(sql=restored.sql(dialect="sqlite"), restored_ast=restored.dump())
            except Exception as exc:
                row.update(status="failed", error=f"{type(exc).__name__}: {exc}")
            if not args.prepare_only:
                db_path = Path(cfg["databases_dir"]) / db / (db + ".sqlite")
                metrics = pool.submit(evaluate, db_path, gold, row.get("sql"), links,
                                      cfg["eval"]["exec_seconds"]).result()
                row["metrics"] = metrics
                totals["ex"] += metrics["ex"]
                for level in ("column", "table"):
                    for key in ("precision", "recall", "f1"):
                        totals[f"{level}_{key}"] += metrics[level][key]
            counts[row["status"]] += 1
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()
    summary = {"config": Path(args.config).name, "direction": direction,
               "questions": len(questions), "status": counts, "repeat_physical_column": repeated,
               "macro": {k: v / len(questions) for k, v in totals.items()}}
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(summary)
    return int(bool(counts["failed"]))


if __name__ == "__main__":
    raise SystemExit(main())
