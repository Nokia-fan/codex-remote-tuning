"""Batch raw stdout for remote noninteractive commands. Never open files or sockets."""
import argparse
import os
import select
import sys
import time

BATCH = 8192
DELAY = 0.25
FIRST_FULL_BATCH = 0.18
HEAD, TAIL = 2048, 4096


def emit(data):
    part = memoryview(data)
    while part:
        written = os.write(1, part)
        if not written:
            raise BrokenPipeError
        part = part[written:]


def complete_prefix(buf):
    """Hold an unfinished UTF-8 code point. Never decode or discard bytes."""
    end = len(buf)
    start = end - 1
    while start >= 0 and end - start < 4 and 0x80 <= buf[start] < 0xC0:
        start -= 1
    if start < 0:
        return end
    lead = buf[start]
    if 0xC2 <= lead <= 0xDF:
        width = 2
    elif 0xE0 <= lead <= 0xEF:
        width = 3
    elif 0xF0 <= lead <= 0xF4:
        width = 4
    else:
        return end
    return start if end - start < width else end


def batch():
    waiting = bytearray()
    deadline = None
    first_flush = time.monotonic() + FIRST_FULL_BATCH
    while True:
        if deadline is not None:
            remain = max(0, deadline - time.monotonic())
            if len(waiting) == BATCH or not remain or not select.select([0], [], [], remain)[0]:
                # An early large write can precede the first command preview.
                # Only pace the first full buffer. Never defer a short EOF.
                pause = first_flush - time.monotonic()
                if len(waiting) == BATCH and pause > 0:
                    time.sleep(pause)
                cut = complete_prefix(waiting)
                if cut:
                    emit(waiting[:cut])
                    del waiting[:cut]
                # At most three pending bytes. Block for more input or EOF.
                deadline = None
                continue
        part = os.read(0, BATCH - len(waiting))
        if not part:
            if waiting:
                emit(waiting)
            return
        if deadline is None:
            deadline = time.monotonic() + DELAY
        waiting.extend(part)


def summarize():
    # Always drain stdin, even after hitting the limit, so the producer does not
    # receive SIGPIPE. No files, no persistent log and no unbounded line reader.
    first = bytearray()
    tail = bytearray()
    total = 0
    while True:
        part = os.read(0, 65536)
        if not part:
            break
        total += len(part)
        if len(first) < BATCH:
            first.extend(part[:BATCH - len(first)])
        tail.extend(part)
        del tail[:-TAIL]
    if total <= BATCH:
        emit(first)
        return
    # Avoid splitting UTF-8 characters at the two cut points.
    left = HEAD
    while left > 0 and 128 <= first[left] < 192:
        left -= 1
    right = 0
    while right < len(tail) and 128 <= tail[right] < 192:
        right += 1
    skipped = total - left - len(tail) + right
    notice = f"\n[{total} bytes total, omitted {skipped} bytes, tail follows]\n".encode()
    emit(first[:left] + notice + tail[right:])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary", action="store_true",
                        help="Show the start and end only if input exceeds 8 KiB")
    args = parser.parse_args()
    if os.isatty(0):
        parser.error("pipe in noninteractive output or redirect from a file")
    try:
        if args.summary:
            summarize()
        else:
            batch()
    except BrokenPipeError:
        return 141
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
