"""Two-stage choice experiment. No SQL or private literal map in this interface."""
import json
import math
import re

from .llm import jev_call


def decode(answer, keys):
    keys = list(keys)
    probs = {k: float(v) for k, v in (answer.get("probabilities") or {}).items()
             if k in keys and isinstance(v, (float, int)) and math.isfinite(v)}
    for field in ("choice", "answer", "selected", "option"):
        value = answer.get(field)
        if value in keys:
            return value, probs.get(value, 0)
        if type(value) is int and 0 <= value < len(keys):
            return keys[value], probs.get(keys[value], 0)
    if probs:
        key = max(probs, key=probs.get)
        return key, probs[key]
    raise ValueError("unreadable choice answer")


def size(obj):
    # UTF-8 byte count is a conservative upper bound for byte-level BPE.
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode())


class ContextLimit(ValueError):
    pass


def context_error(exc):
    return isinstance(exc, ContextLimit) or re.search(
        r"context|too many tokens|token limit|maximum.*tokens|413|payload too large", str(exc), re.I)


ROLE_HINT = {
    "MEASURE": "This column contributes to a result expression. Follow the enclosing operators "
               "to identify what is returned, counted, aggregated, tested or used in arithmetic.",
    "FILTER": "This column constrains which rows or groups qualify. Match the predicate and "
              "its operands to the condition in the question or evidence.",
    "JOINKEY": "This column links relations or matches an outer expression to a subquery. "
               "Check this side of the match, its counterpart and their relation aliases.",
    "DIMENSION": "This column defines a grouping or partitioning dimension. Identify the "
                 "entity or attribute at which the result is grouped.",
    "SORT": "This column determines ordering. Identify what is ranked, the ordering expression "
            "and its direction, including ordering within a window.",
}


def column_paths(template):
    paths = {}

    def visit(node, path):
        if isinstance(node, list):
            for i, child in enumerate(node):
                visit(child, f"{path}[{i}]")
        elif isinstance(node, dict):
            if node.get("type") == "Slot":
                if node["kind"] == "column":
                    paths[node["sid"]] = path
                return
            for key, child in node.items():
                if isinstance(child, (dict, list)):
                    visit(child, f"{path}{' > ' if path else ''}{node['type']}.{key}")

    visit(template, "")
    return paths


def slot_choices(ask, state, tables, slots, catalog, trace, role_guidance=False):
    """One independent choice per occurrence; column ids remain stable across batches."""
    qs = {}
    paths = column_paths(state["slot_ast"]) if role_guidance else {}
    for slot in slots:
        sid = slot["sid"]
        visible = {tables[t] for t in slot["owners"]}
        criteria = {"none": "No eligible column fits."}
        criteria.update({cid: cid for cid, card in catalog.items() if card["table"] in visible})
        qs[sid] = {"type": "choice", "criteria": criteria,
                   "instructions": f"Which column ID best fills {slot['role']} slot {sid} in slot_ast? "
                   "Use the shared column cards. Different slots may use the same ID."}
        if role_guidance:
            qs[sid]["instructions"] += (
                f" Role: {ROLE_HINT[slot['role']]} AST location: {paths[sid]}. "
                "Interpret this role in the context of the entire slot_ast, including the surrounding "
                "operators and related slots. Use the question and evidence to select the column ID; "
                "choose none if no eligible column fits.")
    votes = {}

    def submit(sids):
        eligible = set().union(*(qs[sid]["criteria"] for sid in sids))
        shared = {k: v for k, v in catalog.items() if k in eligible}
        try:
            ans = ask("columns", {**state, "selected_tables_by_sid": tables, "columns": shared},
                      {f"s{sid}": qs[sid] for sid in sids})
        except (RuntimeError, ContextLimit) as exc:
            if not context_error(exc) or len(sids) == 1:
                raise
            trace.append({"fallback": "by_slot", "slots": sids})
            mid = len(sids) // 2
            submit(sids[:mid])
            submit(sids[mid:])
            return
        for sid in sids:
            cid, score = ans[f"s{sid}"]
            if cid != "none":
                votes[sid] = [(score, catalog[cid]["table"], catalog[cid]["column"])]

    if qs:
        submit(list(qs))
    return votes


