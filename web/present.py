"""第二十二版 J4：组会汇报路由（一页页演示 / 离线单文件 HTML / 可选 PPTX）。

/exp/<eid>/present 与 /project/<pid>/present 复用现有登录与项目权限；
只读分享走现有 /observe/<token>/present（沿用分享链的有效期 / 次数 / 密码 /
脱敏规则）；不改变 /report/<eid> 与现有导出接口。

J4 延伸：固定模版生成后，有写权限的用户可在页面内直接修改内容，并保存为
个人覆盖层（present_decks）；AI 侧边栏只改写当前页，由用户确认后应用。
分享页 / 只读成员仍然是只读视图，离线 HTML 与 PPTX 导出包含已保存的修改。
"""
import time

from flask import Blueprint, Response, abort, jsonify, render_template, request

import config
from core import auth, crypto, db, llm
from core.analysis import present as present_mod
from core.analysis import present_edit
from web.deps import _fail, _share_pwd_state, own_exp_or_404, own_project_or_404

bp = Blueprint("present", __name__)


def _maybe_strip_appendix(data):
    """J4：附录页可选开关（?appendix=0 隐藏复现配置与审计摘要页）。"""
    if not data:
        return data
    if str(request.args.get("appendix", "1")).lower() in ("0", "false", "no", "off"):
        data = dict(data)
        data["slides"] = [s for s in (data.get("slides") or [])
                          if s.get("id") != "appendix"]
    return data


def _build_base(kind, target_id):
    if kind == "project":
        return present_mod.build_project(target_id)
    return present_mod.build_experiment(target_id)


def _apply_override(data, kind, target_id, uid):
    """把某个用户的个人覆盖层套到刚生成的固定模版上。"""
    if not data or not uid:
        return data
    ov = present_edit.load_override(uid, kind, target_id)
    if not ov:
        return data
    return present_edit.apply_slides(data, ov)


def _render(data, share=False, token="", exit_url=None, can_edit=False):
    can_edit = bool(can_edit and data and data.get("slides"))
    api_base = ""
    if can_edit:
        prefix = "projects" if data.get("kind") == "project" else "experiments"
        api_base = "/api/%s/%s/present" % (prefix, data["id"])
    return render_template(
        "experiment/present.html",
        data=data,
        slides_html=present_mod.slides_markup(data, editable=can_edit),
        css=present_mod.PRESENT_CSS, js=present_mod.PRESENT_JS,
        exit_url=exit_url if exit_url is not None else (data or {}).get("exit_url", ""),
        pptx_available=present_mod.pptx_available(),
        share=bool(share), token=token, can_edit=can_edit, api_base=api_base,
        ai_ready=bool(can_edit and llm.is_configured()))


@bp.get("/exp/<int:eid>/present")
@auth.login_required
def exp_present(eid):
    exp = own_exp_or_404(eid, "read")
    data = present_mod.build_experiment(eid) or {
        "kind": "experiment", "id": int(eid), "title": exp.get("title") or "",
        "slides": [], "exit_url": "/exp/%s" % int(eid),
        "offline_name": "present-exp-%s.html" % int(eid),
        "pptx_name": "present-exp-%s.pptx" % int(eid)}
    data = _apply_override(data, "experiment", eid, config.current_uid())
    data = _maybe_strip_appendix(data)
    can_edit = db.role_allows(db.experiment_role(exp), "write")
    return _render(data, can_edit=can_edit)


@bp.get("/project/<int:pid>/present")
@auth.login_required
def project_present(pid):
    project = own_project_or_404(pid, "read")
    data = present_mod.build_project(pid) or {
        "kind": "project", "id": int(pid), "title": project.get("name") or "",
        "slides": [], "exit_url": "/project/%s" % int(pid),
        "offline_name": "present-project-%s.html" % int(pid),
        "pptx_name": "present-project-%s.pptx" % int(pid)}
    data = _apply_override(data, "project", pid, config.current_uid())
    data = _maybe_strip_appendix(data)
    can_edit = db.role_allows(db.get_project_role(pid), "write")
    return _render(data, can_edit=can_edit)


