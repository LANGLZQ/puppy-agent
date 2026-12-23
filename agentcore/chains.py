"""链式编排（v1.3 D组）：顺序/路由/并行链、工具注册表与参数校验、
提示词模板变量、运行追踪 trace 树、失败重试与降级、窗口记忆。
只学 LangChain/LangSmith 等公开思路自写，纯标准库，无广告。
诚实标注：离线内置工具是确定性规则，不是 LLM；真模型仍走 core 的端点执行器。
"""
from __future__ import annotations
import ast, json, operator, re, threading, time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

class ChainError(ValueError): pass

# ---------- 提示词模板 ----------
_VAR = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
class PromptTemplate:
    """{变量} 模板：变量提取、缺失严格报错、默认值、partial 预填。"""
    def __init__(self, template, defaults=None):
        if not isinstance(template, str) or not template.strip():
            raise ChainError("模板不能为空")
        self.template = template
        self.defaults = dict(defaults or {})
        self.variables = sorted(set(_VAR.findall(template)))
        unknown = set(self.defaults) - set(self.variables)
        if unknown: raise ChainError(f"默认值含未知变量：{sorted(unknown)}")
    def render(self, values=None, strict=True, **kw):
        vals = {**self.defaults, **(values or {}), **kw}
        missing = [v for v in self.variables if v not in vals]
        if missing and strict: raise ChainError(f"模板缺少变量：{missing}")
        extra = set(vals) - set(self.variables)
        if extra and strict: raise ChainError(f"模板多余变量：{sorted(extra)}")
        return _VAR.sub(lambda m: str(vals.get(m.group(1), m.group(0))), self.template)
    def partial(self, **kw):
        return PromptTemplate(self.template, {**self.defaults, **kw})

# ---------- 追踪 ----------
@dataclass
class TraceNode:
    name: str; kind: str = "step"; status: str = "running"
    started: float = field(default_factory=time.time); duration_ms: float = 0.0
    detail: str = ""; children: list = field(default_factory=list); attempts: int = 1
    def finish(self, status="ok", detail=""):
        self.status, self.detail = status, str(detail)[:300]
        self.duration_ms = round((time.time() - self.started) * 1000, 2)
    def to_dict(self):
        return {"name": self.name, "kind": self.kind, "status": self.status,
                "duration_ms": self.duration_ms, "attempts": self.attempts,
                "detail": self.detail, "children": [c.to_dict() for c in self.children]}
    def render(self, indent=0):
        icon = {"ok": "✅", "failed": "❌", "fallback": "↩️", "running": "▶"}.get(self.status, "·")
        line = (f"{'  '*indent}{icon} {self.name} [{self.kind}] {self.status} "
                f"{self.duration_ms}ms 尝试{self.attempts}" + (f" — {self.detail}" if self.detail else ""))
        return "\n".join([line] + [c.render(indent + 1) for c in self.children])

class Tracer:
    def __init__(self, root_name="chain"):
        self.root = TraceNode(root_name, "chain"); self._stack = [self.root]
        self._lock = threading.Lock()
    def node(self, name, kind="step"):
        n = TraceNode(name, kind)
        with self._lock: self._stack[-1].children.append(n)
        return n
    def finish(self, status="ok", detail=""): self.root.finish(status, detail)
    def render(self): return self.root.render()
    def to_dict(self): return self.root.to_dict()
    def to_json(self): return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)

# ---------- 工具注册表 ----------
_TYPES = {"str": str, "int": int, "float": (int, float), "bool": bool,
          "list": list, "dict": dict, "any": object}
