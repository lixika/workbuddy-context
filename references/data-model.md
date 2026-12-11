# WorkBuddy 本地数据模型（参考）

> 由实测得出（WorkBuddy 5.12.3，2026-12）。版本升级后若字段变动，以此文件为起点重新核对。

## 1. 数据位置

```
~/.workbuddy/
├── workbuddy.db                         sqlite，会话元数据与用量快照
├── projects/<cwd-slug>/<session-id>.jsonl  会话事件流（每会话一个文件）
├── projects/<cwd-slug>/<session-id>.file-rollback.ndjson  文件回滚记录（看板不读）
├── usage-log.json                       技能/工具的使用日期
├── sessions/                            运行时会话锁/状态（非历史数据）
└── traces/<pid>/trace_*.jsonl           span 级追踪（可选数据源，含工具耗时）
```

`cwd-slug` 是把绝对路径转义而来，例如 `C:\Users\pc\WorkBuddy\2026-12-11-10-49-41` →
`C-Users-pc-WorkBuddy-2026-12-11-10-49-41`。其中有 `subagents/` 目录，存放子 agent 转录。

## 2. sqlite 表（只读连接：`sqlite3.connect("file:...workbuddy.db?mode=ro", uri=True)`）

### sessions
关键列：`id, title, custom_title, cwd, status, created_at, updated_at, last_activity_at,
deleted_at, is_playground, mode, model, context_window, space_id, group_id`。
时间戳为毫秒。`deleted_at` 非空应过滤。

### session_usage
`session_id (PK), used, size, updated_at, credit_json`

- `used / size` = 当前上下文占用，与聊天输入框旁的上下文环同源。
- `credit_json` = `{"<request-id>": credit, ...}`，按请求累计的积分。

### session_model_switch_events
`id, session_id, created_at, anchor_request_id, from_model_id/name, to_model_id/name`。

其它表（`automations`、`spaces`、`local_skills` 等）与本看板无关。

## 3. 会话事件流（jsonl）

**关键：文件是紧凑 JSON（分隔符 `,` 与 `:`，无空格）**，例如
`{"id":"...","timestamp":1796957387884,"type":"function_call",...}`。
按带空格的键名匹配会全部失配。

| type | 用途 | 关键字段 |
|---|---|---|
| `context-usage` | 上下文快照（看板核心） | `contextTokens`、`usageByCategory{systemPrompt,conversation,tools,mcp,skills,version}` |
| `model-usage` | 单请求 token 与成本 | `providerData.rawUsage{prompt_tokens,completion_tokens,prompt_cache_hit_tokens,prompt_cache_miss_tokens,completion_tokens_details.reasoning_tokens,credit}`、`providerData.requestModelName` |
| `credit-usage` | 平台计费积分 | `providerData.credit`、`providerData.conversationRequestId` |
| `function_call` | 工具调用 | `name`、`callId`、`arguments`（JSON 字符串）、`providerData.stepSeq / conversationRequestId / requestModelName` |
| `function_call_result` | 工具结果 | `name`、`callId`、`status`（`completed` 之外视为失败）、`output.text` |
| `reasoning` | 模型推理 | `rawContent[].text`、`providerData.stepSeq / messageId / requestModelName` |
| `message` | 消息 | `role`（`user` / `assistant`）、`content[]`（`input_text` / `image` / `file` 等） |
| `ai-title` | AI 生成的会话标题 | `aiTitle` |
| `file-history-snapshot` | 文件快照 | `snapshot.trackedFileBackups` |
| `acp-terminal-state` | 回合终止状态 | `stopReason`、`turnFileChanges[]` |

## 4. 三个已踩过的解析陷阱

1. **不要用全文子串判断记录类型。** `reasoning` 或 `message` 的正文里可能包含
   `"function_call"` 字样，导致误匹配并产生名为 `?` 的工具。正确做法是只取行首
   `raw[:160]`，用 `"type"\s*:\s*"([a-z][a-z_-]*)"` 抽出类型后再派发。

2. **`stepSeq` 不是会话级单调序列。** 实测某会话 `max(stepSeq)=4055`，而
   `distinct(conversationRequestId, stepSeq)` 达 16889 —— 即每个输出条目各有一份序号，
   不同记录类型（`reasoning` 与 `function_call`）的序号也不互通。不能用它当"模型调用次数"。

3. **`messageId` 不能作为步数去重键。** 同一步的 `reasoning` 与 `function_call` 持有不同
   `messageId`，按其去重会把记录条数当作步数。

可靠指标：`conversationRequestId` 去重得"回合数"；`function_call` 计数得工具调用数；
`context-usage` 序列得上下文演进；`model-usage` 得 token 与缓存命中。

## 5. 覆盖度事实

按会话文件修改时间分月统计（本机样本）：

| 月份 | 会话数 | 含计量记录 |
|---|---|---|
| 2026-10 | 35 | 1 |
| 2026-11 | 136 | 3 |
| 2026-12 | 35 | 26 |

结论：`context-usage` / `model-usage` / `credit-usage` 从 2026-12 起才稳定写入。
更早会话只能提供活动指标（回合、工具调用、消息、标题、耗时）。

## 6. 体积与性能

- 本机 `projects/` 约 3.9 GB / 214 个 jsonl；单行可达数百 KB（含完整消息体）。
- 策略：按字节子串预筛 → 仅对小记录做 `json.loads` → 其余用编译好的正则抽取。
- 结果：200 会话 10–25 秒。若进一步优化，可按文件 mtime 缓存解析结果。
