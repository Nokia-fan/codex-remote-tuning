"""Sample Codex TCP send queues to an explicit IPv4 loopback proxy on Linux."""
import argparse
import datetime as dt
import json
from pathlib import Path
import re
import subprocess
import time

LIMIT = 128 * 1024
OWNER = re.compile(rb'\("codex",pid=([1-9][0-9]*),fd=[0-9]+\)')
COOKIE_FIELD = re.compile(rb"(?<!\S)sk:(\S*)")
COOKIE_VALUE = re.compile(rb"[0-9a-fA-F]{1,16}")
SS = ("/usr/bin/ss", "/usr/sbin/ss", "/bin/ss", "/sbin/ss")


def snapshot(tool, port, pid, split_at_start=False):
    """Ask the kernel for local sockets only. Never include raw rows in the report."""
    peer = f"127.0.0.1:{port}"
    flags = "-HntpOe" if split_at_start else "-HntpO"
    result = subprocess.run(
        [tool, flags, "state", "established", "dst", peer],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=1.5, check=True, env={"LC_ALL": "C"})
    return parse(result.stdout, peer.encode("ascii"), pid, split_at_start)


def socket_cookie(details):
    cookies = COOKIE_FIELD.findall(details)
    if len(cookies) != 1 or not COOKIE_VALUE.fullmatch(cookies[0]):
        return None
    cookie = int(cookies[0], 16)
    if 0 < cookie < (1 << 64) - 1:
        return cookie
    return None


def parse(raw, peer, pid, split_at_start=False):
    queues = []
    wanted_pid = str(pid).encode("ascii") if pid is not None else None
    for row in raw.splitlines():
        fields = row.split(None, 4)
        if not fields:
            continue
        if len(fields) < 4 or not fields[1].isdigit() or len(fields[1]) > 20:
            raise ValueError("unsupported ss output")
        if fields[3] != peer or len(fields) != 5:
            continue
        owners = list(OWNER.finditer(fields[4]))
        if not owners or (wanted_pid is not None and not any(wanted_pid == m[1] for m in owners)):
            continue
        size = int(fields[1])
        if split_at_start:
            queues.append((socket_cookie(fields[4][owners[-1].end():]), size))
        else:
            queues.append(size)
    return queues


class Counts:
    def __init__(self):
        self.polls = self.errors = self.visible = self.high = self.multi = 0
        self.peak = self.peak_total = self.peak_count = self.run = self.longest = 0
        self.last = None

    def add(self, queues, tick):
        self.polls += 1
        if queues is None:
            self.errors += 1
        if queues:
            self.visible += 1
            self.peak_count = max(self.peak_count, len(queues))
            self.peak = max(self.peak, max(queues))
            self.peak_total = max(self.peak_total, sum(queues))
        count = sum(size >= LIMIT for size in (queues or []))
        if self.last is None or not 0 < tick - self.last <= 1.5:
            self.run = 0
        self.last = tick
        self.run = self.run + 1 if count else 0
        self.longest = max(self.longest, self.run)
        self.high += int(count > 0)
        self.multi += int(count > 1)

    def result(self):
        return dict(polls=self.polls, poll_errors=self.errors, visible_samples=self.visible,
                    peak_sockets=self.peak_count, high_samples=self.high,
                    multiple_high_samples=self.multi, longest_high_run=self.longest,
                    peak_sendq_bytes=self.peak if self.visible else None,
                    peak_total_sendq_bytes=self.peak_total if self.visible else None)


class SocketCounts(Counts):
    def __init__(self):
        super().__init__()
        self.last_index = None
        self.runs = {}
        self.longest_socket_run = 0

    def add(self, sockets, tick, index):
        if self.last_index != index - 1:
            self.last = None
        self.last_index = index
        queues = list(sockets.values()) if sockets is not None else None
        super().add(queues, tick)
        previous = self.runs if self.run > 1 else {}
        self.runs = {cookie: previous.get(cookie, 0) + 1
                     for cookie, size in (sockets or {}).items() if size >= LIMIT}
        self.longest_socket_run = max(self.longest_socket_run, max(self.runs.values(), default=0))

    def result(self):
        return dict(super().result(), longest_same_socket_high_run=self.longest_socket_run)