class ToolRegistry:
    """工具=函数+参数 schema。调用前校验必填/类型/枚举/范围/未知参数。"""
    def __init__(self): self._tools = {}
    def register(self, name, func, description="", params=None, replace=False):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", name or ""):
            raise ChainError(f"工具名不合法：{name!r}")
        if name in self._tools and not replace: raise ChainError(f"工具已注册：{name}")
        if not callable(func): raise ChainError("工具必须是可调用对象")
        for pname, spec in (params or {}).items():
            if spec.get("type", "any") not in _TYPES:
                raise ChainError(f"参数 {pname} 类型未知：{spec.get('type')}")
        self._tools[name] = {"func": func, "description": description, "params": params or {}}
        return func
    def tool(self, name, description="", params=None):
        def deco(fn): self.register(name, fn, description, params); return fn
        return deco
    def names(self): return sorted(self._tools)
    def describe(self):
        return [{"name": n, "description": t["description"], "params": t["params"]}
                for n, t in sorted(self._tools.items())]
    def validate(self, name, args):
        if name not in self._tools: raise ChainError(f"未知工具：{name}（已注册：{self.names()}）")
        if not isinstance(args, dict): raise ChainError("工具参数必须是对象 dict")
        spec_all = self._tools[name]["params"]
        unknown = set(args) - set(spec_all)
        if unknown: raise ChainError(f"工具 {name} 未知参数：{sorted(unknown)}")
        out = {}
        for pname, spec in spec_all.items():
            if pname not in args:
                if "default" in spec: out[pname] = spec["default"]; continue
                if spec.get("required", True): raise ChainError(f"工具 {name} 缺少必填参数：{pname}")
                continue
            v, typ = args[pname], spec.get("type", "any")
            if typ == "int" and isinstance(v, bool): raise ChainError(f"参数 {pname} 应为 int")
            if typ == "float" and isinstance(v, bool): raise ChainError(f"参数 {pname} 应为 float")
            if not isinstance(v, _TYPES[typ]): raise ChainError(f"参数 {pname} 应为 {typ}，实际 {type(v).__name__}")
            if "enum" in spec and v not in spec["enum"]:
                raise ChainError(f"参数 {pname} 须在 {spec['enum']} 内，实际 {v!r}")
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                if "min" in spec and v < spec["min"]: raise ChainError(f"参数 {pname} 小于最小值 {spec['min']}")
                if "max" in spec and v > spec["max"]: raise ChainError(f"参数 {pname} 大于最大值 {spec['max']}")
            if isinstance(v, str) and "max_len" in spec and len(v) > spec["max_len"]:
                raise ChainError(f"参数 {pname} 超长（>{spec['max_len']}）")
            out[pname] = v
        return out
    def call(self, name, args=None, tracer=None):
        clean = self.validate(name, args or {})
        node = tracer.node(name, "tool") if tracer else None
        try:
            result = self._tools[name]["func"](**clean)
        except Exception as e:
            if node: node.finish("failed", e)
            raise
        if node: node.finish("ok", repr(result)[:120])
        return result

# 安全计算器（AST 白名单，禁任意代码）
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
        ast.Div: operator.truediv, ast.Mod: operator.mod, ast.Pow: operator.pow,
        ast.USub: operator.neg, ast.UAdd: operator.pos}
def _calc(expr):
    def ev(n):
        if isinstance(n, ast.Expression): return ev(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)): return n.value
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            if isinstance(n.op, ast.Pow) and abs(ev(n.right)) > 100: raise ChainError("指数过大")
            return _OPS[type(n.op)](ev(n.left), ev(n.right))
        if isinstance(n, ast.UnaryOp) and type(n.op) in _OPS: return _OPS[type(n.op)](ev(n.operand))
        raise ChainError("表达式含不允许的语法（只许数字与 + - * / % ** 括号）")
    return ev(ast.parse(expr, mode="eval"))

def builtin_registry():
    r = ToolRegistry()
    r.register("calculator", lambda expr: _calc(expr), "安全算术计算",
               {"expr": {"type": "str", "max_len": 200}})
    r.register("word_count", lambda text: len(re.findall(r"[\u4e00-\u9fff]|[A-Za-z0-9]+", text)),
               "中英词数统计", {"text": {"type": "str", "max_len": 100000}})
    r.register("summarize_lines", lambda text, max_lines=3: "\n".join(
        [ln.strip() for ln in text.splitlines() if ln.strip()][:max_lines]),
        "取前 N 个非空行作摘要（规则版，非 AI）",
        {"text": {"type": "str"}, "max_lines": {"type": "int", "min": 1, "max": 50, "default": 3}})
    r.register("keyword_hits", lambda text, keywords: {k: text.lower().count(k.lower()) for k in keywords},
               "关键词命中计数", {"text": {"type": "str"}, "keywords": {"type": "list"}})
    return r

