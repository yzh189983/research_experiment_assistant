"""第二十二版 J5：算力账（GPU 功耗采样 → 能耗 / 碳排）。

边界写死：
- 只统计本应用创建的 run 的 GPU 功耗采样（约 10 秒一次）；外部导入 run 标「无采样」；
- 功耗按相邻采样点做梯形积分（Wh），power_w 为空的行不参与积分；
- 驱动不报功率时，只有标注 estimated 才用 util × power_limit 估算，绝不写成实测；
- 排放因子默认留空：留空只显示 kWh，填了才换算 kgCO₂e，来源由用户负责；
- 只算 GPU，不含 CPU / 存储 / 网络 / 冷却；不补造缺失数据。
"""
import config
from core import db

MAX_GAP_SEC = 3600.0       # 单段采样间隔超过 1 小时视为掉线，不计入积分
BOUNDARY = "仅 GPU 功耗采样，不含 CPU / 存储 / 网络 / 冷却"


def _num(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x and x not in (float("inf"), float("-inf")) else None


def trapezoid_wh(points):
    """[(ts, power_w), ...] → Wh。空功率行不参与，缺口不跨接，间隔过长不计。"""
    pts = sorted(((float(t), _num(p)) for t, p in (points or [])
                  if t is not None), key=lambda x: x[0])
    total = 0.0
    prev = None
    for ts, power in pts:
        if power is None:
            prev = None
            continue
        if prev is not None and ts > prev[0]:
            dt = ts - prev[0]
            if dt <= MAX_GAP_SEC:
                total += (prev[1] + power) / 2.0 * dt / 3600.0
        prev = (ts, power)
    return total


def _emit_factor(uid=None):
    """电力排放因子（kgCO2e/kWh）：留空 / 非正数返回 None；不做默认猜测。"""
    try:
        cfg = config.load_config(uid) if uid else config.load_config()
        raw = (cfg.get("energy") or {}).get("emission_factor")
    except Exception:
        raw = None
    if raw in (None, ""):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


def run_energy(run_id, uid=None, now_ts=None):
    """单个 run 的 GPU 能耗：优先原始采样积分，其次压缩后的按天聚合。"""
    run = db.q1("SELECT * FROM runs WHERE id=?", (int(run_id),))
    if not run:
        return {"run_id": int(run_id), "available": False, "kwh": None,
                "estimated": False, "measured": False, "reason": "run 不存在",
                "samples": 0, "cards": 0, "coverage_sec": 0}
    base = {"run_id": int(run["id"]), "status": run.get("status") or "",
            "source": run.get("source") or "native",
            "available": False, "estimated": False, "measured": False,
            "kwh": None, "samples": 0, "cards": 0, "coverage_sec": 0,
            "reason": ""}
    if str(run.get("source") or "native") == "imported":
        base["reason"] = "无采样（外部导入 run）"
        return base

    raw = db.gpu_samples_for_run(run_id)
    if raw:
        by_gpu = {}
        for r in raw:
            try:
                idx = int(r.get("gpu_index") if r.get("gpu_index") is not None else -1)
            except (TypeError, ValueError):
                idx = -1
            by_gpu.setdefault(idx, []).append(r)
        measured_wh = 0.0
        estimated_wh = 0.0
        timestamps = []
        for idx, rows in by_gpu.items():
            pts = [(r.get("ts"), r.get("power_w")) for r in rows]
            wh = trapezoid_wh(pts)
            measured_wh += wh
            # 驱动不报功率：只有 util 与 power_limit 都有值时，才允许显式估算
            if wh <= 0:
                est_pts = []
                for r in rows:
                    p = _num(r.get("power_w"))
                    if p is None:
                        util = _num(r.get("util"))
                        limit = _num(r.get("power_limit_w"))
                        if util is not None and limit is not None:
                            p = max(0.0, min(100.0, util)) / 100.0 * max(0.0, limit)
                    est_pts.append((r.get("ts"), p))
                estimated_wh += trapezoid_wh(est_pts)
            for r in rows:
                t = _num(r.get("ts"))
                if t is not None:
                    timestamps.append(t)
        base["samples"] = len(raw)
        base["cards"] = len(by_gpu)
        if timestamps:
            base["coverage_sec"] = int(max(0.0, max(timestamps) - min(timestamps)))
            base["from_ts"] = min(timestamps)
            base["to_ts"] = max(timestamps)
        if measured_wh > 0:
            base.update({"available": True, "measured": True, "estimated": False,
                         "kwh": round(measured_wh / 1000.0, 9),
                         "wh": round(measured_wh, 6), "basis": "原始采样梯形积分"})
            return base
        if estimated_wh > 0:
            base.update({"available": True, "measured": False, "estimated": True,
                         "kwh": round(estimated_wh / 1000.0, 9),
                         "wh": round(estimated_wh, 6),
                         "basis": "估算（util × power_limit，驱动未报功率）"})
            return base
        base["reason"] = "无功耗字段"
        return base

    # 原始采样已压缩：用按天能耗汇总（旧数据 energy_wh 为空则明确「—」）
    daily = db.gpu_daily(run_id)
    if daily:
        vals = [_num(d.get("energy_wh")) for d in daily
                if _num(d.get("energy_wh")) is not None]
        base["samples"] = sum(int(d.get("samples") or 0) for d in daily)
        base["cards"] = len({d.get("gpu_index") for d in daily})
        if vals:
            base.update({"available": True, "measured": True, "estimated": False,
                         "kwh": round(sum(vals) / 1000.0, 9),
                         "wh": round(sum(vals), 6),
                         "basis": "按天聚合的采样积分"})
            return base
        base["reason"] = "无功耗字段"
        return base
    base["reason"] = "无采样"
    return base


def experiment_energy(experiment_id, uid=None, now_ts=None):
    """一个实验的算力账（逐 run + 汇总 + 可选碳排）。"""
    eid = int(experiment_id)
    exp = db.q1("SELECT * FROM experiments WHERE id=?", (eid,)) or {}
    owner_uid = uid if uid is not None else exp.get("user_id")
    runs = [dict(r) for r in db.q(
        "SELECT * FROM runs WHERE experiment_id=? AND COALESCE(purpose,'full')<>'smoke' "
        "ORDER BY id", (eid,))]
    try:
        costs = {int(x["run_id"]): x for x in db.gpu_cost_rows(experiment_id=eid)}
    except Exception:
        costs = {}
    rows = []
    total_cost = 0.0
    total_gpu_hours = 0.0
    measured_kwh = 0.0
    estimated_kwh = 0.0
    for r in runs:
        e = run_energy(r["id"], now_ts=now_ts)
        c = costs.get(int(r["id"])) or {}
        e["gpu_hours"] = round(float(c.get("gpu_hours") or 0.0), 3)
        e["cost"] = round(float(c.get("cost") or 0.0), 4)
        e["billable"] = bool(c.get("billable"))
        e["cards"] = int(c.get("cards") or e.get("cards") or 0)
        if not e.get("available"):
            e["display"] = "—" if e.get("source") != "imported" else "无采样"
        elif e.get("estimated"):
            e["display"] = "估算"
        else:
            e["display"] = "实测"
        total_cost += e["cost"]
        total_gpu_hours += e["gpu_hours"]
        if e.get("available"):
            if e.get("estimated"):
                estimated_kwh += float(e.get("kwh") or 0.0)
            else:
                measured_kwh += float(e.get("kwh") or 0.0)
        rows.append(e)
    kwh = measured_kwh + estimated_kwh
    factor = _emit_factor(owner_uid)
    out = {
        "experiment_id": eid,
        "runs": rows,
        "runs_n": len(rows),
        "sampled_runs": sum(1 for x in rows if x.get("available")),
        "gpu_hours": round(total_gpu_hours, 3),
        "cost": round(total_cost, 4),
        "kwh": round(kwh, 9),
        "measured_kwh": round(measured_kwh, 9),
        "estimated_kwh": round(estimated_kwh, 9),
        "has_measured": measured_kwh > 0,
        "has_estimated": estimated_kwh > 0,
        "primary_basis": ("实测" if measured_kwh > 0 and estimated_kwh <= 0 else
                          ("估算" if estimated_kwh > 0 and measured_kwh <= 0 else
                           ("实测 + 估算" if kwh > 0 else "—"))),
        "factor": factor,
        "carbon_kg": round(kwh * factor, 6) if (factor and kwh > 0) else None,
        "boundary": BOUNDARY,
    }
    return out


def project_energy(project_id, experiment_ids=None, uid=None):
    """项目阶段报告用：按实验范围汇总算力与能耗。"""
    pid = int(project_id)
    if experiment_ids is None:
        rows = db.q("SELECT id FROM experiments WHERE project_id=? "
                    "AND COALESCE(deleted_at,0)=0 ORDER BY id", (pid,))
        ids = [int(r["id"]) for r in rows]
    else:
        ids = [int(x) for x in experiment_ids]
    per = []
    totals = {"kwh": 0.0, "measured_kwh": 0.0, "estimated_kwh": 0.0,
              "gpu_hours": 0.0, "cost": 0.0, "runs_n": 0, "sampled_runs": 0}
    for eid in ids:
        data = experiment_energy(eid, uid=uid)
        per.append({"experiment_id": eid, **data})
        for k in totals:
            totals[k] = round(totals[k] + float(data.get(k) or 0), 6)
    owner_uid = uid
    factor = _emit_factor(owner_uid)
    kwh = totals["kwh"]
    return {"project_id": pid, "experiments": per, "totals": totals,
            "kwh": round(kwh, 9),
            "has_measured": any(x.get("has_measured") for x in per),
            "has_estimated": any(x.get("has_estimated") for x in per),
            "primary_basis": ("实测" if any(x.get("has_measured") for x in per) and
                              not any(x.get("has_estimated") for x in per) else
                              ("估算" if any(x.get("has_estimated") for x in per) and
                               not any(x.get("has_measured") for x in per) else
                               ("实测 + 估算" if kwh > 0 else "—"))),
            "factor": factor,
            "carbon_kg": round(kwh * factor, 6) if (factor and kwh > 0) else None,
            "boundary": BOUNDARY}


def _fmt_kwh(v):
    if v is None:
        return "—"
    try:
        n = float(v)
    except (TypeError, ValueError):
        return "—"
    if n >= 10:
        return "%.2f" % n
    if n >= 0.1:
        return "%.3f" % n
    return "%.4f" % n


def markdown_lines(data, fmt_cost=None):
    """实验报告 / 阶段报告里的「算力与能耗」段（无 run 时不输出）。"""
    if not data:
        return []
    runs = data.get("runs") or []
    if not runs:
        return []
    out = ["**算力与能耗**", ""]
    kwh = data.get("kwh") or 0
    if kwh > 0:
        basis = data.get("primary_basis") or ("实测" if data.get("has_measured") else "估算")
        kwh_txt = "%s kWh（%s，按采样积分）" % (_fmt_kwh(kwh), basis)
    else:
        kwh_txt = "—（无功耗采样）"
    out.append("- GPU：%s GPU·小时　能耗：%s　成本：%s" % (
        data.get("gpu_hours", 0), kwh_txt,
        fmt_cost(data.get("cost")) if fmt_cost else ("%.2f" % float(data.get("cost") or 0))))
    if data.get("carbon_kg") is not None:
        out.append("- 碳排：约 %.4f kgCO₂e（按 %.3f kgCO₂e/kWh 换算；因子来源与取值由用户负责）"
                   % (float(data["carbon_kg"]), float(data.get("factor") or 0)))
    else:
        out.append("- 碳排：未配置电力排放因子，只显示 kWh（不替用户猜因子）")
    out.append("- 边界：%s；外部导入 run 标「无采样」，缺功耗字段显示「—」。" %
               (data.get("boundary") or BOUNDARY))
    out.append("")
    out.append("| run | 状态 | GPU·小时 | 能耗 | 口径 | 成本 |")
    out.append("|---|---|---|---|---|---|")
    for r in runs:
        k = r.get("kwh")
        ktxt = ("%s kWh" % _fmt_kwh(k)) if r.get("available") else (
            "无采样" if r.get("source") == "imported" else "—")
        basis = ("估算" if r.get("estimated") else
                 ("实测" if r.get("measured") else "—"))
        out.append("| #%s | %s | %s | %s | %s | %s |" % (
            r.get("run_id"), r.get("status") or "—", r.get("gpu_hours", 0), ktxt,
            basis,
            ("%.2f" % float(r.get("cost") or 0)) if (r.get("billable") or r.get("cost"))
            else "未计价"))
    out.append("")
    return out