@bp.get("/exp/<int:eid>/present/offline.html")
@auth.login_required
def exp_present_offline(eid):
    own_exp_or_404(eid, "read")
    data = present_mod.build_experiment(eid)
    if not data:
        return _fail("实验不存在或暂无数据", 404)
    data = _apply_override(data, "experiment", eid, config.current_uid())
    data = _maybe_strip_appendix(data)
    body = present_mod.offline_html(data)
    return Response(body, mimetype="text/html; charset=utf-8", headers={
        "Content-Disposition": "attachment; filename*=UTF-8''%s"
                              % present_mod._quote_name(data["offline_name"])})


@bp.get("/project/<int:pid>/present/offline.html")
@auth.login_required
def project_present_offline(pid):
    own_project_or_404(pid, "read")
    data = present_mod.build_project(pid)
    if not data:
        return _fail("项目不存在或暂无数据", 404)
    data = _apply_override(data, "project", pid, config.current_uid())
    data = _maybe_strip_appendix(data)
    body = present_mod.offline_html(data)
    return Response(body, mimetype="text/html; charset=utf-8", headers={
        "Content-Disposition": "attachment; filename*=UTF-8''%s"
                              % present_mod._quote_name(data["offline_name"])})


@bp.get("/exp/<int:eid>/present.pptx")
@auth.login_required
def exp_present_pptx(eid):
    own_exp_or_404(eid, "read")
    data = present_mod.build_experiment(eid)
    if not data:
        return _fail("实验不存在或暂无数据", 404)
    data = _apply_override(data, "experiment", eid, config.current_uid())
    data = _maybe_strip_appendix(data)
    return _pptx_response(data)


@bp.get("/project/<int:pid>/present.pptx")
@auth.login_required
def project_present_pptx(pid):
    own_project_or_404(pid, "read")
    data = present_mod.build_project(pid)
    if not data:
        return _fail("项目不存在或暂无数据", 404)
    data = _apply_override(data, "project", pid, config.current_uid())
    data = _maybe_strip_appendix(data)
    return _pptx_response(data)


def _pptx_response(data):
    try:
        blob = present_mod.pptx_bytes(data)
    except present_mod.MissingDependency as exc:
        return _fail(str(exc), 501, hint="pip install python-pptx")
    except Exception as exc:
        return _fail("导出 PPTX 失败：%s" % crypto.redact(str(exc))[:200], 500)
    resp = Response(blob, mimetype="application/vnd.openxmlformats-officedocument."
                                   "presentationml.presentation")
    resp.headers["Content-Disposition"] = (
        "attachment; filename*=UTF-8''%s" % present_mod._quote_name(data["pptx_name"]))
    return resp


# -------------------- 可编辑内容：保存 / 重置 / AI 优化 --------------------

def _validate_updates(data, raw_slides):
    slides = data.get("slides") or []
    by_id = {s.get("id"): (idx, s) for idx, s in enumerate(slides)}
    clean_updates = {}
    for sid, raw in raw_slides.items():
        if not isinstance(sid, str) or sid not in by_id:
            return None, "未知的页面：%s" % str(sid)[:60]
        idx, base_slide = by_id[sid]
        clean, err = present_edit.validate_slide_override(base_slide, raw)
        if err:
            return None, "第 %d 页：%s" % (idx + 1, err)
        clean_updates[sid] = clean
    return clean_updates, ""


def _save_present(kind, target_id):
    uid = config.current_uid()
    d = request.get_json(silent=True) or {}
    raw_slides = d.get("slides")
    if not isinstance(raw_slides, dict) or not raw_slides:
        return _fail("没有可保存的修改", 400)
    data = _build_base(kind, target_id)
    if not data:
        return _fail("实验或项目不存在", 404)
    if not data.get("slides"):
        return _fail("还没有可演示的数据", 400)
    updates, err = _validate_updates(data, raw_slides)
    if err:
        return _fail(err, 400)
    try:
        payload = present_edit.save_slides(uid, kind, target_id, updates)
    except ValueError as exc:
        return _fail(str(exc), 400)
    return jsonify({"ok": True, "saved": sorted((payload.get("slides") or {}).keys()),
                    "updated_at": db.now()})