# ---------- 记忆 ----------
class WindowMemory:
    """短期窗口记忆：只保留最近 N 轮，可检索、可导出（学 LangChain 短期记忆）。"""
    def __init__(self, max_turns=20):
        if max_turns < 1: raise ChainError("max_turns 至少 1")
        self.max_turns, self.turns = max_turns, []
    def add(self, role, content):
        self.turns.append({"role": str(role), "content": str(content)[:4000],
                           "t": time.strftime("%Y-%m-%d %H:%M:%S")})
        self.turns = self.turns[-self.max_turns:]
    def context(self, max_chars=4000):
        text = "\n".join(f"{t['role']}: {t['content']}" for t in self.turns)
        return text[-max_chars:]
    def search(self, keyword):
        return [t for t in self.turns if keyword.lower() in t["content"].lower()]
    def clear(self): self.turns.clear()

# ---------- 链 ----------
@dataclass
class Step:
    name: str; func: object; retries: int = 0; backoff: float = 0.0
    fallback: object = None  # 可调用(输入,异常)->结果，或静态值
    def __post_init__(self):
        if not callable(self.func): raise ChainError(f"步骤 {self.name} 不可调用")
        if not (0 <= self.retries <= 5): raise ChainError("retries 须在 0..5")

def _run_step(step, value, tracer, sleep=time.sleep):
    node = tracer.node(step.name, "step") if tracer else None
    last = None
    for attempt in range(1, step.retries + 2):
        if node: node.attempts = attempt
        try:
            out = step.func(value)
            if node: node.finish("ok" if attempt == 1 else "ok", f"第{attempt}次成功" if attempt > 1 else "")
            return out
        except Exception as e:
            last = e
            if attempt <= step.retries and step.backoff: sleep(step.backoff * attempt)
    if step.fallback is not None:
        out = step.fallback(value, last) if callable(step.fallback) else step.fallback
        if node: node.finish("fallback", f"重试耗尽后降级：{last}")
        return out
    if node: node.finish("failed", last)
    raise ChainError(f"步骤《{step.name}》失败（尝试 {step.retries+1} 次）：{last}") from last

class SequentialChain:
    """顺序链：上一步输出作下一步输入；dict 输出自动合并进上下文。"""
    def __init__(self, steps, name="顺序链"):
        if not steps: raise ChainError("顺序链至少一步")
        self.steps, self.name = list(steps), name
    def run(self, value=None, tracer=None, sleep=time.sleep):
        tracer = tracer or Tracer(self.name); ctx = value
        try:
            for step in self.steps:
                out = _run_step(step, ctx, tracer, sleep)
                ctx = {**ctx, **out} if isinstance(ctx, dict) and isinstance(out, dict) else out
        except Exception as e:
            tracer.finish("failed", e); raise
        tracer.finish("ok"); return ctx, tracer

class ParallelChain:
    """并行链：同输入扇出多步真并行；partial=True 时单步失败不拖垮整链。"""
    def __init__(self, steps, name="并行链", max_workers=4, partial=False):
        if not steps: raise ChainError("并行链至少一步")
        names = [s.name for s in steps]
        if len(set(names)) != len(names): raise ChainError("并行步骤名不能重复")
        self.steps, self.name, self.max_workers, self.partial = list(steps), name, max_workers, partial
    def run(self, value=None, tracer=None, sleep=time.sleep):
        tracer = tracer or Tracer(self.name); results, errors = {}, {}
        with ThreadPoolExecutor(max_workers=min(self.max_workers, len(self.steps))) as ex:
            futs = {ex.submit(_run_step, s, value, tracer, sleep): s.name for s in self.steps}
            for fut, name in futs.items():
                try: results[name] = fut.result()
                except Exception as e: errors[name] = str(e)
        if errors and not self.partial:
            tracer.finish("failed", errors)
            raise ChainError(f"并行链失败：{errors}")
        tracer.finish("fallback" if errors else "ok", errors or "")
        return {"results": results, "errors": errors}, tracer

