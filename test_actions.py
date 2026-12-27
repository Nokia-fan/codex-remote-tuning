"""All database and filesystem operations use disposable fixtures."""
import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import actions as a

TH = "00000000-0000-0000-0000-000000000001"
SCRIPT = "echo 'fixture'; printf '%s' '$test'\n: " + ("x" * 8500)


def fixture(script=SCRIPT, **changes):
    obj = dict(type="commandExecution", source="unifiedExecStartup", id="fixture", exitCode=0,
               status="completed", command="/bin/bash -lc " + shlex.quote(script),
               commandActions=[{"type": "unknown", "command": script}], aggregatedOutput="untouched")
    obj.update(changes)
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


class Transform(unittest.TestCase):
    def test_reversible_unicode_and_quoting(self):
        for text in (SCRIPT, SCRIPT + "注😀", "s" * a.MIN_SCRIPT):
            original = fixture(text)
            packed = a.reduce(original)
            self.assertLess(len(packed), len(original))
            self.assertEqual(a.expand(packed), original)
            self.assertIsNone(a.reduce(packed))
            self.assertIsNone(a.expand(original))
            obj = json.loads(original)
            obj["commandActions"] = []
            self.assertEqual(json.loads(packed), obj)

    def test_reject_inexact_or_nonterminal_actions(self):
        for change in [
            dict(commandActions=[]), dict(commandActions=[dict(type="read", command=SCRIPT)]),
            dict(commandActions=[dict(type="unknown", command=SCRIPT + "extra")]),
            dict(commandActions=[dict(type="unknown", command=SCRIPT, more=True)]),
            dict(status="failed"), dict(status="inProgress"), dict(source="userShell"),
            dict(exitCode=False), dict(exitCode=2), dict(type="other"), dict(command="cmd"),
            dict(command="/bin/bash -lc '" + SCRIPT), dict(command="echo '" + SCRIPT + "'"),
        ]:
            self.assertIsNone(a.reduce(fixture(**change)))
        self.assertIsNone(a.reduce(fixture("short")))
        self.assertIsNone(a.reduce(fixture("a" * a.MAX_ROW)))

    def test_invalid_undo_data(self):
        row = [TH, "turn", "item", 1, "a" * 64, "b" * 64]
        for pairs in ([], [row, row], [["bad"]], [row[:4] + ["z" * 64, "a" * 64]],
                      [row[:4] + ["a" * 64, "a" * 64]]):
            with self.assertRaises(a.cache.Incompatible):
                a.unpack(json.dumps(dict(format="derived-actions-v1", pairs=pairs)))


