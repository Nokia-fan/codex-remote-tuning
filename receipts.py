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


def pending_summary(root, project, compare=False):
    """Queue metadata by default. Optional in-memory comparison of selected inputs."""
    if project is None:
        with closing(connect(root, "state_5.sqlite")) as db:
            threads = db.execute("""SELECT id,created_at_ms FROM threads
                WHERE history_mode='paginated' AND archived=0""").fetchall()
    else:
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
    result = dict(status="ok" if valid and not unknown else "partial",
                  pending_inputs=total, threads_with_pending=len(pending),
                  oldest_pending_ms=oldest, inputs_in_running_threads=active,
                  inputs_in_finished_threads=done, inputs_with_unknown_turn=unknown)
    if compare:
        try:
            result["saved_overlap"] = saved_overlap(root, pending, now)
        except (sqlite3.Error, OSError, TypeError, KeyError, ValueError, AttributeError, RecursionError):
            result.update(status="partial", saved_overlap=None)
    return result


def saved_overlap(root, pending, now):
    """Match complete text-bearing inputs in the same thread. Never infer intent."""
    counts = dict(matching_pending=0, multiple_saved=0, different_client_id=0)
    if not pending:
        return counts
    if sum(row[0] for row in pending.values()) > 40:
        raise ValueError

    def parts(data):
        if not matches(data, "") or not any(
                item["type"] == "text" and item["text"].strip() for item in data):
            raise ValueError
        return data

    # Bound per-record and total data fetched from untrusted, evolving schemas.
    left = 8 * 1024 * 1024

    def decode(raw):
        nonlocal left
        if not isinstance(raw, str):
            raise ValueError
        left -= len(raw.encode())
        if left < 0:
            raise ValueError
        body = json.loads(raw)
        if not isinstance(body, dict):
            raise ValueError
        return body

    with closing(connect(root, "queue_1.sqlite")) as queue, closing(connect(root, "thread_history_1.sqlite")) as history:
        queue.execute("BEGIN")
        history.execute("BEGIN")
        for thread, (count, first, last, _) in pending.items():
            queued = queue.execute("""SELECT created_at_ms,
                CASE WHEN length(cast(payload_json AS BLOB)) <= 262144 THEN payload_json END
                FROM queued_items WHERE thread_id=? ORDER BY created_at_ms LIMIT 41""", (thread,)).fetchall()
            if len(queued) != count or queued[0][0] != first or queued[-1][0] != last:
                raise ValueError
            inputs = []
            for _, raw in queued:
                user = decode(raw)["UserInput"]
                inputs.append((user.get("client_id"), parts(user["content"])))
            totals, different = [0] * count, set()
            rows = history.execute("""SELECT CASE WHEN length(cast(item_json AS BLOB)) <= 262144
                THEN item_json END FROM thread_items WHERE thread_id=? AND item_type='userMessage'
                AND created_at_ms BETWEEN ? AND ? ORDER BY rollout_ordinal DESC LIMIT 129""",
                                   (thread, now - 3600000, now))
            for index, (raw,) in enumerate(rows):
                if index >= 128:
                    raise ValueError
                saved = decode(raw)
                client = saved.get("clientId")
                content = saved["content"]
                if not matches(content, ""):
                    continue
                for i, (other, value) in enumerate(inputs):
                    if content == value:
                        totals[i] += 1
                        if (isinstance(client, str) and client and isinstance(other, str)
                                and other and client != other):
                            different.add(i)
            counts["matching_pending"] += sum(n > 0 for n in totals)
            counts["multiple_saved"] += sum(n > 1 for n in totals)
            counts["different_client_id"] += len(different)
    return counts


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


