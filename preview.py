"""Local, reversible thumbnails for unusually image-heavy remote Codex threads.

Only replaces the inline generated PNG in the rebuildable paginated history.
Never writes a rollout, original file, chat message, tool command or auth file.
"""
import argparse
import base64
import collections
import contextlib
import ctypes
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select
import shutil
import sqlite3
import stat
import struct
import subprocess
import sys
import time

CODEX = Path.home() / ".codex"
DATA = Path.home() / ".local/state/codex-remote-tuning"
QUANT = Path(os.environ.get("PREVIEW_PNGQUANT", str(DATA / "pngquant")))
QUANT_SHA = os.environ.get("PREVIEW_SHA256", "")
SCHEMA_SHA = "22090054501484ca4cb0bb8557517dbdcca8117b6c56c4430fe95ebdae8d4564"
REMOTE = {"codex_chatgpt_ios_remote", "codex_chatgpt_android_remote"}
MIN_IMAGES = 1
MIN_RAW = 512 * 1024
MAX_RAW = 12 * 1024 * 1024
MIN_FREE = 6 * 1024**3
MAX_BACKUP = 4 * 1024**3
PNG = b"\x89PNG\r\n\x1a\n"
UUID = re.compile(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}")
IMAGE_ID = re.compile(r"[A-Za-z0-9_-]{10,128}")
ID_FIELDS = "thread_id,turn_id,item_id,updated_at_ordinal"
WHERE = "thread_id=? AND turn_id=? AND item_id=? AND updated_at_ordinal=? AND item_type='imageGeneration' AND completed_at_ms IS NOT NULL"


class Incompatible(Exception):
    """The data contract or the helper changed. Fail before touching the cache."""


class StorageLimit(Exception):
    pass


class LowDiskSpace(StorageLimit):
    """A temporary shortage on the volume holding the recovery database."""


def digest(data):
    return hashlib.sha256(data).hexdigest()


def text_digest(text):
    return digest(text.encode("utf-8"))


def log(*args):
    print(*args, flush=True)


def regular(path):
    st = path.lstat()
    return stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and path.resolve() == path


def png_ok(data):
    if not data.startswith(PNG) or data[12:16] != b"IHDR" or not data.endswith(b"IEND\xaeB\x60\x82"):
        return False
    w, h = struct.unpack(">II", data[16:24])
    return (1 <= w <= 4096 and 1 <= h <= 4096 and w*h <= 8_000_000
            and data[24] == 8 and data[25] in (2, 6)
            and b"acTL" not in data[:data.find(b"IDAT")])


