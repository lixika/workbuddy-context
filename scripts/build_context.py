#!/usr/bin/env python3
"""
WorkBuddy 上下文看板（workbuddy-context 技能主脚本）。

只读扫描本地 WorkBuddy 会话数据，生成单文件 HTML 看板：无第三方依赖、无 CDN、可离线打开。

数据源（全部只读）
  ~/.workbuddy/workbuddy.db            会话元数据、上下文占用、模型切换（sqlite，mode=ro）
  ~/.workbuddy/projects/**/<sid>.jsonl  会话事件流（context-usage / model-usage /
                                        credit-usage / function_call / message / reasoning）
  ~/.workbuddy/usage-log.json          技能使用日期

用法
  python build_context.py                     # 近 180 天，输出 ./workbuddy-context.html
  python build_context.py --days 30
  python build_context.py --all               # 全量历史
  python build_context.py -o <path>.html
  python build_context.py --json <path>.json  # 同时导出聚合数据，便于问答式查询

注意：Token 与积分仅覆盖写入了 model-usage / credit-usage 的会话，绝不估算填充。
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

HOME = Path.home() / ".workbuddy"
DB_PATH = HOME / "workbuddy.db"
PROJECTS = HOME / "projects"
USAGE_LOG = HOME / "usage-log.json"

# 上下文构成分类（WorkBuddy 官方 usageByCategory 口径）
CATS = [
    ("systemPrompt", "系统提示", "#6b7a8f"),
    ("conversation", "对话内容", "#4a7cc7"),
    ("tools", "工具 Schema", "#b8863b"),
    ("mcp", "MCP 工具", "#7a5aa8"),
    ("skills", "技能注入", "#3f8f74"),
]
CAT_KEYS = [c[0] for c in CATS]

RE_TS = re.compile(rb'"timestamp"\s*:\s*(\d+)')
RE_REQ = re.compile(rb'"conversationRequestId"\s*:\s*"([0-9a-fA-F]+)"')
RE_NAME = re.compile(rb'"name"\s*:\s*"([^"]+)"')
RE_MODEL = re.compile(rb'"requestModelName"\s*:\s*"([^"]+)"')
RE_STATUS = re.compile(rb'"status"\s*:\s*"([a-z_]+)"')
RE_TYPE = re.compile(rb'"type"\s*:\s*"([a-z][a-z_-]*)"')
RE_STEP = re.compile(rb'"stepSeq"\s*:\s*(\d+)')
RE_MSGID = re.compile(rb'"messageId"\s*:\s*"([0-9a-fA-F]+)"')


# --------------------------------------------------------------------------- db
def load_db() -> tuple[dict, dict, dict]:
    """返回 sessions / usage / model_switch 三张字典。失败时全部降级为空。"""
    sessions: dict[str, dict] = {}
    usage: dict[str, dict] = {}
    switches: dict[str, int] = {}
    switch_detail: dict[str, list] = {}
    if not DB_PATH.exists():
        return sessions, usage, {"count": switches, "detail": switch_detail}

    uri = f"file:{DB_PATH.as_posix()}?mode=ro"
    try:
        con = sqlite3.connect(uri, uri=True, timeout=2)
        con.row_factory = sqlite3.Row
        for r in con.execute(
            "select id,title,custom_title,cwd,created_at,updated_at,last_activity_at,"
            "model,deleted_at,is_playground,context_window,mode,space_id from sessions"
        ):
            if r["deleted_at"]:
                continue
            sessions[r["id"]] = {
                "title": r["custom_title"] or r["title"] or "",
                "cwd": r["cwd"] or "",
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
                "last_activity_at": r["last_activity_at"],
                "model": r["model"] or "",
                "context_window": r["context_window"],
                "playground": bool(r["is_playground"]),
            }
        for r in con.execute("select session_id,used,size,updated_at,credit_json from session_usage"):
            credits = {}
            try:
                credits = json.loads(r["credit_json"] or "{}")
            except Exception:
                pass
            usage[r["session_id"]] = {
                "used": r["used"],
                "size": r["size"],
                "updated_at": r["updated_at"],
                "credit_sum": round(sum(v for v in credits.values() if isinstance(v, (int, float))), 2),
                "credit_n": len(credits),
            }
        for r in con.execute(
            "select session_id,created_at,from_model_name,to_model_name "
            "from session_model_switch_events order by created_at"
        ):
            sid = r["session_id"]
            switches[sid] = switches.get(sid, 0) + 1
            switch_detail.setdefault(sid, []).append(
                {"ts": r["created_at"], "from": r["from_model_name"], "to": r["to_model_name"]}
            )
        con.close()
    except Exception as e:  # 数据库被占用或结构变化时不影响主流程
        print(f"[warn] 读取 workbuddy.db 失败：{e}", file=sys.stderr)

    return sessions, usage, {"count": switches, "detail": switch_detail}


# ------------------------------------------------------------------------ scan
def scan_file(path: Path) -> dict | None:
    """按记录头部的 type 字段派发，避免正文中出现同名字样导致误匹配。"""
    rec = {
        "id": path.stem,
        "first": None,
        "last": None,
        "user_msgs": 0,
        "turns": set(),
        "step": 0,
        "step_models": {},
        "tools": collections.Counter(),
        "errors": collections.Counter(),
        "models": collections.Counter(),
        "ctx": [],
        "usage": [],
        "credit": 0.0,
        "credit_n": 0,
        "title": "",
        "bytes": 0,
    }
    try:
        with open(path, "rb") as f:
            for raw in f:
                if not raw:
                    continue
                rec["bytes"] += len(raw)
                mt = RE_TYPE.search(raw[:160])
                if not mt:
                    continue
                t = mt.group(1)

                mn = RE_TS.search(raw)
                if mn:
                    ts = int(mn.group(1))
                    rec["first"] = ts if rec["first"] is None else min(rec["first"], ts)
                    rec["last"] = ts if rec["last"] is None else max(rec["last"], ts)

                if t == b"function_call":
                    nm = RE_NAME.search(raw)
                    tool = nm.group(1).decode("utf-8", "replace") if nm else "?"
                    rec["tools"][tool] += 1
                    ms = RE_STEP.search(raw[:600])
                    if ms:
                        rec["step"] = max(rec["step"], int(ms.group(1)))
                    mm = RE_MODEL.search(raw[:600])
                    key = (RE_REQ.search(raw[:600]).group(1) if RE_REQ.search(raw[:600]) else b"-",
                           RE_STEP.search(raw[:600]).group(1) if RE_STEP.search(raw[:600]) else b"0")
                    if mm:
                        rec["step_models"].setdefault(key, mm.group(1).decode("utf-8", "replace"))
                    mr = RE_REQ.search(raw[:600])
                    if mr:
                        rec["turns"].add(mr.group(1))

                elif t == b"function_call_result":
                    nm = RE_NAME.search(raw)
                    if nm:
                        st = RE_STATUS.search(raw[:400])
                        if st and st.group(1) != b"completed":
                            rec["errors"][nm.group(1).decode("utf-8", "replace")] += 1

                elif t == b"message":
                    head = raw[:220]
                    if b'"role":"user"' in head or b'"role": "user"' in head:
                        rec["user_msgs"] += 1

                elif t == b"reasoning":
                    head = raw[:600]
                    ms = RE_STEP.search(head)
                    if ms:
                        rec["step"] = max(rec["step"], int(ms.group(1)))
                    mm = RE_MODEL.search(head)
                    mr0 = RE_REQ.search(head)
                    ms0 = RE_STEP.search(head)
                    if mm and mr0:
                        rec["step_models"].setdefault(
                            (mr0.group(1), ms0.group(1) if ms0 else b"0"),
                            mm.group(1).decode("utf-8", "replace"),
                        )
                    mr = RE_REQ.search(head)
                    if mr:
                        rec["turns"].add(mr.group(1))

                elif t in (b"context-usage", b"model-usage", b"credit-usage"):
                    try:
                        o = json.loads(raw)
                    except Exception:
                        continue
                    ts = o.get("timestamp")
                    if t == b"context-usage":
                        cats = o.get("usageByCategory") or {}
                        rec["ctx"].append(
                            {
                                "t": ts,
                                "total": o.get("contextTokens") or 0,
                                **{k: int(cats.get(k) or 0) for k in CAT_KEYS},
                            }
                        )
                    elif t == b"model-usage":
                        pd = o.get("providerData") or {}
                        ru = pd.get("rawUsage") or {}
                        rec["usage"].append(
                            {
                                "t": ts,
                                "model": pd.get("requestModelName") or pd.get("model") or "?",
                                "in": int(ru.get("prompt_tokens") or 0),
                                "out": int(ru.get("completion_tokens") or 0),
                                "reason": int(
                                    (ru.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0
                                ),
                                "cached": int(ru.get("prompt_cache_hit_tokens") or 0),
                                "credit": float(ru.get("credit") or 0),
                            }
                        )
                        rec["models"][pd.get("requestModelName") or "?"] += 1
                        if pd.get("conversationRequestId"):
                            rec["turns"].add(pd["conversationRequestId"])
                    else:
                        pd = o.get("providerData") or {}
                        rec["credit"] += float(pd.get("credit") or 0)
                        rec["credit_n"] += 1
                        if pd.get("conversationRequestId"):
                            rec["turns"].add(pd["conversationRequestId"])

                elif t == b"ai-title":
                    try:
                        rec["title"] = json.loads(raw).get("aiTitle") or ""
                    except Exception:
                        pass
    except OSError:
        return None

    if rec["first"] is None and not rec["tools"] and not rec["user_msgs"]:
        return None
    rec["turn_count"] = len(rec["turns"])
    for m in rec["step_models"].values():
        rec["models"][m] += 1
    rec["steps"] = len(rec["step_models"]) or rec["turn_count"]
    return rec


def scan_all(days: int | None) -> list[dict]:
    if not PROJECTS.exists():
        return []
    cutoff = None
    if days:
        cutoff = (dt.datetime.now() - dt.timedelta(days=days)).timestamp()

    out = []
    files = [p for p in PROJECTS.rglob("*.jsonl") if "rollback" not in p.name]
    for p in files:
        if cutoff and p.stat().st_mtime < cutoff:
            continue
        rec = scan_file(p)
        if rec:
            rec["project"] = p.parent.name
            out.append(rec)
    return out


# --------------------------------------------------------------------- shaping
def merge_models(counter: collections.Counter) -> collections.Counter:
    """同名模型大小写/空格差异合并，保留首次出现的写法。"""
    seen: dict[str, str] = {}
    out: collections.Counter = collections.Counter()
    for name, n in counter.items():
        key = name.strip().lower()
        label = seen.setdefault(key, name.strip())
        out[label] += n
    return out


def day_of(ms: int | None) -> str:
    if not ms:
        return ""
    return dt.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d")


def fmt_project(name: str) -> str:
    """c-Users-pc-WorkBuddy-2026-12-11-10-49-41 -> 2026-12-11-10-49-41"""
    n = name
    if n.lower().startswith("c-users-pc-workbuddy-"):
        n = n[len("c-users-pc-workbuddy-"):]
    elif n.lower().startswith("e-workbuddy-projects-"):
        n = n[len("e-workbuddy-projects-"):]
    return n or name


def build(days: int | None) -> dict:
    sessions_db, usage_db, sw = load_db()
    recs = scan_all(days)

    day_active = collections.Counter()      # 每日活动量（工具调用 + 用户消息）
    day_tools = collections.Counter()
    day_msgs = collections.Counter()
    day_tokens = collections.defaultdict(lambda: {"in": 0, "out": 0, "credit": 0.0, "cache": 0, "prompt": 0})
    day_ctx = collections.defaultdict(lambda: {k: 0 for k in CAT_KEYS})
    cat_total = {k: 0 for k in CAT_KEYS}
    cat_samples = 0
    tool_total = collections.Counter()
    tool_err = collections.Counter()
    model_total = collections.Counter()

    for r in recs:
        meta = sessions_db.get(r["id"], {})
        r["title"] = meta.get("title") or r["title"] or f'会话 #{r["id"][:8]}'
        r["project_label"] = fmt_project(r["project"])
        r["updated"] = meta.get("last_activity_at") or meta.get("updated_at") or r["last"]
        r["created"] = meta.get("created_at") or r["first"]
        u = usage_db.get(r["id"])
        r["used"] = u["used"] if u else None
        r["size"] = u["size"] if u else (meta.get("context_window") or None)
        r["model_switch"] = sw["count"].get(r["id"], 0)

        tokens_in = sum(x["in"] for x in r["usage"])
        tokens_out = sum(x["out"] for x in r["usage"])
        cached = sum(x["cached"] for x in r["usage"])
        r["tokens_in"] = tokens_in
        r["tokens_out"] = tokens_out
        r["cached"] = cached
        # credit 以平台 credit-usage 为准；缺失时回落到 model-usage 自带字段
        if r["credit_n"]:
            r["credit_total"] = round(r["credit"], 2)
            r["credit_src"] = "credit-usage"
        elif r["usage"]:
            r["credit_total"] = round(sum(x["credit"] for x in r["usage"]), 2)
            r["credit_src"] = "model-usage"
        else:
            r["credit_total"] = (u or {}).get("credit_sum") or 0.0
            r["credit_src"] = "db" if r["credit_total"] else "none"

        r["metered"] = bool(r["usage"] or r["ctx"] or r["credit_n"])
        r["ctx_last"] = r["ctx"][-1]["total"] if r["ctx"] else None
        r["max_ctx"] = max((c["total"] for c in r["ctx"]), default=0)
        r["tools_top"] = r["tools"].most_common(12)
        r["tool_calls"] = sum(r["tools"].values())
        r["tool_errors"] = sum(r["errors"].values())

        tool_total.update(r["tools"])
        tool_err.update(r["errors"])
        merged = merge_models(r["models"])
        r["models_top"] = merged.most_common(6)
        r["model_main"] = r["models_top"][0][0] if r["models_top"] else (meta.get("model") or "")
        model_total.update(merged)

        for x in r["usage"]:
            d = day_of(x["t"])
            if not d:
                continue
            b = day_tokens[d]
            b["in"] += x["in"]
            b["out"] += x["out"]
            b["cache"] += x["cached"]
            b["prompt"] += x["in"]
        # 积分统一按会话 credit_total 归到其最后活动日，避免双源重复计入
        d = day_of(r["last"])
        if d and r["credit_total"]:
            day_tokens[d]["credit"] += r["credit_total"]

        for c in r["ctx"]:
            d = day_of(c["t"])
            if not d:
                continue
            for k in CAT_KEYS:
                day_ctx[d][k] += c[k]
            for k in CAT_KEYS:
                cat_total[k] += c[k]
            cat_samples += 1

    # 活动量（全量会话可用）：工具调用按会话最后活动日归属，用户消息同理
    for r in recs:
        d = day_of(r["last"])
        if not d:
            continue
        day_tools[d] += r["tool_calls"]
        day_msgs[d] += r["user_msgs"]
        day_active[d] += r["tool_calls"] + r["user_msgs"]

    recs.sort(key=lambda r: r.get("updated") or 0, reverse=True)

    skills = []
    if USAGE_LOG.exists():
        try:
            data = json.loads(USAGE_LOG.read_text(encoding="utf-8"))
            for v in (data.get("skills") or {}).values():
                skills.append(
                    {
                        "id": v.get("id"),
                        "last": v.get("lastUsedDate"),
                        "days": len(v.get("recentDates") or []),
                    }
                )
            skills.sort(key=lambda s: (s["last"] or "", s["days"]), reverse=True)
        except Exception:
            pass

    totals = {
        "sessions": len(recs),
        "metered": sum(1 for r in recs if r["metered"]),
        "steps": sum(r["steps"] for r in recs),
        "turns": sum(r["turn_count"] for r in recs),
        "user_msgs": sum(r["user_msgs"] for r in recs),
        "tool_calls": sum(r["tool_calls"] for r in recs),
        "tool_errors": sum(r["tool_errors"] for r in recs),
        "tokens_in": sum(r["tokens_in"] for r in recs),
        "tokens_out": sum(r["tokens_out"] for r in recs),
        "cached": sum(r["cached"] for r in recs),
        "credit": round(sum(r["credit_total"] for r in recs), 2),
        "ctx_avg": round(
            sum((r["used"] / r["size"] * 100) for r in recs if r["used"] and r["size"])
            / max(1, sum(1 for r in recs if r["used"] and r["size"])),
            1,
        ),
        "active_days": len(day_active),
    }
    subs = [r for r in recs if "subagent" in r["project"].lower()]
    totals["subagent"] = len(subs)
    totals["main"] = len(recs) - len(subs)
    totals["cache_rate"] = (
        round(totals["cached"] / totals["tokens_in"] * 100, 1) if totals["tokens_in"] else None
    )

    # 会话序列瘦身，控制 HTML 体积
    light_sessions = []
    for r in recs:
        if "subagent" in r["project"].lower():
            continue
        light_sessions.append(
            {
                "id": r["id"],
                "title": r["title"],
                "project": r["project_label"],
                "model": r["model_main"],
                "updated": r["updated"],
                "created": r["created"],
                "steps": r["steps"],
                "turns": r["turn_count"],
                "msgs": r["user_msgs"],
                "tools": r["tool_calls"],
                "errors": r["tool_errors"],
                "tin": r["tokens_in"],
                "tout": r["tokens_out"],
                "cached": r["cached"],
                "credit": r["credit_total"],
                "credit_src": r["credit_src"],
                "metered": r["metered"],
                "used": r["used"],
                "size": r["size"],
                "switches": r["model_switch"],
                "toolsTop": r["tools_top"],
                "modelsTop": r["models_top"],
                "ctx": r["ctx"][-60:],
                "usage": r["usage"][-60:],
            }
        )

    return {
        "generated": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "days": days,
        "totals": totals,
        "cats": [{"key": k, "label": l, "color": c, "value": cat_total[k]} for k, l, c in CATS],
        "catSamples": cat_samples,
        "tools": tool_total.most_common(24),
        "toolErr": tool_err.most_common(12),
        "models": model_total.most_common(12),
        "daily": {
            "tokens": {d: v for d, v in sorted(day_tokens.items())},
            "ctx": {d: v for d, v in sorted(day_ctx.items())},
            "active": dict(day_active),
            "tools": dict(day_tools),
            "msgs": dict(day_msgs),
        },
        "switches": sw["detail"],
        "skills": skills[:16],
        "sessions": light_sessions,
    }


# ----------------------------------------------------------------------- html
def render(data: dict) -> str:
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return HTML.replace("__DATA__", payload).replace("__GEN__", data["generated"])


HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>WorkBuddy 上下文看板</title>
<style>
:root{
  --bg:#f6f7f9; --panel:#ffffff; --ink:#1a1f27; --ink2:#5a6472; --ink3:#8b95a3;
  --line:#e3e7ec; --line2:#eef1f4; --accent:#4a7cc7; --warn:#b8863b; --bad:#c0504d;
  --c-systemPrompt:#6b7a8f; --c-conversation:#4a7cc7; --c-tools:#b8863b;
  --c-mcp:#7a5aa8; --c-skills:#3f8f74;
  --mono:"SF Mono","JetBrains Mono",Consolas,monospace;
}
@media (prefers-color-scheme:dark){
  :root{
    --bg:#14171c; --panel:#1b1f26; --ink:#e6eaf0; --ink2:#a3adbb; --ink3:#727d8c;
    --line:#2a3038; --line2:#232830; --accent:#6f9ee0;
    --c-systemPrompt:#8fa1b5; --c-conversation:#6f9ee0; --c-tools:#d4a860; --c-mcp:#a389d0; --c-skills:#5cae90;
  }
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
  font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
  -webkit-font-smoothing:antialiased}
.wrap{max-width:1280px;margin:0 auto;padding:32px 28px 72px}
header.top{display:flex;align-items:flex-end;justify-content:space-between;gap:24px;
  padding-bottom:20px;border-bottom:1px solid var(--line);margin-bottom:28px;flex-wrap:wrap}
h1{margin:0;font-size:22px;font-weight:600;letter-spacing:-.01em}
.sub{color:var(--ink2);font-size:13px;margin-top:6px}
.sub code{font-family:var(--mono);font-size:12px;color:var(--ink3)}
h2{font-size:15px;font-weight:600;margin:0 0 4px}
h2 .hint{font-weight:400;color:var(--ink3);font-size:12px;margin-left:8px}
section{margin:32px 0 0}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:18px 20px}
.grid{display:grid;gap:14px}
.g-kpi{grid-template-columns:repeat(5,1fr)}
@media(max-width:1100px){.g-kpi{grid-template-columns:repeat(3,1fr)}}
@media(max-width:640px){.g-kpi{grid-template-columns:repeat(2,1fr)}}
.g-3{grid-template-columns:1.35fr 1fr 1fr}
.g-2{grid-template-columns:1fr 1fr}
@media(max-width:900px){.g-3,.g-2{grid-template-columns:1fr}}
.kpi{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.kpi .l{font-size:11.5px;color:var(--ink3);letter-spacing:.02em;text-transform:uppercase}
.kpi .v{font-size:24px;font-weight:600;letter-spacing:-.02em;margin-top:4px;font-variant-numeric:tabular-nums}
.kpi .v small{font-size:12px;font-weight:400;color:var(--ink2);margin-left:2px}
.kpi .n{font-size:11.5px;color:var(--ink3);margin-top:2px}
.kpi.hi .v{color:var(--accent)}
.legend{display:flex;flex-wrap:wrap;gap:8px 16px;margin-top:12px;font-size:12px;color:var(--ink2)}
.legend i{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:6px;vertical-align:1px}
table{width:100%;border-collapse:collapse;font-size:13px}
th{text-align:left;font-weight:500;color:var(--ink3);font-size:11.5px;text-transform:uppercase;
  letter-spacing:.03em;padding:0 10px 8px;border-bottom:1px solid var(--line);white-space:nowrap}
td{padding:9px 10px;border-bottom:1px solid var(--line2);vertical-align:middle}
tr.row{cursor:pointer}
tr.row:hover td{background:var(--line2)}
.num{font-variant-numeric:tabular-nums;font-family:var(--mono);font-size:12px}
.dim{color:var(--ink3)}
.tag{display:inline-block;font-size:11px;padding:1px 6px;border-radius:4px;border:1px solid var(--line);
  color:var(--ink2);background:var(--bg);white-space:nowrap}
.bar{height:5px;border-radius:3px;background:var(--line2);overflow:hidden;display:flex;min-width:58px}
.bar span{display:block;height:100%}
.badge{font-size:11px;color:var(--ink3);font-family:var(--mono)}
.title-cell{max-width:340px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.detail{background:var(--bg);border-radius:8px;padding:16px 18px;margin:4px 0 12px}
.detail h4{margin:0 0 10px;font-size:12px;font-weight:600;color:var(--ink2);letter-spacing:.03em;text-transform:uppercase}
.detail .cols{display:grid;grid-template-columns:1fr 1fr;gap:22px}
@media(max-width:820px){.detail .cols{grid-template-columns:1fr}}
.chip{display:inline-flex;gap:6px;align-items:center;font-size:11.5px;font-family:var(--mono);
  color:var(--ink2);background:var(--panel);border:1px solid var(--line);border-radius:5px;padding:2px 7px;margin:0 4px 4px 0}
.chip b{font-weight:600;color:var(--ink)}
.heat{display:grid;grid-auto-flow:column;grid-template-rows:repeat(7,15px);gap:4px;width:max-content}
.heat .cell{width:15px;height:15px;border-radius:3px;background:var(--line2)}
.empty{color:var(--ink3);font-size:12.5px;padding:14px 0}
.foot{margin-top:40px;padding-top:18px;border-top:1px solid var(--line);color:var(--ink3);font-size:12px}
.foot b{color:var(--ink2);font-weight:500}
.note{font-size:11.5px;color:var(--ink3);margin-top:10px;line-height:1.55}
svg text{font-family:var(--mono)}
.pos{color:#3f8f74}.neg{color:var(--bad)}
</style>
</head>
<body>
<div class="wrap">
<header class="top">
  <div>
    <h1>WorkBuddy 上下文看板</h1>
    <div class="sub" id="subtitle"></div>
  </div>
  <div class="sub" style="text-align:right">
    <div>只读扫描 · 无上报</div>
    <div class="badge" id="gen"></div>
  </div>
</header>

<section>
  <div class="grid g-kpi" id="kpi"></div>
</section>

<section>
  <div class="grid g-3">
    <div class="panel"><h2>近 7 日 Token 用量<span class="hint">输入 / 输出堆叠，柱下标积分</span></h2>
      <div id="chartWeek"></div></div>
    <div class="panel"><h2>模型分布<span class="hint">按请求数</span></h2><div id="chartModel"></div></div>
    <div class="panel"><h2>工具排行<span class="hint">按调用次数</span></h2><div id="chartTool"></div></div>
  </div>
</section>

<section>
  <div class="panel">
    <h2>活跃热力图<span class="hint">近 8 周，颜色深浅 = 工具调用 + 用户消息</span></h2>
    <div id="heat"></div>
  </div>
</section>

<section>
  <div class="panel">
    <h2>上下文构成<span class="hint">五类口径见页脚</span></h2>
    <div id="comp"></div>
  </div>
</section>

<section>
  <div class="panel" style="padding:18px 10px 8px">
    <div style="padding:0 10px 10px"><h2>会话明细<span class="hint">点击任意行展开上下文时间线</span></h2></div>
    <div style="overflow-x:auto">
    <table id="tbl">
      <thead><tr>
        <th style="width:26%">会话</th><th>项目</th><th>模型</th>
<th style="text-align:right">工具</th>
        <th style="text-align:right">Token</th><th style="text-align:right">积分</th>
        <th style="width:110px">占用</th><th>最后活动</th>
      </tr></thead>
      <tbody id="tbody"></tbody>
    </table>
    </div>
  </div>
</section>

<div class="foot">
  <div><b>口径说明</b></div>
  <div class="note">
    · 上下文构成来自会话事件流中的 <code>context-usage</code> 记录（官方 <code>usageByCategory</code>）：系统提示 / 对话内容 / 工具 Schema / MCP 工具 / 技能注入。对话内容一栏会把用户消息、助手回复、工具结果合并计入，无法再拆。<br>
    · Token 与积分只统计含有 <code>model-usage</code> / <code>credit-usage</code> 记录的会话；WorkBuddy 自 2026-12 起才稳定写入这些记录，更早的会话仅有活动指标，不做估算填充。<br>
    · 占用 = <code>session_usage.used / size</code>，即当前上下文窗口已用比例，与输入框旁的上下文环同源。<br>
    · 积分为平台计费口径，非同模型混算，不折算货币。
  </div>
</div>
</div>
<script>
const D = __DATA__;
const $ = s => document.querySelector(s);
const esc = s => String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const fmt = n => n==null||isNaN(n) ? '—' : (n>=1e9?(n/1e9).toFixed(2)+'B':n>=1e6?(n/1e6).toFixed(2)+'M':n>=1e3?(n/1e3).toFixed(1)+'k':String(Math.round(n)));
const num = n => n==null||isNaN(n) ? '—' : Number(n).toLocaleString('zh-CN');
const dshort = s => s ? s.slice(5) : '—';

$('#gen').textContent = '生成于 ' + D.generated;
$('#subtitle').innerHTML = '扫描范围：' + (D.days ? '近 ' + D.days + ' 天' : '全部') +
  ' · ' + D.totals.sessions + ' 个会话，其中 ' + D.totals.metered + ' 个含 Token 计量' +
  ' · 数据源 <code>~/.workbuddy</code>';

/* KPI */
const T = D.totals;
const kpis = [
  {l:'会话数', v:num(T.sessions), n:'扫描范围内非空会话'},
  {l:'主 / 子 agent', v:num(T.main)+' / '+num(T.subagent), n:'子 agent 会话单列不计入明细'},
  {l:'回合数', v:num(T.turns), n:'去重 conversationRequest 数'},
  {l:'工具调用', v:num(T.tool_calls), n:T.tool_errors ? T.tool_errors + ' 次失败' : '无失败记录'},
  {l:'输入 Token', v:fmt(T.tokens_in), n:'仅计量会话'},
  {l:'输出 Token', v:fmt(T.tokens_out), n:'含推理 token'},
  {l:'缓存命中', v:T.cache_rate==null?'—':T.cache_rate+'%', n:'cached / prompt'},
  {l:'累计积分', v:num(T.credit), n:'平台计费口径'},
  {l:'平均上下文占用', v:T.ctx_avg==null?'—':T.ctx_avg+'%', n:'used / size 均值'},
  {l:'活跃天数', v:num(T.active_days), n:'有工具调用或消息'},
];
$('#kpi').innerHTML = kpis.map((k,i)=>`<div class="kpi${i===4?' hi':''}">
  <div class="l">${k.l}</div><div class="v">${k.v}</div><div class="n">${k.n}</div></div>`).join('');

/* 通用：水平条形 */
function hbars(items, color, unit){
  if(!items.length) return '<div class="empty">暂无数据</div>';
  const max = Math.max(...items.map(i=>i[1])) || 1;
  return '<div style="margin-top:6px">' + items.map(([k,v])=>`
    <div style="display:grid;grid-template-columns:1fr 46px;align-items:center;gap:8px;margin:7px 0">
      <div>
        <div style="display:flex;justify-content:space-between;font-size:12px;margin-bottom:3px">
          <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(k)}</span></div>
        <div style="height:6px;background:var(--line2);border-radius:3px;overflow:hidden">
          <div style="width:${(v/max*100).toFixed(1)}%;height:100%;background:${color};border-radius:3px"></div>
        </div>
      </div>
      <div class="num dim" style="text-align:right">${fmt(v)}${unit||''}</div>
    </div>`).join('') + '</div>';
}

/* 近 7 日 token */
(function(){
  const days = Object.keys(D.daily.tokens).sort().slice(-7);
  if(!days.length){ $('#chartWeek').innerHTML = '<div class="empty">该范围无 Token 计量数据</div>'; return; }
  const W=340,H=190,pl=34,pb=34,pt=8;
  const max = Math.max(...days.map(d=>D.daily.tokens[d].in + D.daily.tokens[d].out)) || 1;
  const bw = (W-pl-6)/days.length;
  let s = `<svg viewBox="0 0 ${W} ${H}" width="100%" style="display:block">`;
  for(let g=0;g<=2;g++){
    const y = pt + (H-pt-pb)*(g/2);
    s += `<line x1="${pl}" y1="${y}" x2="${W-4}" y2="${y}" stroke="var(--line2)"/>`;
    s += `<text x="${pl-6}" y="${y+3}" font-size="9" fill="var(--ink3)" text-anchor="end">${fmt(max*(1-g/2))}</text>`;
  }
  days.forEach((d,i)=>{
    const t = D.daily.tokens[d], tot = t.in + t.out, full = H-pt-pb;
    const h = tot/max*full, hi = t.in/(tot||1)*h, ho = h-hi;
    const x = pl + i*bw + bw*0.22, w = bw*0.56;
    s += `<rect x="${x}" y="${pt+full-hi}" width="${w}" height="${hi}" fill="var(--c-conversation)" rx="2"><title>${d} 输入 ${num(t.in)}</title></rect>`;
    if(ho>0) s += `<rect x="${x}" y="${pt+full-h}" width="${w}" height="${ho}" fill="var(--c-tools)" rx="2"><title>${d} 输出 ${num(t.out)}</title></rect>`;
    s += `<text x="${x+w/2}" y="${H-pb+14}" font-size="9" fill="var(--ink3)" text-anchor="middle">${dshort(d)}</text>`;
    if(t.credit) s += `<text x="${x+w/2}" y="${H-pb+25}" font-size="8" fill="var(--ink3)" text-anchor="middle">${t.credit.toFixed(1)}</text>`;
  });
  s += '</svg><div class="legend"><span><i style="background:var(--c-conversation)"></i>输入</span><span><i style="background:var(--c-tools)"></i>输出</span><span class="dim">柱下数字 = 积分</span></div>';
  $('#chartWeek').innerHTML = s;
})();

$('#chartModel').innerHTML = hbars(D.models, 'var(--c-mcp)');
$('#chartTool').innerHTML = hbars(D.tools.slice(0,10), 'var(--c-tools)');

/* 热力图 */
(function(){
  const active = D.daily.active || {};
  const end = new Date(); end.setHours(0,0,0,0);
  const start = new Date(end); start.setDate(start.getDate() - 55 - end.getDay());
  const cells = []; let cur = new Date(start);
  while(cur <= end){ cells.push(cur); cur = new Date(cur.getTime()+864e5); }
  const key = d => d.toISOString().slice(0,10);
  const max = Math.max(1, ...Object.values(active));
  const lv = v => v===0 ? 'var(--line2)' : `color-mix(in srgb, var(--accent) ${22+Math.round(v/max*78)}%, transparent)`;
  let h = '<div class="heat">';
  cells.forEach(d=>{
    const k = key(d), v = active[k] || 0;
    h += `<div class="cell" style="background:${lv(v)}" title="${k} · ${v} 次活动"></div>`;
  });
  h += '</div>';
  const tot = Object.values(active).reduce((a,b)=>a+b,0);
  h += `<div class="legend"><span class="dim">合计 ${num(tot)} 次活动</span><span class="dim">每格 = 工具调用 + 用户消息</span></div>`;
  $('#heat').innerHTML = h;
})();

/* 上下文构成 */
(function(){
  const total = D.cats.reduce((a,c)=>a+c.value,0);
  if(!total){ $('#comp').innerHTML = '<div class="empty">该范围无 context-usage 记录</div>'; return; }
  let h = '<div style="display:flex;height:26px;border-radius:5px;overflow:hidden;margin-top:6px">';
  D.cats.forEach(c=>{
    if(!c.value) return;
    const p = c.value/total*100;
    h += `<div style="width:${p}%;background:${c.color};display:flex;align-items:center;justify-content:center"
      title="${c.label} ${num(c.value)} tokens (${p.toFixed(1)}%)">
      <span style="font-size:10px;color:#fff;font-family:var(--mono)">${p>=7?p.toFixed(0)+'%':''}</span></div>`;
  });
  h += '</div><div class="legend">';
  D.cats.forEach(c=>{
    const p = total? (c.value/total*100):0;
    h += `<span><i style="background:${c.color}"></i>${c.label}
      <span class="num dim">${fmt(c.value)} · ${p.toFixed(1)}%</span></span>`;
  });
  h += '</div>';
  h += `<div class="note">基于 ${num(D.catSamples)} 条 context-usage 采样聚合（每次模型请求前的快照）。MCP 工具占比高时优先裁剪 MCP 工具集。</div>`;
  $('#comp').innerHTML = h;
})();

/* 会话表 */
const catColor = Object.fromEntries(D.cats.map(c=>[c.key,c.color]));
function ctxBar(s){
  if(!s.used || !s.size) return '<span class="dim" style="font-size:11px">—</span>';
  const p = Math.min(100, s.used/s.size*100);
  const col = p>85?'var(--bad)':p>60?'var(--c-tools)':'var(--accent)';
  return `<div style="display:flex;align-items:center;gap:6px">
    <div class="bar" style="flex:1"><span style="width:${p.toFixed(1)}%;background:${col}"></span></div>
    <span class="badge">${p.toFixed(0)}%</span></div>`;
}
function detailHtml(s){
  const ctx = s.ctx || [], us = s.usage || [];
  let out = '<div class="cols">';
  // 上下文时间线
  out += '<div><h4>上下文演进（每请求快照）</h4>';
  if(!ctx.length){ out += '<div class="empty">该会话未记录 context-usage，无法还原构成演进。</div>'; }
  else {
    const W=480,H=150,pl=30,pb=18,pt=6;
    const max = Math.max(...ctx.map(c=>c.total)) || 1;
    const bw = Math.min(24, Math.max(2,(W-pl-4)/ctx.length));
    let g = `<svg viewBox="0 0 ${W} ${H}" width="100%" style="display:block">`;
    for(let i=0;i<=2;i++){
      const y = pt+(H-pt-pb)*(i/2);
      g += `<line x1="${pl}" y1="${y}" x2="${W-2}" y2="${y}" stroke="var(--line2)"/>`;
      g += `<text x="${pl-4}" y="${y+3}" font-size="8" fill="var(--ink3)" text-anchor="end">${fmt(max*(1-i/2))}</text>`;
    }
    ctx.forEach((c,i)=>{
      let yb = H-pb;
      D.cats.forEach(cat=>{
        const v = c[cat.key]||0; if(!v) return;
        const hh = v/max*(H-pt-pb);
        g += `<rect x="${pl+i*bw}" y="${yb-hh}" width="${Math.max(1.5,bw*0.82)}" height="${hh}" fill="${cat.color}"><title>#${i+1} ${cat.label} ${num(v)}</title></rect>`;
        yb -= hh;
      });
    });
    g += `<text x="${pl}" y="${H-4}" font-size="8" fill="var(--ink3)">${ctx.length} 个快照 · 峰值 ${fmt(max)}</text></svg>`;
    out += g;
  }
  out += '</div>';
  // token 序列 + 工具
  out += '<div><h4>请求级 Token</h4>';
  if(!us.length){ out += '<div class="empty">该会话未写入 model-usage，Token 明细缺失。</div>'; }
  else {
    const W=480,H=120,pl=30,pb=6,pt=6;
    const max = Math.max(...us.map(u=>u.in+u.out)) || 1;
    const bw = Math.min(24, Math.max(2,(W-pl-4)/us.length));
    let g = `<svg viewBox="0 0 ${W} ${H}" width="100%" style="display:block">`;
    us.forEach((u,i)=>{
      const h = (u.in+u.out)/max*(H-pt-pb), hi = u.in/(u.in+u.out||1)*h;
      g += `<rect x="${pl+i*bw}" y="${H-pb-hi}" width="${Math.max(1.5,bw*0.8)}" height="${hi}" fill="var(--c-conversation)"><title>输入 ${num(u.in)} · 缓存 ${num(u.cached)}</title></rect>`;
      g += `<rect x="${pl+i*bw}" y="${H-pb-h}" width="${Math.max(1.5,bw*0.8)}" height="${h-hi}" fill="var(--c-tools)"><title>输出 ${num(u.out)} · 推理 ${num(u.reason)}</title></rect>`;
    });
    g += `<text x="${pl-4}" y="${pt+4}" font-size="8" fill="var(--ink3)" text-anchor="end">${fmt(max)}</text>`;
    g += '</svg>';
    out += g;
    const last = us[us.length-1];
    out += `<div style="margin-top:4px"><span class="chip">最近请求 <b>${fmt(last.in)}</b> 入 / <b>${fmt(last.out)}</b> 出</span>
      <span class="chip">缓存 <b>${last.in?Math.round(last.cached/last.in*100):0}%</b></span></div>`;
  }
  out += '<h4 style="margin-top:14px">工具调用</h4>';
  if(!(s.toolsTop||[]).length) out += '<div class="empty">无工具调用</div>';
  else out += (s.toolsTop||[]).map(([k,v])=>`<span class="chip">${esc(k)} <b>${v}</b></span>`).join('');
  out += '<h4 style="margin-top:14px">模型与切换</h4>';
  out += (s.modelsTop||[]).map(([k,v])=>`<span class="chip">${esc(k)} <b>${v}</b></span>`).join('') || '<span class="dim">—</span>';
  if(s.switches) out += `<div class="note">本次会话发生 ${s.switches} 次模型切换。</div>`;
  out += '</div></div>';
  return out;
}
$('#tbody').innerHTML = D.sessions.map((s,i)=>{
  const credit = s.credit ? num(s.credit) : '<span class="dim">—</span>';
  const tr = `<tr class="row" data-i="${i}">
    <td class="title-cell" title="${esc(s.title)}">${esc(s.title)}${s.metered?'':' <span class="tag">未计量</span>'}</td>
    <td class="dim" style="max-width:150px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(s.project)}</td>
    <td class="dim" style="font-size:12px">${esc(s.model||'—')}</td>
    <td class="num" style="text-align:right">${num(s.tools)}</td>
    <td class="num" style="text-align:right">${(s.tin+s.tout)?(fmt(s.tin)+' / '+fmt(s.tout)):'<span class="dim">—</span>'}</td>
    <td class="num" style="text-align:right">${credit}</td>
    <td>${ctxBar(s)}</td>
    <td class="dim badge">${s.updated?new Date(s.updated).toISOString().slice(0,10):'—'}</td>
  </tr>`;
  return tr + `<tr id="d${i}" style="display:none"><td colspan="8" style="padding:0"><div class="detail">${detailHtml(s)}</div></td></tr>`;
}).join('');

$('#tbody').addEventListener('click', e=>{
  const tr = e.target.closest('tr.row'); if(!tr) return;
  const d = document.getElementById('d'+tr.dataset.i);
  d.style.display = d.style.display==='none' ? '' : 'none';
});
</script>
</body>
</html>
"""


