"""Read-only host-side Codex page, connection and retry counters."""
import argparse
import collections
import contextlib
import datetime as dt
import json
from pathlib import Path
import re
import sqlite3
import time

ROOT = Path.home() / ".codex"
TRANSPORT = "codex_app_server_transport::transport::remote_control::websocket"
PROCESSOR = "codex_app_server::request_processors::thread_processor"
ROUTER = "codex_app_server::transport"
LIFECYCLE = "codex_app_server::request_processors::thread_lifecycle"
OUTGOING = "codex_app_server::outgoing_message"
NOTICE = "app-server event: "
RETRY = "codex_core::responses_retry"
LOAD = "thread/items/list page load finished"
WRITE = "remote control item page write finished"
FULL = "disconnecting slow connection after outbound queue filled"
RESUME = "composing running thread resume response"
WS_UP = "connected to app-server remote control websocket"
WS_READER = "remote control websocket reader disconnected, err: "
WS_CLOSE = WS_READER + "websocket disconnected"
WS_IDLE = WS_READER + "remote control websocket idle timeout"
WS_PONG = WS_READER + "remote control websocket pong timeout"
WS_STOP = "remote control websocket writer was stopped"
WS_REASONS = {WS_CLOSE: "ws_close_frames", WS_IDLE: "ws_idle_timeouts",
              WS_PONG: "ws_pong_timeouts", WS_STOP: "ws_writer_stops"}
FIELDS = re.compile(r'\b([a-z_]+)="?([^\s",}]+)')
PAIR_NS = 180 * 10**9
MAX_PENDING = 4096
COUNTS = ("retained", "matched", "successful_writes", "slow_pages", "slow_small_pages",
          "before_prepare_samples", "wire_bytes",
          "transport_warnings", "queue_disconnects", "resume_events",
          "ws_reader_disconnects", "ws_connected", "ws_recoveries", *WS_REASONS.values(),
          "model_retries", "catalog_warnings", "unparsed", "ambiguous_reads",
          "notifications", "text_deltas", "command_deltas", "peak_notifications_per_second")
PEAKS = ("max_bytes", "max_read_ms", "max_prepare_ms", "max_write_ms",
         "max_after_read_ms", "max_before_prepare_ms", "max_ws_recovery_ms")


def number(fields, name):
    value = fields.get(name, "")
    if value.isascii() and value.isdigit() and len(value) <= 12:
        return int(value)
    return None


def page_event(pending, stamp, process, target, message):
    """Pair by process and request in memory. Do not guess on overlapping reads."""
    marker = LOAD if target == PROCESSOR else WRITE
    fields = dict(FIELDS.findall(message.rpartition(marker)[-1]))
    rid = fields.get("request_id")
    if not rid or len(rid) > 256:
        return "unparsed"
    key = (process, rid)
    if target == PROCESSOR:
        load = number(fields, "duration_ms")
        prior = pending.pop(key, None)
        collision = prior is not None and stamp - prior[0] <= PAIR_NS
        if len(pending) >= MAX_PENDING:
            pending.pop(next(iter(pending)))
        pending[key] = (stamp, None if collision else load)
        if collision:
            return "ambiguous_reads"
        return None if load is not None else "unparsed"
    read = pending.pop(key, None)
    size, write = number(fields, "wire_bytes"), number(fields, "write_ms")
    if size is None or write is None:
        return "unparsed"
    load = elapsed = None
    if read and read[1] is not None and 0 <= stamp - read[0] <= PAIR_NS:
        load, elapsed = read[1], (stamp - read[0]) // 1_000_000
    return (stamp / 1e9, size, write, load, elapsed, fields.get("outcome") == "success")


def blank():
    return dict.fromkeys(COUNTS, 0) | dict.fromkeys(PEAKS)


