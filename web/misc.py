"""平台杂项路由：模板、全局检索、计划、时间线、用量、队列、GitHub、回收站、通知与卡片。

这些接口彼此不共享状态，只是历史上都长在 app.py 里，所以合到一块；
真正按域聚合的业务在 experiments / projects / runs / terminal / social 各模块。
"""
import threading

from flask import Blueprint, g, jsonify, request

import config
from core import auth, bus, crypto, db, extract, github, gitlineage
from core.experiment_templates import (BUILTIN_TEMPLATES, find_placeholders,
                                       public_view as builtin_public_view)
from core.social import endorse as social_endorse
from core.social import resource_share as social_resources
from web.deps import (_fail, _fmt_size, _ids_arg, _is_day, _max_active_runs,
                      _month_range, _rate_hit, _rate_key, _safe_json, _safe_url,
                      _too_many, _trash_exp_or_404, _trash_keep_days, log,
                      own_exp_or_404, own_project_or_404, own_run_or_404)

bp = Blueprint("misc", __name__)


@bp.get("/healthz")
def healthz():
    """T14：反代 / 容器探活。不鉴权，只暴露计数，不暴露业务数据。"""
    db_ok = True
    try:
        db.q1("SELECT 1")
    except Exception:
        db_ok = False
    payload = {"db": "ok" if db_ok else "fail",
               "sse_subscribers": bus.subscriber_count(),
               "threads": threading.active_count()}
    return jsonify(payload), (200 if db_ok else 503)


@bp.get("/api/templates")
def api_templates():
    """内置模板 + （可选）项目自定义模板（F11：带 project_id 时合并返回）。"""
    pid = _ids_arg(request.args.get("project_id"))
    own = []
    if pid:
        for t in db.list_project_templates(pid[0]):
            plan = _safe_json(t.get("plan_json"))
            code = _safe_json(t.get("code_json"))
            crit = _safe_json(t.get("criteria_json"))
            own.append({
                "id": "p%d" % t["id"], "name": t["name"],
                "innovation": t.get("innovation") or "",
                "plan": plan, "code": code, "criteria": crit,
                "host_id": t.get("host_id") or 0, "command": t.get("command") or "",
                "has_content": bool(plan),
                # F21：模板里出现了哪些 {{占位符}}，前端据此生成「填参数」表单
                "placeholders": find_placeholders(
                    [t.get("innovation") or "", plan, code, crit]),
                "custom": True})
    items = builtin_public_view() + own
    for item in items:                  # 内置模板也把占位符算出来
        if "placeholders" in item:
            continue
        src = next((b for b in BUILTIN_TEMPLATES if b["id"] == item["id"]), None)
        item["placeholders"] = find_placeholders(
            [item.get("innovation") or "", (src or {}).get("plan"),
             (src or {}).get("code"), (src or {}).get("criteria")]) if src else []
    return jsonify(items)


@bp.get("/api/conclusions")
def api_conclusions_global():
    """F16：跨项目结论检索（只搜当前用户可见的项目）。"""
    try:
        limit = min(100, max(1, int(request.args.get("limit") or 50)))
    except (TypeError, ValueError):
        limit = 50
    rows = db.search_conclusions(
        g._auth_user["id"],
        query=(request.args.get("q") or "").strip(),
        tag=(request.args.get("tag") or "").strip(),
        metric=(request.args.get("metric") or "").strip(),
        limit=limit)
    return jsonify({"items": rows, "count": len(rows)})


@bp.get("/api/knowledge/failures")
def api_failure_knowledge():
    """F19：失败知识库 —— 按 signature 聚合历史失败与「下次是否修好」。"""
    pid_raw = (request.args.get("project_id") or "").strip()
    pid = None
    if pid_raw:
        if not pid_raw.isdigit():
            return jsonify({"error": "project_id 需为整数"}), 400
        pid = int(pid_raw)
        own_project_or_404(pid, "read")
    return jsonify({"items": db.failure_knowledge(project_id=pid,
                                                  uid=g._auth_user["id"])})


