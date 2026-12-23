import json, tempfile, threading, time, unittest
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agentcore.core import (AgentStore, OfflineExecutor, OpenAIExecutor,
                            Orchestration, Runner, build_from_template,
                            example_orchestration, import_orchestration,
                            list_templates, load_checkpoint, render_report,
                            save_checkpoint)
from agentcore.cli import main as cli_main

class CheckpointResumeTest(unittest.TestCase):
    def test_resume_skips_done_tasks(self):
        calls = []
        class Counting:
            name = "计数执行器"
            def run(self, agent, task, upstream):
                calls.append(task["title"]); return "结果-" + task["title"]
        orch = Orchestration("恢复")
        a = orch.add_task("第一步", "研究员")
        orch.add_task("第二步", "写手", depends_on=[a["id"]])
        with tempfile.TemporaryDirectory() as tmp:
            ckpt = Path(tmp) / "ckpt.json"
            Runner(Counting(), checkpoint_path=str(ckpt)).run(orch)
            self.assertTrue(ckpt.exists())
            loaded = load_checkpoint(ckpt)
            self.assertEqual([t["status"] for t in loaded.tasks], ["done", "done"])
            calls.clear()
            # 模拟中断：第二步被打回 pending，恢复时只重跑它
            loaded.tasks[1]["status"] = "pending"; loaded.tasks[1]["output"] = ""
            summary = Runner(Counting(), checkpoint_path=str(ckpt)).run(loaded, resume=True)
            self.assertEqual(calls, ["第二步"])
            self.assertEqual(summary["done"], 2)
            self.assertIn("结果-第一步", loaded.tasks[0]["output"])

    def test_checkpoint_atomic_no_tmp_left(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = save_checkpoint(example_orchestration(), Path(tmp) / "c.json", run_id="run_x")
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            self.assertEqual(data["_checkpoint"]["run_id"], "run_x")
            self.assertFalse(list(Path(tmp).glob("*.tmp")))

class TimeoutCancelTest(unittest.TestCase):
    def test_task_timeout_isolates_downstream(self):
        class Slow:
            name = "慢执行器"
            def run(self, agent, task, upstream):
                time.sleep(0.6); return "迟到结果"
        orch = Orchestration("超时")
        slow = orch.add_task("慢任务", "研究员", timeout=0.1)
        orch.add_task("下游", "写手", depends_on=[slow["id"]])
        start = time.time()
        summary = Runner(Slow(), max_workers=2).run(orch)
        self.assertLess(time.time() - start, 0.55)  # 不被慢线程拖住
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["blocked"], 1)
        self.assertIn("超时", orch.tasks[0]["error"])

    def test_runner_level_timeout(self):
        class Slow:
            name = "慢执行器"
            def run(self, agent, task, upstream):
                time.sleep(0.5); return "ok"
        orch = Orchestration("全局超时")
        orch.add_task("慢", "研究员")
        summary = Runner(Slow(), task_timeout=0.1).run(orch)
        self.assertEqual(summary["failed"], 1)

    def test_cancel_pending_and_running(self):
        class Slow:
            name = "慢执行器"
            def run(self, agent, task, upstream):
                time.sleep(0.5); return "ok"
        orch = Orchestration("取消")
        for i in range(3):
            orch.add_task(f"任务{i}", "研究员")
        runner = Runner(Slow(), max_workers=1)
        timer = threading.Timer(0.15, runner.cancel)
        start = time.time(); timer.start()
        summary = runner.run(orch)
        timer.cancel()
        self.assertLess(time.time() - start, 0.45)
        self.assertEqual(summary["cancelled"], 3)
        self.assertTrue(runner.last_record["cancelled"])

class GuardrailTest(unittest.TestCase):
    def test_missing_keyword_retries_then_fails(self):
        class Bad:
            name = "缺关键词"
            def __init__(self): self.calls = 0
            def run(self, agent, task, upstream):
                self.calls += 1; return "随便写点什么"
        orch = Orchestration("护栏")
        t = orch.add_task("要结论", "写手", retries=1, expected_keywords=["结论"])
        summary = Runner(Bad()).run(orch)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(t["attempts"], 2)
        self.assertIn("护栏", t["error"])

    def test_min_chars_and_empty_output(self):
        class Empty:
            name = "空输出"
            def run(self, agent, task, upstream):
                return "  "
        orch = Orchestration("空")
        orch.add_task("空任务", "写手", min_chars=10)
        self.assertEqual(Runner(Empty()).run(orch)["failed"], 1)

    def test_guardrail_passes(self):
        orch = Orchestration("过护栏")
        orch.add_task("写结论", "写手", "给出结论", expected_keywords=["成稿"], min_chars=5)
        self.assertEqual(Runner(OfflineExecutor()).run(orch)["done"], 1)

class TemplateTest(unittest.TestCase):
    def test_templates_build_and_run(self):
        self.assertGreaterEqual(len(list_templates()), 4)
        for name in list_templates():
            orch = build_from_template(name, "测试主题")
            self.assertEqual(orch.validate(), [])
            self.assertIn("测试主题", orch.tasks[0]["prompt"])
            summary = Runner(OfflineExecutor()).run(orch)
            self.assertEqual(summary["done"], len(orch.tasks))

    def test_template_validation(self):
        with self.assertRaises(ValueError):
            build_from_template("不存在", "主题")
        with self.assertRaises(ValueError):
            build_from_template("调研报告", "  ")
        with self.assertRaises(ValueError):
            build_from_template("调研报告", "x" * 201)
        # 主题里的花括号只是文本，不会被当格式串执行
        orch = build_from_template("调研报告", "{__import__('os')}")
        self.assertIn("{__import__('os')}", orch.tasks[0]["prompt"])