def summary(report, pending=False):
    status = report.get("status")
    if status not in ("ok", "partial"):
        return {
            "missing_input": "缺少输入。",
            "missing_or_invalid_input": "输入缺失或无效。",
            "thread_not_unique_or_missing": "未找到唯一匹配的对话，队列未查询。",
            "no_paginated_threads": "未找到匹配的分页对话，队列未查询。",
            "pending_unavailable": "无法读取待发队列，数量未知。",
            "history_unavailable": "无法读取历史记录，无法确认匹配情况。",
        }.get(status, "检查失败，结果未知。")

    def number(value, unit):
        return f"{value} {unit}" if type(value) is int and value >= 0 else "未知"

    lines = ["检查仅部分完成。"] if status == "partial" else []
    if pending:
        total = report.get("pending_inputs")
        age = "不适用" if type(total) is int and total == 0 else number(report.get("oldest_pending_ms"), "毫秒")
        lines.extend([
            f"项目待发 {number(total, '条')}，涉及 {number(report.get('threads_with_pending'), '个对话')}。",
            f"最长等待时间：{age}。",
            f"按所在对话最近一轮统计待发输入：运行中 {number(report.get('inputs_in_running_threads'), '条')}，"
            f"已结束 {number(report.get('inputs_in_finished_threads'), '条')}，"
            f"状态未知 {number(report.get('inputs_with_unknown_turn'), '条')}。",
        ])
        if "saved_overlap" in report:
            overlap = report.get("saved_overlap")
            if overlap is None:
                lines.append("待发与历史的内容比对未完成，匹配数量未知。")
            else:
                lines.append(f"待发中同一对话近 60 分钟已有相同内容 {overlap['matching_pending']} 条，"
                             f"其中匹配多条历史 {overlap['multiple_saved']} 条，"
                             f"匹配不同消息编号 {overlap['different_client_id']} 条。")
                if overlap["matching_pending"]:
                    lines.append("先检查已有操作和结果，避免重复执行。文字相同也可能是有意再次发送。")
    else:
        count = report.get("recorded")
        lines.append(f"近 {number(report.get('history_minutes'), '分钟')}内，历史匹配 {number(count, '条')}。")
        if report.get("queue") == "checked":
            lines.append(f"当前待发匹配 {number(report.get('pending_matches'), '条')}，"
                         f"其中疑似重复 {number(report.get('same_input_different_id'), '条')}。")
        elif report.get("queue") == "not_checked":
            lines.append("待发队列未查询。")
        else:
            lines.append("待发队列查询未完成，匹配数量未知。")
        latest = report.get("latest")
        if type(count) is int and count > 0 and isinstance(latest, dict):
            state = {"inProgress": "运行中", "completed": "已完成", "failed": "失败",
                     "interrupted": "已中断"}.get(latest.get("turn_status"), "未知")
            lines.append(f"仅看最新一条历史匹配（所在轮次{state}）："
                         f"对话创建至首次输入 {number(latest.get('creation_to_first_input_ms'), '毫秒')}，"
                         f"输入至后续回复 {number(latest.get('later_reply_ms'), '毫秒')}，"
                         f"输入至后续命令 {number(latest.get('later_command_ms'), '毫秒')}。")
    return "\n".join(lines)


def emit(result, args):
    if args.summary:
        print(summary(result, args.pending))
    elif result["status"] == "missing_or_invalid_input":
        print('{"status":"missing_or_invalid_input"}')
    else:
        print(json.dumps(result, sort_keys=True))
    return {"ok": 0, "partial": 1}.get(result["status"], 2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--all-projects", action="store_true", help="Include all projects with --pending")
    scope.add_argument("--project", type=Path, default=Path.cwd(),
                        help="Exact host working directory (defaults to current directory)")
    parser.add_argument("--minutes", type=int, help="Saved history lookback, 1..1440 (default 30)")
    parser.add_argument("--summary", action="store_true", help="Show a Chinese summary instead of JSON")
    parser.add_argument("--compare-saved", action="store_true",
                        help="With --pending, compare text-bearing inputs to the last hour of history in memory")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--queue", action="store_true",
                      help="Read exact conversation title first, then the message fragment")
    mode.add_argument("--pending", action="store_true",
                      help="Queue age and turn states, no prompt or RPC")
    args = parser.parse_args()
    if not args.pending and (args.all_projects or args.compare_saved):
        parser.error("--all-projects and --compare-saved require --pending")
    if args.pending:
        if args.minutes is not None:
            parser.error("--pending always covers the current queue. Omit --minutes")
        try:
            project = None if args.all_projects else str(args.project.expanduser().resolve())
            result = pending_summary(ROOT, project, compare=args.compare_saved)
        except (sqlite3.Error, OSError, OverflowError, ValueError, RuntimeError, TypeError):
            result = {"status": "pending_unavailable"}
        return emit(result, args)
    if args.minutes is None:
        args.minutes = 30
    if not 1 <= args.minutes <= 1440:
        parser.error("--minutes must be in 1..1440")
    try:
        title = read_private("Exact conversation title: ") if args.queue else None
        needle = read_private("One line from your message: ")
    except (ValueError, EOFError, KeyboardInterrupt, OSError, getpass.GetPassWarning):
        return emit({"status": "missing_or_invalid_input"}, args)
    try:
        project = str(args.project.expanduser().resolve())
        result = asyncio.run(check(ROOT, project, needle, args.minutes, title))
    except (sqlite3.Error, ValueError, KeyError, TypeError, OSError, OverflowError,
            RecursionError, AttributeError, RuntimeError):
        result = {"status": "history_unavailable"}
    return emit(result, args)


if __name__ == "__main__":
    raise SystemExit(main())
