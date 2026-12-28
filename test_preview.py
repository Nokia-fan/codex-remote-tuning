"""Local regression suite. No Codex installation required. All writes use temporary fixtures."""
from dataclasses import replace
from pathlib import Path
import base64
import contextlib
import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest
import unittest.mock
import sys

spec = importlib.util.spec_from_file_location("preview", Path(__file__).with_name("preview.py"))
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)
QUANT = m.QUANT
TEST_TH = "00000000-0000-0000-0000-000000000000"


def fixture(home, png, count=10, has_file=True):
    dbdir = home / ".codex"
    dbdir.mkdir()
    gen = dbdir / "generated_images"
    root = gen / TEST_TH
    root.mkdir(parents=True)
    service = home / ".local/state/codex-remote-tuning"
    service.mkdir(parents=True, mode=0o700)
    s = m.Store(dbdir, gen, service, QUANT)
    schema = [
        ("CREATE TABLE _sqlx_migrations(version INTEGER,description TEXT,success INTEGER,checksum BLOB,execution_time INTEGER)",),
        ("CREATE TABLE thread_items(thread_id TEXT,turn_id TEXT,item_id TEXT,updated_at_ordinal INTEGER,rollout_ordinal INTEGER,created_at_ms INTEGER,completed_at_ms INTEGER,item_type TEXT,item_json TEXT)",),
    ]
    path = dbdir / "sessions/fixture.jsonl"
    path.parent.mkdir()
    path.write_text('{"test":"fixture"}\n')
    release = dbdir / "packages/app-server-daemon/current"
    release.mkdir(parents=True)
    (release/"codex-package.json").write_text('{"version":"0.179.0"}')
    with contextlib.closing(sqlite3.connect(s.state)) as db:
        db.execute("create table threads(id TEXT, originator TEXT, archived INTEGER, history_mode TEXT, rollout_path TEXT)")
        db.execute("insert into threads values(?,?,0,'paginated',?)",(TEST_TH,"codex_chatgpt_ios_remote",str(path)))
        db.commit()
    with contextlib.closing(sqlite3.connect(s.dbfile)) as db:
        db.execute("pragma journal_mode=WAL")
        for (ddl,) in schema:
            db.execute(ddl)
        db.execute("insert into _sqlx_migrations(version,description,success,checksum,execution_time) values(11,'unit',1,X'01',1)")
        for i in range(count):
            item = "generated-%02d" % i
            dest = root / (item + ".png")
            if has_file:
                dest.write_bytes(png)
            obj = dict(type="imageGeneration", id=item, status="completed",
                       revisedPrompt="fixture",result=base64.b64encode(png).decode(),
                       savedPath=str(dest),inputImages=[])
            text = json.dumps(obj,separators=(",",":"))
            db.execute("""insert into thread_items(thread_id,turn_id,item_id,updated_at_ordinal,
                       rollout_ordinal,created_at_ms,completed_at_ms,item_type,item_json)
                       values(?,'turn',?,?,?,1,2,'imageGeneration',?)""", (TEST_TH,item,i,i,text))
        db.execute("""insert into thread_items(thread_id,turn_id,item_id,updated_at_ordinal,
                   rollout_ordinal,created_at_ms,completed_at_ms,item_type,item_json)
                   values(?,'turn','never-change',1100,1100,1,2,'userMessage','{"type":"userMessage"}')""",(TEST_TH,))
        db.commit()
        rows = db.execute("SELECT type,name,sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").fetchall()
        m.SCHEMA_SHA = m.text_digest(json.dumps(rows, separators=(",", ":")))
        m.check_schema(db)
    return s


