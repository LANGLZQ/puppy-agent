"""小狗智能体核心：角色预设 + 任务 DAG + 线程池并行 + 重试隔离 + 看板状态。

执行器两种：
- OfflineExecutor：无端点时的离线规则执行器（诚实标注为模拟，按角色模板
  生成结构化结果，并引用上游任务输出）。
- OpenAIExecutor：OpenAI 兼容本地端点（urllib POST /v1/chat/completions）。
只学同类软件思路（见 RESEARCH.md），代码全部自己写。纯标准库。
"""
import json, os, re, threading, time, urllib.error, urllib.parse, urllib.request, uuid
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from datetime import datetime, timezone
from pathlib import Path

MAX_TASKS = 500
MAX_TITLE_CHARS = 200
MAX_PROMPT_CHARS = 20000
MAX_IMPORT_BYTES = 5 * 1024 * 1024
MAX_RETRIES = 10
MAX_TIMEOUT_SECONDS = 86400

def default_data_dir():
    return Path.home() / ".puppy-agent"

def _id(prefix):
    return prefix + uuid.uuid4().hex[:10]

PRESET_AGENTS = {
    "研究员": {"role": "研究员", "goal": "收集信息、梳理事实与来源",
               "system_prompt": "你是一名严谨的研究员。围绕任务收集关键事实，区分事实与推测，列出来源线索，结论要可核查。"},
    "程序员": {"role": "程序员", "goal": "写代码、改 bug、给可运行方案",
               "system_prompt": "你是一名资深程序员。给出可直接运行的代码与步骤，说明边界情况与测试方法，不写占位符。"},
    "审查员": {"role": "审查员", "goal": "挑错、查风险、给修改意见",
               "system_prompt": "你是一名严格的审查员。逐条指出问题、风险与不一致之处，按严重程度排序，并给出具体修改建议。"},
    "写手": {"role": "写手", "goal": "把素材写成通顺好读的文本",
             "system_prompt": "你是一名中文写手。把素材组织成结构清晰、通顺自然的文本，不堆砌辞藻，不编造事实。"},
    "规划者": {"role": "规划者", "goal": "拆任务、排顺序、定验收标准",
               "system_prompt": "你是一名规划者。把目标拆成可执行步骤，标注依赖关系、优先级与每步的验收标准。"},
    "分析师": {"role": "分析师", "goal": "对比方案、算利弊、给建议",
               "system_prompt": "你是一名分析师。对比各方案的收益、成本与风险，用表格呈现，最后给出明确建议及理由。"},
}

STATUSES = ("pending", "ready", "running", "done", "failed", "blocked", "cancelled",
            "awaiting_approval", "rejected")
VERSION = "1.4.0"

def estimate_tokens(text):
    """粗估 token 数（中文约1字1token、英文约4字符1token），仅供预算预估，非计费。"""
    text = str(text or "")
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    return cjk + (len(text) - cjk + 3) // 4

def _now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

def _safe_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default

def _safe_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default

def _check_output(task, output):
    """输出护栏（学 CrewAI guardrail / OpenAI Agents output guardrail 的思路）。

    只做确定性规则校验，不执行任务里带的任何代码。返回错误说明或 None。
    """
    text = output if isinstance(output, str) else ""
    if not text.strip():
        return "输出为空"
    min_chars = _safe_int(task.get("min_chars"), 0)
    if min_chars > 0 and len(text.strip()) < min_chars:
        return f"输出过短（{len(text.strip())} 字，要求至少 {min_chars} 字）"
    missing = [k for k in (task.get("expected_keywords") or [])
               if isinstance(k, str) and k and k not in text]
    if missing:
        return "输出缺少期望关键词: " + "、".join(missing)
    return None