@bp.post("/api/stats/compare")
def api_stats_compare():
    d = request.get_json(force=True) or {}
    a, b = d.get("a"), d.get("b")
    if not isinstance(a, dict) or not isinstance(b, dict):
        return jsonify({"error": "a / b 需为 {experiment_id, run_ids?} 结构"}), 400
    eid_a, eid_b = int(a.get("experiment_id")), int(b.get("experiment_id"))
    own_exp_or_404(eid_a, "read"); own_exp_or_404(eid_b, "read")
    metric = str(d.get("metric") or "").strip()
    if not metric:
        return jsonify({"error": "请指定指标名"}), 400
    runs_a = db.list_runs(eid_a); runs_b = db.list_runs(eid_b)
    if a.get("run_ids"):
        keep = {int(x) for x in a["run_ids"]}
        runs_a = [r for r in runs_a if r["id"] in keep]
    if b.get("run_ids"):
        keep = {int(x) for x in b["run_ids"]}
        runs_b = [r for r in runs_b if r["id"] in keep]
    from core import stats as stats_mod
    res = stats_mod.compare_groups(metric, runs_a, runs_b,
                                   aggregate=d.get("aggregate", "last"))
    # F18：两组用了不同数据版本时，指标差异可能只是换了数据
    res["data_versions"] = db.dataset_version_conflicts({"A": runs_a, "B": runs_b})
    return jsonify(res)


@bp.get("/api/plans")
def api_list_plans():
    start, end, month = _month_range(request.args.get("month"))
    pid = request.args.get("project_id", type=int) or 0
    eid = request.args.get("experiment_id", type=int) or 0
    return jsonify({"month": month, "start": start, "end": end,
                    "items": db.list_exp_plans(start, end, project_id=pid,
                                               experiment_id=eid),
                    "stats": db.exp_plan_stats(start, end)})


@bp.post("/api/plans")
def api_create_plan():
    d = request.get_json(force=True) or {}
    title = str(d.get("title") or "").strip()
    plan_date = str(d.get("plan_date") or "").strip()[:10]
    if not title:
        return jsonify({"error": "请填写计划标题"}), 400
    if len(title) > 120:
        return jsonify({"error": "标题请控制在 120 字以内"}), 400
    if not _is_day(plan_date):
        return jsonify({"error": "日期格式应为 YYYY-MM-DD"}), 400
    pid = db.create_exp_plan(plan_date, title,
                             project_id=d.get("project_id") or 0,
                             experiment_id=d.get("experiment_id") or 0,
                             est_hours=d.get("est_hours") or 0,
                             note=d.get("note") or "",
                             status=d.get("status") or "planned",
                             shared=1 if d.get("shared", 1) else 0)
    if not pid:
        return jsonify({"error": "创建失败：请检查日期、标题与关联对象"}), 400
    return jsonify({"ok": True, "item": db.get_exp_plan(pid)})


@bp.post("/api/plans/<int:plan_id>")
def api_update_plan(plan_id):
    if not db.get_exp_plan(plan_id):
        return jsonify({"error": "计划不存在"}), 404
    d = request.get_json(force=True) or {}
    if not db.update_exp_plan(plan_id, d):
        return jsonify({"error": "没有可更新的内容（检查日期/标题/状态）"}), 400
    return jsonify({"ok": True, "item": db.get_exp_plan(plan_id)})


@bp.post("/api/plans/<int:plan_id>/delete")
def api_delete_plan(plan_id):
    if not db.delete_exp_plan(plan_id):
        return jsonify({"error": "计划不存在或已删除"}), 404
    return jsonify({"ok": True})


@bp.get("/api/timeline")
def api_timeline():
    """T21：全局最近动态（只读，跨项目的本人可见事件）。

    归属说明：首页「最近动态」卡片走服务端渲染（`db.global_timeline`），
    这个 JSON 接口保留给 CLI / 外部看板 / 脚本拉取，不承载页面交互，改动需保持只读。
    """
    limit = min(max(request.args.get("limit", 80, type=int), 1), 500)
    return jsonify(db.global_timeline(limit=limit))


