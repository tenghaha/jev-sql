import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path

import torch
import xgrammar as xg

HERE = Path(__file__).parent


def ci(word):
    return " ".join(
        "[" + c.lower() + c.upper() + "]"
        if c.isascii() and c.isalpha()
        else json.dumps(c)
        for c in word
    )


def build(tables):
    src = (HERE / "v1.ebnf").read_text(encoding="utf8")
    kw = sorted(set(re.findall(r"\b[A-Z]{2,}\b", src)))
    src += "\n" + "\n".join(k + " ::= " + ci(k) for k in kw)
    if tables is None:
        return src + "\ntable ::= ident\n"
    if tables:
        # Under WITH, physical tables and CTE references share a syntactic slot.
        # Defer that branch to SQLite. No CTE names extracted from gold.
        lines = src.splitlines()
        rules = [
            line for line in lines if line and line.split()[0] not in ("root", "stmt")
        ]
        local = {line.split()[0] for line in rules if line.split()[0].islower()}

        def rename(m):
            w = m.group()
            return "ct" + w if w in local else ("ctident" if w == "table" else w)

        src = src.replace(
            "WITH ws cte (comma cte)* ws query",
            "WITH ws ctcte (comma ctcte)* ws ctquery",
        )
        src += "\n" + "\n".join(
            re.sub(r"\b[a-z]+\b", rename, line)
            for line in rules
            if line.split()[0].islower()
        )
    names = " | ".join(ci(t) for t in sorted(tables)) or '"__none__"'
    return (
        src
        + "\nphysical ::= "
        + names
        + r"""
table ::= physical | "\"" physical "\"" | "\x60" physical "\x60" | "[" physical "]"
"""
    )


class Grammar:
    def __init__(self, tok, width):
        self.stop = tok.eos_token_id
        self.width = width
        self.fingerprint = hashlib.sha256(
            tok.backend_tokenizer.to_str().encode()
        ).hexdigest()
        info = xg.TokenizerInfo.from_huggingface(
            tok, vocab_size=width, stop_token_ids=[self.stop]
        )
        self.compiler = xg.GrammarCompiler(info, max_threads=2, cache_enabled=False)

    @lru_cache(16)
    def compile(self, tables, snapshot):
        src = build(tables)
        return self.compiler.compile_grammar(src), hashlib.sha256(
            src.encode()
        ).hexdigest()

    def start(self, tables, snapshot):
        compiled, key = self.compile(tuple(sorted(tables)), snapshot)
        return xg.GrammarMatcher(compiled), [
            self.fingerprint,
            self.width,
            self.stop,
            snapshot,
            key,
        ]

    def mask(self, m):
        bits = xg.allocate_token_bitmask(1, self.width)
        m.fill_next_token_bitmask(bits)
        key = hashlib.blake2b(bits.numpy().tobytes(), digest_size=12).hexdigest()
        valid = (
            ((bits.view(-1, 1) >> torch.arange(32, dtype=torch.int32)) & 1)
            .flatten()[: self.width]
            .bool()
        )
        return valid, key
