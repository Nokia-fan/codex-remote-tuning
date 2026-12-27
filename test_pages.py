"""Read-only diagnostics against synthetic log databases only."""
from pathlib import Path
import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pages as p


def load(key, ms=9):
    return f"{p.LOAD} request_id={key} duration_ms={ms}"


def write(key, n=128, status="success"):
    return (f'{p.WRITE} request_id="{key}" wire_bytes={n} '
            f'prepare_ms=3 write_ms=1 outcome={status}')


class LogTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.path = self.root/"logs_2.sqlite"
        self.make_log()

    def make_log(self, process=True):
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            self.create_schema(db, process)

    @staticmethod
    def create_schema(db, process=True):
        extra = ", process_uuid TEXT" if process else ""
        db.execute("CREATE TABLE logs(id INTEGER PRIMARY KEY, ts INTEGER, "
                   "ts_nanos INTEGER, target TEXT, level TEXT, feedback_log_body TEXT" + extra + ")")
        db.execute("CREATE INDEX by_time ON logs(ts, ts_nanos, id)")

    def row(self, t, target, body, level="DEBUG", ns=0, process="private-process"):
        data = [None, t, ns, target, level, body]
        if process is not None:
            data.append(process)
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            db.execute("INSERT INTO logs VALUES (" + ",".join("?" * len(data)) + ")", data)
            db.commit()

    def test_alerts_do_not_require_a_page(self):
        self.row(60, p.ROUTER, p.FULL + ": private-device", "WARN")
        self.row(61, p.ROUTER, "unrelated error", "ERROR")
        self.row(62, p.ROUTER, p.FULL, "INFO")
        self.row(63, "other", p.FULL, "ERROR")
        self.row(64, p.LIFECYCLE, p.RESUME + " private-device")
        self.row(65, p.RETRY, "private-turn", "WARN")
        self.row(65, "codex_models_manager::manager", "private-model", "ERROR")
        self.row(66, p.TRANSPORT, "private-warning", "WARN")
        a = p.snapshot(self.root, 60, 120)
        self.assertEqual(a["retained"], 0)
        for key in ("transport_warnings", "queue_disconnects", "catalog_warnings",
                    "model_retries", "resume_events"):
            self.assertEqual(a[key], 1)
        self.assertNotIn("private", json.dumps(a))

    def test_two_warnings_one_recovery_across_minutes(self):
        self.row(58, p.TRANSPORT, p.WS_CLOSE, "WARN", ns=900_000_000)
        self.row(59, p.TRANSPORT, p.WS_STOP, "WARN")
        self.row(62, p.TRANSPORT, p.WS_UP + " private-url", "INFO", ns=25_000_000)
        a = p.snapshot(self.root, 0, 90, True)
        self.assertEqual((a["transport_warnings"], a["queue_disconnects"]), (2, 0))
        self.assertEqual((a["ws_reader_disconnects"], a["ws_close_frames"]), (1, 1))
        self.assertEqual((a["ws_writer_stops"], a["ws_connected"]), (1, 1))
        self.assertEqual((a["ws_recoveries"], a["max_ws_recovery_ms"]), (1, 3125))
        first, last = a["minutes"].values()
        self.assertEqual((first["ws_close_frames"], first["ws_recoveries"]), (1, 0))
        self.assertEqual((last["ws_close_frames"], last["ws_recoveries"]), (0, 1))
        self.assertNotIn("private", json.dumps(a))
        with patch.object(p.time, "time", return_value=90):
            self.assertEqual(p.history(self.root), ([], 2))

    def test_transport_classification_and_unknown_error(self):
        for i, msg in enumerate([p.WS_IDLE, p.WS_PONG, p.WS_READER + "private reason"]):
            self.row(i*20, p.TRANSPORT, msg, "ERROR")
            self.row(i*20+1, p.TRANSPORT, p.WS_UP, "INFO")
        self.row(44, p.TRANSPORT, "private " + p.WS_UP, "INFO")
        self.row(45, p.TRANSPORT, p.WS_PONG, "DEBUG")
        self.row(46, p.TRANSPORT, "private warning", "WARN")
        a = p.snapshot(self.root, 0, 50)
        self.assertEqual((a["transport_warnings"], a["ws_reader_disconnects"]), (4, 3))
        self.assertEqual((a["ws_idle_timeouts"], a["ws_pong_timeouts"]), (1, 1))
        self.assertEqual((a["ws_close_frames"], a["ws_writer_stops"]), (0, 0))
        self.assertEqual((a["ws_recoveries"], a["ws_connected"]), (3, 3))

    def test_sql_restricts_remote_transport_fields(self):
        self.row(10, p.TRANSPORT, p.WS_READER + "private-error", "WARN")
        self.row(11, p.TRANSPORT, p.WS_UP + " private-url private-id", "INFO")
        report = p.Report()
        with p.database(self.root) as db, patch.object(report, "add", wraps=report.add) as add:
            p.read_events(db, report, 0, 20)
            self.assertEqual([c.args[-1] for c in add.call_args_list], [p.WS_READER, p.WS_UP])

    def test_no_pair_for_missing_process(self):
        self.path.unlink()
        self.make_log(False)
        self.row(1, p.TRANSPORT, p.WS_CLOSE, "WARN", process=None)
        self.row(2, p.TRANSPORT, p.WS_UP, "INFO", process=None)
        result = p.snapshot(self.root, 0, 5)
        self.assertEqual((result["ws_close_frames"], result["ws_connected"]), (1, 1))
        self.assertEqual(result["ws_recoveries"], 0)
        self.assertIsNone(result["max_ws_recovery_ms"])

    def test_unrelated_or_ambiguous_disconnects_are_not_paired(self):
        self.row(1, p.TRANSPORT, p.WS_CLOSE, "WARN")
        self.row(2, p.TRANSPORT, p.WS_UP, "INFO", process="different")
        self.row(3, p.TRANSPORT, p.WS_PONG, "WARN")
        self.row(4, p.TRANSPORT, p.WS_UP, "INFO")
        self.row(5, p.TRANSPORT, p.WS_IDLE, "WARN")
        self.row(186, p.TRANSPORT, p.WS_UP, "INFO")
        self.row(187, p.TRANSPORT, p.WS_STOP, "WARN")
        self.row(188, p.TRANSPORT, p.WS_UP, "INFO")
        result = p.snapshot(self.root, 0, 200)
        self.assertEqual((result["ws_reader_disconnects"], result["ws_connected"]), (3, 4))
        self.assertEqual(result["ws_recoveries"], 0)
        self.assertIsNone(result["max_ws_recovery_ms"])

    def test_connection_start_and_incremental_recovery(self):
        report = p.Report()
        self.row(2, p.TRANSPORT, p.WS_UP, "INFO")
        self.row(4, p.TRANSPORT, p.WS_CLOSE, "WARN")
        with p.database(self.root) as db:
            p.read_events(db, report, 0, 5, 0)
        self.row(5, p.TRANSPORT, p.WS_UP, "INFO")
        with p.database(self.root) as db:
            p.read_events(db, report, 0, 10, 2)
        a = report.result(10)
        self.assertEqual((a["ws_connected"], a["ws_recoveries"]), (2, 1))
        self.assertEqual(a["max_ws_recovery_ms"], 1000)

    def test_snapshot_includes_nonpositive_ids(self):
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            db.executemany("INSERT INTO logs VALUES (?, 60, 0, ?, 'WARN', ?, NULL)",
                           [(key, p.ROUTER, p.FULL) for key in (-1, 0, 1)])
            db.commit()
            report = p.Report()
            p.read_events(db, report, 60, 61, after=0)
            self.assertEqual(report.total["queue_disconnects"], 1)
        self.assertEqual(p.snapshot(self.root, 60, 61)["queue_disconnects"], 3)

    def test_by_minute_and_burst(self):
        for t, method in [(59, "item/agentMessage/delta"), (60, "item/agentMessage/delta"),
                          (60, "item/commandExecution/outputDelta"), (60, "item/completed")]:
            self.row(t, p.OUTGOING, "prefix " + p.NOTICE + method + " private")
        self.row(58, p.PROCESSOR, load("private"))
        self.row(60, p.TRANSPORT, write("private"))
        self.row(61, p.ROUTER, p.FULL, "WARN")
        before = self.path.read_bytes()
        a = p.snapshot(self.root, 58, 61, True)
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual(a["peak_notifications_per_second"], 3)
        self.assertEqual(a["notifications"], 4)
        self.assertEqual((a["text_deltas"], a["command_deltas"]), (2, 1))
        self.assertEqual(a["slow_pages"], 1)
        self.assertEqual(a["max_read_ms"], 9)
        self.assertEqual((a["max_prepare_ms"], a["max_write_ms"]), (3, 1))
        self.assertEqual(a["queue_disconnects"], 0)
        self.assertEqual(a["minutes"]["1970-01-01T00:01Z"]["matched"], 1)
        self.assertNotIn("private", json.dumps(a))

    def test_reused_request_numbers_and_clock_changes(self):
        for t in (1, 2):
            self.row(t, p.PROCESSOR, load("same"))
        self.row(3, p.TRANSPORT, write("same"))
        self.row(4, p.PROCESSOR, load("key"))
        self.row(5, p.TRANSPORT, write("key"), process="different")
        self.row(6, p.TRANSPORT, write("key", status="failed"))
        self.row(7, p.PROCESSOR, load("old"))
        self.row(200, p.TRANSPORT, write("old"))
        self.row(201, p.TRANSPORT, p.WRITE+" wire_bytes=missing")
        a = p.snapshot(self.root, 1, 202)
        self.assertEqual((a["retained"], a["successful_writes"], a["matched"]), (4, 3, 1))
        self.assertEqual((a["ambiguous_reads"], a["unparsed"]), (1, 1))
        self.assertEqual(a["max_after_read_ms"], 2000)

    def test_disconnect_uses_complete_seconds_across_minute_boundary(self):
        for sec in (50, 51, 58, 61, 62):
            self.row(sec, p.OUTGOING, p.NOTICE+"item/agentMessage/delta")
        self.row(60, p.OUTGOING, p.NOTICE+"item/commandExecution/outputDelta")
        for sec in (61, 89, 130):
            self.row(sec, p.ROUTER, p.FULL, "WARN")
        result = p.snapshot(self.root, 45, 145, True)
        self.assertEqual(result["queue_disconnects"], 3)
        expected = dict(span_seconds=10, notifications=3, text_deltas=2,
                        command_deltas=1, disconnect_second_notifications=1)
        self.assertEqual(result["busiest_before_disconnect"], expected)
        self.assertEqual(result["minutes"]["1970-01-01T00:01Z"]["busiest_before_disconnect"],
                         expected)
        self.assertIsNone(result["minutes"]["1970-01-01T00:00Z"]["busiest_before_disconnect"])
        short = p.snapshot(self.root, 59, 62)["busiest_before_disconnect"]
        self.assertEqual((short["span_seconds"], short["notifications"]), (2, 1))

    def test_before_prepare_uses_durations_from_the_same_page(self):
        self.row(10, p.PROCESSOR, load("large"))
        self.row(11, p.PROCESSOR, load("small"))
        self.row(13, p.TRANSPORT, write("small", 65536))
        self.row(15, p.TRANSPORT, write("large", 65537).replace("prepare_ms=3", "prepare_ms=4600"))
        self.row(16, p.PROCESSOR, load("invalid"))
        self.row(16, p.TRANSPORT, write("invalid"))
        self.row(17, p.PROCESSOR, load("missing"))
        self.row(18, p.TRANSPORT, write("missing").replace("prepare_ms=3", ""))
        result = p.snapshot(self.root, 10, 20)
        self.assertEqual((result["slow_pages"], result["slow_small_pages"]), (2, 1))
        self.assertEqual((result["max_after_read_ms"], result["max_before_prepare_ms"]),
                         (5000, 1996))
        self.assertEqual(result["before_prepare_samples"], 2)

    def test_failed_incremental_batch_retries_without_double_counting(self):
        self.row(10, p.ROUTER, p.FULL, "WARN")
        self.row(11, p.ROUTER, p.FULL, "WARN")
        report = p.Report()

        class Broken:
            def execute(self, query, *args):
                cursor = db.execute(query, *args)
                if query.startswith("PRAGMA"):
                    return cursor
                self.cursor = cursor
                return self

            def fetchall(self):
                self.cursor.fetchone()
                raise sqlite3.OperationalError("synthetic read error")

        with p.database(self.root) as db:
            with self.assertRaises(sqlite3.Error):
                p.read_events(Broken(), report, 10, 20, after=0)
            self.assertEqual(report.total["queue_disconnects"], 0)
            p.read_events(db, report, 10, 20, after=0)
        self.assertEqual(report.total["queue_disconnects"], 2)
        self.assertEqual(report.polls, 1)

    def test_sustained_notifications_match_one_pass(self):
        """Ten simulated minutes, 200 notifications/s, shared request IDs across processes."""
        def batch(start):
            for t in range(start, start+2):
                process = f"private-{t % 8}"
                yield t, 1, p.PROCESSOR, "DEBUG", load(t//8), process
                if t >= 3:
                    size = 1024 if t % 5 else 100000
                    yield t, 2, p.TRANSPORT, "DEBUG", write((t-3)//8, size), f"private-{(t-3) % 8}"
                if t in (31, 60, 101, 382, 541):
                    yield t, 3, p.ROUTER, "WARN", p.FULL, process
                yield t, 4, p.ROUTER, "WARN", "dropping message for disconnected connection", process
                for n in range(200):
                    kind = "item/agentMessage/delta" if n < 180 else "item/commandExecution/outputDelta"
                    yield t, 5+n, p.OUTGOING, "DEBUG", p.NOTICE+kind, process

        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            self.create_schema(db)
            watch, once = p.Report(True, 0), p.Report(True, 0)
            last = 0
            for start in range(0, 600, 2):
                db.executemany("INSERT INTO logs VALUES(NULL,?,?,?,?,?,?)", batch(start))
                p.read_events(db, watch, 0, start+2, last)
                last = db.execute("SELECT max(id) FROM logs").fetchone()[0]
            p.read_events(db, once, 0, 600)
        actual, expected = watch.result(600), once.result(600)
        self.assertEqual((actual.pop("polls"), expected.pop("polls")), (300, 1))
        self.assertEqual(actual, expected)
        self.assertEqual((actual["notifications"], actual["peak_notifications_per_second"]),
                         (120000, 200))
        self.assertEqual((actual["matched"], actual["slow_pages"], actual["slow_small_pages"]),
                         (597, 597, 478))
        self.assertEqual(actual["max_before_prepare_ms"], 2996)
        self.assertEqual(actual["queue_disconnects"], 5)
        self.assertEqual(actual["busiest_before_disconnect"],
                         dict(span_seconds=10, notifications=2000, text_deltas=1800,
                              command_deltas=200, disconnect_second_notifications=200))
        self.assertNotIn("private", json.dumps(actual))

    def test_watch_interrupt_retains_partial_counts(self):
        clock = [100]

        def tick(seconds):
            clock[0] += seconds
            if clock[0] == 102:
                self.row(102, p.ROUTER, p.FULL, "WARN")
            else:
                raise KeyboardInterrupt

        with patch.object(p.time, "time", side_effect=lambda: clock[0]), \
                patch.object(p.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(p.time, "sleep", side_effect=tick):
            report = p.watch(self.root, 6)
        self.assertTrue(report["interrupted"])
        self.assertEqual((report["polls"], report["queue_disconnects"]), (1, 1))

    def test_submillisecond_rounding_and_no_process_column(self):
        self.path.unlink()
        self.make_log(False)
        self.row(4, p.PROCESSOR, load("id"), ns=1, process=None)
        self.row(6, p.TRANSPORT, write("id"), process=None)
        a = p.snapshot(self.root, 1, 10)
        self.assertEqual((a["max_after_read_ms"], a["slow_pages"]), (1999, 0))

    def test_missing_does_not_create_file(self):
        self.path.unlink()
        with self.assertRaises(sqlite3.Error):
            p.snapshot(self.root, 1, 50)
        self.assertFalse(self.path.exists())

    def test_time_zone_and_exclusive_end(self):
        self.row(60, p.ROUTER, p.FULL, "WARN")
        self.row(120, p.ROUTER, p.FULL, "WARN")
        argv = ["pages.py", "--at", "1970-01-01T05:31:00+05:30", "--minutes", "1"]
        output = io.StringIO()
        with patch.object(sys, "argv", argv), patch.object(p, "ROOT", self.root), \
                contextlib.redirect_stdout(output):
            self.assertEqual(p.main(), 0)
        self.assertEqual(json.loads(output.getvalue())["queue_disconnects"], 1)

    def test_watch_filters_old_rows_and_pairs_across_polls(self):
        self.row(100, p.ROUTER, p.FULL, "WARN")
        clock = [100]

        def tick(seconds):
            clock[0] += seconds
            if clock[0] == 102:
                self.row(102, p.PROCESSOR, load("private"))
            if clock[0] == 104:
                self.row(104, p.TRANSPORT, write("private"))

        with patch.object(p.time, "time", side_effect=lambda: clock[0]), \
                patch.object(p.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(p.time, "sleep", side_effect=tick):
            report = p.watch(self.root, 6)
        self.assertEqual((report["polls"], report["matched"], report["queue_disconnects"]), (3, 1, 0))
        self.assertEqual(report["slow_pages"], 1)
        self.assertNotIn("minutes", report)

    def test_watch_marks_replacement_and_drops_old_pair(self):
        clock = [100]

        def tick(seconds):
            clock[0] += seconds
            if clock[0] == 102:
                self.row(102, p.PROCESSOR, load("key"))
            if clock[0] == 104:
                os.rename(self.path, self.root/"previous")
                self.make_log()
                self.row(104, p.TRANSPORT, write("key"))

        with patch.object(p.time, "time", side_effect=lambda: clock[0]), \
                patch.object(p.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(p.time, "sleep", side_effect=tick):
            result = p.watch(self.root, 4)
        self.assertEqual((result["log_resets"], result["retained"], result["matched"]), (1, 1, 0))


if __name__ == "__main__":
    unittest.main()
