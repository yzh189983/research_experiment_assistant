"""第十九版 G4：实验迭代器（本轮结论 → 下一轮建议 → 一键执行）。

只做「基于现有批次的下一轮」：建议参数复用 G1 / 敏感度，执行复用矩阵批次，
不自动改代码。默认人工确认；勾自动后仍受目标、轮次、预算与「连续两轮无改善」
四道闸门约束，异常 / 失败默认停下等确认。
"""
from core import db

STOP_TARGET = "目标达成"
STOP_ROUNDS = "达到最大轮次"
STOP_BUDGET = "预算不足"
STOP_STAGNANT = "连续 2 轮无改善"
STOP_FAILED = "本轮没有成功完成的 run"
STOP_MANUAL = "用户停止"
STOP_NO_PARAMS = "没有可继续搜索的参数，建议调整方案或代码后手动开始新一轮"

STATUS_TEXT = {"active": "进行中", "done": "已达成", "stopped": "已停止"}
ROUND_TEXT = {"suggested": "待确认", "running": "运行中", "done": "完成",
              "failed": "失败", "skipped": "已跳过", "stopped": "已停止"}


def metric_of_run(run, metric):
    """兼容两种行：db.list_runs 的 metrics_json，与 batch_runs 的 metrics 字典。"""
    m = (run or {}).get("metrics")
    if isinstance(m, dict) and m.get(metric) is not None:
        try:
            return float(m[metric])
        except (TypeError, ValueError):
            pass
    try:
        from core.analysis import sensitivity
        return sensitivity._run_metric(run, metric)
    except Exception:
        return None


def best_run(runs, metric, direction="higher"):
    """在已结束的 run 里挑主指标最优的一次。返回 (run, value) 或 (None, None)。"""
    better = (lambda a, b: a > b) if str(direction or "higher") != "lower" \
        else (lambda a, b: a < b)
    pick, value = None, None
    for run in runs or []:
        if (run.get("status") or "") != "finished":
            continue
        v = metric_of_run(run, metric)
        if v is None:
            continue
        if value is None or better(v, value):
            pick, value = run, v
    return pick, value


def target_reached(value, target, direction="higher"):
    if value is None or target is None:
        return False
    return value >= target if str(direction or "higher") != "lower" else value <= target


def plan_cost(project_id, experiment_id, batch_id=None):
    """本轮 / 整个迭代计划已经花掉的 GPU 成本（按现有单价口径）。"""
    try:
        rows = db.gpu_cost_rows(experiment_id=int(experiment_id))
    except Exception:
        return 0.0
    run_ids = set()
    if batch_id:
        run_ids = {int(r["id"]) for r in db.batch_runs(batch_id)}
    total = 0.0
    for row in rows:
        if run_ids and int(row.get("id") or 0) not in run_ids:
            continue
        total += float(row.get("cost") or 0)
    return round(total, 4)


def _hypothesis_counts(experiment_id):
    try:
        from core.analysis import ledger
        data = ledger.attach(experiment_id)
        return data.get("counts") or {}
    except Exception:
        return {}


def suggest(experiment_id, plan):
    """生成下一轮建议；返回 {stop: 原因} 表示应该停而不是再跑。

    参数取自 sensitivity 的 suggested_matrix（可复现、可解释）；没有可用数值参数
    时给手动建议而不是硬造一组。
    """
    from core.analysis import sensitivity
    plan = dict(plan or {})
    eid = int(experiment_id)
    metric = str(plan.get("metric") or "")
    direction = str(plan.get("direction") or "higher")
    target = plan.get("target")
    try:
        target = None if target is None else float(target)
    except (TypeError, ValueError):
        target = None
    runs = db.list_runs(eid)
    finished = [r for r in runs if (r.get("status") or "") == "finished"]
    pick, current = best_run(finished, metric, direction)
    if target is not None and target_reached(current, target, direction):
        return {"stop": STOP_TARGET, "value": current}
    round_index = int(plan.get("current_round") or 0) + 1
    max_rounds = max(1, int(plan.get("max_rounds") or 3))
    if round_index > max_rounds:
        return {"stop": STOP_ROUNDS, "value": current}
    if plan.get("budget_limit"):
        cost = plan_cost(plan.get("project_id"), eid)
        if cost >= float(plan["budget_limit"]):
            return {"stop": STOP_BUDGET, "cost": cost}

    sens = {}
    try:
        sens = sensitivity.build(eid, metric=metric, direction=direction) or {}
    except Exception:
        sens = {}
    matrix = sens.get("suggested_matrix") or {}
    hyps = _hypothesis_counts(eid)
    evidence = {
        "metric": metric or sens.get("metric") or "",
        "direction": direction,
        "target": target,
        "current_best": current,
        "best_run_id": int((pick or {}).get("id") or 0),
        "n_finished": len(finished),
        "round": round_index,
        "max_rounds": max_rounds,
        "hypotheses": hyps,
        "sensitivity": {"available": bool(sens.get("available")),
                        "n": sens.get("n") or 0,
                        "note": sens.get("note") or sens.get("suggested_note") or ""},
    }
    rationale = []
    if pick:
        rationale.append("当前最优 %s=%s（run #%s）" % (
            evidence["metric"] or "主指标", current, pick.get("id")))
    else:
        rationale.append("还没有可用的完成 run")
    if target is not None:
        rationale.append("目标 %s %s %s" % (
            "≥" if direction != "lower" else "≤", evidence["metric"] or "主指标", target))
    if hyps.get("supported"):
        rationale.append("已有 %d 条假设被支持" % hyps["supported"])
    if hyps.get("rejected"):
        rationale.append("有 %d 条假设被拒绝，下一轮避开该方向" % hyps["rejected"])

    if matrix:
        note = sens.get("suggested_note") or "按参数敏感度取最优区间"
        rationale.append(note)
        suggestion = {
            "kind": "matrix",
            "params": matrix,
            "metric": evidence["metric"],
            "direction": direction,
            "note": note,
        }
        return {"suggestion": suggestion, "evidence": evidence,
                "rationale": rationale, "round": round_index}
    rationale.append(sens.get("suggested_note") or
                     sens.get("reason") or "没有可继续搜索的数值参数")
    return {"suggestion": {"kind": "manual", "params": {}, "metric": evidence["metric"],
                           "direction": direction,
                           "note": STOP_NO_PARAMS},
            "evidence": evidence, "rationale": rationale, "round": round_index}


def improvement_rounds(rounds):
    """从逐轮 evidence 里数「连续无改善」的轮数。"""
    streak = 0
    for rnd in reversed([r for r in rounds or [] if r.get("status") == "done"]):
        ev = rnd.get("evidence") or {}
        if ev.get("improved") is False:
            streak += 1
        else:
            break
    return streak
