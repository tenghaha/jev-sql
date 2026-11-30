"""One EM-style loop (v1): JEV scores the sets, the LLM rewrites the query.

Rounds:

* **E0** - batched ``noul`` questions pick a wide table/column set (threshold
  0.3, recall first); the table set is then closed over the schema graph.
* **checklist** - the initial requirement list is written before any SQL.
* **M step** - the model gets every column of the allowed tables, the frozen
  checklist and the previous feedback, and returns one SQLite SELECT.  When
  the previous E step covered every current requirement, v1.2 first lets the
  model add missing requirements without showing it the previous SQL.
* **E step** - JEV scores column responsibility (cached, query independent) and
  requirement coverage plus one global fit question.
* **update** - columns move with hysteresis (unused columns need
  ``em.column_add``, used columns leave below ``em.column_drop``); the table set
  is the shortest-path closure of the columns' tables.

Every round is kept so the caller can fall back to an earlier (better scoring)
iteration instead of trusting the last one.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from .em_graph import adjacency, build_view, closure, column_index
from .gt_eval import check_prediction
from .llm import chat_usage, extract_json, jev_call
from .relevance import predict as relevance_predict

__all__ = ["parse_sql", "inspect", "normalized", "requirements",
           "expand_requirements", "write_sql", "estep", "update_sets",
           "run_question"]


# ---------------------------------------------------------------------------
# AST inspection
# ---------------------------------------------------------------------------
def parse_sql(sql: str):
    """Parse one SQLite SELECT into a sqlglot tree, or raise ``ValueError``."""
    if not sql or not sql.strip():
        raise ValueError("empty sql")
    try:
        statements = [s for s in sqlglot.parse(sql, read="sqlite") if s is not None]
    except sqlglot.errors.ParseError as exc:
        raise ValueError(f"parse error: {exc}") from exc
    if len(statements) != 1:
        raise ValueError(f"expected exactly one statement, got {len(statements)}")
    tree = statements[0]
    if not isinstance(tree, exp.Query):
        raise ValueError("only single SELECT queries are supported")
    return tree


def inspect(tree, index: dict, allowed_tables=None) -> dict:
    """Physical tables/columns an AST reads, plus problems that make it illegal.

    Derived relations (CTE / subquery aliases) are validated in their own scope,
    so a column qualified by such an alias is skipped here instead of being
    reported as unknown.  v1 checks that tables stay inside the allowed set and
    that every column resolves to a physical column; it does not restrict
    columns to the tracked working set, nor does it enforce the JOIN edges.
    """
    allowed = None if allowed_tables is None else {t.casefold() for t in allowed_tables}
    tables, columns, problems = set(), set(), []
    # ``ORDER BY total`` may refer to a select alias, not a physical column.
    outputs = {str(item.alias).casefold() for item in tree.find_all(exp.Alias) if item.alias}
    for scope in traverse_scope(tree):
        sources, derived = {}, set()
        for alias, source in scope.sources.items():
            if isinstance(source, exp.Table):
                name = source.name
                tables.add(name)
                sources[alias.casefold()] = name
            else:
                derived.add(alias.casefold())
        visible = set(sources.values())
        for column in scope.columns:
            if column.is_star:
                for name in ([sources.get(column.table.casefold())] if column.table else visible):
                    if not name:
                        continue
                    for known in index.get(name.casefold(), {}):
                        columns.add((name, known))
                continue
            name = column.name
            if column.table:
                if column.table.casefold() in derived:
                    continue
                table = sources.get(column.table.casefold())
                if table is None:
                    problems.append(f"unknown alias {column.table} in {column.sql()}")
                    continue
            else:
                owners = [t for t in visible if name.casefold() in index.get(t.casefold(), {})]
                if not owners:
                    if name.casefold() in outputs:
                        continue
                    problems.append(f"unknown column {name}")
                    continue
                if len(owners) > 1:
                    problems.append(f"ambiguous column {name} "
                                    f"(could be {', '.join(sorted(owners))})")
                    continue
                table = owners[0]
            if name.casefold() not in index.get(table.casefold(), {}):
                problems.append(f"unknown column {table}.{name}")
                continue
            columns.add((table, name))
    if not tables:
        problems.append("query has no FROM relation")
    if allowed is not None:
        for name in sorted(tables):
            if name.casefold() not in allowed:
                problems.append(f"table {name} is not in the allowed set")
    return {"tables": sorted(tables), "columns": sorted(columns), "problems": problems}


def normalized(tree) -> str:
    return tree.sql(dialect="sqlite")


# ---------------------------------------------------------------------------
# M step: requirement checklist and SQL writing
# ---------------------------------------------------------------------------
def requirements(question: str, evidence: str, cfg: dict, llm=chat_usage,
                 trace: list | None = None) -> dict:
    """Initial checklist, written before any SQL exists."""
    limit = int(cfg["em"]["max_requirements"])
    prompt = (
        "You are given a question over a relational database and optional evidence.\n"
        "Decompose it into the atomic requirements a correct SQLite query must satisfy.\n\n"
        f"QUESTION:\n{question}\n\nEVIDENCE:\n{evidence or '(none)'}\n\n"
        f"Rules:\n- 1 to {limit} requirements; each is one short sentence that can be "
        "answered yes/no about a SQL query.\n"
        "- Cover every explicit filter, the requested output (aggregate, ratio or "
        "column), grouping, ordering, limit, and every join the question needs; if the "
        "evidence fixes how a value is computed, state that computation.\n"
        "- Do not invent conditions the question or evidence does not support.\n"
        "- English only.\n\n"
        'Return only JSON: {"requirements": [{"id": "r1", "text": "...", '
        '"kind": "filter|measure|group|sort|join|limit"}]}'
    )
    answer, usage = llm(prompt, cfg)
    if trace is not None:
        trace.append({"stage": "requirements", "prompt": prompt, "answer": answer,
                      "usage": usage})
    if not answer:
        return {"ok": False, "requirements": [], "error": "empty model output", "usage": usage}
    try:
        items = extract_json(answer).get("requirements")
        if not isinstance(items, list) or not items:
            raise ValueError("missing requirements list")
        cleaned = []
        for position, item in enumerate(items[:limit], start=1):
            text = str((item or {}).get("text") or "").strip()
            if not text:
                continue
            cleaned.append({"id": str((item or {}).get("id") or f"r{position}"),
                            "text": text,
                            "kind": str((item or {}).get("kind") or "other")})
        if not cleaned:
            raise ValueError("no usable requirement text")
        return {"ok": True, "requirements": cleaned, "usage": usage}
    except ValueError as exc:
        return {"ok": False, "requirements": [], "error": str(exc), "usage": usage}


def _requirement_words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", str(text).casefold()))


def _same_requirement(left: str, right: str) -> bool:
    a, b = _requirement_words(left), _requirement_words(right)
    if not a or not b:
        return str(left).strip().casefold() == str(right).strip().casefold()
    return a == b or len(a & b) / len(a | b) >= 0.8


def _requirement_signature(reqs: list[dict]) -> tuple[str, ...]:
    return tuple(" ".join(sorted(_requirement_words(item.get("text") or "")))
                 for item in reqs)


def _next_requirement_id(reqs: list[dict]) -> str:
    numbers = []
    for item in reqs:
        match = re.fullmatch(r"r(\d+)", str(item.get("id") or ""), re.IGNORECASE)
        if match:
            numbers.append(int(match.group(1)))
    return f"r{max(numbers, default=len(reqs)) + 1}"


def expand_requirements(question: str, evidence: str, current: list[dict],
                        previous_evaluation: dict, cfg: dict, llm=chat_usage,
                        trace: list | None = None) -> dict:
    """Let the M-step LLM add requirements without exposing the previous SQL."""
    expansion = cfg["em"]["requirement_expansion"]
    limit = int(expansion["max_requirements"])
    checklist = json.dumps(current, ensure_ascii=False, separators=(",", ":"))
    execution = previous_evaluation.get("execution_check") or {}
    signals = {
        "all_current_requirements_satisfied": True,
        "global_fit": previous_evaluation.get("global_fit"),
        "execution_status": execution.get("status"),
        "execution_row_count": execution.get("row_count"),
        "execution_score": previous_evaluation.get("execution_score"),
    }
    prompt = (
        "Re-evaluate whether the requirement checklist for this database question is complete.\n"
        "The previous E step judged every current requirement satisfied. The previous SQL is "
        "intentionally hidden; reason only from the question, evidence, and current checklist.\n\n"
        f"QUESTION:\n{question}\n\nEVIDENCE:\n{evidence or '(none)'}\n\n"
        f"CURRENT REQUIREMENTS:\n{checklist}\n\n"
        f"PREVIOUS E-STEP SIGNALS (NO SQL):\n"
        f"{json.dumps(signals, ensure_ascii=False, separators=(',', ':'))}\n\n"
        f"Rules:\n- return at most {limit} requirements in total;\n"
        "- preserve every current requirement exactly; never remove, rewrite, merge, or reorder it;\n"
        "- append only atomic requirements that are genuinely required by the question or evidence "
        "but missing from the current checklist;\n"
        "- do not infer requirements from any previous query; it is not available;\n"
        "- do not invent filters, joins, grouping, ordering, limits, or calculations;\n"
        "- English only.\n\n"
        'Return only JSON: {"requirements": [{"id": "r1", "text": "...", '
        '"kind": "filter|measure|group|sort|join|limit"}]}'
    )
    answer, usage = llm(prompt, cfg)
    if trace is not None:
        trace.append({"stage": "requirement_expansion", "prompt": prompt,
                      "answer": answer, "usage": usage})
    if not answer:
        return {"ok": False, "requirements": list(current), "added": [],
                "error": "empty model output", "usage": usage}
    try:
        proposed = extract_json(answer).get("requirements")
        if not isinstance(proposed, list):
            raise ValueError("missing requirements list")
        merged = [dict(item) for item in current]
        added = []
        for item in proposed:
            text = str((item or {}).get("text") or "").strip()
            if not text or any(_same_requirement(text, old["text"]) for old in merged):
                continue
            if len(merged) >= limit:
                break
            requirement = {
                "id": _next_requirement_id(merged),
                "text": text,
                "kind": str((item or {}).get("kind") or "other"),
            }
            merged.append(requirement)
            added.append(requirement)
        return {"ok": True, "requirements": merged, "added": added,
                "error": None, "usage": usage}
    except ValueError as exc:
        return {"ok": False, "requirements": list(current), "added": [],
                "error": str(exc), "usage": usage}


def _feedback_text(feedback: dict | None) -> str:
    if not feedback:
        return ""
    lines = [("PREVIOUS ATTEMPT (revise it, do not restart):"
              if feedback.get("sql") else "PREVIOUS E-STEP FEEDBACK:")]
    if feedback.get("sql"):
        lines.append(str(feedback["sql"]))
    if feedback.get("problems"):
        lines.append("REJECTED: " + "; ".join(map(str, feedback["problems"])))
    execution = feedback.get("execution_check")
    if execution:
        detail = f"status={execution['status']}"
        if execution.get("row_count") is not None:
            detail += f", rows={execution['row_count']}"
            if execution.get("truncated"):
                detail += "+"
        lines.append("EXECUTION CHECK: " + detail)
        if execution.get("error"):
            lines.append("EXECUTION ERROR: " + str(execution["error"]))
        elif execution.get("status") == "empty_result":
            lines.append("The query ran but returned no rows; recheck joins, filters and values.")
    unmet = feedback.get("unmet_requirements") or []
    if unmet:
        lines.append("UNMET REQUIREMENTS:")
        lines += [f"- {item['id']} [{item['score']:.2f}] {item['text']}" for item in unmet]
    if feedback.get("dropped_columns"):
        lines.append("COLUMNS REMOVED (no longer available): "
                     + ", ".join(map(str, feedback["dropped_columns"])))
    if feedback.get("added_columns"):
        lines.append("COLUMNS ADDED (now available): "
                     + ", ".join(map(str, feedback["added_columns"])))
    if feedback.get("disconnected"):
        lines.append("TABLES WITHOUT A JOIN PATH: " + ", ".join(map(str, feedback["disconnected"])))
    return "\n".join(lines)


def _sql_prompt(view: dict, reqs: list[dict], question: str, evidence: str,
                feedback: dict | None) -> str:
    checklist = "\n".join(f"- {r['id']} [{r['kind']}] {r['text']}" for r in reqs) or "- (none)"
    graph = json.dumps(view, ensure_ascii=False, separators=(",", ":"))
    block = _feedback_text(feedback)
    rules = [
        "- exactly one SELECT statement, SQLite dialect, no comments, no DDL/DML",
        "- use table and column names exactly as listed (CTEs are allowed)",
        "- every join must follow one listed edge and use its exact column pair",
        "- compare only with literal values supported by the question or evidence",
        "- aggregate, group, order or limit only where the question demands it",
        "- copy filters from the evidence verbatim when the evidence defines them",
    ]
    return (
        "TASK: write one SQLite SELECT that answers the question, using only the "
        "schema graph below.\n\n"
        f"SCHEMA GRAPH (tables, columns and the only legal join keys):\n{graph}\n\n"
        f"REQUIREMENTS (all must be satisfied):\n{checklist}\n\n"
        f"QUESTION:\n{question}\n\nEVIDENCE:\n{evidence or '(none)'}\n\n"
        "RULES:\n" + "\n".join(rules) + "\n"
        + (f"\n{block}\n" if block else "")
        + '\nReturn only JSON: {"sql": "...", "notes": "..."}'
    )


def write_sql(view: dict, index: dict, reqs: list[dict], question: str, evidence: str,
              feedback: dict | None, cfg: dict, allowed_tables: list[str],
              llm=chat_usage, trace: list | None = None) -> dict:
    """Ask for SQL; parse and validate, retry with the errors."""
    rounds = max(1, int(cfg["em"]["llm"]["rounds"]))
    prompt = _sql_prompt(view, reqs, question, evidence, feedback)
    last = "model returned no content"
    usages = []
    for _ in range(rounds):
        answer, usage = llm(prompt, cfg)
        usages.append(usage)
        attempt = {"stage": "sql", "prompt": prompt, "answer": answer, "usage": usage}
        if trace is not None:
            trace.append(attempt)
        if not answer:
            prompt += "\n\nYour previous reply was empty; return the JSON object only."
            continue
        try:
            payload = extract_json(answer)
            sql = str(payload.get("sql") or "").strip()
            tree = parse_sql(sql)
            report = inspect(tree, index, allowed_tables)
            if report["problems"]:
                raise ValueError("; ".join(report["problems"]))
            return {"ok": True, "tree": tree, "sql": normalized(tree),
                    "columns": report["columns"], "notes": str(payload.get("notes") or ""),
                    "usage": usages}
        except ValueError as exc:
            last = str(exc)
            attempt["error"] = last
            prompt += f"\n\nThe previous attempt was rejected: {last}\nReturn a corrected JSON object only."
    return {"ok": False, "error": last, "usage": usages}


# ---------------------------------------------------------------------------
# E step: column responsibility and requirement coverage
# ---------------------------------------------------------------------------
def _score(answer, key: str) -> float:
    value = (answer or {}).get("noul", (answer or {}).get("yes"))
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise ValueError(f"invalid noul score for {key}")
    return float(value)


def estep(question: str, evidence: str, allowed_columns: list[tuple[str, str]],
          scores: dict, reqs: list[dict], sql: str, index: dict, cfg: dict,
          execution_check: dict | None = None, jev=jev_call,
          trace: list | None = None) -> dict:
    """One E step: pending column questions, then requirement coverage.

    Column responsibility is query independent, hence cached in ``scores``;
    only columns that never got a score (e.g. closure join keys) are asked.
    """
    calls = []
    pending = [(t, c) for t, c in allowed_columns
               if (t.casefold(), c.casefold()) not in scores]
    if pending:
        options = {f"c{i}": {"table": t, "column": c,
                             "type": index[t.casefold()][c.casefold()].get("type"),
                             "sample": str(index[t.casefold()][c.casefold()].get("sample")
                                           if index[t.casefold()][c.casefold()].get("sample") is not None
                                           else "")[:cfg["em"]["sample_chars"]]}
                   for i, (t, c) in enumerate(pending)}
        questions = {key: {"type": "noul", "instructions":
                           f"Is column {card['table']}.{card['column']} needed to answer "
                           "the question, including joins, filters, grouping and ordering?"}
                     for key, card in options.items()}
        state = {"question": question, "evidence": evidence or "", "candidates": options,
                 "task": "Identify every column the question needs, including join keys."}
        answer = jev(state, questions, cfg)
        if trace is not None:
            trace.append({"stage": "columns", "state": state, "questions": questions,
                          "answers": answer["answers"], "usage": answer.get("usage")})
        calls.append({"stage": "columns", "questions": len(questions),
                      "usage": answer.get("usage")})
        for key, card in options.items():
            scores[(card["table"].casefold(), card["column"].casefold())] = _score(
                answer["answers"][key], key)

    requirement_questions = {
        f"r{position}": {"type": "noul", "instructions":
                         f"Does the current SQL query satisfy requirement "
                         f"{requirement['id']}: {requirement['text']}"}
        for position, requirement in enumerate(reqs)}
    requirement_questions["g"] = {"type": "noul", "instructions":
                                  "Does this query fully answer the question, including every "
                                  "condition and the requested output?"}
    if execution_check is not None:
        requirement_questions["x"] = {
            "type": "noul",
            "instructions": (
                "Considering the deterministic execution check, is this query operationally "
                "successful? A syntax error, semantic table/column error, runtime error, or "
                "empty result should receive a low score; a normal non-empty result should "
                "receive a high score."
            ),
        }
    judge_state = {"question": question, "evidence": evidence or "", "query": sql,
                   "task": "Check one candidate SQL against the question."}
    if execution_check is not None:
        judge_state["execution_check"] = execution_check
    answer = jev(judge_state, requirement_questions, cfg)
    if trace is not None:
        trace.append({"stage": "requirements", "state": judge_state,
                      "questions": requirement_questions,
                      "answers": answer["answers"], "usage": answer.get("usage")})
    calls.append({"stage": "estep", "questions": len(requirement_questions),
                  "usage": answer.get("usage")})
    judged = []
    for position, requirement in enumerate(reqs):
        key = f"r{position}"
        judged.append({**requirement, "score": _score(answer["answers"][key], key)})
    return {
        "requirement_scores": judged,
        "global_fit": _score(answer["answers"]["g"], "g"),
        "execution_score": (
            _score(answer["answers"]["x"], "x") if execution_check is not None else None
        ),
        "calls": calls,
    }


# ---------------------------------------------------------------------------
# set update
# ---------------------------------------------------------------------------
def _join_keys(summary_db: dict, tables: list[str]) -> set:
    wanted = {t.casefold() for t in tables}
    keys = set()
    for edge in (summary_db.get("graph") or {}).get("edges") or []:
        left, right = edge.get("from"), edge.get("to")
        if not left or not right:
            continue
        if left.casefold() in wanted and right.casefold() in wanted:
            for pair in edge.get("pairs") or []:
                if len(pair) == 2:
                    keys.add((left.casefold(), str(pair[0]).casefold()))
                    keys.add((right.casefold(), str(pair[1]).casefold()))
    return keys


def update_sets(current: set, scores: dict, used: set, cfg: dict,
                join_keys: set) -> dict:
    """Hysteretic column update; returns ``(columns, added, removed)``.

    * a used (or join-key) column survives unless it is scored below
      ``em.column_drop``;
    * an unused column survives only when it is scored at least ``em.column_add``;
    * columns the SQL used but the set did not track are added.
    """
    em = cfg["em"]
    keep, added, removed = set(), [], []
    for key in sorted(current):
        score = scores.get(key)
        if key in used or key in join_keys:
            if score is None or score >= float(em["column_drop"]):
                keep.add(key)
            else:
                removed.append(key)
        else:
            if score is not None and score >= float(em["column_add"]):
                keep.add(key)
            else:
                removed.append(key)
    for key in sorted(used - current):
        keep.add(key)
        added.append(key)
    return {"columns": keep, "added": added, "removed": removed}


def _label(key: tuple[str, str]) -> str:
    return f"{key[0]}.{key[1]}"


# ---------------------------------------------------------------------------
# loop
# ---------------------------------------------------------------------------
def _init_cfg(cfg: dict) -> dict:
    init = cfg["em"]["init"]
    relevance = dict(cfg.get("relevance") or {})
    relevance.update({"table_threshold": init["table_threshold"],
                      "column_threshold": init["column_threshold"],
                      "bidirectional": False, "include_slot_ast": False})
    return {**cfg, "relevance": relevance}


def run_question(item: dict, summary_db: dict, schema_db: dict, cfg: dict,
                 record: dict, jev=jev_call, llm=chat_usage,
                 checker=check_prediction,
                 debug: dict | None = None) -> dict:
    """Run E0 + up to ``em.max_iterations`` rounds; every round is recorded."""
    em = cfg["em"]
    index = column_index(schema_db)
    state = {"question": item["question"], "evidence": item.get("evidence") or ""}
    record.setdefault("calls", [])
    record.setdefault("iterations", [])

    init_record = {"calls": [], "scores": {"table": [], "column": []},
                   "tables": [], "columns": []}
    init_trace = [] if debug is not None else None
    relevance_predict(state, summary_db, schema_db, _init_cfg(cfg), init_record,
                      call=jev, trace=init_trace)
    record["calls"] += init_record["calls"]
    tables = list(init_record["tables"])
    current = {(str(t).casefold(), str(c).casefold()) for t, c in init_record["columns"]}
    scores = {(str(card["table"]).casefold(), str(card["name"]).casefold()): float(card["score"])
              for card in init_record["scores"]["column"]}
    record["init"] = {"tables": tables, "columns": sorted(_label(k) for k in current),
                      "tables_scores": init_record["scores"]["table"],
                      "column_scores": init_record["scores"]["column"]}
    if debug is not None:
        debug["init"] = {"tables": tables, "columns": sorted(_label(k) for k in current),
                         "jev": init_trace}
    if not tables:
        record.update(status="no_tables", best=None)
        return record

    graph = adjacency(summary_db)
    closed = closure(graph, tables, int(em["max_bridges"]))
    tables = closed["tables"]
    join_keys = _join_keys(summary_db, tables)
    current |= join_keys
    current = {key for key in current if key[1] in index.get(key[0], {})}
    record["init"].update({"closed_tables": tables, "bridges": closed["bridges"],
                           "disconnected": closed["disconnected"]})

    req_trace = [] if debug is not None else None
    plan = requirements(state["question"], state["evidence"], cfg, llm, trace=req_trace)
    reqs = list(plan["requirements"])
    record["initial_requirements"] = list(reqs)
    record["requirements"] = reqs
    record["requirement_history"] = [
        {"stage": "initial", "requirements": list(reqs), "added": list(reqs)}
    ]
    record["requirements_ok"] = plan["ok"]
    record["calls"].append({"stage": "requirements", "usage": plan.get("usage")})
    if debug is not None:
        debug["requirements"] = {"parsed": reqs, "ok": plan["ok"],
                                 "error": plan.get("error"), "trace": req_trace}

    execution_cfg = em.get("execution_check") or {}
    execution_enabled = bool(execution_cfg.get("enabled", False))
    expansion_cfg = em.get("requirement_expansion") or {}
    expansion_enabled = bool(expansion_cfg.get("enabled", False))
    db_path = (Path(cfg["databases_dir"]) / item["db_id"]
               / f"{item['db_id']}.sqlite")
    feedback, previous_sql, previous_evaluation = None, None, None
    audited_requirement_sets: set[tuple[str, ...]] = set()
    stopped = "max_iterations"
    cover = float(em["requirement_cover"])
    for k in range(1, int(em["max_iterations"]) + 1):
        expansion_trace = [] if debug is not None else None
        expansion_result = {"triggered": False, "ok": None, "added": [], "error": None}
        feedback_for_m = feedback
        if (expansion_enabled and previous_evaluation
                and previous_evaluation["all_requirements_satisfied"]
                and _requirement_signature(reqs) not in audited_requirement_sets):
            audited_signature = _requirement_signature(reqs)
            expanded = expand_requirements(
                state["question"], state["evidence"], reqs, previous_evaluation,
                cfg, llm, trace=expansion_trace,
            )
            record["calls"].append({
                "stage": "requirement_expansion",
                "round": k,
                "usage": expanded.get("usage"),
            })
            reqs = list(expanded["requirements"])
            audited_requirement_sets.add(audited_signature)
            expansion_result = {
                "triggered": True,
                "ok": expanded["ok"],
                "added": list(expanded["added"]),
                "error": expanded.get("error"),
            }
            record["requirements"] = list(reqs)
            record["requirement_history"].append({
                "stage": "expansion",
                "round": k,
                "ok": expanded["ok"],
                "added": list(expanded["added"]),
                "requirements": list(reqs),
                "error": expanded.get("error"),
            })
            # The expansion call and this round's SQL writer must not see the
            # previous SQL. Other E-step feedback remains available.
            feedback_for_m = ({key: value for key, value in (feedback or {}).items()
                               if key != "sql"} or None)
        view = build_view(summary_db, schema_db, tables, int(em["sample_chars"]))
        sql_trace = [] if debug is not None else None
        written = write_sql(view, index, reqs, state["question"], state["evidence"],
                            feedback_for_m, cfg, tables, llm, trace=sql_trace)
        for usage in written.get("usage") or []:
            record["calls"].append({"stage": "sql", "round": k, "usage": usage})
        row = {"k": k, "valid": written["ok"], "tables": tables,
               "requirements": list(reqs),
               "requirements_added": list(expansion_result["added"]),
               "requirement_expansion": expansion_result,
               "allowed_columns": sorted(_label(x) for x in current)}
        if not written["ok"]:
            row.update(sql=None, problems=[written["error"]], calls=[])
            record["iterations"].append(row)
            if debug is not None:
                debug.setdefault("rounds", []).append({
                    "k": k, "valid": False, "problems": [written["error"]],
                    "llm": sql_trace, "requirements": reqs,
                    "requirement_expansion": {
                        **expansion_result, "trace": expansion_trace,
                    },
                    "allowed_columns": row["allowed_columns"]})
            feedback = {"sql": None, "problems": [written["error"]]}
            previous_evaluation = None
            continue

        sql = written["sql"]
        used = {(str(t).casefold(), str(c).casefold()) for t, c in written["columns"]}
        execution_check = None
        if execution_enabled:
            execution_check = checker(
                db_path,
                sql,
                float(execution_cfg.get("seconds", cfg["eval"]["exec_seconds"])),
                int(execution_cfg.get("max_rows", 1000)),
            )
        jev_trace = [] if debug is not None else None
        judged = estep(state["question"], state["evidence"], sorted(current), scores, reqs,
                       sql, index, cfg, execution_check=execution_check,
                       jev=jev, trace=jev_trace)
        coverage = (sum(1 for r in judged["requirement_scores"] if r["score"] >= cover)
                    / len(judged["requirement_scores"])) if judged["requirement_scores"] else None
        row.update(sql=sql, problems=[], used_columns=sorted(_label(x) for x in used),
                   column_scores=[{"column": _label(key), "score": value}
                                  for key, value in sorted(scores.items())],
                   requirement_scores=judged["requirement_scores"],
                   global_fit=judged["global_fit"], coverage=coverage,
                   calls=judged["calls"])
        if execution_check is not None:
            row.update(execution_check=execution_check,
                       execution_score=judged["execution_score"])
        record["calls"] += judged["calls"]

        update = update_sets(current, scores, used, cfg, join_keys)
        next_columns = {key for key in update["columns"]
                        if key[1] in index.get(key[0], {})}
        next_tables = closure(graph, sorted({t for t, _ in next_columns}),
                              int(em["max_bridges"]))["tables"] if next_columns else []
        removed_keys = [key for key in update["removed"] if key not in next_columns]
        row["set_changes"] = {
            "dropped": sorted(_label(x) for x in removed_keys),
            "added": sorted(_label(x) for x in update["added"]),
            "bridges": closed["bridges"],
            "disconnected": closed["disconnected"]}
        record["iterations"].append(row)

        unchanged = (sql == previous_sql and next_columns == current
                     and next_tables == tables
                     and not expansion_result["added"])
        previous_sql = sql
        feedback = {
            "sql": sql,
            "unmet_requirements": [r for r in judged["requirement_scores"]
                                   if r["score"] < cover],
            "dropped_columns": sorted(_label(x) for x in removed_keys),
            "added_columns": sorted(_label(x) for x in update["added"]),
            "disconnected": closed["disconnected"],
            "execution_check": execution_check,
        }
        previous_evaluation = {
            "all_requirements_satisfied": coverage == 1.0,
            "coverage": coverage,
            "global_fit": judged["global_fit"],
            "execution_check": execution_check,
            "execution_score": judged["execution_score"],
        }
        if debug is not None:
            debug.setdefault("rounds", []).append({
                "k": k, "valid": True, "llm": sql_trace, "jev": jev_trace,
                "requirements": reqs,
                "requirement_expansion": {
                    **expansion_result, "trace": expansion_trace,
                },
                "allowed_columns": row["allowed_columns"],
                "used_columns": row["used_columns"],
                "set_changes": row["set_changes"],
                "execution_check": execution_check,
                "execution_score": judged["execution_score"],
                "feedback": feedback})
        current, tables = next_columns, next_tables
        needs_requirement_audit = (
            expansion_enabled
            and coverage == 1.0
            and _requirement_signature(reqs) not in audited_requirement_sets
            and k < int(em["max_iterations"])
        )
        if unchanged and not needs_requirement_audit:
            stopped = "fixed_point"
            break
        execution_ready = (
            not execution_enabled
            or (
                execution_check["status"] == "normal_result"
                and judged["execution_score"]
                >= float(execution_cfg.get("score_threshold", 0.5))
            )
        )
        if (not needs_requirement_audit
                and execution_ready
                and judged["global_fit"] >= float(em["global_fit"])
                and (coverage is None or coverage == 1.0)):
            stopped = "global_fit"
            break

    record.update(status="ok", stopped=stopped, requirements=list(reqs),
                  best=_pick(record["iterations"]))
    return record


def _pick(iterations: list[dict]) -> dict | None:
    """Best valid round: execution, JEV scores, coverage, then earlier round."""
    valid = [row for row in iterations if row.get("valid")]
    if not valid:
        return None
    return max(valid, key=lambda row: (_execution_rank(row),
                                       row.get("execution_score") or 0.0,
                                       row.get("global_fit") or 0.0,
                                       row.get("coverage") if row.get("coverage") is not None else -1,
                                       -row["k"]))


def _execution_rank(row: dict) -> int:
    """Prefer normal results, then unchecked/empty results, then errors."""
    status = (row.get("execution_check") or {}).get("status")
    if status == "normal_result":
        return 2
    if status in (None, "empty_result"):
        return 1
    return 0