class History(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        self.home = root / "app"
        self.data = root / "store"
        self.data.mkdir(mode=0o700)
        self.file = self.data / "actions-sample.json"
        self.roll = self.home / "sessions" / "fixture.jsonl"
        self.roll.parent.mkdir(parents=True)
        self.roll.write_text('{"fixture":true}\n')
        self.pkg = self.home / "packages/app-server-daemon/current/codex-package.json"
        self.pkg.parent.mkdir(parents=True)
        self.pkg.write_text('{"version":"0.180.0"}')
        self.history = self.home / "thread_history_1.sqlite"
        self.state = self.home / "state_5.sqlite"
        self.old = fixture()
        with contextlib.closing(sqlite3.connect(self.state, isolation_level=None)) as db:
            db.execute("create table threads(id, archived, history_mode, rollout_path)")
            db.execute("insert into threads values(?,0,'paginated',?)", (TH, str(self.roll)))
        with contextlib.closing(sqlite3.connect(self.history, isolation_level=None)) as db:
            db.executescript("""PRAGMA journal_mode=WAL;
                CREATE TABLE _sqlx_migrations(version, success);
                INSERT INTO _sqlx_migrations VALUES(11,1);
                CREATE TABLE thread_turns(thread_id, turn_id, status, completed_at);
                CREATE TABLE thread_items(thread_id, turn_id, item_id, updated_at_ordinal,
                    item_type, completed_at_ms, item_json);""")
            db.execute("insert into thread_turns values(?,'t','completed',2)", (TH,))
            db.execute("insert into thread_items values(?,'t','fixture',2,'commandExecution',2,?)",
                       (TH, self.old))
            db.execute("insert into thread_items values(?,'t','other',1,'userMessage',1,'untouched')", (TH,))
            schema = db.execute("SELECT type,name,sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").fetchall()
            expected = a.cache.text_digest(json.dumps(schema, separators=(",", ":")))
        for attr, value in (("CODEX", self.home), ("DATA", self.data), ("SCHEMA_SHA", expected),
                            ("MIN_FREE", 0)):
            self.enterContext(patch.object(a.cache, attr, value))
        self.log = self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def sql(self, statement, args=(), state=False):
        with a.cache.database(self.state if state else self.history, "rw") as db:
            return db.execute(statement, args).fetchall()

    def read(self):
        return self.sql("select item_json from thread_items where item_id='fixture'")[0][0]

    def test_status_pack_verify_restore(self):
        self.assertEqual(a.run("status"), 0)
        self.assertEqual(self.read(), self.old)
        self.assertFalse(self.file.exists())
        self.assertEqual(a.run("apply", self.file), 0)
        self.assertEqual(self.read(), a.reduce(self.old))
        self.assertEqual(a.run("verify", self.file), 0)
        self.assertNotIn("echo", self.file.read_text())
        self.assertNotIn("untouched", self.file.read_text())
        self.assertFalse(self.file.stat().st_mode & 0o077)
        self.assertEqual(a.run("restore", self.file), 0)
        self.assertEqual(a.run("restore", self.file), 0)
        self.assertEqual(self.sql("select item_json from thread_items order by updated_at_ordinal"),
                         [("untouched",), (self.old,)])
        self.assertEqual(self.roll.read_text(), '{"fixture":true}\n')
        self.assertNotIn("echo", self.log.getvalue())
        self.assertNotIn(TH, self.log.getvalue())
        self.assertNotIn(str(self.home), self.log.getvalue())

    def test_archived_legacy_missing_and_live(self):
        for archived, mode in ((1, "paginated"), (0, "legacy")):
            self.sql("update threads set archived=?,history_mode=?", (archived, mode), True)
            a.run("apply", self.file)
            self.assertFalse(self.file.exists())
        self.sql("update threads set archived=0,history_mode='paginated'", state=True)
        self.sql("insert into thread_turns values(?,'other','inProgress',null)", (TH,))
        a.run("apply", self.file)
        self.assertFalse(self.file.exists())
        self.sql("delete from thread_turns where turn_id='other'")
        self.roll.unlink()
        a.run("apply", self.file)
        self.assertFalse(self.file.exists())
        self.assertEqual(self.read(), self.old)

    def test_cas_and_live_recheck(self):
        for reason in ("changed", "running"):
            with self.subTest(reason=reason):
                self.sql("update thread_items set item_json=? where item_id='fixture'", (self.old,))
                def record(path, pairs):
                    if reason == "changed":
                        self.sql("update thread_items set item_json='newer' where item_id='fixture'")
                    else:
                        self.sql("insert into thread_turns values(?,'new','inProgress',null)", (TH,))
                with patch.object(a, "record", side_effect=record):
                    self.assertEqual(a.run("apply", self.file), 4)
                self.assertEqual(self.read(), "newer" if reason == "changed" else self.old)

    def test_restore_skips_newer_or_missing(self):
        self.assertEqual(a.run("apply", self.file), 0)
        self.sql("update thread_items set item_json='later' where item_id='fixture'")
        self.assertEqual(a.run("verify", self.file), 4)
        self.assertEqual(a.run("restore", self.file), 4)
        self.assertEqual(self.read(), "later")
        self.sql("delete from thread_items where item_id='fixture'")
        self.assertEqual(a.run("restore", self.file), 4)

    def test_write_requires_undo_index_before_first_change(self):
        with patch.object(a, "record", side_effect=OSError):
            with self.assertRaises(OSError):
                a.run("apply", self.file)
        self.assertEqual(self.read(), self.old)
        self.file.write_text("occupied")
        with self.assertRaises(FileExistsError):
            a.run("apply", self.file)
        self.assertEqual(self.file.read_text(), "occupied")
        self.assertEqual(self.read(), self.old)

    def test_manifest_tamper_and_changed_during_update(self):
        with a.cache.database(self.state) as state, a.cache.database(self.history, "rw") as db:
            pairs, _ = a.plan(state, db)
            invalid = [*pairs[0][:5], "1" * 64]
            self.assertEqual(a.process(db, state, invalid, "apply"), "mismatch")
            self.assertEqual(self.read(), self.old)
            self.sql("update thread_items set item_json='later' where item_id='fixture'")
            self.assertEqual(a.change(db, state, pairs[0][:4], self.old, a.reduce(self.old)), "changed")
            self.assertEqual(self.read(), "later")
            self.assertFalse(db.in_transaction)

    def test_busy_database_no_partial_replacement(self):
        with a.cache.database(self.history, "rw") as lock:
            lock.execute("BEGIN IMMEDIATE")
            self.assertEqual(a.run("apply", self.file), 4)
            lock.rollback()
        self.assertEqual(self.read(), self.old)
        self.assertEqual(a.run("verify", self.file), 0)
        self.assertEqual(a.run("restore", self.file), 0)

    def test_mode_version_schema_space_and_manifest_guards(self):
        with patch.object(a.cache, "MIN_FREE", 2**65), self.assertRaises(a.cache.StorageLimit):
            a.run("apply", self.file)
        with patch.object(a.cache, "SCHEMA_SHA", "mismatch"), self.assertRaises(a.cache.Incompatible):
            a.run("apply", self.file)
        self.pkg.write_text('{"version":"0.179.0"}')
        with self.assertRaises(a.cache.Incompatible):
            a.run("apply", self.file)
        self.assertEqual(self.read(), self.old)
        self.assertFalse(self.file.exists())
        self.file.write_text("[]")
        self.file.chmod(0o644)
        with self.assertRaises(a.cache.Incompatible):
            a.load(self.file)

    def test_cli_confirmations_and_lock(self):
        old_mask = os.umask(0o077)
        self.addCleanup(os.umask, old_mask)
        for args in (["apply"], ["restore", "--batch", "sample"], ["apply", "--batch", "../unsafe", "--allow-cache-write"]):
            with (patch.object(sys, "argv", ["actions.py", *args]),
                  contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit)):
                a.main()
        with ((self.data / "write.lock").open("a") as lock,
              patch.object(sys, "argv", ["actions.py", "apply", "--batch", "sample", "--allow-cache-write"])):
            a.fcntl.flock(lock, a.fcntl.LOCK_EX)
            if os.getuid() == 0:
                with self.assertRaises(a.cache.Incompatible):
                    a.main()
            else:
                self.assertEqual(a.main(), 3)


if __name__ == "__main__":
    unittest.main()
