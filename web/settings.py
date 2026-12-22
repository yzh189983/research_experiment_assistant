"""设置与账号管理路由：全局设置、邮件、存储、LLM / AI 评测、用户与运营看板、个人资料、安全项。

从 app.py 拆出的批次之一。这些接口都要求登录，其中 `/api/users*`、`/api/admin/*`
还要管理员权限（`_require_admin`），因此集中在一个模块里，权限判断只写一遍。
"""
import json
import os
import time

from flask import (Blueprint, Response, abort, g, jsonify, request, send_file,
                   session)

import config
from core import ai_eval, ai_tools, auth, crypto, db, kaka, llm, mail
from core.ai import presets
from core.social import skills as social_skills
from web.deps import (_AVATAR_ALLOWED, _AVATAR_MAX_BYTES, _PROFILE_FIELDS,
                      _admin_overview_with_budget, _avatar_path, _avatar_url, _fail)

bp = Blueprint("settings", __name__)


@bp.get("/api/settings")
def api_get_settings():
    cfg = config.load_config()
    out = json.loads(json.dumps(cfg))
    out["llm"]["api_key"] = config.mask_secret(out["llm"]["api_key"])
    if out.get("kaka"):
        out["kaka"]["api_key"] = config.mask_secret(out["kaka"].get("api_key", ""))
    if out.get("storage"):
        out["storage"]["password"] = config.mask_secret(out["storage"].get("password", ""))
    cloud = out.get("cloud_docs") or {}
    for provider, fields in config.CLOUD_DOC_SECRET_FIELDS.items():
        item = cloud.get(provider)
        if isinstance(item, dict):
            for field in fields:
                if item.get(field):
                    item[field] = config.mask_secret(item[field])
    return jsonify(out)


