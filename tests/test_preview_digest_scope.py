import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lts_mcp import server


class PreviewDigestScopeTests(unittest.TestCase):
    def test_digest_refers_to_full_source_file_not_nested_step_or_slice(self):
        step = "oeis-a349787.R1.H2.R1.H1"
        owner = "reductions/oeis-a349787.R1.H2.R1.lean"
        text = "-- α source\r\ndef H1 : Prop := True\ndef H2 : Prop := True\n"
        expected = hashlib.sha256(text.encode("utf-8")).hexdigest()
        with tempfile.TemporaryDirectory() as tmp, patch.object(server, "http_get_text", return_value=text) as fetch:
            db_path = Path(tmp) / "corpus.sqlite"
            def get(problem, **extra):
                return server.handle_tool("lts_problem_state",
                    {"problem_id": problem, "live": False, "include_skeleton": True, **extra}, db_path=db_path)

            first = get(step, max_bytes=8)
            second = get(step, offset=first["next_offset"], max_bytes=8)
            self.assertLess(len(first["statement_lean"].encode("utf-8")), first["total_bytes"])
            self.assertNotEqual(first["statement_lean"], second["statement_lean"])
            for view in (first, second):
                self.assertEqual(view["problem_id"], step)
                self.assertEqual(view["statement_lean_path"], owner)
                self.assertEqual(view["statement_sha256"], expected)
                self.assertEqual(view["sha256"], expected)
                self.assertEqual(view["statement_sha256_scope"], "full_source_file_utf8")
            self.assertEqual(fetch.call_count, 2)
            self.assertTrue(all(call.args[0].endswith("/" + owner) for call in fetch.call_args_list))

            control = get("Fixture.Source")
            self.assertEqual(control["statement_lean_path"], "statements/Fixture.Source.lean")
            self.assertEqual(control["statement_sha256_scope"], "full_source_file_utf8")
            fetch.return_value = "x" * server._SKELETON_FETCH_MAX_BYTES
            capped = get(step, max_bytes=8)
            self.assertTrue(capped["statement_truncated_upstream"])
            self.assertIsNone(capped["statement_sha256"])
            self.assertIsNone(capped["statement_sha256_scope"])
