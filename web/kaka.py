"""卡卡（全局助手）与实验内副驾驶路由：/api/kaka/*、/api/*/kaka*。

从 app.py 拆出的第三批。对话状态、技能、RSI 自进化都在 core/kaka.py 里，
这里只做 HTTP 层：参数校验 → 调 core → 返回。
"""

from flask import Blueprint, abort, g, jsonify, request

from core import crypto, db, kaka, llm
from web import deps as webdeps
from web.deps import _fail, own_exp_or_404, own_project_or_404
from web.jobs import _job_code, _job_plan

bp = Blueprint("kaka", __name__)


@bp.post("/api/kaka/ask")
def api_kaka_global_ask():
    """全局卡卡入口：可问任何问题，实验信息只作轻量参考。"""
    d = request.get_json(force=True) or {}
    return jsonify(kaka.ask_global(g._auth_user["id"], d.get("question")))


@bp.post("/api/kaka/chat")
def api_kaka_chat():
    d = request.get_json(force=True) or {}
    return jsonify(kaka.chat(g._auth_user["id"], d.get("message"), d.get("scope") or "global",
                             conversation_id=d.get("conversation_id"),
                             skill_keys=d.get("skill_keys"),
                             extra_context=d.get("context"),
                             model=llm.pick_model(d.get("model"))))


@bp.get("/api/kaka/history")
def api_kaka_history():
    scope = request.args.get("scope") or "global"
    conv = request.args.get("conversation_id") or None
    return jsonify({"items": kaka.history(g._auth_user["id"], scope,
                                          limit=int(request.args.get("limit") or 50),
                                          conversation_id=int(conv) if conv else None),
                    "conversation_id": int(conv) if conv else None})


@bp.delete("/api/kaka/history")
def api_kaka_history_clear():
    scope = request.args.get("scope") or "global"
    return jsonify(kaka.clear_history(g._auth_user["id"], scope))


@bp.post("/api/kaka/test")
def api_test_kaka():
    cfg = kaka._llm_cfg()
    if not cfg.get("api_key"):
        return _fail("卡卡没有可用 Key：填写卡卡专用 Key，或留空跟随主模型", 400)
    try:
        r = llm.chat([{"role": "user", "content": "只回复两个字：可用"}],
                     system="你是科研助手卡卡，现在测试连通性。",
                     cfg_override=cfg, max_tokens=256, temperature=0)
        return jsonify({"ok": True, "reply": r.strip()[:50], "model": cfg["model"]})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)


@bp.get("/api/kaka/skills")
def api_kaka_skills():
    from core import kaka_advanced as ka
    return jsonify({"items": ka.market_list(uid=g._auth_user["id"]),
                    "installed": ka.installed_skills(uid=g._auth_user["id"])})


@bp.post("/api/kaka/skills/install")
def api_kaka_skill_install():
    from core import kaka_advanced as ka
    d = request.get_json(force=True) or {}
    r = ka.install_skill(d.get("skill_key"), d.get("config"), uid=g._auth_user["id"])
    return jsonify(r), (200 if r.get("ok") else 400)


@bp.post("/api/kaka/skills/set")
def api_kaka_skill_set():
    from core import kaka_advanced as ka
    d = request.get_json(force=True) or {}
    r = ka.set_skill(d.get("skill_key"), d.get("enabled"), d.get("config"), uid=g._auth_user["id"])
    return jsonify(r), (200 if r.get("ok") else 400)


@bp.delete("/api/kaka/skills/<skill_key>")
def api_kaka_skill_remove(skill_key):
    from core import kaka_advanced as ka
    return jsonify(ka.uninstall_skill(skill_key, uid=g._auth_user["id"]))


