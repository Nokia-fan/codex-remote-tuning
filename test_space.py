"""Capacity arithmetic with synthetic metadata only."""
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import space as s


def fs(free=2048, total_inodes=100, available_inodes=50):
    return SimpleNamespace(f_bavail=free*256, f_frsize=4096, f_bsize=4096,
                           f_files=total_inodes, f_favail=available_inodes)


class Capacity(unittest.TestCase):
    def planned(self, quota=None, **kw):
        with patch.object(s.os, "open", return_value=37), \
                patch.object(s.os, "close"), \
                patch.object(s.os, "fstatvfs", return_value=fs()), \
                patch.object(s, "user_quota", return_value=(quota, "read")):
            return s.inspect("synthetic", 512*s.MIB, **kw)

    def test_combined_writes_at_boundary(self):
        self.assertEqual(self.planned(peak=1024*s.MIB, concurrent=512*s.MIB)["status"],
                         "above_threshold")
        report = self.planned(peak=1024*s.MIB, concurrent=512*s.MIB+1)
        self.assertEqual(report["shortfall_bytes"], 1)
        self.assertEqual(report["status"], "low")
        self.assertEqual(report["estimated_available_bytes"], 2048*s.MIB)

    def test_quota_before_reservation(self):
        quota = s.Usage(hard=1024*1024, soft=0, bytes_used=100*s.MIB, valid=63)
        result = self.planned(quota, peak=950*s.MIB)
        self.assertEqual(result["projected_free_bytes"], 0)
        self.assertEqual(result["shortfall_bytes"], (512+26)*s.MIB)
        self.assertEqual(result["status"], "low")

    def test_check_other_device(self):
        with patch.object(s.os,"fstat",return_value=SimpleNamespace(st_dev=9)), \
                patch.object(s.os,"stat",side_effect=[SimpleNamespace(st_dev=9),SimpleNamespace(st_dev=8)]):
            self.assertEqual(self.planned(separate_from="/")["status"],"same_filesystem")
            self.assertTrue(self.planned(separate_from="/")["separate_filesystem"])

    def test_negative_write_budget(self):
        with patch.object(sys,"argv",["space.py","--peak-mib","-1"]), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
            s.main()
        self.assertEqual(exc.exception.code,2)

    def test_no_extra_fields_by_default(self):
        self.assertNotIn("projected_free_bytes",self.planned())
        self.assertNotIn("separate_filesystem",self.planned())

    def test_user_limit_below_fs(self):
        q = s.Usage(hard=4096*1024, soft=4096*1024, bytes_used=4090*s.MIB, valid=63)
        result = s.summarize(fs(), q, "read", 8*s.MIB)
        self.assertEqual(result["estimated_available_bytes"], 6*s.MIB)
        self.assertEqual(result["status"], "low")

    def test_lower_soft_limit(self):
        self.assertEqual(s.room(100, 60, 30), 30)
        self.assertEqual(s.room(100, 0, 105), 0)
        self.assertEqual(s.room(0, 100, 100), 0)
        self.assertIsNone(s.room(0, 0, 100))

    def test_unknown_quota(self):
        result = s.summarize(fs(), None, "unknown", 1)
        self.assertIsNone(result["quota_remaining_bytes"])
        self.assertEqual(result["estimated_available_bytes"], 2048*s.MIB)
        self.assertEqual(result["user_quota"], "unknown")

    def test_invalid_quota_fields(self):
        q = s.Usage(hard=1, bytes_used=4096, valid=s.QIF_BLIMITS)
        result = s.summarize(fs(), q, "read", 1)
        self.assertIsNone(result["quota_remaining_bytes"])

    def test_minimum_capacity(self):
        q = s.Usage(hard=4096*1024, bytes_used=0, valid=63)
        self.assertEqual(s.summarize(fs(2), q, "read", 3*s.MIB)["status"], "low")
        self.assertEqual(s.summarize(fs(0), q, "read", 0)["status"], "low")
        self.assertEqual(s.summarize(fs(4), q, "read", 4*s.MIB)["status"], "above_threshold")

    def test_inode_exhaustion(self):
        q = s.Usage(inode_hard=8, inodes_used=8, valid=63)
        self.assertEqual(s.summarize(fs(), q, "read", 1)["status"], "low")
        self.assertEqual(s.summarize(fs(10, 30, 0), None, "unknown", 1)["status"], "low")
        r = s.summarize(fs(10, 0, 0), None, "unknown", 1)
        self.assertIsNone(r["filesystem_free_inodes"])
        self.assertEqual(r["status"], "above_threshold")

    def test_unsupported_abi(self):
        with patch.object(s.platform, "machine", return_value="other"), \
                patch.object(s.C, "CDLL") as libc:
            self.assertEqual(s.user_quota(0), (None, "unsupported"))
            libc.assert_not_called()

    def test_closes_directory(self):
        with patch.object(s.os, "open", return_value=37), \
                patch.object(s.os, "close") as close, \
                patch.object(s, "user_quota", side_effect=OSError("PRIVATE")), \
                self.assertRaises(OSError):
            s.inspect("PRIVATE", 3)
        close.assert_called_once_with(37)

    def test_no_raw_paths_or_errors(self):
        buf = io.StringIO()
        with patch.object(sys, "argv", ["space.py", "--directory", "PRIVATE"]), \
                patch.object(s, "inspect", side_effect=PermissionError("PRIVATE")), \
                contextlib.redirect_stdout(buf):
            self.assertEqual(s.main(), 2)
        self.assertEqual(json.loads(buf.getvalue()), {"status": "unavailable"})


if __name__ == "__main__":
    unittest.main()
