"""Synthetic receipt output tests. No database, event loop or socket."""
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import receipts as r


class SummaryTests(unittest.TestCase):
    def cli(self, result, *args, inputs="PRIVATE-message\n"):
        output = io.StringIO()
        source = io.StringIO(inputs)
        check = Mock(return_value=result)
        with patch.object(sys, "argv", ["receipts.py", *args]), \
                patch.object(sys, "stdin", source), patch.object(sys, "stdout", output), \
                patch.object(r, "check", check), patch.object(r.asyncio, "run", lambda value: value), \
                patch.object(r, "pending_summary", return_value=result) as pending:
            code = r.main()
        if "--pending" in args:
            pending.assert_called_once()
            check.assert_not_called()
            self.assertEqual(source.tell(), 0)
        else:
            pending.assert_not_called()
            if inputs:
                title = "PRIVATE-title" if "--queue" in args else None
                self.assertEqual(check.call_args.args[2:], ("PRIVATE-message", 30, title))
            else:
                check.assert_not_called()
        if "--summary" in args:
            self.assertNotIn("PRIVATE", output.getvalue())
        return code, output.getvalue()

    def test_history_and_queue(self):
        report = dict(status="ok", history_minutes=30, recorded=0, latest=None, queue="not_checked")
        self.assertEqual(self.cli(report), (0, json.dumps(report, sort_keys=True) + "\n"))
        code, text = self.cli(report, "--summary")
        self.assertEqual(code, 0)
        self.assertIn("历史匹配 0 条", text)
        self.assertIn("未查询", text)
        inputs = "PRIVATE-title\nPRIVATE-message\n"
        for count in (0, 1):
            report.update(queue="checked", pending_matches=count, same_input_different_id=0)
            code, text = self.cli(report, "--summary", "--queue", inputs=inputs)
            self.assertEqual(code, 0)
            self.assertIn(f"待发匹配 {count} 条", text)
            self.assertNotIn("最新", text)
        report.update(status="partial", queue="unavailable", pending_matches=None)
        self.assertEqual(self.cli(report, "--queue", inputs=inputs), (1, json.dumps(report, sort_keys=True) + "\n"))
        code, text = self.cli(report, "--summary", "--queue", inputs=inputs)
        self.assertEqual(code, 1)
        self.assertIn("匹配数量未知", text)
        self.assertNotIn("待发匹配 0 条", text)

    def test_latest_and_privacy(self):
        latest = dict(turn_status="PRIVATE-account", creation_to_first_input_ms=None,
                      later_reply_ms=0, later_command_ms="PRIVATE-id", text="PRIVATE-body")
        report = dict(status="ok", history_minutes=30, recorded=3, latest=latest, queue="checked",
                      pending_matches=2, same_input_different_id=1, path="PRIVATE-path")
        text = r.summary(report)
        for part in ("历史匹配 3 条", "疑似重复 1 条", "仅看最新一条", "首次输入 未知", "后续回复 0 毫秒", "后续命令 未知"):
            self.assertIn(part, text)
        self.assertNotIn("PRIVATE", text)
        self.assertNotIn("PRIVATE", r.summary({"status": "PRIVATE-error"}))

    def test_pending(self):
        report = dict(status="ok", pending_inputs=0, threads_with_pending=0, oldest_pending_ms=None,
                      inputs_in_running_threads=0, inputs_in_finished_threads=0, inputs_with_unknown_turn=0)
        self.assertEqual(self.cli(report, "--pending"), (0, json.dumps(report, sort_keys=True) + "\n"))
        self.assertIn("不适用", self.cli(report, "--pending", "--summary")[1])
        report.update(status="partial", pending_inputs=2, threads_with_pending=1, inputs_with_unknown_turn=2)
        code, text = self.cli(report, "--pending", "--summary")
        self.assertEqual(code, 1)
        self.assertIn("最长等待时间：未知", text)
        self.assertIn("状态未知 2 条", text)
        report.update(oldest_pending_ms=0)
        self.assertIn("0 毫秒", r.summary(report, pending=True))
        code, text = self.cli({"status": "pending_unavailable"}, "--pending", "--summary")
        self.assertEqual(code, 2)
        self.assertIn("数量未知", text)

    def test_invalid_input(self):
        self.assertEqual(self.cli(None, inputs=""), (2, '{"status":"missing_or_invalid_input"}\n'))
        self.assertEqual(self.cli(None, "--summary", inputs=""), (2, "输入缺失或无效。\n"))


if __name__ == "__main__":
    unittest.main()
