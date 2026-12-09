"""卡卡上下文用量：估算当前会话占了多少 token，并换算成窗口占比。

真实用量优先取 LLM 返回的 prompt_tokens；规则模式或未调用模型时用文本估算。
估算只是粗算（英文约 4 字符/token，中文约 1.3 token/字），会在界面上标明。

上下文压缩（62）：窗口占用超过 COMPRESS_RATIO 时，把较早的消息抽成结构化摘要
（已确认结论 / 关键参数 / 待办），原文只保留最近 KEEP_RECENT 条。
摘要由本地规则生成，不额外调模型；原始消息仍留在库里，随时可以回看。
"""
import json
import re

import config
from core import db

# 系统提示 + 技能注入的保守估算，避免显示 0
SYSTEM_ESTIMATE = 1200

COMPRESS_RATIO = 0.7      # 低于窗口 70% 不动历史，避免无谓改写上下文
KEEP_RECENT = 8           # 保留最近 8 条原文（约 4 轮）
MAX_HISTORY = 60          # 最多回看 60 条，再多也压成摘要
SUMMARY_CHARS = 1600      # 摘要硬上限，防止摘要自己把窗口吃满

_CONCL_CUES = ("结论", "确认", "判定", "结果", "建议", "原因", "注意", "应该")
_TODO_CUES = ("待办", "todo", "下一步", "还需要", "需要", "记得", "稍后", "再试", "还没")
# key=value / key: value / --flag value，只收带数值的，参数才有复用价值
_PARAM_RE = re.compile(
    r"(?:^|[\s,;（(：:，、])([A-Za-z_][\w.\-]{0,30})\s*(?:=|:)\s*(-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)")
_FLAG_RE = re.compile(r"--([A-Za-z][\w\-]{0,30})=(\S{1,40})")


def estimate_tokens(text):
    if not text:
        return 0
    s = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)
    if not s:
        return 0
    ascii_n = sum(1 for ch in s if ord(ch) < 128)
    return int(ascii_n / 4 + (len(s) - ascii_n) * 1.3)


def context_window(model=None):
    """窗口上限：用户配置优先，其次按模型名推断，默认 128K。

    对话里可以切模型，所以优先看当前这一轮传入的 model 名；
    显式配置读 llm 段（旧版 kaka.context_window 仍兼容）。
    """
    cfg = config.load_config()
    k = cfg.get("kaka") or {}
    explicit = int((cfg.get("llm") or {}).get("context_window") or k.get("context_window") or 0)
    if explicit >= 1000:
        return explicit
    name = str(model or (cfg.get("llm") or {}).get("model") or k.get("model") or "").lower()
    for tag, size in (("200k", 200000), ("128k", 128000), ("64k", 64000),
                      ("32k", 32000), ("16k", 16000), ("8k", 8000)):
        if tag in name:
            return size
    if "claude" in name:
        return 200000
    return 128000


def _k(n):
    n = int(n)
    if n < 1000:
        return str(n)
    v = n / 1000.0
    return (str(int(v)) if v >= 10 else ("%.1f" % v).rstrip("0").rstrip(".")) + "K"


def _shape(used, limit, model, source, extra=None):
    used, limit = max(0, int(used)), max(1, int(limit))
    out = {
        "used": used,
        "limit": limit,
        "percent": round(used * 100.0 / limit, 1),
        "label": _k(used) + " / " + _k(limit),
        "model": model or "",
        "source": source,
    }
    if extra:
        out.update(extra)
    return out


def _flat(text, n):
    s = " ".join(str(text or "").split())
    if len(s) <= n:
        return s
    return s[:max(0, n - 1)] + "…"


def _sentences(text):
    return [s.strip() for s in re.split(r"[。！？!?\n；;]+", str(text or "")) if s.strip()]


def _uniq_append(bucket, item, limit):
    if not item or item in bucket:
        return
    bucket.append(item)
    if len(bucket) > limit:
        del bucket[0]


def _extract_params(messages):
    """从较早的消息里捞 key=value 形式的参数，保留最后一次出现的写法。"""
    found = {}
    order = []
    for m in messages:
        text = m.get("content") or ""
        for k, v in list(_PARAM_RE.findall(text)) + list(_FLAG_RE.findall(text)):
            k = k.strip()
            if not k or k.lower() in ("http", "https", "file"):
                continue
            if k not in found:
                order.append(k)
            found[k] = v
    keep = order[-12:]
    return ["%s=%s" % (k, found[k]) for k in keep]


