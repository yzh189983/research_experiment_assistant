"""第十九版 G4：实验迭代器路由与后台推进。

每轮：生成建议 → 人工确认执行（或勾自动）→ 复用矩阵批次跑 → 批次结束按目标 /
轮次 / 预算 / 连续无改善四道闸门决定继续、停止或等确认。每步写审计。
"""
import json

from flask import Blueprint, g, jsonify, request

import config

from core import db
from core.analysis import iteration as it
from web.deps import own_exp_or_404, own_project_or_404

bp = Blueprint("iterations", __name__)


def _exp_raw(eid):
    row = db.q1("SELECT * FROM experiments WHERE id=?", (int(eid),))
    return dict(row) if row else None


def _loads(raw, default):
    try:
        return json.loads(raw or "")
    except Exception:
        return default


def _round(plan_id, round_id):
    for r in db.list_iteration_rounds(plan_id):
        if int(r["id"]) == int(round_id):
            return dict(r, suggestion=_loads(r.get("suggestion_json"), {}),
                        evidence=_loads(r.get("evidence_json"), {}))
    return None


def panel_rounds(plan_id):
    out = []
    for r in db.list_iteration_rounds(plan_id):
        out.append(dict(r, suggestion=_loads(r.get("suggestion_json"), {}),
                        evidence=_loads(r.get("evidence_json"), {}),
                        status_text=it.ROUND_TEXT.get(r.get("status"), r.get("status"))))
    return out


def _finalize(plan, status, reason):
    db.update_iteration_plan(int(plan["id"]), status=status, stop_reason=reason)
    db.add_audit(int(plan["experiment_id"]), "iteration", "迭代计划停止",
                 {"plan_id": int(plan["id"]), "reason": reason},
                 decision=reason, uid=int(plan.get("user_id") or 0) or None)
    plan.update({"status": status, "stop_reason": reason})
    return plan


def _try_advance_round(batch_id):
    # 后台线程没有请求上下文，这里直接查批次，不走带权限过滤的读取
    batch = db.q1("SELECT * FROM run_batches WHERE id=?", (int(batch_id),)) if batch_id else None
    if not batch:
        return None
    runs = db.batch_runs(batch_id)
    if any((r.get("status") or "") not in ("finished", "failed", "stopped", "lost",
                                           "cancelled", "canceled")
           for r in runs):
        return None
    return runs


def _ensure_suggestion(plan):
    """没有待确认的建议时生成一条；返回最新一轮 dict（或 None 表示不再跑）。"""
    plan = dict(plan)
    if plan.get("status") != "active":
        return None
    rounds = panel_rounds(int(plan["id"]))
    for r in rounds:
        if r.get("status") in ("suggested", "running"):
            return r
    result = it.suggest(int(plan["experiment_id"]), plan)
    if result.get("stop"):
        _finalize(plan, "done" if result["stop"] == it.STOP_TARGET else "stopped",
                  result["stop"])
        return None
    rid = db.add_iteration_round(int(plan["id"]), result["round"], "suggested",
                                 result["suggestion"], result["evidence"])
    db.update_iteration_plan(int(plan["id"]), current_round=result["round"])
    rnd = _round(int(plan["id"]), rid)
    rnd["rationale"] = result.get("rationale") or []
    db.add_audit(int(plan["experiment_id"]), "iteration", "生成第 %d 轮建议"
                 % result["round"],
                 {"plan_id": int(plan["id"]), "round": result["round"],
                  "suggestion": result["suggestion"], "rationale": rnd["rationale"]},
                 decision="等待确认", uid=int(plan.get("user_id") or 0) or None)
    return rnd