@bp.get("/api/kaka/skills/hub/search")
def api_kaka_skill_hub_search():
    """搜索 / 浏览 ClawHub（OpenClaw 官方技能市场）。q 为空时按 sort 取热门。"""
    from core import kaka_hub
    q = (request.args.get("q") or "").strip()
    sort = (request.args.get("sort") or "trending").strip()
    limit = min(50, max(1, int(request.args.get("limit") or 12)))
    r = kaka_hub.search(q=q, sort=sort, limit=limit)
    return jsonify(r), (200 if r.get("ok") else 502)


@bp.get("/api/kaka/skills/hub/detail")
def api_kaka_skill_hub_detail():
    from core import kaka_hub
    r = kaka_hub.detail(request.args.get("owner") or "", (request.args.get("slug") or "").strip())
    return jsonify(r), (200 if r.get("ok") else 400)


@bp.post("/api/kaka/skills/hub/install")
def api_kaka_skill_hub_install():
    """从 ClawHub 导入技能说明为卡卡技能；只导入文本，不执行安装脚本。"""
    from core import kaka_hub
    d = request.get_json(force=True) or {}
    r = kaka_hub.install(d.get("ref"), uid=g._auth_user["id"])
    return jsonify(r), (200 if r.get("ok") else 400)


@bp.get("/api/kaka/rsi/config")
def api_rsi_config():
    from core import kaka_advanced as ka
    out = ka.rsi_config(uid=g._auth_user["id"])
    out["applied"] = ka.applied_rules(uid=g._auth_user["id"])
    return jsonify(out)


@bp.post("/api/kaka/rsi/config")
def api_rsi_config_save():
    from core import kaka_advanced as ka
    return jsonify(ka.set_rsi_config(request.get_json(force=True) or {}, uid=g._auth_user["id"]))


@bp.get("/api/kaka/rsi/proposals")
def api_rsi_proposals():
    from core import kaka_advanced as ka
    return jsonify({"items": ka.list_proposals(status=request.args.get("status") or None,
                                               uid=g._auth_user["id"])})


@bp.post("/api/kaka/rsi/generate")
def api_rsi_generate():
    from core import kaka_advanced as ka
    return jsonify(ka.generate_proposals(uid=g._auth_user["id"]))


@bp.post("/api/kaka/rsi/decide")
def api_rsi_decide():
    from core import kaka_advanced as ka
    d = request.get_json(force=True) or {}
    r = ka.decide_proposal(d.get("id"), d.get("decision"), uid=g._auth_user["id"])
    return jsonify(r), (200 if r.get("ok") else 400)


@bp.get("/api/kaka/rsi/experiences")
def api_rsi_experiences():
    from core import db
    return jsonify({"items": db.list_rsi_experiences(uid=g._auth_user["id"],
                                                     limit=int(request.args.get("limit") or 50))})


@bp.post("/api/kaka/message/<int:mid>/feedback")
def api_kaka_message_feedback(mid):
    """用户对回答反馈：useful / corrected / ignored，回流 RSI 经验。"""
    from core import db, kaka_advanced as ka
    d = request.get_json(force=True) or {}
    fb = (d.get("feedback") or "").strip()
    if fb not in ("useful", "corrected", "ignored"):
        return jsonify({"error": "无效反馈"}), 400
    if not db.update_kaka_message_meta(mid, {"feedback": fb}, uid=g._auth_user["id"]):
        return jsonify({"error": "消息不存在或无权限"}), 404
    m = db.get_kaka_message(mid, uid=g._auth_user["id"])
    # 覆盖该回答已有的经验行（先 none 后 useful），避免同一回答被计两次
    ka.record_feedback(mid, fb, context=(m.get("content") or "")[:120],
                       uid=g._auth_user["id"])
    return jsonify({"ok": True, "applied_count": len(ka.applied_rules(uid=g._auth_user["id"]))})


@bp.get("/api/kaka/message/<int:mid>/context")
def api_kaka_message_context(mid):
    from core import db
    m = db.get_kaka_message(mid, uid=g._auth_user["id"])
    if not m:
        return jsonify({"error": "消息不存在或无权限"}), 404
    return jsonify({"context": m.get("context") or {}, "meta": m.get("meta") or {}})


