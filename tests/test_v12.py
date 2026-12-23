import unittest
from agentcore.core import Orchestration, Runner, OfflineExecutor, estimate_tokens
def orch(approval=False):
    o=Orchestration("t"); a=o.add_task("第一","研究员","主题")
    b=o.add_task("敏感","写手","写",depends_on=[a["id"]],requires_approval=approval)
    o.add_task("下游","审查员","查",depends_on=[b["id"]]); return o
class V12(unittest.TestCase):
    def test_estimate_and_plan(self):
        self.assertGreater(estimate_tokens("中文测试"),0)
        p=orch(True).plan(); self.assertEqual(p["approval_tasks"],["敏感"]); self.assertEqual(p["max_parallel"],1)
        self.assertGreater(p["estimated_input_tokens"],0)
    def test_rejected_without_callback(self):
        o=orch(True); s=Runner(OfflineExecutor()).run(o)
        self.assertEqual(s["rejected"],1); self.assertEqual(s["blocked"],1); self.assertEqual(s["done"],1)
    def test_approve_callback_and_all(self):
        o=orch(True); s=Runner(OfflineExecutor(),approval_callback=lambda t: True).run(o)
        self.assertEqual(s["done"],3)
        o=orch(True); s=Runner(OfflineExecutor(),approve_all=True).run(o); self.assertEqual(s["done"],3)
    def test_budget_hard_stop(self):
        o=Orchestration("t")
        for i in range(3): o.add_task(f"任务{i}","研究员","x"*50)
        r=Runner(OfflineExecutor(),max_workers=1,budget_chars=10); s=r.run(o)
        self.assertGreaterEqual(s["cancelled"],1)
    def test_import_roundtrip_approval(self):
        o=orch(True); o2=Orchestration.from_dict(o.to_dict())
        self.assertTrue(o2.tasks[1]["requires_approval"]); self.assertEqual(o2.validate(),[])
if __name__=="__main__": unittest.main()