def _resolve_host(exp, uid):
    """G4：后台线程没有请求上下文，这里不依赖 g；规则与运行页保持一致。"""
    target = str(exp.get("exec_target") or "ssh").strip().lower()
    if target == "local":
        return db.ensure_local_host(uid), None
    hid = int(exp.get("default_host_id") or 0)
    if hid:
        return hid, None
    last = db.latest_run(exp["id"])
    if last and last.get("host_id"):
        return int(last["host_id"]), None
    return None, "还没有可用的运行机器：创建实验时选「本机」，或先在主机页添加一台服务器"


def _execute_round(plan, rnd, exp, uid):
    from web import runs as runs_mod
    suggestion = rnd.get("suggestion") or {}
    params = suggestion.get("params") or {}
    combos = runs_mod._expand_matrix(params)
    if not combos:
        db.update_iteration_round(int(rnd["id"]), status="skipped",
                                  decision="无可执行参数", note=suggestion.get("note") or "",
                                  finished_at=db.now())
        db.update_iteration_plan(int(plan["id"]), status="stopped",
                                 stop_reason=it.STOP_NO_PARAMS)
        return {"ok": False, "error": it.STOP_NO_PARAMS}
    host_id, host_err = _resolve_host(exp, uid)
    if host_err:
        return {"ok": False, "error": host_err}
    batch_id = runs_mod.start_matrix_batch(
        int(plan["experiment_id"]), exp, host_id, params, combos, uid,
        note="迭代计划 #%s 第 %s 轮" % (plan["id"], rnd["round_index"]))
    if not batch_id:
        return {"ok": False, "error": "创建批次失败"}
    db.update_iteration_round(int(rnd["id"]), status="running", batch_id=batch_id,
                              decision="执行", decision_by=int(uid or 0))
    db.add_audit(int(plan["experiment_id"]), "iteration", "执行第 %s 轮"
                 % rnd["round_index"],
                 {"plan_id": int(plan["id"]), "batch_id": int(batch_id),
                  "params": params, "combos": len(combos)},
                 decision="已提交批次", uid=uid)
    return {"ok": True, "batch_id": batch_id, "total": len(combos)}


def advance_plan(plan_id):
    """把计划推进到下一个稳定状态：完成已结束的轮次、按闸门决定继续或停止。"""
    plan = db.get_iteration_plan(int(plan_id))
    if not plan or plan.get("status") != "active":
        return plan
    exp = _exp_raw(plan["experiment_id"])
    if not exp:
        return _finalize(plan, "stopped", "实验不存在")
    uid = int(plan.get("user_id") or 0) or None
    with config.as_user(uid):
        for rnd in panel_rounds(int(plan["id"])):
            if rnd.get("status") != "running":
                continue
            runs = _try_advance_round(int(rnd.get("batch_id") or 0))
            if runs is None:
                continue
            metric = str((rnd.get("suggestion") or {}).get("metric") or plan.get("metric") or "")
            direction = str(plan.get("direction") or "higher")
            finished = [r for r in runs if (r.get("status") or "") == "finished"]
            pick, best = it.best_run(finished, metric, direction)
            prev = (rnd.get("evidence") or {}).get("current_best")
            improved = None
            if best is not None and prev is not None:
                improved = (best > prev) if direction != "lower" else (best < prev)
            cost = it.plan_cost(plan.get("project_id"), plan["experiment_id"],
                                batch_id=int(rnd.get("batch_id") or 0))
            evidence = dict(rnd.get("evidence") or {}, values=[
                {"run_id": int(r.get("id") or 0),
                 "value": it.metric_of_run(r, metric)} for r in runs],
                best=best, best_run_id=int((pick or {}).get("id") or 0),
                improved=improved, cost=cost)
            status = "done" if finished else "failed"
            db.update_iteration_round(int(rnd["id"]), status=status, evidence_json=evidence,
                                      run_id=int((pick or {}).get("id") or 0),
                                      cost=cost, finished_at=db.now())
            db.add_audit(int(plan["experiment_id"]), "iteration",
                         "第 %s 轮%s" % (rnd["round_index"],
                                         "完成" if status == "done" else "失败"),
                         {"plan_id": int(plan["id"]), "best": best,
                          "runs": len(runs), "cost": cost},
                         decision=status, uid=uid)
            plan = db.get_iteration_plan(int(plan["id"]))
            if status == "failed":
                return _finalize(plan, "stopped", it.STOP_FAILED)
            if it.target_reached(best, plan.get("target"), plan.get("direction")):
                return _finalize(plan, "done", it.STOP_TARGET)
            if int(rnd["round_index"]) >= int(plan.get("max_rounds") or 3):
                return _finalize(plan, "stopped", it.STOP_ROUNDS)
            if plan.get("budget_limit"):
                total = sum(float(r.get("cost") or 0)
                            for r in panel_rounds(int(plan["id"])))
                if total >= float(plan["budget_limit"]):
                    return _finalize(plan, "stopped", it.STOP_BUDGET)
            if it.improvement_rounds(panel_rounds(int(plan["id"]))) >= 2:
                return _finalize(plan, "stopped", it.STOP_STAGNANT)
        plan = db.get_iteration_plan(int(plan["id"]))
        if plan.get("status") != "active":
            return plan
        nxt = _ensure_suggestion(plan)
        if nxt and nxt.get("status") == "suggested" and int(plan.get("auto") or 0):
            _execute_round(plan, nxt, exp, uid)
            plan = db.get_iteration_plan(int(plan["id"]))
    return plan