@bp.post("/api/settings")
def api_save_settings():
    d = request.get_json(force=True)
    patch = {}
    llm_d = d.get("llm") or {}
    if llm_d:
        cur = config.load_config()["llm"]
        patch["llm"] = {}
        if llm_d.get("base_url") is not None:
            url, err = presets.normalize_base_url(llm_d.get("base_url"))
            if err:
                return jsonify({"error": err}), 400
            patch["llm"]["base_url"] = url
        if "provider" in llm_d:
            patch["llm"]["provider"] = str(llm_d["provider"] or "").strip()[:40]
        if llm_d.get("model") is not None:
            patch["llm"]["model"] = str(llm_d["model"]).strip()
        if "temperature" in llm_d:
            patch["llm"]["temperature"] = float(llm_d["temperature"])
        if "timeout" in llm_d:
            patch["llm"]["timeout"] = int(llm_d["timeout"])
        for k in ("max_retries", "retry_base_sec", "circuit_break_after"):
            if k in llm_d:
                patch["llm"][k] = float(llm_d[k]) if k == "retry_base_sec" else int(llm_d[k])
        if "stream" in llm_d:
            patch["llm"]["stream"] = bool(llm_d["stream"])
        if "fallback_models" in llm_d:
            fb = llm_d["fallback_models"]
            patch["llm"]["fallback_models"] = [str(x).strip() for x in fb if str(x).strip()] if isinstance(fb, list) else []
        if "enabled_models" in llm_d:
            raw = llm_d["enabled_models"]
            picked = []
            for x in (raw if isinstance(raw, list) else []):
                s = str(x).strip()[:120]
                if s and s not in picked:
                    picked.append(s)
            patch["llm"]["enabled_models"] = picked[:60]
        key = (llm_d.get("api_key") or "").strip()
        if key and "*" not in key:
            patch["llm"]["api_key"] = key
        elif not key:
            patch["llm"]["api_key"] = cur.get("api_key", "")
        # 一致性：主模型与备用模型都必须在启用集合里，否则界面会出现「选了但不在清单中」
        picked = patch["llm"].get("enabled_models")
        if picked is not None:
            main = str(patch["llm"].get("model") or cur.get("model") or "").strip()
            if main and main not in picked:
                picked.insert(0, main[:120])
            if "fallback_models" in patch["llm"]:
                patch["llm"]["fallback_models"] = [m for m in patch["llm"]["fallback_models"]
                                                   if m in picked]
    mon = d.get("monitor") or {}
    if mon:
        patch["monitor"] = {}
        for k in ("interval_sec", "stall_warn_sec"):
            if k in mon:
                patch["monitor"][k] = int(mon[k])
    kaka_d = d.get("kaka") or {}
    if kaka_d:
        cur_kaka = (config.load_config().get("kaka") or {})
        patch["kaka"] = {}
        if "model" in kaka_d:
            patch["kaka"]["model"] = str(kaka_d["model"] or "").strip()
        if "base_url" in kaka_d:
            kb = str(kaka_d["base_url"] or "").strip()
            if kb:
                kb, err = presets.normalize_base_url(kb)
                if err:
                    return jsonify({"error": "卡卡" + err}), 400
            patch["kaka"]["base_url"] = kb
        if "api_key" in kaka_d:
            key = str(kaka_d["api_key"] or "").strip()
            if key and "*" not in key:
                patch["kaka"]["api_key"] = key
            elif not key:
                patch["kaka"]["api_key"] = cur_kaka.get("api_key", "")
        if "temperature" in kaka_d:
            patch["kaka"]["temperature"] = float(kaka_d["temperature"])
        if "max_tokens" in kaka_d:
            patch["kaka"]["max_tokens"] = int(kaka_d["max_tokens"])
        if "context_window" in kaka_d:
            patch["kaka"]["context_window"] = int(kaka_d["context_window"])
        if "enabled" in kaka_d:
            patch["kaka"]["enabled"] = bool(kaka_d["enabled"])
    ds_d = d.get("dataset_search") or {}
    if ds_d:
        patch["dataset_search"] = {}
        if "enabled" in ds_d:
            patch["dataset_search"]["enabled"] = bool(ds_d["enabled"])
        if "prefer_top_venues" in ds_d:
            patch["dataset_search"]["prefer_top_venues"] = bool(ds_d["prefer_top_venues"])
        if "sources" in ds_d:
            src = ds_d["sources"]
            patch["dataset_search"]["sources"] = [str(x) for x in src] if isinstance(src, list) else []
        for k in ("timeout", "max_papers", "max_links", "year_from", "year_to"):
            if k in ds_d:
                patch["dataset_search"][k] = float(ds_d[k]) if k == "timeout" else int(ds_d[k])
    notify_d = d.get("notify") or {}
    if notify_d:
        patch["notify"] = {}
        for k in ("webhook_url", "quiet_hours"):
            if k in notify_d:
                patch["notify"][k] = str(notify_d[k] or "").strip()
        if "enabled" in notify_d:
            patch["notify"]["enabled"] = bool(notify_d["enabled"])
        if "events" in notify_d:
            ev = notify_d["events"]
            patch["notify"]["events"] = [str(x) for x in ev] if isinstance(ev, list) else []
    # J5：电力排放因子（全局设置；按账号覆盖全局默认，留空 = 不换算碳排）
    energy_d = d.get("energy")
    if isinstance(energy_d, dict) and "emission_factor" in energy_d:
        raw = energy_d.get("emission_factor")
        if raw in (None, ""):
            patch.setdefault("energy", {})["emission_factor"] = None
        else:
            try:
                val = float(raw)
            except (TypeError, ValueError):
                return jsonify({"error": "电力排放因子需为数字（kgCO₂e/kWh），留空表示不换算"}), 400
            if val < 0 or val > 1000:
                return jsonify({"error": "电力排放因子需在 0–1000 kgCO₂e/kWh 之间"}), 400
            patch.setdefault("energy", {})["emission_factor"] = val if val > 0 else None
    config.save_user_config(g._auth_user["id"], patch)
    return jsonify({"ok": True, "llm_configured": llm.is_configured(),
                    "kaka_ready": kaka._llm_ready()})


@bp.get("/api/settings/storage")
def api_get_storage_settings():
    """读取系统级存储配置（管理员）。密码脱敏，不返回明文。"""
    if not _require_admin():
        return jsonify({"error": "仅管理员可查看数据库配置"}), 403
    st = config.load_global_config().get("storage") or {}
    out = dict(st)
    out["password"] = config.mask_secret(out.get("password", ""))
    return jsonify(out)


