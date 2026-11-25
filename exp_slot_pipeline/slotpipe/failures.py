"""Failure taxonomy for the step-1 records: why a candidate produced no usable SQL.

The classifier is offline - it reads ``step1_records.jsonl`` only, so it can be
re-run after every pipeline change without paying for model calls.  Five stages
are told apart, in the order the pipeline runs them:

``template``   the LLM did not return a valid slot-AST template
``slot_fill``  JEV bound no candidate to a slot (TABLE slot or column slot)
``join_plan``  the graph planner dropped the relation a slot was bound to
``compile``    the template/its binding crashed the renderer (a bug, not a miss)
``exec``       SQL was produced but SQLite rejected it or the budget aborted it

A question is *solved* when at least one candidate ran; ``report`` also counts the
questions that never got that far.
"""

from __future__ import annotations

import collections
import json
import re

__all__ = ["classify_record", "classify_records", "report", "render_report",
           "load_records"]

_AGG = re.compile(r"\b(COUNT|SUM|AVG|MIN|MAX|TOTAL)\s*\(", re.I)
_MYSQL_FUNCS = ("YEAR", "MONTH", "DAY", "DATEDIFF", "DATE_FORMAT", "IFNULL",
                "CONCAT", "SUBSTRING", "NOW", "CURDATE")


