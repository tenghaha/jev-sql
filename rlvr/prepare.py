import argparse
from pathlib import Path

from dotenv import load_dotenv

from .data import samples
from .filtering import prepare

load_dotenv()
p = argparse.ArgumentParser()
p.add_argument("--root", default="BIRD")
p.add_argument("--output", type=Path, required=True)
p.add_argument("--limit", type=int, default=2)
p.add_argument("--max-calls", type=int, default=4)
g = p.add_mutually_exclusive_group()
g.add_argument("--reuse", type=Path)
g.add_argument("--skip", action="store_true")
a = p.parse_args()
a.output.mkdir(parents=True, exist_ok=True)
prepare(a, list(samples(a.root, "train", a.limit)))
