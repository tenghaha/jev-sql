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
p.add_argument("--workers", type=int, default=1, help="Concurrent Train samples")
p.add_argument("--rpm", type=int, help="Shared requests/minute (default 30 with multiple workers)")
g = p.add_mutually_exclusive_group()
g.add_argument("--reuse", type=Path)
g.add_argument("--skip", action="store_true")
a = p.parse_args()
if a.workers < 1 or (a.rpm is not None and a.rpm < 1):
    p.error("--workers and --rpm must be positive")
a.output.mkdir(parents=True, exist_ok=True)
with (a.output / ".prepare.lock").open("a") as lock:
    import sys

    if sys.platform.startswith("linux"):
        import fcntl

        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            p.error("another prepare process owns this output directory")
    prepare(a, list(samples(a.root, "train", a.limit)))
