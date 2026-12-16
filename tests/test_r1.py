import itertools
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from rlvr.data import execute, link, schema
from rlvr.evaluate import bmk
from rlvr.filtering import check, decode, encode
from rlvr.verifier import advantages, compare, mask, verify


class TestR1(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "toy.sqlite"
        db = sqlite3.connect(self.path)
        db.executescript(
            "create table a(x int); insert into a values(1),(2),(2); create table b(x references a(x)); create table c(x references a(x));"
        )
        db.close()

    def test_readonly(self):
        def status(sql):
            return execute(self.path, sql, ["a"])[0]

        self.assertEqual(status("select count(*) from b"), "scope")
        self.assertEqual(status("with z as (select * from b) select * from z"), "scope")
        for sql in [
            'select "bad" from a',
            "select nope.x from a",
            "select q.z from (select x from a) q",
            "select 1; select 2",
            "delete from a",
        ]:
            self.assertNotEqual(status(sql), "ok")
        self.assertEqual(status("select q.x from (select x from a) q;"), "ok")
        self.assertEqual(
            execute(self.path, "select * from a", ["a"], 2)[1], [(1,), (2,)]
        )
        self.assertEqual(
            execute(self.path, "select count(*) from a x,a y,a z", ["a"], seconds=-1)[0]
            in ("timeout", "ok"),
            True,
        )
        self.assertEqual(
            bmk(self.path, "select distinct x from a", "select x from a"), 1
        )

    def test_graph(self):
        _, g = schema(self.path)
        self.assertEqual(g["b"]["c"]["kind"], "shared")
        self.assertTrue({"b", "c"} <= link(g, dict(a=0.1, b=0.8, c=0.8), 0.5))

    def test_plan(self):
        for v in itertools.product([True, False], repeat=2):
            x = dict(qid=1, db_id="d")
            check(dict(**x, verdicts=v, keep=any(v)), x)
        self.assertEqual(mask("select x from a"), ["entity", "select"])
        flags = mask(
            "select count(*) from a join b on a.x=b.x where a.x>0 group by a.x order by 1"
        )
        self.assertEqual(
            flags,
            ["entity", "select", "join", "field", "predicate", "agg", "group", "rank"],
        )
        x = dict(path=self.path, rows=[(1,)], mask=["entity", "select"])
        for text, complete, level, e in [
            ("select 1", False, 0, -0.5),
            ("select nope from a", True, 1, -0.5),
            ("select 1", True, 2, 1),
            ("select 1 where false", True, 2, 0),
        ]:
            got = verify(x, dict(sql=text, complete=complete), ["a"])
            self.assertEqual((got["level"], got["e"]), (level, e))

    def test_values(self):
        rows = [(1, None, b"x", 1.25, "1"), (2,), (2,)]
        self.assertEqual(rows, decode(encode(rows)))
        self.assertTrue(compare(rows, rows[::-1], False))
        self.assertFalse(compare(rows, rows[::-1], True))
        self.assertFalse(compare([(1,), (1,), (2,)], [(1,), (2,), (2,)], False))
        self.assertFalse(compare([(1.0,)], [(1.00000001,)], False))

    def test_advantages(self):
        group = [dict(e=-0.5, s=s) for s in [None, -0.2, -0.6]]
        advantages(group, 0.2)
        for r, v in zip(group, [0, 0.04, -0.04]):
            self.assertAlmostEqual(r["adv"], v)
        group = [dict(e=e, s=s) for e, s in [(1, -1), (0, 1), (-0.5, None)]]
        advantages(group, 0.2)
        self.assertGreater(group[0]["adv"], group[1]["adv"])
        self.assertAlmostEqual(sum(r["adv"] for r in group), 0)

    @unittest.skipUnless(
        os.getenv("TOKENIZER"), "set TOKENIZER to a local Qwen3 directory"
    )
    def test_masks(self):
        from transformers import AutoTokenizer

        from rlvr.grammar import Grammar

        tok = AutoTokenizer.from_pretrained(os.environ["TOKENIZER"])
        g = Grammar(tok, 151936)

        def accept(sql):
            m, _ = g.start(["a"], "toy")
            for i in tok.encode(sql, add_special_tokens=False) + [g.stop]:
                valid, _ = g.mask(m)
                if not valid[i]:
                    return False
                self.assertTrue(m.accept_token(i))
            return m.is_terminated()

        for query in [
            "select b.x from a b",
            "with z as (select x from a) select * from z",
            "select s.x from (select x from a) s where (x=2)AND x='x'",
        ]:
            self.assertTrue(accept(query))
        self.assertFalse(accept("select * from b"))
