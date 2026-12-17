import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lts_mcp.server import handle_tool


class PreflightEvidenceScopeTest(unittest.TestCase):
    def test_kernel_status_does_not_assert_target_match_or_eligibility(self):
        cases = [
            ("", "0", "theorem pilot : 0 = 0 := rfl", None, True, "not_configured"),
            ("", "1", "theorem pilot : 0 = 0 := rfl", None, False, "not_configured"),
            ("verify-fixture", "1", " ", None, False, "not_run"),
            ("verify-fixture", "1", "theorem pilot : 0 = 0 := rfl", True, True, "passed"),
            ("verify-fixture", "1", "theorem pilot : 0 = 0 := rfl", False, False, "failed"),
        ]
        for command, strict, source, hook_pass, ready, status in cases:
            with self.subTest(status=status, strict=strict), tempfile.TemporaryDirectory() as tmp, \
                    patch.dict(os.environ, {"LTS_VERIFY_CMD": command, "LTS_REQUIRE_VERIFIER": strict,
                                            "LTS_REQUIRE_VERIFIERS": "0", "LTS_OMA_LINT_CMD": "",
                                            "LTS_BUNDLE_CHECK_CMD": ""}), \
                    patch("lts_mcp.server.run_verifier_detail", return_value={"passed": hook_pass}):
                r = handle_tool("lts_submit_preflight", {"problem_id": "Fictional.123", "lean_code": source},
                                db_path=Path(tmp) / "corpus.sqlite")
                self.assertIs(r["ready"], ready)
                self.assertIs(r["passed"], ready)
                self.assertEqual(r["kernel_check_status"], status)
                self.assertEqual(r["target_statement_match"], "not_attested")
                self.assertIs(r["submission_eligibility_checked"], False)
