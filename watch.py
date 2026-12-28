"""Observe local TCP send queues and new Codex log events in parallel on Linux."""

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


DIRECTORY = Path(__file__).resolve().parent
TCP_FIELDS = ("polls", "poll_errors", "visible_samples", "peak_sockets", "high_samples",
              "multiple_high_samples", "longest_high_run", "peak_sendq_bytes", "peak_total_sendq_bytes")
GROUP_FIELDS = (*TCP_FIELDS, "longest_same_socket_high_run")
PAGE_FIELDS = ("retained", "matched", "slow_pages", "max_after_read_ms", "queue_disconnects",
               "ws_reader_disconnects")
PAGE_STAGE_PEAKS = ("max_read_ms", "max_before_prepare_ms", "max_prepare_ms", "max_write_ms")
PAGE_EXTRA_FIELDS = (*PAGE_STAGE_PEAKS, "before_prepare_samples", "slow_small_pages", "successful_writes",
                     "resume_events", "notifications", "model_retries", "ws_pong_timeouts",
                     "ws_idle_timeouts", "ws_close_frames", "ws_recoveries")
PAGE_POLLS = ("polls", "poll_errors", "log_resets")
NULLABLE = {"peak_sendq_bytes", "peak_total_sendq_bytes", "max_after_read_ms", *PAGE_STAGE_PEAKS}
TCP_CODES = {"ok": 0, "no_visible_sockets": 1, "partial": 1, "unavailable": 2, "ss_unavailable": 2}


def read_probe(process, timeout, error=None):
    output, _ = process.communicate(timeout=timeout)
    try:
        raw = json.loads(output)
    except (ValueError, RecursionError):
        raw = None
    if not isinstance(raw, dict):
        return {}, process.returncode, error or "invalid_output"
    return raw, process.returncode, error


def signal_group(process, sig):
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass


def collect(port, pid, seconds, by_minute):
    common = ["--watch-seconds", str(seconds)]
    if by_minute:
        common.append("--by-minute")
    pressure_args = ["--port", str(port), "--split-at-start"]
    if pid is not None:
        pressure_args.extend(["--pid", str(pid)])
    commands = {"tcp": ("pressure.py", *pressure_args), "pages": ("pages.py",)}
    jobs, outcomes = {}, {}
    interrupted = False

    def stop(*_):
        nonlocal interrupted
        interrupted = True

    handlers = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    deadline = time.monotonic() + seconds + 4
    try:
        for name, (script, *args) in commands.items():
            if interrupted:
                break
            try:
                jobs[name] = subprocess.Popen(
                    [sys.executable, "-IBS", str(DIRECTORY / script), *args, *common],
                    stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, start_new_session=True)
            except OSError:
                outcomes[name] = {}, None, "launch_failed"
        # Both probes finish measuring before they write their JSON reports.
        for name, process in jobs.items():
            while not interrupted and (remaining := deadline - time.monotonic()) > 0:
                try:
                    outcomes[name] = read_probe(process, min(0.25, remaining))
                except subprocess.TimeoutExpired:
                    continue
                break
    finally:
        try:
            reason = "interrupted" if interrupted else "timeout"
            remaining = {name: process for name, process in jobs.items() if name not in outcomes}
            for process in remaining.values():
                signal_group(process, signal.SIGINT)
            grace = time.monotonic() + 1
            try:
                for name, process in remaining.items():
                    try:
                        outcomes[name] = read_probe(process, max(0, grace - time.monotonic()), reason)
                    except subprocess.TimeoutExpired:
                        pass
            finally:
                pending = {name: process for name, process in remaining.items() if name not in outcomes}
                for process in pending.values():
                    signal_group(process, signal.SIGKILL)
                for name, process in pending.items():
                    try:
                        process.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        pass
                    finally:
                        process.stdout.close()
                    outcomes[name] = {}, process.returncode, reason
            for name in commands:
                outcomes.setdefault(name, ({}, None, reason))
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)
    return outcomes, interrupted


def numbers(row, fields):
    if not isinstance(row, dict):
        return {}
    result = {}
    for key in fields:
        value = row.get(key)
        if (type(value) is int and 0 <= value < 2**63) or (value is None and key in NULLABLE and key in row):
            result[key] = value
    return result


def tcp_metrics(row):
    metrics = numbers(row, TCP_FIELDS)
    split = row.get("split_at_start")
    if isinstance(split, dict):
        metrics["split_at_start"] = {
            **numbers(split, ("identity_error_samples",)),
            "at_start": numbers(split.get("at_start"), GROUP_FIELDS),
            "first_seen_later": numbers(split.get("first_seen_later"), GROUP_FIELDS),
        }
    return metrics


def utc_minutes(report):
    rows = report.get("minutes")
    if not isinstance(rows, dict):
        return {}
    valid = {}
    for minute, row in rows.items():
        if not isinstance(row, dict) or not isinstance(minute, str) or len(minute) != 17:
            continue
        try:
            parsed = dt.datetime.strptime(minute, "%Y-%m-%dT%H:%MZ")
        except ValueError:
            continue
        if parsed.strftime("%Y-%m-%dT%H:%MZ") == minute:
            valid[minute] = row
    return valid