def _reset_present(kind, target_id):
    """重置覆盖层：默认整份模板；请求体带 slide_id 时只重置该页。"""
    uid = config.current_uid()
    d = request.get_json(silent=True) or {}
    slide_id = d.get("slide_id")
    if slide_id is not None:
        slide_id = str(slide_id).strip()
        if not slide_id:
            return _fail("缺少要重置的页面", 400)
        data = _build_base(kind, target_id)
        if not data:
            return _fail("实验或项目不存在", 404)
        slide = next((s for s in (data.get("slides") or [])
                      if s.get("id") == slide_id), None)
        if slide is None:
            return _fail("找不到要重置的页面", 404)
        try:
            present_edit.clear_slides(uid, kind, target_id, [slide_id])
        except ValueError as exc:
            return _fail(str(exc), 400)
        try:
            state = present_mod.slide_state(slide, editable=True)
        except Exception:
            return _fail("重置失败，请稍后重试", 500)
        if not state.get("foot"):
            state["foot"] = present_mod._esc(data.get("title") or "")
        return jsonify({"ok": True, "slide_id": slide_id, "slide": state})
    present_edit.clear_override(uid, kind, target_id)
    return jsonify({"ok": True})


def _ai_present(kind, target_id):
    uid = config.current_uid()
    d = request.get_json(silent=True) or {}
    instruction = d.get("instruction")
    if not isinstance(instruction, str) or not instruction.strip():
        return _fail("请先输入想让 AI 怎么优化当前页", 400)
    slide_id = str(d.get("slide_id") or "").strip()
    data = _build_base(kind, target_id)
    if not data:
        return _fail("实验或项目不存在", 404)
    slides = data.get("slides") or []
    if not slides:
        return _fail("还没有可演示的数据", 400)
    base_slide = next((s for s in slides if s.get("id") == slide_id), None)
    if base_slide is None:
        return _fail("找不到要优化的页面", 400)
    raw_current = d.get("slide")
    if raw_current is None:
        ov = present_edit.load_override(uid, kind, target_id)
        raw_current = (ov.get("slides") or {}).get(slide_id) or {
            "title": base_slide.get("title") or "",
            "blocks": [b for b in (base_slide.get("blocks") or [])
                       if b.get("type") in present_edit.EDITABLE_TYPES],
        }
    clean, err = present_edit.validate_slide_override(base_slide, raw_current)
    if err:
        return _fail("当前页内容格式不正确：%s" % err, 400)
    history = d.get("history") if isinstance(d.get("history"), list) else []
    try:
        res = present_edit.ai_optimize(base_slide, clean, instruction,
                                       history=history,
                                       deck_title=data.get("title") or "")
    except present_edit.AIRequestError as exc:
        return _fail(str(exc), 400)
    except present_edit.AINotConfigured as exc:
        return _fail(str(exc), 400)
    except present_edit.AIFormatError as exc:
        return _fail(str(exc), 502)
    except present_edit.AIUpstreamError as exc:
        return _fail(crypto.redact(str(exc))[:300], 502)
    except Exception as exc:
        return _fail("AI 优化失败：%s" % crypto.redact(str(exc))[:200], 502)
    return jsonify(res)


@bp.put("/api/experiments/<int:eid>/present")
@auth.login_required
def exp_present_save(eid):
    own_exp_or_404(eid, "write")
    return _save_present("experiment", eid)


@bp.put("/api/projects/<int:pid>/present")
@auth.login_required
def project_present_save(pid):
    own_project_or_404(pid, "write")
    return _save_present("project", pid)


@bp.delete("/api/experiments/<int:eid>/present")
@auth.login_required
def exp_present_reset(eid):
    own_exp_or_404(eid, "write")
    return _reset_present("experiment", eid)


