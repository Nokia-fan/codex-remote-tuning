"""Offline regression tests for the command output filter."""
import os
from pathlib import Path
import select
import subprocess
import sys
import unittest

CMD = [sys.executable, "-IB", str(Path(__file__).resolve().with_name("output.py"))]


class OutputTest(unittest.TestCase):
    def output(self, data, *args):
        run = subprocess.run([*CMD, *args], input=data, capture_output=True,
                             check=True, timeout=8)
        self.assertEqual(run.stderr, b"")
        return run.stdout

    def test_exact(self):
        data = bytes(range(256)) * 4100 + b"end"
        self.assertEqual(self.output(data), data)

    def test_through_threshold(self):
        for data in (b"", b"OK", b"abc\n" * 2048):
            self.assertEqual(self.output(data, "--summary"), data)
            self.assertEqual(self.output(data), data)

    def test_just_over_threshold(self):
        data = b"A" * 2048 + b"B" * 2049 + b"C" * 4096
        result = self.output(data, "--summary")
        self.assertTrue(result.startswith(b"A" * 2048))
        self.assertTrue(result.endswith(b"C" * 4096))
        self.assertIn(b"2049", result)
        self.assertNotIn(b"BBB", result)

    def test_multibyte_cuts(self):
        for char in ("é", "例", "🌲"):
            data = b"A" * 2047 + char.encode() + b"B" * 3100 + char.encode() + b"C" * 4095
            result = self.output(data, "--summary")
            result.decode("utf-8")
            self.assertTrue(result.startswith(b"A" * 2047))
            self.assertTrue(result.endswith(b"C" * 4095))
            self.assertIn(str(len(data) - 2047 - 4095).encode(), result)
            self.assertLess(len(result), 8192)

    def test_large_single_line(self):
        data = b"start" + b"f" * 4000000 + b"end"
        result = self.output(data, "--summary")
        self.assertLess(len(result), 8192)
        self.assertIn(b"4000008", result)
        self.assertTrue(result.endswith(b"end"))

    def test_pipefail(self):
        script = r'set -o pipefail; (printf "first\n"; printf "last\n" >&2; exit 17) 2>&1 | "$@"'
        for args in ([], ["--summary"]):
            run = subprocess.run(["/bin/bash", "-c", script, "check", *CMD, *args],
                                 capture_output=True, timeout=5)
            self.assertEqual(run.returncode, 17)
            self.assertEqual(run.stdout, b"first\nlast\n")

    def test_producer_finishes(self):
        script = r'set -o pipefail; (head -c 150000 /dev/zero; echo complete; exit 23) | "$@"'
        run = subprocess.run(["/bin/bash", "-c", script, "check", *CMD, "--summary"],
                             capture_output=True, timeout=5)
        self.assertEqual(run.returncode, 23)
        self.assertTrue(run.stdout.endswith(b"complete\n"))

    def flushed(self, early, rest, prefix):
        with subprocess.Popen(CMD, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
            try:
                proc.stdin.write(early)
                proc.stdin.flush()
                received = bytearray()
                while len(received) < len(prefix):
                    self.assertTrue(select.select([proc.stdout], [], [], 3)[0])
                    chunk = os.read(proc.stdout.fileno(), 16384)
                    self.assertTrue(chunk)
                    received.extend(chunk)
                self.assertEqual(received, prefix)
                after, _ = proc.communicate(rest, timeout=4)
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(received + after, early + rest)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()

    def test_batched_before_eof(self):
        self.flushed(b"early", b"late", b"early")

    def test_split_across_timeout(self):
        char = "🌲".encode()
        self.flushed(b"early" + char[:3], char[3:] + b"late", b"early")

    def test_split_across_full_buffer(self):
        char = "例".encode()
        self.flushed(b"A" * 8190 + char[:2], char[2:], b"A" * 8190)

    def test_invalid_and_incomplete_eof(self):
        for end in (b"\xff", b"\xc3", b"\xe4\xbe", b"\xf0\x9f\x8c", b"\x80" * 5):
            data = b"X" * (8192 - len(end)) + end
            self.assertEqual(self.output(data), data)

    def test_read_from_regular_file(self):
        with Path(__file__).open("rb") as f:
            run = subprocess.run(CMD, stdin=f, capture_output=True, check=True, timeout=5)
        self.assertEqual(run.stdout, Path(__file__).read_bytes())


if __name__ == "__main__":
    unittest.main()
