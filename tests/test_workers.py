import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest import TestCase, mock

from rlvr.api import Client
from rlvr.data import lines
from rlvr.filtering import prepare, training


def ok():
    response = mock.Mock(status_code=200)
    verdict = dict(content='{"correct":true,"reason":"ok"}')
    response.json.return_value = {"choices": [dict(finish_reason="stop", message=verdict)]}
    return response


@mock.patch.dict(os.environ, OPENAI_API_BASE="test", OPENAI_API_KEY="test",
                 OPENAI_API_MODEL="test")
class Workers(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        db = self.root / "toy.sqlite"
        with sqlite3.connect(db) as conn:
            conn.execute("create table a(id integer)")
        conn.close()
        self.data = [
            dict(db_id="toy", path=db, question=str(i), evidence="", gold="select 1", qid=i)
            for i in range(3)
        ]

    def test_order_and_resume(self):
        second = Event()

        def review(i, x, ddl):
            if x["qid"] == 0:
                self.assertTrue(second.wait(5))
            if x["qid"] == 1 and i == 2:
                second.set()
            return {"correct": True}

        args = SimpleNamespace(output=self.root, skip=False, reuse=None, workers=2, max_calls=0)
        with mock.patch.object(Client, "review", side_effect=review) as request:
            prepare(args, self.data)
            args.workers = 1
            prepare(args, self.data)
            self.assertEqual(request.call_count, 6)
        self.assertEqual([r["qid"] for r in lines(self.root / "reviews.jsonl")], [0, 1, 2])
        self.assertEqual([x["qid"] for x in training(self.data, self.root)], [0, 1, 2])

    @mock.patch("rlvr.api.requests.post")
    def test_shared_budget_and_duplicate(self, post):
        post.return_value = ok()
        api = Client(self.root / "cache", max_calls=1, rpm=30)
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: api.review(1, self.data[0], {}), range(2)))
        self.assertEqual(results[0], results[1])
        with self.assertRaisesRegex(RuntimeError, "budget"):
            api.review(2, self.data[0], {})
        self.assertEqual(post.call_count, 1)
        self.assertEqual(len(list(lines(api.path))), 1)

    @mock.patch("rlvr.api.time")
    @mock.patch("rlvr.api.requests.post")
    def test_pacing_and_retry_after(self, post, clock):
        now = [0]
        clock.monotonic.side_effect = lambda: now[0]
        clock.sleep.side_effect = lambda delay: now.__setitem__(0, now[0] + delay)
        sent = []

        def request(*args, **kwargs):
            sent.append(now[0])
            if len(sent) == 1:
                return mock.Mock(status_code=429, headers={"Retry-After": "12"})
            return ok()

        post.side_effect = request
        api = Client(self.root / "cache", max_calls=3, rpm=30)
        for i in (1, 2):
            api.review(i, self.data[0], {})
        self.assertEqual(sent, [0, 12, 14])
        self.assertEqual(api.stats["429"], 1)

    @mock.patch("rlvr.api.requests.post")
    def test_stop_on_budget_rejection(self, post):
        post.return_value.status_code = 402
        api = Client(self.root / "cache", rpm=30)
        for i in (1, 2):
            with self.assertRaisesRegex(RuntimeError, "HTTP 402"):
                api.review(i, self.data[0], {})
        self.assertEqual(post.call_count, 1)
