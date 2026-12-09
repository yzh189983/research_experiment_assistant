"""A4：统一的序列服务。

前端画图、报告出图、论文配图都从这里取数，避免三处各写一套 SQL。
每个点带 `metric_id`，图表上的点因此可以反查到 `metrics` 行，做证据溯源。
"""
import statistics

from core import db


def _points(rows, x, run_start):
    pts = []
    for r in rows:
        ts = float(r.get("ts") or 0)
        xx = (ts - run_start) if x == "wall" else r.get("step")
        try:
            xx = float(xx if xx is not None else 0)
            yy = float(r["value"])
        except (TypeError, ValueError):
            continue
        pts.append({"x": xx, "y": yy, "metric_id": r.get("id")})
    pts.sort(key=lambda p: p["x"])
    return pts


def _band(per_run, max_points=600):
    """按 step 对齐后求均值与 ±1 标准差（只有 ≥2 条曲线时才给带）。"""
    buckets = {}
    for pts in per_run.values():
        for p in pts:
            buckets.setdefault(p["x"], []).append(p["y"])
    if not buckets:
        return None
    xs = sorted(buckets)
    if len(xs) > max_points:
        step = max(1, len(xs) // max_points)
        xs = xs[::step]
    mean, lo, hi = [], [], []
    for x in xs:
        vals = buckets[x]
        mu = statistics.fmean(vals)
        sd = statistics.stdev(vals) if len(vals) > 1 else 0.0
        mean.append(round(mu, 6))
        lo.append(round(mu - sd, 6))
        hi.append(round(mu + sd, 6))
    return {"x": xs, "mean": mean, "lo": lo, "hi": hi, "n": len(per_run)}


def build(eid, metrics=None, run_ids=None, x="step", agg="mean", max_points=600):
    """返回 {x, metrics: [{name, runs: [{run_id, points}], band}]}。"""
    x = "wall" if x == "wall" else "step"
    want = {str(m).strip() for m in (metrics or []) if str(m).strip()}
    rids = {int(r) for r in (run_ids or [])}
    rows = db.metrics_long(int(eid))
    if want:
        rows = [r for r in rows if r["metric"] in want]
    if rids:
        rows = [r for r in rows if int(r["run_id"]) in rids]
    starts = {}
    for r in rows:
        rid = int(r["run_id"])
        ts = float(r.get("ts") or 0)
        starts[rid] = min(starts.get(rid, ts), ts) if rid in starts else ts

    grouped = {}
    for r in rows:
        grouped.setdefault(r["metric"], {}).setdefault(int(r["run_id"]), []).append(r)

    out = []
    for name in sorted(grouped):
        per_run = {}
        for rid, rs in sorted(grouped[name].items()):
            pts = _points(rs, x, starts.get(rid, 0))
            if not pts:
                continue
            per_run[rid] = pts
        if not per_run:
            continue
        out.append({
            "name": name,
            "runs": [{"run_id": rid, "points": pts} for rid, pts in per_run.items()],
            "band": _band(per_run, max_points) if len(per_run) > 1 else None,
            "agg": agg,
        })
    payload = {"experiment_id": int(eid), "x": x, "agg": agg, "metrics": out}
    # E4：带出指标字典里的单位 / 方向 / 小数位；未登记时字段为空，保持原样
    try:
        from core.analysis import metric_defs
        metric_defs.enrich_series(eid, payload)
    except Exception:
        pass
    return payload
