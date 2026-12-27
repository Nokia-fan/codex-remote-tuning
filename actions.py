"""Reversible packing of a redundant, derived shell action in a paginated cache."""
import argparse
import collections
import fcntl
import json
import os
import re
import shlex
import shutil
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import preview as cache


EMPTY = '"commandActions":[]'
PREFIXES = ('/bin/bash -lc ', '/usr/bin/bash -lc ')
MIN_SCRIPT = 8192
MAX_ROW = 768 * 1024


def original_action(item):
    if (item.get("type") != "commandExecution" or item.get("source") != "unifiedExecStartup"
            or item.get("status") != "completed" or type(item.get("exitCode")) is not int
            or item["exitCode"] != 0):
        return None
    cmd = item.get("command")
    if not isinstance(cmd, str) or not cmd.startswith(PREFIXES) or len(cmd) < MIN_SCRIPT:
        return None
    wrapped = cmd.split(' -lc ', 1)[1]
    if len(wrapped) > 2 and wrapped[0] == wrapped[-1] and wrapped[0] in "\"'" and wrapped[0] not in wrapped[1:-1] and "\\" not in wrapped:
        script = wrapped[1:-1]
    else:
        try:
            args = shlex.split(wrapped)
        except ValueError:
            return None
        if len(args) != 1:
            return None
        script = args[0]
    if len(script) < MIN_SCRIPT:
        return None
    return [{"type": "unknown", "command": script}]


def action_field(actions):
    return '"commandActions":' + json.dumps(actions, ensure_ascii=False, separators=(",", ":"))


def reduce(raw):
    if not isinstance(raw, str) or len(raw) > MAX_ROW or len(raw) < 2 * MIN_SCRIPT:
        return None
    item = json.loads(raw)
    if not isinstance(item, dict):
        return None
    actions = original_action(item)
    if not actions or item.get("commandActions") != actions:
        return None
    field = action_field(actions)
    if raw.count(field) != 1 or EMPTY in raw:
        return None
    smaller = raw.replace(field, EMPTY, 1)
    item["commandActions"] = []
    if json.loads(smaller) != item:
        return None
    return smaller


def expand(raw):
    if not isinstance(raw, str) or len(raw) > MAX_ROW or raw.count(EMPTY) != 1:
        return None
    item = json.loads(raw)
    if not isinstance(item, dict) or item.get("commandActions") != []:
        return None
    actions = original_action(item)
    if not actions:
        return None
    return raw.replace(EMPTY, action_field(actions), 1)


KEY = "thread_id=? AND turn_id=? AND item_id=? AND updated_at_ordinal=?"
KIND = "item_type='commandExecution' AND completed_at_ms IS NOT NULL"
COMPLETE = """EXISTS (SELECT 1 FROM thread_turns t
    WHERE t.thread_id=thread_items.thread_id AND t.turn_id=thread_items.turn_id
    AND t.status='completed' AND t.completed_at IS NOT NULL)"""
BATCH = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,39}")
HEX = re.compile(r"[0-9a-f]{64}")
MAX_MANIFEST = 16 * 1024**2


def supported(home):
    path = home / "packages/app-server-daemon/current/codex-package.json"
    if not cache.managed_version_ok(home) or json.loads(path.read_text()).get("version") != "0.180.0":
        raise cache.Incompatible()


def eligible(state, th):
    row = state.execute("""SELECT rollout_path FROM threads
        WHERE id=? AND archived=0 AND history_mode='paginated'""", (th,)).fetchone()
    if not row or not isinstance(row[0], str) or not cache.UUID.fullmatch(th):
        return False
    path = Path(row[0])
    try:
        return path.is_relative_to(cache.CODEX / "sessions") and cache.regular(path) and path.stat().st_size > 0
    except (OSError, ValueError, RuntimeError):
        return False


def idle(db, th):
    return db.execute("""SELECT 1 FROM thread_turns WHERE thread_id=?
        AND (status IS NULL OR status NOT IN ('completed','failed','interrupted')) LIMIT 1""",
                      (th,)).fetchone() is None


def read(db, key):
    row = db.execute(f"SELECT item_json FROM thread_items WHERE {KEY} AND {KIND} AND {COMPLETE}", key).fetchone()
    return row[0] if row and isinstance(row[0], str) else None


def plan(state, db):
    stats = collections.Counter()
    pairs = []
    seen = set()
    threads = state.execute("""SELECT id FROM threads
        WHERE archived=0 AND history_mode='paginated'""").fetchall()
    for (th,) in threads:
        if not isinstance(th, str) or not eligible(state, th):
            continue
        if not idle(db, th):
            stats["running_threads"] += 1
            continue
        # Do not hold a read transaction during parsing or across threads.
        keys = db.execute(f"""SELECT {cache.ID_FIELDS} FROM thread_items
            WHERE thread_id=? AND {KIND} AND {COMPLETE}
            AND length(CAST(item_json AS BLOB)) BETWEEN ? AND ?""",
                          (th, 2 * MIN_SCRIPT, MAX_ROW)).fetchall()
        for key in keys:
            old = read(db, key)
            new = reduce(old)
            if not new or expand(new) != old or json.loads(old).get("id") != key[2]:
                continue
            pairs.append([*key, cache.text_digest(old), cache.text_digest(new)])
            seen.add(th)
            stats["before_bytes"] += len(old.encode())
            stats["after_bytes"] += len(new.encode())
    stats.update(entries=len(pairs), threads=len(seen))
    return pairs, stats


