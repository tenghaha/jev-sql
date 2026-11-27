import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from slotpipe.em_loop import estep
from slotpipe.gt_eval import check_prediction


class ExecutionCheckTest(unittest.TestCase):
    def setUp(self):
        handle = tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False)
        handle.close()
        self.path = Path(handle.name)
        with closing(sqlite3.connect(self.path)) as con:
            con.execute("CREATE TABLE people (id INTEGER, name TEXT)")
            con.execute("INSERT INTO people VALUES (1, 'Ada')")
            con.commit()

    def tearDown(self):
        self.path.unlink(missing_ok=True)

    def check(self, sql):
        return check_prediction(self.path, sql, seconds=1, max_rows=10)

    def test_normal_result(self):
        result = self.check("SELECT name FROM people")
        self.assertEqual(result["status"], "normal_result")
        self.assertTrue(result["ok"])
        self.assertEqual(result["row_count"], 1)

    def test_empty_result(self):
        result = self.check("SELECT name FROM people WHERE id = 2")
        self.assertEqual(result["status"], "empty_result")
        self.assertTrue(result["executed"])
        self.assertFalse(result["ok"])

    def test_semantic_error(self):
        result = self.check("SELECT missing FROM people")
        self.assertEqual(result["status"], "semantic_error")
        self.assertFalse(result["executed"])

    def test_syntax_error(self):
        result = self.check("SELECT FROM people")
        self.assertEqual(result["status"], "syntax_error")
        self.assertFalse(result["executed"])

    def test_estep_scores_the_execution_check(self):
        captured = {}

        def fake_jev(state, questions, cfg):
            captured.update(state=state, questions=questions)
            return {
                "answers": {key: {"noul": 0.9} for key in questions},
                "usage": None,
            }

        check = self.check("SELECT name FROM people")
        result = estep(
            "List the names.",
            "",
            [],
            {},
            [{"id": "r1", "text": "Return each name.", "kind": "measure"}],
            "SELECT name FROM people",
            {},
            {"em": {"sample_chars": 80}},
            execution_check=check,
            jev=fake_jev,
        )
        self.assertEqual(captured["state"]["execution_check"]["status"], "normal_result")
        self.assertIn("x", captured["questions"])
        self.assertEqual(result["execution_score"], 0.9)
        self.assertEqual(result["calls"][0]["stage"], "estep")


if __name__ == "__main__":
    unittest.main()
