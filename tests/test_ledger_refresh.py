import json
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lts_mcp import db, server


class LedgerRefreshTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "corpus.sqlite"
        self.site = "http://127.0.0.1:8081"
        self.ledger = {"count": 42, "kinds": {"proof": 42}, "latest_merge": None}
        self.calls = []
        self.graveyard_ok = False

        def conditional(url, etag=None, **_kwargs):
            key = url.rsplit("/", 1)[-1]
            self.calls.append((key, etag))
            if key == "ledger":
                return self.ledger, "feed-etag", self.ledger is None
            if key == "graveyard" and not self.graveyard_ok:
                raise ValueError("fixture unavailable")
            return {"map": {"live": {}, "solved": []}, "solved-elsewhere": {"reports": {}},
                    "graveyard": {"items": []}, "stats": {}}[key], None, False

        # Direct JSON path is also patched so the original version can reproduce the bad write.
        self.start_patcher(patch.object(db, "http_get_json_conditional", side_effect=conditional))
        self.start_patcher(patch.object(db, "http_get_json", side_effect=lambda url, **kw: conditional(url, **kw)[0]))
        self.start_patcher(patch.object(server, "http_get_json_conditional", side_effect=conditional))
        self.start_patcher(patch.object(server, "check_for_update", return_value={"update_available": False}))

    def start_patcher(self, patcher):
        patcher.start()
        self.addCleanup(patcher.stop)

    def status(self):
        return server.handle_tool("lts_status", {"live": True}, db_path=self.db, site=self.site)

    def test_bad_ledger_cannot_replace_last_good_in_either_path(self):
        good = db.refresh_fast(self.db, self.site, force=True)
        self.assertEqual(good["ledger"]["count"], 42)
        for payload in ({}, {"count": True}, {"count": -1}, {"count": 42, "kinds": {"proof": False}},
                        {"count": 42, "latest_merge": []}, []):
            with self.subTest(payload=payload):
                self.ledger = payload
                failed = db.refresh_fast(self.db, self.site, force=True)
                self.assertFalse(failed["ok"])
                self.assertTrue(failed["stale"])
                self.assertIn("/api/ledger", failed["errors"])
                self.assertEqual(failed["ledger"]["count"], 42)
                status = self.status()
                self.assertTrue(status["live_ledger_stale"])
                self.assertIn("live_ledger_error", status)
                self.assertEqual(status["live_ledger"]["count"], 42)
        self.ledger = {"count": 0, "kinds": {}, "latest_merge": None}
        self.assertEqual(self.status()["live_ledger"]["count"], 0)
        self.ledger = None  # conditional 304
        self.assertEqual(db.refresh_fast(self.db, self.site, force=True)["ledger"]["count"], 0)

    def test_old_invalid_cache_does_not_send_etag_or_attest_freshness(self):
        with closing(db.connect(self.db)) as conn:
            conn.execute("INSERT INTO live_endpoint_cache(cache_key,etag,payload_json,fetched_at) VALUES (?,?,?,?)",
                         (f"ledger:{self.site}", "bad-old-tag", json.dumps({"count": True}), 1.0))
            conn.commit()
        self.ledger = None
        result = self.status()
        self.assertIn(("ledger", None), self.calls)
        self.assertNotIn("live_ledger", result)
        self.assertIn("live_ledger_error", result)

    def test_optional_failure_marks_requested_feeds_incomplete_without_changing_ok(self):
        for coalesced in (False, True):
            result = db.refresh_fast(self.db, self.site, force=not coalesced, include_graveyard=True)
            self.assertTrue(result["ok"])
            self.assertIn("graveyard_error", result)
            self.assertFalse(result["all_requested_feeds_ok"])
        self.assertTrue(db.refresh_fast(self.db, self.site)["all_requested_feeds_ok"])
        self.graveyard_ok = True
        self.assertTrue(db.refresh_fast(self.db, self.site, include_graveyard=True)["all_requested_feeds_ok"])
