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


def line(size, name="codex", pid=100, port=3322):
    return (f'0    {size} 127.0.0.1:60000 127.0.0.1:{port} '
            f'users:(("{name}",pid={pid},fd=42))\n').encode()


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
            self.assertTrue(run.call_args.kwargs["check"])
            self.assertLessEqual(run.call_args.kwargs["timeout"], 2)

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
        cli = ["pressure.py", "--port", "3322", "--watch-seconds", "1", "--pid", "12345"]
        out = io.StringIO()
        with patch.object(sys, "argv", cli), patch.object(p.Path, "is_file", return_value=True), \
                patch.object(p.subprocess, "run") as run, contextlib.redirect_stdout(out):
            run.return_value.stdout = line(99, pid=12345) + line(250, name="PRIVATE")
            self.assertEqual(p.main(), 0)
        self.assertEqual(json.loads(out.getvalue())["peak_sendq_bytes"], 99)
        for marker in ("PRIVATE", "12345", "3322", "60000", "127.0.0.1", "pid", "fd="):
            self.assertNotIn(marker, out.getvalue())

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
