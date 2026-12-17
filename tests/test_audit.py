import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import torch
from requests.exceptions import ReadTimeout

from rlvr.api import Client
from rlvr.data import append, execute, lines, sample_id, samples
from rlvr.filtering import prepare, training
from rlvr.rollout import draw
from rlvr.training import logps, replay
from rlvr.verifier import verify


class Audit(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        path = self.root / "db.sqlite"
        with sqlite3.connect(path) as db:
            db.execute("create table a(id integer)")
        db.close()
        self.x = dict(qid=0, db_id="db", question="test", evidence="", path=path)

    def test_gold_free(self):
        base = self.root / "MINIDEV"
        base.mkdir()
        append(base / "mini_dev_sqlite.jsonl", dict(question="test", db_id="db"))
        x = next(samples(self.root, "mini", 1, include_gold=False))
        self.assertNotIn("gold", x)
        self.assertEqual(x["qid"], 0)

    def test_snapshot(self):
        original = sample_id(self.x)
        self.assertNotEqual(original, sample_id(dict(self.x, evidence="different")))
        with sqlite3.connect(self.x["path"]) as db:
            db.execute("create table b(id integer)")
        db.close()
        self.assertNotEqual(original, sample_id(self.x))

    def test_storage_failure_stops(self):
        args = SimpleNamespace(output=self.root, skip=False, max_calls=2, reuse=None)
        with patch.object(Client, "review", side_effect=OSError("cache write")):
            with self.assertRaises(OSError):
                prepare(args, [dict(self.x, gold="select 1")])
        self.assertFalse((self.root / "manifest.json").exists())
        self.assertFalse((self.root / "train_annotations.jsonl").exists())

    @patch("rlvr.api.time.sleep")
    def test_bad_reviews(self, sleep):
        env = dict(
            OPENAI_API_KEY="test",
            OPENAI_API_BASE="https://example.invalid",
            OPENAI_API_MODEL="test",
        )
        client = Client(self.root / "cache")
        with patch.dict(os.environ, env), patch("rlvr.api.requests.post") as post:
            post.return_value.status_code = 200
            for reason, content, detail in [
                ("length", '{"correct":true,"reason":"x"}', "finish_reason=length"),
                ("stop", "bad", "invalid verdict JSON"),
                ("stop", '{"correct":1,"reason":"x"}', "expected boolean correct"),
            ]:
                post.return_value.json.return_value = {
                    "choices": [
                        dict(finish_reason=reason, message=dict(content=content))
                    ]
                }
                with self.assertRaisesRegex(RuntimeError, "reviewer=1 qid=0.*" + detail):
                    client.review(1, dict(self.x, gold="select 1"), {})
            post.return_value.status_code = 429
            with self.assertRaisesRegex(RuntimeError, "reviewer=2 qid=0.*HTTP 429"):
                client.review(2, dict(self.x, gold="select 1"), {})
            post.side_effect = ReadTimeout("private message")
            with self.assertRaisesRegex(RuntimeError, "ReadTimeout") as raised:
                client.review(1, dict(self.x, gold="select 1"), {})
            self.assertNotIn("private message", str(raised.exception))
            self.assertEqual(post.call_count, 15)
            self.assertEqual(sleep.call_count, 10)
        self.assertFalse(client.cache)

    @patch("rlvr.api.time.sleep")
    @patch("rlvr.api.requests.post")
    def test_skip_bad_gold_and_failed_review_then_resume(self, post, sleep):
        args = SimpleNamespace(output=self.root, skip=False, max_calls=6, reuse=None)
        data = [
            dict(self.x, qid=i, gold=sql, question=str(i))
            for i, sql in enumerate(
                [None, "select", "select missing from a", "select * from a",
                 "select 1", "select 2"]
            )
        ]

        def reply(content):
            response = Mock(status_code=200)
            response.json.return_value = {
                "choices": [dict(finish_reason="stop", message=dict(content=content))]
            }
            return response

        good = reply('{"correct":true,"reason":"ok"}')
        bad = reply("private response")
        post.side_effect = [good, bad, bad, bad, good, good]
        env = dict(OPENAI_API_KEY="test", OPENAI_API_BASE="test", OPENAI_API_MODEL="test")
        with patch.dict(os.environ, env):
            prepare(args, data)
            args.max_calls = 0
            prepare(args, data)
        self.assertEqual(sleep.call_args_list, [call(1), call(2)])
        self.assertEqual(post.call_count, 6)
        records = list(lines(self.root / "train_annotations.jsonl"))
        self.assertEqual(
            [r["status"] for r in records],
            ["parse", "parse", "compile", "gold_empty", "review_failed", "ok"],
        )
        self.assertIn("reviewer=2", records[4]["error"])
        self.assertNotIn("private", records[4]["error"])
        self.assertEqual([r["qid"] for r in lines(self.root / "reviews.jsonl")], [5])
        self.assertEqual([x["qid"] for x in training(data, self.root)], [5])

    @patch("rlvr.api.time.sleep")
    @patch("rlvr.api.requests.post")
    def test_json_retry_cache_and_fatal_auth(self, post, sleep):
        ok = Mock(status_code=200)
        verdict = dict(content='{"correct":true,"reason":"ok"}')
        ok.json.return_value = {"choices": [dict(finish_reason="stop", message=verdict)]}
        post.side_effect = [Mock(status_code=200, json=Mock(return_value={})), ok,
                            Mock(status_code=401)]
        env = dict(OPENAI_API_KEY="test", OPENAI_API_BASE="test", OPENAI_API_MODEL="test")
        x = dict(self.x, gold="select 1")
        cache = self.root / "review-cache.jsonl"
        with patch.dict(os.environ, env):
            self.assertTrue(Client(cache).review(1, x, {})["correct"])
            self.assertTrue(Client(cache, max_calls=0).review(1, x, {})["correct"])
            with self.assertRaisesRegex(RuntimeError, "HTTP 401"):
                prepare(SimpleNamespace(output=self.root, skip=False, max_calls=3, reuse=None), [x])
        self.assertFalse((self.root / "train_annotations.jsonl").exists())
        self.assertEqual(post.call_args_list[1].kwargs["json"]["response_format"],
                         {"type": "json_object"})
        sleep.assert_called_once_with(1)

    @patch("rlvr.api.time.sleep")
    @patch("rlvr.api.requests.post")
    def test_review_budget(self, post, sleep):
        client = Client(self.root / "cache", max_calls=2)
        ok = Mock(status_code=200)
        verdict = dict(content='{"correct":false,"reason":"x"}')
        ok.json.return_value = {
            "choices": [dict(finish_reason="stop", message=verdict)]
        }
        post.side_effect = [Mock(status_code=503), ok]
        x = dict(self.x, gold="select 1")
        env = dict(
            OPENAI_API_KEY="test",
            OPENAI_API_BASE="test",
            OPENAI_API_MODEL="test",
            FILTER_MAX_TOKENS="2048",
        )
        with patch.dict(os.environ, env):
            self.assertFalse(client.review(1, x, {})["correct"])
            os.environ["FILTER_MAX_TOKENS"] = "8192"
            self.assertFalse(client.review(1, x, {})["correct"])
            with self.assertRaisesRegex(RuntimeError, "call budget"):
                client.review(2, x, {})
        self.assertEqual(post.call_count, 2)
        self.assertEqual(client.stats["hits"], 1)
        sleep.assert_called_once_with(1)

    def test_partial_select(self):
        for sql in ["select", "select from a", "select 1 union select"]:
            result = verify(
                dict(self.x, rows=[(1,)], mask=[]), dict(complete=True, sql=sql), ["a"]
            )
            self.assertEqual(result["level"], 0)

    def test_timeout(self):
        sql = "with recursive z(i) as (select 0 union all select i+1 from z) select sum(i) from z"
        self.assertEqual(execute(self.x["path"], sql, [], seconds=0.01)[0], "timeout")

    def test_early_eos(self):
        model = Mock(device="cpu")
        model.return_value = SimpleNamespace(
            logits=torch.tensor([[[-torch.inf, 0.0]]]), past_key_values=None
        )
        tok = Mock()
        tok.convert_tokens_to_ids.return_value = 2
        tok.decode.return_value = ""
        r = draw(
            model,
            tok,
            SimpleNamespace(stop=1),
            [0],
            [],
            None,
            23,
            dict(mode="free", think=2, tokens=4),
        )
        self.assertEqual(r["stop"], "reasoning_eos")
        self.assertFalse(r["complete"])
        self.assertEqual(r["actions"], [1])
        self.assertIsNone(replay(None, {}, r))
        r["ids"][1] = 0
        with self.assertRaises(ValueError):
            replay(None, {}, r)

    def test_logps(self):
        class Policy(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.scores = torch.nn.Parameter(torch.zeros(4, 3))

            def forward(self, ids, *, logits_to_keep, use_cache):
                return SimpleNamespace(logits=self.scores[logits_to_keep][None])

        model = Policy()
        r = dict(ids=[2, 1, 0, 1, 2], actions=[1, 3, 4])
        lp = logps(model, r, torch.tensor([[True, True, False], [False, False, True]]))
        torch.testing.assert_close(lp.exp(), torch.tensor([1 / 3, 1 / 2, 1.0]))
        (-lp.sum()).backward()
        self.assertEqual(model.scores.grad[1].abs().sum(), 0)
        self.assertEqual(model.scores.grad[2, 2], 0)
        self.assertGreater(model.scores.grad[2, 1].abs(), 0)