class Orchestration:
    """一份编排：智能体集合 + 任务 DAG。"""
    def __init__(self, name="未命名编排", agents=None, tasks=None):
        self.name = name
        self.agents = dict(agents or {})   # 名称 -> {role, goal, system_prompt}
        self.tasks = list(tasks or [])     # [{id,title,agent,prompt,depends_on,status,retries,output,error,attempts}]

    def add_agent(self, name, role="", goal="", system_prompt=""):
        if not (name or "").strip():
            raise ValueError("智能体名不能为空")
        self.agents[name.strip()] = {"role": role or name.strip(), "goal": goal,
                                     "system_prompt": system_prompt}
        return self.agents[name.strip()]

    def add_task(self, title, agent, prompt="", depends_on=None, retries=0, task_id=None,
                 timeout=0, expected_keywords=None, min_chars=0, requires_approval=False):
        title = str(title or "").strip()
        if not title:
            raise ValueError("任务标题不能为空")
        if len(title) > MAX_TITLE_CHARS:
            raise ValueError(f"任务标题过长（上限 {MAX_TITLE_CHARS} 字）")
        if len(str(prompt or "")) > MAX_PROMPT_CHARS:
            raise ValueError(f"任务提示过长（上限 {MAX_PROMPT_CHARS} 字）")
        if agent not in self.agents and agent not in PRESET_AGENTS:
            raise ValueError(f"智能体不存在: {agent}（先 add_agent 或用预设角色）")
        retries = _safe_int(retries, -1)
        if not 0 <= retries <= MAX_RETRIES:
            raise ValueError(f"重试次数须在 0~{MAX_RETRIES} 之间")
        timeout = _safe_float(timeout, -1)
        if not 0 <= timeout <= MAX_TIMEOUT_SECONDS:
            raise ValueError(f"任务超时须在 0~{MAX_TIMEOUT_SECONDS} 秒之间（0=不限）")
        min_chars = _safe_int(min_chars, -1)
        if min_chars < 0:
            raise ValueError("min_chars 不能为负")
        keywords = [str(k) for k in (expected_keywords or []) if str(k).strip()][:20]
        if len(self.tasks) >= MAX_TASKS:
            raise ValueError(f"任务数已达上限 {MAX_TASKS}")
        task = {"id": task_id or _id("task_"), "title": title, "agent": agent,
                "prompt": str(prompt or ""), "depends_on": list(dict.fromkeys(depends_on or [])),
                "status": "pending", "retries": retries, "timeout": timeout,
                "expected_keywords": keywords, "min_chars": min_chars,
                "output": "", "error": "", "attempts": 0,
                "started_at": "", "finished_at": "", "duration_ms": 0,
                "requires_approval": bool(requires_approval), "approval_note": ""}
        self.tasks.append(task)
        return task

    def task_by_id(self, task_id):
        for t in self.tasks:
            if t["id"] == task_id:
                return t
        raise KeyError(f"任务不存在: {task_id}")

    def agent_of(self, task):
        return self.agents.get(task["agent"]) or PRESET_AGENTS[task["agent"]]

    def validate(self):
        """查重复 id、未知依赖、环。返回问题列表（空 = 通过）。"""
        problems, ids = [], [t["id"] for t in self.tasks]
        if len(self.tasks) > MAX_TASKS:
            problems.append(f"任务数超过上限 {MAX_TASKS}")
        if len(ids) != len(set(ids)):
            problems.append("存在重复任务 id")
        id_set = set(ids)
        for t in self.tasks:
            if not str(t.get("title") or "").strip():
                problems.append("存在标题为空的任务")
            if len(str(t.get("title") or "")) > MAX_TITLE_CHARS:
                problems.append(f"任务《{t.get('title')}》标题过长")
            if len(str(t.get("prompt") or "")) > MAX_PROMPT_CHARS:
                problems.append(f"任务《{t.get('title')}》提示过长")
            if t.get("agent") not in self.agents and t.get("agent") not in PRESET_AGENTS:
                problems.append(f"任务《{t.get('title')}》的智能体不存在: {t.get('agent')}")
            if not 0 <= _safe_int(t.get("retries"), -1) <= MAX_RETRIES:
                problems.append(f"任务《{t.get('title')}》重试次数不合法")
            if not 0 <= _safe_float(t.get("timeout"), -1) <= MAX_TIMEOUT_SECONDS:
                problems.append(f"任务《{t.get('title')}》超时设置不合法")
            if _safe_int(t.get("min_chars"), -1) < 0:
                problems.append(f"任务《{t.get('title')}》min_chars 不合法")
            if not isinstance(t.get("requires_approval", False), bool):
                problems.append(f"任务《{t.get('title')}》requires_approval 须为布尔值")
            if t.get("status") not in STATUSES:
                problems.append(f"任务《{t.get('title')}》状态不合法: {t.get('status')}")
            deps = t.get("depends_on") or []
            if len(deps) != len(set(deps)):
                problems.append(f"任务《{t.get('title')}》存在重复依赖")
            for dep in deps:
                if dep not in id_set:
                    problems.append(f"任务《{t['title']}》依赖不存在的任务 {dep}")
                if dep == t["id"]:
                    problems.append(f"任务《{t['title']}》依赖自己")
        # 环检测：DFS 三色标记
        graph = {t["id"]: [d for d in t["depends_on"] if d in id_set] for t in self.tasks}
        color = {i: 0 for i in ids}  # 0 未访 1 在栈 2 完成
        def dfs(node, path):
            color[node] = 1
            for nxt in graph.get(node, []):
                if color[nxt] == 1:
                    problems.append("依赖成环: " + " -> ".join(path + [node, nxt]))
                elif color[nxt] == 0:
                    dfs(nxt, path + [node])
            color[node] = 2
        for i in ids:
            if color[i] == 0:
                dfs(i, [])
        return problems

    def topo_order(self):
        """拓扑排序（依赖在前）。有环时抛 ValueError。"""
        problems = self.validate()
        if problems:
            raise ValueError("；".join(problems))
        order, done, pending = [], set(), list(self.tasks)
        while pending:
            progressed = False
            for t in list(pending):
                if all(d in done for d in t["depends_on"]):
                    order.append(t); done.add(t["id"]); pending.remove(t); progressed = True
            if not progressed:
                raise ValueError("依赖成环，无法拓扑排序")
        return order

    def to_dict(self):
        return {"name": self.name, "agents": self.agents, "tasks": self.tasks}

    @classmethod
    def from_dict(cls, data):
        """从不可信 JSON 构造编排：只取已知字段并做类型/长度校验，绝不执行其中内容。"""
        if not isinstance(data, dict):
            raise ValueError("编排数据必须是 JSON 对象")
        agents_raw = data.get("agents") or {}
        if not isinstance(agents_raw, dict):
            raise ValueError("agents 必须是对象")
        agents = {}
        for name, spec in list(agents_raw.items())[:100]:
            if not isinstance(spec, dict):
                continue
            agents[str(name)[:100]] = {
                "role": str(spec.get("role") or name)[:100],
                "goal": str(spec.get("goal") or "")[:500],
                "system_prompt": str(spec.get("system_prompt") or "")[:MAX_PROMPT_CHARS]}
        orch = cls(str(data.get("name") or "未命名编排")[:200], agents)
        tasks_raw = data.get("tasks") or []
        if not isinstance(tasks_raw, list):
            raise ValueError("tasks 必须是数组")
        if len(tasks_raw) > MAX_TASKS:
            raise ValueError(f"任务数超过上限 {MAX_TASKS}")
        for t in tasks_raw:
            if not isinstance(t, dict):
                raise ValueError("每个任务必须是对象")
            deps = t.get("depends_on") or []
            if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
                raise ValueError("depends_on 必须是字符串数组")
            keywords = t.get("expected_keywords") or []
            if not isinstance(keywords, list):
                raise ValueError("expected_keywords 必须是数组")
            status = t.get("status", "pending")
            task = {"id": str(t.get("id") or _id("task_"))[:100],
                    "title": str(t.get("title") or ""),
                    "agent": str(t.get("agent") or ""),
                    "prompt": str(t.get("prompt") or ""),
                    "depends_on": list(deps),
                    "status": status if status in STATUSES else "pending",
                    "retries": _safe_int(t.get("retries"), 0),
                    "timeout": _safe_float(t.get("timeout"), 0),
                    "expected_keywords": [str(k) for k in keywords if str(k).strip()][:20],
                    "min_chars": _safe_int(t.get("min_chars"), 0),
                    "output": str(t.get("output") or ""), "error": str(t.get("error") or ""),
                    "attempts": _safe_int(t.get("attempts"), 0),
                    "started_at": str(t.get("started_at") or ""),
                    "finished_at": str(t.get("finished_at") or ""),
                    "duration_ms": _safe_int(t.get("duration_ms"), 0),
                    "requires_approval": bool(t.get("requires_approval", False)),
                    "approval_note": str(t.get("approval_note") or "")[:200]}
            orch.tasks.append(task)
        return orch

    def layers(self):
        """按依赖深度分层（同层可并行）。有环/坏依赖时抛 ValueError。"""
        order = self.topo_order()
        depth = {}
        for t in order:
            depth[t["id"]] = 0 if not t["depends_on"] else 1 + max(depth[d] for d in t["depends_on"])
        result = []
        for t in order:
            while len(result) <= depth[t["id"]]:
                result.append([])
            result[depth[t["id"]]].append(t)
        return result

    def dependency_graph(self):
        """文本依赖图：按层列出任务及其上游，便于 CLI/GUI 一眼看清并行度。"""
        by_id = {t["id"]: t for t in self.tasks}
        lines = [f"编排《{self.name}》依赖图（共 {len(self.tasks)} 个任务）"]
        for i, layer in enumerate(self.layers()):
            lines.append(f"第 {i + 1} 层（可并行 {len(layer)} 个）:")
            for t in layer:
                deps = "、".join(f"《{by_id[d]['title']}》" for d in t["depends_on"]) or "无"
                lines.append(f"  - 《{t['title']}》（{t['agent']}）← 依赖: {deps}")
        return "\n".join(lines)

    def plan(self):
        """运行前预演（dry-run）：分层/并行度/审批点/输入 token 粗估，不执行任何任务。"""
        layers = self.layers()
        est = 0
        for t in self.tasks:
            agent = self.agents.get(t["agent"]) or PRESET_AGENTS.get(t["agent"], {})
            est += estimate_tokens(agent.get("system_prompt", "")) + estimate_tokens(t.get("prompt", ""))
        return {"name": self.name, "tasks": len(self.tasks),
                "layers": [[t["title"] for t in layer] for layer in layers],
                "max_parallel": max((len(l) for l in layers), default=0),
                "critical_path": len(layers),
                "approval_tasks": [t["title"] for t in self.tasks if t.get("requires_approval")],
                "estimated_input_tokens": est,
                "note": "token 为粗估（中文1字≈1、英文4字符≈1），上游输出未计入，非计费依据"}

    def board(self):
        """看板视图：状态 -> 任务列表。"""
        board = {s: [] for s in STATUSES}
        for t in self.tasks:
            board.setdefault(t["status"], []).append(t)
        return board