def add_page(counts, page, prepare=None):
    _, size, write, load, elapsed, success = page
    counts["retained"] += 1
    counts["wire_bytes"] += size
    counts["successful_writes"] += int(success)
    before = None
    if elapsed is not None:
        counts["matched"] += 1
        counts["slow_pages"] += int(elapsed >= 2000)
        counts["slow_small_pages"] += int(elapsed >= 2000 and size <= 64*1024)
        # Per-request residual, not a measured queue wait or a difference of peaks.
        if prepare is not None and elapsed >= prepare + write:
            before = elapsed - prepare - write
            counts["before_prepare_samples"] += 1
    for field, value in zip(PEAKS, (size, load, prepare, write, elapsed, before)):
        if value is not None:
            counts[field] = max(counts[field] or 0, value)


def summarize(rows):
    """Original snapshot API for callers providing four-column page rows."""
    pending, pages, warnings = {}, [], 0
    for ts, ns, target, message in rows:
        if not message:
            continue
        if target == TRANSPORT and message.startswith(WS_UP):
            continue
        if target == TRANSPORT and WRITE not in message:
            warnings += 1
        elif target in (PROCESSOR, TRANSPORT):
            page = page_event(pending, ts * 10**9 + ns, None, target, message)
            if isinstance(page, tuple):
                pages.append(page)
    return pages, warnings


def metrics(pages, warnings):
    counts = blank()
    counts["transport_warnings"] = warnings
    for page in pages:
        add_page(counts, page)
    return dict(window_seconds=900, **counts)


class Report:
    def __init__(self, by_minute=False, first_full_second=None):
        self.total = blank()
        self.minutes = {} if by_minute else None
        self.pending = {}
        self.ws_pending = {}
        self.per_second = collections.Counter()
        self.text = collections.Counter()
        self.commands = collections.Counter()
        self.disconnect_seconds = set()
        self.first_full_second = first_full_second
        self.polls = self.poll_errors = self.resets = 0

    def add(self, ts, ns, process, target, level, message):
        if not isinstance(message, str):
            return
        delta = reason = recovery = None
        if target == ROUTER:
            # SQL filters for the exact queue-full warning, excluding other disconnects.
            event = "queue_disconnects"
            self.disconnect_seconds.add(ts)
        elif target == OUTGOING:
            event = "notifications"
            self.per_second[ts] += 1
            if message.startswith(NOTICE + "item/agentMessage/delta"):
                self.text[ts] += 1
                delta = "text_deltas"
            elif message.startswith(NOTICE + "item/commandExecution/outputDelta"):
                self.commands[ts] += 1
                delta = "command_deltas"
        elif target == LIFECYCLE:
            event = "resume_events"
        elif target == RETRY:
            event = "model_retries"
        elif target.startswith("codex_models_manager::"):
            event = "catalog_warnings"
        elif target == TRANSPORT and WRITE not in message:
            stamp = ts * 10**9 + ns
            if level == "INFO" and message.startswith(WS_UP):
                event = "ws_connected"
                prior = self.ws_pending.pop(process, None)
                if prior is not None and 0 <= stamp - prior <= PAIR_NS:
                    recovery = (stamp - prior) // 1_000_000
            elif level in ("WARN", "ERROR"):
                event = "transport_warnings"
                reason = WS_REASONS.get(message)
                if message.startswith(WS_READER):
                    delta = "ws_reader_disconnects"
                    if process:
                        if process not in self.ws_pending and len(self.ws_pending) >= MAX_PENDING:
                            self.ws_pending.pop(next(iter(self.ws_pending)))
                        # Two reader exits before a connect leave an ambiguous interval.
                        self.ws_pending[process] = None if process in self.ws_pending else stamp
            else:
                return
        else:
            event = page_event(self.pending, ts * 10**9 + ns, process, target, message)
        if event is None:
            return
        targets = [self.total]
        if self.minutes is not None:
            minute = ts // 60
            if minute not in self.minutes:
                self.minutes[minute] = blank()
            targets.append(self.minutes[minute])
        if isinstance(event, tuple):
            prep = number(dict(FIELDS.findall(message.rpartition(WRITE)[-1])), "prepare_ms")
            for counts in targets:
                add_page(counts, event, prep)
        else:
            for counts in targets:
                counts[event] += 1
                if event == "notifications":
                    counts["peak_notifications_per_second"] = max(
                        counts["peak_notifications_per_second"], self.per_second[ts])
                if delta:
                    counts[delta] += 1
                if reason:
                    counts[reason] += 1
                if recovery is not None:
                    counts["ws_recoveries"] += 1
                    counts["max_ws_recovery_ms"] = max(counts["max_ws_recovery_ms"] or 0, recovery)

    def before_disconnect(self):
        # Use complete wall-clock seconds. Keep the disconnect second separate,
        # since that bucket can include events logged after the warning.
        windows = {}
        for end in sorted(self.disconnect_seconds):
            start = end - 10
            if self.first_full_second is not None:
                start = max(start, self.first_full_second)
            span = range(start, end)
            window = dict(span_seconds=len(span),
                          notifications=sum(self.per_second[t] for t in span),
                          text_deltas=sum(self.text[t] for t in span),
                          command_deltas=sum(self.commands[t] for t in span),
                          disconnect_second_notifications=self.per_second[end])
            minute = end // 60
            if minute not in windows or window["notifications"] > windows[minute]["notifications"]:
                windows[minute] = window
        return windows

    def result(self, seconds):
        windows = self.before_disconnect()
        info = dict(window_seconds=seconds, polls=self.polls, poll_errors=self.poll_errors,
                    log_resets=self.resets,
                    busiest_before_disconnect=max(windows.values(),
                        key=lambda w: w["notifications"], default=None), **self.total)
        if self.minutes is not None:
            info["minutes"] = {
                dt.datetime.fromtimestamp(t * 60, dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ"):
                    dict(counts, busiest_before_disconnect=windows.get(t))
                for t, counts in sorted(self.minutes.items())}
        return info


# Only request relevant events, never dump the log or a raw error string.
FILTER = """
 (target=? AND instr(feedback_log_body,?)>0)
 OR (target=? AND (level IN ('WARN','ERROR') OR instr(feedback_log_body,?)>0
                   OR (level='INFO' AND instr(feedback_log_body,?)=1)))
 OR (target=? AND instr(feedback_log_body,?)>0)
 OR (target=? AND instr(feedback_log_body,?)>0)
 OR (level IN ('WARN','ERROR') AND (
     (target=? AND instr(feedback_log_body,?)>0)
     OR target=? OR target GLOB 'codex_models_manager::*'))
"""
ARGS = (PROCESSOR, LOAD, TRANSPORT, WRITE, WS_UP, LIFECYCLE, RESUME, OUTGOING, NOTICE, ROUTER, FULL, RETRY)


@contextlib.contextmanager
def database(root):
    path = root / "logs_2.sqlite"
    with contextlib.closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=0.5)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        yield db


