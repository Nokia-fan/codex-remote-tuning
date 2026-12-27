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
SS = ("/usr/bin/ss", "/usr/sbin/ss", "/bin/ss", "/sbin/ss")


def snapshot(tool, port, pid):
    """Ask the kernel for local sockets only. Never include raw rows in the report."""
    peer = f"127.0.0.1:{port}"
    result = subprocess.run(
        [tool, "-HntpO", "state", "established", "dst", peer],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=1.5, check=True, env={"LC_ALL": "C"})
    return parse(result.stdout, peer.encode("ascii"), pid)


def parse(raw, peer, pid):
    queues = []
    for row in raw.splitlines():
        fields = row.split(None, 4)
        if not fields:
            continue
        if len(fields) < 4 or not fields[1].isdigit() or len(fields[1]) > 20:
            raise ValueError("unsupported ss output")
        if fields[3] != peer or len(fields) != 5:
            continue
        owners = OWNER.findall(fields[4])
        if owners and (pid is None or str(pid).encode("ascii") in owners):
            queues.append(int(fields[1]))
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


def watch(tool, port, pid, seconds, by_minute):
    total, minutes = Counts(), {}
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
                queues = snapshot(tool, port, pid)
            except (OSError, ValueError, subprocess.SubprocessError):
                queues = None
            total.add(queues, tick)
            if by_minute:
                minutes.setdefault(minute, Counts()).add(queues, tick)
    except KeyboardInterrupt:
        interrupted = True
    status = "ok" if total.visible else "no_visible_sockets"
    if not total.polls or total.errors == total.polls:
        status = "unavailable"
    elif total.errors or interrupted or total.polls < seconds:
        status = "partial"
    report = dict(status=status, interrupted=interrupted, requested_samples=seconds,
                  threshold_bytes=LIMIT, **total.result())
    if by_minute:
        report["minutes"] = {k: v.result() for k, v in sorted(minutes.items())}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True, help="explicit local proxy port")
    parser.add_argument("--pid", type=int, help="optionally restrict to one codex process")
    parser.add_argument("--watch-seconds", type=int, default=30)
    parser.add_argument("--by-minute", action="store_true", help="also show UTC minute buckets")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535 or not 1 <= args.watch_seconds <= 3600:
        parser.error("port must be 1..65535 and watch time must be 1..3600 seconds")
    if args.pid is not None and args.pid < 1:
        parser.error("pid must be positive")
    tool = next((path for path in SS if Path(path).is_file()), None)
    if tool is None:
        print('{"status":"ss_unavailable"}')
        return 2
    report = watch(tool, args.port, args.pid, args.watch_seconds, args.by_minute)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["status"] == "ok" else 2 if report["status"] == "unavailable" else 1


if __name__ == "__main__":
    raise SystemExit(main())