# ---------- 执行器 ----------
class OfflineExecutor:
    """离线规则执行器（模拟）：按角色模板生成结构化结果，引用上游输出。

    诚实标注：这不是真调用大模型，只是让编排在无端点时也能真跑通流程。
    """
    name = "离线规则执行器（模拟，未调用大模型）"
    _TEMPLATES = {
        "研究员": "【研究结论】围绕「{title}」梳理要点：\n1. 背景与关键事实已整理；\n2. 待核查项已标注；\n3. 结论：{prompt}",
        "程序员": "【实现方案】任务「{title}」：\n1. 拆分模块并逐个实现；\n2. 补边界处理与测试；\n3. 验收：{prompt}",
        "审查员": "【审查意见】审查「{title}」：\n1. 未发现阻断性问题；\n2. 建议补充异常路径说明；\n3. 结论：可通过，关注点：{prompt}",
        "写手": "【成稿】《{title}》\n{prompt}\n（结构：开头点题、正文分段、结尾收束。）",
        "规划者": "【计划】「{title}」拆解：\n1. 明确目标与验收；\n2. 按依赖排顺序；\n3. 目标：{prompt}",
        "分析师": "【分析】「{title}」：\n1. 对比各方案收益/成本/风险；\n2. 建议优先低风险高收益项；\n3. 依据：{prompt}",
    }
    def run(self, agent, task, upstream_outputs):
        template = self._TEMPLATES.get(agent.get("role"), "【{role}】完成「{title}」：{prompt}")
        text = template.format(title=task["title"], prompt=task["prompt"] or task["title"],
                               role=agent.get("role", "智能体"))
        if upstream_outputs:
            refs = "\n".join(f"- 引用上游《{t}》输出摘要：{o[:80]}" for t, o in upstream_outputs.items())
            text += "\n【上游引用】\n" + refs
        return text

