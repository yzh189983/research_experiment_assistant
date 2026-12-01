"""项目路由：/api/projects*（成员、角色、影响面、项目级分享与聚合）。

从 app.py 拆出的第五批之二。项目是权限边界，所有成员改动都会写 audit_log，
这里的 helper 保持原样，不在这里做权限判断——统一走 web.deps.own_project_or_404。
"""
import json

from flask import Blueprint, g, jsonify, request

from core import auth, db, kaka
from core.social import dm as social_dm, friends as social_friends
from web.deps import _fail, _share_params, _share_public, own_project_or_404

bp = Blueprint("projects", __name__)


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
    return jsonify(out)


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
                  "cancelled_runs": freed["runs"]}, uid=g._auth_user["id"])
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
        db.ex("UPDATE projects SET monthly_budget=?, updated_at=? WHERE id=?",
              (budget, db.now(), pid))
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
    db.add_audit(pid, "gpu", "调整预约自动启动", {"auto_start": on},
                 decision="开启" if on else "关闭")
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
                  "max_uses": int(inv.get("max_uses") or 0)}, uid=g._auth_user["id"])
    return jsonify({"ok": True, "invite": inv, "url": "/invite/%s" % inv["token"]})


@bp.delete("/api/projects/<int:pid>/invites/<int:iid>")
def api_project_invite_revoke(pid, iid):
    own_project_or_404(pid, "manage")
    db.revoke_project_invite(iid, pid, uid=g._auth_user["id"])
    db.add_audit(0, "project", "撤销邀请链接",
                 {"project_id": int(pid), "invite_id": int(iid)}, uid=g._auth_user["id"])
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
                 {"conclusion_id": cid, "title": title}, decision="已创建")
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
                     uid=uid)
    return jsonify({"ok": True, "invited": invited})