@bp.get("/api/kaka/context-usage")
def api_kaka_context_usage():
    from core import context_usage as cu
    scope = (request.args.get("scope") or "global").strip() or "global"
    cid = request.args.get("conversation_id") or None
    return jsonify(cu.current_usage(g._auth_user["id"], scope=scope,
                                    conversation_id=int(cid) if cid and cid.isdigit() else None))


@bp.get("/api/kaka/conversations")
def api_kaka_conversations():
    from core import kaka_advanced as ka
    days = int(request.args.get("days") or 7)
    status = (request.args.get("status") or "").strip() or None
    return jsonify({"items": ka.recent_conversations(
        uid=g._auth_user["id"], days=days, status=status)})


@bp.post("/api/kaka/conversations/<int:cid>/archive")
def api_kaka_conversation_archive(cid):
    from core import kaka_advanced as ka
    return jsonify(ka.archive_conversation(cid, uid=g._auth_user["id"]))


@bp.post("/api/kaka/conversations/<int:cid>/trash")
def api_kaka_conversation_trash(cid):
    from core import kaka_advanced as ka
    return jsonify(ka.trash_conversation(cid, uid=g._auth_user["id"]))


@bp.post("/api/kaka/conversations/<int:cid>/restore")
def api_kaka_conversation_restore(cid):
    from core import kaka_advanced as ka
    return jsonify(ka.restore_conversation(cid, uid=g._auth_user["id"]))


@bp.delete("/api/kaka/conversations/<int:cid>")
def api_kaka_conversation_delete(cid):
    from core import kaka_advanced as ka
    r = ka.delete_conversation(cid, uid=g._auth_user["id"])
    if not r.get("ok"):
        return jsonify(r), 404
    return jsonify(r)


@bp.get("/api/experiments/<int:eid>/kaka")
def api_kaka_workspace(eid):
    own_exp_or_404(eid)
    ws = kaka.workspace(eid, uid=g._auth_user["id"])
    if not ws:
        abort(404)
    return jsonify(ws)


@bp.post("/api/experiments/<int:eid>/kaka/ask")
def api_kaka_ask(eid):
    own_exp_or_404(eid)
    d = request.get_json(force=True) or {}
    return jsonify(kaka.ask(g._auth_user["id"], d.get("question"), eid=eid))


@bp.post("/api/experiments/<int:eid>/kaka/prepare")
def api_kaka_prepare(eid):
    own_exp_or_404(eid, "write")
    d = request.get_json(force=True) or {}
    feedback = str(d.get("feedback") or "")[:2000]
    result = kaka.prepare_script(eid, uid=g._auth_user["id"], feedback=feedback)
    if result.get("error"):
        return jsonify(result), 403
    # 复用现有生成任务：方案未就绪时先写方案，再写脚本
    if "plan" in result["steps"]:
        webdeps.bg(eid, "plan", _job_plan, feedback or None)
    webdeps.bg(eid, "code", _job_code, feedback or None)
    return jsonify(result)


@bp.post("/api/experiments/<int:eid>/kaka/summarize")
def api_kaka_summarize(eid):
    own_exp_or_404(eid, "write")
    d = request.get_json(force=True) or {}
    rid = int(d.get("run_id") or 0) or None
    result = kaka.summarize_result(eid, rid, uid=g._auth_user["id"])
    return jsonify(result), (200 if result.get("ok") else 400)


@bp.post("/api/projects/<int:pid>/kaka/ask")
def api_project_kaka_ask(pid):
    own_project_or_404(pid)
    d = request.get_json(force=True) or {}
    eid = int(d.get("experiment_id") or 0) or None
    result = kaka.ask(g._auth_user["id"], d.get("question"), eid=eid, pid=pid)
    db.add_project_message(pid, "kaka", str(result.get("answer") or "")[:2000],
                           {"tier": result.get("tier"), "experiment_id": eid},
                           uid=g._auth_user["id"])
    return jsonify(result)