class OpenAIExecutor:
    """OpenAI 兼容端点执行器：POST {base_url}/v1/chat/completions（urllib）。"""
    def __init__(self, base_url="http://127.0.0.1:11434", model="qwen2.5", api_key="", timeout=60):
        parsed = urllib.parse.urlparse(str(base_url or ""))
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("base_url 必须是 http/https 地址")
        if parsed.username or parsed.password:
            raise ValueError("base_url 不得内嵌账号密码（密钥请用 api_key 传入）")
        self.base_url = str(base_url).rstrip("/")
        self.model, self.api_key = str(model), api_key
        self.timeout = min(max(_safe_float(timeout, 60), 1), 3600)
        self.name = f"OpenAI 兼容端点 {self.base_url} 模型 {model}"
    def run(self, agent, task, upstream_outputs):
        user = task["prompt"] or task["title"]
        if upstream_outputs:
            user += "\n\n上游任务输出：\n" + "\n\n".join(
                f"《{t}》\n{o}" for t, o in upstream_outputs.items())
        payload = json.dumps({"model": self.model, "messages": [
            {"role": "system", "content": agent.get("system_prompt", "")},
            {"role": "user", "content": user}]}).encode("utf-8")
        req = urllib.request.Request(self.base_url + "/v1/chat/completions", data=payload,
                                     headers={"Content-Type": "application/json"})
        if self.api_key:
            req.add_header("Authorization", "Bearer " + self.api_key)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise RuntimeError(f"端点调用失败: {e}") from e
        try:
            return data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as e:
            raise RuntimeError(f"端点返回格式异常: {str(data)[:200]}") from e

