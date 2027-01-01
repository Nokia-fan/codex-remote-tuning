"""Small synthetic Linux scratch tests. Does not touch real workspaces."""
import contextlib
import io
import os
from pathlib import Path
import signal
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scratch as s


class Scratch(unittest.TestCase):
    def setUp(self):
        context = contextlib.ExitStack()
        self.addCleanup(context.close)
        self.root = Path(context.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.reference = Path('/proc')
        context.enter_context(patch.object(s.space, "user_quota", return_value=(None, "unknown")))
        context.enter_context(patch.object(s.os, "fstatvfs", return_value=type("FS", (), dict(
            f_bavail=100, f_frsize=s.space.MIB, f_bsize=4096, f_files=100, f_favail=80))))
        context.enter_context(contextlib.redirect_stderr(io.StringIO()))
        context.enter_context(contextlib.redirect_stdout(io.StringIO()))

    def run_job(self, peak, args):
        return s.run(self.root,self.reference,peak,10,args)

    def test_check_read_only(self):
        self.assertEqual(self.run_job(90,[]),0)
        self.assertEqual(self.run_job(91,[]),1)
        self.assertEqual(list(self.root.iterdir()),[])

    def test_overlapping_claims_then_release(self):
        def during(*args):
            self.assertEqual(self.run_job(51,[]),1)
            self.assertEqual(self.run_job(50,[]),0)
            with patch.object(s,"execute",return_value=17):
                self.assertEqual(self.run_job(50,["mock"]),17)
            return 9
        with patch.object(s,"execute",side_effect=during):
            self.assertEqual(self.run_job(40,["mock"]),9)
        self.assertEqual(self.run_job(90,[]),0)
        self.assertEqual(len(list(self.root.glob("job-*"))),2)
        self.assertFalse(list(self.root.glob(".budget-*")))

    def test_command_and_exit(self):
        code = """import os,tempfile,sys
assert os.getcwd()==sys.argv[1]
assert tempfile.gettempdir()==os.environ['WORK_SCRATCH']==os.environ['TEMP']==os.environ['TMP']==os.environ['TMPDIR']
sys.exit(29)
"""
        self.assertEqual(self.run_job(1,[sys.executable,"-IB","-c",code,os.getcwd()]),29)
        self.assertEqual(self.run_job(90,[]),0)

    def test_signal(self):
        code = "import os,signal; os.kill(os.getpid(),signal.SIGTERM)"
        self.assertEqual(self.run_job(1,[sys.executable,"-IB","-c",code]),128+signal.SIGTERM)
        self.assertEqual(self.run_job(90,[]),0)

    def test_fail_closed(self):
        with self.assertRaises(ValueError):
            s.run(self.root,self.root,2,0,["false"])
        link=self.root/"link"
        link.symlink_to(self.root)
        with self.assertRaises(ValueError):
            s.run(link,self.reference,2,0,["false"])
        self.root.chmod(0o755)
        with self.assertRaises(ValueError):
            self.run_job(1,[])

    def test_unlocked_record(self):
        stale=self.root/(".budget-"+"0"*24)
        stale.write_text("500\n")
        stale.chmod(0o600)
        self.assertEqual(self.run_job(90,[]),0)
        self.assertTrue(stale.is_file())

    def test_refuse_symlinked_record(self):
        stale=self.root/(".budget-"+"0"*24)
        stale.symlink_to(self.root/"missing")
        with self.assertRaises(OSError):
            self.run_job(90,[])
        self.assertTrue(stale.is_symlink())

    def test_replacement_record_survives(self):
        def replace(*args):
            claim=next(self.root.glob(".budget-*"))
            claim.unlink()
            claim.write_text("replacement")
            return 0
        with patch.object(s,"execute",side_effect=replace):
            self.assertEqual(self.run_job(20,["mock"]),0)
        self.assertEqual(next(self.root.glob(".budget-*")).read_text(),"replacement")


if __name__ == "__main__":
    unittest.main()
