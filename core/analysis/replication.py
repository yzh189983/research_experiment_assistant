"""第二十版 H6：多种子重复（同配置、不同 seed、立刻重复 N 次并汇总）。

边界写死在这里，页面与报告都照抄：
- 只能复制本应用创建的原生 run（source='native'）；
- 同一数据、同一主机、只换 seed ⇒ 只能估「种子方差」，不能替代独立复现；
- 样本 < 3 不给区间，只列原始值；
- 只给离散度与「差值是否落在种子噪声内」，不自动写成「显著提升」。
"""
import json
import math
import random

from core import db

DEFAULT_N = 3
MAX_N = 9
MIN_CI_N = 3
# 95% 双侧 t 分布分位数（df = n-1），n 最多 9 所以表只到 df=8
T95 = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571,
       6: 2.447, 7: 2.365, 8: 2.306, 9: 2.262}
METRIC_WORSE = "更差"


def normalize_n(value):
    try:
        n = int(value or DEFAULT_N)
    except (TypeError, ValueError):
        n = DEFAULT_N
    return max(2, min(MAX_N, n))


def seeds_for(n, policy="random", fixed=None):
    """生成 n 个不重复的 seed；fixed_list 时校验由调用方负责。"""
    if str(policy or "") == "fixed_list":
        seeds = []
        for x in (fixed or []):
            try:
                seeds.append(int(x))
            except (TypeError, ValueError):
                raise ValueError("seed 列表里有非整数")
        if len(seeds) != len(set(seeds)):
            raise ValueError("seed 列表里有重复值")
        if len(seeds) < n:
            raise ValueError("seed 列表数量少于重复次数")
        return seeds[:n]
    rnd = random.SystemRandom()
    out = set()
    while len(out) < n:
        out.add(rnd.randint(1, 2147483647))
    return sorted(out)


def metric_direction(project_id, name, experiment_id=0):
    try:
        from core.analysis import metric_defs
        d = metric_defs.direction(project_id, name, experiment_id=experiment_id, default="")
        if d in ("higher", "lower"):
            return d
    except Exception:
        pass
    return "higher"


def _run_values(run):
    """run 的每个指标取「最后一次值」，并带上最优值用于展示。"""
    try:
        rows = json.loads(run.get("metrics_json") or "[]")
    except Exception:
        rows = []
    out = {}
    for m in rows if isinstance(rows, list) else []:
        if not isinstance(m, dict) or not m.get("name"):
            continue
        out[str(m["name"])] = {"last": m.get("last"), "best": m.get("best"),
                               "points": m.get("points")}
    return out


def _stats(values):
    vals = [float(v) for v in values if v is not None]
    n = len(vals)
    if not n:
        return {"n": 0}
    mean = sum(vals) / n
    if n > 1:
        var = sum((v - mean) ** 2 for v in vals) / (n - 1)
        std = math.sqrt(var)
    else:
        std = 0.0
    out = {"n": n, "mean": round(mean, 6), "std": round(std, 6),
           "min": round(min(vals), 6), "max": round(max(vals), 6),
           "values": [round(v, 6) for v in vals]}
    if n >= MIN_CI_N:
        t = T95.get(n - 1, 1.96)
        half = t * std / math.sqrt(n)
        out["ci95"] = [round(mean - half, 6), round(mean + half, 6)]
        out["ci_method"] = "t 分布（近似）" if n < 5 else "t 分布"
    else:
        out["ci95"] = None
        out["ci_method"] = ""
        out["note"] = "样本 < %d，不给区间，只列原始值" % MIN_CI_N
    return out


def batch_runs(batch_id):
    return [dict(r) for r in db.q(
        "SELECT * FROM runs WHERE batch_id=? ORDER BY id", (int(batch_id),))]