# ---------- 运行器 ----------
class Runner:
    """DAG 并行运行：依赖未完成不跑；失败重试；失败隔离（依赖者 blocked）。

    v1.1 新增（学 LangGraph checkpoint / CrewAI guardrail+max_execution_time /
    AutoGen 终止条件 / OpenAI Agents tracing 的思路，代码自写）：
    - 检查点：每批任务落定后原子写 checkpoint JSON，resume 时跳过已 done 任务；
    - 超时：单任务 timeout（任务自带优先，其次 task_timeout），超时标记 failed
      并隔离下游（后台线程无法强杀，诚实说明：它可能仍在跑，但结果被丢弃）；
    - 取消：cancel() 后不再派发新任务，未跑的标 cancelled，运行中的结果丢弃；
    - 输出护栏：空输出/过短/缺期望关键词视为失败并走重试；
    - 运行记录：run_id、起止时间、耗时、统计，可写入历史。
    """
    def __init__(self, executor=None, max_workers=4, backoff=0.0, log=None,
                 checkpoint_path=None, task_timeout=0, history_store=None,
                 on_checkpoint=None, approval_callback=None, approve_all=False,
                 budget_chars=0):
        self.executor = executor or OfflineExecutor()
        self.max_workers = min(max(1, _safe_int(max_workers, 4)), 64)
        self.backoff = max(0.0, _safe_float(backoff, 0.0))
        self.logs = log if log is not None else []
        self.checkpoint_path = checkpoint_path
        self.task_timeout = _safe_float(task_timeout, 0)
        if not 0 <= self.task_timeout <= MAX_TIMEOUT_SECONDS:
            raise ValueError("task_timeout 不合法")
        self.history_store = history_store
        self.on_checkpoint = on_checkpoint
        # 人工审批门（学 LangGraph interrupt / Paperclip approval gates）：
        # requires_approval 任务须 approve_all 或 approval_callback(task)->True 才跑，
        # 否则标 rejected 并隔离下游；预算 budget_chars 为累计输出字符硬上限（0=不限）。
        self.approval_callback = approval_callback
        self.approve_all = bool(approve_all)
        self.budget_chars = max(0, _safe_int(budget_chars, 0))
        self._budget_used = 0
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self.run_id = ""
        self.started_at = ""
        self.finished_at = ""
        self.duration_ms = 0
        self.last_summary = {}
        self.last_record = {}

    def cancel(self):
        """请求取消：不再派发新任务。运行中的线程无法强杀，其结果将被丢弃。"""
        self._cancel.set()
        self._log("⏹ 已请求取消：不再派发新任务")

    @property
    def cancelled(self):
        return self._cancel.is_set()

    def clear_cancel(self):
        self._cancel.clear()

    def _log(self, msg):
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        with self._lock:
            self.logs.append(line)
        return line

    def _checkpoint(self, orch):
        if self.checkpoint_path:
            try:
                save_checkpoint(orch, self.checkpoint_path, run_id=self.run_id)
            except OSError as e:
                self._log(f"⚠ 检查点写入失败: {e}")
        if self.on_checkpoint:
            try:
                self.on_checkpoint(orch)
            except Exception as e:  # 回调失败不拖垮运行
                self._log(f"⚠ 检查点回调失败: {e}")

    def _run_task(self, orch, task):
        agent = orch.agent_of(task)
        upstream = {orch.task_by_id(d)["title"]: orch.task_by_id(d)["output"]
                    for d in task["depends_on"]}
        last_err = None
        for attempt in range(1, task["retries"] + 2):
            if self._cancel.is_set():
                last_err = RuntimeError("已取消")
                break
            task["attempts"] = attempt
            try:
                output = self.executor.run(agent, task, upstream)
                problem = _check_output(task, output)
                if problem:
                    raise RuntimeError("输出护栏未通过: " + problem)
                task["output"] = output
                task["error"] = ""
                return True
            except Exception as e:  # 执行器/护栏任何异常都算任务失败，可重试
                last_err = e
                self._log(f"⚠ 《{task['title']}》第 {attempt} 次尝试失败: {e}")
                if attempt <= task["retries"] and self.backoff:
                    time.sleep(self.backoff * attempt)
        task["error"] = str(last_err)
        return False

    def run(self, orch, resume=False):
        problems = orch.validate()
        if problems:
            raise ValueError("编排校验失败: " + "；".join(problems))
        self.run_id = _id("run_")
        self.started_at = _now_iso()
        start_mono = time.monotonic()
        kept = 0
        for t in orch.tasks:
            if resume and t["status"] == "done" and str(t.get("output") or "").strip():
                kept += 1
                continue  # 检查点恢复：已完成任务不重跑（学 LangGraph/CrewAI resume）
            t["status"], t["output"], t["error"], t["attempts"] = "pending", "", "", 0
            t["started_at"], t["finished_at"], t["duration_ms"] = "", "", 0
        self._log(f"▶ 开始运行编排《{orch.name}》，执行器: {self.executor.name}，并行度 {self.max_workers}"
                  + (f"，恢复模式跳过已完成 {kept} 个" if resume else ""))
        self._checkpoint(orch)
        by_id = {t["id"]: t for t in orch.tasks}
        pool = ThreadPoolExecutor(max_workers=self.max_workers)
        running = {}       # future -> task
        deadlines = {}     # future -> (deadline_monotonic, timeout_seconds)
        task_start = {}    # future -> monotonic
        abandoned = set()  # 超时/取消后丢弃结果的 future
        try:
            while True:
                if self._cancel.is_set():
                    for t in orch.tasks:
                        if t["status"] in ("pending", "ready"):
                            t["status"] = "cancelled"
                            t["error"] = "已取消"
                            t["finished_at"] = _now_iso()
                    for fut, t in list(running.items()):
                        if t["status"] == "running":
                            t["status"] = "cancelled"
                            t["error"] = "已取消（后台线程结果丢弃）"
                            t["finished_at"] = _now_iso()
                            abandoned.add(fut)
                    running = {f: t for f, t in running.items() if f not in abandoned}
                    self._checkpoint(orch)
                    break
                # 标记 blocked：依赖 failed/blocked/cancelled 的 pending 任务
                changed = True
                while changed:
                    changed = False
                    for t in orch.tasks:
                        if t["status"] == "pending" and any(
                                by_id[d]["status"] in ("failed", "blocked", "cancelled", "rejected")
                                for d in t["depends_on"]):
                            t["status"] = "blocked"; changed = True
                            t["finished_at"] = _now_iso()
                            self._log(f"⛔ 《{t['title']}》依赖未成功，标记 blocked")
                # 预算硬停：累计输出达上限后不再派发（学 Paperclip 100% hard-stop）
                if self.budget_chars and self._budget_used >= self.budget_chars:
                    for t in orch.tasks:
                        if t["status"] == "pending":
                            t["status"] = "cancelled"; t["error"] = "输出预算已达上限，未派发"
                            t["finished_at"] = _now_iso()
                    self._log(f"💰 输出预算 {self.budget_chars} 字已达上限（已用 {self._budget_used}），停止派发")
                    self._checkpoint(orch)
                    if not running:
                        break
                # 人工审批门：ready 且需审批的任务先过审批
                for t in orch.tasks:
                    if (t["status"] == "pending" and t.get("requires_approval")
                            and all(by_id[d]["status"] == "done" for d in t["depends_on"])):
                        t["status"] = "awaiting_approval"
                        approved, note = False, ""
                        if self.approve_all:
                            approved, note = True, "approve_all 预批准"
                        elif self.approval_callback is not None:
                            try:
                                approved = bool(self.approval_callback(t))
                                note = "人工审批通过" if approved else "人工审批拒绝"
                            except Exception as e:
                                note = f"审批回调异常: {e}"
                        else:
                            note = "需人工审批但未配置审批回调/--approve-all，已拒绝执行"
                        t["approval_note"] = note
                        if approved:
                            t["status"] = "pending"; self._log(f"🙋 《{t['title']}》{note}")
                        else:
                            t["status"] = "rejected"; t["error"] = note
                            t["finished_at"] = _now_iso(); self._log(f"🚫 《{t['title']}》{note}")
                        self._checkpoint(orch)
                # 提交 ready 任务
                for t in orch.tasks:
                    if len(running) >= self.max_workers:
                        break  # 只派发空闲 worker 数，预算/取消/审批才能真正拦住后续任务
                    if t["status"] == "pending" and all(
                            by_id[d]["status"] == "done" for d in t["depends_on"]):
                        t["status"] = "running"
                        t["started_at"] = _now_iso()
                        self._log(f"◐ 《{t['title']}》就绪并开始（{t['agent']}）")
                        fut = pool.submit(self._run_task, orch, t)
                        running[fut] = t
                        task_start[fut] = time.monotonic()
                        limit = _safe_float(t.get("timeout"), 0) or self.task_timeout
                        if limit > 0:
                            deadlines[fut] = (time.monotonic() + limit, limit)
                if not running:
                    if any(t["status"] == "pending" for t in orch.tasks):
                        continue  # 先让下一轮把 rejected/failed 的下游标 blocked 再结束
                    break
                done_futures, _ = wait(running, timeout=0.05, return_when=FIRST_COMPLETED)
                now = time.monotonic()
                for fut, (deadline, limit) in list(deadlines.items()):
                    if fut in running and fut not in done_futures and now >= deadline:
                        task = running.pop(fut)
                        abandoned.add(fut)
                        task["status"] = "failed"
                        task["error"] = f"任务超时（>{limit:g} 秒，后台线程结果丢弃）"
                        task["finished_at"] = _now_iso()
                        task["duration_ms"] = int((now - task_start.get(fut, now)) * 1000)
                        self._log(f"⏰ 《{task['title']}》超时 {limit:g} 秒，标记 failed")
                        self._checkpoint(orch)
                for fut in done_futures:
                    if fut not in running:
                        continue
                    task = running.pop(fut)
                    ok = fut.result()
                    task["status"] = "done" if ok else "failed"
                    if ok:
                        self._budget_used += len(task.get("output") or "")
                    task["finished_at"] = _now_iso()
                    task["duration_ms"] = int((time.monotonic() - task_start.get(fut, time.monotonic())) * 1000)
                    self._log(f"{'✅' if ok else '❌'} 《{task['title']}》{'完成' if ok else '失败: ' + task['error']}")
                    self._checkpoint(orch)
        finally:
            # 超时/取消遗弃的线程无法强杀：不等待它们，避免整个运行被拖住
            try:
                pool.shutdown(wait=False, cancel_futures=True)
            except TypeError:  # 极旧 Python 无 cancel_futures
                pool.shutdown(wait=False)
        summary = {s: sum(1 for t in orch.tasks if t["status"] == s) for s in STATUSES}
        self.finished_at = _now_iso()
        self.duration_ms = int((time.monotonic() - start_mono) * 1000)
        self.last_summary = summary
        self._log(f"🏁 运行结束: {summary}，耗时 {self.duration_ms} ms")
        self._checkpoint(orch)
        self.last_record = make_run_record(
            orch, summary, executor_name=getattr(self.executor, "name", ""),
            run_id=self.run_id, started_at=self.started_at,
            finished_at=self.finished_at, duration_ms=self.duration_ms,
            resumed=bool(resume), cancelled=self._cancel.is_set())
        if self.history_store is not None:
            try:
                self.history_store.append_history(self.last_record)
            except OSError as e:
                self._log(f"⚠ 运行历史写入失败: {e}")
        return summary

