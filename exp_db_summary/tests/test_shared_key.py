"""Run from exp_db_summary with python -m unittest discover -s tests -p test_shared_key.py."""
import unittest

from dbprofile.graph import build_graph


def fk(table, *pairs):
    return {"to_table": table, "pairs": pairs}


class SharedKeyTest(unittest.TestCase):
    def test_alternatives_and_switch(self):
        refs = {"votes": [fk("posts", ("PostId", "Id")), fk("users", ("UserId", "Id"))],
                "posts": [fk("users", ("OwnerUserId", "Id"))]}
        tables = ["votes", "posts", "users"]
        old = build_graph(tables, refs, shared_keys=False)
        new = build_graph(tables, refs)
        self.assertEqual(new["edges"][:-1], old["edges"])
        self.assertEqual(new["edges"][-1], {
            "from": "posts", "to": "votes", "pairs": [["OwnerUserId", "UserId"]],
            "source": "shared_key", "via": {"table": "users", "columns": ["Id"]}})
        self.assertEqual(new["degree"], old["degree"])

    def test_complete_key_and_reverse_duplicate(self):
        refs = {"a": [fk("p", ("x", "Id"), ("y", "Org"))],
                "b": [fk("p", ("v", "org"), ("u", "id"))],
                "c": [fk("p", ("z", "Id"))]}
        tables = ["a", "b", "c", "p"]
        graph = build_graph(tables, refs)
        self.assertEqual(graph["edge_stats"]["shared_key"], 1)
        self.assertEqual(graph["edges"][-1]["pairs"], [["x", "u"], ["y", "v"]])
        refs["b"].append(fk("a", ("v", "y"), ("u", "x")))
        self.assertEqual(build_graph(tables, refs)["edge_stats"]["shared_key"], 0)

    def test_no_recursive_or_self_edges(self):
        refs = {"a": [fk("p", ("x", "id")), fk("p", ("other", "id"))],
                "b": [fk("p", ("y", "id"))], "c": [fk("b", ("z", "y"))],
                "p": [fk("p", ("parent", "id"))]}
        graph = build_graph(["a", "b", "c", "p"], refs)
        self.assertEqual(graph["edge_stats"]["shared_key"], 2)
        self.assertEqual(graph["adjacency"]["a"], ["b", "p"])
