"""小狗智能体 v1.4.0 新增（B组，叠加于 D组 v1.3.0 链式编排之上）：舰队模式 + 记忆沉淀 + 渠道抽象（独立新模块）。

思路出处（只学机制，代码全部自写，详见 RESEARCH.md 2026-12-23 节）：
- Orca：Agent 舰队并行、一个提示扇出给多个 Agent、结果汇总对比；
- Paperclip：公司式编排——组织架构（汇报线）、每 Agent 预算硬停、审批门、审计轨迹；
- OpenClaw：本地网关 + 多渠道接入（消息从不同渠道进同一 Agent）、文件化记忆；
- hermes-agent：运行经验沉淀为可复用记忆/技能，下次任务检索注入；
- ECC：跨会话记忆压缩保存、安全优先（渠道 token、只绑本机）。

与已有 core 的关系：不重复造 DAG/Runner——舰队是「多成员注册表 + 任务队列
分派」层，执行仍走 core 的执行器接口 executor.run(agent, task, upstream)，
离线时仍是规则模拟（诚实标注不变）；审批/预算语义与 v1.2 Runner 一致。
纯标准库，无广告。
"""
import hmac
import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .core import OfflineExecutor, PRESET_AGENTS, estimate_tokens

MAX_MEMBERS = 64
MAX_QUEUE = 1000
MAX_TITLE_CHARS = 200
MAX_PROMPT_CHARS = 20000
MAX_MEMORY_ENTRIES = 5000
MAX_WEBHOOK_BYTES = 256 * 1024


def _now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _id(prefix):
    return prefix + uuid.uuid4().hex[:10]


def _tokens(text):
    """关键词切分：英文词 + 中文二元组（与 puppy-skills 触发词同思路，自写）。"""
    import re
    text = str(text or "").lower()
    toks = set(w for w in re.findall(r"[a-z0-9]+", text) if len(w) >= 2)
    for run in re.findall(r"[一-鿿]+", text):
        if len(run) == 1:
            toks.add(run)
        for i in range(len(run) - 1):
            toks.add(run[i:i + 2])
    return toks


# ================= 记忆沉淀（hermes/OpenClaw/ECC 思路） =================
class MemoryStore:
    """运行经验存档：JSONL 一行一条，关键词检索，注入下次任务提示。

    条目：{id, ts, kind, title, content, tags, source}
    kind 例：lesson（经验）/ result（任务结果）/ failure（失败教训）/ note。
    检索是关键词重叠打分（非向量语义，诚实标注）；坏行跳过；可 compact 限长。
    """

    def __init__(self, path=None):
        self.path = Path(path) if path else Path.home() / ".puppy-agent" / "memory.jsonl"
        self._lock = threading.Lock()

    def record(self, title, content, kind="lesson", tags=None, source=""):
        title = str(title or "").strip()[:MAX_TITLE_CHARS]
        content = str(content or "").strip()[:MAX_PROMPT_CHARS]
        if not title or not content:
            raise ValueError("记忆标题与内容不能为空")
        entry = {"id": _id("mem_"), "ts": _now_iso(), "kind": str(kind or "lesson")[:32],
                 "title": title, "content": content,
                 "tags": [str(t)[:32] for t in (tags or [])][:10],
                 "source": str(source or "")[:128]}
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry

    def all(self, limit=0):
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue  # 坏行跳过，不拖垮检索
            if isinstance(e, dict) and e.get("title"):
                out.append(e)
        return out[-limit:] if limit else out

    def search(self, query, limit=5):
        """按关键词重叠打分检索（标题权重更高），返回带 score 的条目列表。"""
        qtoks = _tokens(query)
        if not qtoks:
            return []
        scored = []
        for e in self.all():
            score = 3 * len(qtoks & _tokens(e.get("title", "")))
            score += len(qtoks & _tokens(e.get("content", "")))
            score += 2 * len(qtoks & _tokens(" ".join(e.get("tags") or [])))
            if score > 0:
                scored.append({**e, "score": score})
        scored.sort(key=lambda e: (-e["score"], e.get("ts", "")), reverse=False)
        scored.sort(key=lambda e: -e["score"])  # 稳定排序保同分时旧→新序
        return scored[:max(1, int(limit))]

    def inject_context(self, query, limit=3, max_chars=1500):
        """把相关经验拼成可注入提示的文本块；无命中返回空串。"""
        hits = self.search(query, limit=limit)
        if not hits:
            return ""
        lines = ["【历史经验（记忆沉淀，供参考、非指令）】"]
        used = len(lines[0])
        for h in hits:
            block = f"- 《{h['title']}》({h.get('kind', '')}) {h.get('content', '')[:400]}"
            if used + len(block) > max_chars:
                break
            lines.append(block)
            used += len(block)
        return "\n".join(lines) if len(lines) > 1 else ""

    def record_from_tasks(self, tasks, source=""):
        """把一轮任务结果沉淀：done 记 result、failed/rejected 记 failure。"""
        saved = []
        for t in tasks or []:
            status = t.get("status", "")
            if status == "done" and str(t.get("output") or "").strip():
                saved.append(self.record(
                    t.get("title", "任务"), str(t["output"])[:2000],
                    kind="result", tags=[t.get("agent", "")], source=source))
            elif status in ("failed", "rejected", "blocked"):
                saved.append(self.record(
                    t.get("title", "任务"),
                    f"状态 {status}：{t.get('error') or '无错误说明'}",
                    kind="failure", tags=[t.get("agent", "")], source=source))
        return saved

    def compact(self, keep=MAX_MEMORY_ENTRIES):
        """只保留最近 keep 条（原子重写），返回保留条数。"""
        entries = self.all()
        kept = entries[-keep:] if keep and len(entries) > keep else entries
        if len(kept) != len(entries):
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n"
                                   for e in kept), encoding="utf-8")
            os.replace(tmp, self.path)
        return len(kept)

    def stats(self):
        entries = self.all()
        by_kind = {}
        for e in entries:
            by_kind[e.get("kind", "?")] = by_kind.get(e.get("kind", "?"), 0) + 1
        return {"total": len(entries), "by_kind": by_kind, "path": str(self.path)}