def example_orchestration():
    """内置示例：研究 → 并行分析（利/弊）→ 汇总。"""
    orch = Orchestration("示例：新功能评估")
    t1 = orch.add_task("调研背景", "研究员", "调研给小狗知识库加白板功能的背景与同类做法")
    t2 = orch.add_task("分析收益", "分析师", "分析白板功能的收益", depends_on=[t1["id"]])
    t3 = orch.add_task("分析风险", "审查员", "审查白板功能的成本与风险", depends_on=[t1["id"]])
    orch.add_task("汇总成文", "写手", "汇总收益与风险，写成评估结论",
                  depends_on=[t2["id"], t3["id"]])
    return orch

# ---------- 任务模板 ----------
# 学 CrewAI「角色+任务+expected_output 先声明」的思路：模板只做 {topic} 文本替换，
# 不用 eval/format 任意字段，避免模板注入执行代码。
TASK_TEMPLATES = {
    "调研报告": {
        "description": "研究员调研 → 分析师对比 → 审查员挑错 → 写手成稿",
        "tasks": [
            ("调研背景", "研究员", "围绕「{topic}」收集关键事实、来源线索与待核查项", []),
            ("对比分析", "分析师", "对比「{topic}」各方案的收益、成本与风险", [0]),
            ("审查挑错", "审查员", "审查「{topic}」分析中的漏洞、风险与不一致", [1]),
            ("汇总成稿", "写手", "把「{topic}」的调研与分析写成结构清晰的报告", [1, 2]),
        ]},
    "代码评审": {
        "description": "程序员梳理实现 → 审查员查风险 → 程序员给修复 → 写手出结论",
        "tasks": [
            ("梳理实现", "程序员", "梳理「{topic}」的实现思路、模块划分与边界情况", []),
            ("审查风险", "审查员", "审查「{topic}」的 bug、安全与性能风险，按严重程度排序", [0]),
            ("修复方案", "程序员", "针对审查意见给出「{topic}」的可运行修复方案与测试方法", [1]),
            ("评审结论", "写手", "汇总「{topic}」评审结论：问题、修复与验收标准", [1, 2]),
        ]},
    "方案对比": {
        "description": "规划者定标准 → 分析师算利弊 与 审查员查风险 并行 → 写手给建议",
        "tasks": [
            ("定验收标准", "规划者", "为「{topic}」拆步骤、定依赖与每步验收标准", []),
            ("利弊分析", "分析师", "用表格对比「{topic}」各方案收益/成本/风险", [0]),
            ("风险审查", "审查员", "审查「{topic}」各方案的最坏情况与兜底办法", [0]),
            ("给出建议", "写手", "汇总利弊与风险，给出「{topic}」的明确建议及理由", [1, 2]),
        ]},
    "内容创作": {
        "description": "研究员备素材 → 规划者列提纲 → 写手成稿 → 审查员润色把关",
        "tasks": [
            ("收集素材", "研究员", "围绕「{topic}」收集素材与事实，标注来源线索", []),
            ("列提纲", "规划者", "为「{topic}」列提纲：结构、顺序与每节要点", [0]),
            ("写成稿", "写手", "按提纲把「{topic}」写成通顺自然的成稿", [0, 1]),
            ("把关润色", "审查员", "检查「{topic}」成稿的事实、逻辑与表达问题并给修改意见", [2]),
        ]},
}