def summarize_probe(name, outcome, seconds, by_minute):
    raw, exit_code, error = outcome
    raw_status = raw.get("status")
    interrupted = raw.get("interrupted") is True
    if name == "tcp":
        metrics = tcp_metrics(raw)
        metrics.update(numbers(raw, ("threshold_bytes",)))
        expected = TCP_CODES.get(raw_status) if isinstance(raw_status, str) else None
        split = metrics.get("split_at_start", {})
        complete = (all(key in metrics for key in TCP_FIELDS)
                    and "identity_error_samples" in split
                    and all(len(split.get(key, {})) == len(GROUP_FIELDS)
                            for key in ("at_start", "first_seen_later")))
        has_polls = metrics.get("polls", 0) > metrics.get("poll_errors", 0)
        gaps = (not complete or raw_status == "partial" or metrics.get("poll_errors", 0) > 0
                or metrics.get("polls") != seconds or split.get("identity_error_samples", 0) > 0)
        status = "ok" if metrics.get("visible_samples", 0) else "no_visible_sockets"
    else:
        metrics = numbers(raw, (*PAGE_FIELDS, *PAGE_EXTRA_FIELDS, *PAGE_POLLS))
        has_polls = metrics.get("polls", 0) > 0
        gaps = (not all(key in metrics for key in (*PAGE_FIELDS, *PAGE_POLLS)) or metrics.get("poll_errors", 0) > 0
                or metrics.get("log_resets", 0) > 0)
        expected = None
        if raw.get("mode") == "watch":
            expected = int(bool(metrics.get("poll_errors") or metrics.get("log_resets") or interrupted))
        elif raw_status == "logs_unavailable":
            expected = 2
        status = "ok"
    if exit_code not in (None, 0, 1, 2) and error not in ("interrupted", "timeout"):
        error = "unexpected_exit"
    elif expected is None:
        error = error or "invalid_output"
    elif exit_code != expected:
        error = error or "unexpected_exit"
    if not has_polls:
        reported_unavailable = raw_status == ("ss_unavailable" if name == "tcp" else "logs_unavailable")
        status = raw_status if reported_unavailable else "unavailable"
    elif gaps or interrupted or error or (by_minute and not isinstance(raw.get("minutes"), dict)):
        status = "partial"
    metrics.update(status=status, exit_code=exit_code)
    if error:
        metrics["error"] = error
    return metrics, has_polls


def slow_page_tcp_status(tcp, complete_watch):
    if tcp is None:
        return "no_tcp_samples"
    if tcp.get("high_samples", 0) > 0:
        return "high_seen"
    # The requested watch can start or finish within a UTC bucket.
    polls = tcp.get("polls")
    if not complete_watch or not polls or tcp.get("poll_errors") != 0 or tcp.get("high_samples") != 0:
        return "incomplete"
    visible = tcp.get("visible_samples")
    if visible == 0:
        return "no_visible_sockets"
    return "no_high_with_visible_samples" if visible == polls else "incomplete"


def summarize(outcomes, seconds, by_minute, interrupted):
    tcp, tcp_usable = summarize_probe("tcp", outcomes["tcp"], seconds, by_minute)
    pages, pages_usable = summarize_probe("pages", outcomes["pages"], seconds, by_minute)
    interrupted |= any(row.get("interrupted") is True for row, _, _ in outcomes.values())
    if interrupted:
        status, exit_code = "interrupted", 130
    elif not (tcp_usable or pages_usable):
        status, exit_code = "unavailable", 2
    elif tcp["status"] in ("ok", "no_visible_sockets") and pages["status"] == "ok":
        status = tcp["status"]
        exit_code = int(status != "ok")
    else:
        status, exit_code = "partial", 1
    report = dict(status=status, requested_seconds=seconds, interrupted=interrupted, tcp=tcp, pages=pages)
    if by_minute:
        tcp_rows, page_rows = (utc_minutes(outcomes[name][0]) for name in ("tcp", "pages"))
        report["minutes"] = minutes = {}
        report["slow_page_tcp_minutes"] = slow_minutes = {}
        complete_watch = tcp["status"] in ("ok", "no_visible_sockets")
        for minute in sorted(tcp_rows.keys() | page_rows.keys()):
            tcp_row = tcp_metrics(tcp_rows[minute]) if minute in tcp_rows else None
            page_row = numbers(page_rows[minute], (*PAGE_FIELDS, *PAGE_EXTRA_FIELDS)) if minute in page_rows else None
            minutes[minute] = row = dict(tcp=tcp_row, pages=page_row)
            if page_row and (page_row.get("slow_pages", 0) or page_row.get("slow_small_pages", 0)):
                coverage = slow_page_tcp_status(tcp_row, complete_watch)
                row["slow_page_tcp_status"] = coverage
                slow_minutes[coverage] = slow_minutes.get(coverage, 0) + 1
    return report, exit_code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True, help="explicit IPv4 loopback proxy port")
    parser.add_argument("--pid", type=int, help="restrict TCP sampling to one Codex process")
    parser.add_argument("--watch-seconds", type=int, default=90, help="sampling duration (default 90 seconds)")
    parser.add_argument("--by-minute", action="store_true", help="include UTC minute buckets")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535 or not 1 <= args.watch_seconds <= 3600:
        parser.error("port must be 1..65535 and watch time must be 1..3600 seconds")
    if args.pid is not None and args.pid < 1:
        parser.error("pid must be positive")
    outcomes, interrupted = collect(args.port, args.pid, args.watch_seconds, args.by_minute)
    report, exit_code = summarize(outcomes, args.watch_seconds, args.by_minute, interrupted)
    print(json.dumps(report, sort_keys=True, separators=(",", ":")))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
