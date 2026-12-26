"""Test receipt checks with throwaway SQLite files and an isolated Unix socket."""
import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
import warnings
from unittest.mock import patch

from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parent))
import receipts as r


TEXT = "private text"
TITLE = "private subject"
PROJECT = "/projects/illustration"
PARTS = [dict(type="text", text=TEXT)]
QUEUED = dict(id="private-id", clientUserMessageId="client-b", input=PARTS)


class ReceiptTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root/"state_5.sqlite"
        self.history = self.root/"thread_history_1.sqlite"
        self.now = int(time.time()*1000)
        with contextlib.closing(sqlite3.connect(self.state)) as db:
            db.execute("""CREATE TABLE threads(id TEXT, created_at_ms INTEGER, history_mode TEXT,
                       cwd TEXT, title TEXT, name TEXT, archived INTEGER)""")
            db.executemany("INSERT INTO threads VALUES (?,?, 'paginated',?,'title',?,?)", [
                ("a", self.now-10000, PROJECT, TITLE, 0),
                ("b", self.now-10000, PROJECT, TITLE, 1),
                ("c", self.now-10000, "/other/illustration", TITLE, 0)])
            db.commit()
        with contextlib.closing(sqlite3.connect(self.history)) as db:
            db.executescript("""
                CREATE TABLE thread_items(thread_id TEXT,turn_id TEXT,created_at_ms INTEGER,
                    item_type TEXT,item_json TEXT,rollout_ordinal INTEGER);
                CREATE TABLE thread_turns(thread_id TEXT,turn_id TEXT,status TEXT);
                INSERT INTO thread_turns VALUES('a','t','inProgress'),('a','next','completed');
            """)
            item = json.dumps(dict(clientId="client-a", content=PARTS))
            for thread in ("a", "b", "c"):
                db.execute("INSERT INTO thread_items VALUES (?,'t',?,'userMessage',?,1)",
                           (thread, self.now-8000, item))
            db.executemany("INSERT INTO thread_items VALUES ('a',?, ?,?,'{}',?)", [
                ("t", self.now-9000, "commandExecution", 0),
                ("t", self.now-6000, "agentMessage", 2),
                ("next", self.now-5000, "commandExecution", 3)])
            db.commit()
        self.calls = []
        self.answers = []
        self.sock = self.root/"app-server-control"/"app-server-control.sock"
        self.sock.parent.mkdir(mode=0o700)

    async def start(self):
        async def handler(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                data = json.loads(msg.data)
                method = data["method"]
                self.calls.append(method)
                if method == "initialized":
                    continue
                if method == "initialize":
                    response = {"result": {}}
                elif method == "thread/queue/list":
                    response = self.answers.pop(0)
                else:
                    response = {"error": {"message": "private failure"}}
                await ws.send_json(dict(id=data["id"], **response))
            return ws

        app = web.Application()
        app.router.add_get("/", handler)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        self.target = self.root/"daemon.sock"
        await web.UnixSite(runner, str(self.target)).start()
        self.sock.symlink_to(self.target)

    async def report(self, needle=TEXT):
        result = await r.check(self.root, PROJECT, needle, 30, TITLE)
        self.assertNotIn("private", json.dumps(result))
        self.assertNotIn(PROJECT, json.dumps(result))
        self.assertTrue(set(self.calls) <= {"initialize", "initialized", "thread/queue/list"})
        return result

    async def test_history_only_excludes_other_projects_archives_and_turns(self):
        data = self.history.read_bytes()
        result = await r.check(self.root, PROJECT, TEXT, 30)
        self.assertEqual(result["recorded"], 1)
        self.assertEqual(result["queue"], "not_checked")
        self.assertIsNone(result["pending_matches"])
        self.assertEqual(result["latest"], dict(turn_status="inProgress",
                         creation_to_first_input_ms=2000, later_reply_ms=2000, later_command_ms=None))
        self.assertEqual(self.history.read_bytes(), data)

    async def test_followup_ambiguity_and_time_window(self):
        with contextlib.closing(sqlite3.connect(self.history)) as db:
            db.execute("INSERT INTO thread_items VALUES ('a','t',?,'userMessage',?,4)",
                       (self.now-2000, json.dumps(dict(content=PARTS))))
            db.commit()
        result = await r.check(self.root, PROJECT, TEXT, 30)
        self.assertEqual(result["recorded"], 2)
        self.assertIsNone(result["latest"]["creation_to_first_input_ms"])
        self.assertIsNone(result["latest"]["later_reply_ms"])
        with patch.object(r.time, "time", return_value=self.now/1000+180):
            self.assertEqual((await r.check(self.root, PROJECT, TEXT, 1))["recorded"], 0)

    async def test_ambiguous_title_never_opens_socket(self):
        await self.start()
        with contextlib.closing(sqlite3.connect(self.state)) as db:
            db.execute("UPDATE threads SET archived=0")
            db.commit()
        self.assertEqual((await self.report())["status"], "thread_not_unique_or_missing")
        self.assertFalse(self.calls)

    async def test_only_queued(self):
        await self.start()
        item = dict(QUEUED, input=[dict(type="text", text="pending private")])
        self.answers = [{"result": {"data": [item]}}]
        report = await self.report("pending")
        self.assertEqual((report["recorded"], report["pending_matches"]), (0, 1))
        self.assertIsNone(report["latest"])

    async def test_possible_duplicate_across_two_pages_and_daemon_symlink(self):
        await self.start()
        self.answers = [{"result": {"data": [], "nextCursor": "private"}},
                        {"result": {"data": [QUEUED]}}]
        report = await self.report()
        self.assertEqual(report["pending_matches"], 1)
        self.assertEqual(report["same_input_different_id"], 1)
        self.assertEqual(self.calls.count("thread/queue/list"), 2)

    async def test_same_id_or_extra_attachment_is_not_a_duplicate(self):
        await self.start()
        items = [dict(QUEUED, clientUserMessageId="client-a"),
                 dict(QUEUED, id="different", input=PARTS+[{"type":"image", "url":"private"}])]
        self.answers = [{"result": {"data": items}}]
        result = await self.report()
        self.assertEqual(result["pending_matches"], 2)
        self.assertEqual(result["same_input_different_id"], 0)

    async def test_unavailable_is_distinct_from_empty(self):
        result = await self.report()
        self.assertEqual(result["recorded"], 1)
        self.assertIsNone(result["pending_matches"])
        await self.start()
        self.answers = [{"result": {"data": []}}]
        self.assertEqual((await self.report())["pending_matches"], 0)
        with patch.object(os, "getuid", return_value=-1):
            self.assertEqual((await self.report())["status"], "partial")

    async def test_bad_pagination_does_not_claim_complete_results(self):
        await self.start()
        for parts in [
            [{"error": {"message": "private"}}],
            [{"result": {"data": [{"id": "private"}]}}],
            [{"result": {"data": [dict(QUEUED, input=PARTS + [{}])]}}],
            [{"result": {"data": [QUEUED, QUEUED]}}],
            [{"result": {"data": [], "nextCursor": "private"}}]*2,
            [{"result": {"data": [], "nextCursor": str(i)}} for i in range(r.MAX_PAGES)],
        ]:
            self.answers = parts
            result = await self.report()
            self.assertEqual(result["status"], "partial")
            self.assertIsNone(result["pending_matches"])

    async def test_missing_or_unsafe_terminal_input_is_rejected(self):
        def no_echo(prompt):
            warnings.warn("cannot hide input", r.getpass.GetPassWarning)
            return TEXT

        with patch.object(sys.stdin, "isatty", return_value=True), \
                patch.object(r.getpass, "getpass", side_effect=no_echo):
            with self.assertRaises(r.getpass.GetPassWarning):
                r.read_private("prompt")
        for invalid in ("", "  \n", "x"*(r.MAX_INPUT+1)):
            with patch.object(sys, "stdin", io.StringIO(invalid)):
                with self.assertRaises(ValueError):
                    r.read_private("prompt")

    def queue_db(self, rows):
        # No payload column. The summary must not need one.
        with contextlib.closing(sqlite3.connect(self.root / "queue_1.sqlite")) as db:
            db.execute("CREATE TABLE queued_items(thread_id TEXT, created_at_ms)")
            db.executemany("INSERT INTO queued_items VALUES (?, ?)", rows)
            db.commit()

    def latest_states(self):
        with contextlib.closing(sqlite3.connect(self.history)) as db:
            db.execute("ALTER TABLE thread_turns ADD COLUMN rollout_ordinal INTEGER")
            db.execute("UPDATE thread_turns SET rollout_ordinal=6")
            db.executemany("INSERT INTO thread_turns VALUES (?, ?, ?, ?)", [
                ("a", "older", "completed", 2),
                ("d", "newer", "interrupted", 20),
                ("d", "older", "inProgress", 10)])
            db.commit()

    def run_pending(self):
        output = io.StringIO()
        with patch.object(r, "ROOT", self.root), patch.object(sys, "argv", [
                "receipts.py", "--pending", "--project", PROJECT]), \
                patch.object(r, "read_private", side_effect=AssertionError), \
                patch.object(r, "queue_snapshot", side_effect=AssertionError), \
                patch.object(time, "time_ns", return_value=self.now * 1_000_000), \
                contextlib.redirect_stdout(output):
            code = r.main()
        for secret in (TITLE, TEXT, PROJECT, "private-id"):
            self.assertNotIn(secret, output.getvalue())
        return code, json.loads(output.getvalue())

    def test_pending_scopes_age_and_latest_turn(self):
        self.latest_states()
        with contextlib.closing(sqlite3.connect(self.state)) as db:
            db.execute("INSERT INTO threads VALUES('d', 1, 'paginated', ?, ?, NULL, 0)",
                       (PROJECT, TITLE))
            db.execute("INSERT INTO threads VALUES('e', 1, 'legacy', ?, ?, NULL, 0)",
                       (PROJECT, TITLE))
            db.commit()
        self.queue_db([("a", self.now-5000), ("a", self.now-1000), ("b", 1),
                       ("c", 2), ("d", self.now-2000), ("e", 3)])
        code, report = self.run_pending()
        self.assertEqual(code, 0)
        self.assertEqual(report, dict(status="ok", pending_inputs=3, threads_with_pending=2,
                                     oldest_pending_ms=5000, inputs_in_running_threads=2,
                                     inputs_in_finished_threads=1, inputs_with_unknown_turn=0))

    def test_pending_unknown_project_is_not_an_empty_queue(self):
        self.queue_db([])
        self.assertEqual(r.pending_summary(self.root, PROJECT + "/child"),
                         {"status": "no_paginated_threads"})

    def test_pending_missing_queue_is_not_an_empty_queue(self):
        self.assertEqual(self.run_pending(), (2, {"status": "pending_unavailable"}))
        self.assertFalse((self.root / "queue_1.sqlite").exists())

    def test_pending_missing_history_retains_count(self):
        self.queue_db([("a", self.now-100)])
        self.history.unlink()
        code, result = self.run_pending()
        self.assertEqual(code, 1)
        self.assertEqual(result["pending_inputs"], 1)
        self.assertEqual(result["inputs_with_unknown_turn"], 1)
        self.assertEqual(result["inputs_in_running_threads"], 0)
        self.assertFalse(self.history.exists())

    def test_pending_no_rows_does_not_require_history(self):
        self.queue_db([("b", self.now-10)])
        self.history.unlink()
        code, result = self.run_pending()
        self.assertEqual(code, 0)
        self.assertEqual(result["pending_inputs"], 0)
        self.assertIsNone(result["oldest_pending_ms"])
        self.assertFalse(self.history.exists())

    def test_pending_bad_clock_keeps_count_and_turn(self):
        self.latest_states()
        self.queue_db([("a", self.now + 1), ("a", self.now-15)])
        code, result = self.run_pending()
        self.assertEqual(code, 1)
        self.assertIsNone(result["oldest_pending_ms"])
        self.assertEqual(result["inputs_in_running_threads"], 2)

    def test_pending_missing_or_invalid_timestamp(self):
        self.latest_states()
        self.queue_db([("a", self.now - 1), ("a", None), ("a", "invalid")])
        code, result = self.run_pending()
        self.assertEqual(code, 1)
        self.assertIsNone(result["oldest_pending_ms"])
        self.assertEqual(result["pending_inputs"], 3)

    def test_pending_rejects_message_filters(self):
        for extra in (["--queue"], ["--minutes", "30"]):
            with patch.object(sys, "argv", ["receipts.py", "--pending", *extra]), \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as err:
                r.main()
            self.assertEqual(err.exception.code, 2)

    async def test_missing_history_is_never_created(self):
        self.history.unlink()
        with self.assertRaises(sqlite3.Error):
            await r.check(self.root, PROJECT, TEXT, 30)
        self.assertFalse(self.history.exists())


if __name__ == "__main__":
    unittest.main()
