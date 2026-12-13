"""N1 假设台账：把模板里的一句假设，变成可裁决的一行。

设计约束（见第十三版文档 N1）：

- **只给建议**：自动裁决产出 `suggestion`，不写 `status`；用户点「采纳」才落 final 并写审计。
- **threshold 模式**：最近一次 finished run 的该指标末值 vs 阈值，n=1 时标注「单次运行」。
- **baseline 模式**：把已完成的 run 按 id 前后对半作为对照/最近两组（与叠加图速看口径一致），
  调 `stats.compare_groups`；`p > 0.05` 一律「证据不足」，绝不因为方向对就判支持。
- 样本不足时明确说原因，不猜。
"""
from core import db
from core.analysis import stats

STATUS_TEXT = {
    "pending": "待判定",
    "supported": "支持",
    "rejected": "不支持",
    "inconclusive": "证据不足",
}
SUGGEST_TEXT = {
    "supported": "建议：支持",
    "rejected": "建议：不支持",
    "inconclusive": "证据不足",
}
MIN_PAIR_RUNS = 4          # 对半分需要每组 ≥2


def _p_text(p):
    """p 值展示：t 检验在极端差异下会下溢成 0.0，不能当「1.000」抹掉。

    带上比较符号（`=0.032` / `<0.001`），调用处写成 `p%s` 才不会出现 `p=<0.001`。
    """
    if p is None:
        return "不可用"
    p = float(p)
    return "<0.001" if p < 0.001 else "=%.3f" % p


def _finished(runs):
    rows = [r for r in (runs or []) if str(r.get("status") or "") == "finished"]
    return sorted(rows, key=lambda r: int(r.get("id") or 0))


def _split(runs):
    """对照 / 最近两组；样本不足返回 None。

    优先按批次分组（同一批里换参数才叫对照），批次不足时退回「按 id 前后对半」，
    与叠加图「速看」口径一致。
    """
    rows = _finished(runs)
    if len(rows) < MIN_PAIR_RUNS:
        return None
    groups = {}
    for r in rows:
        bid = int(r.get("batch_id") or 0)
        if bid:
            groups.setdefault(bid, []).append(r)
    usable = [g for g in groups.values() if len(g) >= 2]
    if len(usable) >= 2:
        usable.sort(key=lambda g: int(g[0]["id"]))
        return usable[0], usable[-1]
    mid = len(rows) // 2
    return rows[:mid], rows[mid:]


def _cmp(metric, runs, aggregate="last"):
    return stats.metric_values(metric, runs, aggregate=aggregate)


