"""Synthetic tests for the combined watcher, with no real probes or log reads."""

import contextlib
import io
import json
from pathlib import Path
import signal
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import watch


def pressure(status="ok", *, visible=2, poll_errors=0):
    result = dict(polls=2, poll_errors=poll_errors, visible_samples=visible, peak_sockets=2,
                  high_samples=1, multiple_high_samples=0, longest_high_run=1,
                  peak_sendq_bytes=262144, peak_total_sendq_bytes=262144)
    group = dict(result, longest_same_socket_high_run=1)
    return dict(result, status=status, threshold_bytes=131072, split_at_start={
        "at_start": group.copy(), "first_seen_later": group.copy(), "identity_error_samples": 0})


def pages(*, errors=0, resets=0):
    return dict(mode="watch", polls=1, poll_errors=errors, log_resets=resets,
                retained=2, matched=2, slow_pages=1, max_after_read_ms=2350,
                queue_disconnects=1, ws_reader_disconnects=2)


def result(tcp, logs, *, tcp_exit=0, pages_exit=0, by_minute=False, interrupted=False):
    return watch.summarize({"tcp": (tcp, tcp_exit, None), "pages": (logs, pages_exit, None)},
                           2, by_minute, interrupted)


def process(pid, payload):
    job = Mock(pid=pid, returncode=0)
    job.communicate.return_value = json.dumps(payload).encode(), None
    return job


