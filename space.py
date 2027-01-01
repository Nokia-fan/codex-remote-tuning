"""Read local capacity and (on supported Linux hosts) the caller's user quota."""
import argparse
import ctypes as C
import errno
import json
import os
import platform
import sys

MIB = 1024**2
# Linux UAPI: include/uapi/linux/quota.h, struct if_dqblk.
Q_GETQUOTA_USER = 0x800007 << 8
QIF_BLIMITS, QIF_SPACE, QIF_ILIMITS, QIF_INODES = 1, 2, 4, 8


class Usage(C.Structure):
    _fields_ = [(key, C.c_uint64) for key in (
        "hard", "soft", "bytes_used", "inode_hard", "inode_soft", "inodes_used",
        "block_grace", "inode_grace")] + [("valid", C.c_uint32)]


def user_quota(fd):
    # No portable libc wrapper. Use the native x86-64 ABI only, never guess other numbers.
    if (sys.platform != "linux" or platform.machine() != "x86_64"
            or C.sizeof(C.c_void_p) != 8 or C.sizeof(Usage) != 72):
        return None, "unsupported"
    op = getattr(C.CDLL(None, use_errno=True), "syscall", None)
    if op is None:
        return None, "unsupported"
    data = Usage()
    op.restype = C.c_long
    rc = op(C.c_long(443), C.c_int(fd), C.c_uint(Q_GETQUOTA_USER),
            C.c_uint(os.getuid()), C.byref(data))
    if rc:
        code = C.get_errno()
        if code in (errno.ESRCH, errno.ENOSYS, errno.EOPNOTSUPP):
            return None, "unavailable"
        return None, "unknown"
    return data, "read"


def room(hard, soft, used, scale=1):
    # Report a conservative budget even if the soft-limit grace period has time left.
    limits = [value * scale for value in (hard, soft) if value > 0]
    return max(0, min(limits) - used) if limits else None


def summarize(fs, quota, state, reserve):
    remaining = inodes = None
    if quota is not None:
        if quota.valid & (QIF_BLIMITS | QIF_SPACE) == QIF_BLIMITS | QIF_SPACE:
            remaining = room(quota.hard, quota.soft, quota.bytes_used, 1024)
        if quota.valid & (QIF_ILIMITS | QIF_INODES) == QIF_ILIMITS | QIF_INODES:
            inodes = room(quota.inode_hard, quota.inode_soft, quota.inodes_used)
    free = max(0, fs.f_bavail) * (fs.f_frsize or fs.f_bsize)
    free_inodes = max(0, fs.f_favail) if fs.f_files else None
    budget = min(free, remaining) if remaining is not None else free
    low = budget < reserve or budget == 0 or free_inodes == 0 or inodes == 0
    return dict(status="low" if low else "above_threshold", user_quota=state,
                filesystem_free_bytes=free, filesystem_free_inodes=free_inodes,
                quota_remaining_bytes=remaining, quota_remaining_inodes=inodes,
                estimated_available_bytes=budget, threshold_bytes=reserve)


def inspect(path, reserve, *, peak=0, concurrent=0, separate_from=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        quota, state = user_quota(fd)
        report = summarize(os.fstatvfs(fd), quota, state, reserve)
        if peak or concurrent:
            balance = report["estimated_available_bytes"] - peak - concurrent
            report.update(peak_bytes=peak, concurrent_bytes=concurrent,
                          projected_free_bytes=max(0, balance),
                          shortfall_bytes=max(0, reserve - balance))
            if balance < reserve:
                report["status"] = "low"
        if separate_from is not None:
            same = os.fstat(fd).st_dev == os.stat(separate_from).st_dev
            report["separate_filesystem"] = not same
            if same:
                report["status"] = "same_filesystem"
        return report
    finally:
        os.close(fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", default="/tmp", help="existing local directory to check")
    parser.add_argument("--min-mib", type=int, default=512, help="warning threshold in MiB")
    parser.add_argument("--peak-mib", type=int, default=0,
                        help="additional peak space expected from this job, in MiB")
    parser.add_argument("--concurrent-mib", type=int, default=0,
                        help="expected additional writes by other jobs on this filesystem, in MiB")
    parser.add_argument("--separate-from", help="warn if the checked directory shares this path's filesystem")
    args = parser.parse_args()
    if any(not 0 <= n <= 2**40 for n in (args.min_mib, args.peak_mib, args.concurrent_mib)):
        parser.error("invalid capacity")
    try:
        report = inspect(args.directory, args.min_mib * MIB,
                         peak=args.peak_mib * MIB, concurrent=args.concurrent_mib * MIB,
                         separate_from=args.separate_from)
    except (OSError, ValueError, OverflowError, AttributeError, NotImplementedError):
        print('{"status":"unavailable"}')
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0 if report["status"] == "above_threshold" else 1


if __name__ == "__main__":
    raise SystemExit(main())