def history(root):
    with database(root) as db:
        rows = db.execute(f"""SELECT ts,ts_nanos,target,feedback_log_body FROM logs
            WHERE ts>=? AND (target=? OR target=?) AND ({FILTER})
              AND NOT (target=? AND level='INFO' AND instr(feedback_log_body,?)=1)
            ORDER BY ts,ts_nanos,id""",
            (int(time.time())-900, PROCESSOR, TRANSPORT, *ARGS, TRANSPORT, WS_UP))
        return summarize(rows)


def read_events(db, report, start, end, after=None):
    fields = {r[1] for r in db.execute("PRAGMA table_info(logs)")}
    process = "process_uuid" if "process_uuid" in fields else "NULL"
    # A timestamp index can rescan the whole watch window every two seconds.
    # The managed schema uses an integer primary key for the incremental scan.
    hint = "NOT INDEXED" if after is not None else ""
    cursor_filter = "AND id>?" if after is not None else ""
    bounds = (start, end) if after is None else (start, end, after)
    rows = db.execute(f"""SELECT ts,ts_nanos,{process},target,level,
        CASE WHEN target=? THEN substr(feedback_log_body,instr(feedback_log_body,?),80)
             WHEN target=? THEN substr(feedback_log_body,instr(feedback_log_body,?),2048)
             WHEN target=? AND instr(feedback_log_body,?)>0
                 THEN substr(feedback_log_body,instr(feedback_log_body,?),2048)
             WHEN target=? THEN CASE
                 WHEN level='INFO' THEN ?
                 WHEN feedback_log_body IN (?,?,?,?) THEN feedback_log_body
                 WHEN instr(feedback_log_body,?)=1 THEN ?
                 ELSE '' END
             ELSE '' END
        FROM logs {hint} WHERE ts>=? AND ts<? {cursor_filter} AND ({FILTER}) ORDER BY ts,ts_nanos,id""",
        (OUTGOING, NOTICE, PROCESSOR, LOAD, TRANSPORT, WRITE, WRITE,
         TRANSPORT, WS_UP, *WS_REASONS, WS_READER, WS_READER, *bounds, *ARGS))
    # Only the incremental batch must be atomic. A mid-fetch failure is retried
    # from the old high-water mark, without counting its first rows twice.
    if after is not None:
        rows = rows.fetchall()
    for row in rows:
        report.add(*row)
    report.polls += 1


