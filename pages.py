"""Read-only aggregate page timing for local Codex logs."""
from pathlib import Path
import sqlite3
import time
import re
import json

ROOT = Path.home() / ".codex"
TRANSPORT = "codex_app_server_transport::transport::remote_control::websocket"
PROCESSOR = "codex_app_server::request_processors::thread_processor"


def history(root):
    path = root / "logs_2.sqlite"
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
    try:
        db.execute("PRAGMA query_only=ON")
        rows = db.execute("""
            SELECT ts, ts_nanos, target, feedback_log_body
            FROM logs
            WHERE ts>=? AND (
                (target=? AND feedback_log_body LIKE '%thread/items/list page load finished%')
                OR (target=? AND feedback_log_body LIKE '%remote control item page write finished%')
                OR (target=? AND level IN ('WARN','ERROR'))
            ) ORDER BY ts,ts_nanos,id
        """, (int(time.time())-900, PROCESSOR, TRANSPORT, TRANSPORT))
        return summarize(rows)
    finally:
        db.close()


def summarize(rows):
    # Match requests in memory. Never return identifiers or raw log text.
    ready, pages, warnings = {}, [], 0
    for ts, ns, target, message in rows:
        if not message:
            continue
        when = ts + ns / 1e9
        if target == PROCESSOR:
            line = message.rpartition("thread/items/list page load finished")[-1]
        elif "remote control item page write finished" in message:
            line = message.rpartition("remote control item page write finished")[-1]
        else:
            warnings += 1
            continue
        vals = dict(re.findall(r'\b([a-z_]+)="?([^\s",}]+)', line))
        key = vals.get("request_id")
        if not key:
            continue
        if target == PROCESSOR:
            load = vals.get("duration_ms", "")
            if load.isascii() and load.isdigit() and len(load) <= 12:
                ready[key] = when, int(load)
            continue
        try:
            size, write = int(vals["wire_bytes"]), int(vals["write_ms"])
        except (KeyError, ValueError):
            continue
        if not (0 <= size <= 10**12 and 0 <= write <= 10**9):
            continue
        done, load = ready.pop(key, (None, None))
        elapsed = round(1000 * (when - done)) if done is not None else None
        pages.append((when, size, write, load, elapsed, vals.get("outcome") == "success"))
    return pages, warnings



def metrics(pages, warnings):
    paired = [p[4] for p in pages if p[4] is not None]
    return dict(window_seconds=900, retained=len(pages), matched=len(paired),
                successful_writes=sum(p[5] for p in pages), transport_warnings=warnings,
                max_bytes=max((p[1] for p in pages), default=None),
                max_write_ms=max((p[2] for p in pages), default=None),
                max_after_read_ms=max(paired, default=None))


if __name__ == "__main__":
    try:
        print(json.dumps(metrics(*history(ROOT)), sort_keys=True))
    except sqlite3.Error:
        print('{"status":"logs_unavailable"}')
        raise SystemExit(2)