def _plan_or_404(plan_id):
    plan = db.get_iteration_plan(plan_id)
    if not plan:
        return None, None
    exp = db.get_experiment(int(plan["experiment_id"]))
    if not exp:
        return None, None
    if not db.role_allows(db.experiment_role(exp), "read"):
        return None, None
    return plan, exp


@bp.post("/api/experiments/<int:eid>/iteration-plans")
def api_iteration_create(eid):
    exp = own_exp_or_404(eid, "run")
    d = request.get_json(force=True) or {}
    metric = str(d.get("metric") or "").strip()
    direction = str(d.get("direction") or "higher")
    try:
        target = None if d.get("target") in (None, "") else float(d.get("target"))
    except (TypeError, ValueError):
        return jsonify({"error": "target 需为数字"}), 400
    try:
        max_rounds = max(1, min(20, int(d.get("max_rounds") or 3)))
    except (TypeError, ValueError):
        max_rounds = 3
    try:
        budget = max(0.0, float(d.get("budget_limit") or 0))
    except (TypeError, ValueError):
        budget = 0.0
    pid = db.create_iteration_plan(
        eid, exp.get("project_id") or 0, g._auth_user["id"], metric, direction,
        target, max_rounds=max_rounds, budget_limit=budget,
        auto=bool(d.get("auto")))
    db.update_iteration_plan(pid, auto=1 if d.get("auto") else 0)
    db.add_audit(eid, "iteration", "创建迭代计划",
                 {"plan_id": pid, "metric": metric, "target": target,
                  "max_rounds": max_rounds, "budget_limit": budget,
                  "auto": bool(d.get("auto"))},
                 decision="进行中")
    plan = db.get_iteration_plan(pid)
    rnd = _ensure_suggestion(plan)
    return jsonify({"ok": True, "plan": db.get_iteration_plan(pid),
                    "round": rnd, "rounds": panel_rounds(pid)})


@bp.get("/api/experiments/<int:eid>/iteration-plans")
def api_iteration_list(eid):
    own_exp_or_404(eid, "read")
    plans = db.list_iteration_plans(eid)
    for plan in plans:
        if plan.get("status") == "active":
            advance_plan(plan["id"])
    plans = db.list_iteration_plans(eid)
    out = []
    for plan in plans:
        item = dict(plan, status_text=it.STATUS_TEXT.get(plan.get("status"), plan.get("status")))
        item["rounds"] = panel_rounds(plan["id"])
        item["pending"] = next((r for r in item["rounds"]
                                if r.get("status") == "suggested"), None)
        out.append(item)
    return jsonify({"items": out, "cost": it.plan_cost(0, eid)})