@bp.delete("/api/projects/<int:pid>/present")
@auth.login_required
def project_present_reset(pid):
    own_project_or_404(pid, "write")
    return _reset_present("project", pid)


@bp.post("/api/experiments/<int:eid>/present/ai")
@auth.login_required
def exp_present_ai(eid):
    own_exp_or_404(eid, "write")
    return _ai_present("experiment", eid)


@bp.post("/api/projects/<int:pid>/present/ai")
@auth.login_required
def project_present_ai(pid):
    own_project_or_404(pid, "write")
    return _ai_present("project", pid)


# -------------------- 只读分享链 --------------------

def _share_target(token):
    """解析只读分享 token → (kind, id, uid, share, pwd_ok, pwd_locked)。"""
    share = None
    pwd_ok, pwd_locked = True, False
    if token.startswith("s_"):
        share = db.get_share_link(token)
        if not share or share.get("revoked"):
            abort(404)
        if share.get("expires_at") and share["expires_at"] < time.time():
            abort(404)
        if share.get("max_views") and share["views"] >= share["max_views"]:
            abort(410)
        state = _share_pwd_state(share, request.args.get("p", ""))
        pwd_ok, pwd_locked = state == "ok", state == "locked"
        uid = int(share.get("user_id") or 0)
        pid = int(share.get("project_id") or 0)
        eid = int(share.get("experiment_id") or 0)
        if pid:
            return ("project", pid, uid, share, pwd_ok, pwd_locked)
        return ("experiment", eid, uid, share, pwd_ok, pwd_locked)
    parsed = auth.verify_observe_token(token)
    if not parsed:
        abort(404)
    uid, eid = parsed
    return ("experiment", int(eid), int(uid), None, True, False)


def _build_share(token):
    kind, obj_id, uid, share, pwd_ok, pwd_locked = _share_target(token)
    if not pwd_ok:
        return None, {"kind": kind, "id": obj_id, "share": share, "token": token,
                      "pwd_locked": pwd_locked}
    with config.as_user(uid):
        if kind == "project":
            data = present_mod.build_project(obj_id)
        else:
            data = present_mod.build_experiment(obj_id)
        data = _apply_override(data, kind, obj_id, uid)
        if share and pwd_ok:
            try:
                db.incr_share_views(share["id"])
                db.add_audit(obj_id if kind == "experiment" else 0,
                             "share", "访问演示分享链接",
                             {"token": token, "redact": bool(share.get("redact")),
                              "kind": kind}, decision="已查看",
                             uid=uid, project_id=obj_id if kind == "project" else 0)
            except Exception:
                pass
    if not data:
        abort(404)
    data = _maybe_strip_appendix(data)
    if share and share.get("redact"):
        data = present_mod.redact_data(data)
    data = dict(data)
    data["exit_url"] = "/observe/" + token + ("?p=" + request.args.get("p", "")
                                              if request.args.get("p") else "")
    return data, {"kind": kind, "id": obj_id, "share": share, "token": token,
                  "pwd_locked": pwd_locked}


@bp.get("/observe/<token>/present")
def observe_present(token):
    data, meta = _build_share(token)
    if data is None:
        return render_template("experiment/present_gate.html", token=token,
                               locked=meta.get("pwd_locked")), 200 if meta.get("pwd_locked") else 401
    return _render(data, share=True, token=token, exit_url=data.get("exit_url"),
                   can_edit=False)


@bp.get("/observe/<token>/present/offline.html")
def observe_present_offline(token):
    data, meta = _build_share(token)
    if data is None:
        abort(401 if not meta.get("pwd_locked") else 403)
    body = present_mod.offline_html(data)
    return Response(body, mimetype="text/html; charset=utf-8", headers={
        "Content-Disposition": "attachment; filename*=UTF-8''%s"
                              % present_mod._quote_name(data["offline_name"])})


@bp.get("/observe/<token>/present.pptx")
def observe_present_pptx(token):
    data, meta = _build_share(token)
    if data is None:
        abort(401 if not meta.get("pwd_locked") else 403)
    return _pptx_response(data)
