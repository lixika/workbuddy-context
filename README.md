<div align="center">

# workbuddy-context

**WorkBuddy 上下文看板技能** —— 只读分析本机会话的 Token、积分与上下文构成，生成可离线打开的单文件 HTML 报告。

![workbuddy-context](assets/workbuddy-context-avatar.svg)

</div>

## 它解决什么

WorkBuddy 的上下文消耗与成本默认是"黑盒"。这个技能把本机会话数据转化成可观测指标，回答四个问题：

- Token 花在哪里？哪些工具、哪些会话最耗上下文？
- 上下文是怎么涨起来的？每次请求前的构成如何演进？
- MCP 工具与工具 Schema 占了多大比例？
- 哪天最活跃，累计用了多少积分？

整个过程**纯只读**：以 `mode=ro` 打开 sqlite，按字节扫描会话 jsonl，不联网上报、不修改任何用户数据。

## 看板内容

| 区块 | 说明 |
|---|---|
| KPI 十项 | 会话数、主/子 agent、回合、工具调用、输入输出 Token、缓存命中、积分、上下文占用、活跃天数 |
| 近 7 日 Token 图 | 输入/输出堆叠柱，柱下标注当日积分 |
| 模型与工具排行 | 按请求数与调用次数排序 |
| 活跃热力图 | 近 8 周，颜色深浅表示活动量 |
| 上下文构成 | 系统提示 / 对话内容 / 工具 Schema / MCP 工具 / 技能注入 五类占比 |
| 会话明细 | 点击任意行展开：上下文演进时间线 + 请求级 Token 双图 + 工具/模型明细 |

## 快速开始

作为 WorkBuddy 技能安装后，直接说"看看我的上下文用量""生成上下文看板"即可触发。

也可独立运行脚本（仅 Python 标准库，无第三方依赖）：

```bash
python scripts/build_context.py --days 30 -o ./workbuddy-context.html
```

| 参数 | 含义 |
|---|---|
| `--days N` | 回溯天数，默认 180 |
| `--all` | 扫描全部历史 |
| `-o PATH` | HTML 输出路径，默认 `./workbuddy-context.html` |
| `--json PATH` | 额外导出聚合 JSON，便于问答式查询 |

脚本会打印纯文本摘要，随后打开生成的单文件 HTML（内联全部数据与样式，无 CDN，可离线查看）。

## 数据口径与限制

这点很重要，请在使用前了解：

- **Token 与积分仅统计含有 `model-usage` / `credit-usage` 记录的会话。** WorkBuddy 自 2026-12 起才稳定写入这两类记录，更早的会话只有活动指标，看板中以 `—` 表示缺失，**绝不估算填充**。
- 上下文构成来自官方 `usageByCategory` 五分类；其中 `conversation` 已合并用户消息、助手回复与工具结果，无法再细拆。
- 占用率 = `session_usage.used / size`，即输入框旁上下文环的同一数据源。
- 积分为平台计费口径，不折算货币金额。
- 子 agent 会话不进入明细表，但计入 KPI 工具调用总量，因此表格合计与 KPI 可能不等。

## 目录结构

```
workbuddy-context/
├── SKILL.md                        技能定义（含市场元数据）
├── scripts/build_context.py        主脚本，单文件、仅标准库
├── references/data-model.md        数据源表结构、事件字段、解析陷阱
└── assets/
    └── workbuddy-context-avatar.svg  矢量头像
```

## 为什么做这个

灵感来自 [dsh-context](https://github.com/bowenliang123/dsh-context)（DeepSeek Harness 的上下文洞察插件）。那个项目依赖 Harness 专有的插件内核与 UI 插槽，无法在 WorkBuddy 中运行；本技能是面向 WorkBuddy 数据模型的轻量实现，覆盖核心分析能力，但不追求请求级内容展开。

## 许可证

MIT © 2026 lixika
