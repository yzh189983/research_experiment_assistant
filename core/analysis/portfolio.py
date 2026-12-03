"""N2 实验组合矩阵 + N8 成本-收益：项目内一屏看清每个实验处在什么位置。

只读模块，约束（见第十三版文档 N2）：

- **禁止按实验循环查**：一条主查询取实验，两条聚合取 run 计数，一条取指标，一条取判据核验。
- 空值不伪装成 0：主指标缺失 -> ``None``，前端显示「未运行 / 未设判据 / —」。
- 判据命中复用 ``core.ai.verify.check_criteria``，不另写一套规则。
- ``missing`` 用三项轻量规则（判据未锁 / 无完成 run / 无结论）；素材包 checklist 仍是页面内的独立入口，
  这里不为了「缺件数」去打包 zip。
"""
import json

from core import db
from core.ai import verify


def _loads(raw, default):
    try:
        v = json.loads(raw or "")
        return v if isinstance(v, type(default)) else default
    except Exception:
        return default


def _metric_series(metrics_json):
    """runs.metrics_json -> [{name,last,best}]，兼容时序点位格式。"""
    data = _loads(metrics_json, [])
    out = []
    for m in data if isinstance(data, list) else []:
        if not isinstance(m, dict) or not m.get("name"):
            continue
        last = m.get("last", m.get("value"))
        try:
            last = None if last is None else float(last)
        except (TypeError, ValueError):
            last = None
        best = m.get("best", last)
        try:
            best = None if best is None else float(best)
        except (TypeError, ValueError):
            best = last
        out.append({"name": str(m["name"]), "last": last, "best": best})
    return out


def _criteria_total(criteria_json):
    c = _loads(criteria_json, {})
    n = 0
    for key in ("success", "failure"):
        if isinstance(c.get(key), list):
            n += len(c[key])
    return n


def _primary_metric(criteria_json, series):
    """主指标：优先判据里第一个结构化指标，其次最近 run 的第一个指标。"""
    c = _loads(criteria_json, {})
    for key in ("success", "failure"):
        for item in (c.get(key) or []):
            if isinstance(item, dict) and item.get("metric"):
                return str(item["metric"])
    return series[0]["name"] if series else ""


def _value_of(series, name):
    for s in series:
        if s["name"] == name:
            return s["last"]
    return None