@bp.post("/api/audit")
def api_audit_ui():
    """记录前端交互确认/撤销等人环动作，遵循实验归属校验。"""
    body = request.get_json(silent=True) or {}
    eid = body.get("experiment_id")
    eid = int(eid) if eid else None
    detail = body.get("detail") or {}
    if not isinstance(detail, dict):
        detail = {"value": str(detail)[:500]}
    if eid:
        own_exp_or_404(eid, "write")
    db.add_audit(
        experiment_id=eid,
        stage="ui",
        action=str(body.get("action") or "ui_action")[:80],
        detail=detail,
        decision=str(body.get("decision") or "")[:500],
        actor="web",
    )
    return jsonify({"ok": True})


@bp.get("/api/usage")
def api_usage():
    return jsonify(db.usage_summary())


@bp.get("/api/run-queue")
def api_run_queue():
    """F22：运行队列（正在跑 + 排队中），可按项目过滤。"""
    pid_raw = request.args.get("project_id")
    pid = None
    if pid_raw:
        try:
            pid = int(pid_raw)
        except (TypeError, ValueError):
            return jsonify({"error": "project_id 需为整数"}), 400
        own_project_or_404(pid, "read")
    # 不带 project_id 时只看自己的队列，避免把别人的任务列表暴露出来
    items = db.list_run_queue(project_id=pid, limit=50,
                              uid=None if pid else g._auth_user["id"])
    for it in items:
        if it.get("state") == "queued":
            it["position"] = db.queue_position(it["id"])
    return jsonify({"max_active": _max_active_runs(), "active": db.active_run_count(),
                    "items": items})


@bp.post("/api/run-queue/<int:qid>/cancel")
def api_run_queue_cancel(qid):
    if not db.cancel_queued_run(qid, g._auth_user["id"]):
        return jsonify({"error": "只能取消自己排队中的任务"}), 400
    return jsonify({"ok": True})


@bp.post("/api/extract")
def api_extract():
    """把用户拖进来的文稿抽成纯文本（创新点、参考资料都走这里）。"""
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"error": "没有收到文件"}), 400
    try:
        text = extract.extract_bytes(f.filename, f.read())
    except extract.ExtractError as e:
        msg = crypto.redact(str(e))
        # 类型/内容不认 → 415；其余（太大、抽不出字）→ 400
        code = 415 if ("不支持的文件类型" in msg or "不是有效" in msg) else 400
        return jsonify({"error": msg}), code
    return jsonify({"text": text, "name": f.filename, "chars": len(text)})


def _github_public(row):
    """脱敏后的配置，Token 明文永不返回前端。"""
    return {
        "id": row["id"],
        "repo_full_name": row["repo_full_name"],
        "token_hint": row["token_hint"] or "",
        "default_branch": row["default_branch"] or "main",
        "provider": row.get("provider") or "github",
    }


@bp.get("/api/github/configs")
def api_github_configs():
    return jsonify([_github_public(r) for r in db.list_git_remotes()])


@bp.post("/api/github/configs")
def api_github_save_config():
    d = request.get_json(force=True) or {}
    repo = str(d.get("repo_full_name") or "").strip()
    token = str(d.get("token") or "").strip()
    branch = str(d.get("default_branch") or "main").strip() or "main"
    edit_id = d.get("id")
    try:
        gitlineage.validate_repo_full_name(repo)
        gitlineage.validate_branch(branch)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    existing = db.get_git_remote(edit_id) if edit_id else None
    if edit_id and not existing:
        return jsonify({"error": "配置不存在"}), 404

    # 留空 token 时复用原值（前端只拿到密文时同样适用）
    if not token and existing:
        token = crypto.decrypt(existing["token_enc"])
    if not token:
        return jsonify({"error": "请填写 GitHub Token"}), 400

    try:
        login, repo = github.check_repo_access(token, repo)
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 400

    enc = crypto.encrypt(token)
    hint = token[-4:]
    if existing:
        db.update_git_remote(edit_id, repo_full_name=repo, token_enc=enc,
                             token_hint=hint, default_branch=branch)
        rid = edit_id
    else:
        rid = db.add_git_remote(repo, enc, hint, default_branch=branch)
    return jsonify({"ok": True, "config": _github_public(db.get_git_remote(rid)),
                    "login": login})


