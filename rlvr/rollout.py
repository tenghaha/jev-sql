import time

import torch

from .data import digest, execute, expand, link, schema, snapshot


def context(tok, x, ddl, tables, limit):
    text = "Briefly reason about this SQLite question, then give one SELECT query. Stop reasoning with </think>.\n"
    text += (
        "\n".join(ddl[t] for t in sorted(tables))
        + "\n"
        + x["question"]
        + "\n"
        + x["evidence"]
    )
    prompt = tok.apply_chat_template(
        [dict(role="user", content=text)],
        tokenize=False,
        add_generation_prompt=True,
        enable_thinking=True,
    )
    ids = tok.encode(prompt, add_special_tokens=False)
    if len(ids) > limit:
        raise ValueError("prompt exceeds budget")
    return ids


@torch.no_grad()
def draw(model, tok, g, prompt, tables, snap, seed, cfg):
    start = time.monotonic()
    free = cfg["mode"] == "free"
    m, key = (None, None) if free else g.start(tables, snap)
    ids = prompt.copy()
    rng = torch.Generator(device=model.device).manual_seed(seed)
    cache = None
    pos = 0

    def sample(valid=None):
        nonlocal cache, pos
        inputs = torch.tensor([ids[pos:]], device=model.device)
        out = model(inputs, past_key_values=cache, use_cache=True, logits_to_keep=1)
        cache = out.past_key_values
        pos = len(ids)
        logits = out.logits[0, -1].float()
        mass = 1.0
        if valid is not None:
            allowed = valid.to(model.device)
            mass = (logits.softmax(-1) * allowed).sum().item()
            logits = logits.masked_fill(~allowed, -torch.inf)
        if not torch.isfinite(logits.max()):
            raise RuntimeError("invalid logits")
        i = torch.multinomial(logits.softmax(-1), 1, generator=rng).item()
        old.append(logits.log_softmax(-1)[i].item())
        actions.append(len(ids))
        ids.append(i)
        return i, mass

    actions, old, hashes, alpha = [], [], [], []
    end = tok.convert_tokens_to_ids("</think>")
    reason = "length"
    for _ in range(cfg["think"]):
        token, _ = sample()
        if token == g.stop:
            reason = "reasoning_eos"
            break
        if token == end:
            break
    if reason != "reasoning_eos":
        if ids[-1] != end:
            ids.append(end)
        ids.extend(tok.encode("\n<sql>\n", add_special_tokens=False))
    offset = len(ids)
    budget = 0 if reason == "reasoning_eos" else cfg["tokens"] - len(old)
    for _ in range(budget):
        valid = None
        if m is not None:
            valid, h = g.mask(m)
            if not valid.any():
                reason = "dead"
                break
            hashes.append(h)
        i, mass = sample(valid)
        alpha.append(mass)
        if m is not None and not m.accept_token(i):
            raise RuntimeError("mask disagreement")
        if i == g.stop:
            if m is not None and not m.is_terminated():
                raise RuntimeError("EOS")
            reason = "eos"
            break
    sql = tok.decode(
        ids[offset:-1] if reason == "eos" else ids[offset:],
        skip_special_tokens=False,
        clean_up_tokenization_spaces=False,
    )
    record = dict(
        ids=ids,
        actions=actions,
        old=old,
        hashes=hashes,
        alpha=alpha,
        seed=seed,
        sql=sql,
        offset=offset,
        complete=reason == "eos",
        stop=reason,
        key=key,
        seconds=time.monotonic() - start,
    )
    record["signature"] = digest([ids, actions, offset, key])
    return record


def scores(api, x, ddl):
    keys = {f"t{i}": t for i, t in enumerate(ddl)}
    raw = api.score(
        x,
        ddl,
        {k: f"Is table {t} needed to answer the question?" for k, t in keys.items()},
    )
    return {v: raw[k] for k, v in keys.items()}


def rollout(model, tok, g, x, cfg, api, seed):
    ddl, graph = schema(x["path"])
    snap = snapshot(x["path"])
    tables = set(ddl)
    mode = cfg["mode"]
    probs = {}
    history = []

    def make_prompt():
        try:
            return context(tok, x, ddl, tables, cfg["prompt"])
        except ValueError as err:
            if str(err) != "prompt exceeds budget":
                raise
            compact = {t: graph.nodes[t]["compact"] for t in tables}
            return context(tok, x, compact, tables, cfg["prompt"])

    if mode in ("elastic", "static", "plus"):
        probs = scores(api, x, ddl)
        tables = link(graph, probs, cfg["tau"])
        if mode == "plus" and tables != set(ddl):
            tables.add(max(sorted(set(ddl) - tables), key=probs.get))
    initial = sorted(tables)
    while mode == "elastic" and tables != set(ddl):
        prompt = make_prompt()
        probe = draw(model, tok, g, prompt, tables, snap, seed + len(history), cfg)
        mass = probe["alpha"]
        low = any(max(a, b) < cfg["low"] for a, b in zip(mass, mass[1:]))
        if probe["complete"]:
            status, rows = execute(x["path"], probe["sql"], tables, 1)
            if status == "ok" and not rows:
                status = "empty"
        else:
            status = probe["stop"]
        history.append(dict(tables=sorted(tables), probe=probe, status=status, low=low))
        if status == "ok" and not low:
            break
        tables = expand(graph, probs, tables) if len(history) <= 2 else set(ddl)
    prompt = make_prompt()
    group = [
        draw(model, tok, g, prompt, tables, snap, seed + 100 + i, cfg)
        for i in range(cfg["group"])
    ]
    return dict(
        qid=x["qid"],
        db_id=x["db_id"],
        snapshot=snap,
        tables=sorted(tables),
        initial=initial,
        scores=probs,
        history=history,
        full=tables == set(ddl),
        group=group,
    )
