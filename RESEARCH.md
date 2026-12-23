# 调研记录（RESEARCH）

来源：公开介绍/对比文章与各项目公开文档，只学思路，代码全部自己写，未复制任何开源代码。

## 搜了谁、抽了什么
| 软件 | 抽取的思路 |
|---|---|
| Orca | 多 CLI 智能体并行舰队、隔离 worktree、fan-out 对比合并、DAG 依赖失败重试 → 并行+重试+fan-out/fan-in 形态 |
| hermes-agent | delegate_task 并行子智能体、Kanban 持久任务板、状态链 todo→ready→running→blocked→done、依赖自动解锁 → 看板状态机 |
| LangGraph | 节点边共享状态、并行 fan-out/fan-in、checkpoint、interrupt 人工审批、重试 → DAG+上游输出传递 |
| CrewAI | role/goal/backstory 角色、Task expected_output、sequential/hierarchical → 角色预设（role/goal/system prompt） |
| AutoGen | 群聊协作、终止条件 → 任务间消息（上游输出引用）思路 |

## 落地了什么（v1.0.0）
- 6 个角色预设（研究员/程序员/审查员/写手/规划者/分析师，含 system prompt）+ 自定义智能体
- 任务 DAG：环检测、未知依赖校验、拓扑排序、依赖未完成不跑、依赖失败自动 blocked
- 线程池并行执行（max_workers 可调）、失败重试（次数/退避可设 0）、失败隔离
- 看板状态 pending/ready/running/done/failed/blocked + 带时间戳运行日志
- 执行器：OpenAI 兼容本地端点（urllib，api_key 可空，超时可配）+ 离线规则模拟执行器（诚实标注）
- 编排 JSON 导入导出、内置示例编排真跑通、GUI 看板、CLI demo/validate/run

## 没做什么及理由
- 真调各家 CLI 智能体 / worktree 隔离：需要探测并驱动外部 CLI 与 git 仓库，v1 范围外，先把编排内核做扎实。
- 群聊涌现：不可控且难测，v1 用确定性 DAG 替代。
- 持久 checkpoint 恢复 / interrupt 人工审批：v1 只保存编排与结果 JSON，中断恢复留待后续。
- 离线执行器是规则模拟、不是大模型：无端点时仅用于跑通流程，已在界面与日志中诚实标注。

## 本轮调研（v1.1.0，2026-12-22 每日轮换）
来源：网络公开介绍/对比与 GitHub 公开仓库/issue 页面，只学思路，代码全部自己写，未复制任何开源代码，未引入第三方依赖。

### 搜了谁、抽了什么
| 软件 | 抽取的优点 |
|---|---|
| LangGraph（网络+GitHub） | checkpointer 每步存状态、thread_id 恢复、pending writes 让已成功节点不重跑、interrupt 人工审批、per-node timeout → 检查点快照 + resume 跳过 done |
| CrewAI（网络+GitHub） | Task expected_output 与 guardrail（失败带理由重试）、max_execution_time、checkpoint/replay 从某任务续跑、Flow 状态持久化 → 输出护栏 + 单任务超时 + 模板先声明角色/任务 |
| OpenAI Agents SDK | input/output/tool guardrails tripwire、tracing 每 run 一条 trace、sessions 跨运行存历史 → 运行记录（run_id/耗时/统计）+ 历史文件 + 报告 |
| AutoGen | 终止条件组合（TextMention/MaxMessage/Handoff）、human_input_mode 人工介入 → 明确的取消语义（停止派发、未跑标 cancelled） |
| 通用编排生产实践（网络文章） | 每调用超时+每运行预算、每步 checkpoint、trace 回答「哪步/什么输入/多久」、状态只传需要的部分 → 任务耗时记录 + 报告明细 |

### 落地了什么（v1.1.0）
- 检查点恢复：每批任务落定后原子写 checkpoint JSON（临时文件+os.replace），`run --checkpoint/--resume` 跳过已 done 只跑剩余（对应 LangGraph/CrewAI resume 不重跑已成功节点）。
- 超时与取消：单任务 `timeout` 与全局 `--task-timeout`，超时标 failed、隔离下游且不等待慢线程；`Runner.cancel()`/GUI 取消按钮停止派发，未跑标 cancelled（对应 CrewAI max_execution_time、AutoGen 终止条件）。
- 输出护栏：空输出/`min_chars`/`expected_keywords` 确定性校验，失败走重试（对应 CrewAI guardrail、OpenAI Agents output guardrail 的轻量版）。
- 任务模板：调研报告/代码评审/方案对比/内容创作，主题纯文本替换生成 DAG，CLI+GUI 入口齐全（对应 CrewAI 角色+任务先声明）。
- 运行历史与汇总报告：`history.jsonl` 记 run_id/起止/耗时/统计，Markdown 报告含统计表、依赖图、任务明细、日志（对应 OpenAI Agents tracing 的本地轻量版）。
- 依赖图与校验增强：按层文本依赖图看并行度；validate 补空标题/未知智能体/范围/重复依赖/状态检查。
- 安全：输入限长与范围校验、导入大小与类型校验且只取已知字段、数据目录防目录穿越、端点 URL 校验；不执行任何导入/模板内容。
- GUI 分组与深浅主题、取消/模板/报告/历史入口；自检修复工作线程跨线程调 Tk 的问题（改队列回主线程）。

