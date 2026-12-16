"""fkprofile v3: key-aware candidate generation + declared-key preference.

Fixes found while auditing the first data-key run:
  * the ``<table>_id`` convention must point at the table's *key* column, not at
    any column of that table (``card.disp_id`` was matching ``disp.client_id``);
  * a data-derived "unique" column is only a plausible key when its name looks
    like one and the table is big enough for uniqueness to be meaningful
    (``League.country_id`` is unique on an 11-row table, but it is not a key);
  * when a column maps into several parents, a declared key wins over a
    data-derived one (``Match.country_id`` belongs to ``Country.id``, not to
    ``League.country_id``).
"""

from __future__ import annotations

import re
import sqlite3
import time

__all__ = ["infer_edges"]

_INT = {"INT", "INTEGER", "BIGINT", "SMALLINT", "TINYINT", "INT2", "INT8", "MEDIUMINT"}
_REAL = {"REAL", "DOUBLE", "FLOAT", "NUMERIC", "DECIMAL", "NUMBER"}
_TEXT = {"TEXT", "VARCHAR", "CHAR", "CLOB", "DATE", "DATETIME", "TIMESTAMP", "TIME"}


def _q(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def _singulars(table: str) -> set[str]:
    base = _norm(table)
    out = {base}
    if base.endswith("ies") and len(base) > 4:
        out.add(base[:-3] + "y")
    if base.endswith("es") and len(base) > 3:
        out.add(base[:-2])
    if base.endswith("s") and len(base) > 2:
        out.add(base[:-1])
    return {form for form in out if form}


def _affinity(type_: str) -> str:
    text = (type_ or "").upper().strip()
    base = text.split("(")[0].strip()
    if base in _INT or text.endswith("INT"):
        return "int"
    if base in _REAL:
        return "real"
    if base in _TEXT:
        return "text"
    return "other"


_KEYISH_NAMES = {"id", "code", "key", "no", "num", "number", "uuid", "guid", "ref"}
#: suffixes that make a column name look like a key ("player_id", "setCode", ...).
#: "id" must be allowed as a suffix even though it is only two characters long -
#: every surrogate foreign key ends with it.
_KEYISH_SUFFIXES = ("id", "code", "key", "uuid", "guid", "ref", "num", "number")


def _looks_like_key(column: str) -> bool:
    name = _norm(column)
    return name in _KEYISH_NAMES or any(name.endswith(suffix)
                                        for suffix in _KEYISH_SUFFIXES)


def _own_key_name(column: str, table: str) -> bool:
    """Is this column named like ``table``'s own surrogate key?

    ``EmailAddress.EmailAddressID`` is the row identity of ``EmailAddress``, not a
    foreign key; without declared keys nothing else would stop it from being linked
    to some unrelated ``...AddressID`` column.
    """
    name = _norm(column)
    if name == "id":
        return True
    return any(name in (form + "id", form + "key", form + "code", form + "no")
               for form in _singulars(table))


def _rule(child_col: str, parent_col: str, parent_table: str, cfg: dict) -> str | None:
    """Name evidence for ``child_col`` pointing at ``parent_table.parent_col``."""
    min_name = int(cfg.get("fk_min_name", 6))
    min_suffix = int(cfg.get("fk_min_suffix", 4))
    child, parent = _norm(child_col), _norm(parent_col)
    if child == parent and len(child) >= min_name:
        return "same_name"
    short, long_ = (child, parent) if len(child) <= len(parent) else (parent, child)
    if len(short) >= min_suffix and len(long_) > len(short) and long_.endswith(short) \
            and _looks_like_key(parent_col):
        # a shared suffix is weak evidence: only accept it when the parent column
        # looks like a key (delivery_order_id -> order_id), not for values
        # (start_year -> year, BillingPostalCode -> PostalCode)
        return "suffix"
    for table in _singulars(parent_table):
        if child in (table + "id", table + "key", table + "code", table + "no"):
            return "table_name"
    return None


def _declared_keys(con: sqlite3.Connection, table: str,
                   columns: list[dict]) -> dict[str, str]:
    out: dict[str, str] = {}
    pks = [c["name"] for c in columns if c.get("pk")]
    if len(pks) == 1:
        out[pks[0]] = "primary_key"
    try:
        indexes = con.execute(f"PRAGMA index_list({_q(table)})").fetchall()
    except sqlite3.Error:
        return out
    for index in indexes:
        name, unique = index[1], index[2]
        if not unique:
            continue
        try:
            members = [row[2] for row in con.execute(f"PRAGMA index_info({_q(name)})")
                       if row[2]]
        except sqlite3.Error:
            continue
        if len(members) == 1:
            out.setdefault(members[0], "unique_index")
    return out


def _unique_by_data(con: sqlite3.Connection, table: str, column: str,
                    rows: int | None, sample_cap: int = 20_000) -> bool:
    inner = f"SELECT {_q(column)} AS v FROM {_q(table)} WHERE {_q(column)} IS NOT NULL"
    if rows is not None and rows > sample_cap:
        inner += f" LIMIT {sample_cap}"
    try:
        total, distinct = con.execute(
            f"SELECT COUNT(v), COUNT(DISTINCT v) FROM ({inner})").fetchone()
    except sqlite3.Error:
        return False
    total, distinct = int(total or 0), int(distinct or 0)
    return total > 0 and total == distinct


def _containment(con: sqlite3.Connection, child: str, child_col: str, parent: str,
                 parent_col: str, sample: int) -> tuple[int, int]:
    sql = (f"WITH s AS (SELECT DISTINCT {_q(child_col)} AS v FROM {_q(child)} "
           f"WHERE {_q(child_col)} IS NOT NULL LIMIT {int(sample)}), "
           f"m AS (SELECT DISTINCT {_q(parent_col)} AS v FROM {_q(parent)} "
           f"WHERE {_q(parent_col)} IN (SELECT v FROM s)) "
           f"SELECT (SELECT COUNT(*) FROM s), (SELECT COUNT(*) FROM m)")
    try:
        sampled, matched = con.execute(sql).fetchone()
    except sqlite3.Error:
        return 0, 0
    return int(sampled or 0), int(matched or 0)


def _declared_pairs(con: sqlite3.Connection, tables: list[str]) -> set[tuple]:
    out: set[tuple] = set()
    for table in tables:
        try:
            rows = con.execute(f"PRAGMA foreign_key_list({_q(table)})").fetchall()
        except sqlite3.Error:
            continue
        for row in rows:
            ref, from_col, to_col = row[2], row[3], row[4]
            if ref in tables and from_col and to_col:
                out.add((table, from_col, ref, to_col))
    return out


def infer_edges(con: sqlite3.Connection, tables: list[str], profiles: list[dict],
                cfg: dict) -> dict:
    """Discover the join edges the DDL did not declare.

    Returns ``{"edges": [...], "stats": {...}}``; every edge is
    ``{"from", "to", "pairs": [[child_col, parent_col]], "source": "profiled",
    "rule", "key", "containment", "sampled"}``.
    """
    sample = int(cfg.get("fk_sample", 200))
    min_containment = float(cfg.get("fk_min_containment", 0.9))
    min_sampled = int(cfg.get("fk_min_sampled", 3))
    budget = float(cfg.get("fk_budget_seconds", 180))
    use_data_keys = bool(cfg.get("fk_data_keys", True))
    min_key_rows = int(cfg.get("fk_min_key_rows", 100))
    started = time.perf_counter()

    columns = {p["name"]: p.get("columns") or [] for p in profiles}
    row_counts = {p["name"]: p.get("rows") for p in profiles}
    declared_keys = {t: _declared_keys(con, t, columns.get(t) or []) for t in tables}
    declared = _declared_pairs(con, tables)
    # a declared FK is authoritative for its column: adding a second parent would
    # fabricate "subset" joins (every Employee id is also a valid BusinessEntity id,
    # so value containment alone cannot tell the two parents apart)
    declared_columns = {(child, col) for child, col, _parent, _pcol in declared}

    proposals: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
    for parent in tables:
        parent_cols = {c["name"]: c for c in columns.get(parent) or []}
        key_columns = set(declared_keys.get(parent, {}))
        for child in tables:
            if child == parent:
                continue
            child_cols = columns.get(child) or []
            child_pks = [c["name"] for c in child_cols if c.get("pk")]
            for column in child_cols:
                name = column["name"]
                if len(child_pks) == 1 and name in child_pks:
                    continue
                if _own_key_name(name, child):
                    continue                    # the child's own surrogate key
                if (child, name) in declared_columns:
                    continue                    # the DDL already says where it points
                affinity = _affinity(column.get("type"))
                for parent_col, meta in parent_cols.items():
                    if _affinity(meta.get("type")) != affinity:
                        continue
                    rule = _rule(name, parent_col, parent, cfg)
                    if not rule:
                        continue
                    if rule == "table_name" and parent_col not in key_columns \
                            and _norm(parent_col) != "id":
                        # "<table>_id" points at the table's key, not at any column
                        continue
                    if (child, name, parent, parent_col) in declared:
                        continue
                    proposals.setdefault((parent, parent_col), []).append(
                        (child, name, rule))

    edges: list[dict] = []
    checked = 0
    data_key_checks = 0
    aborted = False
    for (parent, parent_col), children in sorted(proposals.items()):
        if aborted:
            break
        key = declared_keys.get(parent, {}).get(parent_col)
        if key is None and use_data_keys:
            if not _looks_like_key(parent_col):
                continue
            if (row_counts.get(parent) or 0) < min_key_rows:
                continue
            if time.perf_counter() - started > budget:
                aborted = True
                break
            data_key_checks += 1
            if _unique_by_data(con, parent, parent_col, row_counts.get(parent)):
                key = "data_unique"
        if key is None:
            continue
        for child, child_col, rule in sorted(children):
            if time.perf_counter() - started > budget:
                aborted = True
                break
            checked += 1
            sampled, matched = _containment(con, child, child_col, parent,
                                            parent_col, sample)
            if sampled < min_sampled:
                continue
            fraction = matched / sampled
            if fraction < min_containment:
                continue
            edges.append({
                "from": child, "to": parent,
                "pairs": [[child_col, parent_col]],
                "source": "profiled",
                "rule": rule,
                "key": key,
                "containment": round(fraction, 3),
                "sampled": sampled,
            })

    # one edge per (child column, parent column) direction, then one *undirected*
    # edge per column pair: A.c -> B.c and B.c -> A.c describe the same join
    best_key: dict[tuple[str, str], dict] = {}
    undirected: dict[tuple, dict] = {}
    for edge in edges:
        child, parent = edge["from"], edge["to"]
        child_col, parent_col = edge["pairs"][0]
        # preference: the child named after the parent table > same name > suffix,
        # and a declared key beats a data-derived one
        score = (0 if edge["key"] == "data_unique" else 1,
                 {"table_name": 3, "same_name": 2, "suffix": 1}.get(edge["rule"], 0))
        current = best_key.get((child, child_col))
        if current is None or score > current["_score"]:
            best_key[(child, child_col)] = {**edge, "_score": score}
    for edge in best_key.values():
        child, parent = edge["from"], edge["to"]
        child_col, parent_col = edge["pairs"][0]
        pair_key = (min(child, parent), max(child, parent),
                    min(child_col, parent_col), max(child_col, parent_col))
        current = undirected.get(pair_key)
        if current is None or edge["_score"] > current["_score"]:
            undirected[pair_key] = edge
    chosen = sorted(({k: v for k, v in e.items() if k != "_score"}
                     for e in undirected.values()),
                    key=lambda e: (e["from"], e["pairs"][0][0], e["to"]))
    stats = {
        "candidates": sum(len(v) for v in proposals.values()),
        "checked": checked,
        "accepted": len(chosen),
        "dropped_by_key_preference": len(edges) - len(chosen),
        "key_columns": len(proposals),
        "data_key_checks": data_key_checks,
        "aborted": aborted,
        "seconds": round(time.perf_counter() - started, 2),
        "sample": sample,
        "min_containment": min_containment,
    }
    return {"edges": chosen, "stats": stats}
