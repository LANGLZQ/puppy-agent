import json, tempfile, threading, time, unittest
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agentcore.core import (PRESET_AGENTS, AgentStore, OfflineExecutor,
                            Orchestration, Runner, example_orchestration,
                            export_orchestration, import_orchestration)

class AgentTest(unittest.TestCase):
    def test_presets_have_prompts(self):
        for name in ("研究员", "程序员", "审查员", "写手", "规划者"):
            self.assertIn(name, PRESET_AGENTS)
            self.assertTrue(PRESET_AGENTS[name]["system_prompt"])

    def test_custom_agent_and_task(self):
        orch = Orchestration("测试")
        orch.add_agent("翻译官", role="翻译官", system_prompt="你负责翻译。")
        t = orch.add_task("翻译文档", "翻译官", "译成英文")
        self.assertEqual(orch.agent_of(t)["role"], "翻译官")
        with self.assertRaises(ValueError):
            orch.add_task("坏任务", "不存在的智能体")

    def test_cycle_detection(self):
        orch = Orchestration("环")
        a = orch.add_task("A", "研究员"); b = orch.add_task("B", "研究员", depends_on=[a["id"]])
        a["depends_on"] = [b["id"]]
        problems = orch.validate()
        self.assertTrue(any("环" in p for p in problems))
        with self.assertRaises(ValueError):
            Runner().run(orch)

    def test_unknown_dependency(self):
        orch = Orchestration("坏依赖")
        orch.add_task("A", "研究员", depends_on=["task_不存在"])
        self.assertTrue(orch.validate())

    def test_topo_order(self):
        orch = example_orchestration()
        titles = [t["title"] for t in orch.topo_order()]
        self.assertEqual(titles[0], "调研背景")
        self.assertEqual(titles[-1], "汇总成文")

    def test_example_runs_all_done_and_references_upstream(self):
        orch = example_orchestration()
        summary = Runner(OfflineExecutor(), max_workers=4).run(orch)
        self.assertEqual(summary["done"], 4)
        self.assertEqual(summary["failed"], 0)
        self.assertIn("引用上游", orch.tasks[-1]["output"])  # 汇总引用了上游输出

    def test_parallel_execution(self):
        class SlowExecutor:
            name = "慢执行器"
            def run(self, agent, task, upstream):
                time.sleep(0.3); return "ok"
        orch = Orchestration("并行")
        for i in range(4):
            orch.add_task(f"任务{i}", "研究员")
        start = time.time()
        Runner(SlowExecutor(), max_workers=4).run(orch)
        self.assertLess(time.time() - start, 0.9)  # 并行而非串行 1.2s

    def test_dependency_not_run_before_upstream(self):
        order, lock = [], threading.Lock()
        class RecordExecutor:
            name = "记录执行器"
            def run(self, agent, task, upstream):
                with lock: order.append(task["title"])
                return "ok"
        orch = Orchestration("依赖")
        a = orch.add_task("先", "研究员")
        orch.add_task("后", "写手", depends_on=[a["id"]])
        Runner(RecordExecutor(), max_workers=4).run(orch)
        self.assertEqual(order, ["先", "后"])

    def test_retry_then_success(self):
        class FlakyExecutor:
            name = "偶发失败"
            def __init__(self): self.calls = 0
            def run(self, agent, task, upstream):
                self.calls += 1
                if self.calls < 3:
                    raise RuntimeError("临时失败")
                return "成功"
        orch = Orchestration("重试")
        t = orch.add_task("不稳定任务", "程序员", retries=2)
        summary = Runner(FlakyExecutor(), backoff=0).run(orch)
        self.assertEqual(summary["done"], 1)
        self.assertEqual(t["attempts"], 3)

    def test_failure_isolation_and_blocked(self):
        class FailOne:
            name = "指定失败"
            def run(self, agent, task, upstream):
                if task["title"] == "会失败":
                    raise RuntimeError("炸了")
                return "ok"
        orch = Orchestration("隔离")
        bad = orch.add_task("会失败", "程序员")
        orch.add_task("依赖失败者", "写手", depends_on=[bad["id"]])
        orch.add_task("无关任务", "研究员")
        summary = Runner(FailOne()).run(orch)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["blocked"], 1)
        self.assertEqual(summary["done"], 1)  # 无关任务不受拖累

    def test_board_grouping(self):
        orch = example_orchestration()
        Runner().run(orch)
        self.assertEqual(len(orch.board()["done"]), 4)

    def test_export_import_roundtrip(self):
        orch = example_orchestration()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "orch.json"
            export_orchestration(orch, path)
            loaded = import_orchestration(path)
            self.assertEqual(loaded.name, orch.name)
            self.assertEqual(len(loaded.tasks), 4)
            self.assertEqual(loaded.validate(), [])
            store = AgentStore(tmp)
            store.save_orchestration(orch)
            self.assertEqual(store.load_orchestration().name, orch.name)

    def test_offline_executor_honest_label(self):
        self.assertIn("模拟", OfflineExecutor.name)

if __name__ == "__main__":
    unittest.main()
