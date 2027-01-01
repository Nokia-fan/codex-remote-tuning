"""Budget concurrent Linux jobs in a private directory on a separate filesystem."""
import argparse
import contextlib
import fcntl
import os
from pathlib import Path
import re
import secrets
import signal
import stat
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import space

LEASE = re.compile(r"\.budget-[0-9a-f]{24}")
LIMIT = 2**40


@contextlib.contextmanager
def admission(fd):
    deadline = time.monotonic() + 3
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise TimeoutError
            time.sleep(.05)
    try:
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)


def outstanding(fd):
    total = 0
    with os.scandir(fd) as files:
        for entry in files:
            if not LEASE.fullmatch(entry.name):
                continue
            try:
                f = os.open(entry.name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            except FileNotFoundError:
                continue
            with contextlib.closing(os.fdopen(f, "r+b")) as stream:
                info = os.fstat(f)
                if not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                        and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o600):
                    raise ValueError
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    value = stream.read(32)
                    if not re.fullmatch(rb"[1-9][0-9]{0,12}\n", value) or int(value) > LIMIT:
                        raise ValueError
                    total += int(value)
    return total


@contextlib.contextmanager
def claim(fd, peak):
    name = ".budget-" + secrets.token_hex(12)
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(name, flags, 0o600, dir_fd=fd), "w+b") as stream:
        own = os.fstat(stream.fileno())
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            stream.write(f"{peak}\n".encode("ascii"))
            stream.flush()
            yield
        finally:
            try:
                current = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if os.path.samestat(own, current) and current.st_nlink == 1:
                    os.unlink(name, dir_fd=fd)
            except OSError:
                pass  # A crashed process's unlocked claim is ignored.


def execute(command, path):
    env = dict(os.environ, TMPDIR=str(path), TMP=str(path), TEMP=str(path), WORK_SCRATCH=str(path))
    child = subprocess.Popen(command, env=env)
    def forward(sig, frame):
        child.send_signal(sig)
    signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)
    old = {sig: signal.signal(sig, forward) for sig in signals}
    try:
        code = child.wait()
        return code if code >= 0 else 128 - code
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


def run(root, reference, peak, reserve, command):
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise ValueError
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    with contextlib.ExitStack() as stack:
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        if (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700
                or info.st_dev == reference.stat().st_dev):
            raise ValueError
        with admission(fd):
            requested = outstanding(fd)
            quota, state = space.user_quota(fd)
            budget = space.summarize(os.fstatvfs(fd), quota, state, (reserve+requested+peak)*space.MIB)
            if not command:
                print(f"active_mib={requested} estimated_mib={budget['estimated_available_bytes']//space.MIB}"
                      f" user_quota={state} status={budget['status']}")
                return int(budget["status"] != "above_threshold")
            if budget["status"] != "above_threshold":
                print("Insufficient headroom for this request.", file=sys.stderr)
                return 73
            stack.enter_context(claim(fd, peak))
            name = "job-" + secrets.token_hex(10)
            os.mkdir(name, 0o700, dir_fd=fd)
            path = root / name
            created = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not (stat.S_ISDIR(created.st_mode) and stat.S_IMODE(created.st_mode)==0o700
                    and created.st_uid == os.getuid() and info.st_dev == created.st_dev
                    and path.resolve(strict=True) == path and os.path.samestat(created, path.lstat())):
                raise ValueError
        return execute(command, path)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    command = []
    if "--" in argv:
        idx = argv.index("--")
        command, argv = argv[idx+1:], argv[:idx]
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", type=Path, required=True, help="existing absolute private directory, mode 0700")
    parser.add_argument("--separate-from", type=Path, default=Path.home())
    parser.add_argument("--peak-mib", type=int, default=0)
    parser.add_argument("--min-mib", type=int, default=512)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    if (not 0 <= args.peak_mib <= LIMIT or not 0 <= args.min_mib <= LIMIT
            or bool(args.check) == bool(command) or (command and not args.peak_mib)):
        parser.error("use --check or provide --peak-mib and -- COMMAND [ARGS...]")
    try:
        return run(args.root, args.separate_from, args.peak_mib, args.min_mib, command)
    except TimeoutError:
        print("Admission check busy. No new command started.", file=sys.stderr)
        return 75
    except (OSError, ValueError, RuntimeError):
        print("Check the private directory, filesystem and command.", file=sys.stderr)
        return 73


if __name__ == "__main__":
    raise SystemExit(main())
