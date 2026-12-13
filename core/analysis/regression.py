"""E1 回归看护：基线 run 与新回归 run 的对比判定。

只做纯计算，不写库、不发通知；调度与通知在 `web/loops.py`。

判定顺序（与文档一致）：
1. 先 `comparability.compare()` 判「还能不能比」；
2. 不能比 → `incomparable`，并列出变的是数据、环境还是代码；
3. 能比 → 按基线判据与容差给 `pass / improved / regressed` 三态。
"""
import json
import time

from core.analysis import comparability

# 容差默认按绝对值；想按相对值就在 tolerance_json 里给 {"metric": {"tol": 0.01, "rel": true}}
_DEFAULT_TOL = 0.0


def next_run_at(cadence, base_ts=None):
    """daily = 24h，weekly = 7d；只支持两档，不做 cron。"""
    base = float(base_ts or time.time())
    return base + (86400.0 if str(cadence) == "daily" else 7 * 86400.0)


def _load(raw, default):
    try:
        val = json.loads(raw or "")
        return val if isinstance(val, type(default)) else default
    except Exception:
        return default


def _metric_points(run):
    """从 metrics 表取每个指标的最后一点；也兼容 summary_json 里的 metrics_stats。"""
    from core import db
    out = {}
    try:
        rows = db.q("SELECT name, value, step FROM metrics WHERE run_id=? ORDER BY id",
                    (int(run.get("id") or 0),))
        for r in rows:
            out[str(r["name"])] = float(r["value"])
    except Exception:
        pass
    if not out:
        summary = _load(run.get("summary_json"), {})
        for m in (summary.get("metrics_stats") or []):
            name = m.get("name")
            val = m.get("last", m.get("best"))
            try:
                out[str(name)] = float(val)
            except (TypeError, ValueError):
                continue
    return out


def _tol_for(tolerance, name):
    tolerance = tolerance or {}
    entry = tolerance.get(name)
    if entry is None:
        entry = tolerance.get("__default__")
    if isinstance(entry, dict):
        try:
            return float(entry.get("tol") if entry.get("tol") is not None
                         else entry.get("value") or 0), bool(entry.get("rel"))
        except (TypeError, ValueError):
            return _DEFAULT_TOL, False
    try:
        return float(entry or 0), False
    except (TypeError, ValueError):
        return _DEFAULT_TOL, False


def _direction(exp, name):
    try:
        from core.analysis import metric_defs
        return metric_defs.direction(exp.get("project_id") or 0, name,
                                     experiment_id=int(exp.get("id") or 0),
                                     default="higher")
    except Exception:
        return "higher"


def material_changes(comp):
    """把不可比因子归到 数据 / 环境 / 代码 三类，给通知一句人话。"""
    changes = []
    for f in (comp.get("factors") or []):
        if f.get("ok") or f.get("severity") not in ("blocker", "warn"):
            continue
        key = str(f.get("key") or "")
        label = f.get("label") or key
        if key.startswith("dataset:"):
            kind = "数据"
        elif key in ("python", "torch", "cuda", "gpu"):
            kind = "环境"
        elif key in ("git_sha", "param", "criteria"):
            kind = "代码"
        else:
            kind = "材料"
        changes.append({"kind": kind, "label": label, "why": f.get("why") or ""})
    return changes


def evaluate(baseline_run, new_run, tolerance=None, exp=None):
    """返回 {status, summary, metrics, changes, comparable}。"""
    exp = exp or {}
    if not baseline_run or not new_run:
        return {"status": "incomparable", "summary": "基线或回归 run 不存在",
                "metrics": [], "changes": [], "comparable": False}
    comp = comparability.compare([baseline_run, new_run])
    changes = material_changes(comp)
    if comp.get("level") == "blocker" or not comp.get("comparable", True):
        return {
            "status": "incomparable", "comparable": False,
            "summary": "材料已变，不可直接比较：" + "；".join(
                c["label"] for c in changes[:4]) if changes else "材料已变，不可直接比较",
            "changes": changes,
            "factors": comp.get("factors") or [],
            "metrics": [],
            "baseline_run_id": int(baseline_run.get("id") or 0),
            "new_run_id": int(new_run.get("id") or 0),
        }
    base_pts = _metric_points(baseline_run)
    new_pts = _metric_points(new_run)
    common = sorted(set(base_pts) & set(new_pts))
    metrics = []
    regressed, improved = [], []
    for name in common:
        b, n = base_pts[name], new_pts[name]
        tol, rel = _tol_for(tolerance, name)
        direction = _direction(exp, name)
        delta = n - b
        limit = abs(tol) * (abs(b) if rel else 1.0)
        if abs(delta) <= limit:
            status = "pass"
        elif (delta > 0) == (direction != "lower"):
            status = "improved"
            improved.append(name)
        else:
            status = "regressed"
            regressed.append(name)
        metrics.append({
            "name": name, "baseline": b, "new": n, "delta": round(delta, 6),
            "direction": direction, "tolerance": tol, "relative": rel,
            "status": status,
        })
    if not metrics:
        return {
            "status": "incomparable", "comparable": True,
            "summary": "两次 run 没有共同指标，无法判断回归",
            "changes": changes, "metrics": [],
            "baseline_run_id": int(baseline_run.get("id") or 0),
            "new_run_id": int(new_run.get("id") or 0),
        }
    if regressed:
        status = "regressed"
        summary = "有 %d 个指标退化：%s" % (len(regressed), "、".join(regressed[:5]))
    elif improved:
        status = "improved"
        summary = "有 %d 个指标改善：%s" % (len(improved), "、".join(improved[:5]))
    else:
        status = "pass"
        summary = "各项指标都在容差内，没有回归"
    return {
        "status": status, "comparable": True, "summary": summary,
        "changes": changes, "metrics": metrics,
        "factors": comp.get("factors") or [],
        "baseline_run_id": int(baseline_run.get("id") or 0),
        "new_run_id": int(new_run.get("id") or 0),
    }