def make_preview(source, quant):
    # Keep PNG and alpha. Premultiplication avoids a dark fringe around transparent edges.
    import cv2 as cv
    import numpy as np

    cv.setNumThreads(1)
    cv.ocl.setUseOpenCL(False)
    img = cv.imdecode(np.frombuffer(source, dtype=np.uint8), cv.IMREAD_UNCHANGED)
    if img is None or img.dtype != np.uint8 or img.ndim != 3 or img.shape[2] not in (3, 4):
        return None
    h, w, nc = img.shape
    if max(w, h) <= 640:
        return None
    scale = min(640/max(h, w), (280000/(w*h))**0.5)
    size = (max(1, round(w*scale)), max(1, round(h*scale)))
    if nc == 4:
        img = img.astype("float32")
        img[:, :, :3] *= img[:, :, 3:] / 255
    small = cv.resize(img, size, interpolation=cv.INTER_AREA)
    if nc == 4:
        small[:, :, :3] *= 255 / np.maximum(small[:, :, 3:], 1)
        small = np.clip(np.rint(small), 0, 255).astype("uint8")
    ok, buf = cv.imencode(".png", small, [cv.IMWRITE_PNG_COMPRESSION, 1])
    if not ok:
        return None
    out = subprocess.run(
        [str(quant), "--strip", "--speed", "5", "256", "-"],
        input=buf.tobytes(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env={"RAYON_NUM_THREADS": "1", "PATH": "/usr/bin"}, timeout=12, check=True
    ).stdout
    if not out.startswith(PNG) or len(out) >= min(272*1024, len(source)//2):
        return None
    dec = cv.imdecode(np.frombuffer(out, dtype=np.uint8), cv.IMREAD_UNCHANGED)
    if dec is None or dec.shape[:2] != small.shape[:2] or dec.ndim != 3 or dec.shape[2] not in (3, 4):
        return None
    # A real transparency channel must survive, and the decoded result must be a close match.
    def visible(x):
        if x.shape[2] == 4:
            a = x[:, :, 3:].astype("float32") / 255
            return np.rint(x[:, :, :3]*a + 242*(1-a)).astype("uint8")
        return x
    if nc == 4 and small[:, :, 3].min() < 225:
        if dec.shape[2] != 4 or cv.PSNR(small[:, :, 3], dec[:, :, 3]) < 26:
            return None
    if cv.PSNR(visible(small), visible(dec)) < 29:
        return None
    return out


@contextlib.contextmanager
def database(path, mode="ro"):
    if not regular(path):
        raise Incompatible()
    with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True,
                                             isolation_level=None, timeout=0.15)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        if mode == "ro":
            db.execute("PRAGMA query_only=ON")
        else:
            db.execute("PRAGMA synchronous=FULL")
        yield db


def check_schema(db):
    schema = db.execute("SELECT type,name,sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").fetchall()
    if text_digest(json.dumps(schema, separators=(",", ":"))) != SCHEMA_SHA:
        raise Incompatible()
    if db.execute("SELECT max(version) FROM _sqlx_migrations WHERE success=1").fetchone() != (11,):
        raise Incompatible()
    if db.execute("PRAGMA journal_mode").fetchone() != ("wal",):
        raise Incompatible()


def new_vault(data):
    vault_path = data / "restore.sqlite"
    if not vault_path.exists():
        with vault_path.open("xb"):
            pass
    with database(vault_path, "rw") as db:
        db.execute("""CREATE TABLE IF NOT EXISTS restore (
             thread_id TEXT NOT NULL, turn_id TEXT NOT NULL, item_id TEXT NOT NULL,
             updated_at_ordinal INTEGER NOT NULL, before_sha TEXT NOT NULL,
             after_sha TEXT NOT NULL, png BLOB NOT NULL, saved_at INTEGER NOT NULL,
             PRIMARY KEY(thread_id,turn_id,item_id,updated_at_ordinal,before_sha,after_sha)
        )""")
    return vault_path


def replace_result(text, old, new):
    part = '"result":"' + old + '"'
    if not old or text.count(part) != 1:
        raise ValueError("unexpected image representation")
    return text.replace(part, '"result":"' + new + '"', 1)


def safe_original(images, key, record):
    th, _turn, item, _ordinal = key
    if not UUID.fullmatch(th) or not IMAGE_ID.fullmatch(item):
        return None
    if (record.get("type") != "imageGeneration" or record.get("id") != item
            or record.get("status") != "completed" or record.get("failure")
            or "fileId" in record):
        return None
    encoded = record.get("result")
    if not isinstance(encoded, str) or not MIN_RAW*4//3 <= len(encoded) <= MAX_RAW*4//3+4:
        return None
    original = images / th / (item + ".png")
    if record.get("savedPath") != str(original) or not regular(original):
        return None
    with original.open("rb") as f:
        source = f.read(MAX_RAW+1)
    if not MIN_RAW <= len(source) <= MAX_RAW or not png_ok(source):
        return None
    if base64.b64encode(source).decode("ascii") != encoded:
        return None
    return source


@dataclass(frozen=True)
class Store:
    home: Path
    images: Path
    data: Path
    quant: Path
    all_projects: bool = False

    @property
    def dbfile(self):
        return self.home / "thread_history_1.sqlite"

    @property
    def state(self):
        return self.home / "state_5.sqlite"

    @property
    def vault(self):
        return self.data / "restore.sqlite"

    def eligible(self, thread=None):
        with database(self.state) as state:
            rows = state.execute("""SELECT id,originator FROM threads
                WHERE archived=0 AND history_mode='paginated'""").fetchall()
        allowed = {k for k, origin in rows if (self.all_projects or origin in REMOTE)
                   and isinstance(k, str) and UUID.fullmatch(k)
                   and (thread is None or k == thread)}
        with database(self.dbfile) as db:
            check_schema(db)
            q = "SELECT thread_id,count(*) FROM thread_items WHERE item_type='imageGeneration' AND completed_at_ms IS NOT NULL"
            args = ()
            if thread:
                q += " AND thread_id=?"
                args = (thread,)
            rows = db.execute(q + " GROUP BY thread_id HAVING count(*)>=?", args+(MIN_IMAGES,)).fetchall()
            # Failed image generations also have completed_at_ms. Count successful files only.
            selected = []
            for k, _ in rows:
                if k not in allowed:
                    continue
                complete = db.execute("""SELECT count(*) FROM (
                    SELECT 1 FROM thread_items WHERE thread_id=? AND item_type='imageGeneration'
                    AND completed_at_ms IS NOT NULL AND json_extract(item_json,'$.status')='completed'
                    AND json_type(item_json,'$.savedPath')='text' LIMIT ?)""", (k, MIN_IMAGES)).fetchone()[0]
                if complete == MIN_IMAGES:
                    selected.append(k)
            return selected

    def candidates(self, th):
        with database(self.dbfile) as db:
            check_schema(db)
            return db.execute(f"""SELECT {ID_FIELDS} FROM thread_items
                WHERE thread_id=? AND item_type='imageGeneration' AND completed_at_ms IS NOT NULL
                AND length(CAST(item_json AS BLOB))>=?
                ORDER BY rollout_ordinal DESC""", (th, MIN_RAW*4//3)).fetchall()

    def load(self, key):
        with database(self.dbfile) as db:
            row = db.execute(f"SELECT item_json FROM thread_items WHERE {WHERE}", key).fetchone()
            return row[0] if row else None

    def change(self, key, before, after):
        # Compare the actual serialized value under the same write lock as the update.
        # Never touch metadata, cursors, ordinals, schema or projection checkpoints.
        with database(self.dbfile, "rw") as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                check_schema(db)
                n = db.execute(f"UPDATE thread_items SET item_json=? WHERE {WHERE} AND item_json=?",
                               (after, *key, before)).rowcount
                if n != 1:
                    db.rollback()
                    return False
                stored = db.execute(f"SELECT item_json FROM thread_items WHERE {WHERE}", key).fetchone()
                if stored != (after,):
                    raise Incompatible()
                db.commit()
                return True
            except BaseException:
                db.rollback()
                raise

    def active(self, th):
        with database(self.state) as db:
            row = db.execute("""SELECT originator,rollout_path FROM threads
                WHERE id=? AND archived=0 AND history_mode='paginated'""", (th,)).fetchone()
        if not row or (not self.all_projects and row[0] not in REMOTE):
            return False
        if not isinstance(row[1], str) or not row[1]:
            return False
        path = Path(row[1])
        try:
            return (path.is_relative_to(self.home / "sessions") and regular(path)
                    and path.stat().st_size > 0)
        except (OSError, ValueError, RuntimeError):
            return False

    def save(self, key, before, after, source):
        if self.vault.stat().st_size + len(source) > MAX_BACKUP:
            raise StorageLimit()
        if shutil.disk_usage(self.data).free < MIN_FREE:
            raise LowDiskSpace()
        ids = (*key, text_digest(before), text_digest(after))
        with database(self.vault, "rw") as db:
            db.execute("""INSERT OR IGNORE INTO restore VALUES (?,?,?,?,?,?,?,?)""",
                       (*ids, source, int(time.time())))
            result = db.execute(f"""SELECT png FROM restore WHERE
                ({ID_FIELDS},before_sha,after_sha)=(?,?,?,?,?,?)""", ids).fetchone()
            if result != (source,):
                raise Incompatible()

    def convert(self, key):
        before = self.load(key)
        if not before:
            return "changed", 0, 0
        record = json.loads(before)
        source = safe_original(self.images, key, record)
        if not source:
            return "skipped", 0, 0
        preview = make_preview(source, self.quant)
        if not preview:
            return "skipped", 0, 0
        after = replace_result(before, record["result"], base64.b64encode(preview).decode("ascii"))
        if self.home == CODEX and not managed_version_ok(self.home):
            raise Incompatible()
        if not self.active(key[0]):
            return "changed", 0, 0
        self.save(key, before, after, source)
        if not self.change(key, before, after):
            return "changed", 0, 0
        return "updated", len(before), len(after)

    def apply(self, thread=None, limit=None):
        if not regular(self.quant) or digest(self.quant.read_bytes()) != QUANT_SHA:
            raise Incompatible()
        new_vault(self.data)
        counts = collections.Counter()
        pre = post = 0
        targets = self.eligible(thread)
        for th in targets:
            if not self.active(th):
                continue
            for key in self.candidates(th):
                if limit is not None and sum(counts.values()) >= limit:
                    break
                try:
                    result, a, b = self.convert(key)
                    counts[result] += 1
                    pre += a
                    post += b
                except (FileNotFoundError, ValueError, subprocess.SubprocessError):
                    counts["skipped"] += 1
                except sqlite3.OperationalError as exc:
                    if (getattr(exc, "sqlite_errorcode", -1) & 255) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                        raise
                    counts["busy"] += 1
                if counts["updated"] and counts["updated"] % 100 == 0:
                    log("processed", counts["updated"], "images")
        if counts or thread is None:
            log("threads", len(targets), "updated", counts["updated"], "skipped", counts["skipped"],
                "changed", counts["changed"], "busy", counts["busy"],
                "bytes_before_after", pre, post)
        return counts

    def restore(self):
        with database(self.vault) as v:
            if v.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise Incompatible()
            rows = v.execute(f"SELECT rowid,{ID_FIELDS},before_sha,after_sha FROM restore ORDER BY rowid DESC").fetchall()
            stats = collections.Counter()
            for rid, th, turn, item, ord_, old, new in rows:
                key = (th, turn, item, ord_)
                current = self.load(key)
                if not current or text_digest(current) != new:
                    stats["intact" if current and text_digest(current) == old else "changed"] += 1
                    continue
                b = v.execute("SELECT png FROM restore WHERE rowid=?", (rid,)).fetchone()[0]
                before = replace_result(current, json.loads(current)["result"], base64.b64encode(b).decode("ascii"))
                if text_digest(before) != old:
                    raise Incompatible()
                stats["restored" if self.change(key, current, before) else "changed"] += 1
        log("restored", stats["restored"], "intact", stats["intact"], "changed_or_missing", stats["changed"])
        return stats

    def status(self):
        threads = self.eligible()
        remaining = sum(len(self.candidates(th)) for th in threads)
        log("eligible_threads", len(threads), "candidates", remaining)
        if self.vault.exists():
            with database(self.vault) as db:
                n, size = db.execute("SELECT count(*),coalesce(sum(length(png)),0) FROM restore").fetchone()
                log("backup_count", n, "backup_size", round(size/1024**2, 1), "MiB")

# Listen to completed local image files, not a clock or the very busy SQLite WAL.
IN_CLOSE_WRITE, IN_MOVED_TO, IN_CREATE = 0x8, 0x80, 0x100
IN_MOVE_SELF, IN_DELETE_SELF, IN_OVERFLOW = 0x800, 0x400, 0x4000
IN_IGNORED, IN_ONLYDIR, IN_DONT_FOLLOW, IN_ISDIR = 0x8000, 0x01000000, 0x02000000, 0x40000000


class Events:
    def __init__(self, images):
        self.images = images
        self.lib = ctypes.CDLL(None, use_errno=True)
        self.fd = self.lib.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0:
            raise OSError(ctypes.get_errno())
        self.paths = {}
        self.add("")
        for entry in images.iterdir():
            if UUID.fullmatch(entry.name) and not entry.is_symlink() and entry.is_dir():
                self.add(entry.name)

    def add(self, th):
        mask = IN_MOVED_TO | IN_MOVE_SELF | IN_DELETE_SELF | IN_ONLYDIR | IN_DONT_FOLLOW
        mask |= IN_CLOSE_WRITE if th else IN_CREATE
        wd = self.lib.inotify_add_watch(self.fd, os.fsencode(self.images / th), mask)
        if wd < 0:
            if th and ctypes.get_errno() == 2:
                return
            raise OSError(ctypes.get_errno())
        self.paths[wd] = th

    def existing_images(self, th):
        try:
            for entry in (self.images / th).iterdir():
                if entry.suffix == ".png" and IMAGE_ID.fullmatch(entry.stem) and regular(entry):
                    yield th, entry.stem
        except FileNotFoundError:
            return

    def wait(self, timeout):
        if not select.select([self.fd], [], [], timeout)[0]:
            return set()
        raw = os.read(self.fd, 128 * 1024)
        pos, work = 0, set()
        while pos < len(raw):
            wd, mask, cookie, size = struct.unpack_from("iIII", raw, pos)
            name = os.fsdecode(raw[pos+16:pos+16+size].split(b"\0", 1)[0])
            pos += 16 + size
            if mask & IN_OVERFLOW:
                raise OSError("inotify overflow")
            folder = self.paths.get(wd)
            if folder is None:
                continue
            if mask & (IN_IGNORED | IN_MOVE_SELF | IN_DELETE_SELF):
                if not folder:
                    raise OSError("image folder changed")
                self.paths.pop(wd, None)
                continue
            if not folder and mask & IN_ISDIR and UUID.fullmatch(name):
                self.add(name)
                # A file can finish before the new directory watch is installed.
                # Queue its own ID so a late history commit gets the normal retries.
                work.add((name, ""))
                work.update(self.existing_images(name))
            elif folder and not mask & IN_ISDIR and name.endswith(".png") and IMAGE_ID.fullmatch(name[:-4]):
                work.add((folder, name[:-4]))
        return work

    def close(self):
        os.close(self.fd)


def managed_version_ok(home):
    package = home / "packages/app-server-daemon/current/codex-package.json"
    return json.loads(package.read_text()).get("version") in {"0.179.0", "0.180.0"}


def ready(store, th, item):
    if not item:
        return True
    with database(store.dbfile) as db:
        return bool(db.execute("""SELECT 1 FROM thread_items WHERE thread_id=? AND item_id=?
             AND item_type='imageGeneration' AND completed_at_ms IS NOT NULL LIMIT 1""",
                               (th, item)).fetchone())


def watch(store):
    while True:
        try:
            return watch_once(store)
        except LowDiskSpace:
            # Close inotify during the pause. The normal startup pass reconciles
            # completed images after recovery, including files created meanwhile.
            log("Free space below the reserve. Pausing new previews.")
            while True:
                time.sleep(60)
                if shutil.disk_usage(store.data).free >= MIN_FREE:
                    break
            if not managed_version_ok(store.home):
                raise Incompatible()
            log("Free space recovered. Rechecking pending images.")


def watch_once(store):
    # Install watches before the startup pass. Notifications during the pass remain queued.
    with contextlib.closing(Events(store.images)) as events:
        pending = {}
        delays = (0.5, 2, 5, 15, 45, 120)
        first = store.apply()
        # Catch recently completed files whose history was still pending at startup.
        cutoff = time.time() - 240
        for th in list(events.paths.values()):
            if not th:
                continue
            try:
                if (store.images / th).stat().st_mtime >= cutoff:
                    for event in events.existing_images(th):
                        if (store.images / th / (event[1]+".png")).stat().st_mtime >= cutoff:
                            pending[event] = (time.monotonic()+delays[0], 0)
            except FileNotFoundError:
                continue
        if first["busy"]:
            pending[("", "")] = (time.monotonic()+2, 0)
        log("Ready. Watching for PNG events.")
        while True:
            timeout = max(0, min(x[0] for x in pending.values()) - time.monotonic()) if pending else None
            for event in events.wait(timeout):
                pending[event] = (time.monotonic()+delays[0], 0)
            run_due(store, pending, delays)


def run_due(store, pending, delays):
    # Collect ready IDs before scanning. A late commit must not be acknowledged
    # by an earlier scan of the same thread.
    due = collections.defaultdict(list)
    now = time.monotonic()

    def retry(key, attempt):
        if attempt+1 < len(delays):
            pending[key] = (time.monotonic()+delays[attempt+1], attempt+1)

    for key, (until, attempt) in list(pending.items()):
        if now < until:
            continue
        del pending[key]
        th, item = key
        if not managed_version_ok(store.home):
            raise Incompatible()
        try:
            if ready(store, th, item):
                due[th].append((key, attempt))
                continue
        except sqlite3.OperationalError as exc:
            if (getattr(exc, "sqlite_errorcode", -1) & 255) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
        retry(key, attempt)
    for th, items in due.items():
        try:
            if not store.apply(th or None)["busy"]:
                continue
        except sqlite3.OperationalError as exc:
            if (getattr(exc, "sqlite_errorcode", -1) & 255) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
        for key, attempt in items:
            retry(key, attempt)


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(description="Experimental mobile history previews")
    p.add_argument("mode", choices=("status", "apply", "watch", "restore"), nargs="?", default="status")
    p.add_argument("--allow-cache-write", action="store_true",
                   help="Allow experimental changes to local history. Back up first.")
    p.add_argument("--all-projects", action="store_true",
                   help="Include eligible paginated chats from any client in status, apply or watch")
    args = p.parse_args()
    if args.mode == "restore" and args.all_projects:
        p.error("restore already checks all backed-up entries. Omit --all-projects.")
    if args.mode != "status" and not args.allow_cache_write:
        p.error("Back up first, then explicitly pass --allow-cache-write.")
    if args.mode != "status" and not managed_version_ok(CODEX):
        raise Incompatible()
    if os.getuid() == 0:
        raise Incompatible()
    s = Store(CODEX, CODEX / "generated_images", DATA, QUANT, all_projects=args.all_projects)
    if args.mode == "status":
        log("known version" if managed_version_ok(CODEX) else "unverified version")
        s.status()
        return
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    if DATA.resolve() != DATA or DATA.stat().st_uid != os.getuid() or DATA.stat().st_mode & 0o077:
        raise Incompatible()
    with (DATA / "write.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("Stop other preview processes before maintenance.")
            return 3
        if args.mode == "restore":
            if not s.vault.exists():
                log("No backup found.")
                return
            if s.restore()["changed"]:
                return 4
            return
        if not managed_version_ok(CODEX):
            raise Incompatible()
        if args.mode == "apply":
            if s.apply()["busy"]:
                return 5
        else:
            watch(s)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (StorageLimit, Incompatible) as exc:
        log("Stopped. Check disk, version, encoder and schema.", type(exc).__name__)
        sys.exit(78)
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        log("Stopped.", type(exc).__name__, getattr(exc, "sqlite_errorname", "-"))
        sys.exit(1)