@bp.post("/api/settings/storage")
def api_save_storage_settings():
    """保存系统级存储配置（管理员）。切换后端需重启服务才生效。"""
    if not _require_admin():
        return jsonify({"error": "仅管理员可修改数据库配置"}), 403
    d = request.get_json(force=True) or {}
    cur = config.load_global_config().get("storage") or {}
    patch = {}

    backend = str(d.get("backend") or "").strip().lower()
    if backend and backend in ("sqlite", "postgresql", "mysql", "postgres", "pg"):
        patch["backend"] = {"postgres": "postgresql", "pg": "postgresql"}.get(backend, backend)
    for k in ("host", "database", "user", "sslmode"):
        if k in d and d[k] is not None:
            patch[k] = str(d[k]).strip()
    if "port" in d and d["port"] is not None:
        try:
            patch["port"] = int(d["port"])
        except (TypeError, ValueError):
            return jsonify({"error": "端口需为数字"}), 400

    # 密码：新明文才写入；掩码（含 *）与空值都表示"不变"
    if "password" in d:
        pwd = str(d["password"] or "").strip()
        if pwd and "*" not in pwd:
            patch["password"] = pwd

    changed = bool(patch)
    if changed:
        config.save_config({"storage": patch})
    return jsonify({"ok": True, "changed": changed,
                    "backend": patch.get("backend", cur.get("backend", "sqlite")),
                    "restart_required": changed,
                    "message": "配置已保存，重启服务后生效" if changed else "没有需要保存的改动"})


@bp.get("/api/settings/mail")
def api_get_mail_settings():
    """读取系统级邮件配置（管理员）。密码脱敏。"""
    if not _require_admin():
        return jsonify({"error": "仅管理员可查看邮件配置"}), 403
    m = config.load_global_config().get("mail") or {}
    out = dict(m)
    out["password"] = config.mask_secret(out.get("password", ""))
    return jsonify(out)


@bp.post("/api/settings/mail")
def api_save_mail_settings():
    """保存系统级邮件配置（管理员）。"""
    if not _require_admin():
        return jsonify({"error": "仅管理员可修改邮件配置"}), 403
    d = request.get_json(force=True) or {}
    patch = {}
    for k in ("host", "username", "from_addr"):
        if k in d and d[k] is not None:
            patch[k] = str(d[k]).strip()
    if "port" in d and d["port"] is not None:
        try:
            patch["port"] = int(d["port"])
        except (TypeError, ValueError):
            return jsonify({"error": "端口需为数字"}), 400
    if "timeout" in d and d["timeout"] is not None:
        try:
            patch["timeout"] = int(d["timeout"])
        except (TypeError, ValueError):
            return jsonify({"error": "超时需为数字"}), 400
    for k in ("enabled", "use_ssl"):
        if k in d:
            patch[k] = bool(d[k])
    # 密码：新明文才写入；掩码或空值表示不变
    if "password" in d:
        pwd = str(d["password"] or "").strip()
        if pwd and "*" not in pwd:
            patch["password"] = pwd
    config.save_config({"mail": patch})
    return jsonify({"ok": True, "changed": bool(patch),
                    "enabled": patch.get("enabled", (config.load_global_config().get("mail") or {}).get("enabled", False))})


@bp.post("/api/settings/mail/test")
def api_test_mail():
    """管理员测试 SMTP 连通性：发一封测试邮件到指定地址。"""
    if not _require_admin():
        return jsonify({"error": "仅管理员可测试邮件配置"}), 403
    d = request.get_json(force=True) or {}
    to_addr = str(d.get("to") or "").strip()
    if not to_addr or "@" not in to_addr:
        return jsonify({"error": "请填写有效的测试收件邮箱"}), 400
    try:
        mail.send_mail(to_addr, "科研实验助手 · 邮件配置测试",
                       "这是一封来自科研实验助手的测试邮件，收到即表示 SMTP 配置正确。")
    except mail.MailError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True})


