"""Classify the SQL-generation failures of a step-1 run (offline, no model calls).

Usage
-----
    python scripts/analyze_failures.py --records outputs/runs/<run>/step1_records.jsonl
    python scripts/analyze_failures.py --records ... --dedupe none --json out.json
    python scripts/analyze_failures.py --records ... --report outputs/reports/failures.md

``--dedupe last`` (default) keeps the last record of a question, because a resumed
run appends a second record for the questions that crashed; ``any`` counts a
question as solved when any of its records is; ``none`` reports every line.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from slotpipe.failures import (classify_records, load_records, render_report,  # noqa: E402
                               report)


def main() -> int:
    parser = argparse.ArgumentParser(description="Failure taxonomy of a step-1 run.")
    parser.add_argument("--records", required=True, help="step1_records.jsonl")
    parser.add_argument("--dedupe", choices=("last", "any", "none"), default="last")
    parser.add_argument("--json", help="write the full per-question classification here")
    parser.add_argument("--report", help="write a markdown summary here")
    args = parser.parse_args()

    records = load_records(args.records)
    result = classify_records(records, dedupe=args.dedupe)
    summary = report(result)
    summary["dedupe"] = args.dedupe
    print(render_report(summary, args.records))

    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump({"summary": summary, "questions": result["questions"]}, fh,
                      ensure_ascii=False, indent=1)
        print(f"-> {args.json}")
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        with open(args.report, "w", encoding="utf-8") as fh:
            fh.write(render_report(summary, args.records))
        print(f"-> {args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
