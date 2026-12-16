import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock

import networkx as nx

from rlvr.data import append, lines
from rlvr.filtering import prepare, training
from rlvr.rollout import rollout
from rlvr.verifier import reward


class Pipeline(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "toy.sqlite"
        db = sqlite3.connect(self.path)
        db.execute("create table a(x int)")
        db.close()
        self.x = dict(db_id="toy", question="q", evidence="", path=self.path, qid=0)

    def test_prepare(self):
        a = SimpleNamespace(
            output=self.root, reuse=self.root / "old.jsonl", max_calls=0, skip=False
        )
        data = []
        for i, sql in enumerate(
            ["select * from a", "select count(*) from a", "select null"]
        ):
            data.append(dict(self.x, qid=i, gold=sql))
            append(a.reuse, dict(qid=i, db_id="toy", keep=True, verdicts=[True, False]))
        prepare(a, data)
        prepare(a, data)
        self.assertEqual(
            list(lines(self.root / "train_annotations.jsonl"))[0]["status"],
            "gold_empty",
        )
        items = list(training(data, self.root))
        self.assertEqual([x["rows"] for x in items], [[(0,)], [(None,)]])
        self.assertNotIn("gold", items[0])
        (self.root / "1.jsonl").write_text("[]\n")
        with self.assertRaises(ValueError):
            list(training(data, self.root))

    def test_skip_and_abstain(self):
        api = mock.Mock()
        api.score.return_value = {"entity": 0.5, "select": 0.5}
        x = dict(self.x, mask=["entity", "select"], rows=[(1,)])
        group = [
            dict(complete=False, sql="select"),
            dict(complete=True, sql="select bad from a"),
        ]
        reward(x, group, ["a"], api, {}, dict(weight=0.2))
        api.score.assert_not_called()
        group.append(dict(complete=True, sql="select 1"))
        reward(x, group, ["a"], api, {}, dict(weight=0.2))
        self.assertEqual([r["s"] for r in group], [None, 0, 0])
        self.assertEqual(api.score.call_count, 2)

    def test_independent_group(self):
        ddl = {str(i): "ddl" for i in range(9)}
        graph = nx.Graph()
        graph.add_nodes_from(ddl)
        cfg = dict(group=2, tau=0.5, low=0.1, prompt=100, mode="elastic")

        def fail(model, tok, g, prompt, tables, snap, seed, cfg):
            return dict(alpha=[], complete=False, stop="dead", seed=seed)

        with (
            mock.patch("rlvr.rollout.schema", return_value=(ddl, graph)),
            mock.patch(
                "rlvr.rollout.scores", return_value={t: float(t == "0") for t in ddl}
            ),
            mock.patch("rlvr.rollout.context", return_value=[]),
            mock.patch("rlvr.rollout.draw", side_effect=fail),
        ):
            batch = rollout(None, None, None, self.x, cfg, None, 42)
        self.assertTrue(batch["full"])
        self.assertEqual([len(h["tables"]) for h in batch["history"]], [1, 3, 5])
        self.assertEqual([r["seed"] for r in batch["group"]], [142, 143])