@bp.post("/api/github/test")
def api_github_test():
    d = request.get_json(force=True) or {}
    repo = str(d.get("repo_full_name") or "").strip()
    token = str(d.get("token") or "").strip()
    if not token and d.get("id"):
        row = db.get_git_remote(d.get("id"))
        token = crypto.decrypt(row["token_enc"]) if row else ""
    try:
        login, repo = github.check_repo_access(token, repo)
        return jsonify({"ok": True, "login": login, "repo": repo})
    except RuntimeError as e:
        return _fail(str(e), 502)


@bp.delete("/api/github/configs/<int:rid>")
def api_github_delete_config(rid):
    if not db.get_git_remote(rid):
        return jsonify({"error": "配置不存在"}), 404
    db.delete_git_remote(rid)
    return jsonify({"ok": True})


@bp.post("/api/client-error")
def api_client_error():
    """T26：前端未捕获错误上报；只落摘要（不存完整堆栈），按 IP 限流防风暴。"""
    wait = _rate_hit(_rate_key("client_error"), 20, 60)
    if wait:
        return _too_many(wait, "上报过于频繁")
    d = request.get_json(silent=True) or {}
    msg = str(d.get("message") or "").strip()[:300]
    if not msg:
        return jsonify({"error": "message 不能为空"}), 400
    detail = {
        "url": str(d.get("url") or "")[:300],
        "request_id": str(d.get("request_id") or "")[:64],
        "stack": str(d.get("stack") or "")[:1200],
        "kind": str(d.get("kind") or "")[:32],
    }
    user = auth.current_user()
    try:
        db.add_audit(0, "client_error", msg, detail,
                     uid=(user or {}).get("id"))
    except Exception:
        # 指标性上报失败不影响前端，只留服务端日志
        log.warning("[client-error] %s %s", msg, detail.get("url"))
    return jsonify({"ok": True})


@bp.post("/api/repro/inspect")
def api_repro_inspect():
    f = request.files.get("file")
    if not f:
        return _fail("请选择要校验的复现包（zip）", 400)
    blob = f.read()
    limit = int((config.load_config().get("repro") or {}).get("max_bytes")
                or 20 * 1024 * 1024)
    if len(blob) > limit:
        return _fail("复现包过大（%s）" % _fmt_size(len(blob)), 413)
    pid = _ids_arg(request.form.get("project_id") or request.args.get("project_id"))
    project_datasets = None
    if pid:
        own_project_or_404(pid[0], "read")
        project_datasets = {
            (d.get("name") or "").strip().lower(): d
            for d in db.list_project_datasets(pid[0]) if d.get("name")}
    from core.integration import repro_check
    try:
        report = repro_check.inspect_zip(blob, project_datasets)
    except ValueError as e:
        return _fail(str(e), 400)
    if pid:
        db.add_audit(0, "repro", "校验复现包",
                     {"project_id": pid[0], "level": report.get("level"),
                      "bytes": len(blob), "filename": f.filename or ""},
                     decision=report.get("level"))
    return jsonify(report)


@bp.get("/api/profile/notify")
def api_notify_get():
    return jsonify(db.get_notify_subscription())


@bp.post("/api/profile/notify")
def api_notify_set():
    d = request.get_json(force=True) or {}
    hook = str(d.get("webhook") or "").strip()
    if hook and not _safe_url(hook):
        return _fail("Webhook 必须是 http(s) 地址", 400)
    sub = db.save_notify_subscription(d, uid=g._auth_user["id"])
    return jsonify({"ok": True, "notify": sub})


