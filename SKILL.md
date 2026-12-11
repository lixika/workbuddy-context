---
name: workbuddy-context
display_name: workbuddy-context
display_name_en: WorkBuddy Context
description: 只读扫描本地 WorkBuddy 会话数据并生成单文件 HTML 上下文看板，呈现 Token/积分用量、上下文五类构成（系统提示、对话内容、工具 Schema、MCP 工具、技能注入）、请求级上下文演进时间线、工具与模型排行、活跃热力图与会话明细。当用户询问 token 用量、上下文占用率、会话统计、积分/成本、模型或工具使用分布、上下文为何膨胀、MCP 或工具 Schema 占比过高，或提到"上下文洞察""上下文看板""dsh-context 类似功能""workbuddy-context""用量报表"时使用。
description_zh: 只读分析本机 WorkBuddy 会话的 Token、积分与上下文构成，产出可离线打开的单文件 HTML 看板。
description_en: "Read-only analysis of local WorkBuddy sessions: tokens, credits, context composition, and a self-contained HTML report."
examples_zh:
  - "看看我最近一个月的 token 用量和积分"
  - "生成上下文看板，分析哪些工具最耗上下文"
  - "为什么我的上下文占用这么高？"
examples_en:
  - "Show my token usage and credits for the last 30 days"
  - "Generate a WorkBuddy context report and find the most expensive tools"
  - "Why is my context window so full?"
version: 1.0.0
author: 个人开发者
agent_created: true
---

# WorkBuddy 上下文看板

## 用途

从本机 `~/.workbuddy` 的会话数据中提取可观测指标，产出一份自包含 HTML 看板。用于回答"token 花在哪、上下文怎么涨的、哪些工具最耗上下文、哪天最活跃"这类问题。整个过程只读，不上报、不修改任何用户数据。

## 快速开始

```bash
python scripts/build_context.py --days 30 -o ./workbuddy-context.html
```

脚本会打印一段纯文本摘要（会话数、回合、工具调用、Token、积分、构成占比、Top 工具），随后用 `present_files` 把 HTML 呈现给用户。

| 参数 | 含义 |
|---|---|
| `--days N` | 回溯天数，默认 180 |
| `--all` | 扫描全部历史 |
| `-o PATH` | HTML 输出路径，默认 `./workbuddy-context.html` |
| `--json PATH` | 额外导出聚合 JSON，便于回答具体数值问题 |

耗时参考：200 个会话约 10–25 秒（原始数据可达数 GB，内部按字节过滤，不做全量 JSON 解析）。

## 工作流程

1. 确认用户意图对应的范围：默认 `--days 30` 用于近期复盘，`--all` 用于历史总览；若用户只问某个数值，直接加 `--json` 并读取该文件，不要打开 HTML。
2. 运行脚本，读取 stdout 摘要。
3. 用 `present_files` 呈现 HTML（第一个参数放 HTML，便于侧栏预览）。
4. 汇报时先给结论数字，再给 1–2 条可执行判断（例如"MCP 工具占 21%，优先裁剪 MCP 工具集"）。

## 关键口径（汇报时必须遵守）

- **Token 与积分仅统计含有 `model-usage` / `credit-usage` 记录的会话。** WorkBuddy 自 2026-12 起才稳定写入这两类记录，更早的会话只有活动指标。看板中以 `—` 表示缺失。
- **绝不估算填充。** 不要用消息字数推算 token，也不要按模型单价折算货币金额；积分为平台计费口径。
- 上下文构成来自官方 `usageByCategory` 五分类，`conversation` 一项已合并用户消息、助手回复与工具结果，无法再拆成 dsh-context 的"Tool Calls / Reasoning / Answers"。
- 占用率 = `session_usage.used / size`，与输入框旁的上下文环同源。
- 子 agent 会话（`projects/*/subagents`）不进入明细表，但其次数单列、工具调用计入总量，因此表格合计不等于 KPI 总量。

需要修改脚本或自行查询数据库时，先读 @references/data-model.md，其中记录了表结构、事件类型与三个已踩过的解析陷阱。

## 常见问题

| 现象 | 原因与处理 |
|---|---|
| KPI 中 Token / 积分为 0，表格大量 `—` | 该时间段会话未写入计量记录。改用较近的 `--days`，或直接说明"本地无计量数据" |
| 看板为空 | 会话目录不存在或范围内无会话；回退到 `--all` 确认 |
| 脚本报 `未找到 WorkBuddy 数据目录` | 当前环境不是 WorkBuddy 桌面端，退出码 2 |
| 明细表里标题是 `会话 #xxxx` | 该会话无 AI 标题也无自定义标题，属正常 |

## 扩展方向

- 把子 agent 会话并入父会话，形成 Agent 网络视图。
- 按项目/空间维度汇总用量。
- 与定时任务结合，每日重建看板并对比增量。

## 资源

- `scripts/build_context.py`：主脚本，单文件、仅标准库。
- `references/data-model.md`：数据源表结构、事件字段、解析陷阱。