def summarize(messages):
    """把一组较早的消息压成结构化摘要（纯本地规则，不调模型）。"""
    conclusions, todos = [], []
    for m in messages:
        role = (m.get("role") or "").lower()
        text = m.get("content") or ""
        for s in _sentences(text):
            low = s.lower()
            if role == "assistant" and any(c in low for c in _CONCL_CUES):
                _uniq_append(conclusions, _flat(s, 70), 6)
            elif role == "user" and any(c in low for c in _TODO_CUES):
                _uniq_append(todos, _flat(s, 70), 6)
    params = _extract_params(messages)

    lines = []
    if conclusions:
        lines.append("已确认/已得出：" + "；".join(conclusions))
    if params:
        lines.append("关键参数：" + "、".join(params))
    if todos:
        lines.append("待办/未决：" + "；".join(todos))
    text = "\n".join(lines)
    if not text:
        # 一条都没命中时给个兜底，至少让模型知道之前聊过什么话题
        head = _flat((messages[0].get("content") or ""), 80) if messages else ""
        tail = _flat((messages[-1].get("content") or ""), 80) if messages else ""
        text = "更早的对话要点：" + head + (" … " + tail if tail and tail != head else "")
    text = text[:SUMMARY_CHARS]
    return text, {"conclusions": conclusions, "params": params, "todos": todos}


def compress(messages, keep_recent=KEEP_RECENT):
    """历史压缩：较早消息 → 结构化摘要，最近 keep_recent 条原文保留。

    返回 dict：kept / summary / dropped / before_tokens / after_tokens / saved
    以及 summary_tokens。没触发压缩时 dropped=0、summary=''，调用方可直接忽略。
    """
    msgs = [m for m in (messages or []) if (m.get("content") or "").strip()]
    keep = max(0, int(keep_recent))
    before = sum(estimate_tokens(m.get("content") or "") for m in msgs)
    if len(msgs) <= keep or not msgs:
        return {"kept": msgs, "summary": "", "dropped": 0, "before_tokens": before,
                "after_tokens": before, "saved": 0, "summary_tokens": 0,
                "conclusions": [], "params": [], "todos": []}

    old, kept = msgs[:-keep], msgs[-keep:]
    # 摘要后面接一个孤立的 assistant 消息会让模型以为是它自己刚说的，往前挪到 user 边界
    while kept and (kept[0].get("role") or "") != "user":
        old.append(kept.pop(0))
    if not kept:  # 极端情况：全是 assistant，退化成不压缩
        return {"kept": msgs, "summary": "", "dropped": 0, "before_tokens": before,
                "after_tokens": before, "saved": 0, "summary_tokens": 0,
                "conclusions": [], "params": [], "todos": []}

    summary, detail = summarize(old)
    summary_tokens = estimate_tokens(summary)
    after = summary_tokens + sum(estimate_tokens(m.get("content") or "") for m in kept)
    return {"kept": kept, "summary": summary, "dropped": len(old),
            "before_tokens": before, "after_tokens": after,
            "saved": max(0, before - after), "summary_tokens": summary_tokens,
            "conclusions": detail["conclusions"], "params": detail["params"],
            "todos": detail["todos"]}


def should_compress(used, limit=None, model=None, ratio=COMPRESS_RATIO):
    """占用是否已经超过压缩阈值。limit 缺省按当前模型窗口推断。"""
    limit = int(limit or context_window(model))
    return float(used) >= max(1, limit) * float(ratio)


def current_usage(uid, scope="global", conversation_id=None, model=None):
    """按当前会话（或 scope 全部会话）历史估算已占用的上下文。

    与真正喂给模型的上下文保持同一口径：超过阈值时按压缩后的摘要 + 最近原文计。
    """
    cfg = config.load_config()
    k = cfg.get("kaka") or {}
    model = model or k.get("model") or (cfg.get("llm") or {}).get("model") or ""
    limit = context_window(model)
    used = SYSTEM_ESTIMATE
    if conversation_id:
        conv_ids = [int(conversation_id)]
    else:
        conv_ids = [c["id"] for c in db.list_scope_conversations(str(scope or "global"), uid=uid)]
    msgs = []
    for cid in conv_ids:
        msgs.extend(db.list_kaka_messages(cid, uid=uid, limit=MAX_HISTORY))
    msgs.sort(key=lambda m: m.get("id", 0))
    msgs = msgs[-MAX_HISTORY:]
    raw = used + sum(estimate_tokens(m.get("content") or "") for m in msgs)
    if should_compress(raw, limit):
        comp = compress(msgs)
    else:
        comp = {"kept": msgs[-20:], "summary_tokens": 0, "dropped": 0}
    for m in comp["kept"]:
        used += estimate_tokens(m.get("content") or "")
    used += int(comp.get("summary_tokens") or 0)
    tail = comp["kept"] or msgs
    if tail:
        ctx = tail[-1].get("context_json")
        if isinstance(ctx, str):
            try:
                ctx = json.loads(ctx or "{}")
            except (TypeError, ValueError):
                ctx = {}
        if isinstance(ctx, dict):
            used += estimate_tokens(ctx.get("context") or "")
    return _shape(used, limit, model, "estimate",
                  {"compressed": bool(comp.get("dropped")),
                   "dropped": int(comp.get("dropped") or 0)})


def from_api(usage_data, model=None):
    """用模型返回的真实 prompt_tokens 生成展示数据；没有用量时返回 None。"""
    used = int((usage_data or {}).get("prompt_tokens") or 0)
    if not used:
        return None
    return _shape(used, context_window(model), model, "api")
