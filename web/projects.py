"""项目路由：/api/projects*（成员、角色、影响面、项目级分享与聚合）。

从 app.py 拆出的第五批之二。项目是权限边界，所有成员改动都会写 audit_log，
这里的 helper 保持原样，不在这里做权限判断——统一走 web.deps.own_project_or_404。
"""
import json
import time
from datetime import datetime

from flask import Blueprint, g, jsonify, request

from core import auth, db, kaka
from core.execution import policy
from core.integration import data_manifest
from core.social import dm as social_dm, friends as social_friends
from web.deps import (_csv_response, _fail, _share_params, _share_public,
                      own_project_or_404)

bp = Blueprint("projects", __name__)


@bp.get("/api/projects/<int:pid>/portfolio")
def api_project_portfolio(pid):
    """N2：实验组合矩阵 —— 一屏看清每个实验的主指标、花费、判据达成与缺件（只读）。"""
    own_project_or_404(pid, "read")
    from core.analysis import portfolio
    return jsonify(portfolio.build(pid, uid=g._auth_user["id"]))


@bp.get("/api/projects/<int:pid>/roi")
def api_project_roi(pid):
    """N8：成本-收益 —— 每实验「元/百分点」，无收益或无对照时给原因而不是 0。"""
    own_project_or_404(pid, "read")
    from core.analysis import portfolio
    return jsonify(portfolio.roi(pid, metric=str(request.args.get("metric") or ""),
                                 uid=g._auth_user["id"]))


@bp.post("/api/projects/<int:pid>/meta")
def api_project_meta(pid):
    """N7：跨实验合并（meta）—— k≥2 个实验、同一指标、固定效应加权；只读。"""
    own_project_or_404(pid, "read")
    d = request.get_json(force=True) or {}
    from core.analysis import meta, metric_defs
    metric = str(d.get("metric") or "")
    direction = str(d.get("direction") or "")
    if not direction and metric:
        direction = metric_defs.direction(pid, metric, default="higher")
    out = meta.merge(pid, metric, d.get("groups") or {},
                     direction=direction or "higher",
                     uid=g._auth_user["id"])
    status = int(out.pop("status", 200))
    return jsonify(out), status


@bp.get("/api/projects/<int:pid>/failures/clusters")
def api_project_failure_clusters(pid):
    """N3：失败聚类 —— 同一类错误合成一行，一行一类的 run 数与实验数（只读）。"""
    own_project_or_404(pid, "read")
    try:
        days = int(request.args.get("days") or 30)
    except (TypeError, ValueError):
        return jsonify({"error": "days 需为整数"}), 400
    from core.analysis import failures
    return jsonify(failures.clusters(pid, days=days, uid=g._auth_user["id"]))


@bp.post("/api/projects/<int:pid>/failures/ignore")
def api_project_failure_ignore(pid):
    """N3：标记忽略 —— 只写审计（stage='note'），下次聚类照常返回并带标记。"""
    own_project_or_404(pid, "write")
    d = request.get_json(force=True) or {}
    sig = str(d.get("signature") or "").strip()
    if not sig:
        return jsonify({"error": "缺少聚类签名"}), 400
    from core.analysis import failures
    hit = failures.find(pid, sig)
    if not hit:
        return jsonify({"error": "这个聚类已经不存在（运行记录可能被清理）"}), 404
    db.add_audit(0, "note", "忽略失败聚类",
                 {"signature": sig, "label": hit["label"], "runs": hit["run_count"],
                  "note": str(d.get("note") or "").strip()[:300]},
                 decision="已忽略", project_id=pid, uid=g._auth_user["id"])
    failures.invalidate(pid)
    return jsonify({"ok": True})


@bp.post("/api/projects/<int:pid>/failures/unignore")
def api_project_failure_unignore(pid):
    """N3：取消忽略（忽略只是标记，随时可撤）。"""
    own_project_or_404(pid, "write")
    d = request.get_json(force=True) or {}
    sig = str(d.get("signature") or "").strip()
    if not sig:
        return jsonify({"error": "缺少聚类签名"}), 400
    db.add_audit(0, "note", "取消忽略失败聚类", {"signature": sig},
                 decision="已取消", project_id=pid, uid=g._auth_user["id"])
    from core.analysis import failures
    failures.invalidate(pid)
    return jsonify({"ok": True})


@bp.post("/api/projects/<int:pid>/failures/requeue")
def api_project_failure_requeue(pid):
    """N3：批量重排 —— 复用入队逻辑，把失败的 run 按原主机重新排队。"""
    own_project_or_404(pid, "write")
    d = request.get_json(force=True) or {}
    ids = []
    for raw in (d.get("run_ids") or [])[:50]:
        try:
            ids.append(int(raw))
        except (TypeError, ValueError):
            continue
    if not ids:
        return jsonify({"error": "没有选中要重排的 run"}), 400
    ph = ",".join("?" * len(ids))
    rows = [dict(r) for r in db.q(
        "SELECT r.id, r.experiment_id, r.host_id, r.dataset_json, r.status"
        "  FROM runs r JOIN experiments e ON e.id=r.experiment_id"
        " WHERE r.id IN (%s) AND e.project_id=?" % ph, tuple(ids + [int(pid)]))]
    queued, skipped = [], []
    for r in rows:
        if str(r.get("status") or "") not in ("failed", "lost"):
            skipped.append({"run_id": r["id"], "reason": "不是失败状态"})
            continue
        if not int(r.get("host_id") or 0):
            skipped.append({"run_id": r["id"], "reason": "这次运行没有可用主机"})
            continue
        try:
            ds = json.loads(r.get("dataset_json") or "[]")
        except Exception:
            ds = []
        qid = db.enqueue_run(r["experiment_id"], r["host_id"], ds, g._auth_user["id"])
        queued.append({"run_id": r["id"], "queue_id": qid})
    if queued:
        db.add_audit(0, "run", "批量重排失败 run",
                     {"queued": queued, "skipped": skipped}, decision="已入队",
                     project_id=pid, uid=g._auth_user["id"])
    found = {r["id"] for r in rows}
    return jsonify({"ok": True, "queued": queued, "skipped": skipped,
                    "missing": [i for i in ids if i not in found]})


@bp.get("/api/projects/<int:pid>/cost")
def api_project_cost(pid):
    """F14：项目成本总览 —— 按实验 / 成员 / 月份，附本月 vs 月度预算。"""
    project = own_project_or_404(pid, "read")
    try:
        days = int(request.args.get("days") or 30)
    except (TypeError, ValueError):
        return jsonify({"error": "days 需为整数"}), 400
    out = db.project_gpu_cost(pid, days=days if days > 0 else None)
    budget = float(project.get("monthly_budget") or 0)
    out["monthly_budget"] = budget
    out["over_budget"] = bool(budget > 0 and out["this_month"] > budget)
    # A5：附上账本口径的占用额（含预扣），页面可直接显示「还能开几个 run」
    out["budget"] = db.budget_status(pid)
    return jsonify(out)


@bp.get("/api/projects/<int:pid>/budget")
def api_project_budget(pid):
    """A5：预扣账本状态 —— 预算 / 已占用 / 可用 / 挂起的排队数 + 最近明细。"""
    own_project_or_404(pid, "read")
    month = request.args.get("month") or None
    status = db.budget_status(pid, month=month)
    status["entries"] = db.budget_ledger_entries(pid, month=status["month"], limit=100)
    return jsonify(status)


