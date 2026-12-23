"""v1.4.0 B组测试：舰队模式 / 记忆沉淀 / 渠道抽象（agentcore/fleet.py）。"""
import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agentcore.fleet import (FileInboxChannel, Fleet, MemoryStore,
                             WebhookChannel, demo_fleet, parse_cli_message)


class FakeExecutor:
    name = "fake"

    def run(self, agent, task, upstream):
        return f"{agent['role']}完成:{task['title']}:{task['prompt'][:30]}"


class FleetTest(unittest.TestCase):
    def make(self, **kw):
        f = Fleet(executor=FakeExecutor(), **kw)
        f.register("研究员", capabilities=["调研", "研究"])
        f.register("程序员", capabilities=["代码", "开发"], reports_to="研究员")
        return f

    def test_register_org_chart_and_dup(self):
        f = self.make()
        chart = f.org_chart()
        self.assertIn("研究员", chart)
        self.assertIn("  - 程序员", chart)  # 汇报线缩进
        with self.assertRaises(ValueError):
            f.register("研究员")

    def test_route_by_capability_and_parallel_run(self):
        f = self.make()
        f.enqueue("调研选型", "做调研对比")
        f.enqueue("写代码实现", "开发功能")
        s = f.run()
        self.assertEqual(s["done"], 2)
        members = {t["title"]: t["member"] for t in f.queue}
        self.assertEqual(members["调研选型"], "研究员")
        self.assertEqual(members["写代码实现"], "程序员")
        self.assertIn("审计轨迹", f.report(s))

    def test_approval_gate_rejects(self):
        f = self.make()  # 无 approve_all、无回调
        f.enqueue("危险操作", requires_approval=True)
        f.enqueue("普通任务")
        s = f.run()
        self.assertEqual((s["rejected"], s["done"]), (1, 1))

    def test_approval_callback(self):
        f = self.make(approval_callback=lambda t: True)
        f.enqueue("需审批", requires_approval=True)
        self.assertEqual(f.run()["done"], 1)

    def test_global_step_and_budget_limits(self):
        f = self.make(max_steps=1, max_workers=1)
        f.enqueue("一"); f.enqueue("二")
        s = f.run()
        self.assertEqual((s["done"], s["skipped"], s["steps"]), (1, 1, 1))
        f2 = self.make(budget_chars=1, max_workers=1)
        f2.enqueue("一"); f2.enqueue("二")
        s2 = f2.run()
        self.assertEqual(s2["skipped"], 1)

    def test_member_budget_limit(self):
        f = Fleet(executor=FakeExecutor(), max_workers=1)
        f.register("程序员", budget_chars=1)
        f.enqueue("一", assignee="程序员")
        f.enqueue("二", assignee="程序员")
        s = f.run()
        self.assertEqual((s["done"], s["skipped"]), (1, 1))
        self.assertIn("预算达上限", f.queue[1]["error"])

    def test_fan_out(self):
        f = self.make()
        tasks = f.fan_out("同一提示", "做方案")
        self.assertEqual(len(tasks), 2)
        self.assertEqual(f.run()["done"], 2)

    def test_enqueue_validation(self):
        f = self.make()
        with self.assertRaises(ValueError):
            f.enqueue("")
        with self.assertRaises(ValueError):
            f.enqueue("x", assignee="不存在的人")

    def test_demo_fleet(self):
        f = demo_fleet(approve_all=True)
        s = f.run()
        self.assertEqual(s["done"], 3)
        self.assertGreater(s["output_chars"], 0)


class MemoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mem = MemoryStore(Path(self.tmp.name) / "memory.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def test_record_search_inject(self):
        self.mem.record("白板功能经验", "白板先做最小原型再加协作", tags=["白板"])
        self.mem.record("无关条目", "今天天气不错")
        hits = self.mem.search("白板原型")
        self.assertEqual(hits[0]["title"], "白板功能经验")
        ctx = self.mem.inject_context("白板")
        self.assertIn("历史经验", ctx)
        self.assertEqual(self.mem.inject_context("不存在的词xyz"), "")

    def test_record_from_tasks_and_bad_lines(self):
        self.mem.record_from_tasks([
            {"title": "好任务", "status": "done", "output": "结果", "agent": "程序员"},
            {"title": "坏任务", "status": "failed", "error": "超时", "agent": "研究员"},
            {"title": "没跑", "status": "queued", "output": "", "agent": ""},
        ], source="test")
        self.assertEqual(self.mem.stats()["total"], 2)
        self.assertEqual(self.mem.stats()["by_kind"], {"result": 1, "failure": 1})
        with open(self.mem.path, "a", encoding="utf-8") as fh:
            fh.write("{坏行\n")
        self.assertEqual(len(self.mem.all()), 2)  # 坏行跳过

    def test_compact(self):
        for i in range(5):
            self.mem.record(f"条目{i}", "内容")
        self.assertEqual(self.mem.compact(keep=2), 2)
        self.assertEqual([e["title"] for e in self.mem.all()], ["条目3", "条目4"])

    def test_fleet_memory_injection_and_sediment(self):
        self.mem.record("白板经验", "白板原型先行")
        f = Fleet(executor=FakeExecutor(), memory=self.mem, use_memory=True)
        f.register("程序员", capabilities=["代码"])
        f.enqueue("实现白板", "写代码做白板")
        f.run()
        self.assertTrue(f.queue[0]["memory_injected"])
        # 本轮结果也沉淀进记忆
        self.assertGreaterEqual(self.mem.stats()["total"], 2)


class ChannelTest(unittest.TestCase):
    def test_parse_cli_message(self):
        m = parse_cli_message("写周报 | 汇总本周进展")
        self.assertEqual((m["title"], m["prompt"], m["channel"]),
                         ("写周报", "汇总本周进展", "cli"))
        with self.assertRaises(ValueError):
            parse_cli_message("  ")

    def test_file_inbox(self):
        with tempfile.TemporaryDirectory() as d:
            inbox = FileInboxChannel(Path(d) / "inbox")
            (Path(d) / "inbox" / "a.json").write_text(
                json.dumps({"title": "调研x", "prompt": "y"}, ensure_ascii=False),
                encoding="utf-8")
            (Path(d) / "inbox" / "b.md").write_text("# 写周报\n汇总", encoding="utf-8")
            (Path(d) / "inbox" / "bad.json").write_text("{oops", encoding="utf-8")
            f = Fleet(executor=FakeExecutor())
            f.register_presets()
            count, errors = inbox.drain_into(f)
            self.assertEqual(count, 2)
            self.assertEqual(len(errors), 1)
            self.assertTrue((Path(d) / "inbox" / "processed" / "a.json").exists())
            self.assertTrue((Path(d) / "inbox" / "failed" / "bad.json").exists())
            # 再扫一次不重复入队
            count2, _ = inbox.drain_into(f)
            self.assertEqual(count2, 0)
            self.assertEqual(f.run()["done"], 2)

    def test_webhook_token_and_task(self):
        got = []
        chan = WebhookChannel("test-token-123",
                              lambda m: got.append(m) or m["title"])
        port = chan.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/task",
                data=json.dumps({"title": "web任务", "prompt": "p"}).encode(),
                headers={"X-Puppy-Token": "test-token-123",
                         "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 202)
            bad = urllib.request.Request(
                f"http://127.0.0.1:{port}/task",
                data=b'{"title":"x"}', headers={"X-Puppy-Token": "wrong"})
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(bad, timeout=5)
            self.assertEqual(cm.exception.code, 401)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health",
                                        timeout=5) as resp:
                self.assertTrue(json.loads(resp.read())["ok"])
        finally:
            chan.stop()
        self.assertEqual(got[0]["channel"], "webhook")

    def test_webhook_short_token_rejected(self):
        with self.assertRaises(ValueError):
            WebhookChannel("short", lambda m: None)


if __name__ == "__main__":
    unittest.main()