def list_templates():
    return {name: spec["description"] for name, spec in TASK_TEMPLATES.items()}

def build_from_template(name, topic):
    """按模板名 + 主题生成编排。主题只做纯文本替换并限长。"""
    if name not in TASK_TEMPLATES:
        raise ValueError(f"模板不存在: {name}（可选: {'、'.join(TASK_TEMPLATES)}）")
    topic = str(topic or "").strip()
    if not topic:
        raise ValueError("主题不能为空")
    if len(topic) > 200:
        raise ValueError("主题过长（上限 200 字）")
    orch = Orchestration(f"{name}：{topic}")
    created = []
    for title, agent, prompt, dep_idx in TASK_TEMPLATES[name]["tasks"]:
        created.append(orch.add_task(
            title, agent, prompt.replace("{topic}", topic),
            depends_on=[created[i]["id"] for i in dep_idx], retries=1))
    return orch

# ---------- 运行记录 / 汇总报告 ----------
def make_run_record(orch, summary=None, executor_name="", run_id="",
                    started_at="", finished_at="", duration_ms=0,
                    resumed=False, cancelled=False):
    if summary is None:
        summary = {s: sum(1 for t in orch.tasks if t["status"] == s) for s in STATUSES}
    return {"run_id": run_id or _id("run_"), "orchestration": orch.name,
            "executor": executor_name, "started_at": started_at,
            "finished_at": finished_at or _now_iso(),
            "duration_ms": _safe_int(duration_ms, 0),
            "resumed": bool(resumed), "cancelled": bool(cancelled),
            "summary": dict(summary),
            "estimated_input_tokens": (orch.plan()["estimated_input_tokens"]
                                       if orch.tasks and not orch.validate() else 0),
            "approval_tasks": [t["title"] for t in orch.tasks if t.get("requires_approval")],
            "tasks": [{"title": t["title"], "agent": t["agent"], "status": t["status"],
                       "attempts": t.get("attempts", 0),
                       "duration_ms": t.get("duration_ms", 0),
                       "error": t.get("error", "")} for t in orch.tasks]}

