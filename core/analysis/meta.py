"""N7 跨实验 meta：把 k≥2 个实验的同一对比合并成一个效应量。

口径：

- 每个实验各算一个 Cohen's d（A 相对 B），方差按
  ``var(d) = (n1+n2)/(n1·n2) + d²/(2(n1+n2))`` 估；
- 按 1/var 固定效应加权，给 95% CI 与 I²（异质性）；
- 合并前强制走 ``comparability.compare_groups``：不可比就 409 + 差异因素，
  不给合并数字；
- 只合并「做过」的实验，不外推到没做过的配置；不写库、不改任何 run。
"""
import math

from core import db
from core.analysis import comparability, stats

MIN_EXPERIMENTS = 2
MIN_GROUP_RUNS = 2


def _load(raw, default):
    import json
    if isinstance(raw, (dict, list)):
        return raw
    try:
        val = json.loads(raw or "")
    except (TypeError, ValueError):
        return default
    return val if isinstance(val, type(default)) else default


def _entries(raw):
    """组定义既支持单个 {experiment_id, run_ids}，也支持它们的列表。"""
    if isinstance(raw, dict):
        raw = [raw]
    out = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        try:
            eid = int(item.get("experiment_id") or 0)
        except (TypeError, ValueError):
            continue
        if not eid:
            continue
        ids = set()
        for rid in item.get("run_ids") or []:
            try:
                ids.add(int(rid))
            except (TypeError, ValueError):
                continue
        out.append({"experiment_id": eid, "run_ids": ids})
    return out


def _mean(values):
    return sum(values) / float(len(values)) if values else None


def _sd(values):
    n = len(values)
    if n < 2:
        return 0.0
    mean = sum(values) / float(n)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / float(n - 1))


def _variance(d, n1, n2):
    return (n1 + n2) / float(n1 * n2) + (d * d) / float(2 * (n1 + n2))


def _interpret(d):
    size = abs(d)
    if size < 0.2:
        return "可忽略"
    if size < 0.5:
        return "小"
    if size < 0.8:
        return "中"
    return "大"


def merge(project_id, metric, groups, direction="higher", uid=None):
    """返回 {ok, status, ...}；调用方直接把 status 当 HTTP 码用。"""
    pid = int(project_id)
    a_entries = _entries((groups or {}).get("A"))
    b_entries = _entries((groups or {}).get("B"))
    exps = {e["experiment_id"] for e in a_entries} | {e["experiment_id"] for e in b_entries}
    if not a_entries or not b_entries:
        return {"status": 400, "error": "A 组和 B 组都需要至少 1 个实验"}
    if len(exps) < MIN_EXPERIMENTS:
        return {"status": 400,
                "error": "合并至少需要 2 个实验（k=1 时请直接看单实验统计）"}

    meta = {}
    for eid in exps:
        exp = db.get_experiment(eid, uid=uid) or {}
        if int(exp.get("project_id") or 0) != pid:
            return {"status": 400, "error": "实验 #%d 不属于这个项目" % eid}
        meta[eid] = {"id": eid, "title": exp.get("title") or ("#%d" % eid)}

    def _runs(entries):
        out = []
        for entry in entries:
            wanted = entry["run_ids"]
            for run in db.list_runs(entry["experiment_id"], uid=uid):
                if not wanted or int(run["id"]) in wanted:
                    out.append(run)
        return out

    runs_a, runs_b = _runs(a_entries), _runs(b_entries)
    if not metric:
        counts = {}
        for run in runs_a + runs_b:
            for item in _load(run.get("metrics_json"), []):
                if isinstance(item, dict) and item.get("name"):
                    counts[str(item["name"])] = counts.get(str(item["name"]), 0) + 1
        metric = max(counts, key=counts.get) if counts else ""
    if not metric:
        return {"status": 400, "error": "没有指定指标，也找不到可用的指标名"}

    comp = comparability.compare_groups({"A": runs_a, "B": runs_b})
    if not comp["comparable"]:
        return {"status": 409, "error": "这些实验之间不可比，先处理差异再合并",
                "comparability": comp, "metric": metric,
                "experiments": list(meta.values())}

    higher = str(direction or "higher") != "lower"
    per_exp, skipped = [], []
    for eid, info in sorted(meta.items()):
        a = stats.metric_values(metric, [r for r in runs_a if r["experiment_id"] == eid])
        b = stats.metric_values(metric, [r for r in runs_b if r["experiment_id"] == eid])
        if len(a) < MIN_GROUP_RUNS or len(b) < MIN_GROUP_RUNS:
            skipped.append({"id": eid, "title": info["title"],
                            "reason": "样本不足（A=%d / B=%d，至少各 %d）"
                                      % (len(a), len(b), MIN_GROUP_RUNS)})
            continue
        d = stats.cohen_d(a, b)
        if abs(d) < 1e-12:
            skipped.append({"id": eid, "title": info["title"],
                            "reason": "两组都没有波动（标准差为 0），算不出效应量"})
            continue
        if not higher:
            d = -d
        var = _variance(d, len(a), len(b))
        per_exp.append({
            "id": eid, "title": info["title"],
            "n_a": len(a), "n_b": len(b),
            "mean_a": _mean(a), "mean_b": _mean(b),
            "sd_a": _sd(a), "sd_b": _sd(b),
            "d": d, "var": var, "weight": 1.0 / var if var > 0 else 0.0,
        })

    k = len(per_exp)
    if k < MIN_EXPERIMENTS:
        return {"status": 200, "available": False, "metric": metric, "k": k,
                "experiments": per_exp, "skipped": skipped,
                "comparability": comp,
                "reason": "只有 %d 个实验给出了可用效应量，还不能合并" % k}

    total_w = sum(x["weight"] for x in per_exp)
    if total_w <= 0:
        return {"status": 200, "available": False, "metric": metric, "k": k,
                "experiments": per_exp, "skipped": skipped,
                "comparability": comp, "reason": "权重全部为 0，无法合并"}
    d_pool = sum(x["weight"] * x["d"] for x in per_exp) / total_w
    se = math.sqrt(1.0 / total_w)
    q = sum(x["weight"] * (x["d"] - d_pool) ** 2 for x in per_exp)
    i2 = max(0.0, (q - (k - 1)) / q) if q > 0 else 0.0
    for x in per_exp:
        x["weight_pct"] = x["weight"] / total_w
    better = "A" if d_pool > 0 else "B"
    summary = ("%d 个实验合并 d=%.2f（95%% CI %.2f~%.2f），%s"
               % (k, d_pool, d_pool - 1.96 * se, d_pool + 1.96 * se,
                  "A 组更好" if better == "A" else "B 组更好"))
    if d_pool == 0:
        summary = "%d 个实验合并 d=0，两组没有差别" % k
    return {
        "status": 200, "available": True, "metric": metric,
        "direction": "higher" if higher else "lower",
        "k": k, "d": d_pool, "se": se,
        "ci": [d_pool - 1.96 * se, d_pool + 1.96 * se],
        "q": q, "i2": i2, "method": "fixed-effect",
        "interpretation": _interpret(d_pool),
        "better": better if d_pool != 0 else "",
        "experiments": per_exp, "skipped": skipped,
        "comparability": comp,
        "summary": summary,
        "note": "只合并做过这组对比的实验，不外推到没做过的配置；I² 偏高说明实验间差异大。",
    }
