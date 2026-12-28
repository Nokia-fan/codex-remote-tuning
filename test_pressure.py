"""Synthetic socket metadata only. No sockets, live processes or network access required."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pressure as p

PEER = b"127.0.0.1:3322"


def line(size, name="codex", pid=100, port=3322, cookie=None):
    details = "" if cookie is None else f" uid:1000 ino:4242 sk:{cookie} cgroup:/PRIVATE-CGROUP <->"
    return (f'0    {size} 127.0.0.1:60000 127.0.0.1:{port} '
            f'users:(("{name}",pid={pid},fd=42)){details}\n').encode()


def watch_rows(samples, *, seconds=None, clock=None, by_minute=False):
    if seconds is None:
        seconds = len(samples)
    if clock is None:
        clock = [0] + [tick for tick in range(seconds) for _ in range(2)]
    start = p.dt.datetime(2030, 1, 1, 23, 59, 58, tzinfo=p.dt.timezone.utc)
    times = [start + p.dt.timedelta(seconds=tick) for tick in range(seconds)]
    responses = [row if isinstance(row, Exception) else subprocess.CompletedProcess([], 0, row)
                 for row in samples]
    with patch.object(p.time, "monotonic", side_effect=clock), \
            patch.object(p.dt, "datetime", wraps=p.dt.datetime) as wall_clock, \
            patch.object(p.subprocess, "run", side_effect=responses):
        wall_clock.now.side_effect = times
        return p.watch("ss", 3322, None, seconds, by_minute, split_at_start=True)


class Pressure(unittest.TestCase):
    def test_owner_and_endpoint(self):
        rows = line(10) + line(20, pid=101) + line(30, name="mycodex")
        rows += line(40, port=8080) + b"0 10 127.0.0.1:60001 127.0.0.1:3322\n"
        self.assertEqual(p.parse(rows, PEER, None), [10, 20])
        self.assertEqual(p.parse(rows, PEER, 100), [10])
        self.assertEqual(p.parse(rows, PEER, 1), [])
        self.assertEqual(p.parse(b"", PEER, None), [])

    def test_multiple_owners_count_socket_once(self):
        row = line(51).replace(b'))', b'),("codex",pid=101,fd=11))')
        self.assertEqual(p.parse(row, PEER, 101), [51])
        self.assertEqual(p.parse(row, PEER, None), [51])

    def test_malformed(self):
        for row in [b"bad", line(-1), line(10**30), line("2K")]:
            with self.assertRaises(ValueError):
                p.parse(row, PEER, None)

    def test_same_peer_only(self):
        with patch.object(p.subprocess, "run") as run:
            run.return_value.stdout = line(35)
            self.assertEqual(p.snapshot("/usr/bin/ss", 3322, None), [35])
            cmd = run.call_args.args[0]
            self.assertEqual(cmd[-4:], ["state", "established", "dst", PEER.decode()])
            self.assertNotIn("e", cmd[1])
            self.assertTrue(run.call_args.kwargs["check"])
            self.assertLessEqual(run.call_args.kwargs["timeout"], 2)
            run.return_value.stdout = line(35, cookie="A01")
            self.assertEqual(p.snapshot("/usr/bin/ss", 3322, None, split_at_start=True), [(0xA01, 35)])
            self.assertIn("e", run.call_args.args[0][1])

    def test_sample_and_gap_counts(self):
        counts = p.Counts()
        high = p.LIMIT
        for tick, values in enumerate([[0], [high], [high, high + 1], None, [high], [], [high - 1]]):
            counts.add(values, tick)
        stats = counts.result()
        self.assertEqual(stats, dict(polls=7, poll_errors=1, visible_samples=5,
            peak_sockets=2, high_samples=3, multiple_high_samples=1,
            longest_high_run=2, peak_sendq_bytes=high+1, peak_total_sendq_bytes=2*high+1))

    def test_missing_sample_breaks_run(self):
        counts = p.Counts()
        for tick in (0, 1, 3, 4, 5):
            counts.add([p.LIMIT], tick)
        self.assertEqual(counts.result()["longest_high_run"], 3)

    def test_no_visibility_is_unknown(self):
        with patch.object(p, "snapshot", return_value=[]):
            report = p.watch("ss", 3322, None, 1, False)
        self.assertEqual(report["status"], "no_visible_sockets")
        self.assertIsNone(report["peak_sendq_bytes"])
        self.assertIsNone(report["peak_total_sendq_bytes"])
        self.assertNotIn("minutes", report)
        self.assertNotIn("split_at_start", report)

    def test_split_rotation_and_utc_minute_share_the_baseline(self):
        high = p.LIMIT
        report = watch_rows([
            line(high + 1, cookie="AA") + line(0, cookie="B0"),
            line(0, cookie="aa") + line(high + 2, cookie="b0") + line(high + 3, cookie="C0"),
            line(high + 4, cookie="00B0") + line(high + 5, cookie="c0"),
            line(high + 6, cookie="D0"),
            line(0, cookie="AA") + line(high + 7, cookie="d0"),
            line(0, cookie="D0"),
        ], by_minute=True)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["visible_samples"], 6)
        self.assertEqual(report["peak_total_sendq_bytes"], 2 * high + 9)
        split = report["split_at_start"]
        self.assertEqual(split["identity_error_samples"], 0)
        self.assertEqual(split["at_start"], dict(
            polls=6, poll_errors=0, visible_samples=4, peak_sockets=2, high_samples=3,
            multiple_high_samples=0, longest_high_run=3, longest_same_socket_high_run=2,
            peak_sendq_bytes=high + 4, peak_total_sendq_bytes=high + 4))
        self.assertEqual(split["first_seen_later"], dict(
            polls=6, poll_errors=0, visible_samples=5, peak_sockets=1, high_samples=4,
            multiple_high_samples=0, longest_high_run=4, longest_same_socket_high_run=2,
            peak_sendq_bytes=high + 7, peak_total_sendq_bytes=high + 7))
        before = report["minutes"]["2030-01-01T23:59Z"]["split_at_start"]
        after = report["minutes"]["2030-01-02T00:00Z"]["split_at_start"]
        self.assertEqual(before["at_start"]["longest_same_socket_high_run"], 1)
        self.assertEqual(after["at_start"]["longest_same_socket_high_run"], 1)
        self.assertEqual(after["first_seen_later"]["high_samples"], 3)

    def test_empty_first_sample_starts_split(self):
        report = watch_rows([b"", line(p.LIMIT, cookie="a")])
        split = report["split_at_start"]
        self.assertEqual(report["status"], "ok")
        self.assertEqual(split["at_start"]["visible_samples"], 0)
        self.assertIsNone(split["at_start"]["peak_sendq_bytes"])
        self.assertEqual(split["first_seen_later"]["high_samples"], 1)

    def test_identity_errors_preserve_aggregate_and_break_split_runs(self):
        high = p.LIMIT
        report = watch_rows([
            line(high),
            line(high, cookie="A"),
            line(high, cookie="A") + line(high, cookie="000a"),
            line(high, cookie="A"),
            subprocess.TimeoutExpired("PRIVATE", 1),
            line(high, cookie="A"),
        ], by_minute=True)
        split = report["split_at_start"]
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["poll_errors"], 1)
        self.assertEqual(report["high_samples"], 5)
        self.assertEqual(report["multiple_high_samples"], 1)
        self.assertEqual(split["identity_error_samples"], 2)
        self.assertEqual(split["at_start"]["poll_errors"], 3)
        self.assertEqual(split["at_start"]["high_samples"], 3)
        self.assertEqual(split["at_start"]["longest_same_socket_high_run"], 1)
        self.assertEqual(split["first_seen_later"]["visible_samples"], 0)
        for minute in report["minutes"].values():
            self.assertEqual(minute["split_at_start"]["identity_error_samples"], 1)

    def test_invalid_or_ambiguous_cookie_is_an_identity_error(self):
        for cookie in ["", "g", "0", "ffffffffffffffff", "1234567890abcdef1", "a sk:b"]:
            with self.subTest(cookie=cookie):
                report = watch_rows([line(p.LIMIT, cookie=cookie)])
                self.assertEqual(report["status"], "partial")
                self.assertEqual(report["high_samples"], 1)
                self.assertEqual(report["split_at_start"]["identity_error_samples"], 1)

    def test_missing_or_low_socket_breaks_its_run(self):
        high = p.LIMIT
        report = watch_rows([
            line(high, cookie="a") + line(high, cookie="b"),
            line(high, cookie="b"),
            line(high, cookie="a") + line(high, cookie="b"),
            line(high, cookie="a") + line(high - 1, cookie="b"),
            line(high, cookie="b"),
            line(high, cookie="b"),
        ])
        group = report["split_at_start"]["at_start"]
        self.assertEqual(group["longest_high_run"], 6)
        self.assertEqual(group["longest_same_socket_high_run"], 3)

    def test_skipped_sample_breaks_split_run_even_with_short_tick_gap(self):
        row = line(p.LIMIT, cookie="a")
        report = watch_rows([row, row, row], seconds=4, clock=[0, 0, 0.9, 2, 2, 2, 3, 3])
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["polls"], 3)
        group = report["split_at_start"]["at_start"]
        self.assertEqual(group["longest_high_run"], 2)
        self.assertEqual(group["longest_same_socket_high_run"], 2)

    def test_partial_samples_and_utc(self):
        with patch.object(p.time, "monotonic", side_effect=[0, 0, 0, 1, 1, 2, 2]), \
                patch.object(p, "snapshot", side_effect=[[0], ValueError("PRIVATE"), [200000]]):
            report = p.watch("ss", 3322, None, 3, True)
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["poll_errors"], 1)
        self.assertEqual(report["visible_samples"], 2)
        self.assertTrue(all(k.endswith("Z") for k in report["minutes"]))
        self.assertEqual(sum(m["polls"] for m in report["minutes"].values()), 3)
        self.assertNotIn("PRIVATE", json.dumps(report))

    def test_interrupted(self):
        with patch.object(p, "snapshot", side_effect=KeyboardInterrupt()):
            report = p.watch("ss", 3322, None, 1, False)
        self.assertTrue(report["interrupted"])
        self.assertEqual(report["polls"], 0)
        self.assertNotEqual(report["status"], "ok")

    def test_cli_no_sensitive_identifiers(self):
        cli = ["pressure.py", "--port", "3322", "--watch-seconds", "1", "--pid", "12345", "--split-at-start"]
        out = io.StringIO()
        with patch.object(sys, "argv", cli), patch.object(p.Path, "is_file", return_value=True), \
                patch.object(p.subprocess, "run") as run, contextlib.redirect_stdout(out):
            run.return_value.stdout = line(99, pid=12345, cookie="deadbeef") + line(250, name="PRIVATE")
            self.assertEqual(p.main(), 0)
        report = json.loads(out.getvalue())
        self.assertEqual(report["peak_sendq_bytes"], 99)
        self.assertEqual(report["split_at_start"]["at_start"]["peak_sendq_bytes"], 99)
        for marker in ("PRIVATE", "12345", "3322", "60000", "127.0.0.1", "pid", "fd=", "deadbeef",
                       str(0xDEADBEEF), "4242"):
            self.assertNotIn(marker, out.getvalue())

    def test_cli_identity_gap_returns_partial_exit_code(self):
        cli = ["pressure.py", "--port", "3322", "--watch-seconds", "1", "--split-at-start"]
        out = io.StringIO()
        with patch.object(sys, "argv", cli), patch.object(p.Path, "is_file", return_value=True), \
                patch.object(p.subprocess, "run") as run, contextlib.redirect_stdout(out):
            run.return_value.stdout = line(99)
            self.assertEqual(p.main(), 1)
        self.assertEqual(json.loads(out.getvalue())["status"], "partial")

    def test_failed_sample(self):
        for err in [FileNotFoundError("PRIVATE"), subprocess.TimeoutExpired("PRIVATE", 1),
                    subprocess.CalledProcessError(1, "PRIVATE")]:
            with patch.object(p, "snapshot", side_effect=err):
                report = p.watch("ss", 3322, None, 1, False)
            self.assertEqual(report["status"], "unavailable")
            self.assertNotIn("PRIVATE", json.dumps(report))

    def test_invalid_flags(self):
        for extra in [["--port", "-1"], ["--port", "65536"], ["--pid", "0"],
                      ["--watch-seconds", "0"], ["--watch-seconds", "3601"]]:
            with patch.object(sys, "argv", ["pressure.py", "--port", "3322", *extra]), \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as e:
                p.main()
            self.assertEqual(e.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
