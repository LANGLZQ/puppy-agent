# 更新日志

## v1.4.0（2026-12-23 B组：舰队/记忆/渠道，叠加于 D组 v1.3.0 之上）
- 新增独立模块 agentcore/fleet.py：舰队模式——多 Agent 成员注册（角色/能力/汇报线组织架构/每成员预算与步数上限）、任务队列分派（指定成员或按能力关键词路由到最闲成员）、扇出 fan_out 同一提示派多成员、线程池并行执行汇总、全局步数/输出预算硬上限、审批门（approve_all/回调，未批 rejected）、审计轨迹与舰队报告（学 Orca 舰队并行、Paperclip 公司式编排/预算/审批）。
- 记忆沉淀 MemoryStore：运行结果/失败教训存 JSONL 经验档，关键词检索打分，注入下次任务提示（标注供参考非指令），compact 限长、坏行跳过（学 hermes-agent 自我改进、OpenClaw 文件化记忆、ECC 跨会话记忆）。
- 渠道抽象：本地 CLI 消息解析（标题|提示）、文件收件箱（丢 .json/.md/.txt 入队，processed/failed 分流防重复）、本机 webhook（只绑 127.0.0.1、token 必带且 hmac 比对、请求体限长）（学 OpenClaw 网关多渠道、ECC 安全优先）。
- CLI：fleet-demo（--approve-all/--max-steps/--budget-chars/--use-memory/--report-out）、memory search/list/add、inbox、webhook；GUI 新增「🚢 舰队演示」「🧠 记忆检索」按钮。
- 执行仍走 core 执行器接口，离线为规则模拟（诚实标注不变）；预算为输出字符口径非真计费。无广告无捆绑。

## v1.3.0（2026-12-23 D组：链式编排）
- 新增独立模块 agentcore/chains.py：顺序链（dict 上下文合并）/并行链（线程池真并行、partial 部分失败）/路由链（谓词/关键词+默认分支）真执行。
- 工具注册表：参数 schema 校验（必填/类型/枚举/范围/未知参数，bool 不冒充 int）；内置安全计算器（AST 白名单）、词数、摘要行、关键词计数。
- 提示词模板 {变量}（缺失/多余严格报错、默认值、partial）；窗口记忆（最近 N 轮/检索/导出上下文）。
- 运行追踪 trace 树（步骤/工具/路由节点、状态/耗时/尝试次数，文本树+JSON）；失败重试（退避）与降级 fallback。
- CLI：chain-demo / tools / chain-run <声明式JSON>。测试新增 12 个。离线工具为规则版非 LLM，诚实标注。

## v1.2.0
- 人工审批门：任务 requires_approval，运行到该任务先审批（--approve-all 预批准 / --interactive-approval 终端逐个确认 / Runner approval_callback）；未批准标 rejected 并隔离下游（学 LangGraph interrupt、Paperclip approval gates）。
- 运行前预演与预算：plan()/--dry-run 输出分层、最大并行、关键路径、审批点、输入 token 粗估（诚实标注非计费）；--budget-chars 累计输出字符硬上限，达限停止派发（学 Paperclip 100% hard-stop）。
- 修复派发：只派发空闲 worker 数（原先全部任务一次塞进线程池队列，预算/取消拦不住已排队任务）；rejected 下游正确标 blocked。
- 运行记录/报告带 token 粗估与审批任务清单；新状态 awaiting_approval/rejected 进看板与统计。
- 测试 32 → 37 个，全过；离线执行器仍为规则模拟（诚实标注不变）。
## v1.1.0
- 检查点恢复：每批任务落定后原子写 checkpoint JSON（`--checkpoint`），`--resume` 跳过已 done 任务只跑剩余；恢复模式记入运行记录。
- 超时与取消：单任务 `timeout` / 全局 `--task-timeout`，超时标 failed 并隔离下游、不被慢线程拖住；`Runner.cancel()` 与 GUI 取消按钮停止派发新任务，未跑标 cancelled（运行中线程无法强杀，结果丢弃，已诚实标注）。
- 输出护栏：空输出、低于 `min_chars`、缺 `expected_keywords` 视为失败并走重试。
- 任务模板：调研报告/代码评审/方案对比/内容创作，填主题生成 DAG（纯文本替换）；CLI `templates`/`template`，GUI 模板选择+主题输入。
- 运行历史与汇总报告：run_id/起止/耗时/统计写入 `history.jsonl`（坏行跳过）；Markdown 报告（统计表+依赖图+任务明细+日志，离线模拟时带诚实警告）；CLI `history`/`report`/`--report-out`，GUI 报告/历史视图。
- 依赖图校验增强：文本依赖图按层展示并行度；validate 新增空标题/未知智能体/重试与超时范围/重复依赖/状态合法性等检查。
- 安全：任务输入限长与范围校验、导入文件大小（5MB）与类型校验、只取已知字段不执行导入内容、数据目录文件名防目录穿越、端点 URL 只许 http/https 且不得内嵌账号密码。
- GUI：控制区分组（运行/取消/主题、模板、视图）、深浅主题切换、看板显示耗时；工作线程改队列回主线程（自检发现跨线程 `root.after` 不稳后修复）。
- 测试 13 → 32 个（新增 tests/test_v11.py 共 19 个），全部通过；CLI 与 GUI（Xvfb 真点按钮）自检通过。
- 无广告无会员无弹窗、纯标准库 + tkinter；只学同类思路自写，调研见 RESEARCH.md 本轮节。

## v1.0.0
- 小狗智能体首版：多智能体编排：角色预设+DAG 并行+看板状态+重试隔离（无广告）。
- 本地优先、无广告无会员无弹窗、纯标准库 + tkinter 中文界面。
- 含 CLI 子命令、demo 演示与单元测试；调研与短板见 RESEARCH.md。