class HistoryReportTest(unittest.TestCase):
    def test_history_roundtrip_newest_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AgentStore(tmp)
            for topic in ("甲", "乙"):
                orch = build_from_template("调研报告", topic)
                Runner(OfflineExecutor(), history_store=store).run(orch)
            records = store.list_history(limit=10)
            self.assertEqual(len(records), 2)
            self.assertIn("乙", records[0]["orchestration"])
            self.assertEqual(records[0]["summary"]["done"], 4)
            self.assertTrue(records[0]["run_id"].startswith("run_"))
            # 坏行不拖垮历史
            with open(Path(tmp) / "history.jsonl", "a", encoding="utf-8") as f:
                f.write("不是JSON\n")
            self.assertEqual(len(store.list_history()), 2)

    def test_report_contents_and_honest_label(self):
        orch = example_orchestration()
        runner = Runner(OfflineExecutor())
        runner.run(orch)
        report = render_report(orch, logs=runner.logs, record=runner.last_record)
        self.assertIn("# 运行报告", report)
        self.assertIn("模拟，未调用大模型", report)
        self.assertIn("汇总成文", report)
        self.assertIn("依赖图", report)
        self.assertIn(runner.run_id, report)

class ValidationSafetyTest(unittest.TestCase):
    def test_validate_enhanced(self):
        orch = Orchestration("校验")
        orch.tasks.append({"id": "t1", "title": "", "agent": "不存在", "prompt": "",
                           "depends_on": ["t1", "t1"], "status": "weird",
                           "retries": 99, "timeout": -1, "min_chars": -1,
                           "output": "", "error": "", "attempts": 0})
        problems = orch.validate()
        joined = "；".join(problems)
        for kw in ("标题为空", "智能体不存在", "重试", "超时", "重复依赖", "依赖自己"):
            self.assertIn(kw, joined)

    def test_add_task_input_validation(self):
        orch = Orchestration("输入")
        with self.assertRaises(ValueError):
            orch.add_task("", "研究员")
        with self.assertRaises(ValueError):
            orch.add_task("x" * 201, "研究员")
        with self.assertRaises(ValueError):
            orch.add_task("好", "研究员", retries=99)
        with self.assertRaises(ValueError):
            orch.add_task("好", "研究员", timeout=-1)

    def test_store_path_traversal_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AgentStore(tmp)
            for bad in ("../evil.json", "/etc/passwd", "a/b.json", "..", ""):
                with self.assertRaises(ValueError):
                    store.save_orchestration(example_orchestration(), bad)
                with self.assertRaises(ValueError):
                    store.load_orchestration(bad)

    def test_import_rejects_garbage_and_oversize_types(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bad.json"; p.write_text("不是JSON", encoding="utf-8")
            with self.assertRaises(ValueError):
                import_orchestration(p)
            p.write_text(json.dumps({"tasks": "不是数组"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                import_orchestration(p)
            p.write_text(json.dumps({"tasks": [{"title": "x", "depends_on": [1]}]}),
                         encoding="utf-8")
            with self.assertRaises(ValueError):
                import_orchestration(p)
            # 未知字段/代码样内容只当数据，不执行
            p.write_text(json.dumps({"name": "x", "tasks": [
                {"title": "t", "agent": "研究员", "prompt": "__import__('os').system('id')",
                 "evil": "code"}]}), encoding="utf-8")
            orch = import_orchestration(p)
            self.assertEqual(orch.validate(), [])

    def test_openai_url_validation(self):
        with self.assertRaises(ValueError):
            OpenAIExecutor("ftp://example.com")
        with self.assertRaises(ValueError):
            OpenAIExecutor("http://user:pass@127.0.0.1:11434")
        ok = OpenAIExecutor("http://127.0.0.1:11434", timeout=99999)
        self.assertLessEqual(ok.timeout, 3600)

    def test_dependency_graph_layers(self):
        orch = example_orchestration()
        layers = orch.layers()
        self.assertEqual([len(x) for x in layers], [1, 2, 1])
        graph = orch.dependency_graph()
        self.assertIn("第 2 层（可并行 2 个）", graph)
        self.assertIn("汇总成文", graph)

class CliTest(unittest.TestCase):
    def test_cli_templates_history_report_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = str(Path(tmp) / "data")
            self.assertEqual(cli_main(["--data-dir", data, "templates"]), 0)
            orch_path = str(Path(tmp) / "orch.json")
            report_path = str(Path(tmp) / "report.md")
            ckpt = str(Path(tmp) / "ckpt.json")
            self.assertEqual(cli_main(["--data-dir", data, "template", "方案对比",
                                       "选数据库", "--out", orch_path]), 0)
            self.assertEqual(cli_main(["--data-dir", data, "validate", orch_path]), 0)
            self.assertEqual(cli_main(["--data-dir", data, "run", orch_path,
                                       "--checkpoint", ckpt,
                                       "--report-out", report_path]), 0)
            self.assertIn("运行报告", Path(report_path).read_text(encoding="utf-8"))
            # 从检查点恢复：全部 done 应直接跳过并成功
            self.assertEqual(cli_main(["--data-dir", data, "run", ckpt, "--resume"]), 0)
            self.assertEqual(cli_main(["--data-dir", data, "history", "--limit", "5"]), 0)
            self.assertEqual(cli_main(["--data-dir", data, "report", ckpt]), 0)
            self.assertEqual(cli_main(["--data-dir", data, "demo"]), 0)

if __name__ == "__main__":
    unittest.main()
