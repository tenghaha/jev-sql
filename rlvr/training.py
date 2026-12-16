import torch

from .data import digest


def replay(g, batch, r):
    ids, actions, start = r["ids"], r["actions"], r["offset"]
    if (
        digest([ids, actions, start, r["key"]]) != r["signature"]
        or len(actions) != len(r["old"])
        or [a for a in actions if a >= start] != list(range(start, len(ids)))
    ):
        raise ValueError("segment mismatch")
    if r["key"] is None:
        return None
    m, key = g.start(batch["tables"], batch["snapshot"])
    if key != r["key"] or len(r["hashes"]) != len(ids) - start:
        raise ValueError("grammar mismatch")
    masks = []
    for tok, h in zip(ids[start:], r["hashes"]):
        valid, actual = g.mask(m)
        if actual != h or not valid[tok] or not m.accept_token(tok):
            raise ValueError("action mismatch")
        masks.append(valid)
    if m.is_terminated() != r["complete"]:
        raise ValueError("EOS mismatch")
    return torch.stack(masks) if masks else None


def logps(model, r, masks):
    device = next(model.parameters()).device
    ids = torch.tensor(r["ids"], device=device)
    actions = torch.tensor(r["actions"], device=device)
    logits = (
        model(ids[None, :-1], use_cache=False, logits_to_keep=actions - 1)
        .logits[0]
        .float()
    )
    if masks is not None:
        logits[-len(masks) :] = logits[-len(masks) :].masked_fill(
            ~masks.to(device), -torch.inf
        )
    return -torch.nn.functional.cross_entropy(logits, ids[actions], reduction="none")


def update(model, g, batch, opt, policy):
    opt.zero_grad(set_to_none=True)
    group = batch["group"]
    for r in group:
        masks = replay(g, batch, r)
        if not r["actions"]:
            raise RuntimeError("no sampled reasoning or SQL action")
        with torch.no_grad(), model.disable_adapter():
            ref = logps(model, r, masks)
        lp = logps(policy, r, masks)
        delta = lp.new_tensor(r["old"]) - lp
        ratio = (-delta).exp()
        gain = torch.minimum(ratio * r["adv"], ratio.clamp(0.8, 1.2) * r["adv"])
        kl = (ref - lp).expm1() - (ref - lp)
        loss = (0.02 * kl - gain).mean() / len(group)
        if not torch.isfinite(loss):
            raise ValueError("nonfinite loss")
        loss.backward()
        r.update(
            loss=loss.item(),
            kl=kl.detach().mean().item(),
            replay_mae=delta.detach().abs().mean().item(),
        )
    params = [p for p in model.parameters() if p.requires_grad]
    norm = torch.nn.utils.clip_grad_norm_(params, 1.0, error_if_nonfinite=True)
    batch["grad"] = norm.item()
    if norm.item() > 0:
        opt.step()