def fill(question, evidence, template, slots, cards, schema, cfg, trace, call=jev_call):
    state = {"question": question, "evidence": evidence or "", "slot_ast": template}
    settings = cfg["fill"]

    def ask(stage, state_, qs):
        shared = size(state_)
        if (shared + size(qs) > settings["batch_budget"]
                or any(shared + size(q) > settings["question_budget"] for q in qs.values())):
            raise ContextLimit("estimated context exceeds configured budget")
        response = call(state_, qs, cfg)
        trace.append({"stage": stage, "questions": len(qs), "usage": response.get("usage")})
        return {k: decode(response["answers"][k], q["criteria"]) for k, q in qs.items()}

    table_slots = [s for s in slots if s["kind"] == "table"]
    col_slots = [s for s in slots if s["kind"] == "column"]
    table_cards = {f"t{i}": {k: t.get(k) for k in ("name", "summary", "rows", "n_columns", "neighbours")}
                   for i, t in enumerate(cards["tables"])}
    choices = {k: v["name"] for k, v in table_cards.items()}
    qs = {f"s{s['sid']}": {"type": "choice", "criteria": choices,
                            "instructions": f"Which candidate is table slot {s['sid']} ({s['alias']})?"}
          for s in table_slots}
    ans = ask("tables", {**state, "tables": table_cards}, qs) if qs else {}
    tables = {s["sid"]: choices[ans[f"s{s['sid']}"][0]] for s in table_slots}
    bindings = tables.copy()
    votes, selected = {}, {}
    for t in schema["tables"]:
        if t["name"] in tables.values():
            selected[t["name"]] = t["columns"]
    criteria = {"none": "This column fits no slot."}
    criteria.update({f"sid{s['sid']}": f"{s['role']} column at slot {s['sid']}" for s in col_slots})
    col_state = {**state, "selected_tables_by_sid": tables}
    groups = {}
    candidates = {}
    catalog = {}
    direction = settings.get("direction", "column_to_slot")
    if direction not in ("column_to_slot", "slot_to_column"):
        raise ValueError(f"unknown fill direction: {direction}")
    for table, cols in selected.items():
        group = {}
        for col in cols:
            key = f"c{len(candidates)}"
            candidates[key] = (table, col["name"])
            desc = {"table": table, "column": col["name"], "type": col["type"],
                    "sample": str(col["sample"] if col.get("sample") is not None else "")[:settings["sample_chars"]]}
            if direction == "slot_to_column":
                catalog[key] = desc
                continue
            group[key] = {"type": "choice", "criteria": criteria, "instructions":
                          "Which column slot is best filled by this column? Choose none if unused. "
                          + json.dumps(desc, ensure_ascii=False)}
        groups[table] = group

    def submit(qs, combined):
        try:
            answers = ask("columns", col_state, qs)
        except (RuntimeError, ContextLimit) as exc:
            if not context_error(exc):
                raise
            if combined and len(groups) > 1:
                batches = groups.values()
            elif len(qs) > 1:
                items = list(qs.items())
                mid = len(items) // 2
                batches = [dict(items[:mid]), dict(items[mid:])]
            else:
                raise
            trace.append({"fallback": "by_table" if combined and len(groups) > 1 else "by_column_chunk"})
            for batch in batches:
                submit(batch, False)
            return
        for key, (option, score) in answers.items():
            if option != "none":
                votes.setdefault(int(option[3:]), []).append((score, *candidates[key]))

    if direction == "slot_to_column":
        votes = slot_choices(ask, state, tables, col_slots, catalog, trace,
                             role_guidance=settings.get("role_guidance", False))
    elif col_slots:
        submit({k: v for g in groups.values() for k, v in g.items()}, True)
    linked = []
    owners = {}
    for s in col_slots:
        sid = s["sid"]
        valid = {tables[t] for t in s["owners"]}
        ranked = sorted(votes.get(sid, []), key=lambda x: (-x[0], x[1], x[2]))
        for _, table, column in ranked:
            if table in valid:
                bindings[sid] = column
                linked.append((table, column))
                owners[sid] = next(s1["alias"] for s1 in table_slots
                                   if s1["sid"] in s["owners"] and tables[s1["sid"]] == table)
                break
    return {"bindings": bindings, "owners": owners, "votes": votes,
            "tables": list(tables.values()), "columns": linked,
            "missing": [s["sid"] for s in col_slots if s["sid"] not in bindings]}