def unpack(data):
    if len(data) > MAX_MANIFEST:
        raise cache.Incompatible()
    parsed = json.loads(data)
    if not isinstance(parsed, dict) or parsed.get("format") != "derived-actions-v1":
        raise cache.Incompatible()
    pairs = parsed.get("pairs")
    if not isinstance(pairs, list) or not pairs:
        raise cache.Incompatible()
    seen = set()
    for row in pairs:
        if (not isinstance(row, list) or len(row) != 6
                or not all(isinstance(x, str) and 1 <= len(x) <= 256 for x in row[:3])
                or not cache.UUID.fullmatch(row[0]) or type(row[3]) is not int or not 0 <= row[3] < 2**63
                or not all(isinstance(v, str) and HEX.fullmatch(v) for v in row[-2:])
                or row[-2] == row[-1] or tuple(row[:4]) in seen):
            raise cache.Incompatible()
        seen.add(tuple(row[:4]))
    return pairs


def load(path):
    if (not cache.regular(path) or path.stat().st_mode & 0o077
            or path.stat().st_nlink != 1 or path.stat().st_size > MAX_MANIFEST):
        raise cache.Incompatible()
    return unpack(path.read_bytes())


def record(path, pairs):
    # No script or output text in the undo index. The full command stays in the original row.
    data = json.dumps(dict(format="derived-actions-v1", pairs=pairs), separators=(",", ":")).encode()
    if unpack(data) != pairs:
        raise cache.Incompatible()
    with path.open("xb") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    if load(path) != pairs:
        raise cache.Incompatible()


def change(db, state, key, current, replacement):
    supported(cache.CODEX)
    if not eligible(state, key[0]):
        return "unavailable"
    db.execute("BEGIN IMMEDIATE")
    try:
        cache.check_schema(db)
        if not idle(db, key[0]):
            return "running"
        n = db.execute(f"""UPDATE thread_items SET item_json=?
            WHERE {KEY} AND {KIND} AND {COMPLETE} AND item_json=?""", (replacement, *key, current)).rowcount
        if n != 1:
            return "changed"
        if read(db, key) != replacement:
            raise cache.Incompatible()
        db.commit()
        return "written"
    finally:
        if db.in_transaction:
            db.rollback()


def process(db, state, row, mode):
    key = row[:4]
    current = read(db, key)
    if not current or not eligible(state, key[0]):
        return "unavailable"
    digest = cache.text_digest(current)
    if digest == row[-2]:
        if mode != "apply":
            return "original"
        replacement = reduce(current)
        if not replacement or expand(replacement) != current or cache.text_digest(replacement) != row[-1]:
            return "mismatch"
    elif digest == row[-1]:
        replacement = expand(current)
        if not replacement or cache.text_digest(replacement) != row[-2]:
            return "mismatch"
        if mode != "restore":
            return "packed"
    else:
        return "changed"
    if mode not in ("apply", "restore"):
        raise cache.Incompatible()
    return change(db, state, key, current, replacement)


def run(mode, index=None):
    supported(cache.CODEX)
    history = cache.CODEX / "thread_history_1.sqlite"
    if mode not in ("status", "apply", "verify", "restore"):
        raise cache.Incompatible()
    write = mode in ("apply", "restore")
    if write and shutil.disk_usage(cache.CODEX).free < cache.MIN_FREE:
        raise cache.StorageLimit()
    with cache.database(cache.CODEX / "state_5.sqlite") as state, cache.database(
            history, "rw" if write else "ro") as db:
        cache.check_schema(db)
        if mode in ("status", "apply"):
            pairs, stats = plan(state, db)
            print(json.dumps(stats, sort_keys=True), flush=True)
            if mode == "status" or not pairs:
                return 0
            record(index, pairs)
        else:
            pairs = load(index)
        stats = collections.Counter()
        for row in pairs:
            try:
                stats[process(db, state, row, mode)] += 1
            except sqlite3.OperationalError as exc:
                if (getattr(exc, "sqlite_errorcode", -1) & 255) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                stats["busy"] += 1
        print(json.dumps(stats, sort_keys=True))
        return 4 if set(stats) - {"packed", "original", "written"} else 0


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=("status", "apply", "verify", "restore"), nargs="?", default="status")
    p.add_argument("--batch", help="A private local undo index name, required except for status")
    p.add_argument("--allow-cache-write", action="store_true")
    args = p.parse_args()
    if args.mode != "status" and not BATCH.fullmatch(args.batch or ""):
        p.error("Supply a short alphanumeric --batch name without path separators")
    if args.mode in ("apply", "restore") and not args.allow_cache_write:
        p.error("Test on an isolated copy and back up first, then pass --allow-cache-write")
    if os.getuid() == 0:
        raise cache.Incompatible()
    if args.mode == "status":
        return run("status")
    if args.mode == "apply":
        cache.DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    if (cache.DATA.resolve() != cache.DATA or cache.DATA.stat().st_uid != os.getuid()
            or cache.DATA.stat().st_mode & 0o077):
        raise cache.Incompatible()
    index = cache.DATA / f"actions-{args.batch}.json"
    if args.mode == "verify":
        return run("verify", index)
    with (cache.DATA / "write.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 3
        if args.mode == "apply" and (index.exists() or index.is_symlink()):
            p.error("Choose an unused batch name")
        return run(args.mode, index)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (cache.Incompatible, cache.StorageLimit) as exc:
        print("Stopped. Check storage, release, files, manifest and schema.", type(exc).__name__)
        sys.exit(78)
    except Exception as exc:
        print("Stopped.", type(exc).__name__, getattr(exc, "sqlite_errorname", "-"))
        sys.exit(1)
