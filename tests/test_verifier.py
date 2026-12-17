"""Lean verifier wrapper and strict fail-closed verification tests."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lts_mcp import server as server_mod
from lts_mcp import verifier as verifier_mod
from lts_mcp.teamwork import (
    create_or_merge_plan,
    load_plan,
    post_result,
    record_ratchet,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
VERIFIER_SCRIPT = REPO_ROOT / "src" / "lts_mcp" / "verifier.py"


class VerifierWrapperTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "corpus.sqlite"
        self.team_dir = self.tmp / "teams"

    def test_toolchain_pin_and_install_script_match(self):
        pin = (REPO_ROOT / "lean-toolchain").read_text(encoding="utf-8").strip()
        self.assertEqual(pin, verifier_mod.PINNED_LEAN_TOOLCHAIN)
        script = REPO_ROOT / "scripts" / "install-lean-verifier.sh"
        self.assertTrue(script.is_file())
        text = script.read_text(encoding="utf-8")
        self.assertIn("lean-toolchain", text)
        self.assertIn("elan-init.sh", text)

    def test_lean_status_reports_missing_configured_binary(self):
        with mock.patch.dict(os.environ, {"LTS_LEAN_BIN": str(self.tmp / "no-lean")}, clear=False):
            st = verifier_mod.lean_status()
        self.assertFalse(st["available"])
        self.assertIn("LTS_LEAN_BIN", st["error"] or "")

    def test_invalid_project_fails_closed(self):
        source = self.tmp / "Proof.lean"
        source.write_text("theorem t : True := trivial\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"LTS_LEAN_PROJECT": str(self.tmp / "missing-project")}, clear=False):
            res = verifier_mod.verify_lean_file(source)
        self.assertFalse(res["ok"])
        self.assertTrue(any("LTS_LEAN_PROJECT" in e for e in res["errors"]))

    def test_extract_declarations_ignores_comments_and_private(self):
        src = """
-- theorem commented : True := trivial
/-! theorem doc_comment : True := trivial -/
namespace Foo
theorem public_a : True := trivial
private theorem hidden : True := trivial
lemma public_b : True := trivial
end Foo
"""
        self.assertEqual(verifier_mod.extract_declarations(src), ["Foo.public_a", "Foo.public_b"])

    def test_extract_declarations_ignores_strings_and_char_literals(self):
        src = """