class RouterChain:
    """路由链：按谓词/关键词选分支，未命中走默认分支，无默认则报错。"""
    def __init__(self, routes, default=None, name="路由链"):
        if not routes: raise ChainError("路由链至少一条路由")
        self.routes, self.default, self.name = list(routes), default, name
    @classmethod
    def by_keywords(cls, mapping, default=None, name="关键词路由"):
        routes = []
        for key, words in mapping.items():
            words = [words] if isinstance(words, str) else list(words)
            routes.append((key, lambda v, ws=words: any(
                w.lower() in (v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)).lower()
                for w in ws)))
        return cls(routes, default, name)
    def run(self, value, branches, tracer=None):
        """branches: {路由键: Step 或 可调用}"""
        tracer = tracer or Tracer(self.name)
        chosen = next((k for k, pred in self.routes if pred(value)), self.default)
        if chosen is None:
            tracer.finish("failed", "无路由命中且无默认分支")
            raise ChainError("路由未命中且无默认分支")
        if chosen not in branches: raise ChainError(f"路由 {chosen} 无对应分支")
        branch = branches[chosen]
        step = branch if isinstance(branch, Step) else Step(str(chosen), branch)
        node = tracer.node(f"路由→{chosen}", "route"); node.finish("ok")
        out = _run_step(step, value, tracer)
        tracer.finish("ok", f"命中 {chosen}")
        return {"route": chosen, "output": out}, tracer

# ---------- 声明式规格（CLI chain-run 用） ----------
def run_spec(spec, registry=None):
    """spec: {name, template?, steps:[{tool,args,retries,fallback}]} 真执行。
    args 里字符串 {input}/{上一步键} 从上下文替换。"""
    if not isinstance(spec, dict) or not spec.get("steps"):
        raise ChainError("规格须含非空 steps 数组")
    registry = registry or builtin_registry()
    ctx = dict(spec.get("input") or {})
    if spec.get("template"):
        ctx["prompt"] = PromptTemplate(spec["template"]).render(ctx, strict=False)
    steps = []
    for i, raw in enumerate(spec["steps"]):
        if not isinstance(raw, dict) or "tool" not in raw:
            raise ChainError(f"第{i+1}步缺 tool")
        tool, raw_args = raw["tool"], raw.get("args") or {}
        def make(tool=tool, raw_args=raw_args):
            def fn(ctx):
                args = {}
                for k, v in raw_args.items():
                    if isinstance(v, str) and v.startswith("{") and v.endswith("}"):
                        key = v[1:-1]
                        if key not in ctx: raise ChainError(f"上下文无变量 {key}")
                        args[k] = ctx[key]
                    else: args[k] = v
                return {tool: registry.call(tool, args)}
            return fn
        steps.append(Step(raw.get("name") or tool, make(),
                          retries=int(raw.get("retries", 0)),
                          fallback=raw.get("fallback")))
    out, tracer = SequentialChain(steps, spec.get("name", "声明式链")).run(ctx)
    return out, tracer

def demo():
    """内置演示：模板→并行(词数/关键词)→路由→汇总，返回 (结果, trace文本)。"""
    reg = builtin_registry(); tracer = Tracer("演示链")
    text = "小狗智能体支持链式编排。工具注册表会校验参数。追踪树能看清每一步。"
    prompt = PromptTemplate("请分析：{text}（风格：{style}）", {"style": "简洁"}).render({"text": text})
    par, _ = ParallelChain([
        Step("词数", lambda _: reg.call("word_count", {"text": text}, tracer)),
        Step("关键词", lambda _: reg.call("keyword_hits",
             {"text": text, "keywords": ["链", "工具", "追踪"]}, tracer)),
        Step("计算", lambda _: reg.call("calculator", {"expr": "(3+4)*6"}, tracer)),
    ], partial=True).run(text, tracer)
    routed, _ = RouterChain.by_keywords(
        {"技术": ["工具", "追踪"], "生活": ["天气", "做饭"]}, default="通用").run(
        text, {"技术": lambda v: "走技术分析分支", "生活": lambda v: "走生活分支",
               "通用": lambda v: "走通用分支"}, tracer)
    tracer.finish("ok")
    return {"prompt": prompt, "parallel": par, "routed": routed}, tracer.render()
