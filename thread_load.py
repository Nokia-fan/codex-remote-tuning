"""Rank recent resume events and estimate history volume without printing thread data."""
import argparse
import asyncio
from collections import Counter
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import time

ROOT = Path.home() / ".codex"
LIFECYCLE = "codex_app_server::request_processors::thread_lifecycle"
RESUME = "composing running thread resume response"
KINDS = {"imageGeneration": "image", "commandExecution": "command",
         "userMessage": "input", "mcpToolCall": "tool"}
MAX_ITEMS = 25000
PAGE = 100


def database(root, name):
    f = root / (name + ".sqlite")
    if f.is_symlink() or not f.is_file() or f.stat().st_uid != os.getuid():
        raise OSError
    db = sqlite3.connect(f.as_uri() + "?mode=ro", uri=True, timeout=0.75)
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        deadline = time.monotonic() + 4
        db.set_progress_handler(lambda: time.monotonic() > deadline, 10000)
        return db
    except BaseException:
        db.close()
        raise


def profile(rows):
    """Use descending, non-overlapping groups. No item payload is fetched into Python."""
    part = Counter()
    first = peak = n = 0
    largest = None
    clipped = False
    for kind, size in rows:
        if n >= MAX_ITEMS:
            clipped = True
            break
        if type(size) is not int or size < 0:
            raise ValueError
        if n % PAGE == 0:
            part.clear()
        n += 1
        part[KINDS.get(kind, "other")] += size
        total = sum(part.values())
        if n <= PAGE:
            first = total
        if total > peak:
            peak = total
            largest = max(part, key=part.get)
    return dict(items_sampled=n, truncated=clipped, first_bytes=first,
                largest_bytes=peak, largest_page_main_category=largest)


def recent(root, minutes, limit, now):
    with closing(database(root, "logs_2")) as logs:
        events = logs.execute("""
            SELECT thread_id, count(*), max(ts) FROM logs
            WHERE ts BETWEEN ? AND ? AND target=? AND thread_id IS NOT NULL
            AND instr(feedback_log_body,?) > 0
            GROUP BY thread_id ORDER BY count(*) DESC, max(ts) DESC, thread_id
            LIMIT 257""", (now - minutes * 60, now, LIFECYCLE, RESUME)).fetchall()
    with closing(database(root, "state_5")) as state:
        candidates = [(t, count, stamp) for t, count, stamp in events[:256]
                      if isinstance(t, str) and state.execute("""
                        SELECT 1 FROM threads WHERE id=? AND archived=0
                        AND history_mode='paginated'""", (t,)).fetchone()]
    selected = candidates[:limit]
    if selected:
        last = max(candidates, key=lambda x: x[2])
        if last not in selected and limit > 1:
            selected[-1] = last
    data = {}
    if selected:
        with closing(database(root, "thread_history_1")) as db:
            for tid, count, stamp in selected:
                rows = db.execute("""SELECT item_type,octet_length(item_json)
                    FROM thread_items WHERE thread_id=? ORDER BY rollout_ordinal DESC LIMIT ?""",
                                  (tid, MAX_ITEMS + 1))
                with closing(rows):
                    data[tid] = dict(resumes=count, last_seen_seconds=now-stamp, **profile(rows))
    return data, len(candidates) > limit or len(events) > 256


async def rpc(ws, index, method, params):
    async with asyncio.timeout(4):
        await ws.send_json(dict(id=index, method=method, params=params))
        while True:
            msg = await ws.receive_json()
            if not isinstance(msg, dict):
                raise ValueError
            if type(msg.get("id")) is int and msg["id"] == index and "method" not in msg:
                if "error" in msg or not isinstance(msg.get("result"), dict):
                    raise ValueError
                return msg["result"]


async def probe(root, data):
    import aiohttp
    s = root / "app-server-control/app-server-control.sock"
    if s.lstat().st_uid != os.getuid():
        raise OSError
    s = s.resolve(strict=True)
    if not s.is_socket() or s.stat().st_uid != os.getuid():
        raise OSError
    connector = aiohttp.UnixConnector(path=str(s))
    async with asyncio.timeout(20), aiohttp.ClientSession(
            connector=connector, trust_env=False) as session, session.ws_connect(
            "http://localhost/", max_msg_size=16 * 1024**2) as ws:
        await rpc(ws, 0, "initialize", dict(clientInfo=dict(name="thread_load_check", version="1"),
                                          capabilities=dict(experimentalApi=True)))
        await ws.send_json(dict(method="initialized"))
        for i, (tid, entry) in enumerate(data.items(), 1):
            start = time.monotonic()
            try:
                result = await rpc(ws, i, "thread/items/list", dict(
                    threadId=tid, limit=PAGE, sortDirection="desc", deferImages=True))
                items = result.get("data")
                if not isinstance(items, list) or len(items) > PAGE:
                    raise ValueError
                entry["probe"] = "ok" if items else "empty"
                entry["local_ms"] = round(1000 * (time.monotonic() - start), 1)
            except TimeoutError:
                entry["probe"] = "timeout"
            except (ValueError, TypeError):
                entry["probe"] = "error"
            await asyncio.sleep(.1)


def run(root, minutes, limit, check):
    try:
        data, more = recent(root, minutes, limit, int(time.time()))
    except (sqlite3.Error, OSError, ValueError):
        return {"status": "history_unavailable"}, 1
    if check and data:
        for item in data.values():
            item["probe"] = "unavailable"
        try:
            asyncio.run(probe(root, data))
        except Exception:
            pass  # Never include paths, identifiers, exception details or RPC payloads.
    status = "sampled" if data else "no_resume_evidence"
    failed = any(row.get("probe") not in (None, "ok", "empty") for row in data.values())
    return dict(status=status, more_candidates=more, candidates=list(data.values())), int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--minutes", type=int, default=30)
    parser.add_argument("--limit", type=int, default=6)
    parser.add_argument("--probe", action="store_true", help="Also read the first page over the local Unix socket")
    args = parser.parse_args()
    if not 1 <= args.minutes <= 240 or not 1 <= args.limit <= 12:
        parser.error("Use 1–240 minutes and a limit of 1–12")
    result, code = run(ROOT, args.minutes, args.limit, args.probe)
    print(json.dumps(result, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
