import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lts_mcp.db import refresh_fast


class DeskRefreshScopeTests(unittest.TestCase):
    def test_coalesce_only_for_the_last_successfully_refreshed_desk(self):
        requests = []
        bad = set()

        def feed(url, *_args, **_kwargs):
            requests.append(url)
            if url in bad:
                raise ValueError("fixture feed unavailable")
            return {}

        with tempfile.TemporaryDirectory() as tmp, \
                patch("lts_mcp.db.http_get_json", side_effect=feed), \
                patch("lts_mcp.db.http_get_json_conditional", side_effect=lambda url, *a, **k: (feed(url), None, False)):
            db = Path(tmp) / "corpus.sqlite"
            a, b = "http://127.0.0.1:8001", "http://127.0.0.1:8002"
            self.assertTrue(refresh_fast(db, a)["ok"])
            self.assertEqual(len(requests), 3)
            self.assertTrue(refresh_fast(db, a)["coalesced"])
            self.assertEqual(len(requests), 3)
            self.assertTrue(refresh_fast(db, b)["ok"])
            self.assertEqual(requests[3:], [b + "/api/" + p for p in ("ledger", "map", "solved-elsewhere")])
            self.assertTrue(refresh_fast(db, b)["coalesced"])
            self.assertEqual(len(requests), 6)

            bad.add(a + "/api/ledger")
            self.assertFalse(refresh_fast(db, a)["ok"])
            self.assertFalse(refresh_fast(db, b).get("coalesced", False))