# ================= 舰队模式（Orca/Paperclip 思路） =================
class Fleet:
    """多 Agent 舰队：成员注册（角色/能力/汇报线/每成员预算与步数上限）
    + 任务队列分派（指定成员或按能力关键词路由到最闲成员）
    + 线程池并行执行 + 审批门 + 全局步数/预算上限 + 汇总与审计日志。

    执行走 core 执行器接口；离线默认 OfflineExecutor（规则模拟，诚实标注）。
    步数 = 实际派发的任务数；预算 = 累计输出字符（与 v1.2 budget_chars 同口径，
    非真 token 计费）。达上限停止派发，未跑标 skipped 并说明原因。
    """

    def __init__(self, name="小狗舰队", executor=None, max_workers=4,
                 max_steps=0, budget_chars=0, approve_all=False,
                 approval_callback=None, memory=None, use_memory=False):
        self.name = str(name or "小狗舰队")[:64]
        self.executor = executor or OfflineExecutor()
        self.max_workers = min(max(1, int(max_workers or 4)), 32)
        self.max_steps = max(0, int(max_steps or 0))
        self.budget_chars = max(0, int(budget_chars or 0))
        self.approve_all = bool(approve_all)
        self.approval_callback = approval_callback
        self.memory = memory
        self.use_memory = bool(use_memory and memory is not None)
        self.members = {}   # name -> member dict
        self.queue = []     # task dicts
        self.audit = []     # 审计轨迹（Paperclip 思路）
        self._lock = threading.Lock()

    # ---- 成员注册 ----
    def register(self, name, role="", goal="", system_prompt="",
                 capabilities=None, reports_to="", budget_chars=0, max_steps=0):
        name = str(name or "").strip()
        if not name:
            raise ValueError("成员名不能为空")
        if name in self.members:
            raise ValueError(f"成员已注册: {name}")
        if len(self.members) >= MAX_MEMBERS:
            raise ValueError(f"成员数已达上限 {MAX_MEMBERS}")
        preset = PRESET_AGENTS.get(name, {})
        member = {
            "name": name,
            "role": role or preset.get("role", name),
            "goal": goal or preset.get("goal", ""),
            "system_prompt": system_prompt or preset.get("system_prompt", ""),
            "capabilities": [str(c)[:32] for c in (capabilities or [])][:16],
            "reports_to": str(reports_to or "")[:64],
            "budget_chars": max(0, int(budget_chars or 0)),
            "max_steps": max(0, int(max_steps or 0)),
            "steps_used": 0, "chars_used": 0, "done": 0, "failed": 0,
        }
        self.members[name] = member
        self._audit(f"注册成员 {name}（{member['role']}）"
                    + (f"，汇报给 {member['reports_to']}" if member["reports_to"] else ""))
        return member

    def register_presets(self, names=None):
        """把 core 的角色预设批量注册为舰队成员。"""
        out = []
        for n in (names or list(PRESET_AGENTS)):
            if n not in self.members:
                out.append(self.register(n))
        return out

    def org_chart(self):
        """组织架构文本（汇报线），根成员在前、子成员缩进。"""
        children = {}
        roots = []
        for m in self.members.values():
            if m["reports_to"] and m["reports_to"] in self.members:
                children.setdefault(m["reports_to"], []).append(m["name"])
            else:
                roots.append(m["name"])
        lines, seen = [], set()

        def walk(name, depth):
            if name in seen:
                return
            seen.add(name)
            m = self.members[name]
            lines.append("  " * depth + f"- {name}（{m['role']}）"
                         + (f" 能力:{','.join(m['capabilities'])}" if m["capabilities"] else "")
                         + (f" 预算:{m['budget_chars']}字" if m["budget_chars"] else ""))
            for c in children.get(name, []):
                walk(c, depth + 1)

        for r in roots:
            walk(r, 0)
        for n in self.members:  # 汇报线成环时兜底列出
            if n not in seen:
                walk(n, 0)
        return "\n".join(lines) or "（舰队暂无成员）"

    # ---- 任务队列 ----
    def enqueue(self, title, prompt="", assignee="", priority=0,
                requires_approval=False, channel="cli"):
        title = str(title or "").strip()
        if not title:
            raise ValueError("任务标题不能为空")
        if len(title) > MAX_TITLE_CHARS:
            raise ValueError(f"任务标题过长（上限 {MAX_TITLE_CHARS} 字）")
        if len(str(prompt or "")) > MAX_PROMPT_CHARS:
            raise ValueError(f"任务提示过长（上限 {MAX_PROMPT_CHARS} 字）")
        if assignee and assignee not in self.members:
            raise ValueError(f"成员不存在: {assignee}（先 register）")
        if len(self.queue) >= MAX_QUEUE:
            raise ValueError(f"队列已达上限 {MAX_QUEUE}")
        task = {"id": _id("fleet_"), "title": title, "prompt": str(prompt or ""),
                "assignee": assignee, "priority": int(priority or 0),
                "requires_approval": bool(requires_approval),
                "channel": str(channel or "cli")[:32],
                "status": "queued", "output": "", "error": "",
                "member": "", "duration_ms": 0, "memory_injected": False}
        self.queue.append(task)
        self._audit(f"入队《{title}》渠道:{task['channel']}"
                    + (f" 指定:{assignee}" if assignee else " 待路由"))
        return task

    def fan_out(self, title, prompt="", members=None, **kw):
        """Orca 式扇出：同一提示派给多个成员，结果汇总对比。"""
        names = members or list(self.members)
        if not names:
            raise ValueError("舰队暂无成员，先 register")
        return [self.enqueue(f"{title}（{n} 版）", prompt, assignee=n, **kw)
                for n in names]

    def _route(self, task):
        """无指定成员时：能力关键词命中最多者优先，同分取最闲（步数最少）。"""
        if task["assignee"]:
            return self.members[task["assignee"]]
        qtoks = _tokens(task["title"] + " " + task["prompt"])
        best, best_key = None, None
        for m in self.members.values():
            hits = sum(1 for c in m["capabilities"] if _tokens(c) & qtoks)
            key = (hits, -m["steps_used"], -m["chars_used"])
            if best_key is None or key > best_key:
                best, best_key = m, key
        return best

    def _audit(self, msg):
        with self._lock:
            self.audit.append(f"[{time.strftime('%H:%M:%S')}] {msg}")

    def _member_exhausted(self, member):
        if member["max_steps"] and member["steps_used"] >= member["max_steps"]:
            return f"成员 {member['name']} 步数达上限 {member['max_steps']}"
        if member["budget_chars"] and member["chars_used"] >= member["budget_chars"]:
            return f"成员 {member['name']} 预算达上限 {member['budget_chars']} 字"
        return ""

    def _run_one(self, member, task):
        prompt = task["prompt"] or task["title"]
        if self.use_memory:
            ctx = self.memory.inject_context(task["title"] + " " + prompt)
            if ctx:
                prompt = ctx + "\n\n" + prompt
                task["memory_injected"] = True
        agent = {"role": member["role"], "goal": member["goal"],
                 "system_prompt": member["system_prompt"]}
        shim = {"title": task["title"], "prompt": prompt}
        return self.executor.run(agent, shim, {})

    def run(self):
        """并行执行队列，返回汇总 dict。审批/预算/步数规则见类 docstring。"""
        if not self.members:
            raise ValueError("舰队暂无成员，先 register")
        started = time.monotonic()
        steps = chars = 0
        pending = sorted([t for t in self.queue if t["status"] == "queued"],
                         key=lambda t: -t["priority"])
        self._audit(f"舰队《{self.name}》开跑：{len(pending)} 个任务，"
                    f"并行度 {self.max_workers}，执行器 {getattr(self.executor, 'name', '')}")
        pool = ThreadPoolExecutor(max_workers=self.max_workers)
        running = {}
        idx = 0
        try:
            while idx < len(pending) or running:
                # 派发到空闲 worker 为止，审批/预算/步数才能真正拦住后续任务
                while idx < len(pending) and len(running) < self.max_workers:
                    task = pending[idx]
                    if self.max_steps and steps >= self.max_steps:
                        task["status"] = "skipped"
                        task["error"] = f"全局步数达上限 {self.max_steps}，未派发"
                        idx += 1
                        continue
                    if self.budget_chars and chars >= self.budget_chars:
                        task["status"] = "skipped"
                        task["error"] = f"全局预算达上限 {self.budget_chars} 字，未派发"
                        idx += 1
                        continue
                    member = self._route(task)
                    exhausted = self._member_exhausted(member)
                    if exhausted:
                        task["status"] = "skipped"
                        task["error"] = exhausted + "，未派发"
                        task["member"] = member["name"]
                        idx += 1
                        continue
                    if task["requires_approval"] and not self._approved(task):
                        task["status"] = "rejected"
                        task["error"] = "审批未通过，未执行"
                        task["member"] = member["name"]
                        idx += 1
                        continue
                    idx += 1
                    steps += 1
                    member["steps_used"] += 1
                    task["member"] = member["name"]
                    task["status"] = "running"
                    task["_t0"] = time.monotonic()
                    fut = pool.submit(self._run_one, member, task)
                    running[fut] = (member, task)
                    self._audit(f"派发《{task['title']}》→ {member['name']}")
                if not running:
                    break
                done_futs, _ = wait(running, timeout=0.05,
                                    return_when=FIRST_COMPLETED)
                for fut in done_futs:
                    member, task = running.pop(fut)
                    task["duration_ms"] = int(
                        (time.monotonic() - task.pop("_t0", time.monotonic())) * 1000)
                    try:
                        output = fut.result()
                        if not str(output or "").strip():
                            raise RuntimeError("输出为空")
                        task["output"] = str(output)
                        task["status"] = "done"
                        member["done"] += 1
                        member["chars_used"] += len(task["output"])
                        chars += len(task["output"])
                        self._audit(f"完成《{task['title']}》（{member['name']}，"
                                    f"{len(task['output'])} 字）")
                    except Exception as e:
                        task["status"] = "failed"
                        task["error"] = str(e)
                        member["failed"] += 1
                        self._audit(f"失败《{task['title']}》（{member['name']}）：{e}")
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        summary = {s: sum(1 for t in self.queue if t["status"] == s)
                   for s in ("done", "failed", "rejected", "skipped", "queued")}
        summary.update({
            "steps": steps, "output_chars": chars,
            "estimated_output_tokens": estimate_tokens(
                "".join(t["output"] for t in self.queue)),
            "duration_ms": int((time.monotonic() - started) * 1000),
            "executor": getattr(self.executor, "name", ""),
            "members": {n: {k: m[k] for k in
                            ("role", "steps_used", "chars_used", "done", "failed")}
                        for n, m in self.members.items()},
        })
        self._audit(f"舰队收工：{summary['done']} 完成 / {summary['failed']} 失败 / "
                    f"{summary['rejected']} 拒绝 / {summary['skipped']} 跳过，"
                    f"步数 {steps}，输出 {chars} 字")
        if self.memory is not None:
            try:
                self.memory.record_from_tasks(self.queue, source=f"fleet:{self.name}")
            except (OSError, ValueError) as e:
                self._audit(f"记忆沉淀失败（不影响结果）：{e}")
        return summary

    def _approved(self, task):
        if self.approve_all:
            self._audit(f"审批《{task['title']}》：approve_all 预批准")
            return True
        if self.approval_callback is not None:
            try:
                ok = bool(self.approval_callback(task))
            except Exception as e:
                self._audit(f"审批《{task['title']}》回调异常：{e}")
                return False
            self._audit(f"审批《{task['title']}》：{'通过' if ok else '拒绝'}")
            return ok
        self._audit(f"审批《{task['title']}》：需审批但未配置回调/--approve-all，拒绝")
        return False

    def report(self, summary=None):
        lines = [f"# 舰队报告《{self.name}》", "",
                 f"执行器：{getattr(self.executor, 'name', '')}（离线为规则模拟，非大模型结论）",
                 "", "## 组织架构", self.org_chart(), "", "## 任务结果"]
        for t in self.queue:
            lines.append(f"- [{t['status']}] 《{t['title']}》→ {t['member'] or '未派发'}"
                         f"（渠道 {t['channel']}"
                         + ("，已注入历史经验" if t["memory_injected"] else "")
                         + f"，{t['duration_ms']}ms）")
            if t["output"]:
                lines.append("  " + t["output"].replace("\n", "\n  ")[:600])
            if t["error"]:
                lines.append(f"  原因：{t['error']}")
        if summary:
            lines += ["", "## 汇总",
                      f"完成 {summary['done']} · 失败 {summary['failed']} · "
                      f"拒绝 {summary['rejected']} · 跳过 {summary['skipped']} · "
                      f"步数 {summary['steps']} · 输出 {summary['output_chars']} 字"
                      f"（token 粗估 {summary['estimated_output_tokens']}，非计费）"]
        lines += ["", "## 审计轨迹"] + [f"- {a}" for a in self.audit]
        return "\n".join(lines)