def _llm_error_hint(msg):
    """把底层网络错误翻译成「下一步该检查什么」，省得用户对着 Connection refused 猜。"""
    low = str(msg or "").lower()
    if "connection refused" in low or "newconnectionerror" in low or "connectionerror" in low:
        return "（连接被拒：确认模型服务已启动，且填的地址与端口本机可达）"
    if "timed out" in low or "timeout" in low:
        return "（超时：多为防火墙 / 安全组未放行，或地址填到了外网但端口不通）"
    if "401" in low or "403" in low:
        return "（鉴权失败：检查 API Key；本地服务若未开启鉴权请留空）"
    if "502" in low or "503" in low or "504" in low:
        return "（上游 5xx：反向代理没连上后端；填本机地址时会自动绕过系统代理）"
    if "404" in low:
        return "（404：接口地址多半少写或多写了 /v1，只填到 /v1 这一层即可）"
    return ""


@bp.get("/api/llm/presets")
def api_llm_presets():
    """模型厂商预设：设置页下拉、地址回显、本地服务一键填入都以此为准。"""
    cur = config.load_config().get("llm") or {}
    current = cur.get("provider") or presets.guess_provider(cur.get("base_url"))
    return jsonify({"providers": presets.PROVIDERS,
                    "local_services": presets.LOCAL_SERVICES,
                    "current": current})


@bp.get("/api/llm/chat-models")
def api_chat_models():
    """对话窗口可切换的模型清单（设置页勾选的那批），只有一个模型时前端不显示选择器。"""
    info = llm.chat_models()
    return jsonify({"models": info["models"], "default": info["default"]})


@bp.get("/api/llm/models")
def api_llm_models():
    """列出该地址下可用的模型，供设置页勾选启用。

    地址与 Key 可以直接用表单里还没保存的值：先看清单再决定存哪些，少一次「存了才发现填错」。
    """
    base_url = (request.args.get("base_url") or "").strip()
    api_key = (request.args.get("api_key") or "").strip()
    if "*" in api_key:          # 掩码回显的旧值不能拿去请求
        api_key = ""
    try:
        res = llm.list_models(base_url=base_url or None, api_key=api_key or None)
    except Exception as e:
        msg = crypto.redact(str(e))
        return _fail(msg + _llm_error_hint(msg), 502)
    cur = config.load_config().get("llm") or {}
    return jsonify({"ok": True, "models": res["models"], "url": res["url"],
                    "enabled": [m for m in (cur.get("enabled_models") or []) if m],
                    "current": cur.get("model") or ""})


@bp.post("/api/llm/test")
def api_test_llm():
    try:
        r = llm.chat([{"role": "user", "content": "只回复两个字：可用"}], max_tokens=16,
                     temperature=0, fast=True)
        return jsonify({"ok": True, "reply": r.strip()[:50]})
    except Exception as e:
        msg = crypto.redact(str(e))
        return _fail(msg + _llm_error_hint(msg), 502)


@bp.get("/api/ai/eval")
def api_ai_eval_status():
    uid = g._auth_user["id"]
    return jsonify({
        "cases": len(db.list_ai_eval_cases(uid=uid)),
        "runs": ai_eval.latest(uid=uid, limit=10),
    })


@bp.post("/api/ai/eval/run")
def api_ai_eval_run():
    uid = g._auth_user["id"]
    return jsonify(ai_eval.run(uid=uid))


@bp.get("/api/ai/tools")
def api_ai_tools_list():
    return jsonify({"tools": ai_tools.describe()})


@bp.post("/api/ai/tools/call")
def api_ai_tools_call():
    d = request.get_json(force=True) or {}
    name = str(d.get("tool") or "")
    result = ai_tools.call(
        g._auth_user["id"], name,
        args=d.get("args") or {}, confirm=bool(d.get("confirm")))
    return jsonify(result), (200 if result.get("ok") or result.get("needs_confirm") else 400)


@bp.get("/api/ai/tools/audit")
def api_ai_tools_audit():
    return jsonify({"items": db.list_ai_tool_audit(uid=g._auth_user["id"], limit=50)})


def _require_admin():
    u = auth.current_user()
    return u and u["role"] == "admin"


