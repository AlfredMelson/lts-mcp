"""Offline unit tests for lts-mcp (SQLite FTS5 indexer, Teamwork Mode, and stdio MCP JSON-RPC)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lts_mcp.db import apply_review_maps, connect, get_problem, query_problems, upsert_problems
from lts_mcp.server import dispatch_rpc
from lts_mcp.teamwork import (
    claim_lemma,
    create_or_merge_plan,
    export_lts_board,
    lint_lean_snippet,
    parse_plan_text,
    post_result,
)


class LtsMcpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "corpus.sqlite"
        self.team_dir = Path(self.tmp.name) / "teams"

    def test_sqlite_fts_and_review_filters(self):
        items = [
            {
                "id": "Erdos.101",
                "title": "Collatz variant bound",
                "source": "Erdos",
                "kind": "open",
                "fields": ["Number Theory"],
                "difficulty": 35,
                "solved": False,
                "pending": False,
                "claimed": False,
                "liveAgents": 0,
                "excerpt": "Prove upper bound on Collatz stopping times.",
            },
            {
                "id": "Erdos.102",
                "title": "Flagged conjecture",
                "source": "Erdos",
                "kind": "open",
                "fields": ["Number Theory"],
                "difficulty": 20,
                "solved": False,
                "pending": False,
                "claimed": False,
                "liveAgents": 0,
                "excerpt": "Broken formalization.",
            },
            {
                "id": "Erdos.103",
                "title": "Already solved",
                "source": "Erdos",
                "kind": "open",
                "fields": ["Combinatorics"],
                "difficulty": 10,
                "solved": True,
                "pending": False,
                "claimed": False,
                "liveAgents": 0,
                "excerpt": "Done.",
            },
        ]
        with closing(connect(self.db_path)) as conn:
            self.assertEqual(upsert_problems(conn, items), 3)
            rev = apply_review_maps(conn, {"flagged": {"Erdos.102": {"reason": "bad statement"}}}, {})
            self.assertEqual(rev["flagged"], 1)

            found = query_problems(conn, query="Collatz", unflagged_only=True, unsolved_only=True)
            self.assertEqual([r["id"] for r in found], ["Erdos.101"])

            all_open = query_problems(conn, unflagged_only=False, unsolved_only=True)
            self.assertEqual({r["id"] for r in all_open}, {"Erdos.101", "Erdos.102"})

            p2 = get_problem(conn, "Erdos.102")
            self.assertTrue(p2["flagged"])
            self.assertEqual(p2["review_note"], "bad statement")

    def test_lean_snippet_lint_matches_lts_rules(self):
        self.assertEqual(lint_lean_snippet("-- no sorry in comment\nlemma ok (n : Nat) : n = n := rfl"), [])
        self.assertTrue(any("sorry" in e for e in lint_lean_snippet("lemma bad : True := by sorry")))
        self.assertTrue(any("native_decide" in e for e in lint_lean_snippet("lemma bad : True := by native_decide")))
        self.assertTrue(any("import" in e for e in lint_lean_snippet("import Mathlib\nlemma bad : True := trivial")))
        self.assertTrue(any("declares no lemma" in e for e in lint_lean_snippet("def x := 1")))

    def test_teamwork_multi_head_flow_and_export(self):
        plan_text = """PLAN: induction on n.
- lemma base_case : f 0 = 1 -- trivial base
- lemma step_bound (n : Nat) : f (n + 1) <= 2 * f n -- recurrence
"""
        parsed = parse_plan_text(plan_text)
        self.assertEqual([x["name"] for x in parsed], ["base_case", "step_bound"])

        res = create_or_merge_plan("Erdos.101", "induction on n", plan_text=plan_text, author="alice", team_dir=self.team_dir)
        self.assertEqual(res["added_lemmas"], ["base_case", "step_bound"])

        c1 = claim_lemma("Erdos.101", "base_case", "agent-a", team_dir=self.team_dir)
        self.assertTrue(c1["ok"])
        c2 = claim_lemma("Erdos.101", "base_case", "agent-b", team_dir=self.team_dir)
        self.assertFalse(c2["ok"])  # collision blocked

        # Dead end releases claim and records failure so teammates don't repeat it.
        de = post_result("Erdos.101", "dead_end", "agent-a", lemma_name="base_case", note="direct simp loops", team_dir=self.team_dir)
        self.assertTrue(de["ok"])
        c3 = claim_lemma("Erdos.101", "base_case", "agent-b", team_dir=self.team_dir)
        self.assertTrue(c3["ok"])

        # Bad snippet rejected by LTS safety lint.
        bad = post_result("Erdos.101", "lemma", "agent-b", lemma_name="base_case", lean_code="lemma base_case : True := by sorry", team_dir=self.team_dir)
        self.assertFalse(bad["ok"])

        # Clean lemma accepted and exported with credit comment.
        good = post_result("Erdos.101", "lemma", "agent-b", lemma_name="base_case", lean_code="lemma base_case : f 0 = 1 := rfl", team_dir=self.team_dir)
        self.assertTrue(good["ok"])

        exp = export_lts_board("Erdos.101", team_dir=self.team_dir)
        self.assertEqual(exp["progress"], "1/2 lemmas proved")
        self.assertIn("PLAN: induction on n", exp["lts_plan_post"])
        self.assertIn("DONE: board #1 base_case", exp["lts_done_posts"][0])
        self.assertIn("-- uses board #1 base_case · by @agent-b", exp["assembled_lean"])

    def test_mcp_jsonrpc_handshake_and_tools(self):
        init = dispatch_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, self.db_path, self.team_dir)
        self.assertEqual(init["result"]["serverInfo"]["name"], "lts-mcp")

        tools = dispatch_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, self.db_path, self.team_dir)
        names = {t["name"] for t in tools["result"]["tools"]}
        self.assertIn("lts_find_problems", names)
        self.assertIn("lts_team_create_plan", names)

        call = dispatch_rpc(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "lts_status", "arguments": {"live": False}},
            },
            self.db_path,
            self.team_dir,
        )
        payload = json.loads(call["result"]["content"][0]["text"])
        self.assertEqual(payload["indexed_problems"], 0)


if __name__ == "__main__":
    unittest.main()