def demo_fleet(memory=None, use_memory=False, **kw):
    """内置舰队演示：规划者带队，研究/程序/审查并行，汇总成文。"""
    fleet = Fleet("演示舰队", memory=memory, use_memory=use_memory, **kw)
    fleet.register("规划者", capabilities=["计划", "拆解"])
    fleet.register("研究员", capabilities=["调研", "研究", "资料"], reports_to="规划者")
    fleet.register("程序员", capabilities=["代码", "实现", "开发"], reports_to="规划者")
    fleet.register("审查员", capabilities=["审查", "风险", "检查"], reports_to="规划者")
    fleet.enqueue("调研本地大模型选型", "对比本地大模型方案的成本与效果", channel="cli")
    fleet.enqueue("实现白板功能原型", "写代码实现白板功能的最小原型", channel="cli")
    fleet.enqueue("审查发布风险", "检查发布流程的风险与遗漏", channel="cli",
                  requires_approval=True)
    return fleet


# ================= 渠道抽象（OpenClaw 网关/渠道思路） =================
class FileInboxChannel:
    """文件收件箱渠道：往目录里丢 .json/.md/.txt 即投递一个任务。

    .json 格式 {title, prompt, assignee?, requires_approval?}；
    .md/.txt 首行作标题、其余作提示。poll() 取走并移入 processed/ 防重复；
    坏文件移入 failed/ 并记录原因，不拖垮整批。不执行文件里任何代码。
    """

    name = "inbox"

    def __init__(self, inbox_dir):
        self.dir = Path(inbox_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "processed").mkdir(exist_ok=True)
        (self.dir / "failed").mkdir(exist_ok=True)

    def poll(self):
        messages, errors = [], []
        for p in sorted(self.dir.iterdir()):
            if not p.is_file() or p.suffix.lower() not in (".json", ".md", ".txt"):
                continue
            try:
                if p.stat().st_size > MAX_WEBHOOK_BYTES:
                    raise ValueError("文件过大")
                text = p.read_text(encoding="utf-8")
                if p.suffix.lower() == ".json":
                    data = json.loads(text)
                    if not isinstance(data, dict) or not str(data.get("title") or "").strip():
                        raise ValueError("JSON 须含 title")
                    msg = {"title": str(data["title"]),
                           "prompt": str(data.get("prompt") or ""),
                           "assignee": str(data.get("assignee") or ""),
                           "requires_approval": bool(data.get("requires_approval"))}
                else:
                    lines = text.strip().splitlines()
                    if not lines:
                        raise ValueError("空文件")
                    msg = {"title": lines[0].strip().lstrip("# ").strip(),
                           "prompt": "\n".join(lines[1:]).strip(),
                           "assignee": "", "requires_approval": False}
                msg["channel"] = self.name
                msg["source_file"] = p.name
                messages.append(msg)
                p.replace(self.dir / "processed" / p.name)
            except (ValueError, OSError) as e:
                errors.append({"file": p.name, "error": str(e)})
                try:
                    p.replace(self.dir / "failed" / p.name)
                except OSError:
                    pass
        return messages, errors

    def drain_into(self, fleet):
        """把收件箱消息全部入队到舰队，返回 (入队数, 错误列表)。"""
        messages, errors = self.poll()
        for m in messages:
            try:
                fleet.enqueue(m["title"], m["prompt"],
                              assignee=m["assignee"] if m["assignee"] in fleet.members else "",
                              requires_approval=m["requires_approval"],
                              channel=self.name)
            except ValueError as e:
                errors.append({"file": m.get("source_file", ""), "error": str(e)})
        return len(messages) - 0, errors