def build(project_id, uid=None):
    pid = int(project_id)
    exps = [dict(r) for r in db.q(
        """SELECT id, title, status, created_at, updated_at, criteria_json,
                  plan_json, COALESCE(criteria_locked,0) AS criteria_locked,
                  COALESCE(archived,0) AS archived
           FROM experiments
           WHERE project_id=? AND COALESCE(deleted_at,0)=0
           ORDER BY id""", (pid,))]
    ids = [e["id"] for e in exps]
    if not ids:
        return {"project_id": pid, "experiments": [],
                "totals": {"experiments": 0, "runs": 0, "cost": 0.0,
                           "criteria_hit": 0, "criteria_total": 0}}
    ph = ",".join("?" * len(ids))

    # 1) 每个实验的 run 计数 + 最近/最早 finished run（一条 SQL）
    agg = {}
    for r in db.q(
            f"""SELECT experiment_id,
                       COUNT(*) AS total,
                       SUM(CASE WHEN status='finished' THEN 1 ELSE 0 END) AS finished,
                       SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed,
                       SUM(CASE WHEN status='running' THEN 1 ELSE 0 END) AS running,
                       MAX(id) AS last_run_id,
                       MAX(CASE WHEN status='finished' THEN id END) AS last_finished_id,
                       MIN(CASE WHEN status='finished' THEN id END) AS first_finished_id,
                       MAX(COALESCE(finished_at, started_at)) AS last_at
                FROM runs WHERE experiment_id IN ({ph})
                GROUP BY experiment_id""", tuple(ids)):
        agg[int(r["experiment_id"])] = dict(r)

    # 2) 首末 finished run 的指标（一条 SQL）
    want = set()
    for a in agg.values():
        for k in ("last_finished_id", "first_finished_id"):
            if a.get(k):
                want.add(int(a[k]))
    run_metrics = {}
    if want:
        wph = ",".join("?" * len(want))
        for r in db.q(f"SELECT id, metrics_json FROM runs WHERE id IN ({wph})",
                      tuple(sorted(want))):
            run_metrics[int(r["id"])] = _metric_series(r["metrics_json"])

    # 3) 判据命中数（纯计算，不查库）
    checks = {}
    for e in exps:
        a = agg.get(e["id"]) or {}
        series = run_metrics.get(int(a.get("last_finished_id") or 0)) or []
        res = verify.check_criteria(e.get("criteria_json"), e.get("criteria_locked"),
                                    e.get("plan_json"), series)
        items = res.get("checks") or []
        checks[e["id"]] = (sum(1 for c in items if c.get("status") == "通过"), len(items))

    # 4) 花费（项目级一次聚合）
    cost_by_exp = {}
    try:
        for row in (db.project_gpu_cost(pid).get("by_experiment") or []):
            cost_by_exp[int(row["experiment_id"])] = float(row.get("cost") or 0)
    except Exception:
        pass

    # 4.5) finished run 的 id 列表：前端做跨实验合并时要按实验内前后对半分 A/B
    run_ids = {}
    for r in db.q(f"""SELECT experiment_id, id FROM runs
                      WHERE experiment_id IN ({ph}) AND status='finished'
                      ORDER BY id""", tuple(ids)):
        run_ids.setdefault(int(r["experiment_id"]), []).append(int(r["id"]))

    # 5) 假设与结论
    hyp = db.experiment_hypothesis_counts(pid)
    concl = {int(r["source_experiment_id"]): int(r["n"]) for r in db.q(
        "SELECT source_experiment_id, COUNT(*) AS n FROM conclusions "
        "WHERE project_id=? AND source_experiment_id>0 GROUP BY source_experiment_id", (pid,))}

    rows, totals = [], {"experiments": 0, "runs": 0, "cost": 0.0,
                        "criteria_hit": 0, "criteria_total": 0, "failed": 0}
    for e in exps:
        a = agg.get(e["id"]) or {}
        series = run_metrics.get(int(a.get("last_finished_id") or 0)) or []
        control_series = run_metrics.get(int(a.get("first_finished_id") or 0)) or []
        metric = _primary_metric(e.get("criteria_json"), series)
        value = _value_of(series, metric) if metric else None
        control = _value_of(control_series, metric) if metric else None
        delta = round(value - control, 6) if (value is not None and control is not None
                                             and int(a.get("finished") or 0) > 1) else None
        cost = round(cost_by_exp.get(e["id"], 0.0), 4)
        hit, total = checks.get(e["id"], (0, 0))
        h = hyp.get(e["id"]) or {}
        missing = []
        if not e.get("criteria_locked"):
            missing.append("判据未锁")
        if not int(a.get("finished") or 0):
            missing.append("还没有完成的 run")
        if not concl.get(e["id"]):
            missing.append("还没有结论")
        row = {
            "id": e["id"], "title": e["title"], "status": e["status"],
            "archived": bool(e.get("archived")),
            "updated_at": e.get("updated_at"), "last_run_at": a.get("last_at"),
            "runs_total": int(a.get("total") or 0),
            "runs_finished": int(a.get("finished") or 0),
            "runs_failed": int(a.get("failed") or 0),
            "runs_running": int(a.get("running") or 0),
            "primary_metric": metric, "primary_value": value, "control_value": control,
            "delta": delta,
            "cost": cost,
            "cost_per_point": (round(cost / (delta * 100), 4)
                               if (cost > 0 and delta and delta > 0) else None),
            "criteria_hit": hit, "criteria_total": total,
            "criteria_locked": bool(e.get("criteria_locked")),
            "hyp_total": int(h.get("total") or 0),
            "hyp_supported": int(h.get("supported") or 0),
            "conclusions": int(concl.get(e["id"]) or 0),
            "finished_run_ids": run_ids.get(e["id"], []),
            "missing": missing,
        }
        rows.append(row)
        totals["experiments"] += 1
        totals["runs"] += row["runs_total"]
        totals["failed"] += row["runs_failed"]
        totals["cost"] = round(totals["cost"] + cost, 4)
        totals["criteria_hit"] += row["criteria_hit"]
        totals["criteria_total"] += row["criteria_total"]
    return {"project_id": pid, "experiments": rows, "totals": totals}


def roi(project_id, metric="", uid=None):
    """N8：每实验的「元 / 百分点」。delta<=0 或 cost=0 时给 None + 原因，不编数字。"""
    data = build(project_id, uid=uid)
    out = []
    for row in data["experiments"]:
        if metric and row.get("primary_metric") != metric:
            continue
        reason = ""
        if row.get("delta") is None:
            reason = "没有可比的对照 run"
        elif row["delta"] <= 0:
            reason = "无正收益"
        elif not row.get("cost"):
            reason = "本机运行，未计价"
        out.append({
            "id": row["id"], "title": row["title"], "metric": row.get("primary_metric"),
            "cost": row["cost"], "delta": row.get("delta"),
            "cost_per_point": row.get("cost_per_point"),
            "runs": row["runs_total"], "reason": reason,
        })
    out.sort(key=lambda x: (x["cost_per_point"] is None, x["cost_per_point"] or 0))
    budget = {}
    try:
        budget = db.budget_status(project_id) or {}
    except Exception:
        budget = {}
    # 预算吃紧（≥80%）才给「按性价比放行」的建议清单；只建议，不自动放行
    tight = bool(budget.get("enabled")) and float(budget.get("ratio") or 0) >= 0.8
    advice = []
    if tight:
        advice = [{"id": x["id"], "title": x["title"], "cost_per_point": x["cost_per_point"],
                   "delta": x["delta"], "cost": x["cost"]}
                  for x in out if x["cost_per_point"] is not None][:3]
    return {"project_id": int(project_id), "metric": metric,
            "items": out,
            "budget": budget, "tight": tight, "advice": advice,
            "advice_note": ("本月预算已用 %.0f%%，可按性价比优先放行；只建议，不自动放行"
                            % (float(budget.get("ratio") or 0) * 100)) if tight else "",
            "note": "仅供参考，不构成取舍依据"}


def experiment_roi(experiment_id, uid=None):
    """N8：单实验花费与收益（实验页结论区那一行）。"""
    exp = db.get_experiment(experiment_id, uid=uid) or {}
    pid = int(exp.get("project_id") or 0)
    if not pid:
        return None
    for item in roi(pid, uid=uid).get("items") or []:
        if item["id"] == int(experiment_id):
            return item
    return None