@bp.get("/api/iteration-plans/<int:plan_id>")
def api_iteration_detail(plan_id):
    plan, _exp = _plan_or_404(plan_id)
    if not plan:
        return jsonify({"error": "迭代计划不存在"}), 404
    if plan.get("status") == "active":
        advance_plan(plan_id)
    return jsonify({"plan": db.get_iteration_plan(plan_id),
                    "rounds": panel_rounds(plan_id)})


@bp.post("/api/iteration-plans/<int:plan_id>/execute")
def api_iteration_execute(plan_id):
    plan, exp = _plan_or_404(plan_id)
    if not plan:
        return jsonify({"error": "迭代计划不存在"}), 404
    if not db.role_allows(db.experiment_role(exp), "run"):
        return jsonify({"error": "没有运行权限"}), 403
    if plan.get("status") != "active":
        return jsonify({"error": "计划已停止，不能继续执行"}), 400
    rnd = _ensure_suggestion(plan)
    if not rnd:
        return jsonify({"error": plan.get("stop_reason") or "没有可执行的下一轮建议"}), 400
    if rnd.get("status") != "suggested":
        return jsonify({"error": "本轮已在执行中"}), 409
    result = _execute_round(plan, rnd, exp, g._auth_user["id"])
    if not result.get("ok"):
        return jsonify(result), 400
    return jsonify(dict(result, plan=db.get_iteration_plan(plan_id),
                        rounds=panel_rounds(plan_id)))


@bp.post("/api/iteration-plans/<int:plan_id>/skip")
def api_iteration_skip(plan_id):
    plan, _exp = _plan_or_404(plan_id)
    if not plan:
        return jsonify({"error": "迭代计划不存在"}), 404
    rnd = _ensure_suggestion(plan)
    if not rnd:
        return jsonify({"error": "没有可跳过的建议"}), 400
    db.update_iteration_round(int(rnd["id"]), status="skipped", decision="跳过",
                              decision_by=int(g._auth_user["id"]), finished_at=db.now())
    db.add_audit(int(plan["experiment_id"]), "iteration", "跳过第 %s 轮"
                 % rnd["round_index"], {"plan_id": int(plan["id"])},
                 decision="跳过", uid=g._auth_user["id"])
    nxt = _ensure_suggestion(plan)
    return jsonify({"ok": True, "round": nxt, "rounds": panel_rounds(plan_id)})


@bp.post("/api/iteration-plans/<int:plan_id>/stop")
def api_iteration_stop(plan_id):
    plan, _exp = _plan_or_404(plan_id)
    if not plan:
        return jsonify({"error": "迭代计划不存在"}), 404
    reason = str((request.get_json(silent=True) or {}).get("reason") or it.STOP_MANUAL)
    _finalize(plan, "stopped", reason[:200])
    return jsonify({"ok": True, "plan": db.get_iteration_plan(plan_id),
                    "rounds": panel_rounds(plan_id)})


@bp.post("/api/iteration-plans/<int:plan_id>/auto")
def api_iteration_auto(plan_id):
    plan, _exp = _plan_or_404(plan_id)
    if not plan:
        return jsonify({"error": "迭代计划不存在"}), 404
    auto = bool((request.get_json(silent=True) or {}).get("auto"))
    db.update_iteration_plan(plan_id, auto=1 if auto else 0)
    db.add_audit(int(plan["experiment_id"]), "iteration",
                 "迭代计划自动执行 %s" % ("开启" if auto else "关闭"),
                 {"plan_id": int(plan["id"])},
                 decision="自动" if auto else "人工确认", uid=g._auth_user["id"])
    return jsonify({"ok": True, "plan": db.get_iteration_plan(plan_id)})
