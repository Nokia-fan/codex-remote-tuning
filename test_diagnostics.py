import asyncio
import contextlib
import sqlite3
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pages
import picker


class Diagnostics(unittest.TestCase):
    def test_no_rows(self):
        self.assertIsNone(pages.metrics([], 0)["max_after_read_ms"])

    def test_queue(self):
        rows = [
            (4, 0, pages.PROCESSOR, "thread/items/list page load finished request_id=private duration_ms=4"),
            (6, 0, pages.TRANSPORT, "remote control item page write finished request_id=private wire_bytes=100 write_ms=2 outcome=success"),
            (7, 0, pages.TRANSPORT, "error private"),
        ]
        stats = pages.metrics(*pages.summarize(rows))
        self.assertEqual(stats["max_after_read_ms"], 2000)
        self.assertEqual(stats["transport_warnings"], 1)
        self.assertNotIn("private", str(stats))

    def test_empty(self):
        self.assertEqual(picker.summarize("model/list", {"data":[]})["status"], "empty")
        self.assertEqual(picker.summarize("model/list", {})["status"], "error")


class TestProbe(unittest.IsolatedAsyncioTestCase):
    async def test_project_uses_owned_socket_symlink_and_redacts_config(self):
        from aiohttp import web

        requests = []

        async def handler(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                body = json.loads(msg.data)
                if "id" not in body:
                    continue
                if body["method"] == "config/read":
                    requests.append(body["params"])
                result = dict(status="connected", data=[{}], config=dict(
                    features=dict(omit_app_server_notification_media=True), token="private"))
                await ws.send_json(dict(id=body["id"], result=result))
                # A duplicate response must not overwrite a valid one.
                if body["method"] == "config/read":
                    await ws.send_json(dict(id=body["id"], error="private"))
            return ws

        with tempfile.TemporaryDirectory() as d:
            target = Path(d)/"daemon.sock"
            sock = Path(d)/"alias.sock"
            sock.symlink_to(target)
            app = web.Application()
            app.router.add_get("/", handler)
            runner = web.AppRunner(app, access_log=None)
            await runner.setup()
            try:
                await web.UnixSite(runner, str(target)).start()
                for project in (Path(d)/"private", None):
                    report = await picker.probe(sock, timeout=2, project=project)
                    self.assertIs(report["config/read"]["omit_notification_media"], True)
                    self.assertNotIn("private", json.dumps(report))
                    self.assertNotIn(d, json.dumps(report))
                self.assertEqual(requests, [{"includeLayers": False, "cwd": str(Path(d)/"private")},
                                            {"includeLayers": False}])
            finally:
                await runner.cleanup()

    def test_read_only_distinct_project_roots(self):
        with tempfile.TemporaryDirectory() as d:
            state = Path(d)/"state.sqlite"
            with self.assertRaises(OSError):
                picker.project_roots(state)
            self.assertFalse(state.exists())
            with contextlib.closing(sqlite3.connect(state)) as db:
                db.execute("create table threads (cwd, archived, history_mode)")
                db.executemany("insert into threads values (?,?,?)", [
                    ("a", 0, "paginated"), ("a", 0, "paginated"), ("b", 0, "paginated"),
                    ("old", 1, "paginated"), ("legacy", 0, "legacy")])
                db.commit()
            before = state.read_bytes()
            self.assertEqual(picker.project_roots(state), ["a", "b"])
            self.assertEqual(state.read_bytes(), before)
            alias = Path(d)/"symlink"
            alias.symlink_to(state)
            with self.assertRaises(OSError):
                picker.project_roots(alias)

    async def test_project_audit_scopes_and_deadline(self):
        from aiohttp import web

        seen = []
        default = True

        async def handler(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                body = json.loads(msg.data)
                if "id" not in body:
                    continue
                cwd = body.get("params", {}).get("cwd")
                flag = default
                if cwd is not None:
                    self.assertEqual(body["method"], "config/read")
                    self.assertIs(body["params"]["includeLayers"], False)
                    seen.append(cwd)
                    name = Path(cwd).name
                    if name == "timeout":
                        continue
                    if name == "error":
                        await ws.send_json(dict(id=body["id"], error="private"))
                        continue
                    flag = {"enabled": True, "disabled": False}.get(name)
                result = dict(status="connected", data=[{}], config=dict(
                    features=dict(omit_app_server_notification_media=flag), token="private"))
                await ws.send_json(dict(id=body["id"], result=result))
                if cwd is not None:
                    await ws.send_json(dict(id=body["id"], error="private"))
            return ws

        with tempfile.TemporaryDirectory() as d:
            sock = Path(d)/"daemon.sock"
            app = web.Application()
            app.router.add_get("/", handler)
            runner = web.AppRunner(app, access_log=None)
            await runner.setup()
            dirs = {}
            for name in ("enabled", "disabled", "unset", "error", "timeout"):
                (Path(d)/name).mkdir()
                dirs[name] = str(Path(d)/name)

            async def check(roots, status, deadline=3):
                report = await picker.probe(sock, timeout=deadline, roots=roots)
                self.assertNotIn("private", json.dumps(report))
                self.assertNotIn(d, json.dumps(report))
                self.assertEqual(report["project_media"]["status"], status)
                return report["project_media"]

            try:
                await web.UnixSite(runner, str(sock)).start()
                on = dirs["enabled"]
                data = await check([on], "ok")
                self.assertEqual(data["enabled"], 1)
                self.assertEqual(seen, [on])
                default = False
                await check([on], "mixed_or_off")
                default = True
                data = await check([on, dirs["disabled"], dirs["unset"]], "mixed_or_off")
                self.assertEqual((data["enabled"], data["disabled"], data["unset"]), (1, 1, 1))
                data = await check([dirs["error"], None, str(Path(d)/"missing"), "relative"], "incomplete")
                self.assertEqual((data["errors"], data["skipped"]), (1, 3))
                await check([], "incomplete")
                from unittest.mock import patch
                with patch.object(picker, "MAX_PROJECTS", 1):
                    data = await check([on, on], "incomplete")
                    self.assertTrue(data["truncated"])
                    self.assertEqual(data["enabled"], 1)
                await check([dirs["timeout"]], "timeout", deadline=0.4)
            finally:
                await runner.cleanup()

    def test_configuration_states(self):
        for value in (True, False, "yes", None):
            report = picker.summarize("config/read", {
                "config": {"features": {"omit_app_server_notification_media": value}}})
            self.assertIs(report["omit_notification_media"], value if type(value) is bool else None)
        self.assertEqual(picker.summarize("config/read", {"config": {"features": []}}),
                         {"status": "error"})

    async def test_partial_timeout(self):
        from aiohttp import web

        async def handler(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                body = json.loads(msg.data)
                if "id" not in body or body["method"] == "config/read":
                    continue
                await ws.send_json(dict(id=body["id"], result=dict(status="connected",
                    data=[dict(id="private", isDefault=True)], secret="private")))
            return ws

        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/"fake.sock"
            app = web.Application()
            app.router.add_get("/", handler)
            runner = web.AppRunner(app)
            await runner.setup()
            try:
                await web.UnixSite(runner, str(path)).start()
                report = await picker.probe(path, timeout=1)
                self.assertEqual(report["config/read"]["status"], "timeout")
                self.assertEqual(report["model/list"]["count"], 1)
                self.assertNotIn("private", str(report))
            finally:
                await runner.cleanup()


if __name__ == "__main__":
    unittest.main()