@bp.get("/api/projects/<int:pid>/budget/reconcile")
def api_project_budget_reconcile(pid):
    """A5：账本 vs 实花对账（usage_log + gpu_samples 估算），差额 > 5% 标红。"""
    own_project_or_404(pid, "read")
    month = request.args.get("month") or None
    return jsonify(db.budget_reconcile(pid, month=month))


# ---------------- A7：命令策略 / owner 审批 ----------------

@bp.get("/api/projects/<int:pid>/command-policies")
def api_command_policies(pid):
    """项目策略 + 代码内置的全局默认 + 可一键启用的模板。"""
    own_project_or_404(pid, "read")
    role = db.get_project_role(pid, uid=g._auth_user["id"])
    return jsonify({
        "role": role,
        "policies": db.list_command_policies(pid, include_global=False),
        "global_defaults": policy.builtin_rules(),
        "global_custom": db.list_command_policies(0),
        "templates": policy.TEMPLATES,
        "actions": list(db.COMMAND_ACTIONS),
        "scopes": list(db.COMMAND_SCOPES),
        "labels": policy.ACTION_LABELS,
    })


@bp.post("/api/projects/<int:pid>/command-policies")
def api_command_policy_create(pid):
    own_project_or_404(pid, "manage")
    d = request.get_json(silent=True) or {}
    uid = g._auth_user["id"]
    if d.get("templates"):
        keys = d.get("templates")
        if isinstance(keys, str):
            keys = [keys]
        added = policy.seed_templates(pid, keys, uid=uid)
        db.add_audit(0, "policy", "启用命令策略模板", added, project_id=pid)
        return jsonify({"ok": True, "added": added,
                        "policies": db.list_command_policies(pid, include_global=False)})
    try:
        rid = db.create_command_policy(pid, d.get("pattern"), d.get("action"),
                                       role_scope=d.get("role_scope") or "member",
                                       note=d.get("note") or "", uid=uid)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    db.add_audit(0, "policy", "新增命令策略",
                 {"id": rid, "pattern": d.get("pattern"),
                  "action": d.get("action")}, project_id=pid)
    return jsonify({"ok": True, "id": rid,
                    "policies": db.list_command_policies(pid, include_global=False)})


@bp.delete("/api/projects/<int:pid>/command-policies/<int:policy_id>")
def api_command_policy_delete(pid, policy_id):
    own_project_or_404(pid, "manage")
    n = db.delete_command_policy(pid, policy_id)
    if not n:
        return jsonify({"error": "规则不存在"}), 404
    db.add_audit(0, "policy", "删除命令策略", {"id": policy_id}, project_id=pid)
    return jsonify({"ok": True})


@bp.get("/api/projects/<int:pid>/command-approvals")
def api_command_approvals(pid):
    own_project_or_404(pid, "read")
    status = request.args.get("status") or None
    rows = db.list_command_approvals(pid, status=status, limit=100)
    pending = db.list_command_approvals(pid, status="pending", limit=100)
    return jsonify({"approvals": rows, "pending": len(pending),
                    "role": db.get_project_role(pid, uid=g._auth_user["id"])})


@bp.post("/api/command-approvals/<int:aid>/decide")
def api_command_approval_decide(aid):
    """只有项目 owner（或管理员）能批；批完把挂起的命令真正放行。"""
    row = db.get_command_approval(aid)
    if not row:
        return jsonify({"error": "审批单不存在"}), 404
    uid = g._auth_user["id"]
    pid = int(row.get("project_id") or 0)
    if pid > 0:
        if not db.role_allows(db.get_project_role(pid, uid=uid), "manage"):
            return jsonify({"error": "只有项目 owner 可以审批"}), 403
    elif uid != int(row.get("requested_by") or 0):
        return jsonify({"error": "无权审批这条命令"}), 403
    d = request.get_json(silent=True) or {}
    try:
        row = db.decide_command_approval(aid, uid, bool(d.get("approve")),
                                         d.get("note") or "")
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    db.add_audit(0, "policy", "命令审批：" + row["status"],
                 {"approval": aid, "command": row["command"],
                  "approver": uid}, project_id=pid)
    if row["status"] == "approved" and row.get("target_kind") == "agent_step" \
            and row.get("target_id"):
        try:
            from core.agent import term_agent
            term_agent.approve(row["requested_by"], row["target_id"],
                               note="owner 审批通过")
        except Exception as e:
            return jsonify({"ok": True, "approval": row,
                            "warning": "审批已记录，但步骤放行失败：%s" % e})
    return jsonify({"ok": True, "approval": row})


@bp.get("/api/projects")
def api_list_projects():
    include = request.args.get("archived", "") in ("1", "true", "yes")
    return jsonify(db.list_projects(include_archived=include))


@bp.post("/api/projects")
def api_create_project():
    d = request.get_json(force=True) or {}
    name = str(d.get("name") or "").strip()
    if not name or len(name) > 80:
        return jsonify({"error": "项目名称需为 1～80 字"}), 400
    pid = db.create_project(name, str(d.get("description") or "")[:300])
    return jsonify({"ok": True, "id": pid})


@bp.get("/api/projects/<int:pid>")
def api_get_project(pid):
    project = own_project_or_404(pid)
    return jsonify({
        "project": project,
        "members": db.list_project_members(pid),
        "experiments": db.list_experiments(project_id=pid, include_archived_projects=True),
        "shares": [_share_public(s) for s in db.list_project_share_links(pid)],
    })


@bp.post("/api/projects/<int:pid>/members")
def api_set_project_member(pid):
    own_project_or_404(pid, "manage")
    d = request.get_json(force=True) or {}
    user = db.get_user_by_name(str(d.get("username") or "").strip())
    if not user:
        return jsonify({"error": "找不到这个用户名"}), 404
    role = str(d.get("role") or "viewer").strip().lower()
    if role not in db.ROLE_RANK:
        return jsonify({"error": "角色只能是 owner / editor / viewer"}), 400
    if not db.set_project_member(pid, user["id"], role):
        return jsonify({"error": "无法更新成员角色"}), 400
    return jsonify({"ok": True, "members": db.list_project_members(pid)})


def _member_impacts(pid, target_uid):
    """61：移除成员前，把这个人在项目里的未完成工作列出来。"""
    running = db.q("""SELECT r.id, r.status, e.title FROM runs r
                      LEFT JOIN experiments e ON e.id=r.experiment_id
                      WHERE e.project_id=? AND r.user_id=? AND r.status IN ('queued','running')""",
                   (int(pid), int(target_uid)))
    queued = db.q("""SELECT v.id, v.start_at, v.end_at, r.name AS resource_name
                     FROM project_gpu_reservations v
                     LEFT JOIN project_gpu_resources r ON r.id=v.resource_id
                     WHERE v.project_id=? AND v.user_id=? AND v.status='queued'""",
                  (int(pid), int(target_uid)))
    checkpoints = db.q("""SELECT id, checkpoint, title FROM experiments
                          WHERE project_id=? AND user_id=? AND COALESCE(checkpoint,'')!=''""",
                       (int(pid), int(target_uid)))
    return {"runs": [dict(r) for r in running],
            "reservations": [dict(r) for r in queued],
            "checkpoints": [dict(r) for r in checkpoints]}


