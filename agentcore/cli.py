"""小狗智能体命令行。无参数开 GUI；--cli 或子命令走 CLI。"""
import argparse, sys
from pathlib import Path
from .core import (PRESET_AGENTS, AgentStore, OfflineExecutor, OpenAIExecutor,
                   Runner, build_from_template, example_orchestration,
                   export_orchestration, import_orchestration, list_templates,
                   load_checkpoint, render_report)

def build_parser():
    p = argparse.ArgumentParser(prog="puppy-agent", description="小狗智能体（本地编排，无广告）")
    p.add_argument("--data-dir", help="数据目录（默认 ~/.puppy-agent）")
    p.add_argument("--cli", action="store_true", help="强制命令行模式")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("presets", help="列角色预设")
    d = sub.add_parser("demo", help="跑内置示例编排（离线模拟执行器）")
    d.add_argument("--report-out", help="把 Markdown 运行报告写到该文件")
    ex = sub.add_parser("export-example", help="导出示例编排 JSON"); ex.add_argument("path")
    v = sub.add_parser("validate", help="校验编排 JSON 并打印依赖图"); v.add_argument("path")
    sub.add_parser("templates", help="列任务模板")
    tp = sub.add_parser("template", help="按模板+主题生成编排，可导出/直接运行")
    tp.add_argument("name"); tp.add_argument("topic")
    tp.add_argument("--out", help="导出编排 JSON 到该文件")
    tp.add_argument("--run", action="store_true", help="生成后立即运行（离线模拟）")
    tp.add_argument("--report-out", help="运行后把报告写到该文件")
    h = sub.add_parser("history", help="看运行历史（最新在前）")
    h.add_argument("--limit", type=int, default=20)
    rp = sub.add_parser("report", help="为编排/检查点 JSON 生成 Markdown 报告")
    rp.add_argument("path"); rp.add_argument("--out", help="写到文件（默认打印）")
    r = sub.add_parser("run", help="运行编排 JSON"); r.add_argument("path")
    r.add_argument("--workers", type=int, default=4)
    r.add_argument("--base-url", help="OpenAI 兼容端点，如 http://127.0.0.1:11434；不填用离线模拟")
    r.add_argument("--model", default="qwen2.5"); r.add_argument("--api-key", default="")
    r.add_argument("--timeout", type=int, default=60, help="端点请求超时（秒）")
    r.add_argument("--task-timeout", type=float, default=0, help="单任务超时秒数（0=不限，任务自带 timeout 优先）")
    r.add_argument("--checkpoint", help="检查点文件路径（每批任务落定后原子写入）")
    r.add_argument("--resume", action="store_true", help="恢复运行：跳过已 done 的任务（配合检查点文件作输入）")
    r.add_argument("--report-out", help="把 Markdown 运行报告写到该文件")
    r.add_argument("--approve-all", action="store_true", help="预批准所有 requires_approval 任务")
    r.add_argument("--interactive-approval", action="store_true", help="需审批任务逐个在终端确认")
    r.add_argument("--budget-chars", type=int, default=0, help="累计输出字符预算硬上限（0=不限）")
    r.add_argument("--dry-run", action="store_true", help="只预演计划（分层/审批点/token粗估），不执行")
    sub.add_parser("chain-demo", help="链式编排演示：模板+并行+路由+trace树（v1.3）")
    sub.add_parser("tools", help="列工具注册表与参数 schema（v1.3）")
    cr = sub.add_parser("chain-run", help="跑声明式链 JSON（steps/tool/args/retries/fallback）")
    cr.add_argument("path")
    fd = sub.add_parser("fleet-demo", help="舰队演示：多成员注册+队列分派+并行汇总（v1.4，离线模拟）")
    fd.add_argument("--approve-all", action="store_true", help="预批准需审批任务")
    fd.add_argument("--max-steps", type=int, default=0, help="全局步数上限（0=不限）")
    fd.add_argument("--budget-chars", type=int, default=0, help="全局输出预算字数上限（0=不限）")
    fd.add_argument("--use-memory", action="store_true", help="检索历史经验注入任务，并把本轮结果沉淀进记忆")
    fd.add_argument("--report-out", help="舰队报告写到该文件")
    mm = sub.add_parser("memory", help="记忆沉淀：search 检索 / list 列出 / add 手记一条（v1.4）")
    mm.add_argument("action", choices=["search", "list", "add"])
    mm.add_argument("text", nargs="?", default="", help="search 关键词 / add 标题")
    mm.add_argument("--content", default="", help="add 的内容")
    ib = sub.add_parser("inbox", help="文件收件箱渠道：扫目录任务文件并入舰队运行（v1.4）")
    ib.add_argument("dir", help="收件箱目录（.json/.md/.txt 任务文件）")
    ib.add_argument("--approve-all", action="store_true")
    wh = sub.add_parser("webhook", help="本机 webhook 渠道：127.0.0.1 带 token 收任务入舰队（v1.4，Ctrl-C 停）")
    wh.add_argument("--token", required=True, help="至少 8 位，请求头 X-Puppy-Token")
    wh.add_argument("--port", type=int, default=18790)
    return p