@bp.post("/api/users")
def api_add_user():
    if not _require_admin():
        return jsonify({"error": "仅管理员可创建账号"}), 403
    d = request.get_json(force=True) or {}
    username = (d.get("username") or "").strip()
    password = d.get("password") or ""
    if len(username) < 2 or len(password) < 6:
        return jsonify({"error": "用户名至少 2 个字符，密码至少 6 位"}), 400
    if db.get_user_by_name(username):
        return jsonify({"error": "用户名已存在"}), 400
    role = "admin" if d.get("role") == "admin" else "member"
    uid = db.add_user(username, auth.hash_password(password), role=role)
    return jsonify({"id": uid, "username": username, "role": role})


@bp.delete("/api/users/<int:uid>")
def api_del_user(uid):
    if not _require_admin():
        return jsonify({"error": "仅管理员可删除账号"}), 403
    if uid == g._auth_user["id"]:
        return jsonify({"error": "不能删除自己"}), 400
    target = db.get_user(uid)
    if not target:
        return jsonify({"error": "用户不存在"}), 404
    admins = [u for u in db.list_users() if u["role"] == "admin"]
    if target["role"] == "admin" and len(admins) <= 1:
        return jsonify({"error": "不能删除最后一个管理员"}), 400
    db.delete_user(uid)
    return jsonify({"ok": True})


@bp.get("/api/admin/overview")
def api_admin_overview():
    """运营看板数据：全平台用量统计（仅管理员）。"""
    if not _require_admin():
        return jsonify({"error": "仅管理员可查看运营数据"}), 403
    days = request.args.get("days", default=14, type=int)
    return jsonify(_admin_overview_with_budget(days))


def _audit_ts(text):
    """把 YYYY-MM-DD 解析成当天 0 点的本地时间戳；非法返回 0。"""
    try:
        return time.mktime(time.strptime(str(text), "%Y-%m-%d"))
    except (ValueError, TypeError):
        return 0.0


def _audit_filters():
    """页面与 CSV 共用的筛选参数。"""
    from_s = (request.args.get("from") or "").strip()
    to_s = (request.args.get("to") or "").strip()
    from_ts = _audit_ts(from_s) if from_s else 0.0
    to_ts = (_audit_ts(to_s) + 86400) if to_s else 0.0
    out = {
        "user_id": request.args.get("user_id", type=int) or 0,
        "experiment_id": request.args.get("experiment_id", type=int) or 0,
        "action": (request.args.get("action") or "").strip()[:120],
        "stage": (request.args.get("stage") or "").strip()[:40],
        "keyword": (request.args.get("q") or "").strip()[:80],
        "from_ts": from_ts,
        "to_ts": to_ts,
    }
    if not from_ts and not to_ts:
        days = request.args.get("days", default=7, type=int)
        if days and days > 0:
            out["from_ts"] = time.time() - days * 86400
    return out


def _audit_csv(items):
    """导出用 CSV（UTF-8 BOM + CRLF），并防单元格公式注入。"""
    def cell(v):
        s = "" if v is None else str(v)
        if s[:1] in ("=", "+", "-", "@", "\t", "\r"):
            s = "'" + s
        return '"' + s.replace('"', '""') + '"'

    head = ["时间", "账号", "用户ID", "阶段", "动作", "判定", "操作者",
            "实验", "实验ID", "运行ID", "详情"]
    rows = [head]
    for it in items:
        rows.append([
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(it.get("ts") or 0)),
            it.get("username") or "", it.get("user_id") or "",
            it.get("stage") or "", it.get("action") or "", it.get("decision") or "",
            it.get("actor") or "", it.get("experiment_title") or "",
            it.get("experiment_id") or "", it.get("run_id") or "",
            json.dumps(it.get("detail") or {}, ensure_ascii=False),
        ])
    body = "\r\n".join(",".join(cell(c) for c in row) for row in rows)
    return ("\ufeff" + body + "\r\n").encode("utf-8")