@bp.get("/api/projects/<int:pid>/members/<int:target_uid>/impacts")
def api_member_impacts(pid, target_uid):
    own_project_or_404(pid, "manage")
    return jsonify(_member_impacts(pid, target_uid))


@bp.delete("/api/projects/<int:pid>/members/<int:target_uid>")
def api_remove_project_member(pid, target_uid):
    own_project_or_404(pid, "manage")
    impacts = _member_impacts(pid, target_uid)
    pending = any(impacts[k] for k in ("runs", "reservations", "checkpoints"))
    body = request.get_json(silent=True) or {}
    force = request.args.get("force") == "1" or bool(body.get("force"))
    if pending and not force:
        return jsonify({"error": "该成员还有未完成的工作，确认后强制移除",
                        "impacts": impacts}), 409
    if not db.remove_project_member(pid, target_uid):
        return jsonify({"error": "项目拥有者不能被移除，或成员不存在"}), 400
    # T19：强制移除时回收其排队占用，避免「人已移出但还占着卡/队列」
    freed = {"reservations": 0, "runs": 0, "experiment_ids": []}
    if force:
        freed = db.cancel_member_pending(
            pid, target_uid,
            reservations=bool(body.get("release_reservations", True)),
            runs=bool(body.get("cancel_runs", False)),
            uid=g._auth_user["id"])
    db.add_audit(0, "project", "移除成员",
                 {"project_id": int(pid), "user_id": int(target_uid),
                  "forced": bool(pending),
                  "released_reservations": freed["reservations"],
                  "cancelled_runs": freed["runs"]}, uid=g._auth_user["id"],
                 project_id=pid)
    if freed["reservations"] or freed["runs"]:
        from core.agent import kaka
        kaka.broadcast(pid, "member_changed", "成员移除",
                       f"已释放 {freed['reservations']} 个排队预约、"
                       f"取消 {freed['runs']} 个排队运行",
                       extra={"released_reservations": freed["reservations"],
                              "cancelled_runs": freed["runs"]},
                       uid=g._auth_user["id"])
    return jsonify({"ok": True, "members": db.list_project_members(pid),
                    "freed": freed})


@bp.post("/api/projects/<int:pid>/archive")
def api_archive_project(pid):
    own_project_or_404(pid, "manage")
    d = request.get_json(force=True) or {}
    archived = bool(d.get("archived"))
    if not db.archive_project(pid, archived):
        return jsonify({"error": "无法归档项目"}), 400
    return jsonify({"ok": True, "archived": archived})


@bp.put("/api/projects/<int:pid>")
def api_update_project(pid):
    own_project_or_404(pid, "manage")
    d = request.get_json(force=True) or {}
    name = str(d.get("name") or "").strip()
    description = str(d.get("description") or "")
    if not db.update_project(pid, name, description):
        return jsonify({"error": "项目名称需为 1～80 字"}), 400
    if "monthly_budget" in d:   # 62：项目级月度费用阈值，0 表示不限
        try:
            budget = float(d.get("monthly_budget") or 0)
        except (TypeError, ValueError):
            return jsonify({"error": "月度阈值需为数字"}), 400
        if budget < 0:
            return jsonify({"error": "月度阈值不能为负"}), 400
        old = float(db.get_project(pid).get("monthly_budget") or 0)
        db.ex("UPDATE projects SET monthly_budget=?, updated_at=? WHERE id=?",
              (budget, db.now(), pid))
        # A5：预算调高后把挂起的排队任务放回队列（只入队，等巡检真正启动）
        if budget > old:
            resumed = db.resume_blocked_runs(pid)
            if resumed:
                db.add_audit(0, "budget", "预算调高，恢复排队任务",
                             {"budget": budget, "resumed": resumed}, project_id=pid)
    return jsonify({"ok": True, "project": db.get_project(pid)})


@bp.delete("/api/projects/<int:pid>")
def api_delete_project(pid):
    own_project_or_404(pid, "manage")
    project = db.get_project(pid)
    if project and project.get("kind") == "personal":
        return jsonify({"error": "个人工作区不能删除"}), 400
    if not db.delete_project(pid):
        return jsonify({"error": "无法删除项目"}), 400
    return jsonify({"ok": True})


@bp.get("/api/projects/<int:pid>/shares")
def api_list_project_shares(pid):
    own_project_or_404(pid, "share")
    return jsonify([_share_public(s) for s in db.list_project_share_links(pid)])


@bp.post("/api/projects/<int:pid>/shares")
def api_create_project_share(pid):
    own_project_or_404(pid, "share")
    d = request.get_json(force=True) or {}
    try:
        p = _share_params(d)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    token = auth.make_share_token()
    db.add_share_link(token, 0, project_id=pid, password_hash=p["password_hash"],
                      salt=p["salt"], expires_at=p["expires_at"],
                      max_views=p["max_views"], redact=p["redact"])
    return jsonify({"ok": True, "share": _share_public(db.get_share_link(token))})


@bp.get("/api/projects/<int:pid>/messages")
def api_project_messages(pid):
    own_project_or_404(pid)
    return jsonify({"items": db.list_project_messages(pid, uid=g._auth_user["id"],
                                                      limit=int(request.args.get("limit") or 100))})


@bp.post("/api/projects/<int:pid>/messages")
def api_project_message_add(pid):
    own_project_or_404(pid, "write")
    d = request.get_json(force=True) or {}
    content = str(d.get("content") or "").strip()
    if not content:
        return jsonify({"error": "消息不能为空"}), 400
    mid = db.add_project_message(pid, "user", content[:2000],
                                 {"exp_id": int(d.get("exp_id") or 0)}, uid=g._auth_user["id"])
    return jsonify({"ok": True, "id": mid})


# ---------------- 项目任务清单：实验 / 负责人 / 预计与完成时间 ----------------

def _task_ts(value, field="时间"):
    """任务时间统一收成 epoch 秒：前端传数字，接口也接受 ISO 字符串。"""
    if value in (None, ""):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        raise ValueError(f"{field}格式不正确")


def _task_experiment(pid, eid):
    """任务关联的实验必须属于本项目，避免把别的项目实验挂进来。"""
    exp = db.get_experiment(int(eid or 0))
    if not exp or int(exp.get("project_id") or 0) != int(pid):
        return None
    return exp


def _task_assignee(pid, uid):
    """负责人必须是项目成员，保证「谁做」有权限看得到项目。"""
    return db.q1("SELECT user_id FROM project_members WHERE project_id=? AND user_id=?",
                 (int(pid), int(uid or 0)))


@bp.get("/api/projects/<int:pid>/tasks")
def api_project_tasks(pid):
    own_project_or_404(pid)
    return jsonify({"items": db.list_project_tasks(pid),
                    "role": db.get_project_role(pid, uid=g._auth_user["id"]),
                    "open": db.count_open_project_tasks(pid)})


