"""Stall ledger tests: streak/refresh/zombie detection and negative space."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lts_mcp.server import TOOLS, resolve_role_tools
from lts_mcp.stall import assess_session, negative_space, record_attempt, stall_status


class StallLedgerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.team_dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def record(self, **kw):
        kw.setdefault("problem_id", "erdos_66")
        kw.setdefault("agent", "agent-1")
        kw.setdefault("session_id", "s1")
        kw.setdefault("team_dir", self.team_dir)
        return record_attempt(**kw)

    def test_progress_inferred_from_sorry_delta_resets_streak(self):
        self.record(sorry_count=3, approach="induction on n")
        r = self.record(sorry_count=3, approach="induction on n, stronger IH")
        self.assertFalse(r["progress"])
        self.assertEqual(r["losing_streak"], 2)
        r = self.record(sorry_count=1, approach="case split")
        self.assertTrue(r["progress"])
        self.assertEqual(r["losing_streak"], 0)
        self.assertEqual(r["recommendation"], "continue")

    def test_refresh_recommended_at_streak_four(self):
        for i in range(3):
            r = self.record(progress=False, approach=f"angle {i}")
        self.assertEqual(r["recommendation"], "watch")
        r = self.record(progress=False, approach="angle 3")
        self.assertEqual(r["losing_streak"], 4)
        self.assertEqual(r["recommendation"], "refresh")
        self.assertFalse(r["zombie"])

    def test_zombie_on_diff0_resubmits(self):
        self.record(progress=False, diff_lines=12, approach="simp set A")
        r = self.record(progress=False, diff_lines=0, approach="simp set A")
        self.assertFalse(r["zombie"])
        r = self.record(progress=False, diff_lines=0, approach="simp set A")
        self.assertTrue(r["zombie"])
        self.assertEqual(r["recommendation"], "reassign")
        self.assertEqual(r["approach_repeat_count"], 2)
        self.assertIn("warning", r)

    def test_zombie_on_token_collapse(self):
        for tok in (20000, 18000, 15000):
            self.record(progress=False, generated_tokens=tok, approach="omega grind")
        r = self.record(progress=False, generated_tokens=300, approach="omega grind")
        self.assertTrue(r["token_collapse"])
        self.assertTrue(r["zombie"])

    def test_new_session_resets_streak_but_negative_space_persists(self):
        for i in range(4):
            self.record(progress=False, approach="decide")
        r = self.record(session_id="s2", progress=False, approach="decide")
        self.assertEqual(r["losing_streak"], 1)
        self.assertEqual(r["approach_repeat_count"], 4)
        neg = negative_space("erdos_66", team_dir=self.team_dir)
        self.assertEqual(neg["distinct_approaches"], 1)
        self.assertEqual(neg["entries"][0]["count"], 5)

    def test_negative_space_dedupes_and_filters(self):
        self.record(agent="a", progress=False, approach="Nat.rec induction!", error_class="type_mismatch")
        self.record(agent="b", session_id="s9", progress=False, approach="nat rec induction", error_class="timeout")
        self.record(agent="b", session_id="s9", progress=True, approach="omega after norm_num")
        neg = negative_space("erdos_66", team_dir=self.team_dir)
        self.assertEqual(neg["total_failed_attempts"], 2)
        self.assertEqual(neg["entries"][0]["agents"], ["a", "b"])
        self.assertEqual(neg["entries"][0]["error_classes"], ["timeout", "type_mismatch"])
        filtered = negative_space("erdos_66", query="omega", team_dir=self.team_dir)
        self.assertEqual(filtered["distinct_approaches"], 0)

    def test_stall_status_reports_zombie_sessions(self):
        for _ in range(2):
            self.record(progress=False, diff_lines=0, approach="same")
        status = stall_status("erdos_66", team_dir=self.team_dir)
        self.assertEqual(status["total_attempts"], 2)
        self.assertEqual(len(status["zombie_sessions"]), 1)
        self.assertEqual(status["distinct_failed_approaches"], 1)

    def test_validation(self):
        with self.assertRaises(ValueError):
            self.record(sorry_count=-1)
        with self.assertRaises(ValueError):
            self.record(progress="yes")
        with self.assertRaises(ValueError):
            record_attempt("../escape", team_dir=self.team_dir)

    def test_assess_session_empty(self):
        out = assess_session([])
        self.assertEqual(out["recommendation"], "continue")
        self.assertEqual(out["losing_streak"], 0)

    def test_tools_registered_in_roles(self):
        names = {t["name"] for t in TOOLS}
        for name in ("lts_stall_record", "lts_stall_status", "lts_negative_space"):
            self.assertIn(name, names)
        for role in ("solver", "team", "science"):
            role_names = {t["name"] for t in resolve_role_tools(role)}
            self.assertIn("lts_stall_record", role_names)
            self.assertIn("lts_negative_space", role_names)


if __name__ == "__main__":
    unittest.main()
