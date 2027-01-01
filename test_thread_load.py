"""Only synthetic databases, simulated local messages and temporary paths."""
from contextlib import closing
import asyncio
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import thread_load as t


class LoadTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.now = int(time.time())
        self.edit("logs_2", "CREATE TABLE logs(thread_id,ts,target,feedback_log_body)")
        self.edit("state_5", "CREATE TABLE threads(id,archived,history_mode)")
        self.edit("thread_history_1", "CREATE TABLE thread_items(thread_id,item_type,item_json,rollout_ordinal)")

    def edit(self, name, sql, *params):
        with closing(sqlite3.connect(self.path / (name + ".sqlite"))) as db:
            db.execute(sql, params)
            db.commit()

    def add(self, key="private-id", n=2, age=5, archived=0, target=t.LIFECYCLE):
        self.edit("state_5", "INSERT INTO threads VALUES (?,?,?)", key, archived, "paginated")
        self.edit("thread_history_1", "INSERT INTO thread_items VALUES (?,?,?,?)",
                  key, "private-type", "secret-图片", 1)
        for _ in range(n):
            self.edit("logs_2", "INSERT INTO logs VALUES (?,?,?,?)",
                      key, self.now - age, target, t.RESUME + " private-log")

    def test_exclusions_and_no_evidence(self):
        self.add("archived", archived=1)
        self.add("unrelated", target="fake")
        self.add("old", age=121)
        self.add("future", age=-1)
        self.assertEqual(t.recent(self.path, 2, 3, self.now), ({}, False))
        with mock.patch.object(t.time, "time", return_value=self.now):
            self.assertEqual(t.run(self.path, 2, 3, True)[0]["status"], "no_resume_evidence")

    def test_rank_keep_latest_and_no_plaintext(self):
        self.add("private", n=4)
        self.add("less", n=3)
        self.add("latest", n=1, age=1)
        result, more = t.recent(self.path, 5, 2, self.now)
        self.assertEqual(list(result), ["private", "latest"])
        self.assertTrue(more)
        self.assertEqual(result["private"]["first_bytes"], len("secret-图片".encode()))
        report, rc = t.run(self.path, 5, 2, False)
        self.assertEqual(rc, 0)
        for marker in ["private", "latest", "secret", str(self.path)]:
            self.assertNotIn(marker, json.dumps(report))

    def test_page_boundary_and_clipping(self):
        with mock.patch.object(t, "MAX_ITEMS", 101):
            p = t.profile([("commandExecution", 2)] * 100 + [("imageGeneration", 250), ("userMessage", 999)])
            self.assertEqual((p["first_bytes"], p["largest_bytes"]), (200, 250))
            self.assertEqual(p["largest_page_main_category"], "image")
            self.assertTrue(p["truncated"])
            self.assertFalse(t.profile([("other", 1)] * 101)["truncated"])

    def test_empty(self):
        self.assertEqual(t.profile([])["items_sampled"], 0)
        with self.assertRaises(ValueError):
            t.profile([("x", -1)])

    def test_local_failure_does_not_disclose_or_mutate(self):
        self.add()
        before = {f.name: f.read_bytes() for f in self.path.iterdir()}
        with mock.patch.object(t, "probe", side_effect=RuntimeError("private")):
            report, rc = t.run(self.path, 1, 1, True)
        self.assertEqual(rc, 1)
        self.assertNotIn("private", str(report))
        self.assertEqual(report["candidates"][0]["probe"], "unavailable")
        self.assertEqual(before, {f.name: f.read_bytes() for f in self.path.iterdir()})

    def test_rpc_ignores_notifications(self):
        ws = mock.AsyncMock()
        ws.receive_json.side_effect = [{"id": True, "result": {}}, {"method": "notice", "id": 1},
                                       {"id": 2, "error": {}}, {"id": 1, "result": {"value": 1}}]
        self.assertEqual(asyncio.run(t.rpc(ws, 1, "fake", {})), {"value": 1})
        ws.receive_json.side_effect = [{"id": 1, "error": {"message": "secret"}}]
        with self.assertRaises(ValueError):
            asyncio.run(t.rpc(ws, 1, "fake", {}))

    def test_symlink_rejected(self):
        db = self.path / "logs_2.sqlite"
        db.unlink()
        db.symlink_to(self.path / "state_5.sqlite")
        self.assertEqual(t.run(self.path, 2, 1, False), ({"status": "history_unavailable"}, 1))

    def test_readonly(self):
        with closing(t.database(self.path, "logs_2")) as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM logs")


if __name__ == "__main__":
    unittest.main()