@bp.post("/api/projects/<int:pid>/tasks")
def api_project_task_add(pid):
    own_project_or_404(pid, "write")
    d = request.get_json(force=True) or {}
    eid = int(d.get("experiment_id") or 0)
    assignee = int(d.get("assignee_id") or 0)
    if not _task_experiment(pid, eid):
        return jsonify({"error": "请选择本项目里的实验"}), 400
    if not _task_assignee(pid, assignee):
        return jsonify({"error": "负责人必须是项目成员"}), 400
    try:
        due = _task_ts(d.get("due_at"), "预计完成时间")
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    tid = db.add_project_task(pid, eid, assignee, due_at=due,
                              title=str(d.get("title") or "").strip()[:120],
                              uid=g._auth_user["id"])
    db.add_audit(0, "project", "创建任务",
                 {"task_id": int(tid), "experiment_id": eid, "assignee_id": assignee,
                  "due_at": due}, uid=g._auth_user["id"], project_id=pid)
    return jsonify({"ok": True, "id": tid,
                    "items": db.list_project_tasks(pid)})


@bp.put("/api/projects/<int:pid>/tasks/<int:tid>")
def api_project_task_update(pid, tid):
    own_project_or_404(pid)
    task = db.get_project_task(tid, pid)
    if not task:
        return jsonify({"error": "任务不存在"}), 404
    uid = int(g._auth_user["id"])
    can_write = db.role_allows(db.get_project_role(pid, uid), "write")
    is_assignee = int(task.get("assignee_id") or 0) == uid
    if not can_write and not is_assignee:
        return jsonify({"error": "只有项目编辑者或负责人可以更新任务"}), 403
    d = request.get_json(force=True) or {}
    updates = {}
    try:
        actual = None
        if "completed_at" in d:
            actual = _task_ts(d.get("completed_at"), "实际完成时间")
        if "status" in d:
            status = str(d.get("status") or "").strip().lower()
            if status not in db.TASK_STATUSES:
                return jsonify({"error": "任务状态只能是 todo / doing / done"}), 400
            updates["status"] = status
            # 标记完成时自动落「实际完成时间」；重新打开则清空，避免假完成
            if status == "done":
                updates["completed_at"] = (actual or float(task.get("completed_at") or 0)
                                           or db.now())
            else:
                updates["completed_at"] = actual if actual is not None else 0.0
        elif actual is not None:
            # 只改「实际完成时间」时，填了时间就等于完成；清空时间不改状态
            if actual > 0:
                updates["completed_at"] = actual
                if task.get("status") != "done":
                    updates["status"] = "done"
            elif task.get("status") != "done":
                updates["completed_at"] = 0.0
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if can_write:
        try:
            if "due_at" in d:
                updates["due_at"] = _task_ts(d.get("due_at"), "预计完成时间")
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if "assignee_id" in d:
            assignee = int(d.get("assignee_id") or 0)
            if not _task_assignee(pid, assignee):
                return jsonify({"error": "负责人必须是项目成员"}), 400
            updates["assignee_id"] = assignee
        if "experiment_id" in d:
            eid = int(d.get("experiment_id") or 0)
            if not _task_experiment(pid, eid):
                return jsonify({"error": "请选择本项目里的实验"}), 400
            updates["experiment_id"] = eid
        if "title" in d:
            updates["title"] = str(d.get("title") or "").strip()[:120]
    elif any(k in d for k in ("assignee_id", "experiment_id", "due_at", "title")):
        return jsonify({"error": "负责人只能更新任务状态与实际完成时间"}), 403
    db.update_project_task(tid, pid, **updates)
    if updates:
        db.add_audit(0, "project", "更新任务",
                     {"task_id": int(tid), "fields": sorted(updates)},
                     uid=uid, project_id=pid)
    return jsonify({"ok": True, "items": db.list_project_tasks(pid)})


@bp.delete("/api/projects/<int:pid>/tasks/<int:tid>")
def api_project_task_delete(pid, tid):
    own_project_or_404(pid, "write")
    if not db.get_project_task(tid, pid):
        return jsonify({"error": "任务不存在"}), 404
    db.delete_project_task(tid, pid)
    db.add_audit(0, "project", "删除任务", {"task_id": int(tid)},
                 uid=g._auth_user["id"], project_id=pid)
    return jsonify({"ok": True, "items": db.list_project_tasks(pid)})


@bp.get("/api/projects/<int:pid>/datasets")
def api_project_datasets(pid):
    own_project_or_404(pid)
    return jsonify({"items": db.list_project_datasets(pid, uid=g._auth_user["id"])})


@bp.post("/api/projects/<int:pid>/datasets")
def api_project_dataset_add(pid):
    own_project_or_404(pid, "write")
    d = request.get_json(force=True) or {}
    did = db.add_project_dataset(
        pid, d.get("name"), uid=g._auth_user["id"], version=str(d.get("version") or ""),
        paper=str(d.get("paper") or ""), evidence=str(d.get("evidence") or ""),
        url=str(d.get("url") or ""), url_type=str(d.get("url_type") or ""),
        license_name=str(d.get("license") or ""), status=str(d.get("status") or "candidate"))
    if not did:
        return jsonify({"error": "数据集名称不能为空"}), 400
    return jsonify({"ok": True, "id": did})


@bp.post("/api/projects/<int:pid>/datasets/<int:did>/stats")
def api_project_dataset_stats(pid, did):
    """F18：登记某个数据版本的数据画像（行数 / 字段缺失率 / 类别分布）。"""
    own_project_or_404(pid, "write")
    row = db.q1("SELECT id FROM project_datasets WHERE id=? AND project_id=?", (did, pid))
    if not row:
        return jsonify({"error": "数据集不存在"}), 404
    d = request.get_json(force=True) or {}
    sid = db.set_dataset_stats(did, pid, rows=d.get("rows") or 0,
                               fields=d.get("fields"), classes=d.get("classes"),
                               source=d.get("source") or "manual",
                               uid=g._auth_user["id"])
    st = db.dataset_stats_latest(did)
    return jsonify({"ok": True, "id": sid, "stats": st})


@bp.get("/api/projects/<int:pid>/datasets/diff")
def api_project_dataset_diff(pid):
    """F18：两个数据版本的 diff + 「哪些 run 跨了版本」。"""
    own_project_or_404(pid)
    try:
        a = int(request.args.get("a") or 0)
        b = int(request.args.get("b") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "a / b 需为数据集 id"}), 400
    if not a or not b:
        return jsonify({"error": "请选择两个数据集版本"}), 400
    if a == b:
        return jsonify({"error": "请选择两个不同的版本"}), 400
    out = db.dataset_version_diff(a, b, project_id=pid)
    if out.get("error"):
        return jsonify(out), 404
    return jsonify(out)


@bp.post("/api/projects/<int:pid>/datasets/collect")
def api_project_datasets_collect(pid):
    own_project_or_404(pid, "write")
    d = request.get_json(force=True) or {}
    result = kaka.collect_datasets(
        pid, d.get("query"), d.get("papers"), uid=g._auth_user["id"],
        year_from=int(d.get("year_from") or 0) or None,
        year_to=int(d.get("year_to") or 0) or None)
    return jsonify(result), (200 if result.get("ok") else 403)


@bp.post("/api/projects/<int:pid>/datasets/adopt")
def api_project_datasets_adopt(pid):
    own_project_or_404(pid, "write")
    d = request.get_json(force=True) or {}
    return jsonify(kaka.adopt_datasets(pid, d.get("candidates"), uid=g._auth_user["id"]))