### 没做什么及理由
- interrupt 人工审批 / 时间旅行分叉：需要可暂停的运行状态机与审批 UI，本轮先把 checkpoint/resume 做扎实，留待后续。
- 真调各家 CLI 智能体 / worktree 隔离 / 群聊涌现 / 工具调用：仍在范围外；无真实 LLM 时离线执行器只是规则模拟，报告与界面均诚实标注。
- 语义级护栏（LLM judge）、token 计量、分布式/数据库检查点：依赖真实端点与用量数据，本地单机版先用确定性规则与 JSON 快照。
- 超时/取消强杀线程：Python 线程无法安全强杀，只能丢弃结果并隔离下游，已在 README/报告中说明。

## 本轮调研（v1.2.0，2026-12-23 早轮）
来源：网络对比/榜单（Paperclip 2026 平台对比、app-lab/dianapps/reviewramble 框架对比）与 GitHub 项目（LangGraph/CrewAI/OpenAI Agents SDK/Pydantic AI/AG2/Microsoft Agent Framework），只学思路自写，未复制代码（多为 MIT/Apache，仍不取代码）。
| 软件 | 学了什么 |
|---|---|
| LangGraph | interrupt() 人工审批暂停/恢复、checkpointer → requires_approval 审批门（本轮为同步审批，非跨进程暂停） |
| Paperclip | approval gates 分开授权与验收、预算 80% 警告/100% 硬停、审计轨迹 → budget-chars 硬停 + 审批记录 |
| CrewAI | human feedback、token usage metrics、guardrail → token 粗估进 plan/报告 |
| OpenAI Agents SDK | tracing、guardrails、RunState 序列化 → 运行记录补估算/审批清单 |
| Pydantic AI / Mastra / Microsoft Agent Framework（AutoGen 后继） | typed 校验、workflow suspend/resume 审批 → validate 补 requires_approval 类型校验 |
| AG2/AutoGen | human-in-the-loop reply modes → 终端交互审批 |
落地：审批门、dry-run 预演、输出预算硬停、派发上限修复。没做：跨进程 interrupt 暂停恢复、真 token 计量/计费、工具调用、worktree 隔离、群聊涌现；离线执行器仍是规则模拟。安卓：未推进。

## 本轮调研（v1.3.0 D组，2026-12-23）
来源：browser.search 网络+GitHub 公开资料，只学思路自写，未复制代码，纯标准库。
| 软件 | 抽什么优点 → 实现了什么 |
|---|---|
| LangChain（LCEL Runnable/链、PromptTemplate、Tools、Memory） | 可组合链+模板变量+工具 schema → Sequential/Parallel/RouterChain、PromptTemplate、ToolRegistry、WindowMemory |
| LangSmith / Langfuse（tracing） | 每步输入输出/耗时/错误成树 → Tracer trace 树（文本+JSON，含尝试次数） |
| LangGraph（状态/分支/检查点） | 条件路由 → RouterChain 关键词/谓词路由+默认分支（检查点已有 v1.1） |
| CrewAI / AutoGen / OpenAI Agents SDK（工具护栏、重试、降级、handoffs） | 工具调用前校验、失败重试与 fallback → 参数校验、Step retries/backoff/fallback、并行 partial |
没做什么为什么：真 LLM 工具调用循环（function calling 协议各家不一、无端点时无法验证，留待配端点后）；向量检索 RAG（需 embedding 模型，纯标准库做不了语义检索，不假装）；LangSmith 云端观测/评估（本地优先，不上传）；流式输出（离线工具无流式意义）。

## 本轮调研（v1.4.0 B组，2026-12-23）
来源：browser.search 网络公开资料（项目介绍/架构解析/横评），只学思路、代码全部自写，
未复制任何开源代码，纯标准库。竞品与抽取优点：
| 软件 | 抽什么优点 → 实现了什么 |
|---|---|
| OpenClaw（个人 Agent 网关） | 单网关多渠道接入（聊天应用/插件渠道统一进同一 Agent）、文件化三层记忆（MEMORY.md+每日笔记）、SKILL.md 技能、本地优先 → 渠道抽象（CLI/文件收件箱/webhook 三渠道统一入队）、记忆 JSONL 文件档。没做：真接微信/Telegram 等外部渠道（需账号与协议）、常驻网关心跳 |
| ECC（agent harness） | 跨会话记忆压缩保存、instincts 置信度、安全扫描 AgentShield、plan→test→implement→review→verify→remember 循环 → 记忆沉淀+compact 限长、webhook token 安全门。没做：102 条安全规则全集、hooks 体系 |
| hermes-agent（自我改进） | 做完复杂任务把做法沉淀为技能/记忆、下次检索复用、记忆刻意小而精、会话全文检索 → 运行结果/失败自动沉淀、检索注入下次任务。没做：自动生成 SKILL.md 技能文件（与 puppy-skills 联动留待后续）、向量检索 |
| Orca（Agent 舰队） | 多 CLI Agent 并行舰队、同一提示扇出多 Agent 对比合并、任务状态机、决策门 → 舰队注册/队列分派/并行汇总、fan_out 扇出。没做：真调各家 CLI、git worktree 隔离（仍为既有短板） |
| Paperclip（公司式编排） | 组织架构汇报线、每 Agent 预算 80% 警告/100% 硬停、审批门、审计轨迹、原子任务领取 → 汇报线组织架构、每成员+全局预算/步数硬停、审批门、审计日志。没做：月度真金预算计费、心跳调度、多公司隔离 |
落地：agentcore/fleet.py（Fleet/MemoryStore/FileInboxChannel/WebhookChannel）+ CLI/GUI 入口。
诚实短板：离线执行仍是规则模拟；记忆检索是关键词打分非语义；预算是输出字符非真 token 计费；
webhook 为本机单机版无 TLS/多用户；舰队任务无依赖 DAG（依赖编排仍用 core Runner）。