@bp.get("/api/profile/resource-share")
def api_resource_share_get():
    uid = int(g._auth_user["id"])
    return jsonify({"scope": social_resources.scope_of(uid),
                    "summary": social_resources.slots(uid)})


@bp.put("/api/profile/resource-share")
def api_resource_share_put():
    uid = int(g._auth_user["id"])
    d = request.get_json(silent=True) or {}
    ok, err = social_resources.set_scope(uid, str(d.get("scope") or "off"))
    if not ok:
        return jsonify({"error": err}), 400
    return jsonify({"ok": True, "scope": social_resources.scope_of(uid),
                    "summary": social_resources.slots(uid)})


@bp.post("/api/conclusions/<int:cid>/cards")
def api_conclusion_send_card(cid):
    """把结论卡发给好友（≤10 位）。只有结论所有者 / 项目成员能发。"""
    uid = int(g._auth_user["id"])
    d = request.get_json(silent=True) or {}
    ids = d.get("friend_ids") or []
    if not isinstance(ids, list) or not ids:
        return jsonify({"error": "请选择至少一位好友"}), 400
    result, err = social_endorse.send_card(uid, int(cid), ids)
    if err:
        return jsonify({"error": err}), 400
    return jsonify(result)


@bp.get("/api/conclusions/<int:cid>/endorsements")
def api_conclusion_endorsements(cid):
    return jsonify(social_endorse.summary(int(cid), int(g._auth_user["id"])))


@bp.post("/api/conclusions/<int:cid>/endorsements")
def api_conclusion_endorse(cid):
    uid = int(g._auth_user["id"])
    d = request.get_json(silent=True) or {}
    data, err = social_endorse.endorse(uid, int(cid), d.get("verdict"),
                                       d.get("note"))
    if err:
        status = 403 if "只有收到" in err else 400
        return jsonify({"error": err}), status
    return jsonify({"ok": True, **data,
                    "summary": social_endorse.summary(int(cid), uid)})


@bp.get("/api/conclusion-cards")
def api_conclusion_cards():
    """我收到的结论卡（已合并到结论维度，带附议计数）。"""
    return jsonify({"items": social_endorse.my_cards(int(g._auth_user["id"]))})


@bp.get("/api/runs/<int:rid>/gpu-samples")
def api_run_gpu_samples(rid):
    """某个 run 的 GPU 采样曲线；明细已被归档时改给按天聚合。"""
    run = own_run_or_404(rid)
    try:
        limit = max(1, min(2000, int(request.args.get("limit") or 600)))
    except (TypeError, ValueError):
        limit = 600
    samples = db.gpu_series(int(rid), limit=limit)
    daily = [] if samples else db.gpu_daily(int(rid))
    return jsonify({"run_id": int(rid), "experiment_id": int(run["experiment_id"]),
                    "samples": samples, "daily": daily})


@bp.post("/api/trash/<int:eid>/restore")
def api_trash_restore(eid):
    _trash_exp_or_404(eid)
    ok = db.restore_experiment(eid)
    if not ok:
        return jsonify({"ok": False, "error": "恢复失败：没有删除权限"}), 403
    return jsonify({"ok": True, "id": eid})


@bp.delete("/api/trash/<int:eid>")
def api_trash_purge(eid):
    """彻底删除（跳过 30 天等待），二次确认由前端负责。"""
    _trash_exp_or_404(eid)
    db.purge_experiment(eid)
    return jsonify({"ok": True, "id": eid})


@bp.post("/api/trash/empty")
def api_trash_empty():
    """清空自己的回收站。"""
    uid = g._auth_user["id"]
    n = 0
    for row in db.list_trash(uid=uid, days=_trash_keep_days()):
        exp = db.get_experiment(row["id"], include_deleted=True)
        if exp and db.role_allows(db.experiment_role(exp), "delete"):
            db.purge_experiment(row["id"])
            n += 1
    return jsonify({"ok": True, "deleted": n})