@bp.put("/api/projects/<int:pid>/datasets/<int:did>")
def api_project_dataset_update(pid, did):
    own_project_or_404(pid, "write")
    d = request.get_json(force=True) or {}
    allowed = {k: d[k] for k in ("name", "version", "paper", "evidence", "url", "url_type",
                                 "license", "status") if k in d}
    if not db.update_project_dataset(did, pid, allowed, uid=g._auth_user["id"]):
        return jsonify({"error": "没有可更新的字段或数据集不存在"}), 400
    return jsonify({"ok": True})


@bp.delete("/api/projects/<int:pid>/datasets/<int:did>")
def api_project_dataset_delete(pid, did):
    own_project_or_404(pid, "write")
    db.delete_project_dataset(did, pid, uid=g._auth_user["id"])
    return jsonify({"ok": True})


# ---- 第十九版 G2：数据清单 / 重叠 / 泄漏 ----

def _dataset_host(pid, host_id, uid):
    """解析这次清单扫描用哪台执行机；只允许项目成员名下的主机。"""
    owner = int((db.get_project(pid) or {}).get("owner_id") or 0)
    rows = db.q("""SELECT id, user_id FROM hosts
                   WHERE user_id=? OR user_id IN
                     (SELECT user_id FROM project_members WHERE project_id=?)""",
                (owner, int(pid)))
    allowed = {int(r["id"]): int(r["user_id"]) for r in rows}
    hid = int(host_id or 0)
    if hid:
        if hid not in allowed:
            return None, None
        return hid, db.get_host(hid, uid=allowed[hid], include_secrets=True)
    hid = db.ensure_local_host(uid)
    return hid, db.get_host(hid, uid=uid, include_secrets=True)


def _dataset_or_404(pid, did):
    row = db.q1("SELECT * FROM project_datasets WHERE id=? AND project_id=?",
                (int(did), int(pid)))
    if not row:
        return None
    return dict(row)


@bp.post("/api/projects/<int:pid>/datasets/<int:did>/manifest")
def api_project_dataset_manifest(pid, did):
    """在数据副本所在机器上扫描文件清单；空目录 / URL 数据明确说明未检查。"""
    own_project_or_404(pid, "write")
    ds = _dataset_or_404(pid, did)
    if not ds:
        return jsonify({"error": "数据集不存在"}), 404
    d = request.get_json(silent=True) or {}
    hid, host = _dataset_host(pid, d.get("host_id"), g._auth_user["id"])
    if not host:
        return jsonify({"error": "找不到可用的执行机"}), 400
    result = data_manifest.generate(ds, host)
    if not result.get("ok"):
        return jsonify({"error": result.get("error") or "生成清单失败"}), 400
    n = data_manifest.save_manifest(ds, result["files"], result["meta"])
    info = db.dataset_manifest_info(did)
    leak = data_manifest.leak(did)
    db.add_audit(0, "dataset", "生成数据文件清单",
                 {"dataset_id": int(did), "host_id": int(hid or 0), "files": n},
                 uid=g._auth_user["id"], project_id=pid)
    return jsonify({"ok": True, "files": n, "info": info,
                    "leak": {"cross_split_ratio": leak["cross_split_ratio"],
                             "cross_split_groups": leak["cross_split_groups"][:50],
                             "split_counts": leak["split_counts"],
                             "sampled": leak["sampled"]}})


@bp.get("/api/projects/<int:pid>/datasets/<int:did>/leak")
def api_project_dataset_leak(pid, did):
    own_project_or_404(pid)
    if not _dataset_or_404(pid, did):
        return jsonify({"error": "数据集不存在"}), 404
    return jsonify(data_manifest.leak(did))


@bp.get("/api/projects/<int:pid>/datasets/overlap")
def api_project_dataset_overlap(pid):
    own_project_or_404(pid)
    try:
        a = int(request.args.get("a") or 0)
        b = int(request.args.get("b") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "a / b 需为数据集 id"}), 400
    if not a or not b or a == b:
        return jsonify({"error": "请选择两个不同的数据版本"}), 400
    if not _dataset_or_404(pid, a) or not _dataset_or_404(pid, b):
        return jsonify({"error": "数据集不存在"}), 404
    return jsonify(data_manifest.overlap(pid, a, b))


@bp.put("/api/projects/<int:pid>/datasets/check-settings")
def api_project_dataset_check_settings(pid):
    """项目级：严格模式下跨 split 重复从提醒升级为阻塞。"""
    own_project_or_404(pid, "write")
    d = request.get_json(force=True) or {}
    strict = bool(d.get("strict"))
    db.set_dataset_strict(pid, strict)
    db.add_audit(0, "dataset", "数据检查严格模式",
                 {"strict": strict}, uid=g._auth_user["id"], project_id=pid)
    return jsonify({"ok": True, "strict": strict})




@bp.get("/api/projects/<int:pid>/run-settings")
def api_project_run_settings(pid):
    """第二十版：项目级运行开关（H3 必须试跑 / H4 ETA 提醒）。"""
    own_project_or_404(pid, "read")
    row = db.q1("SELECT COALESCE(require_smoke,0) AS require_smoke, "
                "COALESCE(eta_alerts,1) AS eta_alerts FROM projects WHERE id=?",
                (int(pid),)) or {}
    return jsonify({"require_smoke": bool(row.get("require_smoke")),
                    "eta_alerts": bool(row.get("eta_alerts", 1))})


@bp.put("/api/projects/<int:pid>/run-settings")
def api_project_run_settings_set(pid):
    own_project_or_404(pid, "write")
    d = request.get_json(force=True) or {}
    fields, args = [], []
    if "require_smoke" in d:
        fields.append("require_smoke=?")
        args.append(1 if d.get("require_smoke") else 0)
    if "eta_alerts" in d:
        fields.append("eta_alerts=?")
        args.append(1 if d.get("eta_alerts") else 0)
    if not fields:
        return jsonify({"error": "没有要修改的开关"}), 400
    args.append(int(pid))
    db.ex("UPDATE projects SET %s WHERE id=?" % ", ".join(fields), tuple(args))
    db.add_audit(0, "run", "项目运行开关",
                 {k: bool(d.get(k)) for k in ("require_smoke", "eta_alerts")
                  if k in d}, uid=g._auth_user["id"], project_id=pid)
    return api_project_run_settings(pid)


@bp.get("/api/projects/<int:pid>/eta-summary")
def api_project_eta_summary(pid):
    """H4：项目按月看「ETA 准不准」，只做参考，不参与自动决策。"""
    own_project_or_404(pid, "read")
    from core.analysis import eta as eta_mod
    return jsonify(eta_mod.project_summary(pid, month=request.args.get("month")))


# ---- 第十九版 G5：项目级阶段报告 ----

def _report_range(args):
    def parse(value, end=False):
        text = str(value or "").strip()
        if not text:
            return 0.0
        try:
            return float(text)
        except (TypeError, ValueError):
            pass
        try:
            dt = datetime.strptime(text, "%Y-%m-%d")
            ts = time.mktime(dt.timetuple())
            return ts + (86399 if end else 0)
        except ValueError:
            return 0.0
    return parse(args.get("from"), False), parse(args.get("to"), True)


def _project_report_data(pid):
    from core.analysis import project_report
    ids = [x for x in (request.args.get("experiments") or "").split(",") if x.strip()]
    start, end = _report_range(request.args)
    return project_report.build(pid, experiment_ids=ids, start=start, end=end,
                                limit=int(request.args.get("limit") or 50))


