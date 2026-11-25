"""SQLite GT structure oracle. Only public template nodes cross the JEV boundary."""
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import Scope, traverse_scope


def role(node):
    chain = []
    child = node
    while child.parent and not isinstance(child.parent, exp.Select):
        chain.append(child.parent)
        child = child.parent
    if any(isinstance(n, exp.AggFunc) for n in chain):
        return "MEASURE"
    for n in chain:
        if isinstance(n, exp.Join):
            return "JOINKEY"
        if isinstance(n, exp.Order):
            return "SORT"
        if isinstance(n, (exp.Group, exp.Window)):
            return "DIMENSION"
        if isinstance(n, (exp.Where, exp.Having, exp.Limit, exp.Offset)):
            return "FILTER"
    if child.parent and isinstance(child.parent.parent, exp.Subquery):
        if isinstance(child.parent.parent.parent, (exp.In, exp.EQ, exp.Exists)):
            return "JOINKEY"
    return "MEASURE"


@dataclass
class Masked:
    template: dict
    slots: list
    values: dict
    offline_labels: dict
    physical_columns: list

    def restore(self, bindings, owners=None):
        def build(obj):
            if isinstance(obj, list):
                return [build(v) for v in obj]
            if not isinstance(obj, dict):
                return obj
            typ = obj["type"]
            if typ == "Slot":
                sid = obj["sid"]
                if obj["kind"] == "value":
                    return exp.Expression.load(self.values[sid])
                return exp.to_identifier(bindings[sid], quoted=True)
            if typ == "DataType.Type":
                return exp.DataType.Type(obj["value"])
            node = getattr(exp, typ)(**{k: build(v) for k, v in obj.items() if k != "type"})
            if typ == "Column" and not node.table and isinstance(obj.get("this"), dict):
                alias = (owners or {}).get(obj["this"].get("sid"))
                if alias:
                    node.set("table", exp.to_identifier(alias))
            return node
        return build(self.template)


def mask(sql, schema):
    tree = sqlglot.parse_one(sql, read="sqlite")
    if not isinstance(tree, exp.Query):
        raise ValueError("expected SELECT")
    columns = {t["name"].casefold(): {c["name"].casefold() for c in t["columns"]}
               for t in schema["tables"]}
    slots, values, holes, labels = [], {}, {}, {}
    physical = []

    def hole(node, kind, tag, **context):
        sid = len(slots) + 1
        leaf = {"type": "Slot", "role": tag, "kind": kind, "sid": sid}
        holes[id(node)] = leaf
        slots.append({**leaf, **context})
        if kind == "value":
            values[sid] = node.dump()
        else:
            labels[sid] = node.name
        return sid

    scopes = traverse_scope(tree)
    frames, outputs, aliases = {}, {}, {}
    changes = []
    ctes = {id(c.this): f"_cte{i}" for i, c in enumerate(tree.find_all(exp.CTE))}
    for c in tree.find_all(exp.CTE):
        changes.append((c.args["alias"], "this", exp.to_identifier(ctes[id(c.this)])))
        if c.alias_column_names:
            raise ValueError("explicit CTE column lists are not supported")

    for i, scope in enumerate(scopes):
        select = scope.expression
        out = {}
        if isinstance(select, exp.Select):
            for j, proj in enumerate(select.selects):
                name = proj.alias_or_name.casefold()
                if name:
                    out[name] = (f"_p{i}_{j}", proj)
        elif scope.union_scopes:
            out = outputs[id(scope.union_scopes[0])]
        outputs[id(scope)] = out
        frame = {}
        for j, (name, (ref, source)) in enumerate(scope.selected_sources.items()):
            alias = f"_r{i}_{j}"
            if isinstance(source, exp.Table):
                if source.name.casefold() not in columns:
                    raise ValueError(f"unknown physical table: {source.name}")
                sid = hole(source.this, "table", "TABLE", alias=alias)
                rel = source
            else:
                sid = None
                rel = ref if isinstance(ref, exp.Table) else ref.parent
                if isinstance(ref, exp.Table):
                    changes.append((ref, "this", exp.to_identifier(ctes[id(source.expression)])))
                if not isinstance(rel, (exp.Table, exp.Subquery)):
                    raise ValueError("unsupported derived relation")
            changes.append((rel, "alias", exp.TableAlias(this=exp.to_identifier(alias))))
            frame[name.casefold()] = (alias, sid, source)
        frames[id(scope)] = frame

    def output_ref(entry):
        name, proj = entry
        aliases[id(proj)] = (proj, name)
        return exp.to_identifier(name)

    for scope in scopes:
        frame = frames[id(scope)]
        # Walk only this SELECT. Scope.columns omits some output-alias references.
        for col in scope.find_all(exp.Column):
            key, qualifier = col.name.casefold(), col.table.casefold()
            owner = None
            visible = []
            current = scope
            while current:
                sources = frames[id(current)]
                visible.extend(sid for _, sid, _ in sources.values() if sid)
                if qualifier:
                    owner = sources.get(qualifier)
                else:
                    matches = [entry for entry in sources.values()
                               if (key in outputs[id(entry[2])] if isinstance(entry[2], Scope)
                                   else key in columns[entry[2].name.casefold()])]
                    owner = matches[0] if len(matches) == 1 else None
                if owner:
                    break
                current = current.parent
            named = outputs[id(scope)].get(key)
            if (not qualifier and named and col.find_ancestor(exp.Order, exp.Group, exp.Having)
                    and (isinstance(named[1], exp.Alias) or not frame)):
                changes.append((col, "this", output_ref(named)))
                continue
            if qualifier:
                if not owner:
                    raise ValueError("unresolved qualifier")
                changes.append((col, "table", exp.to_identifier(owner[0])))
            if col.is_star:
                continue
            if owner and isinstance(owner[2], Scope):
                changes.append((col, "this", output_ref(outputs[id(owner[2])][key])))
            elif owner:
                hole(col.this, "column", role(col), owners=[owner[1]] if qualifier else visible)
                physical.append((owner[2].name.casefold(), key))
            elif named and isinstance(named[1], exp.Alias) and not qualifier:
                changes.append((col, "this", output_ref(named)))
            elif (not qualifier and col.this.args.get("quoted")
                  and sql[col.this.meta.get("start", 0):][:1] == '"'):
                # SQLite's double-quoted string fallback, not a schema candidate.
                hole(col, "value", role(col))
                values[slots[-1]["sid"]] = exp.Literal.string(col.name).dump()
            else:
                raise ValueError(f"unresolved column: {col.sql()}")

    for node, key, value in changes:
        node.set(key, value)
    for out in outputs.values():
        for name, proj in out.values():
            if isinstance(proj, exp.Alias):
                proj.set("alias", exp.to_identifier(name))
    for proj, name in aliases.values():
        if not isinstance(proj, exp.Alias):
            wrapper = exp.Alias(alias=exp.to_identifier(name))
            proj.replace(wrapper)
            wrapper.set("this", proj)
    for val in tree.find_all(exp.Literal):
        hole(val, "value", role(val))
    if any(j.args.get("using") for j in tree.find_all(exp.Join)):
        raise ValueError("USING identifiers require a shared-column slot")

    def encode(node):
        if id(node) in holes:
            return holes[id(node)]
        if isinstance(node, exp.Expression):
            return {"type": type(node).__name__, **{k: encode(v) for k, v in node.args.items()}}
        if isinstance(node, exp.DataType.Type):
            return {"type": "DataType.Type", "value": node.value}
        if isinstance(node, list):
            return [encode(v) for v in node]
        return node
    return Masked(encode(tree), slots, values, labels, physical)