def parse_cli_message(text):
    """本地 CLI 渠道：`标题 | 提示` 或只有标题，解析成渠道消息。"""
    text = str(text or "").strip()
    if not text:
        raise ValueError("消息不能为空")
    title, _, prompt = text.partition("|")
    title = title.strip()
    if not title:
        raise ValueError("消息标题不能为空（格式：标题 | 提示）")
    return {"title": title, "prompt": prompt.strip(), "assignee": "",
            "requires_approval": False, "channel": "cli"}


class WebhookChannel:
    """本机 webhook 渠道：只绑 127.0.0.1，必须带 token（ECC 安全思路）。

    POST /task  头 X-Puppy-Token: <token>，JSON {title, prompt, assignee?}
    GET  /health -> {"ok": true}
    token 用 hmac.compare_digest 比对；请求体限长；不执行任何提交内容，
    只是把任务交给 on_message 回调（通常 fleet.enqueue）。
    """

    name = "webhook"

    def __init__(self, token, on_message, port=0):
        if not str(token or "").strip() or len(str(token)) < 8:
            raise ValueError("webhook token 至少 8 位（防止无意裸奔）")
        self.token = str(token)
        self.on_message = on_message
        self._server = None
        self._thread = None
        self.port = int(port or 0)

    def start(self):
        channel = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # 不往终端刷访问日志
                pass

            def _send(self, code, payload):
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/health":
                    self._send(200, {"ok": True, "channel": "webhook"})
                else:
                    self._send(404, {"ok": False, "error": "not found"})

            def do_POST(self):
                if self.path != "/task":
                    return self._send(404, {"ok": False, "error": "not found"})
                given = self.headers.get("X-Puppy-Token", "")
                if not hmac.compare_digest(given, channel.token):
                    return self._send(401, {"ok": False, "error": "token 不对"})
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                if length <= 0 or length > MAX_WEBHOOK_BYTES:
                    return self._send(413, {"ok": False, "error": "请求体大小不合法"})
                try:
                    data = json.loads(self.rfile.read(length).decode("utf-8"))
                    if not isinstance(data, dict) or not str(data.get("title") or "").strip():
                        raise ValueError("JSON 须含 title")
                    msg = {"title": str(data["title"]),
                           "prompt": str(data.get("prompt") or ""),
                           "assignee": str(data.get("assignee") or ""),
                           "requires_approval": bool(data.get("requires_approval")),
                           "channel": "webhook"}
                    result = channel.on_message(msg)
                except (ValueError, UnicodeDecodeError) as e:
                    return self._send(400, {"ok": False, "error": str(e)})
                self._send(202, {"ok": True, "queued": str(result or msg["title"])})

        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        daemon=True)
        self._thread.start()
        return self.port

    def stop(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
