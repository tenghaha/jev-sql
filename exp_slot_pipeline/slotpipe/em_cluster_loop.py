"""EM v1.3: multi-candidate result clustering and posterior feedback."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from .candidate_features import (
    choose_representative,
    cluster_contrast,
    extract_decisions,
    feedback_groups,
    project_responsibility,
)
from .em_graph import adjacency, build_view, closure, column_index
from .em_loop import inspect, normalized, parse_sql, requirements
from .llm import chat_usage, extract_json, jev_call
from .relevance import predict as relevance_predict
from .result_cluster import (
    archive_score,
    calculate_responsibilities,
    cluster_candidates,
    escalation_reasons,
    execute_for_cluster,
    stopping_ready,
)

__all__ = ["generate_candidates", "run_question"]


def _score(answer, key: str) -> float:
    value = (answer or {}).get("noul", (answer or {}).get("yes"))
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise ValueError(f"invalid noul score for {key}")
    return float(value)


def _init_cfg(cfg: dict) -> dict:
    init = cfg["em"]["init"]
    relevance = dict(cfg.get("relevance") or {})
    relevance.update({
        "table_threshold": init["table_threshold"],
        "column_threshold": init["column_threshold"],
        "bidirectional": False,
        "include_slot_ast": False,
    })
    return {**cfg, "relevance": relevance}


def _join_keys(summary_db: dict, tables: list[str]) -> set[tuple[str, str]]:
    wanted = {table.casefold() for table in tables}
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


def _label(key: tuple[str, str]) -> str:
    return f"{key[0]}.{key[1]}"


def _feedback_text(feedback: dict | None) -> str:
    if not feedback:
        return ""
    lines = [
        "PREVIOUS POSTERIOR FEEDBACK:",
        "REFERENCE SQL (revise locally; do not copy it blindly):",
        feedback.get("reference_sql") or "(none)",
    ]
    result = feedback.get("result_class") or {}
    if result:
        lines.append(
            "REFERENCE RESULT SHAPE: "
            f"rows={result.get('row_count')}, columns={result.get('column_count')}, "
            f"class_responsibility={result.get('responsibility')}, "
            f"result_alignment={result.get('alignment')}, "
            f"structure_quality={result.get('structure_quality')}"
        )
    for name, instruction in (
            ("preserve", "PRESERVE THESE HIGH-RESPONSIBILITY DECISIONS"),
            ("avoid", "REMOVE OR REPLACE THESE LOW-RESPONSIBILITY DECISIONS"),
            ("explore", "EXPLORE ALTERNATIVES FOR THESE UNCERTAIN DECISIONS")):
        items = (feedback.get("decision_groups") or {}).get(name) or []
        if items:
            lines.append(instruction + ":")
            lines.extend(
                f"- [{item['responsibility']:.2f}] {item['decision']}"
                for item in items[:20]
            )
    unmet = feedback.get("low_requirements") or []
    if unmet:
        lines.append("LOW EXPECTED REQUIREMENT COVERAGE:")
        lines.extend(
            f"- {item['id']} [{item['expectation']:.2f}] {item['text']}"
            for item in unmet
        )
    contrast = feedback.get("contrast") or {}
    if contrast.get("top_only"):
        lines.append("DECISIONS UNIQUE TO THE TOP RESULT CLASS: "
                     + "; ".join(contrast["top_only"]))
    if contrast.get("runner_up_only"):
        lines.append("ALTERNATIVES SEEN IN THE RUNNER-UP CLASS: "
                     + "; ".join(contrast["runner_up_only"]))
    failures = feedback.get("failures") or {}
    if failures:
        lines.append(
            "DETERMINISTIC OUTCOMES: "
            + ", ".join(f"{key}={value}" for key, value in sorted(failures.items()))
        )
    return "\n".join(lines)


def _candidate_prompt(
        view: dict,
        reqs: list[dict],
        question: str,
        evidence: str,
        feedback: dict | None,
        count: int,
) -> str:
    checklist = "\n".join(
        f"- {requirement['id']} [{requirement['kind']}] {requirement['text']}"
        for requirement in reqs
    ) or "- (none)"
    graph = json.dumps(view, ensure_ascii=False, separators=(",", ":"))
    block = _feedback_text(feedback)
    exploitation = count // 2
    exploration = count - exploitation
    return (
        f"TASK: generate exactly {count} candidate SQLite SELECT queries that answer "
        "the database question.\n\n"
        f"SCHEMA GRAPH (tables, columns and the only legal join keys):\n{graph}\n\n"
        f"FROZEN REQUIREMENTS:\n{checklist}\n\n"
        f"QUESTION:\n{question}\n\nEVIDENCE:\n{evidence or '(none)'}\n\n"
        "RULES:\n"
        "- each candidate is exactly one read-only SELECT statement;\n"
        "- use table and column names exactly as listed;\n"
        "- every join must follow a listed edge and exact column pair;\n"
        "- copy literal values only from the question, evidence, or listed samples;\n"
        "- every candidate must independently answer the complete question;\n"
        "- do not create variants that differ only in aliases or formatting;\n"
        f"- make about {exploitation} candidates refine the reference direction and "
        f"{exploration} candidates test uncertain structural decisions;\n"
        "- exploration candidates should change one main decision at a time.\n"
        + (f"\n{block}\n" if block else "")
        + f'\nReturn only JSON: {{"candidates": [{{"sql": "..."}}, ...]}} with exactly '
        f"{count} candidates."
    )


def generate_candidates(
        view: dict,
        index: dict,
        reqs: list[dict],
        question: str,
        evidence: str,
        feedback: dict | None,
        count: int,
        cfg: dict,
        allowed_tables: list[str],
        llm=chat_usage,
        trace: list | None = None,
) -> dict:
    prompt = _candidate_prompt(view, reqs, question, evidence, feedback, count)
    answer, usage = llm(prompt, cfg)
    if trace is not None:
        trace.append({
            "stage": "candidate_generation",
            "prompt": prompt,
            "answer": answer,
            "usage": usage,
        })
    if not answer:
        return {"candidates": [], "error": "empty model output", "usage": usage}
    try:
        items = extract_json(answer).get("candidates")
        if not isinstance(items, list):
            raise ValueError("missing candidates list")
    except ValueError as exc:
        return {"candidates": [], "error": str(exc), "usage": usage}

    candidates = []
    for position, item in enumerate(items[:count], start=1):
        raw_sql = str(item.get("sql") if isinstance(item, dict) else item or "").strip()
        candidate = {
            "id": f"i{position}",
            "position": position,
            "raw_sql": raw_sql,
            "sql": raw_sql,
            "valid": False,
            "problems": [],
        }
        try:
            tree = parse_sql(raw_sql)
            report = inspect(tree, index, allowed_tables)
            hard_problems = [
                problem for problem in report["problems"]
                if "not in the allowed set" in problem or "query has no FROM relation" in problem
            ]
            if hard_problems:
                raise ValueError("; ".join(hard_problems))
            candidate.update(
                sql=normalized(tree),
                valid=True,
                _tree=tree,
                features=extract_decisions(tree, index, allowed_tables),
                warnings=report["problems"],
            )
        except ValueError as exc:
            candidate["problems"] = [str(exc)]
        candidates.append(candidate)
    error = None if len(candidates) == count else (
        f"expected {count} candidates, got {len(candidates)}"
    )
    return {"candidates": candidates, "error": error, "usage": usage}


def _execution_for_invalid(candidate: dict) -> dict:
    message = "; ".join(candidate.get("problems") or [])
    semantic_markers = (
        "unknown column", "unknown alias", "ambiguous column",
        "not in the allowed set", "no from relation",
    )
    status = (
        "semantic_error"
        if any(marker in message.casefold() for marker in semantic_markers)
        else "syntax_error"
    )
    return {
        "status": status,
        "ok": False,
        "executed": False,
        "row_count": None,
        "column_count": None,
        "columns": [],
        "preview": [],
        "fingerprint": None,
        "error": message,
    }


def _judge_results(
        question: str,
        evidence: str,
        clusters: list[dict],
        cfg: dict,
        jev=jev_call,
        trace: list | None = None,
) -> dict:
    if not clusters:
        return {"calls": []}
    cards = {
        cluster["id"]: {
            "cluster_id": cluster["id"],
            "candidate_count": cluster["size"],
            "row_count": cluster["row_count"],
            "column_count": cluster["column_count"],
            "columns": cluster["columns"],
            "preview": cluster["preview"],
        }
        for cluster in clusters
    }
    questions = {
        cluster_id: {
            "type": "noul",
            "instructions": (
                f"Does result class {cluster_id}, based only on its result shape and preview, "
                "contain the answer requested by the question and evidence?"
            ),
        }
        for cluster_id in cards
    }
    state = {
        "question": question,
        "evidence": evidence or "",
        "result_classes": cards,
        "task": "Judge result content only. No SQL query is provided.",
    }
    answer = jev(state, questions, cfg)
    for cluster in clusters:
        cluster["alignment"] = _score(answer["answers"][cluster["id"]], cluster["id"])
    if trace is not None:
        trace.append({
            "stage": "result_alignment",
            "state": state,
            "questions": questions,
            "answers": answer["answers"],
            "usage": answer.get("usage"),
        })
    return {
        "calls": [{
            "stage": "result_alignment",
            "questions": len(questions),
            "usage": answer.get("usage"),
        }]
    }


def _judge_sql(
        question: str,
        evidence: str,
        reqs: list[dict],
        candidates: list[dict],
        cfg: dict,
        jev=jev_call,
        trace: list | None = None,
) -> dict:
    executable = [
        candidate for candidate in candidates
        if (candidate.get("execution") or {}).get("status")
        in ("normal_result", "empty_result")
    ]
    if not executable:
        return {"calls": []}
    cards = {
        candidate["id"]: {
            "candidate_id": candidate["id"],
            "query": candidate["sql"],
            "cluster_id": candidate.get("cluster_id") or "empty",
            "execution_status": candidate["execution"]["status"],
        }
        for candidate in executable
    }
    questions = {}
    keys = {}
    for candidate in executable:
        candidate_keys = {"requirements": {}}
        for position, requirement in enumerate(reqs):
            key = f"{candidate['id']}_r{position}"
            questions[key] = {
                "type": "noul",
                "instructions": (
                    f"Does candidate {candidate['id']} satisfy requirement "
                    f"{requirement['id']}: {requirement['text']}"
                ),
            }
            candidate_keys["requirements"][requirement["id"]] = key
        global_key = f"{candidate['id']}_g"
        questions[global_key] = {
            "type": "noul",
            "instructions": (
                f"Does candidate {candidate['id']} fully answer the question, including every "
                "condition and requested output?"
            ),
        }
        candidate_keys["global"] = global_key
        keys[candidate["id"]] = candidate_keys
    state = {
        "question": question,
        "evidence": evidence or "",
        "requirements": reqs,
        "candidates": cards,
        "task": "Judge each candidate's SQL structure against the frozen requirements.",
    }
    answer = jev(state, questions, cfg)
    for candidate in executable:
        candidate_keys = keys[candidate["id"]]
        candidate["jev"] = {
            "requirements": {
                requirement_id: _score(answer["answers"][key], key)
                for requirement_id, key in candidate_keys["requirements"].items()
            },
            "global_fit": _score(
                answer["answers"][candidate_keys["global"]],
                candidate_keys["global"],
            ),
        }
    if trace is not None:
        trace.append({
            "stage": "candidate_sql",
            "state": state,
            "questions": questions,
            "answers": answer["answers"],
            "usage": answer.get("usage"),
        })
    return {
        "calls": [{
            "stage": "candidate_sql",
            "questions": len(questions),
            "usage": answer.get("usage"),
        }]
    }


def _actual_tables(schema_db: dict) -> dict[str, str]:
    return {
        str(table["name"]).casefold(): str(table["name"])
        for table in schema_db.get("tables") or []
    }


def _update_schema(
        current: set[tuple[str, str]],
        tables: list[str],
        projection: dict,
        posterior: dict,
        summary_db: dict,
        schema_db: dict,
        graph: dict,
        cfg: dict,
) -> dict:
    settings = cfg["em_cluster"]["schema_update"]
    clusters = posterior.get("clusters") or []
    top = max(clusters, key=lambda item: item["responsibility"]) if clusters else None
    uncertain = (
        not top
        or top["responsibility"] < float(cfg["em_cluster"]["escalate"]["top_responsibility"])
        or float(posterior.get("entropy") or 0.0)
        > float(cfg["em_cluster"]["escalate"]["entropy"])
        or top["alignment"] < float(cfg["em_cluster"]["escalate"]["result_alignment"])
    )
    column_support = projection.get("columns") or {}
    table_support = projection.get("tables") or {}
    next_columns = set(current) if uncertain else {
        column for column in current
        if column_support.get(column, 0.0) >= float(settings["drop_column"])
    }
    added = {
        column for column, value in column_support.items()
        if value >= float(settings["add_column"])
    }
    next_columns |= added

    actual = _actual_tables(schema_db)
    if uncertain:
        seed_tables = {table.casefold() for table in tables}
    else:
        seed_tables = {
            table for table, value in table_support.items()
            if value >= float(settings["drop_table"])
        }
        seed_tables |= {table for table, _ in next_columns}
    if not seed_tables:
        seed_tables = {table.casefold() for table in tables}
    closed = closure(
        graph,
        [actual[table] for table in sorted(seed_tables) if table in actual],
        int(cfg["em"]["max_bridges"]),
    )
    next_tables = closed["tables"]
    join_keys = _join_keys(summary_db, next_tables)
    next_columns |= join_keys
    index = column_index(schema_db)
    next_columns = {
        key for key in next_columns if key[1] in index.get(key[0], {})
    }
    return {
        "columns": next_columns,
        "tables": next_tables,
        "uncertain": uncertain,
        "added": sorted(_label(key) for key in next_columns - current),
        "dropped": sorted(_label(key) for key in current - next_columns),
        "bridges": closed["bridges"],
        "disconnected": closed["disconnected"],
    }


def _round_feedback(
        candidates: list[dict],
        posterior: dict,
        projection: dict,
        reqs: list[dict],
        cfg: dict,
) -> dict | None:
    clusters = sorted(
        posterior.get("clusters") or [],
        key=lambda item: item["responsibility"],
        reverse=True,
    )
    if not clusters:
        failures = Counter(
            (candidate.get("execution") or {}).get("status", "unknown")
            for candidate in candidates
        )
        return {
            "reference_sql": None,
            "decision_groups": {"preserve": [], "explore": [], "avoid": []},
            "low_requirements": [
                {**requirement, "expectation": 0.0} for requirement in reqs
            ],
            "contrast": {},
            "failures": dict(failures),
        }
    by_id = {candidate["id"]: candidate for candidate in candidates}
    top = clusters[0]
    representative = choose_representative(top, by_id)
    groups = feedback_groups(
        projection.get("decisions") or {},
        cfg["em_cluster"]["feedback"]["preserve"],
        cfg["em_cluster"]["feedback"]["avoid"],
    )
    requirement_expectation = posterior.get("requirement_expectation") or {}
    threshold = float(cfg["em_cluster"]["escalate"]["requirement_expectation"])
    return {
        "reference_sql": representative["sql"],
        "result_class": {
            "id": top["id"],
            "fingerprint": top["fingerprint"],
            "row_count": top["row_count"],
            "column_count": top["column_count"],
            "responsibility": round(top["responsibility"], 4),
            "alignment": round(top["alignment"], 4),
            "structure_quality": round(top["structure_quality"], 4),
        },
        "decision_groups": groups,
        "low_requirements": [
            {
                **requirement,
                "expectation": round(
                    requirement_expectation.get(requirement["id"], 0.0), 4
                ),
            }
            for requirement in reqs
            if requirement_expectation.get(requirement["id"], 0.0) < threshold
        ],
        "contrast": cluster_contrast(
            top,
            clusters[1] if len(clusters) > 1 else None,
            by_id,
        ),
        "failures": dict(Counter(
            (candidate.get("execution") or {}).get("status", "unknown")
            for candidate in candidates
        )),
    }


def _public_candidate(candidate: dict) -> dict:
    return {key: value for key, value in candidate.items() if key != "_tree"}


def run_question(
        item: dict,
        summary_db: dict,
        schema_db: dict,
        cfg: dict,
        record: dict,
        jev=jev_call,
        llm=chat_usage,
        executor=execute_for_cluster,
        debug: dict | None = None,
) -> dict:
    """Run E0 and the adaptive 4-to-8 result-cluster loop."""
    em = cfg["em"]
    cluster_cfg = cfg["em_cluster"]
    index = column_index(schema_db)
    question = item["question"]
    evidence = item.get("evidence") or ""
    state = {"question": question, "evidence": evidence}
    record.setdefault("calls", [])
    record.setdefault("iterations", [])

    init_record = {
        "calls": [], "scores": {"table": [], "column": []},
        "tables": [], "columns": [],
    }
    init_trace = [] if debug is not None else None
    relevance_predict(
        state, summary_db, schema_db, _init_cfg(cfg), init_record,
        call=jev, trace=init_trace,
    )
    record["calls"] += init_record["calls"]
    tables = list(init_record["tables"])
    current = {
        (str(table).casefold(), str(column).casefold())
        for table, column in init_record["columns"]
    }
    record["init"] = {
        "tables": tables,
        "columns": sorted(_label(key) for key in current),
        "table_scores": init_record["scores"]["table"],
        "column_scores": init_record["scores"]["column"],
    }
    if debug is not None:
        debug["init"] = {"record": record["init"], "jev": init_trace}
    if not tables:
        record.update(status="no_tables", best=None, stopped="no_tables")
        return record

    graph = adjacency(summary_db)
    closed = closure(graph, tables, int(em["max_bridges"]))
    tables = closed["tables"]
    current |= _join_keys(summary_db, tables)
    current = {key for key in current if key[1] in index.get(key[0], {})}
    record["init"].update({
        "closed_tables": tables,
        "bridges": closed["bridges"],
        "disconnected": closed["disconnected"],
    })

    requirement_trace = [] if debug is not None else None
    plan = requirements(question, evidence, cfg, llm, trace=requirement_trace)
    reqs = list(plan["requirements"])
    record.update(
        requirements=reqs,
        initial_requirements=reqs,
        requirements_ok=plan["ok"],
    )
    record["calls"].append({"stage": "requirements", "usage": plan.get("usage")})
    if debug is not None:
        debug["requirements"] = {
            "parsed": reqs,
            "ok": plan["ok"],
            "error": plan.get("error"),
            "trace": requirement_trace,
        }

    db_path = (
        Path(cfg["databases_dir"]) / item["db_id"] / f"{item['db_id']}.sqlite"
    )
    count = int(cluster_cfg["initial_candidates"])
    max_count = int(cluster_cfg["max_candidates"])
    feedback = None
    previous_top_fingerprint = None
    archive = []
    appearances = Counter()
    empty_fallbacks = []
    stopped = "max_iterations"

    for round_number in range(1, int(cluster_cfg["max_iterations"]) + 1):
        view = build_view(
            summary_db, schema_db, tables, int(em["sample_chars"])
        )
        generation_trace = [] if debug is not None else None
        generated = generate_candidates(
            view, index, reqs, question, evidence, feedback, count, cfg,
            tables, llm=llm, trace=generation_trace,
        )
        record["calls"].append({
            "stage": "candidate_generation",
            "round": round_number,
            "questions": 0,
            "usage": generated.get("usage"),
        })
        candidates = generated["candidates"]
        for candidate in candidates:
            if candidate["valid"]:
                candidate["execution"] = executor(
                    db_path,
                    candidate["sql"],
                    float(cluster_cfg["execution_seconds"]),
                    int(cluster_cfg["result_preview_rows"]),
                )
            else:
                candidate["execution"] = _execution_for_invalid(candidate)

        clusters = cluster_candidates(candidates)
        jev_trace = [] if debug is not None else None
        result_judgment = _judge_results(
            question, evidence, clusters, cfg, jev=jev, trace=jev_trace,
        )
        sql_judgment = _judge_sql(
            question, evidence, reqs, candidates, cfg, jev=jev, trace=jev_trace,
        )
        record["calls"] += result_judgment["calls"] + sql_judgment["calls"]
        posterior = calculate_responsibilities(
            candidates,
            clusters,
            reqs,
            epsilon=float(cluster_cfg["epsilon"]),
            temperature=float(cluster_cfg["responsibility_temperature"]),
        )
        projection = project_responsibility(candidates, clusters)
        changes = _update_schema(
            current, tables, projection, posterior, summary_db, schema_db,
            graph, cfg,
        )
        reasons = escalation_reasons(posterior, cluster_cfg["escalate"])
        next_count = max_count if (count >= max_count or reasons) else count
        feedback = _round_feedback(candidates, posterior, projection, reqs, cfg)

        sorted_clusters = sorted(
            clusters, key=lambda item: item["responsibility"], reverse=True
        )
        top = sorted_clusters[0] if sorted_clusters else None
        representative = None
        by_id = {candidate["id"]: candidate for candidate in candidates}
        for cluster in clusters:
            appearances[cluster["fingerprint"]] += 1
            member = choose_representative(cluster, by_id)
            archive.append({
                "k": round_number,
                "cluster": dict(cluster),
                "candidate": _public_candidate(member),
            })
        if top:
            representative = choose_representative(top, by_id)
        empty_fallbacks.extend(
            {"k": round_number, "candidate": _public_candidate(candidate)}
            for candidate in candidates
            if (candidate.get("execution") or {}).get("status") == "empty_result"
        )

        row = {
            "k": round_number,
            "candidate_count": count,
            "generation_error": generated.get("error"),
            "tables": list(tables),
            "allowed_columns": sorted(_label(key) for key in current),
            "requirements": reqs,
            "candidates": [_public_candidate(candidate) for candidate in candidates],
            "clusters": clusters,
            "posterior": {
                "entropy": posterior["entropy"],
                "requirement_expectation": posterior["requirement_expectation"],
                "top_cluster_id": top["id"] if top else None,
                "top_fingerprint": top["fingerprint"] if top else None,
            },
            "projection": {
                "decisions": projection["decisions"],
                "tables": projection["tables"],
                "columns": {
                    _label(key): value for key, value in projection["columns"].items()
                },
            },
            "set_changes": {
                key: value for key, value in changes.items() if key != "columns"
            },
            "escalation_reasons": reasons,
            "next_candidate_count": next_count,
            "feedback": feedback,
        }
        record["iterations"].append(row)
        if debug is not None:
            debug.setdefault("rounds", []).append({
                **row,
                "generation_trace": generation_trace,
                "jev_trace": jev_trace,
            })

        should_stop = bool(
            top and representative and stopping_ready(
                posterior,
                representative,
                previous_top_fingerprint,
                cluster_cfg["stop"],
            )
        )
        previous_top_fingerprint = top["fingerprint"] if top else None
        current = changes["columns"]
        tables = changes["tables"]
        count = next_count
        if should_stop:
            stopped = "stable_result"
            break

    best = None
    if archive:
        for entry in archive:
            fingerprint = entry["cluster"]["fingerprint"]
            entry["archive_score"] = archive_score(
                entry["cluster"], appearances[fingerprint]
            )
        best_entry = max(
            archive,
            key=lambda entry: (
                entry["archive_score"],
                entry["candidate"].get("structure_quality", 0.0),
                -entry["k"],
            ),
        )
        best = {
            "k": best_entry["k"],
            "candidate_id": best_entry["candidate"]["id"],
            "cluster_id": best_entry["cluster"]["id"],
            "fingerprint": best_entry["cluster"]["fingerprint"],
            "archive_score": best_entry["archive_score"],
            "sql": best_entry["candidate"]["sql"],
        }
    elif empty_fallbacks:
        fallback = max(
            empty_fallbacks,
            key=lambda entry: (
                entry["candidate"].get("structure_quality", 0.0),
                -entry["k"],
            ),
        )
        best = {
            "k": fallback["k"],
            "candidate_id": fallback["candidate"]["id"],
            "cluster_id": "empty",
            "fingerprint": None,
            "archive_score": 0.0,
            "sql": fallback["candidate"]["sql"],
        }

    record.update(
        status="ok",
        stopped=stopped,
        best=best,
        sql=best["sql"] if best else None,
        candidate_appearances=dict(appearances),
    )
    return record
