"""小狗智能体 GUI：分组控制区 + 任务看板 + 日志/报告/历史，深浅主题一致。"""
import queue, threading, tkinter as tk
from .core import (AgentStore, OfflineExecutor, Runner, build_from_template,
                   example_orchestration, list_templates, render_report)

THEMES = {
    "light": {"bg": "#f6f8f7", "panel": "#ffffff", "accent": "#2e9e6b",
              "accent_dark": "#237a52", "text": "#22302a", "muted": "#6b7a72",
              "border": "#d8e2dc", "warn": "#c0392b", "input": "#ffffff"},
    "dark": {"bg": "#1c2420", "panel": "#26312b", "accent": "#35b57a",
             "accent_dark": "#2e9e6b", "text": "#e6efe9", "muted": "#9db3a7",
             "border": "#3a4a41", "warn": "#e07a6b", "input": "#1c2420"},
}
COLORS = THEMES["light"]
ICONS = {"pending": "⏳ 待运行", "ready": "◐ 就绪", "running": "▶ 运行中",
         "done": "✅ 完成", "failed": "❌ 失败", "blocked": "⛔ 阻塞",
         "cancelled": "⏹ 已取消"}

def build_app(root, data_dir=None):
    root.title("🐶 小狗智能体")
    root.geometry("1020x640")
    store = AgentStore(data_dir)
    state = {"orch": example_orchestration(), "runner": None,
             "theme": "light", "logs": []}
    themed = []  # (widget, 角色) 角色决定深浅切换时刷哪组颜色

    def reg(widget, role):
        themed.append((widget, role))
        return widget

    def apply_theme():
        c = THEMES[state["theme"]]
        root.configure(bg=c["bg"])
        for w, role in themed:
            try:
                if role == "bg":
                    w.configure(bg=c["bg"])
                elif role == "panel":
                    w.configure(bg=c["panel"], highlightbackground=c["border"])
                elif role == "label_bg":
                    w.configure(bg=c["bg"], fg=c["text"])
                elif role == "label_panel":
                    w.configure(bg=c["panel"], fg=c["text"])
                elif role == "muted":
                    w.configure(bg=c["bg"], fg=c["muted"])
                elif role == "text":
                    w.configure(bg=c["panel"], fg=c["text"],
                                insertbackground=c["text"])
                elif role == "input":
                    w.configure(bg=c["input"], fg=c["text"],
                                insertbackground=c["text"])
                elif role == "accent":
                    w.configure(bg=c["accent"], fg="white",
                                activebackground=c["accent_dark"])
                elif role == "plain_btn":
                    w.configure(bg=c["panel"], fg=c["text"],
                                activebackground=c["border"])
                elif role == "warn_btn":
                    w.configure(bg=c["panel"], fg=c["warn"],
                                activebackground=c["border"])
            except tk.TclError:
                pass

    status = reg(tk.Label(root, text="就绪（离线模拟执行器，未配置大模型端点）",
                          anchor="w"), "muted")
    status.pack(side="bottom", fill="x", padx=8, pady=4)

    # —— 控制区分组：编排 / 模板 / 视图 ——
    controls = reg(tk.Frame(root), "bg"); controls.pack(fill="x", padx=8, pady=8)
    title = reg(tk.Label(controls, font=("", 13, "bold")), "label_bg")
    title.pack(side="left")

    run_group = reg(tk.Frame(controls), "bg"); run_group.pack(side="right")
    btn_run = reg(tk.Button(run_group, text="▶ 运行", relief="flat", padx=12), "accent")
    btn_run.pack(side="left", padx=2)
    btn_cancel = reg(tk.Button(run_group, text="⏹ 取消", relief="flat", padx=10,
                               state="disabled"), "warn_btn")
    btn_cancel.pack(side="left", padx=2)
    btn_theme = reg(tk.Button(run_group, text="🌙 深色", relief="flat", padx=10), "plain_btn")
    btn_theme.pack(side="left", padx=2)

    tpl_group = reg(tk.Frame(root), "bg"); tpl_group.pack(fill="x", padx=8, pady=(0, 8))
    reg(tk.Label(tpl_group, text="🧩 任务模板："), "label_bg").pack(side="left")
    tpl_var = tk.StringVar(value="调研报告")
    tpl_menu = reg(tk.OptionMenu(tpl_group, tpl_var, *list_templates()), "plain_btn")
    tpl_menu.pack(side="left", padx=4)
    topic_entry = reg(tk.Entry(tpl_group, width=34), "input")
    topic_entry.insert(0, "给小狗知识库加白板功能")
    topic_entry.pack(side="left", padx=4)
    btn_tpl = reg(tk.Button(tpl_group, text="应用模板", relief="flat", padx=10), "plain_btn")
    btn_tpl.pack(side="left", padx=2)
    btn_demo = reg(tk.Button(tpl_group, text="恢复示例", relief="flat", padx=10), "plain_btn")
    btn_demo.pack(side="left", padx=2)
    reg(tk.Label(tpl_group, text="  视图："), "label_bg").pack(side="left")
    btn_graph = reg(tk.Button(tpl_group, text="依赖图", relief="flat", padx=10), "plain_btn")
    btn_graph.pack(side="left", padx=2)
    btn_report = reg(tk.Button(tpl_group, text="汇总报告", relief="flat", padx=10), "plain_btn")
    btn_report.pack(side="left", padx=2)
    btn_history = reg(tk.Button(tpl_group, text="运行历史", relief="flat", padx=10), "plain_btn")
    btn_history.pack(side="left", padx=2)
    btn_fleet = reg(tk.Button(tpl_group, text="🚢 舰队演示", relief="flat", padx=10), "plain_btn")
    btn_fleet.pack(side="left", padx=2)
    btn_memory = reg(tk.Button(tpl_group, text="🧠 记忆检索", relief="flat", padx=10), "plain_btn")
    btn_memory.pack(side="left", padx=2)

    body = reg(tk.Frame(root), "bg"); body.pack(fill="both", expand=True, padx=8)
    left = reg(tk.Frame(body, highlightthickness=1), "panel")
    left.pack(side="left", fill="both", expand=True, padx=(0, 8))
    reg(tk.Label(left, text="📋 任务看板", font=("", 12, "bold")), "label_panel"
        ).pack(anchor="w", padx=8, pady=6)
    board = reg(tk.Listbox(left, height=20), "text")
    board.pack(fill="both", expand=True, padx=8, pady=(0, 8))

    right = reg(tk.Frame(body, highlightthickness=1), "panel")
    right.pack(side="left", fill="both", expand=True)
    reg(tk.Label(right, text="📜 运行日志 / 报告 / 历史", font=("", 12, "bold")),
        "label_panel").pack(anchor="w", padx=8, pady=6)
    log = reg(tk.Text(right, wrap="word"), "text")
    log.pack(fill="both", expand=True, padx=8, pady=(0, 8))

    def show(text):
        log.delete("1.0", "end"); log.insert("1.0", text)

    def refresh_board():
        orch = state["orch"]
        title.config(text=f"🤖 编排：{orch.name}")
        board.delete(0, "end")
        for st, tasks in orch.board().items():
            if tasks:
                board.insert("end", f"— {ICONS[st]}（{len(tasks)}）—")
                for t in tasks:
                    dep = f" 依赖{len(t['depends_on'])}个" if t["depends_on"] else ""
                    dur = f" {t.get('duration_ms', 0)}ms" if t.get("duration_ms") else ""
                    board.insert("end", f"  《{t['title']}》 {t['agent']}{dep} "
                                        f"尝试{t['attempts']}次{dur}")

    def run():
        if state["runner"] is not None:
            return
        orch = state["orch"]
        runner = Runner(OfflineExecutor(), max_workers=4, history_store=store)
        state["runner"] = runner
        btn_run.config(state="disabled"); btn_cancel.config(state="normal")
        status.config(text="运行中…（离线模拟执行器）")
        result_q = queue.Queue()
        def work():
            # 工作线程不碰 Tk：结果经队列回主线程（root.after 跨线程不稳）
            try:
                summary = runner.run(orch)
                state["logs"] = list(runner.logs)
                text = "\n".join(runner.logs)
                done = [t for t in orch.tasks if t["status"] == "done"]
                if done:
                    text += "\n\n【末任务输出】\n" + done[-1]["output"]
                result_q.put((text, f"运行结束：{summary}（{runner.duration_ms} ms）"))
            except Exception as e:
                result_q.put((f"运行失败: {e}", "运行失败"))
        def poll():
            try:
                text, msg = result_q.get_nowait()
            except queue.Empty:
                root.after(100, poll)
                return
            state["runner"] = None
            btn_run.config(state="normal"); btn_cancel.config(state="disabled")
            show(text); refresh_board(); status.config(text=msg)
        threading.Thread(target=work, daemon=True).start()
        root.after(100, poll)

    def cancel():
        if state["runner"] is not None:
            state["runner"].cancel()
            status.config(text="已请求取消：不再派发新任务（运行中线程结果丢弃）")

    def apply_template():
        try:
            state["orch"] = build_from_template(tpl_var.get(), topic_entry.get())
        except ValueError as e:
            status.config(text=f"模板应用失败: {e}")
            return
        refresh_board()
        show(state["orch"].dependency_graph() +
             "\n\n点「▶ 运行」执行（离线模拟执行器，未调用大模型）。")
        status.config(text=f"已应用模板「{tpl_var.get()}」")

    def show_history():
        records = store.list_history(limit=20)
        if not records:
            show("暂无运行历史（先运行一次编排）。")
            return
        lines = ["运行历史（最新在前）：", ""]
        for rec in records:
            lines.append(f"{rec.get('finished_at','')} {rec.get('run_id','')} "
                         f"《{rec.get('orchestration','')}》 {rec.get('summary',{})} "
                         f"耗时{rec.get('duration_ms',0)}ms")
        show("\n".join(lines))

    def toggle_theme():
        state["theme"] = "dark" if state["theme"] == "light" else "light"
        btn_theme.config(text="☀️ 浅色" if state["theme"] == "dark" else "🌙 深色")
        apply_theme()

    btn_run.config(command=run)
    btn_cancel.config(command=cancel)
    btn_theme.config(command=toggle_theme)
    btn_tpl.config(command=apply_template)
    btn_demo.config(command=lambda: (state.update(orch=example_orchestration()),
                                     refresh_board(),
                                     show(state["orch"].dependency_graph())))
    btn_graph.config(command=lambda: show(state["orch"].dependency_graph()))
    btn_report.config(command=lambda: show(render_report(
        state["orch"], logs=state["logs"],
        executor_name=OfflineExecutor.name)))
    btn_history.config(command=show_history)

    def run_fleet():
        # v1.4 舰队模式：多成员并行分派+记忆沉淀（离线模拟，同步快跑）
        from pathlib import Path as _P
        from .fleet import MemoryStore, demo_fleet
        mem = MemoryStore(_P(store.data_dir) / "memory.jsonl")
        fleet = demo_fleet(memory=mem, use_memory=True, approve_all=True)
        summary = fleet.run()
        show(fleet.report(summary))
        status.config(text=f"舰队完成：{summary['done']} 完成 / 步数 {summary['steps']}"
                           "（离线模拟，结果已沉淀进记忆）")

    def search_memory():
        from pathlib import Path as _P
        from .fleet import MemoryStore
        mem = MemoryStore(_P(store.data_dir) / "memory.jsonl")
        query = topic_entry.get().strip()
        hits = mem.search(query) if query else []
        st = mem.stats()
        lines = [f"记忆共 {st['total']} 条 {st['by_kind']}（关键词检索，非语义）", ""]
        lines += [f"[{h['score']}] 《{h['title']}》({h.get('kind','')}) "
                  f"{h.get('content','')[:160]}" for h in hits] or \
                 ["无相关记忆——先点「🚢 舰队演示」跑一轮沉淀，或换个主题词。"]
        show("\n".join(lines))
        status.config(text="记忆检索完成")
    btn_fleet.config(command=run_fleet)
    btn_memory.config(command=search_memory)

    apply_theme()
    refresh_board()
    show(state["orch"].dependency_graph() +
         "\n\n点「▶ 运行」：研究 → 并行分析收益/风险 → 汇总成文。\n"
         "当前为离线模拟执行器（未调用大模型）；真端点请用 CLI run --base-url，"
         "检查点恢复用 run --checkpoint/--resume。")
    # 供无头自检/测试读取状态（不影响界面）
    root._puppy_state = state
    return state["orch"]

def run_gui(data_dir=None):
    root = tk.Tk()
    build_app(root, data_dir)
    root.mainloop()
    return 0