def load_records(path: str) -> list[dict]:
    with open(path, "r", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


# ---------------------------------------------------------------------------
# one candidate
# ---------------------------------------------------------------------------
def _exec_cause(error: str, sql: str) -> tuple[str, str]:
    """``(stage, cause)`` for a statement SQLite refused (or the budget killed)."""
    err = error or ""
    low = (sql or "").lower()
    if "aborted" in err:
        return "exec", "exec: budget abort (runaway join / cartesian product)"
    if "no such function" in err:
        name = err.split(":")[-1].strip()
        return "exec", f"exec: MySQL-only function ({name})"
    if "syntax error" in err:
        if "current_timestamp()" in low:
            return "exec", "exec: MySQL-only syntax (CURRENT_TIMESTAMP())"
        for fn in _MYSQL_FUNCS:
            if re.search(rf"\b{fn}\s*\(", low):
                return "exec", f"exec: MySQL-only syntax ({fn}(...))"
        return "exec", "exec: syntax error (other)"
    if "misuse of aggregate" in err:
        i_where, i_group = low.find(" where "), low.find(" group by ")
        i_order = low.find(" order by ")
        stop = i_group if i_group > 0 else (i_order if i_order > 0 else len(low))
        if i_where >= 0 and _AGG.search(low[i_where:stop]):
            return "exec", "exec: aggregate inside WHERE (belongs in HAVING)"
        if i_order >= 0 and _AGG.search(low[i_order:]):
            return "exec", "exec: aggregate in ORDER BY without GROUP BY"
        return "exec", "exec: aggregate placement (other)"
    return "exec", "exec: other SQLite error"


def _template_cause(error: str) -> tuple[str, str]:
    err = error or ""
    if "output must be" in err:
        return "template", "template: no or incomplete JSON object"
    if "inline literal" in err:
        return "template", "template: inline literal instead of a value slot"
    if "CASE" in err:
        return "template", "template: simple template used CASE"
    if "Select without relations" in err:
        return "template", "template: empty FROM list"
    if "relations in one FROM" in err:
        return "template", "template: too many relations in one FROM"
    if "literal kind" in err:
        return "template", "template: invalid literal kind"
    if "function" in err:
        return "template", "template: simple template used a non-aggregate function"
    return "template", "template: " + err[:70]


#: how a malformed template fails inside the compiler (``status="compile_failed"``)
_COMPILE_SHAPES = (
    ("KeyError: 'r'", "compile: one-armed expression node (missing l/r)"),
    ("KeyError: 'l'", "compile: one-armed expression node (missing l/r)"),
    ("KeyError: 'then'", "compile: CASE branch without then"),
    ("KeyError: 'when'", "compile: CASE branch without when"),
    ("bad expression node: None", "compile: null expression (offset/limit without expr)"),
    ("string indices", "compile: node where a container is expected (CTE as object)"),
    ("not supported between", "compile: slot without an id"),
    ("unsupported expression", "compile: node the renderer does not implement"),
    ("unsupported query body", "compile: body the renderer does not implement"),
    ("unsupported FROM item", "compile: FROM item the renderer does not implement"),
)


def _compile_cause(error: str) -> tuple[str, str]:
    for needle, cause in _COMPILE_SHAPES:
        if needle in (error or ""):
            return "compile", cause
    return "compile", "compile: " + (error or "")[:70]


def _binding_cause(candidate: dict) -> tuple[str, str]:
    """Why every candidate of a failing slot disappeared."""
    plan = candidate.get("join_plan") or {}
    dropped = set(plan.get("dropped_tables") or [])
    duplicates = set()
    for step in plan.get("plans") or []:
        duplicates.update(step.get("dropped_duplicates") or [])
    slots = (candidate.get("columns") or {}).get("slots") or {}
    stages, causes = set(), set()
    for sid in candidate.get("unresolved_sids") or []:
        info = slots.get(str(sid)) or slots.get(sid) or {}
        positives = info.get("positives") or []
        if not positives or all(row.get("fallback") for row in positives):
            # nothing passed the threshold; the relation the best column sits on is
            # often one the planner dropped, but the miss starts at the binder
            stages.add("slot_fill")
            causes.add("slot_fill: no positive candidate above the threshold")
            continue
        tables = {row["table"] for row in positives}
        if tables <= dropped:
            if tables & duplicates:
                stages.add("join_plan")
                causes.add("join_plan: duplicate relation deduped away")
            else:
                stages.add("join_plan")
                causes.add("join_plan: only relation unreachable in the FK graph")
        else:
            stages.add("slot_fill")
            causes.add("slot_fill: rebinding lost the slot")
    if not causes:
        stages.add("slot_fill")
        causes.add("slot_fill: unresolved slots (unclassified)")
    return "join_plan" if stages == {"join_plan"} else "slot_fill", "; ".join(sorted(causes))


def classify_candidate(candidate: dict) -> dict:
    """``{stage, cause, usable}`` for one candidate of one record."""
    status = candidate.get("status")
    exec_ = candidate.get("exec") or {}
    if status == "template_failed":
        stage, cause = _template_cause(candidate.get("error") or "")
        return {"stage": stage, "cause": cause, "usable": False}
    if status == "compile_failed":
        stage, cause = _compile_cause(candidate.get("error") or "")
        return {"stage": stage, "cause": cause, "usable": False}
    if status == "join_invalid":
        return {"stage": "slot_fill",
                "cause": "slot_fill: TABLE slot got no positive candidate "
                         "(before the argmax fallback)",
                "usable": False}
    if status == "unresolved_slots":
        stage, cause = _binding_cause(candidate)
        return {"stage": stage, "cause": cause, "usable": False}
    if status == "ok":
        if exec_.get("ok"):
            return {"stage": "ok", "cause": "",
                    "usable": True, "empty_result": (exec_.get("rows") or 0) == 0}
        stage, cause = _exec_cause(exec_.get("error") or "", candidate.get("sql") or "")
        return {"stage": stage, "cause": cause, "usable": False,
                "aborted": bool(exec_.get("aborted"))}
    return {"stage": "other", "cause": f"status={status}", "usable": False}


# ---------------------------------------------------------------------------
# one record / the whole run
# ---------------------------------------------------------------------------
def classify_record(record: dict) -> dict:
    """Classify a record, including the exception case (no ``candidates``)."""
    if "candidates" not in record:
        err = record.get("error") or ""
        return {"question_id": record.get("question_id"), "db_id": record.get("db_id"),
                "crashed": True, "crash": re.sub(r"'[^']*'", "'X'", err),
                "candidates": [], "solved": False, "causes": [], "stages": ["compile"]}
    items = [{"index": c.get("index"), "kind": c.get("kind"),
              **classify_candidate(c)} for c in record.get("candidates") or []]
    usable = [c for c in items if c["usable"]]
    return {"question_id": record.get("question_id"), "db_id": record.get("db_id"),
            "crashed": False, "candidates": items, "solved": bool(usable),
            "causes": sorted({c["cause"] for c in items if c["cause"]}),
            "stages": sorted({c["stage"] for c in items if c["stage"] != "ok"})}


def classify_records(records: list[dict], dedupe: str = "last") -> dict:
    """Classify a whole run.

    ``dedupe``: ``last`` keeps the last record per question (a resumed run
    appends), ``any`` treats a question as solved if any of its records is,
    ``none`` keeps every line.
    """
    grouped: dict[str, list[dict]] = collections.OrderedDict()
    for record in records:
        grouped.setdefault(str(record.get("question_id")), []).append(record)
    chosen: list[dict] = []
    for question_id, group in grouped.items():
        if dedupe == "none":
            chosen.extend(classify_record(r) for r in group)
        elif dedupe == "any":
            items = [classify_record(r) for r in group]
            solved = [it for it in items if it["solved"]]
            chosen.append(solved[-1] if solved else items[-1])
        else:
            chosen.append(classify_record(group[-1]))
    return {"questions": chosen, "lines": len(records),
            "unique_questions": len(grouped), "dedupe": dedupe}


def report(result: dict) -> dict:
    """Aggregate a :func:`classify_records` result into the numbers of the report."""
    questions = result["questions"]
    candidate_causes: collections.Counter = collections.Counter()
    question_causes: collections.Counter = collections.Counter()
    crash_signatures: collections.Counter = collections.Counter()
    per_db: dict[str, dict] = {}
    total_candidates = empty = 0
    for item in questions:
        if item["crashed"]:
            crash_signatures[item["crash"]] += 1
            question_causes["compile: exception aborted the question"] += 1
        for cand in item["candidates"]:
            total_candidates += 1
            if cand["cause"]:
                candidate_causes[cand["cause"]] += 1
            if cand.get("empty_result"):
                empty += 1
        for cause in item["causes"]:
            question_causes[cause] += 1
        bucket = per_db.setdefault(item.get("db_id") or "?",
                                   {"questions": 0, "unsolved": 0})
        bucket["questions"] += 1
        if not item["solved"]:
            bucket["unsolved"] += 1
    solved = sum(1 for item in questions if item["solved"])
    return {
        "lines": result["lines"],
        "questions": len(questions),
        "unique_questions": result["unique_questions"],
        "solved": solved,
        "unsolved": len(questions) - solved,
        "candidates": total_candidates,
        "empty_results": empty,
        "candidate_causes": dict(candidate_causes.most_common()),
        "question_causes": dict(question_causes.most_common()),
        "crash_signatures": dict(crash_signatures.most_common()),
        "by_database": dict(sorted(per_db.items(), key=lambda kv: -kv[1]["unsolved"])),
    }


def render_report(summary: dict, records_path: str = "") -> str:
    s = summary
    lines = ["# SQL 生成失败分类", ""]
    if records_path:
        lines.append(f"- records: `{records_path}`")
    lines += [
        f"- 记录行数: {s['lines']}（唯一题 {s['unique_questions']}，去重方式 `{s.get('dedupe', 'last')}`）",
        f"- 至少一个候选可执行的题: **{s['solved']}** / {s['questions']}"
        f"（从未产出可执行 SQL: **{s['unsolved']}**）",
        f"- 候选总数: {s['candidates']}；其中执行成功但 0 行: {s['empty_results']}",
        "", "## 候选级原因", "",
        "| 次数 | 阶段 | 原因 |", "|---:|---|---|",
    ]
    for cause, count in s["candidate_causes"].items():
        stage = cause.split(":")[0]
        lines.append(f"| {count} | `{stage}` | {cause.split(':', 1)[-1].strip()} |")
    lines += ["", "## 题级：出现该原因的题数（含另一个候选成功的题）", "",
              "| 题数 | 说明 |", "|---:|---|"]
    for cause, count in s["question_causes"].items():
        lines.append(f"| {count} | {cause} |")
    if s["crash_signatures"]:
        lines += ["", "## 异常签名", "", "| 题数 | 异常 |", "|---:|---|"]
        for signature, count in s["crash_signatures"].items():
            lines.append(f"| {count} | `{signature}` |")
    lines += ["", "## 分库", "", "| 库 | 题数 | 从未可执行 | 比例 |", "|---|---:|---:|---:|"]
    for db_id, row in s["by_database"].items():
        rate = row["unsolved"] / row["questions"] if row["questions"] else 0
        lines.append(f"| {db_id} | {row['questions']} | {row['unsolved']} | {rate:.1%} |")
    return "\n".join(lines) + "\n"