def evaluate(hyp, runs):
    """给一条假设算「建议判定」，不改库。返回带 evaluation 字段的副本。"""
    out = dict(hyp or {})
    metric = str(out.get("metric") or "").strip()
    direction = "lower" if str(out.get("direction") or "") == "lower" else "higher"
    compare_to = str(out.get("compare_to") or "threshold")
    thr = out.get("threshold")
    out.update({"suggestion": None, "reason": "", "n": 0,
                "value": None, "target": None, "p": None})
    if not metric:
        out["reason"] = "未设指标"
        return out
    finished = _finished(runs)
    if not finished:
        out["reason"] = "还没有完成的运行"
        return out

    if compare_to == "threshold":
        if thr is None or thr == "":
            out["reason"] = "未设阈值"
            return out
        vals = _cmp(metric, finished)
        if not vals:
            out["reason"] = "最近的运行里没有该指标"
            return out
        value, target = float(vals[-1]), float(thr)
        out.update({"n": len(vals), "value": round(value, 6), "target": round(target, 6)})
        hit = value >= target if direction == "higher" else value <= target
        out["suggestion"] = "supported" if hit else "rejected"
        if hit:
            sign = "≥" if direction == "higher" else "≤"
        else:
            sign = "<" if direction == "higher" else ">"
        out["reason"] = "最近一次运行 %.4g %s阈值 %.4g" % (value, sign, target)
        if len(finished) == 1:
            out["reason"] += "（仅 1 次运行）"
        return out

    # baseline：对照 run 组 vs 最近 run 组
    pair = _split(finished)
    if not pair:
        out["reason"] = "样本量不足（至少 %d 次已完成运行才能对半分对照）" % MIN_PAIR_RUNS
        out["n"] = len(finished)
        return out
    control, treatment = pair
    res = stats.compare_groups(metric, treatment, control)
    out["n"] = len(finished)
    if not res.get("ok"):
        out["reason"] = res.get("reason") or "组间比较不可用"
        return out
    p_t = res.get("p_t")
    out["p"] = p_t
    out["value"] = res.get("mean_a")
    out["target"] = res.get("mean_b")
    diff = float(res.get("mean_a") or 0) - float(res.get("mean_b") or 0)
    if not res.get("significant"):
        out["suggestion"] = "inconclusive"
        out["reason"] = "组间差异不显著（p%s，n=%d vs %d）" % (
            _p_text(p_t), res.get("n_a"), res.get("n_b"))
        return out
    better = diff >= 0 if direction == "higher" else diff <= 0
    out["suggestion"] = "supported" if better else "rejected"
    out["reason"] = "组间差异显著（p%s），且方向%s" % (
        _p_text(p_t), "一致" if better else "相反")
    return out


def attach(experiment_id, runs=None, uid=None):
    """读库 + 评估，返回给前端/页面的完整列表（含计数摘要）。

    ``uid`` 决定 ``db.list_runs`` 的权限过滤；不传时回落成实验所有者
    （直接查 user_id，不走权限过滤），避免内部调用被当成 admin(1) 而取不到 run。
    鉴权仍由调用方负责（路由里先 own_exp_or_404）。
    """
    hyps = db.list_hypotheses(experiment_id)
    if runs is None:
        if uid is None:
            row = db.q1("SELECT user_id FROM experiments WHERE id=?", (int(experiment_id),))
            uid = (row or {}).get("user_id")
        runs = db.list_runs(experiment_id, uid=uid)
    # E4：假设没写方向时，用指标字典里登记的方向；未登记仍按原来的 higher 处理
    try:
        from core.analysis import metric_defs
        exp = db.get_experiment(int(experiment_id)) or {}
        pid = exp.get("project_id") or 0
        for h in hyps:
            if not (h.get("direction") or "").strip() and h.get("metric"):
                h["direction"] = metric_defs.direction(
                    pid, h["metric"], experiment_id=int(experiment_id),
                    default="higher")
    except Exception:
        pass
    items = [evaluate(h, runs) for h in hyps]
    counts = {"total": len(items), "supported": 0,
              "rejected": 0, "inconclusive": 0, "pending": 0, "suggested": 0}
    for it in items:
        key = str(it.get("status") or "pending")
        counts[key] = counts.get(key, 0) + 1
        if it.get("suggestion"):
            counts["suggested"] += 1
    return {"items": items, "counts": counts,
            "status_text": STATUS_TEXT, "suggest_text": SUGGEST_TEXT}


def decide(hid, status, uid=None, note=""):
    """采纳/改判：写 status + 判定人与时间，并记审计。返回更新后的假设。"""
    if status not in STATUS_TEXT:
        return None, "状态不合法"
    hyp = db.get_hypothesis(hid)
    if not hyp:
        return None, "假设不存在"
    fields = {"status": status, "decided_by": int(uid or 0), "decided_at": db.now()}
    if note:
        fields["note"] = str(note)[:500]
    db.update_hypothesis(hid, uid=uid, **fields)
    db.add_audit(int(hyp["experiment_id"]), "hypothesis",
                 "判定假设为「%s」" % STATUS_TEXT[status],
                 detail=str(hyp.get("text") or "")[:200],
                 decision=status, uid=uid)
    return db.get_hypothesis(hid), ""