def snapshot(root, start, end, by_minute=False):
    report = Report(by_minute, start)
    with database(root) as db:
        read_events(db, report, start, end)
    return report.result(end-start)


def watch(root, seconds, by_minute=False, interval=2):
    """Foreground only. Advance through committed rows in short read transactions."""
    path = root / "logs_2.sqlite"
    with database(root) as db:
        last = db.execute("SELECT max(id) FROM logs").fetchone()[0] or 0
        inode = path.stat().st_ino
    start = int(time.time())
    report = Report(by_minute, start+1)
    began = time.monotonic()
    interrupted = False
    try:
        while (left := began + seconds - time.monotonic()) > 0:
            time.sleep(min(interval, left))
            try:
                with database(root) as db:
                    new_inode = path.stat().st_ino
                    top = db.execute("SELECT max(id) FROM logs").fetchone()[0] or 0
                    if inode != new_inode or top < last:
                        report.pending.clear()
                        report.ws_pending.clear()
                        last = 0
                        report.resets += 1
                    inode = new_inode
                    read_events(db, report, start, int(time.time())+1, last)
                    last = top
            except (OSError, sqlite3.Error):
                report.poll_errors += 1
    except KeyboardInterrupt:
        interrupted = True
    elapsed = round(time.monotonic() - began, 2)
    return dict(mode="watch", interrupted=interrupted, **report.result(elapsed))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--minutes", type=int, help="Snapshot length, 1 to 1440 (default 15)")
    parser.add_argument("--at", help="Start of a snapshot, ISO 8601 including UTC offset")
    parser.add_argument("--watch-seconds", type=int, help="Observe only new events for 1 to 3600 seconds")
    parser.add_argument("--by-minute", action="store_true", help="Include UTC minutes with events")
    args = parser.parse_args()
    if args.watch_seconds is not None:
        if args.at is not None or args.minutes is not None or not 1 <= args.watch_seconds <= 3600:
            parser.error("Choose a snapshot or --watch-seconds 1..3600")
    else:
        minutes = 15 if args.minutes is None else args.minutes
        if not 1 <= minutes <= 1440:
            parser.error("--minutes must be 1..1440")
        if args.at is not None:
            try:
                stamp = dt.datetime.fromisoformat(args.at)
                if stamp.tzinfo is None or stamp.microsecond:
                    raise ValueError
                start = int(stamp.timestamp())
            except (OSError, OverflowError, ValueError):
                parser.error("Use ISO 8601 with an explicit UTC offset and whole seconds")
        else:
            start = int(time.time()) + 1 - minutes*60
    try:
        if args.watch_seconds is not None:
            result = watch(ROOT, args.watch_seconds, args.by_minute)
        else:
            result = snapshot(ROOT, start, start+minutes*60, args.by_minute)
    except (sqlite3.Error, OSError, OverflowError, TypeError, ValueError):
        print('{"status":"logs_unavailable"}')
        return 2
    print(json.dumps(result, sort_keys=True))
    return 1 if result["poll_errors"] or result["log_resets"] or result.get("interrupted") else 0


if __name__ == "__main__":
    raise SystemExit(main())
