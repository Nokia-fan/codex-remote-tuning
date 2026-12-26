"""Local-only receipt check for paginated Codex conversations. No sending or deleting."""
import argparse
import asyncio
from contextlib import closing
import getpass
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
import warnings


ROOT = Path.home() / ".codex"
MAX_PAGES = 4
PAGE_SIZE = 10
MAX_INPUT = 8192
STATES = {"inProgress", "completed", "failed", "interrupted"}


def connect(root, name):
    db = sqlite3.connect((root/name).as_uri()+"?mode=ro", uri=True, timeout=1)
    db.execute("PRAGMA query_only=ON")
    return db


def find_threads(root, project, title):
    # A basename could be shared by unrelated worktrees. Require an exact working directory.
    sql = """SELECT id,created_at_ms FROM threads
             WHERE cwd=? AND history_mode='paginated' AND archived=0"""
    params = [project]
    if title is not None:
        sql += " AND (name=? OR title=?)"
        params.extend([title, title])
    with closing(connect(root, "state_5.sqlite")) as db:
        return db.execute(sql, params).fetchall()


def pending_summary(root, project):
    """Read only queue metadata and the latest turn state. No RPC or message text."""
    threads = find_threads(root, project, None)
    if not threads:
        return {"status": "no_paginated_threads"}
    pending = {}
    with closing(connect(root, "queue_1.sqlite")) as db:
        db.execute("BEGIN")
        for thread, _ in threads:
            row = db.execute("""
                SELECT count(*), min(created_at_ms), max(created_at_ms),
                       count(CASE WHEN typeof(created_at_ms) = 'integer' THEN 1 END)
                FROM queued_items WHERE thread_id=?""", (thread,)).fetchone()
            if row[0]:
                pending[thread] = row

    now = time.time_ns() // 1_000_000
    total = sum(row[0] for row in pending.values())
    valid = all(n == good and 0 < first <= last <= now
                for n, first, last, good in pending.values())
    oldest = now - min(row[1] for row in pending.values()) if pending and valid else None
    active = done = 0
    if pending:
        try:
            with closing(connect(root, "thread_history_1.sqlite")) as db:
                db.execute("BEGIN")
                for thread, (count, *_) in pending.items():
                    row = db.execute("""
                        SELECT status FROM thread_turns WHERE thread_id=?
                        ORDER BY rollout_ordinal DESC LIMIT 1""", (thread,)).fetchone()
                    if row and row[0] == "inProgress":
                        active += count
                    elif row and row[0] in STATES:
                        done += count
        except sqlite3.Error:
            # Keep the independent queue count. Do not classify a partial turn scan.
            active = done = 0
    unknown = total - active - done
    return dict(status="ok" if valid and not unknown else "partial",
                pending_inputs=total, threads_with_pending=len(pending),
                oldest_pending_ms=oldest, inputs_in_running_threads=active,
                inputs_in_finished_threads=done, inputs_with_unknown_turn=unknown)


def matches(parts, needle):
    if not isinstance(parts, list):
        raise ValueError
    matched = False
    for part in parts:
        if not isinstance(part, dict) or not isinstance(part.get("type"), str):
            raise ValueError
        if part.get("type") == "text":
            if not isinstance(part.get("text"), str):
                raise ValueError
            if needle in part["text"]:
                matched = True
    return matched


async def queue_snapshot(root, thread, needle, timeout=5):
    """Return matching inputs in memory only. An incomplete queue is never an empty one."""
    import aiohttp

    sock = root/"app-server-control"/"app-server-control.sock"
    # The managed daemon can point this path at a per-user runtime directory.
    if sock.lstat().st_uid != os.getuid():
        raise OSError
    sock = sock.resolve(strict=True)
    if not sock.is_socket() or sock.stat().st_uid != os.getuid():
        raise OSError
    async with asyncio.timeout(timeout), aiohttp.ClientSession(
        connector=aiohttp.UnixConnector(path=str(sock)), trust_env=False
    ) as session, session.ws_connect("http://localhost/", max_msg_size=4*1024*1024) as ws:
        async def request(number, method, params):
            await ws.send_json(dict(id=number, method=method, params=params))
            while True:
                msg = await ws.receive_json()
                if "method" in msg or type(msg.get("id")) is not int or msg["id"] != number:
                    continue
                if "error" in msg or not isinstance(msg.get("result"), dict):
                    raise ValueError
                return msg["result"]

        await request(0, "initialize", dict(
            clientInfo=dict(name="remote_receipt_check", version="1.0"),
            capabilities=dict(experimentalApi=True)))
        await ws.send_json(dict(method="initialized"))
        found, seen, cursors = [], set(), set()
        args = dict(threadId=thread, limit=PAGE_SIZE)
        for page in range(1, MAX_PAGES+1):
            result = await request(page, "thread/queue/list", args)
            items = result.get("data")
            if not isinstance(items, list) or len(items) > PAGE_SIZE:
                raise ValueError
            for item in items:
                key = item["id"]
                if not isinstance(key, str) or not key or key in seen:
                    raise ValueError
                seen.add(key)
                if matches(item["input"], needle):
                    found.append((item.get("clientUserMessageId"), item["input"]))
            cursor = result.get("nextCursor")
            if cursor is None:
                return found
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise ValueError
            cursors.add(cursor)
            args["cursor"] = cursor
        raise ValueError