class SplitCounts:
    def __init__(self):
        self.at_start = SocketCounts()
        self.first_seen_later = SocketCounts()
        self.identity_errors = 0

    def add(self, groups, tick, index, identity_error):
        at_start, first_seen_later = groups
        self.at_start.add(at_start, tick, index)
        self.first_seen_later.add(first_seen_later, tick, index)
        self.identity_errors += identity_error

    def result(self):
        return dict(at_start=self.at_start.result(), first_seen_later=self.first_seen_later.result(),
                    identity_error_samples=self.identity_errors)


def watch(tool, port, pid, seconds, by_minute, split_at_start=False):
    total, minutes = Counts(), {}
    split, split_minutes = SplitCounts() if split_at_start else None, {}
    baseline = None
    start = time.monotonic()
    interrupted = False
    try:
        for index in range(seconds):
            delay = start + index - time.monotonic()
            if delay <= -1:
                continue
            if delay > 0:
                time.sleep(delay)
            tick = time.monotonic()
            if tick - start >= seconds:
                break
            minute = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
            try:
                queues = snapshot(tool, port, pid, split_at_start)
            except (OSError, ValueError, subprocess.SubprocessError):
                queues = None
            if split is not None:
                groups = None, None
                identity_error = False
                if queues is not None:
                    sockets = dict(queues)
                    identity_error = None in sockets or len(sockets) != len(queues)
                    if not identity_error:
                        if baseline is None:
                            baseline = set(sockets)
                        at_start, first_seen_later = {}, {}
                        for cookie, size in sockets.items():
                            group = at_start if cookie in baseline else first_seen_later
                            group[cookie] = size
                        groups = at_start, first_seen_later
                    queues = [size for _, size in queues]
                split.add(groups, tick, index, identity_error)
                if by_minute:
                    split_minutes.setdefault(minute, SplitCounts()).add(groups, tick, index, identity_error)
            total.add(queues, tick)
            if by_minute:
                minutes.setdefault(minute, Counts()).add(queues, tick)
    except KeyboardInterrupt:
        interrupted = True
    status = "ok" if total.visible else "no_visible_sockets"
    if not total.polls or total.errors == total.polls:
        status = "unavailable"
    elif total.errors or interrupted or total.polls < seconds or (split and split.identity_errors):
        status = "partial"
    report = dict(status=status, interrupted=interrupted, requested_samples=seconds,
                  threshold_bytes=LIMIT, **total.result())
    if by_minute:
        report["minutes"] = {k: v.result() for k, v in sorted(minutes.items())}
    if split is not None:
        report["split_at_start"] = split.result()
        for minute, counts in split_minutes.items():
            report["minutes"][minute]["split_at_start"] = counts.result()
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True, help="explicit local proxy port")
    parser.add_argument("--pid", type=int, help="optionally restrict to one codex process")
    parser.add_argument("--watch-seconds", type=int, default=30)
    parser.add_argument("--by-minute", action="store_true", help="also show UTC minute buckets")
    parser.add_argument("--split-at-start", action="store_true",
                        help="compare sockets already visible at the first usable sample with later sockets")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535 or not 1 <= args.watch_seconds <= 3600:
        parser.error("port must be 1..65535 and watch time must be 1..3600 seconds")
    if args.pid is not None and args.pid < 1:
        parser.error("pid must be positive")
    tool = next((path for path in SS if Path(path).is_file()), None)
    if tool is None:
        print('{"status":"ss_unavailable"}')
        return 2
    report = watch(tool, args.port, args.pid, args.watch_seconds, args.by_minute, args.split_at_start)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["status"] == "ok" else 2 if report["status"] == "unavailable" else 1


if __name__ == "__main__":
    raise SystemExit(main())
