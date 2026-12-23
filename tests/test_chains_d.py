import json, time, unittest
from agentcore.chains import (ChainError, ParallelChain, PromptTemplate, RouterChain,
    SequentialChain, Step, ToolRegistry, WindowMemory, builtin_registry, demo, run_spec)

class TestChainsD(unittest.TestCase):
    def test_template_render_defaults_partial(self):
        t = PromptTemplate("你好{name}，风格{style}", {"style": "简洁"})
        self.assertEqual(t.variables, ["name", "style"])
        self.assertEqual(t.render({"name": "小狗"}), "你好小狗，风格简洁")
        self.assertIn("活泼", t.partial(style="活泼").render({"name": "x"}))
    def test_template_missing_extra(self):
        t = PromptTemplate("{a}")
        self.assertRaises(ChainError, t.render, {})
        self.assertRaises(ChainError, t.render, {"a": 1, "b": 2})
    def test_registry_validation(self):
        r = builtin_registry()
        self.assertEqual(r.call("calculator", {"expr": "(2+3)*4"}), 20)
        for bad in ({"expr": "__import__('os')"}, {}, {"expr": "1", "x": 1}):
            self.assertRaises(Exception, r.call, "calculator", bad)
        self.assertRaises(ChainError, r.call, "nope", {})
    def test_registry_type_enum_range(self):
        r = ToolRegistry()
        r.register("f", lambda n, mode="a": n, params={
            "n": {"type": "int", "min": 1, "max": 5},
            "mode": {"type": "str", "enum": ["a", "b"], "default": "a"}})
        self.assertEqual(r.call("f", {"n": 3}), 3)
        for bad in ({"n": True}, {"n": 9}, {"n": 3, "mode": "z"}, {"n": "3"}):
            self.assertRaises(ChainError, r.call, "f", bad)
        self.assertRaises(ChainError, r.register, "f", lambda: 1)
    def test_sequential_merges_dict_and_trace(self):
        chain = SequentialChain([Step("加一", lambda c: {"n": c["n"] + 1}),
                                 Step("翻倍", lambda c: {"n": c["n"] * 2})])
        out, tracer = chain.run({"n": 2})
        self.assertEqual(out["n"], 6)
        self.assertIn("加一", tracer.render()); self.assertEqual(tracer.to_dict()["status"], "ok")
        json.loads(tracer.to_json())
    def test_retry_then_success(self):
        calls = {"n": 0}
        def flaky(v):
            calls["n"] += 1
            if calls["n"] < 3: raise RuntimeError("抖动")
            return "ok"
        out, tracer = SequentialChain([Step("抖", flaky, retries=2)]).run(None)
        self.assertEqual(out, "ok"); self.assertEqual(tracer.root.children[0].attempts, 3)
    def test_fallback_after_retries(self):
        out, tracer = SequentialChain([Step("坏", lambda v: 1/0, retries=1,
            fallback=lambda v, e: "降级结果")]).run(None)
        self.assertEqual(out, "降级结果")
        self.assertEqual(tracer.root.children[0].status, "fallback")
    def test_failure_without_fallback(self):
        with self.assertRaises(ChainError):
            SequentialChain([Step("坏", lambda v: 1/0)]).run(None)
    def test_parallel_real_and_partial(self):
        def slow(v): time.sleep(0.15); return v
        steps = [Step(f"s{i}", slow) for i in range(4)]
        t0 = time.time(); out, _ = ParallelChain(steps).run("x")
        self.assertLess(time.time() - t0, 0.45)  # 真并行而非串行0.6s
        self.assertEqual(len(out["results"]), 4)
        out, _ = ParallelChain([Step("好", lambda v: 1), Step("坏", lambda v: 1/0)],
                               partial=True).run(None)
        self.assertEqual(out["results"], {"好": 1}); self.assertIn("坏", out["errors"])
        self.assertRaises(ChainError, ParallelChain(
            [Step("坏", lambda v: 1/0)]).run, None)
    def test_router_keywords_and_default(self):
        r = RouterChain.by_keywords({"技术": ["代码"]}, default="通用")
        out, tracer = r.run("聊聊代码", {"技术": lambda v: "T", "通用": lambda v: "G"})
        self.assertEqual((out["route"], out["output"]), ("技术", "T"))
        out, _ = r.run("聊天气", {"技术": lambda v: "T", "通用": lambda v: "G"})
        self.assertEqual(out["route"], "通用")
        self.assertRaises(ChainError, RouterChain.by_keywords({"a": ["x"]}).run,
                          "y", {"a": lambda v: 1})
    def test_window_memory(self):
        m = WindowMemory(max_turns=2)
        for i in range(3): m.add("user", f"第{i}句")
        self.assertEqual(len(m.turns), 2); self.assertIn("第2句", m.context())
        self.assertEqual(len(m.search("第1")), 1); m.clear(); self.assertEqual(m.turns, [])
    def test_run_spec_and_demo(self):
        out, tracer = run_spec({"name": "t", "input": {"text": "小狗 小狗 猫"},
            "template": "分析{text}",
            "steps": [{"tool": "word_count", "args": {"text": "{text}"}},
                      {"tool": "calculator", "args": {"expr": "6*7"}}]})
        self.assertEqual(out["word_count"], 5); self.assertEqual(out["calculator"], 42)
        self.assertIn("prompt", out)
        result, trace = demo()
        self.assertEqual(result["routed"]["route"], "技术"); self.assertIn("演示链", trace)

if __name__ == "__main__": unittest.main()