MESSAGES = """
SELECT u.created_at_ms, t.status, u.item_json,
       (SELECT a.created_at_ms FROM thread_items a
        WHERE a.thread_id=u.thread_id AND a.turn_id=u.turn_id
          AND a.rollout_ordinal>u.rollout_ordinal AND a.item_type='agentMessage'
        ORDER BY a.rollout_ordinal LIMIT 1),
       (SELECT a.created_at_ms FROM thread_items a
        WHERE a.thread_id=u.thread_id AND a.turn_id=u.turn_id
          AND a.rollout_ordinal>u.rollout_ordinal AND a.item_type='commandExecution'
        ORDER BY a.rollout_ordinal LIMIT 1),
       NOT EXISTS(SELECT 1 FROM thread_items a WHERE a.thread_id=u.thread_id
                  AND a.item_type='userMessage' AND a.rollout_ordinal<u.rollout_ordinal)
FROM thread_items u LEFT JOIN thread_turns t
ON t.thread_id=u.thread_id AND t.turn_id=u.turn_id
WHERE u.thread_id=? AND u.item_type='userMessage' AND u.created_at_ms>=?
"""


def gap(start, end):
    return end-start if type(start) is int and type(end) is int and end >= start > 0 else None


def saved_messages(root, threads, cutoff, needle, pending):
    count, latest, duplicates = 0, None, set()
    last_stamp = -1
    with closing(connect(root, "thread_history_1.sqlite")) as db:
        db.execute("BEGIN")
        for thread, created in threads:
            for stamp, state, raw, reply, command, first in db.execute(MESSAGES, (thread, cutoff)):
                record = json.loads(raw)
                content = record["content"]
                if not matches(content, needle):
                    continue
                count += 1
                if stamp > last_stamp:
                    last_stamp = stamp
                    latest = dict(
                        turn_status=state if state in STATES else "unknown",
                        creation_to_first_input_ms=gap(created, stamp) if first else None,
                        later_reply_ms=gap(stamp, reply), later_command_ms=gap(stamp, command))
                client = record.get("clientId")
                for i, (other, parts) in enumerate(pending):
                    if (isinstance(client, str) and client and isinstance(other, str) and other
                            and client != other and parts == content):
                        duplicates.add(i)
    return count, latest, len(duplicates)


async def check(root, project, needle, minutes, title=None):
    if not needle.strip() or (title is not None and not title.strip()):
        return {"status": "missing_input"}
    threads = find_threads(root, project, title)
    if title is not None and len(threads) != 1:
        return {"status": "thread_not_unique_or_missing"}
    if not threads:
        return {"status": "no_paginated_threads"}
    pending = None
    queue = "not_checked"
    if title is not None:
        try:
            pending = await queue_snapshot(root, threads[0][0], needle)
            queue = "checked"
        except Exception:
            # Never include socket error text, input or RPC data in a report.
            queue = "unavailable"
    cutoff = int(time.time()*1000) - minutes*60_000
    count, latest, duplicates = saved_messages(root, threads, cutoff, needle, pending or [])
    return dict(status="partial" if queue == "unavailable" else "ok",
                history_minutes=minutes, recorded=count, latest=latest, queue=queue,
                pending_matches=len(pending) if pending is not None else None,
                same_input_different_id=duplicates if pending is not None else None)


def read_private(prompt):
    if sys.stdin.isatty():
        # Refuse the echoing fallback if this terminal cannot hide input.
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            line = getpass.getpass(prompt)
    else:
        line = sys.stdin.readline(MAX_INPUT+2).rstrip("\r\n")
    if not line.strip() or len(line) > MAX_INPUT:
        raise ValueError
    return line


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=Path.cwd(),
                        help="Exact host working directory (defaults to current directory)")
    parser.add_argument("--minutes", type=int, help="Saved history lookback, 1..1440 (default 30)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--queue", action="store_true",
                      help="Read exact conversation title first, then the message fragment")
    mode.add_argument("--pending", action="store_true",
                      help="Project queue age and turn states only, no prompt or RPC")
    args = parser.parse_args()
    if args.pending:
        if args.minutes is not None:
            parser.error("--pending always covers the current queue. Omit --minutes")
        try:
            project = str(args.project.expanduser().resolve())
            result = pending_summary(ROOT, project)
        except (sqlite3.Error, OSError, OverflowError, ValueError, RuntimeError, TypeError):
            result = {"status": "pending_unavailable"}
        print(json.dumps(result, sort_keys=True))
        return {"ok": 0, "partial": 1}.get(result["status"], 2)
    if args.minutes is None:
        args.minutes = 30
    if not 1 <= args.minutes <= 1440:
        parser.error("--minutes must be in 1..1440")
    try:
        title = read_private("Exact conversation title: ") if args.queue else None
        needle = read_private("One line from your message: ")
    except (ValueError, EOFError, KeyboardInterrupt, OSError, getpass.GetPassWarning):
        print('{"status":"missing_or_invalid_input"}')
        return 2
    try:
        project = str(args.project.expanduser().resolve())
        result = asyncio.run(check(ROOT, project, needle, args.minutes, title))
    except (sqlite3.Error, ValueError, KeyError, TypeError, OSError, OverflowError,
            RecursionError, AttributeError, RuntimeError):
        result = {"status": "history_unavailable"}
    print(json.dumps(result, sort_keys=True))
    return {"ok": 0, "partial": 1}.get(result["status"], 2)


if __name__ == "__main__":
    raise SystemExit(main())
