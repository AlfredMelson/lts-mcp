import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lts_mcp.db import refresh_fast


def healthy_feed(url):
    endpoint = url.rsplit("/", 1)[-1]
    return {"map": {"live": {}, "solved": []}, "solved-elsewhere": {"reports": {}},
            "ledger": {"count": 0}}[endpoint]


class DeskRefreshScopeTests(unittest.TestCase):
    def test_coalesce_only_for_the_last_successfully_refreshed_desk(self):
        requests = []
        bad = set()

        def feed(url, *_args, **_kwargs):
            requests.append(url)
            if url in bad:
                raise ValueError("fixture feed unavailable")
            return healthy_feed(url)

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

            with closing(sqlite3.connect(db)) as conn:
                stamp = conn.execute("SELECT value FROM meta WHERE key = 'last_live_refresh_ns'").fetchone()[0]
            bad.add(a + "/api/ledger")
            self.assertFalse(refresh_fast(db, a)["ok"])
            with closing(sqlite3.connect(db)) as conn:
                self.assertEqual(conn.execute("SELECT value FROM meta WHERE key = 'last_live_refresh_ns'").fetchone()[0], stamp)
                self.assertIsNone(conn.execute("SELECT value FROM meta WHERE key = 'last_live_refresh_site'").fetchone())
            self.assertFalse(refresh_fast(db, b).get("coalesced", False))

    def test_coalesced_core_still_fetches_requested_graveyard(self):
        requests = []
        site = "http://127.0.0.1:8001"
        fail_graveyard = True

        def feed(url, *_args, **_kwargs):
            requests.append(url)
            if url.endswith("/graveyard"):
                if fail_graveyard:
                    raise ValueError("fixture handback history unavailable")
                return {"items": [{"problem_id": "P.1", "total_handbacks": 2}]}
            return healthy_feed(url)

        with tempfile.TemporaryDirectory() as tmp, \
                patch("lts_mcp.db.http_get_json", side_effect=feed), \
                patch("lts_mcp.db.http_get_json_conditional", side_effect=lambda url, *a, **k: (feed(url), None, False)):
            db = Path(tmp) / "corpus.sqlite"
            self.assertTrue(refresh_fast(db, site)["ok"])
            self.assertEqual(len(requests), 3)
            failed = refresh_fast(db, site, include_graveyard=True)
            self.assertTrue(failed["coalesced"])
            self.assertIn("graveyard_error", failed)
            self.assertEqual(requests[3:], [site + "/api/graveyard"])

            fail_graveyard = False
            recovered = refresh_fast(db, site, include_graveyard=True)
            self.assertTrue(recovered["coalesced"])
            self.assertEqual(recovered["graveyard_count"], 1)
            self.assertNotIn("graveyard_error", recovered)
            warm = refresh_fast(db, site, include_graveyard=True)
            self.assertTrue(warm["coalesced"])
            self.assertEqual(warm["graveyard_count"], 1)
            self.assertEqual(requests[3:], [site + "/api/graveyard"] * 2)