def summary(batch_id):
    """聚合一个复制批次：逐次结果 + 每个指标的 n / 均值 / 标准差 / 区间。"""
    batch = db.get_run_batch(batch_id)
    if not batch:
        return None
    runs = batch_runs(batch_id)
    seed_of = {}
    for r in runs:
        try:
            seed_of[int(r["id"])] = json.loads(r.get("env_json") or "{}").get("seed")
        except Exception:
            seed_of[int(r["id"])] = None
    rows = []
    per_metric = {}
    for r in runs:
        vals = _run_values(r)
        rows.append({
            "run_id": int(r["id"]), "status": r.get("status"),
            "seed": seed_of.get(int(r["id"])),
            "started_at": r.get("started_at"), "finished_at": r.get("finished_at"),
            "exit_code": r.get("exit_code"),
            "metrics": {k: v.get("last") for k, v in vals.items()},
        })
        if r.get("status") != "finished":
            continue
        for name, v in vals.items():
            per_metric.setdefault(name, []).append(v.get("last"))
    metrics = {}
    exp = db.q1("SELECT * FROM experiments WHERE id=?",
                (int(batch.get("experiment_id") or 0),)) or {}
    pid = int(exp.get("project_id") or 0)
    for name, values in per_metric.items():
        st = _stats(values)
        st["direction"] = metric_direction(pid, name, int(exp.get("id") or 0))
        metrics[name] = st
    source = db.get_run(int(batch.get("source_run_id") or 0)) if batch.get("source_run_id") else None
    return {
        "batch_id": int(batch_id),
        "experiment_id": int(batch.get("experiment_id") or 0),
        "kind": batch.get("kind"),
        "n": int(batch.get("n") or len(runs)),
        "seed_policy": batch.get("seed_policy") or "random",
        "source_run_id": int((source or {}).get("id") or 0),
        "source_metrics": (_run_values(source) if source else {}),
        "runs": rows,
        "metrics": metrics,
        "finished_n": sum(1 for r in rows if r.get("status") == "finished"),
        "note": ("同一数据、同一主机、只换 seed，只能估「种子方差」，"
                 "不能替代独立复现。"),
    }


def compare_to_baseline(batch_id, baseline_run_id):
    """把重复组与对照 run 比：差值、种子噪声、差值是否落在噪声内。

    落在噪声内就标「不结论」，不硬写提升。
    """
    data = summary(batch_id)
    base = db.get_run(int(baseline_run_id)) if baseline_run_id else None
    if not data or not base:
        return {"ok": False, "reason": "找不到重复组或对照 run"}
    base_vals = _run_values(base)
    items = []
    for name, st in (data.get("metrics") or {}).items():
        if not st.get("n") or name not in base_vals:
            continue
        b = base_vals[name].get("last")
        if b is None:
            continue
        diff = float(st["mean"]) - float(b)
        noise = float(st.get("std") or 0)
        direction = st.get("direction") or "higher"
        better = diff > 0 if direction == "higher" else diff < 0
        within = abs(diff) <= noise
        if within:
            verdict, text = "inconclusive", "差值落在种子噪声内，不结论"
        elif better:
            verdict, text = "better", "差值超出种子噪声，方向更好"
        else:
            verdict, text = "worse", "差值超出种子噪声，方向更差"
        items.append({
            "metric": name, "baseline": float(b), "mean": st["mean"],
            "diff": round(diff, 6), "noise_std": noise,
            "ci95": st.get("ci95"), "within_noise": within,
            "direction": direction, "verdict": verdict, "text": text,
        })
    return {
        "ok": True, "batch_id": int(batch_id),
        "baseline_run_id": int(baseline_run_id),
        "baseline_experiment_id": int(base.get("experiment_id") or 0),
        "items": items,
        "note": ("差值 = 重复组均值 − 对照值；种子噪声 = 重复组标准差。"
                 "判断只作辅助，采纳与否由人决定。"),
    }


def report_section(experiment_id):
    """报告里的「重复与不确定性」：只列已跑完的复制批次。"""
    batches = [dict(r) for r in db.q(
        "SELECT * FROM run_batches WHERE experiment_id=? AND kind='replication' "
        "ORDER BY id DESC LIMIT 10", (int(experiment_id),))]
    out = []
    for b in batches:
        data = summary(int(b["id"]))
        if not data or not data.get("finished_n"):
            continue
        out.append({
            "batch_id": data["batch_id"],
            "n": data["n"], "finished_n": data["finished_n"],
            "seed_policy": data["seed_policy"],
            "metrics": {k: {kk: v.get(kk) for kk in
                            ("n", "mean", "std", "ci95", "min", "max", "direction")}
                        for k, v in (data.get("metrics") or {}).items()},
            "note": data["note"],
        })
    return out