@bp.get("/api/projects/<int:pid>/report.md")
def api_project_report_md(pid):
    own_project_or_404(pid, "read")
    from core.analysis import project_report
    body = project_report.markdown(_project_report_data(pid))
    from flask import Response
    return Response(body, mimetype="text/markdown; charset=utf-8", headers={
        "Content-Disposition": "attachment; filename*=UTF-8''project%s-report.md" % pid})


@bp.get("/api/projects/<int:pid>/report.html")
def api_project_report_html(pid):
    own_project_or_404(pid, "read")
    from core.analysis import project_report
    from flask import Response
    body = project_report.html(_project_report_data(pid))
    return Response(body, mimetype="text/html; charset=utf-8")


@bp.get("/api/projects/<int:pid>/report.docx")
def api_project_report_docx(pid):
    own_project_or_404(pid, "read")
    from core.analysis import project_report
    from flask import Response
    try:
        body = project_report.docx_bytes(_project_report_data(pid))
    except ImportError:
        return jsonify({"error": "服务器未安装 python-docx，无法导出 Word；"
                                 "请用 HTML 打印或导出 Markdown"}), 501
    return Response(body, mimetype="application/vnd.openxmlformats-officedocument."
                                    "wordprocessingml.document", headers={
        "Content-Disposition": "attachment; filename*=UTF-8''project%s-report.docx" % pid})

@bp.get("/api/projects/<int:pid>/gpu/resources")
def api_project_gpu_resources(pid):
    own_project_or_404(pid)
    return jsonify({
        "items": db.list_project_gpu_resources(pid, uid=g._auth_user["id"]),
        "hosts": db.list_project_hosts(pid),
        "members": db.list_project_members(pid),
        "idle": db.gpu_idle_candidates(pid),
    })


@bp.post("/api/projects/<int:pid>/gpu/resources")
def api_project_gpu_resource_add(pid):
    own_project_or_404(pid, "write")
    d = request.get_json(silent=True) or {}
    host_id = int(d.get("host_id") or 0)
    gpu_index = int(d.get("gpu_index") or 0)
    rid = db.add_project_gpu_resource(
        pid, host_id, gpu_index,
        d.get("name") or "", d.get("memory_mb") or 0, d.get("note") or "",
        uid=g._auth_user["id"])
    if rid == -1:
        return jsonify({"error": "先选择这张卡所在的服务器"}), 400
    if not rid:
        owner = db.gpu_resource_owner(host_id, gpu_index)
        name = (owner or {}).get("project_name") or "其他项目"
        return jsonify({"error": "GPU %d 已登记在项目「%s」名下，同一张卡全组只能登记一次"
                                 % (gpu_index, name)}), 400
    return jsonify({"ok": True, "id": rid})


@bp.put("/api/projects/<int:pid>/gpu/resources/<int:rid>")
def api_project_gpu_resource_update(pid, rid):
    own_project_or_404(pid, "write")
    d = request.get_json(silent=True) or {}
    fields = {k: d[k] for k in ("name", "memory_mb", "status", "note", "owner_id") if k in d}
    if not fields:
        return jsonify({"error": "没有可更新的字段"}), 400
    if fields.get("status") not in (None, "active", "maintenance", "offline"):
        return jsonify({"error": "状态无效"}), 400
    db.update_project_gpu_resource(rid, pid, fields, uid=g._auth_user["id"])
    return jsonify({"ok": True})


@bp.delete("/api/projects/<int:pid>/gpu/resources/<int:rid>")
def api_project_gpu_resource_delete(pid, rid):
    own_project_or_404(pid, "write")
    if not db.delete_project_gpu_resource(rid, pid, uid=g._auth_user["id"]):
        return jsonify({"error": "还有排队或使用中的日程，不能删除"}), 400
    return jsonify({"ok": True})


@bp.get("/api/projects/<int:pid>/gpu/schedule")
def api_project_gpu_schedule(pid):
    own_project_or_404(pid)
    return jsonify({"items": db.list_project_gpu_reservations(pid, uid=g._auth_user["id"])})


@bp.post("/api/projects/<int:pid>/gpu/schedule")
def api_project_gpu_schedule_add(pid):
    own_project_or_404(pid, "write")
    d = request.get_json(silent=True) or {}
    try:
        start, end = float(d.get("start_at")), float(d.get("end_at"))
    except (TypeError, ValueError):
        return jsonify({"error": "时间格式无效"}), 400
    rid = int(d.get("resource_id") or 0)
    # F12：近 30 天爽约 ≥2 次的成员，单次预约窗口先限制在 2 小时
    if end - start > 2 * 3600:
        try:
            noshow = db.gpu_noshow_count(pid, g._auth_user["id"], days=30)
        except Exception:
            noshow = 0
        if noshow >= 2:
            return _fail("你近 30 天有 %d 次预约未使用，单次预约暂限 2 小时" % noshow,
                         409, max_window_sec=7200)
    conflicts = db.find_gpu_conflicts(rid, start, end)
    if conflicts:
        c0 = conflicts[0]
        msg = "该时段已被项目「%s」的实验「%s」占用" % (
            c0.get("project_name") or "其他项目", c0.get("experiment_title") or "实验")
        return jsonify({"error": msg, "conflicts": conflicts}), 409
    sid = db.add_project_gpu_reservation(
        pid, rid, start, end, d.get("experiment_id") or 0, d.get("note") or "",
        uid=g._auth_user["id"], command=d.get("command") or "")
    if not sid:
        return jsonify({"error": "资源不可用或时间无效"}), 400
    return jsonify({"ok": True, "id": sid})


@bp.put("/api/projects/<int:pid>/gpu/schedule/<int:sid>")
def api_project_gpu_schedule_update(pid, sid):
    own_project_or_404(pid, "write")
    d = request.get_json(silent=True) or {}
    fields = {}
    for k in ("start_at", "end_at"):
        if k in d:
            try:
                fields[k] = float(d[k])
            except (TypeError, ValueError):
                return jsonify({"error": "时间格式无效"}), 400
    for k in ("experiment_id", "note", "resource_id", "command"):
        if k in d:
            fields[k] = d[k]
    if not fields:
        return jsonify({"error": "没有可更新的字段"}), 400
    row = db.q1("SELECT resource_id, start_at, end_at FROM project_gpu_reservations "
                "WHERE id=? AND project_id=?", (sid, pid))
    if not row:
        return jsonify({"error": "日程不存在"}), 404
    rid = int(fields.get("resource_id") or row["resource_id"])
    start = fields.get("start_at", row["start_at"])
    end = fields.get("end_at", row["end_at"])
    conflicts = db.find_gpu_conflicts(rid, start, end, exclude_id=sid)
    if conflicts:
        c0 = conflicts[0]
        msg = "该时段已被项目「%s」的实验「%s」占用" % (
            c0.get("project_name") or "其他项目", c0.get("experiment_title") or "实验")
        return jsonify({"error": msg, "conflicts": conflicts}), 409
    db.update_project_gpu_reservation(sid, pid, fields, uid=g._auth_user["id"])
    return jsonify({"ok": True})


