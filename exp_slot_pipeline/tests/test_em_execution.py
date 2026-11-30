import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from slotpipe.em_loop import estep, expand_requirements, run_question
from slotpipe.gt_eval import check_prediction, evaluate_many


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

    def test_many_predictions_reuse_one_gold_evaluation(self):
        results = evaluate_many(
            self.path,
            "SELECT name FROM people",
            ["SELECT name FROM people", "SELECT id FROM people"],
            seconds=1,
        )
        self.assertEqual([item["ex"] for item in results], [1, 0])
        self.assertEqual(results[0]["column"]["f1"], 1.0)
        self.assertEqual(results[1]["column"]["f1"], 0.0)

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

    def test_requirement_expansion_only_adds(self):
        prompts = []

        def fake_llm(prompt, cfg):
            prompts.append(prompt)
            return (
                '{"requirements": ['
                '{"id": "r2", "text": "Order the names alphabetically.", "kind": "sort"}'
                ']}',
                None,
            )

        current = [{"id": "r1", "text": "Return each name.", "kind": "measure"}]
        result = expand_requirements(
            "List all names in alphabetical order.",
            "",
            current,
            {
                "global_fit": 0.8,
                "execution_check": {"status": "normal_result", "row_count": 1},
                "execution_score": 0.9,
            },
            {"em": {"requirement_expansion": {"max_requirements": 3}}},
            llm=fake_llm,
        )
        self.assertEqual(result["requirements"][0], current[0])
        self.assertEqual(len(result["requirements"]), 2)
        self.assertEqual(result["added"][0]["id"], "r2")
        self.assertNotIn("SELECT", prompts[0])

    def test_full_coverage_triggers_sql_hidden_expansion(self):
        prompts = []

        def fake_relevance(state, summary, schema, cfg, record, call=None, trace=None):
            record["tables"] = ["people"]
            record["columns"] = [["people", "name"]]
            record["scores"]["column"] = [
                {"table": "people", "name": "name", "score": 0.9}
            ]

        def fake_llm(prompt, cfg):
            prompts.append(prompt)
            if "Decompose it into the atomic requirements" in prompt:
                return (
                    '{"requirements": ['
                    '{"id": "r1", "text": "Return each name.", "kind": "measure"}'
                    ']}',
                    None,
                )
            if "Re-evaluate whether the requirement checklist" in prompt:
                return (
                    '{"requirements": ['
                    '{"id": "r1", "text": "Return each name.", "kind": "measure"},'
                    '{"id": "r2", "text": "Order names alphabetically.", "kind": "sort"}'
                    ']}',
                    None,
                )
            return '{"sql": "SELECT name FROM people", "notes": ""}', None

        def fake_jev(state, questions, cfg):
            return {
                "answers": {key: {"noul": 0.95} for key in questions},
                "usage": None,
            }

        def fake_checker(path, sql, seconds, max_rows):
            return {
                "status": "normal_result",
                "ok": True,
                "executed": True,
                "row_count": 1,
                "truncated": False,
                "columns": ["name"],
                "error": None,
            }

        cfg = {
            "databases_dir": str(self.path.parent),
            "em": {
                "max_iterations": 3,
                "init": {"table_threshold": 0.3, "column_threshold": 0.3},
                "column_add": 0.8,
                "column_drop": 0.2,
                "requirement_cover": 0.5,
                "global_fit": 0.9,
                "max_requirements": 1,
                "max_bridges": 0,
                "sample_chars": 80,
                "llm": {"rounds": 1},
                "execution_check": {
                    "enabled": True, "seconds": 1, "max_rows": 10,
                    "score_threshold": 0.5,
                },
                "requirement_expansion": {
                    "enabled": True, "max_requirements": 3,
                },
            },
            "eval": {"exec_seconds": 1},
        }
        summary = {
            "tables": [{"name": "people", "summary": "Names.", "rows": 1}],
            "graph": {"edges": []},
        }
        schema = {
            "tables": [{
                "name": "people",
                "columns": [{"name": "name", "type": "TEXT", "sample": "Ada"}],
            }]
        }
        record = {"calls": [], "iterations": []}
        with patch("slotpipe.em_loop.relevance_predict", fake_relevance):
            run_question(
                {"question": "List names.", "evidence": "", "db_id": "demo"},
                summary,
                schema,
                cfg,
                record,
                jev=fake_jev,
                llm=fake_llm,
                checker=fake_checker,
            )

        self.assertEqual(len(record["iterations"]), 3)
        self.assertEqual(len(record["initial_requirements"]), 1)
        self.assertEqual(len(record["requirements"]), 2)
        self.assertEqual(record["iterations"][1]["requirements_added"][0]["id"], "r2")
        self.assertTrue(record["iterations"][2]["requirement_expansion"]["triggered"])
        self.assertEqual(record["iterations"][2]["requirements_added"], [])
        expansion_prompts = [p for p in prompts if "Re-evaluate whether" in p]
        sql_prompts = [p for p in prompts if "TASK: write one SQLite SELECT" in p]
        self.assertEqual(len(expansion_prompts), 2)
        self.assertNotIn("SELECT name FROM people", expansion_prompts[0])
        self.assertNotIn("SELECT name FROM people", expansion_prompts[1])
        self.assertNotIn("SELECT name FROM people", sql_prompts[1])
        self.assertNotIn("SELECT name FROM people", sql_prompts[2])


if __name__ == "__main__":
    unittest.main()