def _print_board(orch):
    icons = {"pending": "⏳", "ready": "◐", "running": "▶", "done": "✅",
             "failed": "❌", "blocked": "⛔", "cancelled": "⏹",
             "awaiting_approval": "🙋", "rejected": "🚫"}
    for status, tasks in orch.board().items():
        if tasks:
            print(f"{icons.get(status, '')} {status}: " + "、".join(
                f"《{t['title']}》({t['agent']})" for t in tasks))

def _run_and_show(orch, runner, store, resume=False, report_out=None):
    summary = runner.run(orch, resume=resume)
    print("\n".join(runner.logs))
    _print_board(orch)
    print("统计:", summary, "| 运行 ID:", runner.run_id)
    store.save_orchestration(orch)
    if report_out:
        Path(report_out).parent.mkdir(parents=True, exist_ok=True)
        Path(report_out).write_text(
            render_report(orch, logs=runner.logs, record=runner.last_record),
            encoding="utf-8")
        print("报告已写入", report_out)
    return summary

def main(argv=None):
    args = build_parser().parse_args(argv)
    if not args.cmd and not args.cli:
        from .gui import run_gui
        return run_gui(args.data_dir)
    try:
        store = AgentStore(args.data_dir)
        if args.cmd == "presets":
            for name, a in PRESET_AGENTS.items():
                print(f"{name}：{a['goal']}\n  system: {a['system_prompt']}")
        elif args.cmd == "demo":
            orch = example_orchestration()
            runner = Runner(OfflineExecutor(), max_workers=4, history_store=store)
            print("编排:", orch.name, "| 执行器:", runner.executor.name)
            print(orch.dependency_graph())
            _run_and_show(orch, runner, store, report_out=args.report_out)
            print("\n汇总任务输出:\n", orch.tasks[-1]["output"])
            print("演示完成 ✅")
        elif args.cmd == "export-example":
            print("已导出", export_orchestration(example_orchestration(), args.path))
        elif args.cmd == "validate":
            orch = import_orchestration(args.path)
            problems = orch.validate()
            if problems:
                print("校验失败:\n" + "\n".join(problems))
                return 1
            print("校验通过 ✅")
            print(orch.dependency_graph())
        elif args.cmd == "templates":
            for name, desc in list_templates().items():
                print(f"{name}：{desc}")
        elif args.cmd == "template":
            orch = build_from_template(args.name, args.topic)
            print(orch.dependency_graph())
            if args.out:
                print("已导出", export_orchestration(orch, args.out))
            if args.run:
                runner = Runner(OfflineExecutor(), max_workers=4, history_store=store)
                _run_and_show(orch, runner, store, report_out=args.report_out)
            elif not args.out:
                print("（加 --out 导出 JSON，或 --run 直接运行）")
        elif args.cmd == "history":
            records = store.list_history(limit=args.limit)
            if not records:
                print("暂无运行历史（先 demo / template --run / run 一次）")
            for rec in records:
                print(f"{rec.get('finished_at','')} {rec.get('run_id','')} "
                      f"《{rec.get('orchestration','')}》 {rec.get('summary',{})} "
                      f"耗时{rec.get('duration_ms',0)}ms 执行器:{rec.get('executor','')}")
        elif args.cmd == "report":
            orch = load_checkpoint(args.path)
            text = render_report(orch)
            if args.out:
                Path(args.out).parent.mkdir(parents=True, exist_ok=True)
                Path(args.out).write_text(text, encoding="utf-8")
                print("报告已写入", args.out)
            else:
                print(text)
        elif args.cmd == "run":
            orch = import_orchestration(args.path)
            if args.dry_run:
                plan = orch.plan()
                print(orch.dependency_graph())
                print(f"预演：任务 {plan['tasks']} · 最大并行 {plan['max_parallel']} · "
                      f"关键路径 {plan['critical_path']} 层 · 需审批 {plan['approval_tasks'] or '无'} · "
                      f"输入 token 粗估 {plan['estimated_input_tokens']}（{plan['note']}）")
                return 0
            def _ask(task):
                return input(f"🙋 审批《{task['title']}》（{task['agent']}）执行？[y/N] ").strip().lower() == "y"
            executor = (OpenAIExecutor(args.base_url, args.model, args.api_key, args.timeout)
                        if args.base_url else OfflineExecutor())
            runner = Runner(executor, max_workers=args.workers,
                            checkpoint_path=args.checkpoint,
                            task_timeout=args.task_timeout, history_store=store,
                            approve_all=args.approve_all, budget_chars=args.budget_chars,
                            approval_callback=_ask if args.interactive_approval else None)
            _run_and_show(orch, runner, store, resume=args.resume,
                          report_out=args.report_out)
        elif args.cmd == "chain-demo":
            from .chains import demo
            import json as _json
            result, trace = demo()
            print(_json.dumps(result, ensure_ascii=False, indent=2)); print(trace)
        elif args.cmd == "tools":
            from .chains import builtin_registry
            import json as _json
            print(_json.dumps(builtin_registry().describe(), ensure_ascii=False, indent=2))
        elif args.cmd == "chain-run":
            from .chains import run_spec
            import json as _json
            spec = _json.loads(Path(args.path).read_text(encoding="utf-8"))
            out, tracer = run_spec(spec)
            print(_json.dumps(out, ensure_ascii=False, indent=2)); print(tracer.render())
        elif args.cmd == "fleet-demo":
            from .fleet import MemoryStore, demo_fleet
            mem = MemoryStore(Path(store.data_dir) / "memory.jsonl")
            fleet = demo_fleet(memory=mem if args.use_memory else None,
                               use_memory=args.use_memory,
                               approve_all=args.approve_all,
                               max_steps=args.max_steps,
                               budget_chars=args.budget_chars)
            summary = fleet.run()
            print(fleet.report(summary))
            if args.report_out:
                Path(args.report_out).parent.mkdir(parents=True, exist_ok=True)
                Path(args.report_out).write_text(fleet.report(summary), encoding="utf-8")
                print("舰队报告已写入", args.report_out)
        elif args.cmd == "memory":
            from .fleet import MemoryStore
            mem = MemoryStore(Path(store.data_dir) / "memory.jsonl")
            if args.action == "add":
                e = mem.record(args.text, args.content or args.text, kind="note", source="cli")
                print("已记入记忆:", e["title"])
            elif args.action == "search":
                hits = mem.search(args.text)
                print("\n".join(f"[{h['score']}] 《{h['title']}》({h.get('kind','')}) {h.get('content','')[:120]}" for h in hits)
                      or "无相关记忆（先 fleet-demo --use-memory 跑一轮沉淀）")
            else:
                st = mem.stats()
                print(f"记忆共 {st['total']} 条 {st['by_kind']}，文件 {st['path']}")
                for e in mem.all(limit=20):
                    print(f"{e.get('ts','')} [{e.get('kind','')}] 《{e.get('title','')}》")
        elif args.cmd == "inbox":
            from .fleet import FileInboxChannel, Fleet
            fleet = Fleet("收件箱舰队", approve_all=args.approve_all)
            fleet.register_presets()
            count, errors = FileInboxChannel(args.dir).drain_into(fleet)
            print(f"收件箱入队 {count} 个任务，错误 {len(errors)} 个: {errors or ''}")
            if count:
                print(fleet.report(fleet.run()))
        elif args.cmd == "webhook":
            from .fleet import Fleet, WebhookChannel
            fleet = Fleet("webhook舰队"); fleet.register_presets()
            def _on_msg(msg):
                fleet.enqueue(msg["title"], msg["prompt"],
                              assignee=msg["assignee"] if msg["assignee"] in fleet.members else "",
                              requires_approval=msg["requires_approval"], channel="webhook")
                return msg["title"]
            chan = WebhookChannel(args.token, _on_msg, port=args.port)
            port = chan.start()
            print(f"webhook 渠道已启动 http://127.0.0.1:{port}/task（POST 带 X-Puppy-Token 头；Ctrl-C 停止并运行队列）")
            try:
                import time as _time
                while True:
                    _time.sleep(3600)
            except KeyboardInterrupt:
                chan.stop()
                print(f"\n收到 {len(fleet.queue)} 个任务，开始运行…")
                if fleet.queue:
                    print(fleet.report(fleet.run()))
        else:
            build_parser().print_help()
    except (KeyError, ValueError, OSError) as e:
        print(f"错误: {e}", file=sys.stderr); return 1
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
