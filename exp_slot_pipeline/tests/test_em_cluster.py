import json
import unittest
from unittest.mock import patch

import sqlglot

from slotpipe.candidate_features import (
    extract_decisions,
    feedback_groups,
    project_responsibility,
)
from slotpipe.em_cluster_loop import _init_cfg, generate_candidates, run_question
from slotpipe.result_cluster import (
    calculate_responsibilities,
    cluster_candidates,
    escalation_reasons,
    result_fingerprint,
    stopping_ready,
)


class ResultFingerprintTest(unittest.TestCase):
    def test_fingerprint_is_order_independent_and_duplicate_sensitive(self):
        left, count = result_fingerprint([(1, "a"), (2, "b"), (1, "a")], 2)
        right, _ = result_fingerprint([(1, "a"), (1, "a"), (2, "b")], 2)
        fewer, _ = result_fingerprint([(1, "a"), (2, "b")], 2)
        self.assertEqual(count, 3)
        self.assertEqual(left, right)
        self.assertNotEqual(left, fewer)

    def test_fingerprint_preserves_types_and_column_count(self):
        integer, _ = result_fingerprint([(1,)], 1)
        real_integer, _ = result_fingerprint([(1.0,)], 1)
        text, _ = result_fingerprint([("1",)], 1)
        two_columns, _ = result_fingerprint([(1, None)], 2)
        self.assertEqual(integer, real_integer)
        self.assertNotEqual(integer, text)
        self.assertNotEqual(integer, two_columns)


class ResponsibilityTest(unittest.TestCase):
    def candidates(self):
        return [
            {
                "id": "i1",
                "cluster_id": "c1",
                "jev": {"global_fit": 0.9, "requirements": {"r1": 0.9}},
            },
            {
                "id": "i2",
                "cluster_id": "c1",
                "jev": {"global_fit": 0.8, "requirements": {"r1": 0.8}},
            },
            {
                "id": "i3",
                "cluster_id": "c2",
                "jev": {"global_fit": 0.6, "requirements": {"r1": 0.5}},
            },
        ]

    def clusters(self):
        return [
            {
                "id": "c1", "fingerprint": "a", "member_ids": ["i1", "i2"],
                "size": 2, "alignment": 0.9,
            },
            {
                "id": "c2", "fingerprint": "b", "member_ids": ["i3"],
                "size": 1, "alignment": 0.4,
            },
        ]

    def test_class_and_candidate_responsibilities_are_normalized(self):
        candidates = self.candidates()
        result = calculate_responsibilities(
            candidates,
            self.clusters(),
            [{"id": "r1"}],
        )
        self.assertAlmostEqual(
            sum(cluster["responsibility"] for cluster in result["clusters"]), 1.0
        )
        self.assertAlmostEqual(
            sum(candidate["responsibility"] for candidate in candidates), 1.0
        )
        self.assertGreater(
            result["clusters"][0]["responsibility"],
            result["clusters"][1]["responsibility"],
        )

    def test_empty_and_error_candidates_do_not_form_normal_clusters(self):
        candidates = [
            {"id": "i1", "execution": {"status": "empty_result", "fingerprint": "e"}},
            {"id": "i2", "execution": {"status": "runtime_error", "fingerprint": None}},
            {"id": "i3", "execution": {"status": "normal_result", "fingerprint": "n",
                                       "row_count": 1, "column_count": 1,
                                       "columns": ["x"], "preview": [[1]]}},
        ]
        clusters = cluster_candidates(candidates)
        self.assertEqual(len(clusters), 1)
        self.assertEqual(clusters[0]["member_ids"], ["i3"])
        self.assertIsNone(candidates[0]["cluster_id"])

    def test_single_low_quality_class_cannot_stop(self):
        candidate = {"jev": {"global_fit": 0.95}}
        posterior = {
            "clusters": [{
                "fingerprint": "x", "responsibility": 1.0, "alignment": 0.2,
            }],
            "entropy": 0.0,
            "requirement_expectation": {"r1": 0.95},
        }
        cfg = {
            "top_responsibility": 0.65, "entropy": 0.65,
            "result_alignment": 0.8, "sql_global_fit": 0.8,
            "requirement_expectation": 0.7,
        }
        self.assertFalse(stopping_ready(posterior, candidate, "x", cfg))

    def test_escalation_is_capped_by_caller_but_reports_uncertainty(self):
        posterior = {
            "clusters": [{
                "responsibility": 1.0, "alignment": 0.5,
            }],
            "entropy": 0.0,
            "requirement_expectation": {"r1": 0.9},
        }
        cfg = {
            "top_responsibility": 0.65, "entropy": 0.65,
            "result_alignment": 0.75, "requirement_expectation": 0.6,
        }
        self.assertEqual(escalation_reasons(posterior, cfg), ["low_result_alignment"])


class CandidateFeatureTest(unittest.TestCase):
    def test_extract_and_project_decisions(self):
        index = {
            "people": {
                "id": {"name": "id"},
                "name": {"name": "name"},
            }
        }
        tree = sqlglot.parse_one(
            "SELECT name, COUNT(*) FROM people WHERE id > 1 GROUP BY name LIMIT 2",
            read="sqlite",
        )
        features = extract_decisions(tree, index, ["people"])
        self.assertIn("table:people", features["decisions"])
        self.assertTrue(any(item.startswith("aggregate:") for item in features["decisions"]))
        candidates = [{
            "cluster_id": "c1",
            "responsibility": 1.0,
            "features": features,
        }]
        projection = project_responsibility(
            candidates,
            [{"id": "c1", "absolute_quality": 0.8}],
        )
        self.assertAlmostEqual(projection["tables"]["people"], 0.8)
        groups = feedback_groups(projection["decisions"], preserve=0.7, avoid=0.2)
        self.assertTrue(groups["preserve"])


