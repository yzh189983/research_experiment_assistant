"""N4 参数敏感性：哪个参数在起作用、下一轮往哪个区间收缩。

只做**探索性相关**：

- 数值参数与指标算 Spearman 秩相关（有并列时取平均秩）；
- 分类参数给各取值的均值 ± 标准差与样本数；
- 数值参数按分位切 3 箱，给「最优区间」；
- 样本不足（run < 6，或某参数只有 1 个取值）时只标「样本不足」，不给区间、不进建议。

不输出 p 值，不做因果解释，也不自动提交任何运行。
"""
import json
import math
import re

from core import db

MIN_RUNS = 6
MIN_LEVELS = 2
BINS = 3
POINTS_PER_PARAM = 3
MAX_SUGGESTIONS = 9
NUMERIC_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")


def _load(raw, default):
    if isinstance(raw, (list, dict)):
        return raw
    try:
        val = json.loads(raw or "")
    except (TypeError, ValueError):
        return default
    return val if isinstance(val, type(default)) else default


def _as_number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and NUMERIC_RE.match(value.strip()):
        return float(value.strip())
    return None


def _num_out(value):
    """建议矩阵里的数字：整数值不显示小数尾巴。"""
    out = round(float(value), 8)
    return int(out) if abs(out - round(out)) < 1e-12 else out


def _run_metric(run, metric):
    for item in _load(run.get("metrics_json"), []):
        if not isinstance(item, dict) or item.get("name") != metric:
            continue
        for key in ("last", "value", "best"):
            try:
                return float(item[key])
            except (KeyError, TypeError, ValueError):
                continue
    return None


def _metric_names(runs):
    counts = {}
    for run in runs:
        for item in _load(run.get("metrics_json"), []):
            if isinstance(item, dict) and item.get("name"):
                counts[str(item["name"])] = counts.get(str(item["name"]), 0) + 1
    return counts


def _ranks(values):
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def _pearson(x, y):
    n = len(x)
    mx, my = sum(x) / n, sum(y) / n
    sx = math.sqrt(sum((a - mx) ** 2 for a in x))
    sy = math.sqrt(sum((b - my) ** 2 for b in y))
    if sx == 0 or sy == 0:
        return None
    return sum((a - mx) * (b - my) for a, b in zip(x, y)) / (sx * sy)


def spearman(xs, ys):
    """秩相关 ρ；任一列没有波动时返回 None（不是 0）。"""
    if len(xs) < MIN_LEVELS:
        return None
    return _pearson(_ranks(xs), _ranks(ys))


def _mean_std(values):
    n = len(values)
    mean = sum(values) / n
    if n < 2:
        return mean, 0.0
    var = sum((v - mean) ** 2 for v in values) / (n - 1)
    return mean, math.sqrt(var)