def summary(data: dict, out: Path, secs: float) -> str:
    T = data["totals"]
    cats = sorted(data["cats"], key=lambda c: -c["value"])[:3]
    cat_total = sum(c["value"] for c in data["cats"]) or 1
    top_tools = ", ".join(f"{k} {v}" for k, v in data["tools"][:5]) or "-"
    lines = [
        f"HTML  {out}  ({out.stat().st_size // 1024} KB, {secs:.1f}s)",
        f"会话  {T['sessions']} 个（主 {T['main']} / 子 agent {T['subagent']}），其中 {T['metered']} 个含 Token 计量",
        f"活动  {T['turns']} 回合 | {T['tool_calls']} 次工具调用（失败 {T['tool_errors']}） | {T['active_days']} 个活跃日",
        f"Token 输入 {T['tokens_in']:,} / 输出 {T['tokens_out']:,} | 缓存命中 {T['cache_rate']}% | 积分 {T['credit']}",
        f"占用  平均 {T['ctx_avg']}% | 主要构成 "
        + " / ".join(f"{c['label']} {c['value'] / cat_total * 100:.1f}%" for c in cats),
        f"工具  {top_tools}",
    ]
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description="WorkBuddy 上下文看板生成器")
    ap.add_argument("--days", type=int, default=180, help="回溯天数，默认 180")
    ap.add_argument("--all", action="store_true", help="扫描全部历史")
    ap.add_argument("-o", "--out", default="workbuddy-context.html", help="HTML 输出路径")
    ap.add_argument("--json", dest="json_out", default=None, help="额外导出聚合数据 JSON")
    a = ap.parse_args()

    if not Path(DB_PATH).exists() and not PROJECTS.exists():
        print(f"未找到 WorkBuddy 数据目录：{HOME}", file=sys.stderr)
        sys.exit(2)

    days = None if a.all else a.days
    t0 = dt.datetime.now()
    data = build(days)
    html = render(data)
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    if a.json_out:
        pj = Path(a.json_out)
        pj.parent.mkdir(parents=True, exist_ok=True)
        pj.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")

    if not data["sessions"]:
        print("扫描范围内没有会话数据。可尝试 --all 或增大 --days。", file=sys.stderr)
        sys.exit(1)
    print(summary(data, out, (dt.datetime.now() - t0).total_seconds()))


if __name__ == "__main__":
    main()