class ClusterLoopTest(unittest.TestCase):
    def test_init_cfg_forces_bidirectional_wide_recall(self):
        cfg = {
            "relevance": {
                "bidirectional": False,
                "table_threshold": 0.5,
                "column_threshold": 0.5,
            },
            "em": {
                "init": {
                    "table_threshold": 0.3,
                    "column_threshold": 0.3,
                },
            },
        }
        relevance = _init_cfg(cfg)["relevance"]
        self.assertTrue(relevance["bidirectional"])
        self.assertEqual(relevance["table_threshold"], 0.3)
        self.assertEqual(relevance["column_threshold"], 0.3)
        self.assertFalse(relevance["include_slot_ast"])

    def test_scalar_subquery_warning_is_left_to_sqlite(self):
        def fake_llm(prompt, cfg):
            return (
                '{"candidates":[{"sql":"SELECT '
                "(SELECT COUNT(*) FROM people WHERE name = 'Ada') AS total\"}]}",
                None,
            )

        result = generate_candidates(
            {"tables": [], "edges": []},
            {"people": {"name": {"name": "name"}}},
            [],
            "Count Ada.",
            "",
            None,
            1,
            {},
            ["people"],
            llm=fake_llm,
        )
        self.assertTrue(result["candidates"][0]["valid"])
        self.assertTrue(result["candidates"][0]["warnings"])

    def test_adaptive_four_to_eight_and_separated_jev_views(self):
        prompts = []
        states = []

        def fake_relevance(state, summary, schema, cfg, record, call=None, trace=None):
            record["tables"] = ["people"]
            record["columns"] = [["people", "id"], ["people", "name"]]
            record["scores"]["column"] = [
                {"table": "people", "name": "id", "score": 0.9},
                {"table": "people", "name": "name", "score": 0.9},
            ]

        def fake_llm(prompt, cfg):
            prompts.append(prompt)
            if "Decompose it into the atomic requirements" in prompt:
                return (
                    '{"requirements":[{"id":"r1","text":"Return names.",'
                    '"kind":"measure"}]}',
                    None,
                )
            marker = "generate exactly "
            count = int(prompt.split(marker, 1)[1].split(" ", 1)[0])
            candidates = [{"sql": "SELECT name FROM people"} for _ in range(count)]
            return json.dumps({"candidates": candidates}), None

        def fake_jev(state, questions, cfg):
            states.append(state)
            score = 0.5 if "result_classes" in state else 0.9
            return {
                "answers": {key: {"noul": score} for key in questions},
                "usage": None,
            }

        def fake_executor(path, sql, seconds, preview_rows):
            return {
                "status": "normal_result",
                "ok": True,
                "executed": True,
                "row_count": 1,
                "column_count": 1,
                "columns": ["name"],
                "preview": [["Ada"]],
                "fingerprint": "same-result",
                "error": None,
            }

        cfg = {
            "databases_dir": ".",
            "relevance": {},
            "em": {
                "init": {"table_threshold": 0.3, "column_threshold": 0.3},
                "max_requirements": 2,
                "max_bridges": 0,
                "sample_chars": 80,
            },
            "em_cluster": {
                "max_iterations": 3,
                "initial_candidates": 4,
                "max_candidates": 8,
                "execution_seconds": 1,
                "result_preview_rows": 5,
                "responsibility_temperature": 0.7,
                "epsilon": 0.01,
                "escalate": {
                    "top_responsibility": 0.65,
                    "entropy": 0.65,
                    "result_alignment": 0.75,
                    "requirement_expectation": 0.6,
                },
                "feedback": {"preserve": 0.7, "avoid": 0.2},
                "schema_update": {
                    "add_column": 0.2, "drop_column": 0.05, "drop_table": 0.1,
                },
                "stop": {
                    "consecutive_rounds": 2,
                    "top_responsibility": 0.65,
                    "entropy": 0.65,
                    "result_alignment": 0.8,
                    "sql_global_fit": 0.8,
                    "requirement_expectation": 0.7,
                },
            },
        }
        summary = {
            "tables": [{"name": "people", "summary": "People.", "rows": 1}],
            "graph": {"edges": []},
        }
        schema = {
            "tables": [{
                "name": "people",
                "columns": [
                    {"name": "id", "type": "INTEGER", "sample": 1},
                    {"name": "name", "type": "TEXT", "sample": "Ada"},
                ],
            }]
        }
        record = {"calls": [], "iterations": []}
        with patch("slotpipe.em_cluster_loop.relevance_predict", fake_relevance):
            run_question(
                {
                    "question": "List names.",
                    "evidence": "",
                    "db_id": "demo",
                    "SQL": "GOLD_SENTINEL",
                },
                summary,
                schema,
                cfg,
                record,
                jev=fake_jev,
                llm=fake_llm,
                executor=fake_executor,
            )

        self.assertEqual(
            [row["candidate_count"] for row in record["iterations"]],
            [4, 8, 8],
        )
        self.assertTrue(all(row["candidate_count"] <= 8 for row in record["iterations"]))
        self.assertTrue(all(row["set_changes"]["dropped"] == []
                            for row in record["iterations"]))
        result_states = [state for state in states if "result_classes" in state]
        sql_states = [state for state in states if "candidates" in state]
        self.assertTrue(result_states)
        self.assertTrue(sql_states)
        self.assertNotIn("SELECT", json.dumps(result_states))
        self.assertNotIn("preview", json.dumps(sql_states))
        self.assertNotIn("Ada", json.dumps(sql_states))
        self.assertNotIn("GOLD_SENTINEL", json.dumps(prompts))
        self.assertNotIn("GOLD_SENTINEL", json.dumps(states))


if __name__ == "__main__":
    unittest.main()