class CombinedWatch(unittest.TestCase):
    def test_summary_contains_only_allowed_metrics_and_states(self):
        tcp, logs = pressure(), pages()
        tcp.update(path="PRIVATE", pid=43215678, port=53322, address="127.0.0.1")
        tcp["split_at_start"]["at_start"].update(cookie="deadbeef", peak_sendq_bytes="PRIVATE")
        logs.update(error="PRIVATE", request_id="PRIVATE", max_after_read_ms=True)
        report, code = result(tcp, logs)
        encoded = json.dumps(report)
        for secret in ("PRIVATE", "43215678", "53322", "127.0.0.1", "deadbeef", "request_id", "path"):
            self.assertNotIn(secret, encoded)
        self.assertEqual(code, 1)
        self.assertEqual(report["status"], "partial")
        self.assertNotIn("minutes", report)
        self.assertEqual(report["tcp"]["split_at_start"]["at_start"]["longest_same_socket_high_run"], 1)
        self.assertEqual(report["pages"]["slow_pages"], 1)
        self.assertNotIn("max_after_read_ms", report["pages"])

    def test_utc_minute_join_includes_one_sided_rows(self):
        a, b, c = (f"2030-01-01T00:0{i}Z" for i in range(3))
        tcp, logs = pressure(), pages()
        tcp["minutes"] = {a: tcp.copy(), b: tcp.copy(), "2030-99-99T00:09Z": tcp.copy()}
        logs["minutes"] = {b: logs.copy(), c: logs.copy(), "PRIVATE": logs.copy()}
        report, code = result(tcp, logs, by_minute=True)
        self.assertEqual(code, 0)
        self.assertEqual(tuple(report["minutes"]), (a, b, c))
        self.assertIsNone(report["minutes"][a]["pages"])
        self.assertIsNone(report["minutes"][c]["tcp"])
        aligned = report["minutes"][b]
        self.assertEqual(aligned["tcp"]["split_at_start"]["first_seen_later"]["high_samples"], 1)
        self.assertEqual(aligned["pages"]["queue_disconnects"], 1)
        self.assertEqual(aligned["pages"]["ws_reader_disconnects"], 2)
        self.assertEqual(aligned["pages"]["max_after_read_ms"], 2350)

    def test_independent_failure_preserves_the_other_probe(self):
        empty_logs = {"status": "logs_unavailable"}
        report, code = result(pressure(), empty_logs, pages_exit=2)
        self.assertEqual((report["status"], code), ("partial", 1))
        self.assertEqual(report["pages"]["status"], "logs_unavailable")
        self.assertEqual(report["tcp"]["peak_sendq_bytes"], 262144)
        report, code = result({"status": "ss_unavailable"}, pages(), tcp_exit=2)
        self.assertEqual((report["status"], code), ("partial", 1))
        self.assertEqual(report["tcp"]["status"], "ss_unavailable")
        self.assertEqual(report["pages"]["max_after_read_ms"], 2350)
        report, code = result({"status": "ss_unavailable"}, empty_logs, tcp_exit=2, pages_exit=2)
        self.assertEqual((report["status"], code), ("unavailable", 2))

    def test_empty_visibility_and_polling_gaps_have_distinct_statuses(self):
        report, code = result(pressure("no_visible_sockets", visible=0), pages(), tcp_exit=1)
        self.assertEqual((report["status"], code), ("no_visible_sockets", 1))
        report, code = result(pressure("partial"), pages(errors=1, resets=1), tcp_exit=1, pages_exit=1)
        self.assertEqual((report["status"], code), ("partial", 1))
        self.assertEqual(report["tcp"]["status"], "partial")
        self.assertEqual(report["pages"]["status"], "partial")
        self.assertEqual(report["pages"]["log_resets"], 1)

    def test_unexpected_exit_and_interruption(self):
        report, code = result({}, pages(), tcp_exit=-signal.SIGKILL)
        self.assertEqual((report["status"], code), ("partial", 1))
        self.assertEqual(report["tcp"]["exit_code"], -signal.SIGKILL)
        self.assertEqual(report["tcp"]["error"], "unexpected_exit")
        for interrupted, logs in ((True, pages()), (False, dict(pages(), interrupted=True))):
            report, code = result(pressure(), logs, interrupted=interrupted)
            self.assertTrue(report["interrupted"])
            self.assertEqual((report["status"], code), ("interrupted", 130))

    def test_collect_starts_both_and_uses_only_sibling_scripts(self):
        jobs = [process(100, pressure()), process(101, pages())]
        first = jobs[0].communicate.return_value

        def read_first(**kwargs):
            self.assertEqual(spawn.call_count, 2)
            return first

        jobs[0].communicate.side_effect = read_first
        with patch.object(watch.subprocess, "Popen", side_effect=jobs) as spawn:
            outcomes, interrupted = watch.collect(49157, 43215678, 2, True)
        self.assertFalse(interrupted)
        self.assertEqual(outcomes["tcp"], (pressure(), 0, None))
        self.assertEqual(outcomes["pages"], (pages(), 0, None))
        tcp, logs = [call.args[0] for call in spawn.call_args_list]
        self.assertEqual(Path(tcp[2]), watch.DIRECTORY / "pressure.py")
        self.assertEqual(Path(logs[2]), watch.DIRECTORY / "pages.py")
        self.assertEqual(tcp[3:], ["--port", "49157", "--split-at-start", "--pid", "43215678",
                                   "--watch-seconds", "2", "--by-minute"])
        self.assertEqual(logs[3:], ["--watch-seconds", "2", "--by-minute"])
        self.assertTrue(all(call.kwargs["start_new_session"] for call in spawn.call_args_list))

    def test_timeout_uses_graceful_then_forced_process_group_cleanup(self):
        jobs = [process(100, pressure()), process(101, pages())]
        jobs[1].communicate.side_effect = subprocess.TimeoutExpired("PRIVATE", 1)
        jobs[1].returncode = -signal.SIGKILL
        with patch.object(watch.subprocess, "Popen", side_effect=jobs), \
                patch.object(watch.time, "monotonic", side_effect=[0, 10, 10, 10, 11, 11]), \
                patch.object(watch.os, "killpg") as send:
            outcomes, interrupted = watch.collect(49157, None, 2, False)
        self.assertFalse(interrupted)
        self.assertEqual(outcomes["tcp"], (pressure(), 0, "timeout"))
        self.assertEqual(outcomes["pages"], ({}, -signal.SIGKILL, "timeout"))
        self.assertEqual([call.args for call in send.call_args_list], [
            (100, signal.SIGINT), (101, signal.SIGINT), (101, signal.SIGKILL)])
        jobs[1].wait.assert_called_once()
        jobs[1].stdout.close.assert_called_once()

    def test_launch_failure_is_local_to_one_probe(self):
        with patch.object(watch.subprocess, "Popen", side_effect=[OSError("PRIVATE"), process(101, pages())]):
            outcomes, interrupted = watch.collect(49157, None, 2, False)
        report, code = watch.summarize(outcomes, 2, False, interrupted)
        self.assertEqual((report["status"], code), ("partial", 1))
        self.assertEqual(report["tcp"]["error"], "launch_failed")
        self.assertEqual(report["pages"]["queue_disconnects"], 1)
        self.assertNotIn("PRIVATE", json.dumps(report))

    def test_cli_defaults_and_validation(self):
        outcomes = {"tcp": (dict(pressure(), polls=90), 0, None), "pages": (pages(), 0, None)}
        output = io.StringIO()
        with patch.object(sys, "argv", ["watch.py", "--port", "49157"]), \
                patch.object(watch, "collect", return_value=(outcomes, False)) as collect, \
                contextlib.redirect_stdout(output):
            self.assertEqual(watch.main(), 0)
        collect.assert_called_once_with(49157, None, 90, False)
        self.assertEqual(json.loads(output.getvalue())["requested_seconds"], 90)
        for args in ([], ["--port", "0"], ["--port", "65536"], ["--port", "80", "--pid", "0"],
                     ["--port", "80", "--watch-seconds", "0"], ["--port", "80", "--watch-seconds", "3601"]):
            with patch.object(sys, "argv", ["watch.py", *args]), \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                watch.main()
            self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
