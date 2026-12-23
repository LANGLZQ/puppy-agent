# 🐶 小狗智能体 (puppy-agent) v1.4.0

本地多智能体编排：角色预设、任务依赖 DAG、线程池并行执行、失败重试与隔离、看板状态与运行日志。无广告、无会员、无弹窗，纯标准库 + tkinter。

## 功能
- 角色预设：研究员/程序员/审查员/写手/规划者/分析师（含 system prompt），可自定义智能体
- 任务 DAG：环检测、拓扑排序、依赖未完成不跑、文本依赖图（按层看并行度）
- 线程池并行（max_workers 可调），失败重试（次数/退避），失败隔离（依赖者标记 blocked，无关任务照常跑）
- 状态看板：pending/ready/running/done/failed/blocked/cancelled + 运行日志
- **检查点恢复（v1.1）**：每批任务落定后原子写 checkpoint JSON；`--resume` 跳过已 done 任务只跑剩下的
- **超时与取消（v1.1）**：单任务 timeout / 全局 `--task-timeout`，超时标 failed 并隔离下游；GUI 取消按钮 / `Runner.cancel()` 停止派发新任务（运行中线程无法强杀，结果丢弃）
- **输出护栏（v1.1）**：空输出、低于 `min_chars`、缺 `expected_keywords` 视为失败并走重试
- **任务模板（v1.1）**：调研报告/代码评审/方案对比/内容创作，填主题一键生成 DAG（纯文本替换，不执行模板内容）
- **运行历史与汇总报告（v1.1）**：每次运行记 run_id/起止/耗时/统计到 `history.jsonl`；Markdown 报告含统计表、依赖图、任务明细与日志
- **输入校验与防穿越（v1.1）**：标题/提示限长、重试与超时范围、未知智能体、重复依赖、导入文件大小与类型校验、数据目录文件名防 `../` 穿越、端点 URL 只许 http/https 且不得内嵌账号密码
- **人工审批门（v1.2）**：任务 `requires_approval` 须 `--approve-all`/`--interactive-approval`/回调批准才跑，未批准标 `rejected` 隔离下游
- **预演与预算（v1.2）**：`--dry-run` 看分层/并行度/审批点/token 粗估（非计费）；`--budget-chars` 累计输出硬上限达限停派发
- 执行器二选一：
  - OpenAI 兼容本地端点（urllib POST /v1/chat/completions，可配 base_url/model/api_key/超时）
  - 离线规则执行器（**诚实标注：模拟**，按角色模板生成结构化结果并引用上游输出，无端点也能跑通编排）
- 编排 JSON 导入导出；内置示例（研究→并行分析→汇总）真跑通
- GUI：控制区分组（运行/取消/深浅主题、模板/主题、依赖图/报告/历史视图）+ 看板 + 日志

## 用法
```bash
python puppy_agent.py           # 开 GUI（看板+模板+取消+报告/历史+深浅主题）
python puppy_agent.py demo      # 跑内置示例（离线模拟）
python puppy_agent.py demo --report-out report.md
python puppy_agent.py presets   # 看角色预设
python puppy_agent.py templates # 列任务模板
python puppy_agent.py template 调研报告 "本地大模型选型" --run --report-out report.md
python puppy_agent.py template 方案对比 "选数据库" --out orch.json
python puppy_agent.py export-example orch.json
python puppy_agent.py validate orch.json          # 校验 + 打印依赖图
python puppy_agent.py run orch.json --workers 4 --checkpoint ckpt.json --report-out report.md
python puppy_agent.py run ckpt.json --resume      # 从检查点恢复，跳过已完成
python puppy_agent.py run orch.json --task-timeout 120
python puppy_agent.py run orch.json --base-url http://127.0.0.1:11434 --model qwen2.5  # 真端点
python puppy_agent.py run orch.json --dry-run     # 预演不执行
python puppy_agent.py run orch.json --interactive-approval --budget-chars 50000
python puppy_agent.py history --limit 10          # 运行历史
python puppy_agent.py report ckpt.json --out report.md
```

## 测试
```bash
python -m unittest discover -s tests -v   # 66 个测试（含 v1.3 链式 12 + v1.4 舰队/记忆/渠道 17）
```

## 诚实短板（v1.2）
- 无真实 LLM 时离线执行器只是规则模拟，输出是模板文本，不能当真实智能体结论；真能力取决于你配置的 OpenAI 兼容端点。
- 不真调各家 CLI 智能体、无 worktree 隔离、无群聊涌现、人工审批为同步门（非跨进程 interrupt 暂停恢复）；无工具调用/函数调用；token 只有粗估、无真计量计费。
- 超时/取消无法强杀已在跑的后台线程，只能丢弃其结果；若端点请求本身挂住，线程会留到请求超时为止。
- 检查点是整份编排 JSON 快照（非数据库增量日志），任务很多时写入成本随编排大小增长；恢复只跳过 done，不做时间旅行/分叉。
- 输出护栏是确定性规则（关键词/长度），不是语义质量判断。详见 RESEARCH.md。

## 链式编排（v1.3）
`python puppy_agent.py chain-demo`（模板→并行→路由→trace 树）、`tools`（工具注册表与参数 schema）、
`chain-run spec.json`（声明式链：input/template/steps[{tool,args,retries,fallback}]，args 可用 `{变量}` 引上下文）。
顺序/并行/路由链、重试降级、窗口记忆见 `agentcore/chains.py`。诚实标注：离线内置工具是确定性规则，不是大模型。

## 舰队 / 记忆 / 渠道（v1.4，B组）
```bash
python puppy_agent.py fleet-demo --approve-all --use-memory   # 舰队演示：注册→分派→并行→汇总，经验沉淀
python puppy_agent.py fleet-demo --max-steps 2 --budget-chars 500  # 步数/预算上限演示
python puppy_agent.py memory search 白板        # 检索历史经验（关键词打分）
python puppy_agent.py memory add "经验标题" --content "内容"
python puppy_agent.py inbox ./inbox --approve-all   # 文件收件箱：丢 .json/.md/.txt 任务文件入舰队
python puppy_agent.py webhook --token 至少8位token --port 18790  # 本机 webhook 收任务（Ctrl-C 后运行队列）
```
舰队成员带能力标签与汇报线（组织架构）、每成员预算/步数上限；无指定成员时按能力关键词
路由到最闲成员；`fan_out` 可把同一提示扇出给多成员对比。记忆存数据目录 `memory.jsonl`，
`--use-memory` 时检索注入并把本轮结果/失败沉淀。webhook 只绑 127.0.0.1 且必须带
`X-Puppy-Token` 头。GUI 有「🚢 舰队演示」「🧠 记忆检索」按钮。离线执行仍为规则模拟。