class Suite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not QUANT.is_file() or not m.QUANT_SHA:
            raise unittest.SkipTest("Set PREVIEW_PNGQUANT and PREVIEW_SHA256 for integration tests")
        import cv2 as cv
        import numpy as np
        cv.setNumThreads(1)
        # Synthetic RGBA bytes, with a range of partially transparent pixels.
        a = np.random.default_rng(14).integers(80,144,(640,880,4),dtype=np.uint8)
        a[:,:,3] = np.linspace(0,255,880,dtype=np.uint8)
        cls.png = cv.imencode(".png",a,[cv.IMWRITE_PNG_COMPRESSION,1])[1].tobytes()

    def setUp(self):
        # Use a deterministic free-space boundary for these temporary fixtures.
        capacity = unittest.mock.patch.object(m.shutil, 'disk_usage')
        self.capacity = capacity.start()
        self.addCleanup(capacity.stop)
        self.capacity.return_value.free = m.MIN_FREE
        d = tempfile.TemporaryDirectory(dir=os.getenv("TMPDIR"))
        self.addCleanup(d.cleanup)
        self.home = Path(d.name).resolve()
        self.s = fixture(self.home,self.png)
        self.k = self.s.candidates(TEST_TH)[0]
        self.file = self.s.images / TEST_TH / (self.k[2]+".png")
        self.before = self.s.load(self.k)

    def sql(self, stmt, args=(), state=False):
        with m.database(self.s.state if state else self.s.dbfile, "rw") as db:
            return db.execute(stmt,args).fetchall()

    def test_integrity_rollback(self):
        r = self.s.apply()
        self.assertEqual(r['updated'],10)
        self.assertEqual(self.s.apply()['updated'],0)
        a = json.loads(self.before)
        b = json.loads(self.s.load(self.k))
        full = a.pop('result')
        thumb = b.pop('result')
        self.assertEqual(a,b)
        self.assertLess(len(thumb),len(full)//2)
        self.assertEqual(self.file.read_bytes(),self.png)
        self.assertEqual(self.sql("SELECT item_json FROM thread_items WHERE item_type='userMessage'"),[('{"type":"userMessage"}',)])
        self.assertEqual(self.sql('pragma quick_check'),[('ok',)])
        self.assertEqual(self.s.restore()['restored'],10)
        self.assertEqual(self.before,self.s.load(self.k))
        self.assertEqual(self.s.restore()['intact'],10)

    def test_archive_local_legacy(self):
        for column, val in [('archived',1),('originator','codex_cli_rs'),('history_mode','legacy')]:
            old = self.sql("select "+column+" from threads",state=True)[0][0]
            self.sql("update threads set "+column+"=?",(val,),True)
            self.assertFalse(self.s.eligible())
            self.sql("update threads set "+column+"=?",(old,),True)

    def test_all_creators_and_roundtrip(self):
        self.s = replace(self.s, all_projects=True)
        for origin in ('codex_cli_rs', 'codex_exec', 'codex_chatgpt_ios_remote',
                       'codex_chatgpt_android_remote', 'unknown-client', None):
            with self.subTest(kind=origin):
                self.sql("update threads set originator=?", (origin,), True)
                self.assertEqual(self.s.eligible(), [TEST_TH])
                self.assertEqual(self.s.apply(limit=1)['updated'], 1)
                self.assertEqual(self.file.read_bytes(), self.png)
                self.assertEqual(self.s.restore()['restored'], 1)
                self.assertEqual(self.s.load(self.k), self.before)

    def test_unavailable_rollout_and_scope(self):
        self.s = replace(self.s, all_projects=True)
        other = self.home/'outside'
        other.write_text('unrelated')
        missing = self.s.home/'sessions'/'unavailable.jsonl'
        invalid = self.s.home/'sessions'/'invalid.jsonl'
        invalid.symlink_to(other)
        empty = self.s.home/'sessions'/'empty.jsonl'
        empty.touch()
        for f in (None, str(missing), str(other), str(invalid), str(empty)):
            self.sql("update threads set rollout_path=?", (f,), True)
            self.assertFalse(self.s.active(TEST_TH))
            self.assertFalse(self.s.apply(limit=1)['updated'])
            self.assertEqual(self.s.load(self.k), self.before)

    def test_archive_during_conversion(self):
        self.s = replace(self.s, all_projects=True)
        self.assertTrue(self.s.active(TEST_TH))
        self.sql("update threads set archived=1", (), True)
        m.new_vault(self.s.data)
        self.assertEqual(self.s.convert(self.k)[0], "changed")
        self.assertEqual(self.s.load(self.k), self.before)

    def test_all_projects_still_ignores_archive_and_legacy(self):
        store = replace(self.s, all_projects=True)
        for archived, mode in [(1, "paginated"), (0, "legacy")]:
            self.sql("update threads set archived=?,history_mode=?", (archived, mode), True)
            self.assertFalse(store.eligible())
            self.assertFalse(store.active(TEST_TH))
            self.assertFalse(store.apply(limit=1)["updated"])
            self.assertEqual(store.load(self.k), self.before)

    def test_default_rechecks_creator_and_extended_busy(self):
        self.sql("update threads set originator='codex_exec'", (), True)
        self.assertFalse(self.s.active(TEST_TH))
        self.assertFalse(self.s.apply(limit=1)["updated"])
        exc = sqlite3.OperationalError("busy")
        exc.sqlite_errorcode = sqlite3.SQLITE_BUSY_SNAPSHOT
        with unittest.mock.patch.object(m.Store, 'convert', side_effect=exc):
            self.assertEqual(replace(self.s, all_projects=True).apply(limit=1)["busy"], 1)
        self.assertEqual(self.s.load(self.k), self.before)

    def test_all_projects_cli_guards(self):
        import io
        old_mask = os.umask(0o077)
        self.addCleanup(os.umask, old_mask)
        with contextlib.redirect_stderr(io.StringIO()):
            for mode in ("apply", "watch", "restore"):
                args = ["preview.py", mode, "--all-projects"]
                if mode == "restore":
                    args.append("--allow-cache-write")
                with unittest.mock.patch.object(sys, "argv", args), self.assertRaises(SystemExit) as error:
                    m.main()
                self.assertEqual(error.exception.code, 2)
        for flags in ([], ["--all-projects"]):
            with (unittest.mock.patch.object(sys, "argv", ["preview.py", "status", *flags]),
                  unittest.mock.patch.object(m.os, "getuid", return_value=1000),
                  unittest.mock.patch.object(m, "managed_version_ok", return_value=True),
                  unittest.mock.patch.object(m, "Store") as builder):
                m.main()
                self.assertIs(builder.call_args.kwargs["all_projects"], bool(flags))
                builder.return_value.status.assert_called_once()
                builder.return_value.apply.assert_not_called()

    def test_first_image(self):
        self.sql("delete from thread_items where item_type='imageGeneration' and item_id!=?",(self.k[2],))
        self.assertEqual(self.s.apply()['updated'],1)
        self.assertEqual(self.s.restore()['restored'],1)
        self.assertEqual(self.s.load(self.k), self.before)

    def test_new_folder_early_file(self):
        with contextlib.closing(m.Events(self.s.images)) as ev:
            root = self.s.images / TEST_TH.replace("0","1")
            root.mkdir()
            (root/"generated-first.png").write_bytes(self.png)
            self.assertIn((root.name,"generated-first"),ev.wait(1))
            self.assertFalse(m.ready(self.s,root.name,"generated-first"))

    def test_mixed_failed(self):
        self.sql("update thread_items set item_json=json_set(item_json,'$.status','failed') where item_id=?",(self.k[2],))
        self.assertEqual(self.s.apply()['skipped'],1)
        self.assertEqual(self.s.apply()['updated'],0)
        self.assertEqual(json.loads(self.s.load(self.k))['status'],'failed')

    def test_skip_failed(self):
        self.sql("delete from thread_items where item_type='imageGeneration' and item_id!=?",(self.k[2],))
        self.sql("update thread_items set item_json=json_set(item_json,'$.status','failed') where item_id=?",(self.k[2],))
        self.assertFalse(self.s.eligible())

    def test_late_edit(self):
        self.sql("update thread_items set item_json=item_json||' ' where item_id=?",(self.k[2],))
        self.assertFalse(self.s.change(self.k,self.before,'ignored'))
        self.assertEqual(self.before+' ',self.s.load(self.k))

    def test_restore_does_not_overwrite_newer(self):
        self.s.apply(limit=1)
        text=self.s.load(self.k)+' '
        self.sql("update thread_items set item_json=? where item_id=?",(text,self.k[2]))
        self.assertEqual(self.s.restore()['changed'],1)
        self.assertEqual(text,self.s.load(self.k))

    def test_missing_different_linked(self):
        self.file.unlink()
        self.assertEqual(self.s.apply(limit=1)['skipped'],1)
        self.file.write_bytes(self.png+b'bad')
        self.assertEqual(self.s.apply(limit=1)['skipped'],1)
        self.file.unlink()
        self.file.symlink_to(self.file.with_name('generated-01.png'))
        self.assertEqual(self.s.apply(limit=1)['skipped'],1)
        self.assertEqual(self.before,self.s.load(self.k))

    def test_storage_guard(self):
        with unittest.mock.patch.object(m,'MIN_FREE',10**18):
            with self.assertRaises(m.LowDiskSpace):
                self.s.apply(limit=1)
        self.assertEqual(self.before,self.s.load(self.k))

    def test_watch_recovers_after_low_space(self):
        # Real fixture database and inotify. Simulate only capacity and the wait.
        self.capacity.return_value.free = m.MIN_FREE - 1
        def recover(seconds):
            self.assertEqual(seconds, 60)
            self.assertEqual(self.before, self.s.load(self.k))
            self.capacity.return_value.free = m.MIN_FREE

        with unittest.mock.patch.object(m.time, 'sleep', side_effect=recover) as pause, \
                unittest.mock.patch.object(m, 'managed_version_ok', return_value=True), \
                unittest.mock.patch.object(m.Events, 'wait', side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            m.watch(self.s)
        pause.assert_called_once_with(60)
        self.assertNotEqual(self.before, self.s.load(self.k))
        self.s.restore()
        self.assertEqual(self.before, self.s.load(self.k))

    def test_watch_rechecks_version_after_space_recovers(self):
        self.capacity.return_value.free = 0
        def recover(seconds):
            if pause.call_count == 2:
                self.capacity.return_value.free = m.MIN_FREE

        with unittest.mock.patch.object(m.time, 'sleep', side_effect=recover) as pause, \
                unittest.mock.patch.object(m, 'managed_version_ok', return_value=False), \
                unittest.mock.patch.object(m.Events, 'wait', side_effect=AssertionError), \
                self.assertRaises(m.Incompatible):
            m.watch(self.s)
        self.assertEqual(pause.call_count, 2)
        self.assertEqual(self.before, self.s.load(self.k))

    def test_watch_does_not_retry_hard_limits(self):
        with unittest.mock.patch.object(m, 'MAX_BACKUP', 1), \
                unittest.mock.patch.object(m.time, 'sleep') as pause, \
                unittest.mock.patch.object(m.Events, 'wait', side_effect=AssertionError), \
                self.assertRaises(m.StorageLimit) as error:
            m.watch(self.s)
        self.assertNotIsInstance(error.exception, m.LowDiskSpace)
        pause.assert_not_called()
        self.assertEqual(self.before, self.s.load(self.k))

    def test_unknown_schema(self):
        self.sql("create table untested(field TEXT)")
        with self.assertRaises(m.Incompatible):
            self.s.apply()
        self.assertEqual(self.before,self.s.load(self.k))

    def test_contention(self):
        with m.database(self.s.dbfile,'rw') as db:
            db.execute('begin immediate')
            self.assertEqual(self.s.apply(limit=1)['busy'],1)
            db.rollback()
        self.assertEqual(self.before,self.s.load(self.k))

    def test_event(self):
        with contextlib.closing(m.Events(self.s.images)) as ev:
            self.file.write_bytes(self.png)
            self.assertIn((TEST_TH,self.k[2]), ev.wait(0.5))
            f=self.s.images/TEST_TH.replace('0','1')
            f.mkdir()
            self.assertIn((f.name,''),ev.wait(0.5))
            (f/'image-test-1.png').write_bytes(self.png)
            self.assertIn((f.name,'image-test-1'),ev.wait(0.5))
            self.assertFalse(ev.wait(0.01))

    def test_burst(self):
        keys = [(TEST_TH, 'generated-%02d'%i) for i in range(10)]
        pending = {k:(0,0) for k in keys}
        self.sql("update thread_items set completed_at_ms=null where item_id=?", (keys[-1][1],))
        with unittest.mock.patch.object(m.Store, 'apply', return_value={'busy':0}) as apply:
            m.run_due(self.s,pending,(0,0,0))
            self.assertEqual(list(pending),keys[-1:])
            apply.assert_called_once_with(TEST_TH)
            self.sql("update thread_items set completed_at_ms=2 where item_id=?", (keys[-1][1],))
            apply.return_value={'busy':1}
            m.run_due(self.s,pending,(0,0,0))
            self.assertTrue(pending)
            apply.return_value={'busy':0}
            m.run_due(self.s,pending,(0,0,0))
            self.assertFalse(pending)

    def test_package_guard(self):
        (self.s.home/'packages/app-server-daemon/current/codex-package.json').write_text('{"version":"0.180.0"}')
        self.assertTrue(m.managed_version_ok(self.s.home))
        (self.s.home/'packages/app-server-daemon/current/codex-package.json').write_text('{"version":"next"}')
        self.assertFalse(m.managed_version_ok(self.s.home))

    def test_refuse_corrupt_backup(self):
        self.s.apply(limit=1)
        current=self.s.load(self.k)
        with m.database(self.s.vault,"rw") as db:
            db.execute("UPDATE restore SET png=X'01'")
        with self.assertRaises(m.Incompatible):
            self.s.restore()
        self.assertEqual(current,self.s.load(self.k))


if __name__ == '__main__':
    os.umask(0o077)
    unittest.main()
