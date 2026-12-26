import asyncio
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