@bp.delete("/api/projects/<int:pid>/gpu/schedule/<int:sid>")
def api_project_gpu_schedule_cancel(pid, sid):
    own_project_or_404(pid, "write")
    db.cancel_project_gpu_reservation(sid, pid, uid=g._auth_user["id"])
    return jsonify({"ok": True})


@bp.post("/api/projects/<int:pid>/reservation-settings")
def api_project_reservation_settings(pid):
    """F13：项目级「预约到点自动启动」开关。"""
    own_project_or_404(pid, "write")
    d = request.get_json(silent=True) or {}
    on = bool(d.get("auto_start"))
    db.set_project_auto_start(pid, on)
    db.add_audit(0, "gpu", "调整预约自动启动", {"auto_start": on},
                 decision="开启" if on else "关闭", project_id=pid)
    return jsonify({"ok": True, "auto_start": on})


@bp.post("/api/projects/<int:pid>/gpu/remind")
def api_project_gpu_remind(pid):
    own_project_or_404(pid, "write")
    from core import kaka
    sent = kaka.notify_idle_gpu(pid, uid=g._auth_user["id"])
    return jsonify({"ok": True, "sent": sent})


@bp.get("/api/projects/<int:pid>/usage")
def api_project_usage(pid):
    own_project_or_404(pid)
    month = (request.args.get("month") or "").strip() or None
    return jsonify(db.project_usage(pid, month))


@bp.get("/api/projects/<int:pid>/invites")
def api_project_invites(pid):
    own_project_or_404(pid, "manage")
    items = db.list_project_invites(pid, uid=g._auth_user["id"])
    for it in items:
        it["url"] = "/invite/%s" % it["token"]
    return jsonify({"items": items,
                    "requests": db.list_join_requests(pid, uid=g._auth_user["id"])})


@bp.post("/api/projects/<int:pid>/invites")
def api_project_invite_create(pid):
    own_project_or_404(pid, "manage")
    d = request.get_json(silent=True) or {}
    inv = db.create_project_invite(pid, d.get("role") or "viewer",
                                   d.get("hours") or 72, d.get("max_uses") or 0,
                                   uid=g._auth_user["id"])
    if not inv:
        return jsonify({"error": "邀请角色只能是 viewer 或 editor"}), 400
    db.add_audit(0, "project", "生成邀请链接",
                 {"project_id": int(pid), "role": inv["role"],
                  "max_uses": int(inv.get("max_uses") or 0)},
                 uid=g._auth_user["id"], project_id=pid)
    return jsonify({"ok": True, "invite": inv, "url": "/invite/%s" % inv["token"]})


@bp.delete("/api/projects/<int:pid>/invites/<int:iid>")
def api_project_invite_revoke(pid, iid):
    own_project_or_404(pid, "manage")
    db.revoke_project_invite(iid, pid, uid=g._auth_user["id"])
    db.add_audit(0, "project", "撤销邀请链接",
                 {"project_id": int(pid), "invite_id": int(iid)},
                 uid=g._auth_user["id"], project_id=pid)
    return jsonify({"ok": True})


@bp.post("/api/projects/<int:pid>/join-requests/<int:rid>")
def api_join_request_decide(pid, rid):
    own_project_or_404(pid, "manage")
    d = request.get_json(silent=True) or {}
    if not db.decide_join_request(rid, pid, bool(d.get("approve")), uid=g._auth_user["id"]):
        return jsonify({"error": "申请不存在或已处理"}), 400
    return jsonify({"ok": True,
                    "requests": db.list_join_requests(pid, uid=g._auth_user["id"]),
                    "members": db.list_project_members(pid)})


@bp.get("/api/projects/<int:pid>/board")
def api_project_board(pid):
    own_project_or_404(pid, "read")
    return jsonify(db.project_board(pid))


@bp.get("/api/projects/<int:pid>/conclusions")
def api_conclusions(pid):
    own_project_or_404(pid, "read")
    try:
        db.refresh_stale_conclusions()      # A6：证据 run 没了的 verified 结论先降级
    except Exception:
        pass
    return jsonify({"items": db.list_conclusions(
        pid, search=(request.args.get("q") or "").strip(),
        limit=int(request.args.get("limit") or 100))})


@bp.post("/api/projects/<int:pid>/conclusions")
def api_conclusion_add(pid):
    own_project_or_404(pid, "write")
    d = request.get_json(force=True) or {}
    title = str(d.get("title") or "").strip()
    if len(title) < 4:
        return _fail("结论标题至少 4 个字", 400)
    evidence = d.get("evidence")
    if not isinstance(evidence, list):
        evidence = []
    cid = db.add_conclusion(
        pid, title, body=d.get("body") or "", conditions=d.get("conditions") or "",
        counterexamples=d.get("counterexamples") or "", tags=d.get("tags") or "",
        evidence=evidence[:20],
        source_experiment_id=int(d.get("source_experiment_id") or 0),
        source_run_id=int(d.get("source_run_id") or 0),
        uid=g._auth_user["id"])
    if not cid:
        return _fail("创建失败", 400)
    db.add_audit(d.get("source_experiment_id") or 0, "conclusion", "沉淀结论卡",
                 {"conclusion_id": cid, "title": title}, decision="已创建",
                 project_id=pid)
    return jsonify({"ok": True, "id": cid})


@bp.put("/api/projects/<int:pid>/conclusions/<int:cid>")
def api_conclusion_update(pid, cid):
    own_project_or_404(pid, "write")
    d = request.get_json(force=True) or {}
    db.update_conclusion(cid, pid, d, uid=g._auth_user["id"])
    return jsonify({"ok": True, "item": db.get_conclusion(cid, pid)})


@bp.delete("/api/projects/<int:pid>/conclusions/<int:cid>")
def api_conclusion_delete(pid, cid):
    own_project_or_404(pid, "write")
    db.delete_conclusion(cid, pid, uid=g._auth_user["id"])
    return jsonify({"ok": True})


# ---------- A6：证据溯源 ----------
def _conclusion_guard(c, action="read"):
    """项目结论走项目角色；个人工作区（project_id=0）只能本人访问。"""
    pid = int(c.get("project_id") or 0)
    if pid:
        own_project_or_404(pid, action)
        return None
    if int(c.get("user_id") or 0) != int(g._auth_user["id"]):
        return _fail("无权访问该结论", 403)
    return None


@bp.get("/api/projects/<int:pid>/conclusions/<int:cid>/trace")
def api_conclusion_trace(pid, cid):
    """结论 → 证据 run / 指标点 / 生成时的复核状态。"""
    own_project_or_404(pid, "read")
    data = db.conclusion_trace(cid)
    if not data or int(data["conclusion"].get("project_id") or 0) != int(pid):
        return _fail("结论不存在", 404)
    return jsonify(data)


@bp.get("/api/conclusions/<int:cid>/trace")
def api_conclusion_trace_global(cid):
    c = db.get_conclusion(cid)
    if not c:
        return _fail("结论不存在", 404)
    bad = _conclusion_guard(c, "read")
    if bad:
        return bad
    return jsonify(db.conclusion_trace(cid))


@bp.get("/api/projects/<int:pid>/conclusions/<int:cid>/history")
def api_conclusion_history(pid, cid):
    own_project_or_404(pid, "read")
    c = db.get_conclusion(cid, pid)
    if not c:
        return _fail("结论不存在", 404)
    return jsonify({"items": db.conclusion_history(cid)})


