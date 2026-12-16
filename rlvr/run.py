import argparse
import json
import os
import random
import time

os.environ.setdefault("USE_HUB_KERNELS", "NO")
from pathlib import Path

import torch
import torch.distributed as dist
from dotenv import load_dotenv
from peft import LoraConfig, PeftModel, get_peft_model
from transformers import AutoModelForCausalLM, AutoTokenizer

from .api import Client
from .data import digest, load, sample_id, samples, schema, snapshot
from .filtering import training
from .grammar import Grammar
from .rollout import rollout
from .training import replay, update
from .verifier import reward


def main():
    load_dotenv()
    p = argparse.ArgumentParser()
    p.add_argument("task", choices=["train", "infer"])
    p.add_argument("--config", type=Path, default=Path("configs/smoke.json"))
    p.add_argument("--variant", default="A5")
    p.add_argument("--mode", choices=["elastic", "full", "free", "static", "plus"])
    p.add_argument("--split", choices=["mini", "dev"], default="mini")
    p.add_argument("--root", default="BIRD")
    p.add_argument("--model")
    p.add_argument("--limit", type=int, default=2)
    p.add_argument("--seed", type=int)
    p.add_argument("--exclude-first", type=int, default=0)
    p.add_argument("--tau", type=float)
    p.add_argument("--annotations", type=Path, default=Path("artifacts"))
    p.add_argument("--output", required=True, type=Path)
    p.add_argument("--adapter", type=Path)
    p.add_argument("--resume", action="store_true")
    a = p.parse_args()
    cfg = load(a.config) | load(Path("configs/variants.json"))[a.variant]
    train = a.task == "train"
    if train and (a.variant == "A0" or a.mode or a.adapter):
        p.error("use --resume or train variant")
    if a.mode:
        cfg["mode"] = a.mode
    if a.model:
        cfg["model"] = a.model
    if a.seed is not None:
        cfg["seed"] = a.seed
    if a.tau is not None:
        cfg["tau"] = a.tau
    if not 0 < cfg["think"] < cfg["tokens"] or not 1 <= cfg["group"] <= 900:
        p.error("invalid generation budget or overlapping seed ranges")
    if not 0 <= cfg["tau"] <= 1 or not 0 <= cfg["weight"] <= 0.2:
        p.error("invalid threshold or semantic weight")
    if train and cfg["group"] < 2:
        p.error("GRPO requires at least two samples")
    rank, world = int(os.getenv("RANK", 0)), int(os.getenv("WORLD_SIZE", 1))
    torch.cuda.set_device(int(os.getenv("LOCAL_RANK", 0)))
    if world > 1:
        dist.init_process_group("nccl")
    torch.manual_seed(cfg["seed"])
    data = list(
        samples(a.root, "train" if train else a.split, a.limit, include_gold=train)
    )
    if not data:
        raise ValueError("empty dataset")
    if train:
        if cfg.get("skip_review", False) != load(a.annotations / "source.json")["skip"]:
            p.error(
                "B1 requires --skip artifacts, other variants require reviewed artifacts"
            )
        excluded = {x["qid"] for x in data[: a.exclude_first]}
        data = [x for x in training(data, a.annotations) if x["qid"] not in excluded]
        if not data:
            raise ValueError("empty train")
        random.Random(cfg["seed"]).shuffle(data)
    steps = cfg["steps"] if train and cfg["steps"] else (len(data) + world - 1) // world
    out = a.output
    identity = dict(
        cfg=cfg,
        world=world,
        task=a.task,
        variant=a.variant,
        split=a.split,
        model_adapter=str(a.adapter),
        data=digest([sample_id(x) for x in data]),
        count=len(data),
        grammar=snapshot(Path(__file__).with_name("v1.ebnf")),
        adapter_hash=snapshot(a.adapter / "adapter_model.safetensors")
        if a.adapter
        else None,
        annotations=load(a.annotations / "manifest.json")["checksum"]
        if train
        else None,
    )
    if rank == 0:
        out.mkdir(parents=True, exist_ok=a.resume)
        if a.resume:
            if load(out / "run.json") != identity:
                raise ValueError("resume mismatch")
        else:
            (out / "run.json").write_text(json.dumps(identity))
    if world > 1:
        dist.barrier()
    api = Client(out / f"cache{rank}.jsonl")
    tok = AutoTokenizer.from_pretrained(cfg["model"])
    model = AutoModelForCausalLM.from_pretrained(
        cfg["model"], dtype=torch.bfloat16, device_map={"": torch.cuda.current_device()}
    )
    g = Grammar(tok, model.config.vocab_size)
    start = 0
    if train:
        if a.resume and (out / "latest").exists():
            start = int((out / "latest").read_text())
            a.adapter = out / f"step{start}"
        if a.adapter:
            model = PeftModel.from_pretrained(model, a.adapter, is_trainable=True)
        else:
            model = get_peft_model(
                model,
                LoraConfig(
                    r=8,
                    lora_alpha=16,
                    target_modules=["q_proj", "v_proj"],
                    task_type="CAUSAL_LM",
                ),
            )
        opt = torch.optim.AdamW(
            [v for v in model.parameters() if v.requires_grad], lr=cfg["lr"]
        )
        if start:
            opt.load_state_dict(
                torch.load(a.adapter / "opt.pt", map_location="cpu", weights_only=True)
            )
    elif a.adapter:
        model = PeftModel.from_pretrained(model, a.adapter)
    model.eval()
    if train:
        policy = (
            torch.nn.parallel.DistributedDataParallel(
                model, device_ids=[torch.cuda.current_device()], broadcast_buffers=False
            )
            if world > 1
            else model
        )
    for step in range(start, steps):
        idx = step * world + rank
        if not train and idx >= len(data):
            break
        x = data[idx % len(data)]
        record = out / f"batch{idx}.json"
        before = time.monotonic()
        # Preserve formal samples across service failures and checkpoint replay.
        pending = record.with_suffix(".pending")
        if record.exists() or pending.exists():
            batch = load(record if record.exists() else pending)
            if (
                batch["sample_id"] != sample_id(x)
                or len(batch["group"]) != cfg["group"]
            ):
                raise ValueError("incomplete or mismatched stored group")
            if (batch["qid"], batch["db_id"], batch["snapshot"]) != (
                x["qid"],
                x["db_id"],
                snapshot(x["path"]),
            ):
                raise ValueError("stored group does not match dataset")
            if not train:
                continue
        else:
            batch = rollout(model, tok, g, x, cfg, api, cfg["seed"] + idx * 1000)
            batch["sample_id"] = sample_id(x)
            if train:
                partial = record.with_suffix(".partial")
                partial.write_text(json.dumps(batch))
                partial.replace(pending)
        if train:
            if not record.exists():
                reward(
                    x, batch["group"], batch["tables"], api, schema(x["path"])[0], cfg
                )
            update(model, g, batch, opt, policy)
        else:
            for r in batch["group"]:
                replay(g, batch, r)
        batch.update(
            step=step,
            api=dict(api.stats),
            elapsed=time.monotonic() - before,
            peak=torch.cuda.max_memory_allocated(),
        )
        tmp = record.with_suffix(".partial")
        tmp.write_text(json.dumps(batch))
        tmp.replace(record)
        print(
            idx,
            x["qid"],
            batch.get("grad"),
            [
                (r["stop"], r.get("status"), r.get("adv"), r.get("replay_mae"))
                for r in batch["group"]
            ],
            api.stats,
            batch["peak"],
            flush=True,
        )
        if train and ((step + 1) % cfg["save"] == 0 or step + 1 == steps):
            if rank == 0:
                dest = out / f"step{step + 1}"
                model.save_pretrained(dest)
                torch.save(opt.state_dict(), dest / "opt.pt")
                tmp = out / "latest.tmp"
                tmp.write_text(str(step + 1))
                tmp.replace(out / "latest")
            if world > 1:
                dist.barrier()
    if world > 1:
        dist.destroy_process_group()


if __name__ == "__main__":
    main()