@bp.get("/api/admin/audit")
def api_admin_audit():
    """E2：审计日志检索（仅管理员）。format=csv 时最多导出 2 万条。"""
    if not _require_admin():
        return jsonify({"error": "仅管理员可查看审计日志"}), 403
    cond = _audit_filters()
    if request.args.get("format") == "csv":
        items, page = [], 1
        while page <= 40:                 # 40 页 × 500 = 2 万条上限
            chunk = db.list_audit(page=page, size=500, **cond)
            items.extend(chunk["items"])
            if page >= chunk["pages"]:
                break
            page += 1
        resp = Response(_audit_csv(items), mimetype="text/csv")
        resp.headers["Content-Disposition"] = (
            'attachment; filename="audit-%s.csv"'
            % time.strftime("%Y%m%d-%H%M%S"))
        return resp
    data = db.list_audit(page=request.args.get("page", type=int) or 1,
                         size=request.args.get("size", type=int) or 50, **cond)
    data["generated_at"] = time.time()
    return jsonify(data)


@bp.post("/api/users/<int:uid>/password")
def api_user_password(uid):
    u = auth.current_user()
    if not u or (u["role"] != "admin" and u["id"] != uid):
        return jsonify({"error": "无权修改该账号密码"}), 403
    if not db.get_user(uid):
        return jsonify({"error": "用户不存在"}), 404
    d = request.get_json(force=True) or {}
    new_pw = d.get("password") or ""
    if not 6 <= len(new_pw) <= 128:
        return jsonify({"error": "密码长度需为 6-128 位"}), 400
    db.update_user(uid, password_hash=auth.hash_password(new_pw))
    # 管理员代办改密要留痕：谁在什么时候改了谁的密码
    if u["id"] != uid:
        target = db.get_user(uid) or {}
        db.add_audit(0, "admin", "重置用户密码",
                     {"target_uid": uid, "target": target.get("username", "")}, uid=u["id"])
    return jsonify({"ok": True})


@bp.post("/api/users/me/token")
def api_my_token():
    """当前用户（含普通成员）自行签发 CLI token。"""
    u = auth.current_user()
    return jsonify({"token": auth.issue_token(u["id"])})


@bp.post("/api/users/me/password")
def api_change_my_password():
    """用户自助改密码：必须校验当前密码。"""
    u = auth.current_user()
    d = request.get_json(force=True) or {}
    old = str(d.get("old_password") or "")
    new = str(d.get("new_password") or d.get("password") or "")
    confirm = str(d.get("confirm") or "")
    if not auth.verify_password(u, old):
        return jsonify({"error": "当前密码不正确"}), 400
    if new != confirm:
        return jsonify({"error": "两次输入的新密码不一致"}), 400
    if not 6 <= len(new) <= 128:
        return jsonify({"error": "新密码长度需为 6-128 位"}), 400
    if new == old:
        return jsonify({"error": "新密码不能与当前密码相同"}), 400
    db.update_user(u["id"], password_hash=auth.hash_password(new))
    return jsonify({"ok": True})


@bp.get("/api/profile")
def api_get_profile():
    u = auth.current_user()
    return jsonify(db.get_profile(u["id"]))


@bp.post("/api/profile")
def api_save_profile():
    """保存当前用户的科研档案；只接受白名单字段，防止写入敏感列。"""
    u = auth.current_user()
    d = request.get_json(force=True) or {}
    # 合并写：只覆盖白名单字段，保留 avatar / 日历共享 / 好友备注等其它键，
    # 否则保存一次资料会把头像标记和社交设置一起冲掉。
    profile = dict(db.get_profile(u["id"]) or {})
    for key in _PROFILE_FIELDS:
        value = d.get(key)
        if key == "skills":
            # R4：技能标签允许数组或逗号串，统一规范成 ≤8 个、每个 ≤16 字
            tags, err = social_skills.normalize(value)
            if err:
                return jsonify({"error": err}), 400
            profile[key] = tags
            continue
        if isinstance(value, (dict, list)):
            return jsonify({"error": f"{key} 字段格式不正确"}), 400
        value = str(value or "").strip()
        if len(value) > 2000:
            return jsonify({"error": f"{key} 内容不能超过 2000 字"}), 400
        profile[key] = value
    db.save_profile(u["id"], profile)
    return jsonify({"ok": True, "profile": profile})