@bp.get("/api/conclusions/<int:cid>/history")
def api_conclusion_history_global(cid):
    c = db.get_conclusion(cid)
    if not c:
        return _fail("结论不存在", 404)
    bad = _conclusion_guard(c, "read")
    if bad:
        return bad
    return jsonify({"items": db.conclusion_history(cid)})


@bp.post("/api/conclusions/<int:cid>/verify")
def api_conclusion_verify(cid):
    """人工复核：verified / unverified（stale 由系统自动标）。"""
    c = db.get_conclusion(cid)
    if not c:
        return _fail("结论不存在", 404)
    bad = _conclusion_guard(c, "write")
    if bad:
        return bad
    pid = int(c["project_id"] or 0)
    d = request.get_json(silent=True) or {}
    ok = db.verify_conclusion(cid, pid, g._auth_user["id"],
                              status=d.get("status") or "verified",
                              note=d.get("note") or "")
    if not ok:
        return _fail("状态只能是 verified / unverified / stale", 400)
    return jsonify({"ok": True, "item": db.get_conclusion(cid, pid)})


@bp.get("/api/projects/<int:pid>/templates")
def api_project_templates(pid):
    own_project_or_404(pid, "read")
    return jsonify({"items": db.list_project_templates(pid)})


@bp.post("/api/projects/<int:pid>/templates")
def api_project_template_add(pid):
    own_project_or_404(pid, "write")
    d = request.get_json(force=True) or {}
    name = str(d.get("name") or "").strip()
    if not name:
        return _fail("请填写模板名", 400)
    if d.get("experiment_id"):
        exp = db.get_experiment(int(d["experiment_id"]), uid=g._auth_user["id"])
        if not exp or int(exp.get("project_id") or 0) != int(pid):
            return _fail("来源实验不属于该项目", 400)
        tid = db.add_project_template(
            pid, name, innovation=exp.get("innovation") or "",
            plan=json.loads(exp.get("plan_json") or "{}"),
            code=json.loads(exp.get("code_json") or "{}"),
            criteria=json.loads(exp.get("criteria_json") or "{}"),
            command=d.get("command") or "",
            monthly_budget=float(exp.get("monthly_budget") or 0),
            uid=g._auth_user["id"])
    else:
        tid = db.add_project_template(
            pid, name, innovation=d.get("innovation") or "",
            plan=d.get("plan") or {}, code=d.get("code") or {},
            criteria=d.get("criteria") or {},
            host_id=int(d.get("host_id") or 0), command=d.get("command") or "",
            monthly_budget=float(d.get("monthly_budget") or 0),
            uid=g._auth_user["id"])
    if not tid:
        return _fail("保存模板失败", 400)
    return jsonify({"ok": True, "id": tid})


@bp.delete("/api/projects/<int:pid>/templates/<int:tid>")
def api_project_template_delete(pid, tid):
    own_project_or_404(pid, "write")
    db.delete_project_template(tid, pid, uid=g._auth_user["id"])
    return jsonify({"ok": True})


@bp.get("/api/projects/<int:pid>/gpu/reconcile")
def api_gpu_reconcile(pid):
    own_project_or_404(pid, "read")
    days = max(1, min(90, int(request.args.get("days") or 14)))
    return jsonify(db.gpu_reconcile(pid, days=days))


@bp.get("/api/projects/<int:pid>/friends-candidates")
def api_project_friend_candidates(pid):
    own_project_or_404(pid, "manage")
    uid = int(g._auth_user["id"])
    items = []
    for f in social_friends.list_friends(uid):
        if not db.get_project_role(pid, f["id"]):
            items.append(f)
    return jsonify({"items": items})


@bp.post("/api/projects/<int:pid>/invites/friends")
def api_project_invite_friends(pid):
    own_project_or_404(pid, "manage")
    uid = int(g._auth_user["id"])
    d = request.get_json(silent=True) or {}
    role = "editor" if d.get("role") == "editor" else "viewer"
    ids = [int(x) for x in (d.get("friend_ids") or [])][:20]
    if not ids:
        return jsonify({"error": "先选至少一位好友"}), 400
    project = db.get_project(pid) or {}
    invited = []
    for other in ids:
        if not social_friends.are_friends(uid, other):
            continue
        if db.get_project_role(pid, other):
            continue
        inv = db.create_project_invite(pid, role, 72, 1, uid=uid, invitee_id=other)
        if not inv:
            continue
        social_dm.send(uid, other, "project_invite", "", {
            "project_id": int(pid),
            "project_name": project.get("name") or "",
            "role": role,
            "token": inv["token"],
        })
        invited.append({"uid": other,
                        "username": (db.get_user(other) or {}).get("username") or "",
                        "token": inv["token"],
                        "url": "/invite/%s" % inv["token"], "role": role})
    if invited:
        db.add_audit(0, "project", "邀请好友加入项目",
                     {"project_id": int(pid), "count": len(invited), "role": role},
                     uid=uid, project_id=pid)
    return jsonify({"ok": True, "invited": invited})


@bp.get("/api/projects/<int:pid>/audit")
def api_project_audit(pid):
    """E2：项目级审计 —— 项目动作 + 该项目下实验的审计，按需导出 CSV。

    管理员审计页看全站；这一页给项目 owner/manager 看自己项目的账，
    权限走 `own_project_or_404(pid, "manage")`（审计含成员与权限动作）。
    """
    own_project_or_404(pid, "manage")
    try:
        page = max(1, int(request.args.get("page") or 1))
        size = min(200, max(1, int(request.args.get("size") or 50)))
    except (TypeError, ValueError):
        return jsonify({"error": "page / size 需为整数"}), 400
    action = (request.args.get("action") or "").strip()[:40]
    stage = (request.args.get("stage") or "").strip()[:20]
    keyword = (request.args.get("q") or "").strip()[:60]
    try:
        user_id = int(request.args.get("user_id") or 0)
        from_ts = float(request.args.get("from") or 0)
        to_ts = float(request.args.get("to") or 0)
        days = int(request.args.get("days") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "user_id / from / to / days 参数不合法"}), 400
    # U9：导出入口用「近 N 天」更直观；未显式给 from 时才生效，不覆盖精确区间
    if from_ts <= 0 and days > 0:
        from_ts = time.time() - days * 86400

    if (request.args.get("format") or "").lower() == "csv":
        rows = db.list_audit(page=1, size=5000, action=action, stage=stage,
                             keyword=keyword, user_id=user_id,
                             from_ts=from_ts, to_ts=to_ts, project_id=pid)["items"]
        return _csv_response(
            ["时间", "阶段", "动作", "决定", "操作人", "实验", "run", "明细"],
            [[time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["ts"])),
              r["stage"], r["action"], r.get("decision") or "",
              r.get("username") or "", r.get("experiment_title") or "",
              r.get("run_id") or "",
              json.dumps(r.get("detail") or {}, ensure_ascii=False)]
             for r in rows],
            "project-%s-audit.csv" % pid)

    out = db.list_audit(page=page, size=size, action=action, stage=stage,
                        keyword=keyword, user_id=user_id,
                        from_ts=from_ts, to_ts=to_ts, project_id=pid)
    out["project_id"] = pid
    out["facets"] = db.audit_facets(project_id=pid)
    return jsonify(out)