def render_report(orch, summary=None, logs=None, executor_name="", record=None):
    """Markdown 汇总报告：统计表 + 每任务状态/耗时/输出/错误 + 日志。"""
    record = record or make_run_record(orch, summary, executor_name=executor_name)
    summary = record["summary"]
    lines = [f"# 运行报告：{orch.name}", "",
             f"- 运行 ID：{record['run_id']}",
             f"- 执行器：{record.get('executor') or executor_name or '未知'}",
             f"- 开始：{record.get('started_at') or '-'}　结束：{record.get('finished_at') or '-'}"
             f"　耗时：{record.get('duration_ms', 0)} ms",
             f"- 恢复运行：{'是' if record.get('resumed') else '否'}　"
             f"已取消：{'是' if record.get('cancelled') else '否'}", ""]
    if "模拟" in (record.get("executor") or executor_name or ""):
        lines += ["> ⚠ 本次使用离线规则执行器（模拟，未调用大模型），输出为模板生成，"
                  "仅用于验证编排流程，不能当作真实智能体结论。", ""]
    lines += ["## 统计", "", "| 状态 | 数量 |", "|---|---|"]
    lines += [f"| {s} | {summary.get(s, 0)} |" for s in STATUSES]
    lines += ["", "## 依赖图", "", "```", orch.dependency_graph(), "```", "",
              "## 任务明细", ""]
    for t in orch.tasks:
        lines.append(f"### 《{t['title']}》（{t['agent']}）— {t['status']}")
        lines.append(f"- 尝试 {t.get('attempts', 0)} 次，耗时 {t.get('duration_ms', 0)} ms")
        if t.get("error"):
            lines.append(f"- 错误：{t['error']}")
        if t.get("output"):
            lines += ["", t["output"], ""]
    if logs:
        lines += ["## 运行日志", "", "```"] + list(logs) + ["```", ""]
    return "\n".join(lines).rstrip() + "\n"

# ---------- 持久化 / 导入导出 / 检查点 / 历史 ----------
def _atomic_write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return str(path)

def save_checkpoint(orch, path, run_id=""):
    """原子写检查点：编排全状态 + 运行元信息，供 resume 跳过已完成任务。"""
    data = orch.to_dict()
    data["_checkpoint"] = {"run_id": run_id, "saved_at": _now_iso(),
                           "done": sum(1 for t in orch.tasks if t["status"] == "done"),
                           "total": len(orch.tasks)}
    return _atomic_write_json(path, data)

def load_checkpoint(path):
    return import_orchestration(path)

class AgentStore:
    def __init__(self, data_dir=None):
        self.data_dir = Path(data_dir) if data_dir else default_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def _safe_path(self, filename):
        """防目录穿越：数据目录内只允许纯文件名（无路径分隔符/.. /绝对路径）。"""
        name = str(filename or "")
        if (not name or name != Path(name).name or name in (".", "..")
                or "/" in name or "\\" in name or "\x00" in name):
            raise ValueError(f"不合法的文件名: {filename!r}")
        if not re.fullmatch(r"[\w.\-\u4e00-\u9fff]+", name):
            raise ValueError(f"不合法的文件名: {filename!r}")
        path = (self.data_dir / name).resolve()
        if path.parent != self.data_dir.resolve():
            raise ValueError("路径越出数据目录")
        return path

    def save_orchestration(self, orch, filename="orchestration.json"):
        return _atomic_write_json(self._safe_path(filename), orch.to_dict())

    def load_orchestration(self, filename="orchestration.json"):
        return import_orchestration(self._safe_path(filename))

    def save_checkpoint(self, orch, filename="checkpoint.json", run_id=""):
        return save_checkpoint(orch, self._safe_path(filename), run_id=run_id)

    def load_checkpoint(self, filename="checkpoint.json"):
        return load_checkpoint(self._safe_path(filename))

    def append_history(self, record, filename="history.jsonl"):
        path = self._safe_path(filename)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        return str(path)

    def list_history(self, limit=20, filename="history.jsonl"):
        path = self._safe_path(filename)
        if not path.exists():
            return []
        records = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue  # 坏行跳过，不让一条损坏记录拖垮历史列表
            if isinstance(item, dict):
                records.append(item)
        limit = max(1, _safe_int(limit, 20))
        return records[-limit:][::-1]  # 最新在前

def export_orchestration(orch, path):
    return _atomic_write_json(path, orch.to_dict())

def import_orchestration(path):
    p = Path(path)
    size = p.stat().st_size
    if size > MAX_IMPORT_BYTES:
        raise ValueError(f"编排文件过大（{size} 字节，上限 {MAX_IMPORT_BYTES}）")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except ValueError as e:
        raise ValueError(f"编排文件不是合法 JSON: {e}") from e
    return Orchestration.from_dict(data)