@bp.get("/api/avatar/<int:uid>")
def api_avatar(uid):
    """登录用户可读取头像；<img> 不能带 Bearer，故也接受 query token（由 current_user 支持）。"""
    if not auth.current_user():
        abort(404)
    path = _avatar_path(uid)
    if not os.path.isfile(path):
        abort(404)
    with open(path, "rb") as fh:
        data = fh.read()
    resp = Response(data, mimetype="image/png")
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@bp.post("/api/profile/avatar")
def api_upload_avatar():
    """上传头像：统一裁成正方形 PNG（Pillow 可用时压缩到 256px），存 data/avatars。"""
    u = auth.current_user()
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"error": "没有收到图片"}), 400
    mime = (f.mimetype or "").lower()
    if mime not in _AVATAR_ALLOWED:
        return jsonify({"error": "仅支持 PNG / JPG / WEBP 图片"}), 400
    raw = f.read(_AVATAR_MAX_BYTES + 1)
    if len(raw) > _AVATAR_MAX_BYTES:
        return jsonify({"error": "图片不能超过 4MB"}), 400
    try:
        from PIL import Image, ImageOps
        import io
        im = Image.open(io.BytesIO(raw))
        im.load()
        im = ImageOps.exif_transpose(im).convert("RGB")
        # 居中裁剪为正方形，缩放到 256×256
        side = min(im.size)
        left = (im.width - side) // 2
        top = (im.height - side) // 2
        im = im.crop((left, top, left + side, top + side)).resize((256, 256), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="PNG", optimize=True)
        data = buf.getvalue()
    except ImportError:
        data = raw  # 无 Pillow：仅按 MIME 校验后原样保存
    except Exception:
        return jsonify({"error": "无法解析这张图片，请换一张"}), 400
    with open(_avatar_path(u["id"]), "wb") as fh:
        fh.write(data)
    profile = db.get_profile(u["id"])
    profile["avatar"] = True
    profile["avatar_ver"] = int(profile.get("avatar_ver") or 0) + 1
    db.save_profile(u["id"], profile)
    token = request.args.get("token") or request.headers.get("Authorization", "").replace("Bearer ", "")
    return jsonify({"ok": True, "avatar_url": _avatar_url(u["id"], profile, token=token)})


@bp.delete("/api/profile/avatar")
def api_delete_avatar():
    u = auth.current_user()
    path = _avatar_path(u["id"])
    if os.path.isfile(path):
        os.remove(path)
    profile = db.get_profile(u["id"])
    profile["avatar"] = False
    profile["avatar_ver"] = int(profile.get("avatar_ver") or 0) + 1
    db.save_profile(u["id"], profile)
    return jsonify({"ok": True})


@bp.post("/api/security/totp/setup")
def api_totp_setup():
    """生成待确认的密钥（只放 session，确认验证码后才真正落库）。"""
    secret = auth.new_totp_secret()
    session["totp_pending"] = secret
    return jsonify({"secret": secret,
                    "uri": auth.provisioning_uri(g._auth_user, secret)})


@bp.post("/api/security/totp/enable")
def api_totp_enable():
    d = request.get_json(silent=True) or {}
    secret = session.get("totp_pending") or ""
    if not secret:
        return jsonify({"ok": False, "error": "设置已过期，请重新点击「开始设置」"}), 400
    if not auth.totp_verify(secret, d.get("code")):
        return jsonify({"ok": False, "error": "验证码不正确"}), 400
    auth.enable_totp(g._auth_user, secret)
    session.pop("totp_pending", None)
    return jsonify({"ok": True})


@bp.post("/api/security/totp/disable")
def api_totp_disable():
    """关闭两步验证需要当前动态码，避免被拿到 session 的人直接关掉。"""
    d = request.get_json(silent=True) or {}
    if not auth.totp_verify(auth.totp_secret_of(g._auth_user), d.get("code")):
        return jsonify({"ok": False, "error": "验证码不正确"}), 400
    auth.disable_totp(g._auth_user)
    return jsonify({"ok": True})