def _bins(pairs):
    """按参数值分位切 3 箱；取值不足 3 个就一值一箱。"""
    ordered = sorted(pairs, key=lambda p: p[0])
    uniq = sorted({p[0] for p in ordered})
    k = min(BINS, len(uniq))
    out = []
    for idx in range(k):
        chunk = [p for i, p in enumerate(ordered)
                 if min(idx * len(ordered) // k, len(ordered) - 1)
                 <= i < (idx + 1) * len(ordered) // k]
        if not chunk:
            continue
        vals = [p[1] for p in chunk]
        lo, hi = min(p[0] for p in chunk), max(p[0] for p in chunk)
        mean, std = _mean_std(vals)
        out.append({"range": [_num_out(lo), _num_out(hi)],
                    "lo": lo, "hi": hi, "n": len(chunk),
                    "mean": mean, "std": std})
    return out


_SEED_KEYS = {"seed", "seeds", "random_seed", "seed_num"}


def _is_seed(name):
    key = str(name or "").strip().lower()
    return key in _SEED_KEYS or key.startswith("seed")


def _param_values(run):
    params = _load(run.get("params_json"), {})
    return params if isinstance(params, dict) else {}


def _criteria_metric(experiment_id):
    """实验锁定的判据里第一个指标 = 这个实验「主看什么」。"""
    row = db.q1("SELECT criteria_json FROM experiments WHERE id=?", (int(experiment_id),))
    try:
        crit = _load((row or {}).get("criteria_json"), {})
    except Exception:
        return ""
    for key in ("success", "failure"):
        for item in crit.get(key) or []:
            if isinstance(item, dict) and item.get("metric"):
                return str(item["metric"])
    return ""


def build(experiment_id, metric="", direction="higher", uid=None):
    """返回敏感性排行 + 建议网格；样本不足时 ``available=False`` 并说明。"""
    if uid is None:      # 内部调用回落成实验所有者，鉴权由路由负责
        row = db.q1("SELECT user_id FROM experiments WHERE id=?", (int(experiment_id),))
        uid = (row or {}).get("user_id")
    runs = [r for r in db.list_runs(experiment_id, uid=uid)
            if r.get("status") == "finished"]
    metric = str(metric or "").strip()
    if not metric:
        # 优先实验判据里的主指标，避免「平票取第一个」拿到 train/loss
        metric = _criteria_metric(experiment_id)
    if not metric:
        names = _metric_names(runs)
        metric = max(names, key=names.get) if names else ""
    if not metric:
        return {"available": False, "reason": "实验还没有可分析的指标", "n": 0,
                "params": [], "suggested_matrix": None}
    points = []
    for run in runs:
        value = _run_metric(run, metric)
        if value is None:
            continue
        points.append((_param_values(run), value))
    n = len(points)
    if n < MIN_RUNS:
        return {"available": False, "metric": metric, "n": n, "params": [],
                "suggested_matrix": None,
                "reason": "先跑 %d 组以上再看（当前 %d 组）" % (MIN_RUNS, n)}

    higher = str(direction or "higher") != "lower"
    # seed 是重复运行维度，不是可调参数——放进来会让「最优区间」变成挑种子
    names = sorted({key for params, _ in points for key in params
                    if not _is_seed(key)})
    params_out = []
    for name in names:
        rows = [(params.get(name), value) for params, value in points
                if params.get(name) not in (None, "")]
        if len(rows) < MIN_LEVELS:
            continue
        nums = [(_as_number(v), y) for v, y in rows]
        numeric = all(x is not None for x, _ in nums)
        if numeric:
            xs = [x for x, _ in nums]
            ys = [y for _, y in nums]
            rho = spearman(xs, ys)
            bins = _bins(nums)
            if not bins:
                continue
            best = (max if higher else min)(bins, key=lambda b: b["mean"])
            item = {
                "name": name, "kind": "numeric", "n": len(rows), "rho": rho,
                "insufficient": len(bins) < MIN_LEVELS,
                "best_range": [best["range"][0], best["range"][1]],
                "best_mean": best["mean"], "best_n": best["n"],
                "bins": [{"range": b["range"], "n": b["n"],
                          "mean": b["mean"], "std": b["std"]} for b in bins],
                "_lo": best["lo"], "_hi": best["hi"],
            }
        else:
            groups = {}
            for value, y in rows:
                groups.setdefault(str(value), []).append(y)
            items = []
            for value, ys in groups.items():
                mean, std = _mean_std(ys)
                items.append({"value": value, "n": len(ys), "mean": mean, "std": std})
            items.sort(key=lambda g: -g["mean"] if higher else g["mean"])
            item = {"name": name, "kind": "categorical", "n": len(rows), "rho": None,
                    "insufficient": len(groups) < MIN_LEVELS, "groups": items,
                    "_lo": None, "_hi": None}
        params_out.append(item)

    params_out.sort(key=lambda p: -abs(p["rho"]) if p["rho"] is not None else -1)
    usable = [p for p in params_out
              if p["kind"] == "numeric" and not p["insufficient"] and p["rho"] is not None]
    suggested, note = None, ""
    if not usable:
        flat = [p["name"] for p in params_out if p.get("insufficient")]
        if flat:
            note = ("参数取值太单一（%s 每个都只有 1 个取值），补跑不同取值后再看趋势"
                    % "、".join(flat[:3]))
        else:
            note = "没有足够的数值参数可以给下一轮建议（分类参数只看各取值均值）"
    else:
        top = usable[:2]
        grid = {}
        for p in top:
            lo, hi = p["_lo"], p["_hi"]
            if hi <= lo:
                pts = [lo]
            else:
                pts = sorted({_num_out(lo + (hi - lo) * i / (POINTS_PER_PARAM - 1))
                              for i in range(POINTS_PER_PARAM)})
            grid[p["name"]] = pts
        combos = [{}]
        for name, pts in grid.items():
            combos = [dict(c, **{name: v}) for c in combos for v in pts]
        existing = [{k: _as_number(v) for k, v in params.items()} for params, _ in points]

        def _taken(combo):
            for old in existing:
                if all(old.get(key) is not None and abs(old[key] - val) < 1e-12
                       for key, val in combo.items()):
                    return True
            return False

        fresh = [c for c in combos[:MAX_SUGGESTIONS] if not _taken(c)]
        if fresh:
            suggested = {name: grid[name] for name in grid}
            note = ("建议网格取 ρ 绝对值最大的参数的最优区间，各取 %d 点（最多 %d 组）；"
                    "只填批量表单，不会自动提交" % (POINTS_PER_PARAM, MAX_SUGGESTIONS))
        else:
            note = "建议出来的组合都已经跑过，可以换更细的区间或加新参数"

    for p in params_out:
        p.pop("_lo", None)
        p.pop("_hi", None)
    return {
        "available": True,
        "experiment_id": int(experiment_id),
        "metric": metric,
        "direction": "higher" if higher else "lower",
        "n": n,
        "aggregate": "last",
        "corrected": False,
        "note": "相关性，不是因果；不做自动调参。",
        "params": params_out,
        "suggested_matrix": suggested,
        "suggested_note": note,
    }
