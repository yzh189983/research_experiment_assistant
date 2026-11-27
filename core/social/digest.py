"""R7 本周进展摘要：把一周的实验数据压成一段可发送的文本。

三条硬约束：
1. 只输出聚合数字、指标名与结论标题，**不出现实验 id / 项目 id / 路径 / 主机**；
2. 生成即快照，发出去之后再改 run 状态不影响卡片内容；
3. 前端预览可删不可加——文本由后端一次生成，前端只能整段取舍。
"""
from __future__ import annotations

import json
import re
import time

from core.storage import db

MAX_TEXT = 8000
DEFAULT_DAYS = 7
METRIC_LIMIT = 3
CONCLUSION_LIMIT = 5
CAUSE_LIMIT = 3

# 摘要里不该出现的痕迹：绝对路径、内网地址、显式 id 串
_PATH_RE = re.compile(r"(?:/Users/|/home/|/root/|/mnt/|/data/|/var/|[A-Za-z]:\\)[^\s|，。；]*")
_IP_RE = re.compile(r"\b(?:10|127|192\.168|172\.(?:1[6-9]|2\d|3[01]))(?:\.\d{1,3}){2,3}\b")
_HOST_RE = re.compile(r"\b[a-z0-9][a-z0-9-]{2,}\.(?:local|lan|internal|cluster)\b", re.I)


def _loads(raw, default):
    try:
        value = json.loads(raw or "")
    except Exception:
        return default
    return value if isinstance(value, type(default)) else default


def _scrub(text: str) -> str:
    """剥掉路径 / 内网地址；剥不干净也只会是文本变短，不会带出隐私。"""
    text = _PATH_RE.sub("<路径已隐去>", str(text or ""))
    text = _IP_RE.sub("<地址已隐去>", text)
    text = _HOST_RE.sub("<主机已隐去>", text)
    return text


def _fmt_num(v) -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)[:24]
    if abs(f) >= 100:
        return "%.1f" % f
    if abs(f) >= 1:
        return "%.3f" % f
    return "%.4f" % f


def _delta(a, b) -> str:
    try:
        d = float(b) - float(a)
    except (TypeError, ValueError):
        return ""
    return ("+" if d >= 0 else "") + _fmt_num(round(d, 6))


def _window(days):
    try:
        days = int(days)
    except (TypeError, ValueError):
        days = DEFAULT_DAYS
    days = max(1, min(31, days))
    now = time.time()
    return days, now - days * 86400, now


def _runs_since(uid, since, now):
    return [dict(r) for r in db.q(
        """SELECT id, status, metrics_json, diagnosis_json, started_at, finished_at
           FROM runs
           WHERE user_id=?
             AND COALESCE(NULLIF(started_at,0), NULLIF(finished_at,0), 0) >= ?
             AND COALESCE(NULLIF(started_at,0), NULLIF(finished_at,0), 0) <= ?
           ORDER BY id""", (int(uid), float(since), float(now)))]


def _metric_shift(runs):
    """按 run 顺序取每个指标的首末值，只留变化最明显的 3 个。"""
    first, last = {}, {}
    for r in runs:
        for m in _loads(r.get("metrics_json"), []):
            if not isinstance(m, dict):
                continue
            name = str(m.get("name") or "").strip()[:32]
            value = m.get("value")
            if not name or value in (None, ""):
                continue
            if name not in first:
                first[name] = value
            last[name] = value
    out = []
    for name, a in first.items():
        b = last.get(name, a)
        d = _delta(a, b)
        if not d:
            continue
        try:
            weight = abs(float(b) - float(a))
        except (TypeError, ValueError):
            weight = 0
        out.append({"name": name, "from": _fmt_num(a), "to": _fmt_num(b),
                    "delta": d, "_w": weight})
    out.sort(key=lambda x: -x["_w"])
    for item in out:
        item.pop("_w", None)
    return out[:METRIC_LIMIT]


def _causes(runs):
    counts = {}
    for r in runs:
        if r.get("status") not in ("failed", "lost", "stopped"):
            continue
        diag = _loads(r.get("diagnosis_json"), {})
        cause = str((diag or {}).get("cause") or "").strip()[:40]
        if not cause:
            continue
        counts[cause] = counts.get(cause, 0) + 1
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:CAUSE_LIMIT]


def _conclusions(uid, since):
    rows = db.q(
        """SELECT title FROM conclusions
           WHERE user_id=? AND COALESCE(created_at,0)>=?
           ORDER BY id DESC LIMIT ?""",
        (int(uid), float(since), CONCLUSION_LIMIT))
    return [str(r["title"] or "").strip()[:80] for r in rows if str(r["title"] or "").strip()]


def _range_label(since, now):
    a = time.localtime(since)
    b = time.localtime(now)
    same_year = a.tm_year == b.tm_year
    left = "%02d-%02d" % (a.tm_mon, a.tm_mday)
    right = ("%02d-%02d" % (b.tm_mon, b.tm_mday)) if same_year else \
        "%d-%02d-%02d" % (b.tm_year, b.tm_mon, b.tm_mday)
    return left + " ~ " + right


def build(uid, days=DEFAULT_DAYS):
    """生成摘要文本与结构化数字；不落库，调用方决定怎么发。"""
    days, since, now = _window(days)
    runs = _runs_since(uid, since, now)
    total = len(runs)
    ok = sum(1 for r in runs if r.get("status") == "finished")
    bad = sum(1 for r in runs if r.get("status") in ("failed", "lost", "stopped"))
    pending = total - ok - bad
    rate = int(round(ok * 100.0 / total)) if total else 0
    metrics = _metric_shift(runs)
    conclusions = _conclusions(uid, since)
    causes = _causes(runs)

    lines = ["**本周进展 · %s**" % _range_label(since, now), ""]
    if total == 0:
        lines.append("- 这段时间没有新的运行记录。")
    else:
        seg = "- 运行 **%d** 次，成功 **%d** 次（%d%%）" % (total, ok, rate)
        if bad:
            seg += "，失败 %d 次" % bad
        if pending:
            seg += "，进行中 %d 次" % pending
        lines.append(seg)
        if metrics:
            lines.append("- 指标变化：" + " ｜ ".join(
                "%s %s → %s（%s）" % (m["name"], m["from"], m["to"], m["delta"])
                for m in metrics))
        if conclusions:
            lines.append("- 新增结论 %d 条：%s" % (len(conclusions), " ｜ ".join(conclusions)))
        if causes:
            lines.append("- 失败主要原因：" + "、".join(
                "%s ×%d" % (c, n) for c, n in causes))

    text = _scrub("\n".join(lines))[:MAX_TEXT]
    return {
        "days": days,
        "start": since,
        "end": now,
        "text": text,
        "stats": {
            "runs": total, "finished": ok, "failed": bad, "pending": pending,
            "success_rate": rate,
            "metrics": metrics,
            "conclusions": conclusions,
            "causes": [{"cause": c, "count": n} for c, n in causes],
        },
    }