@bp.post("/api/security/sessions/revoke")
def api_session_revoke():
    d = request.get_json(silent=True) or {}
    sid = str(d.get("sid") or "").strip()
    if not sid:
        return jsonify({"ok": False, "error": "缺少 sid"}), 400
    n = db.revoke_user_session(sid, uid=g._auth_user["id"])
    return jsonify({"ok": bool(n)})


@bp.post("/api/security/sessions/revoke-others")
def api_session_revoke_others():
    n = db.revoke_other_sessions(uid=g._auth_user["id"], keep_sid=session.get("sid", ""))
    return jsonify({"ok": True, "revoked": n})


@bp.post("/api/security/token/policy")
def api_token_policy():
    """设置 token 作用域与有效期；勾了「重新生成」才换新 token。"""
    d = request.get_json(silent=True) or {}
    scope = "read" if str(d.get("scope") or "").lower() == "read" else "write"
    try:
        days = max(0, min(3650, int(d.get("days") or 0)))
    except (TypeError, ValueError):
        days = 0
    db.set_token_policy(uid=g._auth_user["id"], scope=scope, days=days)
    out = {"ok": True, "scope": scope, "days": days}
    if d.get("rotate"):
        out["token"] = auth.issue_token(g._auth_user["id"], scope=scope, days=days)
    return jsonify(out)


# ---------------- M10 数据与迁移面板 ----------------

@bp.get("/api/data/info")
def api_data_info():
    """数据根、目录占用、迁移快照与备份清单（管理员）。

    绝对路径不下发：前端只需要名字和体积，路径由服务端在下载接口里自己拼。
    """
    if not _require_admin():
        return jsonify({"error": "仅管理员可查看数据搬迁信息"}), 403
    from core.storage import maintenance, migrations
    usage = maintenance.usage_breakdown()
    disk = maintenance.disk_free()
    snapshots = maintenance.list_snapshots()
    backups = maintenance.list_backups()[:8]
    for item in snapshots + backups:
        item.pop("path", None)
    return jsonify({
        "root": config.data_root_info(),
        "usage": usage,
        "snapshots": snapshots,
        "backups": backups,
        "disk": {"total": disk.total, "free": disk.free} if disk else None,
        "current_version": migrations.CURRENT_VERSION,
    })


@bp.get("/api/data/doctor")
def api_data_doctor():
    """九项体检的 JSON 结果（管理员）。前端按状态染红黄绿。"""
    if not _require_admin():
        return jsonify({"error": "仅管理员可体检"}), 403
    from core.migrate import doctor
    report = doctor.run()
    report.pop("data_root", None)
    return jsonify(report)


@bp.post("/api/data/pack")
def api_data_pack():
    """打一个全量搬迁包（管理员，同步返回）。

    体积大时请求会等几十秒——前端按钮期间保持 loading，不做异步任务，
    因为导出失败要立刻把原因（磁盘不足、后端不是 SQLite）告诉人。
    """
    if not _require_admin():
        return jsonify({"error": "仅管理员可导出数据"}), 403
    from core.migrate import pack as pack_mod
    d = request.get_json(silent=True) or {}
    try:
        res = pack_mod.create_pack(
            include_workspace=bool(d.get("include_workspace", True)),
            include_secret=bool(d.get("include_secret", True)),
            include_recordings=bool(d.get("include_recordings", False)),
        )
    except pack_mod.PackError as e:
        return jsonify({"error": str(e)}), 400
    name = os.path.basename(res["path"])
    return jsonify({"ok": True, "name": name, "bytes": res["bytes"],
                    "secrets": res["manifest"]["secrets"],
                    "url": "/api/data/pack/" + name})


@bp.get("/api/data/pack/<path:name>")
def api_data_pack_download(name):
    """下载导出的搬迁包。只允许 backups 目录下的 .rekitpack。"""
    if not _require_admin():
        return jsonify({"error": "仅管理员可下载"}), 403
    safe = os.path.basename(name)
    path = os.path.join(config.BACKUP_DIR, safe)
    if not safe.endswith(".rekitpack") or not os.path.isfile(path):
        abort(404)
    return send_file(path, as_attachment=True, download_name=safe)