def quote := "theorem fake : True := trivial"
def ch := '"'
theorem real_one : True := trivial
"""
        self.assertEqual(verifier_mod.extract_declarations(src), ["real_one"])
        self.assertEqual(
            verifier_mod._rewrite_lemma_keyword('def s := "lemma fake"\n'),
            'def s := "lemma fake"\n',
        )

    def test_strict_verifier_blocks_bound_ratchet_when_bound_verifier_missing(self):
        create_or_merge_plan(
            "Verifier.Bound",
            "strict bound",
            lemmas=[{"name": "bound_goal", "statement": "(n : Nat) : n ≤ n + 1"}],
            team_dir=self.team_dir,
        )
        env = {
            "LTS_REQUIRE_VERIFIER": "1",
            "LTS_VERIFY_CMD": "true",
            "LTS_BOUND_VERIFY_CMD": "",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            res = record_ratchet(
                "Verifier.Bound",
                "bound_goal",
                author="agent-a",
                mode="upper_bound",
                bound_value="1",
                witness="witness.json",
                team_dir=self.team_dir,
            )
        self.assertEqual(res["decision"], "discard")
        self.assertFalse(res["promoted_to_proved"])
        self.assertIn("bound_verifier_unconfigured", res.get("verify_error", ""))

    def test_strict_verifier_blocks_promotion_preflight_and_doctor_when_unconfigured(self):
        create_or_merge_plan(
            "Verifier.Strict",
            "strict test",
            lemmas=[
                {"name": "goal", "statement": "(n : Nat) : n = n"},
                {"name": "ratchet_goal", "statement": "(n : Nat) : n = n"},
            ],
            team_dir=self.team_dir,
        )
        env = {
            "LTS_REQUIRE_VERIFIER": "1",
            "LTS_VERIFY_CMD": "",
            "LTS_BOUND_VERIFY_CMD": "",
            "LTS_OMA_LINT_CMD": "",
            "LTS_BUNDLE_CHECK_CMD": "",
        }
        goal_code = "lemma goal (n : Nat) : n = n := rfl"
        with mock.patch.dict(os.environ, env, clear=False):
            rejected = post_result(
                "Verifier.Strict",
                "lemma",
                "agent-a",
                lemma_name="goal",
                lean_code=goal_code,
                team_dir=self.team_dir,
            )
            self.assertFalse(rejected["ok"])
            self.assertIn("verifier_unconfigured", rejected.get("verify_error", ""))
            self.assertEqual(load_plan("Verifier.Strict", self.team_dir)["lemmas"][0]["status"], "open")

            ratchet = record_ratchet(
                "Verifier.Strict",
                "ratchet_goal",
                author="agent-a",
                sorry_count=0,
                lean_code="lemma ratchet_goal (n : Nat) : n = n := rfl",
                team_dir=self.team_dir,
            )
            self.assertEqual(ratchet["decision"], "discard")
            self.assertFalse(ratchet["promoted_to_proved"])
            self.assertIn("verifier_unconfigured", ratchet.get("verify_error", ""))

            rpc = server_mod.dispatch_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 2400,
                    "method": "tools/call",
                    "params": {
                        "name": "lts_submit_preflight",
                        "arguments": {
                            "problem_id": "Verifier.Strict",
                            "lean_code": "/-! Clean -/\ntheorem t : True := trivial\n",
                        },
                    },
                },
                self.db_path,
                self.team_dir,
            )
            preflight = json.loads(rpc["result"]["content"][0]["text"])
            self.assertFalse(preflight["passed"])
            self.assertFalse(preflight["ready"])
            self.assertTrue(any("verifier_unconfigured" in e for e in preflight["errors"]))
            self.assertFalse(preflight["official_checks"]["kernel_verify"]["configured"])
            self.assertTrue(preflight["official_checks"]["kernel_verify"]["required"])

            status_rpc = server_mod.dispatch_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 2401,
                    "method": "tools/call",
                    "params": {"name": "lts_status", "arguments": {"live": False}},
                },
                self.db_path,
                self.team_dir,
            )
            status = json.loads(status_rpc["result"]["content"][0]["text"])
            self.assertTrue(status["health"]["lean_verifier"]["required"])
            self.assertTrue(
                any(w.startswith("verifier_required_unconfigured:") for w in status["warnings"])
            )

            stdout_buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"LTS_DB": str(self.db_path)}, clear=False),
                mock.patch("sys.stdout", stdout_buf),
            ):
                rc = server_mod.main(["--doctor"])
            doctor = json.loads(stdout_buf.getvalue())
            self.assertEqual(rc, 1)
            self.assertFalse(doctor["ok"])
            self.assertTrue(doctor["lean_verifier"]["required"])
            self.assertTrue(any(w.startswith("verifier_required_unconfigured:") for w in doctor["warnings"]))

    def test_strict_verifier_passes_when_configured_and_probe_succeeds(self):
        create_or_merge_plan(
            "Verifier.StrictPass",
            "strict pass",
            lemmas=[{"name": "goal", "statement": "(n : Nat) : n = n"}],
            team_dir=self.team_dir,
        )
        env = {
            "LTS_REQUIRE_VERIFIER": "1",
            "LTS_VERIFY_CMD": "true",
            "LTS_BOUND_VERIFY_CMD": "true",
            "LTS_OMA_LINT_CMD": "true",
            "LTS_BUNDLE_CHECK_CMD": "true",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            ok = post_result(
                "Verifier.StrictPass",
                "lemma",
                "agent-a",
                lemma_name="goal",
                lean_code="lemma goal (n : Nat) : n = n := rfl",
                team_dir=self.team_dir,
            )
            self.assertTrue(ok["ok"])
            self.assertEqual(load_plan("Verifier.StrictPass", self.team_dir)["lemmas"][0]["status"], "proved")

            rpc = server_mod.dispatch_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 2402,
                    "method": "tools/call",
                    "params": {
                        "name": "lts_submit_preflight",
                        "arguments": {
                            "problem_id": "Verifier.StrictPass",
                            "lean_code": "/-! Clean -/\ntheorem t : True := trivial\n",
                        },
                    },
                },
                self.db_path,
                self.team_dir,
            )
            preflight = json.loads(rpc["result"]["content"][0]["text"])
            self.assertTrue(preflight["ready"], preflight)
            self.assertTrue(preflight["official_checks"]["kernel_verify"]["passed"])

            stdout_buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"LTS_DB": str(self.db_path)}, clear=False),
                mock.patch("sys.stdout", stdout_buf),
            ):
                rc = server_mod.main(["--doctor"])
            doctor = json.loads(stdout_buf.getvalue())
            self.assertEqual(rc, 0)
            self.assertTrue(doctor["ok"])
            self.assertTrue(doctor["lean_verifier"]["probe"]["passed"])

    def test_real_lean_kernel_valid_and_invalid_proof_integration(self):
        lean_info = verifier_mod.lean_status()
        if not lean_info["available"]:
            self.skipTest(f"Lean toolchain unavailable: {lean_info.get('error')}")

        valid = self.tmp / "Valid.lean"
        valid.write_text("lemma target_thm (n : Nat) : n ≤ n + 1 := Nat.le_succ n\n", encoding="utf-8")
        res_ok = verifier_mod.verify_lean_file(valid)
        self.assertTrue(res_ok["ok"], res_ok)
        self.assertEqual(res_ok["axioms"], {"target_thm": []})
        self.assertEqual(res_ok["declarations"], ["target_thm"])

        invalid = self.tmp / "Invalid.lean"
        invalid.write_text("theorem target_thm (n : Nat) : n ≤ n + 1 := by exact rfl\n", encoding="utf-8")
        res_bad = verifier_mod.verify_lean_file(invalid)
        self.assertFalse(res_bad["ok"])
        self.assertTrue(any("Type mismatch" in e or "type mismatch" in e for e in res_bad["errors"]), res_bad)

        sorry_file = self.tmp / "Sorry.lean"
        sorry_file.write_text("theorem target_thm (n : Nat) : n ≤ n + 1 := by sorry\n", encoding="utf-8")
        res_sorry = verifier_mod.verify_lean_file(sorry_file)
        self.assertFalse(res_sorry["ok"])
        self.assertTrue(any("sorry" in e.lower() for e in res_sorry["errors"]), res_sorry)

        ax_file = self.tmp / "Axiom.lean"
        ax_file.write_text(
            "axiom fake : False\ntheorem target_thm (n : Nat) : n ≤ n + 1 := fake.elim\n",
            encoding="utf-8",
        )
        res_ax = verifier_mod.verify_lean_file(ax_file)
        self.assertFalse(res_ax["ok"])
        self.assertTrue(any("disallowed axioms" in e and "fake" in e for e in res_ax["errors"]), res_ax)

        # CLI contract: JSON stdout and exit 0/1 (stderr carries failure detail).
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(verifier_mod.main([str(valid)]), 0)
            self.assertEqual(verifier_mod.main([str(invalid)]), 1)

        # Unsupported declaration syntax must fail closed rather than skip auditing.
        unsupported = self.tmp / "Unsupported.lean"
        unsupported.write_text(
            "set_option maxHeartbeats 0 in theorem target_thm : True := trivial\n",
            encoding="utf-8",
        )
        res_unsupported = verifier_mod.verify_lean_file(unsupported)
        self.assertFalse(res_unsupported["ok"])
        self.assertTrue(any("could not audit" in e for e in res_unsupported["errors"]), res_unsupported)

        create_or_merge_plan(
            "Verifier.Live",
            "lean integration",
            lemmas=[
                {"name": "good", "statement": "(n : Nat) : n = n"},
                {"name": "bad", "statement": "(n : Nat) : n = n"},
            ],
            team_dir=self.team_dir,
        )
        cmd = f"{shlex.quote(sys.executable)} {shlex.quote(str(VERIFIER_SCRIPT))}"
        env = {"LTS_REQUIRE_VERIFIER": "1", "LTS_VERIFY_CMD": cmd}
        with mock.patch.dict(os.environ, env, clear=False):
            posted = post_result(
                "Verifier.Live",
                "lemma",
                "agent-a",
                lemma_name="good",
                lean_code="lemma good (n : Nat) : n = n := rfl",
                team_dir=self.team_dir,
            )
            self.assertTrue(posted["ok"], posted)
            self.assertEqual(load_plan("Verifier.Live", self.team_dir)["lemmas"][0]["status"], "proved")

            ratchet_bad = record_ratchet(
                "Verifier.Live",
                "bad",
                author="agent-a",
                sorry_count=0,
                lean_code="lemma bad (n : Nat) : n = n := Nat.le_succ n",
                team_dir=self.team_dir,
            )
            self.assertEqual(ratchet_bad["decision"], "discard")
            self.assertFalse(ratchet_bad["promoted_to_proved"])
            self.assertTrue(ratchet_bad.get("verify_error"))

            rpc_good = server_mod.dispatch_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 2403,
                    "method": "tools/call",
                    "params": {
                        "name": "lts_submit_preflight",
                        "arguments": {
                            "problem_id": "Verifier.Live",
                            "lean_code": "/-! Clean -/\ntheorem t (n : Nat) : n = n := rfl\n",
                        },
                    },
                },
                self.db_path,
                self.team_dir,
            )
            preflight_good = json.loads(rpc_good["result"]["content"][0]["text"])
            self.assertTrue(preflight_good["ready"], preflight_good)
            self.assertTrue(preflight_good["official_checks"]["kernel_verify"]["passed"])

            rpc_bad = server_mod.dispatch_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 2404,
                    "method": "tools/call",
                    "params": {
                        "name": "lts_submit_preflight",
                        "arguments": {
                            "problem_id": "Verifier.Live",
                            "lean_code": "/-! Clean -/\ntheorem t (n : Nat) : n = n := Nat.le_succ n\n",
                        },
                    },
                },
                self.db_path,
                self.team_dir,
            )
            preflight_bad = json.loads(rpc_bad["result"]["content"][0]["text"])
            self.assertFalse(preflight_bad["ready"])
            self.assertFalse(preflight_bad["official_checks"]["kernel_verify"]["passed"])
            self.assertTrue(any("kernel_verify failed" in e for e in preflight_bad["errors"]))


if __name__ == "__main__":
    unittest.main()
