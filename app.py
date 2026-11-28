"""科研实验助手 —— 从创新点到实验报告的自动化流水线。

流程：创新点 → 实验方案 → 可执行代码 → SSH 部署运行 → 实时监控 → 自动总结。
"""
import hashlib
import itertools
import json
import os
import queue
import random
import re
import secrets
import sqlite3
import requests
import threading
import time
import traceback
from urllib.parse import urlparse, quote

from datetime import date, timedelta

from flask import (Flask, Response, abort, g, jsonify, redirect,
                   render_template, request, send_file, session, url_for)
from flask_sock import Sock
from werkzeug.security import check_password_hash

import config
from core import (ai_eval, ai_tools, auth, bus, coder, crypto, db, extract,
                  gitlineage, github, kaka, llm, mail, monitor, planner, report, ssh_runner,
                  stats as stats_mod, summarizer, terminal, workspace)
from core.agent import term_agent
from core.ai import presets, term_ask
from core.errors import error_code_for
from core.experiment_templates import (BUILTIN_TEMPLATES, builtin_by_id,
                                       public_view as builtin_public_view,
                                       clean_params as tpl_clean_params,
                                       find_placeholders, render_obj, render_text)
from core.execution import portforward, recorder
from core.infra import baseline_files, logging_setup
from core.storage import backup as data_backup
from core.social import (calendar_share, digest as social_digest,
                         dm as social_dm, endorse as social_endorse,
                         friends as social_friends,
                         resource_share as social_resources,
                         review as social_review, skills as social_skills)
from web.blueprints import api_bp

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
_BOOT_CFG = config.load_global_config()
_SCHEME = os.environ.get("REKIT_SCHEME", _BOOT_CFG["server"].get("scheme", "http")).lower()
_FORCE_HTTPS = os.environ.get(
    "REKIT_FORCE_HTTPS",
    str(_BOOT_CFG["server"].get("force_https", _SCHEME == "https"))).lower() \
    not in ("0", "false", "no")

logging_setup.setup_logging()
app = Flask(__name__)
# T8：日志统一走 root logger（带 request_id + 脱敏），避免 Flask 默认 handler 重复输出
app.logger.handlers.clear()
app.logger.propagate = True
app.config["JSON_AS_ASCII"] = False
app.config["MAX_CONTENT_LENGTH"] = 12 * 1024 * 1024      # 文稿上传上限
app.secret_key = config.get_or_create_secret_key()
app.permanent_session_lifetime = timedelta(days=_BOOT_CFG["auth"]["session_days"])
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SECURE"] = _SCHEME == "https"
app.config["PREFERRED_URL_SCHEME"] = _SCHEME
# T30：静态资源 URL 带内容指纹（见 _asset_url），因此可以放心长缓存
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 31536000
config.ensure_dirs()
db.init_db()
config.migrate_config_secrets()
db.migrate_host_secrets()
auth.migrate_local_token()
auth.ensure_admin()
auth.migrate_admin_password_file()

# WebSocket：网页终端用
sock = Sock(app)


# ---------------- 全局鉴权 ----------------
_API_PUBLIC = {"/api/auth/login", "/api/auth/register"}


@app.before_request
def _force_https():
    if not _FORCE_HTTPS or request.is_secure:
        return None
    if (_BOOT_CFG["security"].get("trust_proxy")
            and request.headers.get("X-Forwarded-Proto", "").lower() == "https"):
        return None
    return redirect(request.url.replace("http://", "https://", 1), code=308)


@app.errorhandler(Exception)
def _unhandled_error(e):
    """T7：/api/* 的未捕获异常统一返回 JSON 500（带 request_id，不回传 traceback）。"""
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return e
    rid = getattr(g, "request_id", "") or "-"
    try:
        app.logger.exception("[%s] 未处理异常 %s %s", rid, request.method, request.path)
    except Exception:
        pass
    if request.path.startswith("/api/"):
        return jsonify({"error": "服务器内部错误", "request_id": rid}), 500
    raise e


@app.after_request
def _security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    if _SCHEME == "https":
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    rid = getattr(g, "request_id", "")
    if rid:
        resp.headers.setdefault("X-Request-ID", rid)
    # HTML 一律不缓存：避免模板更新后浏览器仍用旧 DOM，与新静态 JS 版本错配
    if resp.mimetype == "text/html":
        resp.headers.setdefault("Cache-Control", "no-store, must-revalidate")
    # T30：带指纹的静态资源给一年期强缓存（改文件即换 URL，不必强刷）；
    # 裸路径（JS 内部引用、测试直连）保留 1 小时，避免旧文件被长期钉死。
    if request.path.startswith("/static/"):
        if request.args.get("v"):
            resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            # 裸路径没有指纹，不能被钉死一年（SEND_FILE_MAX_AGE_DEFAULT 是 1 年）
            resp.headers["Cache-Control"] = "public, max-age=3600"
    return resp


@app.after_request
def _attach_error_code(resp):
    """T31：错误响应补稳定 code。

    中文 `error` 保持不变（兼容老前端与日志检索），额外附 `code`，
    前端英文界面按 code 翻译，外部集成也不再依赖中文字面量。
    只在 /api/* 的 JSON 错误响应上生效，成功响应与页面不动。
    """
    if resp.status_code < 400 or resp.mimetype != "application/json":
        return resp
    try:
        data = resp.get_json(silent=True)
        if not isinstance(data, dict) or data.get("code") or not data.get("error"):
            return resp
        code = error_code_for(data["error"])
        if not code:
            return resp
        data["code"] = code
        resp.set_data(app.json.dumps(data, ensure_ascii=False))
        resp.headers["Content-Type"] = "application/json; charset=utf-8"
    except Exception:
        # 编码只是锦上添花，任何失败都不该影响原响应
        pass
    return resp


@app.before_request
def _load_user():
    """每个请求都解析登录用户并写入 config 上下文，db 层据此自动隔离。"""
    # T8：给每个请求一个可串联的 request_id（日志/500 响应都带上）
    g.request_id = (request.headers.get("X-Request-ID") or "").strip()[:64] \
        or secrets.token_hex(6)
    user = auth.current_user()
    if user:
        config.set_current_uid(user["id"])
        # E9：只读 token 只允许 GET/HEAD，写操作直接 403，避免误删数据
        if (getattr(g, "_auth_via_token", False)
                and str(user.get("token_scope") or "write").lower() == "read"
                and request.method not in ("GET", "HEAD", "OPTIONS")):
            return jsonify({"error": "当前 API token 为只读作用域，不能执行写操作"}), 403
    else:
        config.set_current_uid(None)
        # API 统一拦截：避免逐条路由漏加装饰器
        public_share_comment = (request.path.startswith("/api/share/")
                                and request.path.endswith("/comment"))
        if (request.path.startswith("/api/") and request.path not in _API_PUBLIC
                and not public_share_comment):
            return jsonify({"error": "未登录或登录已失效，请先执行 rekit login"}), 401


# ---------------- T3：写请求 Origin 校验 ----------------
@app.before_request
def _csrf_origin_guard():
    """POST/PUT/PATCH/DELETE 的 /api/* 请求必须通过 Origin 校验。

    浏览器同源 POST 会带 Origin（与 Host 相同即通过）；curl / CLI 无 Origin 直接放行。
    与 WebSocket 握手复用同一套 _origin_allowed() 白名单。
    """
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    if not request.path.startswith("/api/"):
        return None
    if not _origin_allowed():
        return jsonify({"error": "跨站请求已拒绝（Origin 校验失败）"}), 403
    # T22：有会话的写请求还要带 CSRF token。
    # 无会话的请求（CLI、Bearer 只读分享）交给上面的 Origin 规则，避免打断自动化脚本。
    if session.get("uid") and not _csrf_token_ok():
        return jsonify({"error": "页面已过期，请刷新后重试", "code": "csrf"}), 403


def _csrf_token():
    """当前会话的 CSRF token；无会话（CLI / 公开分享页）返回空串。"""
    if not session.get("uid"):
        return ""
    tok = session.get("_csrf")
    if not tok:
        tok = secrets.token_urlsafe(24)
        session["_csrf"] = tok
    return tok


def _csrf_token_ok():
    expect = session.get("_csrf") or ""
    got = request.headers.get("X-CSRF-Token") or request.form.get("_csrf") or ""
    return bool(expect) and secrets.compare_digest(str(expect), str(got))


# ---------------- T4 / T5：进程内限流 ----------------
_RATE_LOCK = threading.Lock()
_AUTH_FAILS = {}      # key -> {"fails": n, "lock_until": ts}
_RATE_HITS = {}       # key -> [ts, ...] 滑动窗口


def _client_ip():
    ip = (request.headers.get("X-Forwarded-For") or request.remote_addr or "")
    return ip.split(",")[0].strip() or "unknown"


def _rate_key(prefix, extra=""):
    return f"{prefix}|{_client_ip()}|{extra}"


def _auth_locked_for(key):
    with _RATE_LOCK:
        rec = _AUTH_FAILS.get(key)
        if not rec:
            return 0
        return max(0, int(rec["lock_until"] - time.time()))


def _auth_record_fail(key, limit=5, lock_seconds=60):
    with _RATE_LOCK:
        rec = _AUTH_FAILS.setdefault(key, {"fails": 0, "lock_until": 0.0})
        rec["fails"] += 1
        if rec["fails"] >= limit:
            rec["lock_until"] = time.time() + lock_seconds
        return rec["fails"]


def _auth_clear_fail(key):
    with _RATE_LOCK:
        _AUTH_FAILS.pop(key, None)


def _rate_hit(key, limit, window):
    """滑动窗口限流：允许则返回 0，超限返回需要等待的秒数。"""
    ts = time.time()
    with _RATE_LOCK:
        arr = _RATE_HITS.setdefault(key, [])
        arr[:] = [t for t in arr if ts - t < window]
        if len(arr) >= limit:
            return max(1, int(window - (ts - arr[0])))
        arr.append(ts)
    return 0


def _too_many(wait, message="请求过于频繁"):
    resp = jsonify({"error": f"{message}，请 {wait} 秒后再试"})
    resp.status_code = 429
    resp.headers["Retry-After"] = str(wait)
    return resp


def _rate_fail_count(key, window):
    """T28：只统计「失败」次数，不占用成功配额。返回 (次数, 等待秒数)。"""
    ts = time.time()
    with _RATE_LOCK:
        arr = _RATE_HITS.setdefault(key, [])
        arr[:] = [t for t in arr if ts - t < window]
        return len(arr), (max(1, int(window - (ts - arr[0]))) if arr else 0)


def _rate_fail_note(key):
    with _RATE_LOCK:
        _RATE_HITS.setdefault(key, []).append(time.time())


SHARE_PWD_MAX_FAIL = 10
SHARE_PWD_FAIL_WINDOW = 600


def _share_pwd_state(share, given):
    """T28：分享密码校验 + 失败次数限制 + 老哈希透明升级。

    返回 "ok" / "bad" / "locked"：同一链接 10 分钟内错 10 次即锁，
    锁定期间即使密码正确也不放行（防爆破），10 分钟后自动解锁。
    """
    if not (share.get("password_hash") or ""):
        return "ok"
    key = _rate_key("share_pwd", share["id"])
    fails, _wait = _rate_fail_count(key, SHARE_PWD_FAIL_WINDOW)
    if fails >= SHARE_PWD_MAX_FAIL:
        return "locked"
    if auth.verify_share_password(given, share["salt"], share["password_hash"]):
        if auth.share_hash_needs_rehash(share["password_hash"]):
            # 老格式（salt + 裸 sha256 / pbkdf2）验证成功后就地升级为 argon2id，访客无感
            try:
                db.set_share_password_hash(
                    share["id"], auth.hash_share_password(given, share["salt"]))
            except Exception:
                pass
        return "ok"
    _rate_fail_note(key)
    return "bad"


_ASSET_CACHE = {}
_ASSET_LOCK = threading.Lock()


def _asset_url(filename):
    """T30：给静态资源带上内容指纹，配合一年期缓存头实现可靠失效。

    指纹取 (mtime, size)，改文件即换 URL；进程内缓存，热更新也能生效。
    """
    try:
        st = os.stat(os.path.join(app.static_folder, filename))
        key = (int(st.st_mtime_ns), st.st_size)
    except OSError:
        return url_for("static", filename=filename)
    with _ASSET_LOCK:
        hit = _ASSET_CACHE.get(filename)
        if hit is None or hit[0] != key:
            digest = hashlib.md5(("%s|%s" % key).encode()).hexdigest()[:8]
            hit = (key, digest)
            _ASSET_CACHE[filename] = hit
    return url_for("static", filename=filename) + "?v=" + hit[1]


@app.context_processor
def _inject_user():
    u = getattr(g, "_auth_user", None)
    avatar_url = ""
    hide_friends = False
    if u:
        try:
            avatar_url = _avatar_url(u["id"], token=request.args.get("token", ""))
        except Exception:
            avatar_url = ""
        try:
            hide_friends = bool((db.get_profile(u["id"]) or {}).get("hide_friends"))
        except Exception:
            hide_friends = False
    return {"current_user": u,
            "avatar_url": avatar_url,
            "hide_friends": hide_friends,
            "auth_enabled": True,
            "csrf_token": _csrf_token(),
            "asset": _asset_url,
            "active": getattr(g, "active_page", "")}


@app.template_filter("timestamp")
def _ts_filter(value):
    return report.db_time(value)


@app.template_filter("dataset_name")
def _ds_filter(value):
    return value.get("name", "") if isinstance(value, dict) else str(value)


def _set_active(name):
    g.active_page = name


# ---------------- F24 实验日历 ----------------
def _is_day(value):
    """'YYYY-MM-DD' 且真实存在的日期才算合法。"""
    s = str(value or "").strip()[:10]
    if len(s) != 10:
        return False
    try:
        date.fromisoformat(s)
    except ValueError:
        return False
    return True


def _month_range(value):
    """'YYYY-MM' → (本月首日, 本月末日, 'YYYY-MM')；非法输入回落到当月。"""
    today = date.today()
    month = str(value or "").strip()[:7]
    try:
        y, m = int(month[:4]), int(month[5:7])
        if not (1 <= m <= 12) or y < 1970:
            raise ValueError
        first = date(y, m, 1)
    except (ValueError, TypeError):
        first = date(today.year, today.month, 1)
    nxt = date(first.year + 1, 1, 1) if first.month == 12 \
        else date(first.year, first.month + 1, 1)
    return first.isoformat(), (nxt - timedelta(days=1)).isoformat(), first.strftime("%Y-%m")


def own_exp_or_404(eid, action="read"):
    """校验实验可见性与项目角色权限。

    db.get_experiment 已按“本人或项目成员”过滤；这里再按动作检查
    viewer / editor / owner 的最小角色，避免越权修改、运行或删除。
    """
    exp = db.get_experiment(eid)
    if not exp:
        abort(404)
    if not db.role_allows(db.experiment_role(exp), action):
        abort(403)
    return exp


def own_project_or_404(pid, action="read"):
    project = db.get_project(pid)
    if not project:
        abort(404)
    if not db.role_allows(db.get_project_role(pid), action):
        abort(403)
    return project


def own_run_or_404(rid, action="read"):
    run = db.get_run(rid)
    if not run:
        abort(404)
    exp = db.get_experiment(run["experiment_id"])
    if exp and not db.role_allows(db.experiment_role(exp), action):
        abort(403)
    return run


def own_host_or_404(hid):
    host = db.get_host(hid)
    if not host:
        abort(404)
    return host


def own_host_or_404_safe(hid):
    """同 own_host_or_404，但返回 None 而不是抛 404（调用方要自定义错误文案）。"""
    return db.get_host(hid)


@app.errorhandler(404)
def _not_found(e):
    if request.path.startswith("/api/"):
        return jsonify({"error": "资源不存在或无权限访问"}), 404
    return render_template("errors/error.html", code=404, title="这个页面不存在",
                           tip="链接可能已被删除或过期。复核链接只有收到邀请的人能打开；"
                               "「请好友复核」页只有实验发起人能进。"), 404


@app.errorhandler(403)
def _forbidden(e):
    if request.path.startswith("/api/"):
        return jsonify({"error": "当前项目角色无权执行此操作"}), 403
    return render_template("errors/error.html", code=403, title="没有权限打开",
                           tip="这条内容不属于当前账号，或对方已经撤销了分享。"
                               "换用被邀请的账号登录，或回到好友页继续。"), 403


# 服务端渲染状态徽章（与 static/js/app.js 的 statusBadge 保持一致）
_STATUS_MAP = {
    "draft": ("idle", "待开始"), "planned": ("idle", "方案就绪"),
    "coded": ("idle", "代码就绪"), "running": ("run", "运行中"),
    "uploading": ("run", "上传中"), "setup": ("run", "配置环境"),
    "pending": ("run", "等待中"), "done": ("ok", "已完成"),
    "finished": ("ok", "已完成"), "failed": ("err", "失败"),
    "lost": ("err", "失联"), "stopped": ("warn", "已停止"),
}


def status_badge(st):
    cls, label = _STATUS_MAP.get(st, ("idle", st or "未知"))
    return f'<span class="badge {cls}"><i class="dot"></i>{label}</span>'


app.jinja_env.globals["statusBadge"] = status_badge


# ---------------- 后台任务 ----------------

def bg(exp_id, kind, fn, *args, **kw):
    """把耗时任务（LLM 生成 / 部署）丢到后台，通过 SSE 通知前端。

    线程不继承 Flask 请求里的 ContextVar，所以在这里把 uid 传进去重设，
    否则后台线程里的 db 调用会落到默认用户、写串数据。
    """
    uid = config.current_uid()

    def runner():
        with config.as_user(uid):
            bus.publish(exp_id, {"type": "job", "kind": kind, "state": "started"})
            try:
                fn(exp_id, *args, **kw)
                bus.publish(exp_id, {"type": "job", "kind": kind, "state": "done"})
            except Exception as e:
                app.logger.exception("后台任务 %s 失败", kind)
                msg = crypto.redact(f"{kind} 失败：{e}")
                bus.publish(exp_id, {"type": "job", "kind": kind, "state": "error", "error": msg})
                bus.note(exp_id, msg, "error")
                db.add_event(exp_id, None, msg, kind="error", level="error")

    threading.Thread(target=runner, daemon=True).start()


def _record_llm_usage(stage, exp_id, run_id=None):
    usage = llm.last_usage()
    if not usage:
        return
    db.add_usage(stage, usage.get("model", ""), usage.get("prompt_tokens", 0),
                 usage.get("completion_tokens", 0),
                 request_id=usage.get("request_id", ""),
                 experiment_id=exp_id, run_id=run_id)


def _job_plan(exp_id, feedback=None):
    exp = db.get_experiment(exp_id)
    bus.note(exp_id, "正在解析创新点，生成实验方案…")
    # 有 baseline 代码时，方案要围绕「在它上面改哪里」来写
    baseline = baseline_files.summary(exp_id)
    if baseline:
        bus.note(exp_id, "已带上 baseline 代码作为改造起点")
    try:
        plan = planner.make_plan(exp["innovation"], feedback=feedback, baseline=baseline)
    except llm.LLMError as e:
        if "还没配置" in str(e) or "API Key" in str(e):
            plan = planner.fallback_plan(exp["innovation"])
            bus.note(exp_id, "LLM 未配置，已用通用模板生成方案（配置后可重新生成）", "warn")
        else:
            raise
    _record_llm_usage("plan", exp_id)
    db.update_experiment(exp_id, plan_json=json.dumps(plan, ensure_ascii=False),
                         status="planned", title=exp["title"])
    try:
        from core import ai_trust
        ai_trust.record_output(exp_id, None, "plan", plan,
                               {"experiment_id": exp_id}, uid=exp.get("user_id"))
    except Exception:
        pass
    db.add_audit(exp_id, "plan", "生成方案",
                 {"before": exp.get("plan_json") or "", "after": plan.get("title") or "",
                  "feedback": feedback or ""}, decision="已生成")
    if exp.get("mode") == "copilot":
        db.update_experiment(exp_id, checkpoint="code")
    bus.note(exp_id, f"方案已生成：{plan['title']}")
    db.add_event(exp_id, None, f"实验方案已生成：{plan['title']}", kind="stage")


def _job_code(exp_id, feedback=None, host_id=None):
    exp = db.get_experiment(exp_id)
    plan = json.loads(exp.get("plan_json") or "{}")
    if not plan:
        raise ValueError("请先生成实验方案")
    host = db.get_host(host_id) if host_id else None
    bus.note(exp_id, "正在编写实验代码…")
    baseline = baseline_files.summary(exp_id)
    if baseline:
        bus.note(exp_id, "在 baseline 代码基础上改造")
    try:
        code = coder.generate_code(plan, python_bin=(host or {}).get("python_bin", "python3"),
                                   gpu=bool((host or {}).get("gpu")), feedback=feedback,
                                   baseline=baseline)
    except llm.LLMError as e:
        if "API Key" in str(e) or "还没配置" in str(e):
            code = coder.fallback_code(plan)
            bus.note(exp_id, "LLM 未配置，已生成占位实验代码（可手动替换）", "warn")
        elif "返回为空" in str(e) or "结构不完整" in str(e):
            # 方案太简单 / 模型偶发空返回：仍给一份可跑的占位代码，避免按钮“没反应”
            code = coder.fallback_code(plan)
            bus.note(exp_id, f"{e}；已生成占位代码，可补全方案后点「重新生成代码」", "warn")
        else:
            raise
    _record_llm_usage("code", exp_id)
    old_files = [f.get("path") for f in json.loads(exp.get("code_json") or "{}").get("files", [])]
    workspace.write_files(exp_id, code)
    db.update_experiment(exp_id, code_json=json.dumps(code, ensure_ascii=False), status="coded")
    try:
        from core import ai_trust
        ai_trust.record_output(exp_id, None, "code",
                               {"files": [f["path"] for f in code.get("files", [])],
                                "entry": code.get("entry", ""), "notes": code.get("notes", "")},
                               {"experiment_id": exp_id}, uid=exp.get("user_id"))
    except Exception:
        pass
    db.add_audit(exp_id, "code", "生成代码",
                 {"before_files": old_files,
                  "after_files": [f.get("path") for f in code.get("files", [])],
                  "feedback": feedback or ""}, decision="已生成")
    if exp.get("mode") == "copilot":
        db.update_experiment(exp_id, checkpoint="run")
    bus.note(exp_id, f"代码已生成，共 {len(code['files'])} 个文件")
    db.add_event(exp_id, None, f"代码已生成：{', '.join(f['path'] for f in code['files'])}", kind="stage")


def _job_run(exp_id, run_id, host_id, code, seed=42):
    ssh_runner.deploy_and_launch(run_id, host_id, exp_id, code, seed=seed)


# ---------------- 登录 / 注册 ----------------

def _registration_enabled():
    return bool(config.load_global_config()["auth"].get("allow_registration", True))


def _safe_next(nxt):
    nxt = nxt or ""
    # 没有 next 时默认落到主页面；有 next（来自 login_required 的原访问页）则尊重它
    return nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("home_page")


def _safe_url(value):
    value = str(value or "").strip()
    return value if value.lower().startswith(("http://", "https://")) else ""


_PROFILE_FIELDS = (
    "name", "title", "affiliation", "research_fields", "keywords",
    "bio", "skills", "education", "experience", "email",
    "orcid", "scholar", "github", "website",
)

EXPERIMENT_TEMPLATES = BUILTIN_TEMPLATES


def _template_payloads(tpl_row=None, builtin=None, params=None):
    """把模板统一成 (plan_json, code_json, criteria_json)：项目模板存字符串，内置模板存 dict。

    F21：给了 params 时先做 {{占位符}} 渲染，渲染结果落库（模板本身不改）。
    """
    params = params or {}

    def _render_json(raw, obj):
        if not params:
            return raw
        if obj is not None:
            try:
                return json.dumps(render_obj(obj, params), ensure_ascii=False)
            except Exception:
                pass
        return render_text(raw, params)

    if tpl_row:
        out = []
        for key in ("plan_json", "code_json", "criteria_json"):
            raw = tpl_row.get(key) or ""
            if not raw:
                out.append("")
                continue
            try:
                out.append(_render_json(raw, json.loads(raw)))
            except Exception:
                out.append(render_text(raw, params))
        return tuple(out)

    def _dumps(v):
        if not v:
            return ""
        return json.dumps(render_obj(v, params) if params else v, ensure_ascii=False)
    if builtin:
        return (_dumps(builtin.get("plan")),
                _dumps(builtin.get("code")),
                _dumps(builtin.get("criteria")))
    return ("", "", "")


def _normalize_email(value):
    value = str(value or "").strip().lower()
    if not value:
        return ""
    if len(value) > 254 or "@" not in value or value.startswith("@") or value.endswith("@"):
        return None
    return value


def _create_account(username, password, role="member", email=""):
    username = str(username or "").strip()
    password = str(password or "")
    if not 2 <= len(username) <= 32:
        return None, username, "用户名长度需为 2-32 个字符"
    if not 6 <= len(password) <= 128:
        return None, username, "密码长度需为 6-128 位"
    email = _normalize_email(email)
    if email is None:
        return None, username, "邮箱格式不正确"
    if db.get_user_by_name(username):
        return None, username, "用户名已存在"
    if email and db.get_user_by_email(email):
        return None, username, "该邮箱已被注册"
    try:
        uid = db.add_user(username, auth.hash_password(password), role=role, email=email)
    except db.IntegrityError:
        return None, username, "用户名或邮箱已存在"
    return uid, username, ""


@app.route("/healthz")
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


@app.route("/login", methods=["GET", "POST"])
def login_page():
    if current_user_ok():
        return redirect(url_for("home_page"))
    error, mode = "", (request.form.get("mode") or "login")
    if request.method == "POST":
        nxt = request.args.get("next") or request.form.get("next") or ""
        if mode == "register":
            if not _registration_enabled():
                error = "当前未开放注册，请联系管理员"
            else:
                username = request.form.get("username") or ""
                password = request.form.get("password") or ""
                if password != (request.form.get("confirm") or ""):
                    error = "两次输入的密码不一致"
                else:
                    uid, username, error = _create_account(
                        username, password, email=request.form.get("email") or "")
                    if not error:
                        auth.login_user(uid)
                        return redirect(_safe_next(nxt))
        else:
            username = (request.form.get("username") or "").strip()
            password = request.form.get("password") or ""
            # T4：网页表单登录与 API 共用同一套失败计数
            fail_key = _rate_key("login", username.lower())
            locked = _auth_locked_for(fail_key)
            if locked:
                error = f"尝试次数过多，请 {locked} 秒后再试"
            else:
                user = db.get_user_by_name(username)
                if user and auth.verify_password(user, password):
                    _auth_clear_fail(fail_key)
                    if auth.totp_enabled(user):
                        # E9：密码对但开了两步验证 → 先挂起，跳到验证码页
                        session.clear()
                        session["pending_2fa"] = int(user["id"])
                        session["pending_2fa_next"] = _safe_next(nxt)
                        session["pending_2fa_remember"] = bool(request.form.get("remember"))
                        return redirect(url_for("login_2fa"))
                    auth.login_user(user["id"], remember=bool(request.form.get("remember")))
                    return redirect(_safe_next(nxt))
                fails = _auth_record_fail(fail_key)
                if fails >= 3:
                    time.sleep(min(2 ** (fails - 3), 4))
                error = "用户名或密码错误"
    return render_template("auth/login.html", error=error, mode=mode,
                           next=request.args.get("next", ""),
                           can_register=_registration_enabled(),
                           password_reset_enabled=mail.is_enabled())


@app.route("/login/2fa", methods=["GET", "POST"])
def login_2fa():
    """E9 两步验证第二步：密码已通过，这里只校验 6 位动态码。"""
    if current_user_ok():
        return redirect(url_for("home_page"))
    pending = session.get("pending_2fa")
    if not pending:
        return redirect(url_for("login_page"))
    user = db.get_user(pending)
    if not user or not auth.totp_enabled(user):
        session.pop("pending_2fa", None)
        return redirect(url_for("login_page"))
    error = ""
    if request.method == "POST":
        code = (request.form.get("code") or "").strip()
        fail_key = _rate_key("2fa", str(user["id"]))
        locked = _auth_locked_for(fail_key)
        if locked:
            error = f"尝试次数过多，请 {locked} 秒后再试"
        elif auth.totp_verify(auth.totp_secret_of(user), code):
            _auth_clear_fail(fail_key)
            nxt = session.pop("pending_2fa_next", "") or "/home"
            remember = bool(session.pop("pending_2fa_remember", False))
            session.pop("pending_2fa", None)
            auth.login_user(user["id"], remember=remember)
            return redirect(_safe_next(nxt))
        else:
            _auth_record_fail(fail_key)
            error = "验证码不正确，或已过期，请重新输入"
    return render_template("auth/twofa.html", error=error,
                           username=user.get("username") or "")


def current_user_ok():
    return auth.current_user() is not None


@api_bp.post("/api/auth/login")
def api_auth_login():
    """供 CLI/脚本登录：校验账号密码，返回可持久化的 API token。"""
    d = request.get_json(force=True) or {}
    username = (d.get("username") or "").strip()
    password = d.get("password") or ""
    # T4：同一 IP + 账号 5 次失败后锁定 60s，期间直接 429，不再跑 PBKDF2
    fail_key = _rate_key("login", username.lower())
    locked = _auth_locked_for(fail_key)
    if locked:
        return _too_many(locked, "尝试次数过多")
    user = db.get_user_by_name(username)
    if not user or not auth.verify_password(user, password):
        fails = _auth_record_fail(fail_key)
        if fails >= 3:
            time.sleep(min(2 ** (fails - 3), 4))   # 1s / 2s / 4s 退避
        return jsonify({"error": "用户名或密码错误"}), 401
    _auth_clear_fail(fail_key)
    # E9：开了两步验证的账号，CLI 登录必须带 code
    if auth.totp_enabled(user):
        code = str(d.get("code") or "").strip()
        if not code:
            return jsonify({"error": "该账号已开启两步验证，请附带 code 字段", "need_2fa": True}), 401
        key = _rate_key("2fa", str(user["id"]))
        locked = _auth_locked_for(key)
        if locked:
            return _too_many(locked, "尝试次数过多")
        if not auth.totp_verify(auth.totp_secret_of(user), code):
            _auth_record_fail(key)
            return jsonify({"error": "验证码不正确", "need_2fa": True}), 401
        _auth_clear_fail(key)
    # 同时建立 session（网页 API 调用）与 token（CLI/脚本），两者都可用
    auth.login_user(user["id"])
    token = auth.issue_token(user["id"])
    return jsonify({"token": token, "user": {"id": user["id"],
                                              "username": user["username"],
                                              "role": user["role"]}})


@api_bp.get("/api/auth/me")
def api_auth_me():
    u = auth.current_user()
    if not u:
        return jsonify({"error": "未登录"}), 401
    return jsonify({"id": u["id"], "username": u["username"], "role": u["role"]})


@api_bp.post("/api/auth/token")
def api_auth_token():
    """已登录（session）时签发/轮换 token，供网页端拿去配 CLI。"""
    u = auth.current_user()
    if not u:
        return jsonify({"error": "未登录"}), 401
    return jsonify({"token": auth.issue_token(u["id"])})


@api_bp.post("/api/auth/register")
def api_auth_register():
    """自助注册成员账号；可通过 auth.allow_registration 关闭。"""
    if not _registration_enabled():
        return jsonify({"error": "注册已关闭，请联系管理员创建账号"}), 403
    # T4：注册接口按 IP 限 5 次 / 10 分钟，避免批量建号与 PBKDF2 放大
    wait = _rate_hit(_rate_key("register"), 5, 600)
    if wait:
        return _too_many(wait, "注册请求过于频繁")
    d = request.get_json(force=True) or {}
    uid, username, err = _create_account(d.get("username"), d.get("password"),
                                         email=d.get("email") or "")
    if err:
        return jsonify({"error": err}), (409 if "已存在" in err else 400)
    return jsonify({"token": auth.issue_token(uid), "user": {
        "id": uid, "username": username, "role": "member"}})


@app.post("/logout")
def logout_page():
    auth.logout_user()
    return redirect(url_for("login_page"))


@app.route("/register", methods=["GET", "POST"])
def register_page():
    if current_user_ok():
        return redirect(url_for("home_page"))
    if not _registration_enabled():
        return redirect(url_for("login_page"))
    error = ""
    nxt = request.form.get("next") or request.args.get("next", "")
    if request.method == "POST":
        username = request.form.get("username") or ""
        password = request.form.get("password") or ""
        email = request.form.get("email") or ""
        if password != (request.form.get("confirm") or ""):
            error = "两次输入的密码不一致"
        else:
            uid, username, error = _create_account(username, password, email=email)
            if not error:
                auth.login_user(uid)
                return redirect(_safe_next(nxt))
    return render_template("auth/register.html", error=error, next=nxt,
                           password_reset_enabled=mail.is_enabled())


# ---------------- 忘记密码 / 邮件重置 ----------------

_PASSWORD_RESET_GENERIC_MSG = "如果该邮箱已注册且已开启找回，重置链接已发送到邮箱，请查收。"


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password_page():
    if not mail.is_enabled():
        return redirect(url_for("login_page"))
    error, sent = "", False
    if request.method == "POST":
        email = _normalize_email(request.form.get("email") or "") or ""
        user = db.get_user_by_email(email) if email else None
        if user:
            ttl = int(config.load_global_config()["auth"].get("password_reset_ttl_sec", 1800))
            token, _ = db.issue_password_reset_token(user["id"], ttl_sec=ttl)
            # 用配置的 scheme 构造绝对链接（本地 HTTPS 场景保证点开可用）
            scheme = _SCHEME if _FORCE_HTTPS else request.scheme
            base = request.host_url.rstrip("/")
            if _FORCE_HTTPS and base.startswith("http://"):
                base = "https://" + base[len("http://"):]
            reset_url = "%s%s" % (base, url_for("reset_password_page", token=token))
            try:
                mail.send_password_reset(email, reset_url, ttl_minutes=max(1, ttl // 60))
            except mail.MailError as exc:
                error = "邮件发送失败：%s" % exc
            else:
                app.logger.warning("password reset requested for uid=%s", user["id"])
        # 无论邮箱是否存在都显示同一句话，防止账号枚举
        sent = not error
    return render_template("auth/forgot_password.html", error=error, sent=sent)


@app.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password_page(token):
    if not mail.is_enabled():
        return redirect(url_for("login_page"))
    error = ""
    if request.method == "POST":
        password = request.form.get("password") or ""
        confirm = request.form.get("confirm") or ""
        if password != confirm:
            error = "两次输入的密码不一致"
        elif not 6 <= len(password) <= 128:
            error = "密码长度需为 6-128 位"
        else:
            uid = db.consume_password_reset_token(token)
            if not uid:
                error = "链接无效或已过期，请重新申请"
            else:
                db.update_user(uid, password_hash=auth.hash_password(password),
                               api_token_hash="", token_salt="")
                app.logger.warning("password reset succeeded for uid=%s", uid)
                return redirect(url_for("login_page"))
    return render_template("auth/reset_password.html", error=error, token=token)


# ---------------- 页面 ----------------

@app.route("/home")
@auth.login_required
def home_page():
    _set_active("home")
    return render_template("workspace/home.html")


@app.route("/")
@auth.login_required
def index():
    _set_active("exp")
    all_exps = db.list_experiments()
    busy = sum(1 for e in all_exps if e["status"] in
               ("running", "setup", "uploading", "pending"))
    done = sum(1 for e in all_exps if e["status"] in ("finished", "done"))
    stats = {"exp": len(all_exps), "busy": busy, "done": done,
             "hosts": len(db.list_hosts())}
    recent = db.recent_runs(8)
    failed = [r for r in recent if r["status"] in ("failed", "lost", "stopped")]
    # T34：首屏只渲染前 20 条，其余由前端「加载更多」拉取，避免 DOM 随实验数线性增长
    page_size = 20
    exps = all_exps[:page_size]
    group_counts = {}
    for e in all_exps:
        key = e["project_id"] or 0
        group_counts[key] = group_counts.get(key, 0) + 1
    return render_template("workspace/index.html", experiments=exps,
                           exp_total=len(all_exps),
                           exp_has_more=len(all_exps) > page_size,
                           exp_page_size=page_size,
                           exp_group_counts=group_counts,
                           hosts=db.list_hosts(), stats=stats,
                           recent_runs=recent, failed_runs=failed,
                           timeline=db.global_timeline(30),
                           templates=EXPERIMENT_TEMPLATES,
                           projects=db.list_projects(),
                           llm_ok=llm.is_configured())


@app.route("/calendar")
@auth.login_required
def calendar_page():
    """F24：月视图实验日历，服务端只渲染当月首屏，切月/编辑由前端走 API。"""
    _set_active("calendar")
    start, end, month = _month_range(request.args.get("month"))
    exps = [{"id": e["id"], "title": e["title"], "project_id": e["project_id"],
             "status": e["status"]}
            for e in db.list_experiments(limit=300)]
    return render_template("workspace/calendar.html",
                           month=month, start=start, end=end,
                           today=date.today().isoformat(),
                           plans=db.list_exp_plans(start, end),
                           stats=db.exp_plan_stats(start, end),
                           projects=db.list_projects(),
                           experiments=exps,
                           plan_statuses=db.PLAN_STATUSES)


@app.route("/knowledge")
@auth.login_required
def knowledge_page():
    """F16 + F19：跨项目结论检索与失败知识库。"""
    _set_active("knowledge")
    return render_template("workspace/knowledge.html",
                           active="knowledge",
                           projects=db.list_projects())


@app.route("/projects")
@auth.login_required
def projects_page():
    _set_active("projects")
    show_archived = request.args.get("archived") == "1"
    projects = db.list_projects(include_archived=show_archived)
    enriched = []
    for p in projects:
        d = dict(p)
        d["members"] = db.list_project_members(p["id"])
        d["experiments"] = db.list_experiments(project_id=p["id"],
                                                include_archived_projects=True)
        enriched.append(d)
    return render_template("workspace/projects.html", projects=enriched,
                           show_archived=show_archived, all_users=db.list_users())


@app.route("/project/<int:pid>")
@auth.login_required
def project_detail_page(pid):
    _set_active("projects")
    own_project_or_404(pid)
    project = db.get_project(pid)
    return render_template(
        "workspace/project.html",
        project=project,
        role=db.get_project_role(pid),
        perms=db.project_permissions(pid),
        members=db.list_project_members(pid),
        experiments=db.list_experiments(project_id=pid, include_archived_projects=True),
        projects=db.list_projects(),
        all_users=db.list_users(),
        # F6 看板 / F8 血缘 / F7 结论 / F11 模板 / F12 对账
        board=db.project_board(pid),
        lineage=db.project_lineage(pid),
        conclusions=db.list_conclusions(pid, limit=50),
        templates=db.list_project_templates(pid),
        reconcile=db.gpu_reconcile(pid, days=14))


@app.route("/invite/<token>")
@auth.login_required
def invite_page(token):
    """63：邀请落地页。失效链接不展示项目名。"""
    _set_active("projects")
    view = db.invite_public_view(token)
    if not view:
        return render_template("workspace/invite.html", invite=None, project=None,
                               current="", already=False), 404
    role = db.get_project_role(view["project"]["id"])
    invitee = int((view.get("invite") or {}).get("invitee_id") or 0)
    wrong_user = ""
    if invitee and invitee != int(g._auth_user["id"]):
        wrong_user = (db.get_user(invitee) or {}).get("username") or "另一位用户"
    return render_template("workspace/invite.html", invite=view["invite"],
                           project=view["project"], current=role, already=bool(role),
                           wrong_user=wrong_user)


@app.route("/exp/<int:eid>")
@auth.login_required
def exp_page(eid):
    _set_active("exp")
    exp = db.get_experiment(eid)
    if not exp:
        return redirect(url_for("index"))
    perm = db.experiment_permissions(exp)
    project = db.get_project(exp.get("project_id") or 0)
    latest = db.latest_run(eid)
    boot = {
        "permissions": perm,
        "project": {"id": project["id"], "name": project["name"]} if project else None,
        "id": eid,
        "title": exp["title"],
        "innovation": exp["innovation"],
        "status": exp["status"],
        "plan": json.loads(exp["plan_json"]) if exp.get("plan_json") else None,
        "code": json.loads(exp["code_json"]) if exp.get("code_json") else None,
        "files": workspace.list_files(eid),
        "latest_run": latest,
        "diagnosis": json.loads(latest.get("diagnosis_json") or "{}") if latest else {},
        "review": json.loads(latest.get("review_json") or "{}") if latest else {},
        "stats": stats_mod.experiment_stats(eid),
        "summary": json.loads(latest["summary_json"]) if (latest and latest.get("summary_json")) else None,
        "runs": db.list_runs(eid),
        # F1：可绑定的数据版本 + 本次 run 绑定的版本（前端据此提示「与上次不同」）
        "datasets": db.list_project_datasets(exp.get("project_id") or 0),
        "run_datasets": json.loads(latest.get("dataset_json") or "[]") if latest else [],
        # F4：指标护栏配置
        "guard": db.list_guard_config(eid),
        "mode": exp.get("mode") or "autonomous",
        "checkpoint": exp.get("checkpoint") or "",
        "tags": exp.get("tags") or "",
        "archived": bool(exp.get("archived")),
        "criteria": json.loads(exp.get("criteria_json") or "{}"),
        "criteria_locked": bool(exp.get("criteria_locked")),
        "criteria_history": json.loads(exp.get("criteria_history_json") or "[]"),
        "audits": db.list_audits(eid, 100),
        "ai_outputs": db.list_ai_outputs(experiment_id=eid, uid=g._auth_user["id"], limit=80),
        "usage": db.usage_summary(eid),
        "server_now": db.now(),
    }
    observe_token = auth.make_observe_token(g._auth_user["id"], eid)
    return render_template("experiment/experiment.html", exp=exp, hosts=db.list_hosts(),
                           llm_ok=llm.is_configured(), boot=boot,
                           perm=perm, project=project,
                           observe_token=observe_token)


@app.get("/report/<int:eid>")
@auth.login_required
def report_page(eid):
    """论文式打印页：浏览器打印 / 另存为 PDF，含核验、审计与复现配置。"""
    _set_active("exp")
    own_exp_or_404(eid)
    data = report.build(eid)
    if data is None:
        abort(404)
    return render_template("experiment/report.html", r=data,
                           md=report.markdown(data),
                           process=report.process_summary(data.get("audits")))


def _redact_text(s):
    """脱敏模式：隐藏 IP、用户名路径、HuggingFace 缓存路径。"""
    if not s:
        return s
    s = re.sub(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", "[IP]", str(s))
    s = re.sub(r"/(?:Users|home)/[^/\s]+", "/[USER]", s)
    s = re.sub(r"/root/\.cache/[^\s]+", "[CACHE]", s)
    return s


@app.get("/observe/<token>")
def observe_page(token):
    """只读观察链接：兼容旧签名 token 与增强分享链接（密码/次数/脱敏）。"""
    share = None
    pwd_ok = True
    pwd_locked = False
    if token.startswith("s_"):
        share = db.get_share_link(token)
        if not share or share["revoked"]:
            abort(404)
        if share["expires_at"] and share["expires_at"] < time.time():
            abort(404)
        if share["max_views"] and share["views"] >= share["max_views"]:
            abort(410)
        pwd_state = _share_pwd_state(share, request.args.get("p", ""))
        pwd_ok, pwd_locked = pwd_state == "ok", pwd_state == "locked"
        uid, eid = share["user_id"], share["experiment_id"]
        pid = share.get("project_id") or 0
    else:
        parsed = auth.verify_observe_token(token)
        if not parsed:
            abort(404)
        uid, eid = parsed
        pid = 0

    if pid:
        project = db.get_project(pid)
        if not project:
            abort(404)
        if pwd_ok:
            db.incr_share_views(share["id"])
        experiments = db.list_experiments(project_id=pid, include_archived_projects=True)
        return render_template("experiment/project_observe.html", project=project,
                               experiments=experiments, share=share, pwd_ok=pwd_ok,
                               pwd_locked=pwd_locked,
                               token=token, redact=bool(share and share["redact"]))

    exp = db.get_experiment(eid, uid=uid)
    if not exp:
        abort(404)
    owner = db.get_user(uid)
    latest = db.latest_run(eid)
    runs = db.list_runs(eid, uid=uid)
    redact = bool(share and share["redact"])
    if redact:
        exp = dict(exp)
        exp["innovation"] = _redact_text(exp.get("innovation"))
        runs = [dict(r, log_tail=_redact_text(r.get("log_tail"))) for r in runs]
        latest = dict(latest, log_tail=_redact_text(latest.get("log_tail"))) if latest else None

    if share and pwd_ok:
        db.incr_share_views(share["id"])
        db.add_audit(eid, "share", "访问分享链接",
                     {"token": token, "redact": redact},
                     decision="已查看", uid=uid)
    return render_template("experiment/observe.html", exp=exp,
                           owner=owner["username"] if owner else "未知",
                           runs=runs, latest=latest,
                           summary=json.loads(latest["summary_json"]) if
                           (latest and latest.get("summary_json")) else None,
                           share=share, pwd_ok=pwd_ok, pwd_locked=pwd_locked, token=token,
                           comments=db.list_share_comments(eid, uid=uid) if share else [],
                           redact=redact)


def _fmt_num(value):
    try:
        n = float(value)
    except (TypeError, ValueError):
        return str(value)
    return str(int(n)) if n.is_integer() else f"{n:g}"


def _elapsed_text(started_at, now_ts=None):
    if not started_at:
        return "—"
    secs = max(0, int((now_ts or db.now()) - float(started_at)))
    if secs < 60:
        return f"{secs}秒"
    mins, secs = divmod(secs, 60)
    if mins < 60:
        return f"{mins}分{secs}秒"
    hours, mins = divmod(mins, 60)
    return f"{hours}小时{mins}分"


def _progress_payload(run):
    """从日志或指标里尽力解析进度；没有明确进度时回退到阶段说明。"""
    lines = [ln.strip() for ln in (run.get("log_tail") or "").splitlines() if ln.strip()]
    for line in reversed(lines):
        m = re.search(r"\[progress\]\s*step\s+(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)",
                      line, re.I)
        if not m:
            m = re.search(r"\bstep\s+(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)", line, re.I)
        if m:
            cur, total = float(m.group(1)), float(m.group(2))
            pct = max(0, min(100, round(cur / total * 100))) if total > 0 else None
            return {"percent": pct,
                    "text": f"step {_fmt_num(cur)}/{_fmt_num(total)}",
                    "source": "日志"}

        m = re.search(r"进度[:：]?\s*(\d+(?:\.\d+)?)\s*%", line)
        if m:
            pct = max(0, min(100, round(float(m.group(1)))))
            return {"percent": pct, "text": f"{pct}%", "source": "日志"}

    series = db.metrics_series(run["id"], limit=20)
    steps = [p["s"] for pts in series.values() for p in pts if p.get("s") is not None]
    if steps:
        return {"percent": None, "text": f"step {_fmt_num(max(steps))}", "source": "指标"}

    fallback = {"pending": "等待部署", "uploading": "上传代码",
                "setup": "配置环境"}.get(run.get("status"), "等待脚本输出 step 信息")
    return {"percent": None, "text": fallback, "source": "阶段"}


def _host_activity_by_host():
    """按服务器聚合当前用户的活跃 run，供服务器页展示脚本与进度。"""
    u = auth.current_user()
    if not u:
        return {}
    now_ts = db.now()
    by_host = {}
    for run in db.active_runs(uid=u["id"]):
        exp = db.get_experiment(run["experiment_id"])
        code = {}
        if exp and exp.get("code_json"):
            try:
                code = json.loads(exp["code_json"]) or {}
            except Exception:
                code = {}
        log_lines = [ln.strip() for ln in (run.get("log_tail") or "").splitlines() if ln.strip()]
        by_host.setdefault(run["host_id"], []).append({
            "run_id": run["id"],
            "exp_id": run["experiment_id"],
            "exp_title": (exp or {}).get("title") or f"实验 #{run['experiment_id']}",
            "script": code.get("entry") or "main.py",
            "status": run["status"],
            "pid": run.get("pid") or "",
            "elapsed": _elapsed_text(run.get("started_at"), now_ts),
            "progress": _progress_payload(run),
            "last_line": log_lines[-1][:160] if log_lines else "",
        })
    for items in by_host.values():
        items.sort(key=lambda x: x["run_id"], reverse=True)
    return by_host


@app.route("/hosts")
@auth.login_required
def hosts_page():
    _set_active("hosts")
    return render_template("servers/hosts.html", hosts=db.list_hosts(),
                           active_by_host=_host_activity_by_host())


@app.route("/terminal")
@auth.login_required
def terminal_index():
    _set_active("terminal")
    return render_template("servers/terminal_index.html", hosts=db.list_hosts(),
                           active_host=None)


@app.route("/terminal/<int:hid>")
@auth.login_required
def terminal_page(hid):
    _set_active("terminal")
    host = db.get_host(hid)
    if not host:
        return redirect(url_for("terminal_index"))
    # 只给前端展示用字段，别把密码/私钥路径带到页面上
    safe = {k: host.get(k) for k in ("id", "name", "host", "port", "username",
                                     "workdir", "python_bin", "gpu")}
    return render_template("servers/terminal.html", host=safe, hosts=db.list_hosts(),
                           read_only=False)


@app.route("/terminal/<int:hid>/observe")
@auth.login_required
def terminal_observe_page(hid):
    _set_active("terminal")
    host = db.get_host(hid)
    if not host:
        return redirect(url_for("terminal_index"))
    safe = {k: host.get(k) for k in ("id", "name", "host", "port", "username",
                                     "workdir", "python_bin", "gpu")}
    return render_template("servers/terminal.html", host=safe, hosts=db.list_hosts(),
                           read_only=True)


@app.route("/settings")
@auth.login_required
def settings_page():
    _set_active("settings")
    cfg = config.load_config()
    gh_configs = [{"id": r["id"], "repo_full_name": r["repo_full_name"],
                   "token_hint": r["token_hint"] or "",
                   "default_branch": r["default_branch"] or "main"}
                  for r in db.list_git_remotes()]
    uid = g._auth_user["id"]
    storage_cfg = cfg.get("storage") or {}
    mail_cfg = cfg.get("mail") or {}
    return render_template("account/settings.html", cfg=cfg,
                           api_key_masked=config.mask_secret(cfg["llm"]["api_key"]),
                           has_key=bool(cfg["llm"]["api_key"]),
                           storage_cfg=storage_cfg,
                           storage_password_masked=config.mask_secret(storage_cfg.get("password", "")),
                           mail_cfg=mail_cfg,
                           mail_password_masked=config.mask_secret(mail_cfg.get("password", "")),
                           is_admin=g._auth_user["role"] == "admin",
                           gh_configs=gh_configs,
                           notify_cfg=cfg.get("notify") or {},
                           notify_sub=db.get_notify_subscription(uid=uid),
                           ai_eval_runs=ai_eval.latest(uid=uid, limit=5),
                           ai_tool_audit_count=len(db.list_ai_tool_audit(uid=uid, limit=50)),
                           kaka_cfg=cfg.get("kaka") or {},
                           kaka_effective=kaka._llm_cfg(),
                           kaka_ready=kaka._llm_ready(),
                           users=db.list_users() if g._auth_user["role"] == "admin" else [])


@app.route("/admin")
@auth.login_required
def admin_page():
    """运营看板：全平台使用情况 + 代办账号密码（仅管理员）。"""
    u = auth.current_user()
    if not u or u["role"] != "admin":
        abort(403)
    _set_active("admin")
    return render_template("admin/dashboard.html", overview=_admin_overview_with_budget(14))


@app.route("/admin/audit")
@auth.login_required
def admin_audit_page():
    """E2：审计日志检索页 —— 按人 / 动作 / 时间 / 实验 / 关键词查（仅管理员）。"""
    u = auth.current_user()
    if not u or u["role"] != "admin":
        abort(403)
    _set_active("admin")
    facets = db.audit_facets()
    return render_template("admin/audit.html", actions=facets["actions"],
                           stages=facets["stages"], users=db.list_users())


@app.route("/profile")
@auth.login_required
def profile_page():
    _set_active("profile")
    u = auth.current_user()
    profile = db.get_profile(u["id"])
    tags = [t.strip() for t in re.split(r"[,，、;；]", profile.get("research_fields", ""))
            if t.strip()]
    links = {k: _safe_url(profile.get(k)) for k in ("scholar", "github", "website")}
    filled = sum(1 for k in _PROFILE_FIELDS if str(profile.get(k) or "").strip())
    # R4：skills 统一成数组再交给模板，避免历史字符串数据被 join 拆成单字
    profile["skills"] = social_skills.of(u["id"])
    return render_template("account/profile.html", profile=profile, tags=tags, links=links,
                           filled=filled, total=len(_PROFILE_FIELDS),
                           resource_scope=social_resources.scope_of(u["id"]))


# ---------------- 实验 API ----------------

@api_bp.post("/api/experiments")
def api_create_exp():
    d = request.get_json(force=True)
    title = (d.get("title") or "").strip() or "未命名实验"
    innovation = (d.get("innovation") or "").strip()
    try:
        pid = int(d.get("project_id") or 0)
    except (TypeError, ValueError):
        pid = 0
    tid = (d.get("template_id") or "").strip()
    # F21：模板参数（{{lr}} 之类）——渲染后落库，模板本身保持原样
    tpl_params = tpl_clean_params(d.get("template_params"))
    # 模板带出内容：项目自定义模板（id 形如 p12）与内置模板都支持方案 / 代码 / 判据
    tpl = None
    builtin = None
    if tid.startswith("p") and tid[1:].isdigit() and pid:
        tpl = db.get_project_template(int(tid[1:]), pid)
        if tpl and not innovation:
            innovation = render_text((tpl.get("innovation") or "").strip(), tpl_params)
    if not tpl:
        builtin = builtin_by_id(tid)
        if builtin and not innovation:
            innovation = render_text((builtin.get("innovation") or "").strip(), tpl_params)
    if len(innovation) < 10:
        return jsonify({"error": "创新点描述太短，至少写 10 个字"}), 400
    # 用户自己填的创新点也可以带占位符
    innovation = render_text(innovation, tpl_params)
    title = render_text(title, tpl_params)
    pid = pid or db.ensure_personal_project(g._auth_user["id"])
    if not db.role_allows(db.get_project_role(pid), "write"):
        return jsonify({"error": "当前项目角色无权创建实验"}), 403
    eid = db.create_experiment(title, innovation, template_id=tid, project_id=pid)
    if not eid:
        return jsonify({"error": "当前项目角色无权创建实验"}), 403
    src_plan, src_code, src_criteria = _template_payloads(tpl, builtin, tpl_params)
    if src_plan or src_code or src_criteria:
        fields = {"plan_json": src_plan, "code_json": src_code, "criteria_json": src_criteria}
        if src_code:
            fields["status"] = "coded"
        db.update_experiment(eid, **fields)
        try:
            code = json.loads(src_code or "{}")
            if isinstance(code, dict) and code.get("files"):
                workspace.write_files(eid, code)
        except Exception:
            pass
    db.add_audit(eid, "experiment", "创建实验", {"title": title, "template_id": d.get("template_id") or "",
                                                "project_id": pid},
                 decision="已创建")
    db.add_event(eid, None, "实验已创建", kind="stage")
    return jsonify({"id": eid})


def _safe_json(raw, default=None):
    """把库里存的 JSON 字符串解析成对象；坏数据退回默认值，不让模板列表整页挂掉。"""
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw or "")
    except Exception:
        return default if default is not None else {}


@api_bp.get("/api/templates")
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


def _ids_arg(v, limit=50):
    """把 ['1',2,"3"] / "1,2,3" / [1,2] 统一成去重后的 int 列表。"""
    if v is None:
        return []
    parts = v if isinstance(v, (list, tuple, set)) else re.split(r"[,，\s]+", str(v))
    out = []
    for p in parts:
        s = str(p).strip()
        if s.isdigit():
            n = int(s)
            if n > 0 and n not in out:
                out.append(n)
    return out[:limit]


def _expand_params(params):
    if isinstance(params, list):
        if not params:
            return [{}]
        if all(isinstance(x, dict) for x in params):
            return params
        return [{"value": x} for x in params]
    if isinstance(params, dict) and params:
        keys = list(params.keys())
        values = [v if isinstance(v, list) else [v] for v in params.values()]
        return [dict(zip(keys, combo)) for combo in itertools.product(*values)]
    return [{}]


@api_bp.post("/api/experiments/batch")
def api_batch_exp():
    d = request.get_json(force=True) or {}
    tid = (d.get("template_id") or "").strip()
    template = next((t for t in EXPERIMENT_TEMPLATES if t["id"] == tid), None)
    try:
        pid = int(d.get("project_id") or 0)
    except (TypeError, ValueError):
        pid = 0
    # F11：项目自定义模板（id 形如 p12）同样可带入方案 / 代码 / 判据
    tpl_row = None
    if not template and tid.startswith("p") and tid[1:].isdigit() and pid:
        tpl_row = db.get_project_template(int(tid[1:]), pid)
    base = (d.get("innovation") or "").strip() or (
        template["innovation"] if template else ((tpl_row or {}).get("innovation") or ""))
    if len(base) < 10:
        return jsonify({"error": "创新点描述太短，至少写 10 个字"}), 400
    combos = _expand_params(d.get("params"))[:50]
    if not combos:
        return jsonify({"error": "没有可创建的参数组合"}), 400
    pid = pid or db.ensure_personal_project(g._auth_user["id"])
    if not db.role_allows(db.get_project_role(pid), "write"):
        return jsonify({"error": "当前项目角色无权创建实验"}), 403
    prefix = (d.get("title_prefix")
              or (template["name"] if template else ((tpl_row or {}).get("name") or "批量实验"))).strip()
    # F21：模板占位符先由「填参数」小表单给默认值；参数矩阵里同名的键按组覆盖
    tpl_params = tpl_clean_params(d.get("template_params"))
    ids = []
    for idx, params in enumerate(combos, 1):
        merged = dict(tpl_params)
        merged.update({str(k): v for k, v in (params or {}).items()})
        text = render_text(base, merged) + "\n本次参数：" + json.dumps(
            params, ensure_ascii=False, sort_keys=True)
        eid = db.create_experiment(
            render_text(f"{prefix} #{idx}", merged), text, template_id=tid, project_id=pid)
        src_plan, src_code, src_criteria = _template_payloads(tpl_row, template, merged)
        try:
            tpl_plan = json.loads(src_plan) if src_plan else {}
        except Exception:
            tpl_plan = {}
        plan = dict(tpl_plan) if isinstance(tpl_plan, dict) else {}
        plan.update({"parameter_grid": params, "batch_index": idx, "batch_size": len(combos)})
        fields = {"plan_json": json.dumps(plan, ensure_ascii=False)}
        if src_code:
            fields["code_json"] = src_code
            fields["status"] = "coded"
        if src_criteria:
            fields["criteria_json"] = src_criteria
        db.update_experiment(eid, **fields)
        if src_code:
            try:
                code = json.loads(src_code or "{}")
                if isinstance(code, dict) and code.get("files"):
                    workspace.write_files(eid, code)
            except Exception:
                pass
        db.add_audit(eid, "experiment", "批量创建",
                     {"batch_index": idx, "params": params, "template_id": tid},
                     decision="已创建")
        db.add_event(eid, None, f"批量实验 #{idx} 已创建", kind="stage")
        ids.append(eid)
    return jsonify({"ok": True, "ids": ids, "count": len(ids)})


@api_bp.get("/api/batch/compare")
def api_batch_compare():
    """批量实验结果对比表：参数组合 + 各自最新指标，直观看哪组最优。"""
    raw = request.args.get("ids", "")
    ids = []
    for part in str(raw).split(","):
        part = part.strip()
        if part.isdigit():
            ids.append(int(part))
    ids = ids[:50]
    if not ids:
        return jsonify({"error": "请提供要对比的实验 id"}), 400
    rows = []
    for eid in ids:
        exp = own_exp_or_404(eid, "read")
        plan = json.loads(exp.get("plan_json") or "{}")
        latest = db.latest_run(eid)
        summary = None
        if latest and latest.get("summary_json"):
            try:
                summary = json.loads(latest["summary_json"])
            except Exception:
                pass
        stats = (summary or {}).get("metrics_stats") or []
        metrics = {m.get("name"): {"last": m.get("last"), "best": m.get("best"),
                                   "step": m.get("last_step")} for m in stats}
        # 多 run 统计汇总（mean±std / n），让对比不再只看单次值
        try:
            from core import stats as stats_mod
            multi = stats_mod.experiment_stats(eid).get("metrics", {})
            for name, s in multi.items():
                metrics.setdefault(name, {})
                metrics[name].update({"mean": s.get("mean"), "std": s.get("std"),
                                      "n": s.get("n"), "ci95": s.get("ci95")})
        except Exception:
            pass
        rows.append({
            "id": eid, "title": exp["title"], "status": exp["status"],
            "project_id": exp.get("project_id") or 0,
            "template_id": exp.get("template_id") or "",
            "params": plan.get("parameter_grid") or {},
            "run_id": (latest or {}).get("id"), "run_status": (latest or {}).get("status"),
            "git_sha": (latest or {}).get("git_sha") or "", "metrics": metrics,
        })
    names = []
    for row in rows:
        for name in row["metrics"]:
            if name not in names:
                names.append(name)
    return jsonify({"rows": rows, "metric_names": names})


@api_bp.get("/api/experiments/<int:eid>/stats")
def api_exp_stats(eid):
    own_exp_or_404(eid, "read")
    aggregate = request.args.get("aggregate", "last")
    from core import stats as stats_mod
    return jsonify(stats_mod.experiment_stats(eid, aggregate=aggregate))


@api_bp.get("/api/experiments/<int:eid>/power")
def api_exp_power(eid):
    """F17：统计功效与最小 run 数建议。

    不传参数时用该实验已完成的 run 自动估：以主指标的 std 与「观测到的组间差」
    （首末两半 run 的均值差）当输入。也可显式传 sd / effect 覆盖。
    """
    own_exp_or_404(eid, "read")
    from core import stats as stats_mod
    runs = [r for r in db.list_runs(eid) if r.get("status") == "finished"]
    metric = str(request.args.get("metric") or "").strip()
    n = len(runs)
    # 优先用显式参数；否则从 run 里估 sd 与效应量
    sd = request.args.get("sd")
    effect = request.args.get("effect")
    if metric and (sd is None or effect is None):
        vals = stats_mod.metric_values(metric, runs, aggregate="last")
        if vals:
            n = len(vals)
            if sd is None:
                sd = stats_mod._std(vals)
            if effect is None and len(vals) >= 4:
                half = len(vals) // 2
                effect = abs(stats_mod._mean(vals[:half]) - stats_mod._mean(vals[half:]))
    try:
        sd_v = float(sd) if sd is not None else 0.0
        eff_v = float(effect) if effect is not None else None
    except (TypeError, ValueError):
        return jsonify({"error": "sd / effect 需为数字"}), 400
    if sd_v <= 0:
        return jsonify({"n": n, "metric": metric, "hint": "还没有足够的 run 方差，先多跑几次再评估功效"} )
    alpha = float(request.args.get("alpha") or 0.05)
    power = float(request.args.get("power") or 0.8)
    out = stats_mod.power_report(n, sd_v, eff_v, alpha=alpha, power=power)
    out["metric"] = metric
    return jsonify(out)


@api_bp.get("/api/conclusions")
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


@api_bp.get("/api/knowledge/failures")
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


@api_bp.get("/api/experiments/<int:eid>/cost")
def api_exp_cost(eid):
    """F14：单个实验的 GPU 花费（报告里也写这一份）。"""
    own_exp_or_404(eid, "read")
    return jsonify(db.experiment_gpu_cost(eid))


@api_bp.get("/api/projects/<int:pid>/cost")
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


@api_bp.post("/api/stats/compare")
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


@api_bp.post("/api/batch/retry-failed")
def api_batch_retry_failed():
    """断点续跑：只重跑批量中失败/失联/被停止且已有代码的实验。"""
    d = request.get_json(force=True) or {}
    ids = d.get("ids") or []
    if not isinstance(ids, list):
        return jsonify({"error": "ids 必须是数组"}), 400
    ids = [int(x) for x in ids if str(x).strip().isdigit()][:50]
    try:
        host_id = int(d["host_id"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "请选择运行服务器 host_id"}), 400
    if not own_host_or_404_safe(host_id):
        return jsonify({"error": "主机不存在"}), 400

    started, skipped = [], []
    for eid in ids:
        exp = own_exp_or_404(eid, "run")
        latest = db.latest_run(eid)
        if not latest or latest["status"] not in ("failed", "lost", "stopped"):
            skipped.append({"id": eid, "reason": "无需重试"})
            continue
        if not exp.get("code_json"):
            skipped.append({"id": eid, "reason": "尚无代码，请先生成"})
            continue
        code = json.loads(exp["code_json"])
        for f in code.get("files", []):
            try:
                f["content"] = workspace.read_file(eid, f["path"])
            except Exception:
                pass
        seed = int(os.environ.get("REKIT_SEED") or random.SystemRandom().randint(1, 2147483647))
        run_id = db.create_run(eid, host_id, remote_dir="", local_dir=workspace.exp_dir(eid))
        db.update_run(run_id, env_json=json.dumps({"seed": seed}))
        try:
            sha = gitlineage.commit_snapshot(eid, code, run_id,
                                             message=f"retry from run #{latest['id']}")
        except Exception as e:
            db.update_run(run_id, status="failed", finished_at=db.now())
            skipped.append({"id": eid, "reason": crypto.redact(f"快照失败：{e}")})
            continue
        db.update_run(run_id, git_sha=sha)
        db.add_audit(eid, "run", "断点续跑",
                     {"from_run": latest["id"], "run_id": run_id, "sha": sha,
                      "host_id": host_id, "seed": seed}, decision="重试失败项", run_id=run_id)
        db.add_event(eid, run_id, f"从失败 run #{latest['id']} 续跑，快照 {sha[:8]}", kind="stage")
        db.update_experiment(eid, status="running")
        bus.status(eid, "running", run_id)
        bg(eid, "run", lambda _e, _r=run_id, _h=host_id, _c=code, _s=seed:
           _job_run(_e, _r, _h, _c, _s))
        started.append({"id": eid, "run_id": run_id, "sha": sha})
    return jsonify({"ok": True, "started": started, "skipped": skipped})


@api_bp.get("/api/experiments")
def api_list_exp():
    q = request.args.get("q", "").strip()
    tags = [t.strip() for t in request.args.get("tags", "").split(",") if t.strip()]
    status = request.args.get("status", "").strip()
    arch = request.args.get("archived", "")
    archived = None if arch == "" else (arch.lower() in ("1", "true", "yes"))
    project_id = request.args.get("project_id", type=int)
    inc_arch_project = request.args.get("include_archived_projects", "") in ("1", "true", "yes")
    # T2：默认 50 条，最多 200；?all=1 保留旧的「全量」行为给内部调用
    if request.args.get("all") in ("1", "true", "yes"):
        limit = None
    else:
        limit = min(max(request.args.get("limit", 50, type=int), 1), 200)
    offset = max(request.args.get("offset", 0, type=int), 0)
    rows = db.list_experiments(search=q, tags=tags, status=status, archived=archived,
                               project_id=project_id,
                               include_archived_projects=inc_arch_project,
                               limit=limit, offset=offset)
    # T34：分页加载时前端要直接拼卡片，这里把徽标文案/样式一并给出，避免前端再维护一份状态表
    for r in rows:
        cls, label = _STATUS_MAP.get(r.get("status"), ("idle", r.get("status") or "未知"))
        r["status_cls"], r["status_label"] = cls, label
    return jsonify(rows)


# ---------------- 项目 / 工作区与角色 ----------------
@api_bp.get("/api/projects")
def api_list_projects():
    include = request.args.get("archived", "") in ("1", "true", "yes")
    return jsonify(db.list_projects(include_archived=include))


@api_bp.post("/api/projects")
def api_create_project():
    d = request.get_json(force=True) or {}
    name = str(d.get("name") or "").strip()
    if not name or len(name) > 80:
        return jsonify({"error": "项目名称需为 1～80 字"}), 400
    pid = db.create_project(name, str(d.get("description") or "")[:300])
    return jsonify({"ok": True, "id": pid})


# ---------------- F24 实验日历：计划接口 ----------------
@api_bp.get("/api/plans")
def api_list_plans():
    start, end, month = _month_range(request.args.get("month"))
    pid = request.args.get("project_id", type=int) or 0
    eid = request.args.get("experiment_id", type=int) or 0
    return jsonify({"month": month, "start": start, "end": end,
                    "items": db.list_exp_plans(start, end, project_id=pid,
                                               experiment_id=eid),
                    "stats": db.exp_plan_stats(start, end)})


@api_bp.post("/api/plans")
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


@api_bp.post("/api/plans/<int:plan_id>")
def api_update_plan(plan_id):
    if not db.get_exp_plan(plan_id):
        return jsonify({"error": "计划不存在"}), 404
    d = request.get_json(force=True) or {}
    if not db.update_exp_plan(plan_id, d):
        return jsonify({"error": "没有可更新的内容（检查日期/标题/状态）"}), 400
    return jsonify({"ok": True, "item": db.get_exp_plan(plan_id)})


@api_bp.post("/api/plans/<int:plan_id>/delete")
def api_delete_plan(plan_id):
    if not db.delete_exp_plan(plan_id):
        return jsonify({"error": "计划不存在或已删除"}), 404
    return jsonify({"ok": True})


@api_bp.get("/api/projects/<int:pid>")
def api_get_project(pid):
    project = own_project_or_404(pid)
    return jsonify({
        "project": project,
        "members": db.list_project_members(pid),
        "experiments": db.list_experiments(project_id=pid, include_archived_projects=True),
        "shares": [_share_public(s) for s in db.list_project_share_links(pid)],
    })


@api_bp.post("/api/projects/<int:pid>/members")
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


@api_bp.get("/api/projects/<int:pid>/members/<int:target_uid>/impacts")
def api_member_impacts(pid, target_uid):
    own_project_or_404(pid, "manage")
    return jsonify(_member_impacts(pid, target_uid))


@api_bp.delete("/api/projects/<int:pid>/members/<int:target_uid>")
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


@api_bp.post("/api/projects/<int:pid>/archive")
def api_archive_project(pid):
    own_project_or_404(pid, "manage")
    d = request.get_json(force=True) or {}
    archived = bool(d.get("archived"))
    if not db.archive_project(pid, archived):
        return jsonify({"error": "无法归档项目"}), 400
    return jsonify({"ok": True, "archived": archived})


@api_bp.put("/api/projects/<int:pid>")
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


@api_bp.delete("/api/projects/<int:pid>")
def api_delete_project(pid):
    own_project_or_404(pid, "manage")
    project = db.get_project(pid)
    if project and project.get("kind") == "personal":
        return jsonify({"error": "个人工作区不能删除"}), 400
    if not db.delete_project(pid):
        return jsonify({"error": "无法删除项目"}), 400
    return jsonify({"ok": True})


@api_bp.post("/api/experiments/<int:eid>/project")
def api_move_experiment(eid):
    own_exp_or_404(eid, "delete")
    d = request.get_json(force=True) or {}
    pid = int(d.get("project_id") or 0)
    if not pid:
        pid = db.ensure_personal_project(g._auth_user["id"])
    own_project_or_404(pid, "write")
    if not db.set_experiment_project(eid, pid):
        return jsonify({"error": "无法移动实验到该项目"}), 400
    return jsonify({"ok": True, "project_id": pid})


@api_bp.post("/api/experiments/<int:eid>/tags")
def api_set_exp_tags(eid):
    own_exp_or_404(eid, "write")
    d = request.get_json(force=True) or {}
    raw = d.get("tags", "")
    if isinstance(raw, list):
        tags = [str(t).strip() for t in raw if str(t).strip()][:20]
    else:
        tags = [t.strip() for t in str(raw).split(",") if t.strip()][:20]
    db.update_experiment(eid, tags=",".join(tags))
    db.add_audit(eid, "experiment", "更新标签", {"tags": tags})
    return jsonify({"ok": True, "tags": tags})


@api_bp.post("/api/experiments/<int:eid>/archive")
def api_archive_exp(eid):
    own_exp_or_404(eid, "write")
    d = request.get_json(force=True) or {}
    archived = 1 if d.get("archived") else 0
    db.update_experiment(eid, archived=archived)
    db.add_audit(eid, "experiment", "归档实验" if archived else "取消归档", {})
    return jsonify({"ok": True, "archived": bool(archived)})


@api_bp.get("/api/timeline")
def api_timeline():
    """T21：全局最近动态（只读，跨项目的本人可见事件）。

    归属说明：首页「最近动态」卡片走服务端渲染（`db.global_timeline`），
    这个 JSON 接口保留给 CLI / 外部看板 / 脚本拉取，不承载页面交互，改动需保持只读。
    """
    limit = min(max(request.args.get("limit", 80, type=int), 1), 500)
    return jsonify(db.global_timeline(limit=limit))


def _copilot_gate(exp, expected):
    if exp.get("mode") != "copilot":
        return None
    checkpoint = exp.get("checkpoint") or ""
    if checkpoint and checkpoint != expected:
        return f"副驾驶模式：请先在「{checkpoint}」检查点确认后再继续"
    return None


@api_bp.post("/api/experiments/<int:eid>/mode")
def api_set_mode(eid):
    exp = own_exp_or_404(eid, "write")
    d = request.get_json(force=True) or {}
    mode = d.get("mode")
    if mode not in ("autonomous", "copilot"):
        return jsonify({"error": "mode 只能是 autonomous 或 copilot"}), 400
    if mode == "copilot":
        checkpoint = exp.get("checkpoint") or (
            "run" if exp.get("code_json") else "code" if exp.get("plan_json") else "plan")
    else:
        checkpoint = ""
    db.update_experiment(eid, mode=mode, checkpoint=checkpoint)
    db.add_audit(eid, "experiment", "切换协作模式",
                 {"from": exp.get("mode"), "to": mode, "checkpoint": checkpoint},
                 decision="已切换")
    return jsonify({"ok": True, "mode": mode, "checkpoint": checkpoint})


@api_bp.post("/api/experiments/<int:eid>/criteria")
def api_save_criteria(eid):
    exp = own_exp_or_404(eid, "write")
    d = request.get_json(force=True) or {}
    criteria = d.get("criteria")
    if isinstance(criteria, str):
        try:
            criteria = json.loads(criteria or "{}")
        except Exception:
            return jsonify({"error": "判据 JSON 格式错误"}), 400
    if not isinstance(criteria, dict):
        return jsonify({"error": "判据必须是对象"}), 400
    reason = str(d.get("reason") or "").strip()
    old = json.loads(exp.get("criteria_json") or "{}")
    history = json.loads(exp.get("criteria_history_json") or "[]")
    changed = json.dumps(old, ensure_ascii=False, sort_keys=True) != \
        json.dumps(criteria, ensure_ascii=False, sort_keys=True)
    if exp.get("criteria_locked") and changed and not reason:
        return jsonify({"error": "判据已锁定，修改时必须说明原因"}), 400
    if changed and exp.get("criteria_locked"):
        history.append({"criteria": old, "locked_at": exp.get("criteria_locked_at"),
                        "reason": reason, "changed_at": db.now()})
    fields = {"criteria_json": json.dumps(criteria, ensure_ascii=False),
              "criteria_history_json": json.dumps(history, ensure_ascii=False)}
    if d.get("lock"):
        fields["criteria_locked"] = 1
        fields["criteria_locked_at"] = exp.get("criteria_locked_at") or db.now()
    db.update_experiment(eid, **fields)
    db.add_audit(eid, "criteria", "保存判据" if not changed else "修改已锁定判据",
                 {"before": old, "after": criteria, "reason": reason,
                  "locked": bool(d.get("lock") or exp.get("criteria_locked"))},
                 decision="已锁定" if d.get("lock") else "已保存")
    return jsonify({"ok": True, "criteria": criteria,
                    "locked": bool(fields.get("criteria_locked", exp.get("criteria_locked")))})


@api_bp.post("/api/experiments/<int:eid>/innovation")
def api_save_innovation(eid):
    """换一份文稿：把新抽取的创新点写回实验并记录审计。"""
    own_exp_or_404(eid, "write")
    d = request.get_json(force=True) or {}
    text = str(d.get("innovation") or "").strip()
    if len(text) < 10:
        return jsonify({"error": "创新点描述太短，至少写 10 个字"}), 400
    exp = db.get_experiment(eid)
    db.update_experiment(eid, innovation=text, title=str(d.get("title") or exp["title"]).strip())
    db.add_audit(eid, "experiment", "更换创新点文稿",
                 {"before": exp.get("innovation", "")[:240], "after": text[:240]},
                 decision="已更新")
    db.add_event(eid, None, "已更换创新点文稿，可重新生成方案", kind="stage")
    return jsonify({"ok": True, "innovation": text})


@api_bp.post("/api/experiments/<int:eid>/review")
def api_run_review(eid):
    own_exp_or_404(eid, "write")
    from core import review
    latest = db.latest_run(eid)
    if not latest:
        return jsonify({"error": "还没有实验结果可审阅"}), 400
    summary = json.loads(latest.get("summary_json") or "{}")
    if not summary:
        return jsonify({"error": "请先生成实验结论"}), 400
    result = review.review_summary(eid, latest["id"], summary)
    if result.get("error"):
        return jsonify(result), 200
    return jsonify({"ok": True, "review": result})


@api_bp.get("/api/runs/<int:rid>/diagnosis")
def api_run_diagnosis(rid):
    run = db.q1("SELECT * FROM runs WHERE id=?", (rid,))
    if not run:
        abort(404)
    own_exp_or_404(run["experiment_id"], "read")
    cached = run.get("diagnosis_json")
    if cached:
        return jsonify(json.loads(cached))
    from core import diagnose
    dg = diagnose.diagnose_run(rid)
    return jsonify(dg or {})


@api_bp.post("/api/runs/<int:rid>/diagnosis")
def api_run_rediagnose(rid):
    run = db.q1("SELECT * FROM runs WHERE id=?", (rid,))
    if not run:
        abort(404)
    own_exp_or_404(run["experiment_id"], "write")
    from core import diagnose
    dg = diagnose.diagnose_run(rid) or {}
    db.update_run(rid, diagnosis_json=json.dumps(dg, ensure_ascii=False))
    return jsonify({"ok": True, "diagnosis": dg})


@api_bp.get("/api/experiments/<int:eid>/audits")
def api_audits(eid):
    own_exp_or_404(eid, "read")
    return jsonify(db.list_audits(eid, 200))


@api_bp.post("/api/audit")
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


@api_bp.get("/api/experiments/<int:eid>/usage")
def api_exp_usage(eid):
    own_exp_or_404(eid, "read")
    return jsonify(db.usage_summary(eid))


@api_bp.get("/api/usage")
def api_usage():
    return jsonify(db.usage_summary())


@api_bp.get("/api/experiments/<int:eid>")
def api_get_exp(eid):
    exp = own_exp_or_404(eid, "read")
    out = dict(exp)
    out["plan"] = json.loads(exp.get("plan_json") or "null")
    out["code"] = json.loads(exp.get("code_json") or "null")
    out["runs"] = db.list_runs(eid)
    latest = db.latest_run(eid)
    out["latest_run"] = latest
    out["summary"] = json.loads(latest["summary_json"]) if (latest and latest.get("summary_json")) else None
    out["files"] = workspace.list_files(eid)
    out["criteria"] = json.loads(exp.get("criteria_json") or "{}")
    out["criteria_history"] = json.loads(exp.get("criteria_history_json") or "[]")
    out["audits"] = db.list_audits(eid, 100)
    out["ai_outputs"] = db.list_ai_outputs(experiment_id=eid, uid=g._auth_user["id"], limit=80)
    out["usage"] = db.usage_summary(eid)
    # 最近事件，供命令行判断任务是否失败
    evs = db.events_after(eid, 0, 500)[-25:]
    out["events"] = [{"kind": e["kind"], "level": e["level"],
                      "message": e["message"], "ts": e["ts"]} for e in evs]
    return jsonify(out)


@api_bp.delete("/api/experiments/<int:eid>")
def api_del_exp(eid):
    own_exp_or_404(eid, "delete")
    workspace.cleanup(eid)
    db.delete_experiment(eid)
    return jsonify({"ok": True})


@api_bp.get("/api/experiments/<int:eid>/baseline")
def api_baseline_list(eid):
    """看这个实验已经带了哪些 baseline 代码文件。"""
    own_exp_or_404(eid, "read")
    files = baseline_files.list_baseline(eid)
    return jsonify({"files": files, "count": len(files),
                    "bytes": sum(f["size"] for f in files)})


@api_bp.post("/api/experiments/<int:eid>/baseline")
def api_baseline_upload(eid):
    """上传 baseline 代码（多文件 / 整个文件夹 / zip），生成方案时以它为改造起点。"""
    own_exp_or_404(eid, "write")
    # 文件夹上传时字段名是 file:<相对路径>，普通多选是 files / file
    items = baseline_files.collect_uploads(request.files)
    if not items:
        return jsonify({"error": "没有收到代码文件"}), 400
    try:
        res = baseline_files.save_upload(eid, items)
    except ValueError as e:
        return jsonify({"error": crypto.redact(str(e))}), 400
    db.add_audit(eid, "experiment", "上传 baseline 代码",
                 {"count": res["count"], "files": res["files"][:50]}, decision="已上传")
    db.add_event(eid, None, f"已上传 baseline 代码 {res['count']} 个文件", kind="stage")
    return jsonify(res)


@api_bp.delete("/api/experiments/<int:eid>/baseline")
def api_baseline_clear(eid):
    own_exp_or_404(eid, "write")
    baseline_files.clear(eid)
    db.add_audit(eid, "experiment", "清空 baseline 代码", {}, decision="已清空")
    return jsonify({"ok": True})


@api_bp.post("/api/experiments/<int:eid>/plan")
def api_plan(eid):
    own_exp_or_404(eid, "write")
    d = request.get_json(force=True) if request.data else {}
    bg(eid, "plan", _job_plan, d.get("feedback"))
    return jsonify({"ok": True, "job": "plan"})


@api_bp.post("/api/experiments/<int:eid>/code")
def api_code(eid):
    exp = own_exp_or_404(eid, "write")
    blocked = _copilot_gate(exp, "code")
    if blocked:
        return jsonify({"error": blocked}), 409
    d = request.get_json(force=True) if request.data else {}
    host_id = d.get("host_id")
    if not host_id:
        last = db.latest_run(eid)
        host_id = last["host_id"] if last else None
    if exp.get("mode") == "copilot" and exp.get("checkpoint") == "code":
        db.update_experiment(eid, checkpoint="")
    bg(eid, "code", _job_code, d.get("feedback"), host_id)
    return jsonify({"ok": True, "job": "code"})


@api_bp.post("/api/experiments/<int:eid>/run")
def api_run(eid):
    exp = own_exp_or_404(eid, "run")
    blocked = _copilot_gate(exp, "run")
    if blocked:
        return jsonify({"error": blocked}), 409
    d = request.get_json(force=True)
    host_id = int(d["host_id"])
    if not exp.get("code_json"):
        return jsonify({"error": "还没有代码，先执行「生成代码」"}), 400
    if exp.get("mode") == "copilot" and exp.get("checkpoint") == "run":
        db.update_experiment(eid, checkpoint="")
    if not own_host_or_404_safe(host_id):
        return jsonify({"error": "主机不存在"}), 400
    code = json.loads(exp["code_json"])
    # 把本地可能被手动改过的文件同步进 code 结构
    for f in code.get("files", []):
        try:
            f["content"] = workspace.read_file(eid, f["path"])
        except Exception:
            pass
    # F1：本次使用的数据版本（不传则不绑定）
    ds_ids = _ids_arg(d.get("dataset_ids"))
    # F22：全局并发闸门。带 queue=true 的请求超限时进队列；手动点运行直接提示，
    # 避免用户以为已经跑起来了。
    active, limit = db.active_run_count(), _max_active_runs()
    if active >= limit:
        if not d.get("queue"):
            return jsonify({"error": f"当前已有 {active} 个运行在跑（上限 {limit}），"
                                     f"稍后再试，或勾选「排队运行」"}), 409
        qid = db.enqueue_run(eid, host_id, ds_ids, g._auth_user["id"])
        return jsonify({"ok": True, "queued": True, "queue_id": qid,
                        "position": db.queue_position(qid), "max_active": limit})
    prev = db.latest_run(eid)
    try:
        prev_ds = json.loads((prev or {}).get("dataset_json") or "[]")
    except Exception:
        prev_ds = []
    # T1：run 行 / 环境 / 代码快照 / 审计 / 事件 / 实验状态 一次事务写入。
    # 任一步失败整体回滚，不留「没有 git_sha 的 pending run」。
    run_id, seed, sha = None, None, ""
    snapshot = []
    try:
        with db.transaction():
            run_id = db.create_run(eid, host_id,
                                   remote_dir="", local_dir=workspace.exp_dir(eid))
            seed = int(os.environ.get("REKIT_SEED")
                       or random.SystemRandom().randint(1, 2147483647))
            db.update_run(run_id, env_json=json.dumps({"seed": seed}))
            sha = gitlineage.commit_snapshot(eid, code, run_id,
                                             message=exp["title"])
            db.update_run(run_id, git_sha=sha)
            if ds_ids:
                snapshot = db.dataset_snapshot(exp.get("project_id") or 0, ds_ids)
                db.update_run(run_id, dataset_json=json.dumps(snapshot, ensure_ascii=False))
            db.add_audit(eid, "run", "锁定代码快照",
                         {"run_id": run_id, "sha": sha, "host_id": host_id,
                          "files": [f.get("path") for f in code.get("files", [])]},
                         decision="开始运行", run_id=run_id)
            db.add_event(eid, run_id, f"代码快照已锁定：{sha[:8]}", kind="stage")
            db.update_experiment(eid, status="running")
    except Exception as e:
        msg = crypto.redact(f"启动运行失败：{e}")
        try:
            db.add_event(eid, None, msg, kind="error", level="error")
        except Exception:
            pass
        return jsonify({"error": msg}), 500
    bus.status(eid, "running", run_id)
    bg(eid, "run", lambda _eid, _rid=run_id, _hid=host_id, _code=code, _seed=seed:
       _job_run(_eid, _rid, _hid, _code, _seed))
    # F1：数据版本与上次不同就明确告诉前端（避免「换了数据却在对比旧结果」）
    changed = bool(prev_ds) and bool(snapshot) and prev_ds != snapshot
    return jsonify({"ok": True, "run_id": run_id, "git_sha": sha, "seed": seed,
                    "datasets": snapshot, "dataset_changed": changed,
                    "prev_datasets": prev_ds if changed else []})


@api_bp.get("/api/run-queue")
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


@api_bp.post("/api/run-queue/<int:qid>/cancel")
def api_run_queue_cancel(qid):
    if not db.cancel_queued_run(qid, g._auth_user["id"]):
        return jsonify({"error": "只能取消自己排队中的任务"}), 400
    return jsonify({"ok": True})


@api_bp.get("/api/experiments/<int:eid>/files")
def api_files(eid):
    own_exp_or_404(eid, "read")
    return jsonify(workspace.list_files(eid))


@api_bp.get("/api/experiments/<int:eid>/file")
def api_read_file(eid):
    own_exp_or_404(eid, "read")
    p = request.args.get("path", "")
    return jsonify({"path": p, "content": workspace.read_file(eid, p)})


@api_bp.post("/api/experiments/<int:eid>/file")
def api_save_file(eid):
    own_exp_or_404(eid, "write")
    d = request.get_json(force=True)
    path = d["path"]
    before = workspace.read_file(eid, path)
    after = str(d.get("content") or "")
    workspace.save_file(eid, path, after)
    db.add_audit(eid, "code", "修改代码文件",
                 {"path": path, "before": before[:300], "after": after[:300],
                  "bytes_before": len(before), "bytes_after": len(after)},
                 decision="已保存")
    return jsonify({"ok": True})


# ---------------- 运行 / 指标 / 总结 ----------------

@api_bp.get("/api/experiments/<int:eid>/metrics")
def api_metrics(eid):
    own_exp_or_404(eid, "read")
    run_id = request.args.get("run_id", type=int)
    if not run_id:
        r = db.latest_run(eid)
        run_id = r["id"] if r else None
    if not run_id:
        return jsonify({"run_id": None, "series": {}})
    # 防越权：指定的 run 必须属于本实验（也就属于当前用户）
    if not any(x["id"] == run_id for x in db.list_runs(eid)):
        abort(404)
    return jsonify({"run_id": run_id, "series": db.metrics_series(run_id)})


@api_bp.get("/api/experiments/<int:eid>/runs")
def api_runs(eid):
    own_exp_or_404(eid, "read")
    return jsonify(db.list_runs(eid))


@api_bp.get("/api/runs/<int:rid>/diff")
def api_run_diff(rid):
    """查看某次运行对应的代码快照相对上一次运行的 diff。"""
    run = own_run_or_404(rid)
    if not run.get("git_sha"):
        return jsonify({"error": "这次运行没有锁定 git 代码快照"}), 400
    base_sha = ""
    base_run_id = request.args.get("base_run_id", type=int)
    if base_run_id:
        base_run = own_run_or_404(base_run_id)
        if base_run["experiment_id"] != run["experiment_id"]:
            return jsonify({"error": "对比的运行不属于同一实验"}), 400
        base_sha = base_run.get("git_sha") or ""
    else:
        for item in db.list_runs(run["experiment_id"]):
            if item["id"] < rid and item.get("git_sha"):
                base_sha = item["git_sha"]
                break
    try:
        patch = gitlineage.diff(run["experiment_id"], base_sha, run["git_sha"])
    except Exception as e:
        return jsonify({"error": crypto.redact(str(e))}), 500
    return jsonify({"base": base_sha, "target": run["git_sha"],
                    "patch": patch or "无代码变更"})


@api_bp.post("/api/runs/<int:rid>/restore")
def api_run_restore(rid):
    """把某次运行的代码快照恢复到当前实验工作区。"""
    run = own_run_or_404(rid, "write")
    if not run.get("git_sha"):
        return jsonify({"error": "这次运行没有锁定 git 代码快照"}), 400
    eid = run["experiment_id"]
    try:
        code = gitlineage.code_at(eid, run["git_sha"])
        gitlineage.restore(eid, run["git_sha"])
        workspace.write_files(eid, code)
        new_sha = gitlineage.commit_snapshot(eid, code, None,
                                             message=f"restore from run #{rid}")
        with db.transaction():
            db.update_experiment(eid, code_json=json.dumps(code, ensure_ascii=False),
                                 status="coded", updated_at=db.now())
            db.add_event(eid, rid, f"已从 run #{rid} 恢复代码快照", kind="stage")
    except Exception as e:
        return jsonify({"error": crypto.redact(str(e))}), 500
    return jsonify({"ok": True, "sha": new_sha, "files": len(code.get("files", []))})


@api_bp.post("/api/runs/<int:rid>/fork")
def api_run_fork(rid):
    """从某次运行的代码快照派生一个新实验，保留 git 谱系。"""
    run = own_run_or_404(rid)
    if not run.get("git_sha"):
        return jsonify({"error": "这次运行没有锁定 git 代码快照"}), 400
    eid = run["experiment_id"]
    exp = db.get_experiment(eid)
    d = request.get_json(silent=True) or {}
    title = str(d.get("title") or "").strip() or f"{exp['title']} · fork"
    new_eid = None
    try:
        # T1：新实验行、代码快照、谱系字段、事件一次事务写入
        with db.transaction():
            new_eid = db.create_experiment(title, exp["innovation"])
            gitlineage.clone_for_fork(eid, new_eid, run["git_sha"], rid)
            code = gitlineage.code_at(new_eid, run["git_sha"])
            db.update_experiment(
                new_eid, plan_json=exp.get("plan_json") or "",
                code_json=json.dumps(code, ensure_ascii=False), status="coded",
                forked_from_experiment_id=eid, forked_from_run_id=rid,
                updated_at=db.now())
            db.add_event(new_eid, None, f"从实验 #{eid} 的 run #{rid} 派生", kind="stage")
    except Exception as e:
        if new_eid:
            workspace.cleanup(new_eid)
            try:
                db.delete_experiment(new_eid)
            except Exception:
                pass
        return jsonify({"error": crypto.redact(str(e))}), 500
    return jsonify({"ok": True, "id": new_eid, "title": title})


@api_bp.post("/api/runs/<int:rid>/summarize")
def api_summarize(rid):
    run = own_run_or_404(rid, "write")
    try:
        s = summarizer.summarize(rid, run["experiment_id"], force=True)
        return jsonify(s)
    except Exception as e:
        return jsonify({"error": crypto.redact(str(e))}), 500


@api_bp.post("/api/runs/<int:rid>/stop")
def api_stop(rid):
    run = own_run_or_404(rid, "run")
    host = db.get_host(run["host_id"], include_secrets=True)
    if not host:
        abort(404)
    try:
        client = ssh_runner.connect(host)
        ssh_runner.run(client, f"cd {run['remote_dir']} && [ -f .run.pid ] && kill $(cat .run.pid) || true")
        client.close()
        db.update_run(rid, status="stopped", finished_at=db.now())
        bus.note(run["experiment_id"], "已发送停止信号", "warn", rid)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": crypto.redact(str(e))}), 500


# ---------------- 报告导出 ----------------

def _report_or_404(eid):
    data = report.build(eid)
    if data is None:
        abort(404)
    return data


@api_bp.get("/api/experiments/<int:eid>/report.md")
def api_report_md(eid):
    own_exp_or_404(eid, "read")
    data = _report_or_404(eid)
    body = report.markdown(data)
    resp = Response(body, mimetype="text/markdown; charset=utf-8")
    resp.headers["Content-Disposition"] = (
        f"attachment; filename*=UTF-8''report_exp{eid}.md")
    return resp


@api_bp.get("/api/experiments/<int:eid>/report.docx")
def api_report_docx(eid):
    own_exp_or_404(eid, "read")
    data = _report_or_404(eid)
    try:
        content = report.docx_bytes(data)
    except ImportError:
        return jsonify({"error": "服务器未安装 python-docx，无法导出 Word；请导出 Markdown 或打印 PDF"}), 501
    resp = Response(content, mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    resp.headers["Content-Disposition"] = (
        f"attachment; filename*=UTF-8''report_exp{eid}.docx")
    return resp


# F20：LaTeX / PDF 投稿模板（neurips / acl / cvpr）
@api_bp.get("/api/experiments/<int:eid>/report.tex")
def api_report_tex(eid):
    own_exp_or_404(eid, "read")
    data = _report_or_404(eid)
    from core.analysis import report_tex
    style = (request.args.get("style") or "neurips").lower()
    body = report_tex.latex_bytes(data, style)
    db.add_audit(eid, "report", "导出 LaTeX 报告",
                 {"style": style, "bytes": len(body)}, decision="已导出")
    resp = Response(body, mimetype="application/x-tex; charset=utf-8")
    resp.headers["Content-Disposition"] = (
        f"attachment; filename*=UTF-8''report_exp{eid}_{style}.tex")
    return resp


@api_bp.get("/api/experiments/<int:eid>/report.pdf")
def api_report_pdf(eid):
    own_exp_or_404(eid, "read")
    data = _report_or_404(eid)
    from core.analysis import report_tex
    style = (request.args.get("style") or "neurips").lower()
    blob = report_tex.pdf_bytes(data, style)
    if not blob:
        return _fail("服务器没有可用的 pandoc + TeX 引擎，请下载 .tex 后本地编译"
                     "（xelatex main.tex）", 501)
    db.add_audit(eid, "report", "导出 PDF 报告",
                 {"style": style, "bytes": len(blob)}, decision="已导出")
    resp = Response(blob, mimetype="application/pdf")
    resp.headers["Content-Disposition"] = (
        f"attachment; filename*=UTF-8''report_exp{eid}_{style}.pdf")
    return resp


@api_bp.get("/api/experiments/<int:eid>/report/print")
def api_report_print_data(eid):
    """打印页用的结构化数据（含核验/审计/复现配置）。"""
    own_exp_or_404(eid, "read")
    return jsonify(_report_or_404(eid))


# ---------------- SSE ----------------

@api_bp.get("/api/experiments/<int:eid>/stream")
def api_stream(eid):
    own_exp_or_404(eid, "read")
    # 浏览器重连会自动带 Last-Event-ID；从事件日志补发，重启也不丢。
    # 前端自管重连（T33）时无法设置请求头，因此也接受 ?last_id= 查询参数。
    last_id = request.headers.get("Last-Event-ID", "").strip() \
        or (request.args.get("last_id") or "").strip()
    last_id = int(last_id) if last_id.isdigit() else 0

    def gen():
        nonlocal last_id
        q = bus.subscribe(eid)
        try:
            yield "retry: 3000\n\n"
            last_ping = time.time()
            # 1) 先补发游标之后的落库事件；没有游标时从最新开始（避免灌满历史）
            if last_id:
                for row in db.stream_events_after(eid, last_id):
                    try:
                        payload = json.loads(row["payload"])
                    except Exception:
                        continue
                    payload["_id"] = row["id"]
                    last_id = max(last_id, row["id"])
                    yield f"id: {row['id']}\n" + "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"
            else:
                last_id = db.stream_event_cursor(eid)

            while True:
                try:
                    item = q.get(timeout=1.0)
                    eid_val = item.get("_id") or 0
                    # 去重：落库补发过的事件不要再发一次
                    if eid_val and eid_val <= last_id:
                        continue
                    if eid_val:
                        last_id = eid_val
                    yield (f"id: {eid_val}\n" if eid_val else "") + \
                          "data: " + json.dumps(item, ensure_ascii=False) + "\n\n"
                except queue.Empty:
                    # 5 秒一次心跳：注释行不会触达前端 onmessage，
                    # 但能让服务端在下一次写入时尽快发现客户端已断开（T33 后台暂停后回收）
                    if time.time() - last_ping > 5:
                        yield ": ping\n\n"
                        last_ping = time.time()
        except GeneratorExit:
            pass
        finally:
            bus.unsubscribe(eid, q)
            try:
                db.prune_stream_events(eid, keep=2000)
            except Exception:
                pass
    return Response(gen(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                             "Connection": "keep-alive"})


# ---------------- 网页终端（WebSocket） ----------------

@api_bp.get("/api/terminal/hosts")
def api_terminal_hosts():
    rows = []
    for h in db.list_hosts():
        rows.append({"id": h["id"], "name": h["name"], "host": h["host"],
                     "port": h["port"], "username": h["username"],
                     "gpu": h["gpu"]})
    return jsonify(rows)


def _origin_allowed():
    origin = request.headers.get("Origin") or request.headers.get("Sec-WebSocket-Origin")
    if not origin:
        return True
    o = urlparse(origin)
    allowed = {request.host.lower()}
    for item in (_BOOT_CFG["security"].get("allowed_origins") or []):
        allowed.add(str(item).lower())
    if o.netloc.lower() not in allowed:
        return False
    if _SCHEME == "https" and o.scheme not in ("https", "wss"):
        return False
    return True


@sock.route("/ws/terminal/<int:hid>")
def ws_terminal(ws, hid):
    """单线程轮转：wsproto 不是线程安全的，收发必须串行。"""
    def _ws_error(msg):
        try:
            ws.send(json.dumps({"type": "error", "message": msg}, ensure_ascii=False))
        except Exception:
            pass

    if not _origin_allowed():
        _ws_error("Origin 校验失败，拒绝建立终端连接")
        return
    u = auth.current_user()
    if not u:
        _ws_error("未登录，无法打开终端")
        return
    config.set_current_uid(u["id"])
    if not db.get_host(hid):
        _ws_error("服务器不存在或无权限")
        return

    ticket = db.consume_terminal_ticket(request.args.get("ticket"), u["id"], hid)
    if not ticket:
        if not os.environ.get("REKIT_ALLOW_LEGACY_WS"):
            _ws_error("终端票据无效或已使用，请重新打开终端")
            return
        ticket = {"read_only": False}
    read_only = bool(ticket.get("read_only"))

    cols = request.args.get("cols", type=int) or 120
    rows = request.args.get("rows", type=int) or 32
    term_cfg = _BOOT_CFG["terminal"]
    rec = None          # T-12 录制器，可由前端控制帧随时开关
    rec_title = ""
    idle_timeout = max(30, int(term_cfg.get("idle_timeout_sec", 900)))
    max_seconds = max(60, int(term_cfg.get("max_seconds", 14400)))
    last_seen = started_at = time.time()
    app.logger.info("[ws-term] 连接 host=%s user=%s %sx%s read_only=%s",
                    hid, u["username"], cols, rows, read_only)
    try:
        sess = terminal.TerminalSession(hid, cols, rows)
    except Exception as e:
        app.logger.warning("[ws-term] 会话建立失败: %s: %s", type(e).__name__, e)
        app.logger.exception("终端会话异常")
        try:
            ws.send(json.dumps({"type": "error", "message": crypto.redact(str(e))}, ensure_ascii=False))
        except Exception:
            pass
        return

    reason = "unknown"
    try:
        ws.send(json.dumps({"type": "ready", "host": sess.host["name"],
                            "cols": sess.cols, "rows": sess.rows,
                            "read_only": read_only}, ensure_ascii=False))
    except Exception as e:
        app.logger.warning("[ws-term] ready 帧发送失败: %s: %s", type(e).__name__, e)
        sess.close()
        return

    try:
        while True:
            # simple-websocket 收到对端关闭后会把 connected 置 False
            if not getattr(ws, "connected", True):
                reason = "client closed"
                break

            now = time.time()
            if now - last_seen > idle_timeout or now - started_at > max_seconds:
                reason = "session timeout"
                _ws_error("终端因超时已自动断开")
                break

            data, ended = sess.read_nowait()
            if data:
                try:
                    ws.send(data)
                except Exception as e:
                    reason = f"send failed: {type(e).__name__}: {e}"
                    break
                if rec is not None:
                    rec.write(data)
                    if rec.stopped:
                        try:
                            ws.send(json.dumps({"type": "record", "recording": False,
                                                "reason": rec.stop_reason,
                                                "bytes": rec.bytes, "frames": rec.frames},
                                               ensure_ascii=False))
                        except Exception:
                            pass
                        rec = None
            if ended:
                reason = "remote shell ended"
                try:
                    ws.send(json.dumps({"type": "exit"}))
                except Exception:
                    pass
                break

            # 有输出积压时不等待前端输入，先把屏幕刷出去
            timeout = 0 if sess.has_pending() else 0.02
            try:
                # 注意：simple-websocket 1.x 超时返回 None，不是抛 TimeoutError
                msg = ws.receive(timeout=timeout)
            except TimeoutError:
                continue
            except Exception as e:
                # 对端正常挂断也会走到这里，别当成异常
                if type(e).__name__ == "ConnectionClosed":
                    reason = "client closed"
                else:
                    reason = f"receive failed: {type(e).__name__}: {e}"
                break
            if msg is None:
                continue

            last_seen = time.time()
            if isinstance(msg, bytes):
                if not read_only:
                    sess.send(msg)
                continue

            if msg.startswith("{"):
                try:
                    obj = json.loads(msg)
                except Exception:
                    obj = None
                if isinstance(obj, dict):
                    t = obj.get("type")
                    if t == "input" and not read_only:
                        sess.send(obj.get("data") or "")
                    elif t == "resize":
                        sess.resize(obj.get("cols"), obj.get("rows"))
                    elif t == "record":
                        want = bool(obj.get("on"))
                        if want and rec is None:
                            rec_title = str(obj.get("title") or sess.host["name"])[:120]
                            rec = recorder.TerminalRecorder(
                                u["id"], hid, title=rec_title, read_only=read_only)
                        elif not want and rec is not None:
                            rec.stop("用户停止")
                            rec = None
                        try:
                            ws.send(json.dumps(
                                {"type": "record",
                                 "recording": bool(rec),
                                 "bytes": rec.bytes if rec else 0,
                                 "frames": rec.frames if rec else 0,
                                 "limit": recorder.MAX_BYTES},
                                ensure_ascii=False))
                        except Exception:
                            pass
                    elif t == "ping":
                        try:
                            ws.send(json.dumps({"type": "pong"}))
                        except Exception:
                            pass
                    continue
            if not read_only:
                sess.send(msg)
    except Exception as e:
        reason = f"loop crashed: {type(e).__name__}: {e}"
        app.logger.exception("终端会话异常")
    finally:
        app.logger.info("[ws-term] 关闭 host=%s (%s)", hid, reason)
        if rec is not None:
            try:
                rec.stop("会话结束")
            except Exception:
                pass
        sess.close()


# ---------------- 文稿读取 ----------------

@api_bp.post("/api/extract")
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


# ---------------- 主机 ----------------

@api_bp.get("/api/hosts")
def api_hosts():
    return jsonify(db.list_hosts())


_PROCESS_CACHE = {}
_PROCESS_CACHE_TTL = 15
_PROCESS_CACHE_LOCK = threading.Lock()
_PY_CMD_RE = re.compile(r"(^|[\s/])python([0-9.]*)($|\s)", re.I)
_PY_SCRIPT_RE = re.compile(r"""(?:^|\s)(['"]?)([^\s'"]+\.py)\1""")
_LIBRARY_PATH_HINTS = (
    "site-packages/", "dist-packages/", "torch/_inductor/", "compile_worker",
    "multiprocessing.spawn", "multiprocessing.resource_tracker",
    "/init/jupyter/", "jupyter_config.py", "ipykernel_launcher",
)


def _extract_script(cmd):
    for m in _PY_SCRIPT_RE.finditer(cmd):
        token = m.group(2)
        if token.startswith("-") or "=" in token:
            continue
        return token
    m = re.search(r"-m\s+([^\s]+)", cmd, re.I)
    if m:
        return "module:" + m.group(1)
    return cmd.split()[0] if cmd.split() else "python"


def _scan_python_processes(host):
    """SSH 到目标机器扫 Python 进程；结果短缓存，避免页面轮询频繁连 SSH。"""
    key = (host["id"], host["host"], host["port"], host["username"])
    now_ts = db.now()
    with _PROCESS_CACHE_LOCK:
        cached = _PROCESS_CACHE.get(key)
        if cached and now_ts - cached["ts"] < _PROCESS_CACHE_TTL:
            return cached["items"]

    client = ssh_runner.connect(host, timeout=8)
    try:
        code, out, err = ssh_runner.run(
            client, "ps -eo pid,ppid,etimes,pcpu,pmem --no-headers", timeout=12)
        if code != 0:
            raise RuntimeError((err or "远程 ps 执行失败").strip())

        metas, pids = [], []
        for line in out.splitlines():
            parts = line.strip().split()
            if len(parts) < 5 or not parts[0].isdigit() or not parts[1].isdigit():
                continue
            pid, ppid, etimes, cpu, mem = parts[:5]
            metas.append((pid, ppid, etimes, cpu, mem))
            pids.append(pid)

        # ps 的 args 在非 UTF-8 locale 下会把中文路径变成 "?"；
        # /proc/<pid>/cmdline 是原始字节，能正确保留中文路径。
        cmds = {}
        if pids:
            cmdline_cmd = ("for p in " + " ".join(pids) +
                           "; do printf '%s\\t' \"$p\"; "
                           "tr '\\0' ' ' < /proc/$p/cmdline 2>/dev/null || true; echo; done")
            code2, out2, _ = ssh_runner.run(client, cmdline_cmd, timeout=12)
            if code2 == 0:
                for ln in out2.splitlines():
                    if "\t" in ln:
                        pid, cmd = ln.split("\t", 1)
                        cmds[pid.strip()] = cmd.strip()
            if not cmds:
                code3, out3, _ = ssh_runner.run(
                    client, "LANG=C.UTF-8 LC_ALL=C.UTF-8 ps -eo pid,args --no-headers",
                    timeout=12)
                if code3 == 0:
                    for ln in out3.splitlines():
                        parts = ln.strip().split(None, 1)
                        if len(parts) == 2 and parts[0].isdigit():
                            cmds[parts[0]] = parts[1]
    finally:
        client.close()

    items = []
    for pid, ppid, etimes, cpu, mem in metas:
        cmd = cmds.get(pid, "")
        if not cmd:
            continue
        low = cmd.lower()
        if not _PY_CMD_RE.search(cmd):
            continue
        if ".py" not in cmd and " -m " not in low:
            continue
        if any(x in low for x in ("ps -eo", "grep ", "bash -lc", "sshd:")):
            continue
        if any(x in low for x in _LIBRARY_PATH_HINTS):
            continue
        script = _extract_script(cmd)
        try:
            cpu_s = f"{float(cpu):.1f}%"
            mem_s = f"{float(mem):.1f}%"
        except ValueError:
            cpu_s = mem_s = "—"
        items.append((float(etimes or 0), {
            "pid": pid,
            "ppid": ppid,
            "script": script[:200],
            "command": cmd[:300],
            "elapsed": _elapsed_text(now_ts - float(etimes or 0), now_ts),
            "cpu": cpu_s,
            "mem": mem_s,
            "progress": {"percent": None, "text": "手动脚本，进度未知",
                         "source": "进程扫描"},
        }))
    items.sort(key=lambda x: x[0])
    items = [item for _, item in items][:20]

    with _PROCESS_CACHE_LOCK:
        _PROCESS_CACHE[key] = {"ts": db.now(), "items": items}
    return items


@api_bp.get("/api/hosts/activity")
def api_hosts_activity():
    """服务器页轮询用：按 host 返回当前运行脚本与进度。"""
    return jsonify({"hosts": _host_activity_by_host(), "server_now": db.now()})


@api_bp.get("/api/hosts/<int:hid>/processes")
def api_host_processes(hid):
    """扫描目标服务器上手动运行的 Python 脚本，不写入数据库。"""
    own_host_or_404(hid)
    host = db.get_host(hid, include_secrets=True)
    try:
        return jsonify({"ok": True, "processes": _scan_python_processes(host),
                        "scanned_at": db.now()})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502, processes=[])


@api_bp.post("/api/terminal/<int:hid>/ticket")
def api_terminal_ticket(hid):
    """每次连接前签发一次性终端票据；只读模式会限制输入。"""
    own_host_or_404(hid)
    u = auth.current_user()
    body = request.get_json(silent=True) or {}
    ttl = int(config.load_config(u["id"])["terminal"].get("ticket_ttl_sec", 60))
    read_only = bool(body.get("read_only"))
    ticket, expires_at = db.issue_terminal_ticket(u["id"], hid, ttl, read_only)
    return jsonify({"ticket": ticket, "expires_at": expires_at, "read_only": read_only})


@api_bp.get("/api/terminal/<int:hid>/stats")
def api_terminal_stats(hid):
    """终端侧边栏：采集该主机的 CPU / 内存 / 磁盘 / GPU 快照。"""
    own_host_or_404(hid)
    host = db.get_host(hid, include_secrets=True)
    try:
        info = ssh_runner.system_stats(host)
        return jsonify({"ok": True, "stats": info, "collected_at": db.now()})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)


@api_bp.get("/api/terminal/<int:hid>/experiments")
def api_terminal_experiments(hid):
    """T-05：该主机上跑过的实验与运行记录，供终端并行看实验用。"""
    own_host_or_404(hid)
    u = auth.current_user()
    limit = min(50, max(1, request.args.get("limit", type=int) or 15))
    return jsonify({
        "ok": True,
        "experiments": db.list_host_experiments(hid, u["id"], limit=limit),
        "runs": db.list_runs_by_host(hid, u["id"], limit=limit),
    })


@api_bp.get("/api/runs/<int:rid>/log")
def api_run_log(rid):
    """T-06：日志尾随，按字节 offset 增量读取远端 run.log。"""
    u = auth.current_user()
    run = db.get_run(rid, u["id"])
    if not run:
        return jsonify({"ok": False, "error": "运行记录不存在或无权限"}), 404
    own_host_or_404(run["host_id"])
    name = request.args.get("name") or "run.log"
    if not re.fullmatch(r"[\w.\-]{1,64}", name):
        return jsonify({"ok": False, "error": "日志文件名不合法"}), 400
    offset = max(0, request.args.get("offset", type=int) or 0)
    host = db.get_host(run["host_id"], include_secrets=True)
    try:
        text, new_offset, size, exists = ssh_runner.tail_log(
            host, run.get("remote_dir") or "", name, offset)
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    return jsonify({
        "ok": True, "text": text, "offset": new_offset, "size": size, "exists": exists,
        "run": {"id": run["id"], "status": run["status"], "experiment_id": run["experiment_id"],
                "remote_dir": run.get("remote_dir") or ""},
    })


@api_bp.get("/api/terminal/<int:hid>/gpu-processes")
def api_terminal_gpu_processes(hid):
    """T-07：GPU 上到底在跑谁的进程（含 PID / 显存占用）。"""
    own_host_or_404(hid)
    host = db.get_host(hid, include_secrets=True)
    try:
        res = ssh_runner.gpu_processes(host)
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502, gpus=[])
    return jsonify(res)


@api_bp.post("/api/terminal/<int:hid>/env-snapshot")
def api_env_snapshot_create(hid):
    """T-08：抓一次环境快照并入库（python / pip / conda / CUDA / 系统）。"""
    own_host_or_404(hid)
    u = auth.current_user()
    host = db.get_host(hid, include_secrets=True)
    body = request.get_json(silent=True) or {}
    try:
        facts = ssh_runner.env_facts(host)
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    label = str(body.get("label") or "").strip()[:80] or time.strftime("%Y-%m-%d %H:%M")
    sid = db.add_env_snapshot(
        hid, u["id"], experiment_id=body.get("experiment_id"), run_id=body.get("run_id"),
        label=label, **facts)
    snap = db.get_env_snapshot(sid, u["id"])
    return jsonify({"ok": True, "id": sid, "snapshot": _env_snapshot_brief(snap),
                    "packages": len([x for x in (facts.get("pip_freeze") or "").splitlines() if x.strip()])})


def _env_snapshot_brief(snap):
    if not snap:
        return None
    pip = [x for x in (snap.get("pip_freeze") or "").splitlines() if x.strip()]
    conda = [x for x in (snap.get("conda_list") or "").splitlines() if x.strip()]
    return {
        "id": snap["id"], "host_id": snap["host_id"], "label": snap.get("label") or "",
        "python_version": snap.get("python_version") or "",
        "cuda_info": snap.get("cuda_info") or "", "os_info": snap.get("os_info") or "",
        "pip_count": len(pip), "conda_count": len(conda),
        "created_at": snap.get("created_at"),
    }


@api_bp.get("/api/terminal/<int:hid>/env-snapshots")
def api_env_snapshot_list(hid):
    own_host_or_404(hid)
    u = auth.current_user()
    rows = db.list_env_snapshots(hid, u["id"], limit=50)
    return jsonify({"ok": True, "snapshots": rows})


@api_bp.get("/api/env-snapshots/<int:sid>")
def api_env_snapshot_get(sid):
    u = auth.current_user()
    snap = db.get_env_snapshot(sid, u["id"])
    if not snap:
        return jsonify({"ok": False, "error": "快照不存在"}), 404
    return jsonify({"ok": True, "snapshot": snap, "brief": _env_snapshot_brief(snap)})


@api_bp.delete("/api/env-snapshots/<int:sid>")
def api_env_snapshot_delete(sid):
    u = auth.current_user()
    if not db.get_env_snapshot(sid, u["id"]):
        return jsonify({"ok": False, "error": "快照不存在"}), 404
    db.delete_env_snapshot(sid, u["id"])
    return jsonify({"ok": True})


@api_bp.get("/api/env-snapshots/<int:sid>/export")
def api_env_snapshot_export(sid):
    """导出 requirements.txt / environment.yml / 原始文本。"""
    u = auth.current_user()
    snap = db.get_env_snapshot(sid, u["id"])
    if not snap:
        abort(404)
    fmt = (request.args.get("format") or "requirements").lower()
    if fmt in ("yml", "yaml", "conda"):
        body = (snap.get("conda_list") or "").strip() + "\n"
        if not body.strip():
            body = "# 该主机没有 conda，或采集时 conda list 不可用\n"
        name = f"environment-{sid}.yml"
        mime = "text/yaml"
        if not body.startswith("name:") and not body.startswith("channels:"):
            body = "# conda list --export\n" + body
    elif fmt in ("txt", "raw"):
        body = "\n".join(x for x in [
            f"# 环境快照 #{sid}  {snap.get('label') or ''}",
            f"# 采集时间：{time.strftime('%Y-%m-%d %H:%M', time.localtime(snap.get('created_at') or 0))}",
            f"# Python：{snap.get('python_version') or '未知'}",
            f"# CUDA/驱动：{snap.get('cuda_info') or '未知'}",
            f"# 系统：{snap.get('os_info') or '未知'}",
            "", "## pip freeze", (snap.get("pip_freeze") or "").strip(),
            "", "## conda list --export", (snap.get("conda_list") or "").strip(),
        ] if x is not None) + "\n"
        name = f"env-snapshot-{sid}.txt"
        mime = "text/plain"
    else:
        body = (snap.get("pip_freeze") or "").strip() + "\n"
        name = f"requirements-{sid}.txt"
        mime = "text/plain"
    return Response(body, mimetype=mime, headers={
        "Content-Disposition": f"attachment; filename=\"{name}\""})


@api_bp.get("/api/env-snapshots/diff")
def api_env_snapshot_diff():
    """两次快照的依赖差异：新增 / 移除 / 版本变化。"""
    u = auth.current_user()
    try:
        a_id = int(request.args.get("a") or 0)
        b_id = int(request.args.get("b") or 0)
    except ValueError:
        return jsonify({"ok": False, "error": "参数不合法"}), 400
    a = db.get_env_snapshot(a_id, u["id"]) if a_id else None
    b = db.get_env_snapshot(b_id, u["id"]) if b_id else None
    if not a or not b:
        return jsonify({"ok": False, "error": "快照不存在"}), 404

    def pack(snap):
        out = {}
        for ln in (snap.get("pip_freeze") or "").splitlines():
            ln = ln.strip()
            if not ln or ln.startswith("#"):
                continue
            name, _, ver = ln.partition("==")
            out[name.lower()] = (name, ver)
        return out

    pa, pb = pack(a), pack(b)
    added = [pb[k][0] + ("==" + pb[k][1] if pb[k][1] else "") for k in pb if k not in pa]
    removed = [pa[k][0] + ("==" + pa[k][1] if pa[k][1] else "") for k in pa if k not in pb]
    changed = [{"name": pa[k][0], "from": pa[k][1], "to": pb[k][1]}
               for k in pa if k in pb and pa[k][1] != pb[k][1]]
    return jsonify({"ok": True, "added": sorted(added), "removed": sorted(removed),
                    "changed": changed, "a": _env_snapshot_brief(a),
                    "b": _env_snapshot_brief(b)})


# ---------- T-10 端口转发 ----------

@api_bp.get("/api/terminal/<int:hid>/forwards")
def api_forwards_list(hid):
    own_host_or_404(hid)
    u = auth.current_user()
    return jsonify({"ok": True, "items": portforward.manager().list(uid=u["id"], host_id=hid)})


@api_bp.post("/api/terminal/<int:hid>/forwards")
def api_forwards_create(hid):
    """把远端端口映射到本机 127.0.0.1，方便开 TensorBoard / Jupyter。"""
    own_host_or_404(hid)
    u = auth.current_user()
    body = request.get_json(silent=True) or {}
    host = db.get_host(hid, include_secrets=True)
    try:
        info = portforward.manager().start(
            host,
            remote_port=body.get("remote_port"),
            remote_host=str(body.get("remote_host") or "127.0.0.1").strip(),
            local_port=body.get("local_port") or 0,
            uid=u["id"])
    except portforward.ForwardError as e:
        return _fail(str(e), 502)
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    return jsonify({"ok": True, "item": info})


@api_bp.post("/api/terminal/<int:hid>/forwards/<fid>/probe")
def api_forwards_probe(hid, fid):
    """重新识别转发目标的服务入口（如 Jupyter 的 /jupyter/?token=），让链接能直接打开。"""
    own_host_or_404(hid)
    u = auth.current_user()
    try:
        info = portforward.manager().probe(fid, uid=u["id"])
    except portforward.ForwardError as e:
        return _fail(str(e), 502)
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    return jsonify({"ok": True, "item": info})


@api_bp.delete("/api/terminal/<int:hid>/forwards/<fid>")
def api_forwards_stop(hid, fid):
    own_host_or_404(hid)
    u = auth.current_user()
    try:
        portforward.manager().stop(fid, u["id"])
    except portforward.ForwardError as e:
        return _fail(str(e), 502)
    return jsonify({"ok": True})


# ---------- T-11 自然语言转命令 ----------

@api_bp.post("/api/terminal/<int:hid>/ask-command")
def api_terminal_ask_command(hid):
    """只生成命令、不执行；返回解释、备选与本地危险扫描结果。"""
    own_host_or_404(hid)
    u = auth.current_user()
    body = request.get_json(silent=True) or {}
    question = str(body.get("question") or "").strip()
    if not question:
        return jsonify({"ok": False, "error": "先说一下你想干什么"}), 400
    if len(question) > 1000:
        return jsonify({"ok": False, "error": "问题太长了，精简到 1000 字以内"}), 400
    if not term_ask.ready():
        return _fail("还没有配置模型 API Key（主模型或卡卡），先到「设置」里填一个再问",
                     400, need_llm=True)
    host = db.get_host(hid, include_secrets=True)
    ctx = body.get("context") if isinstance(body.get("context"), dict) else None
    try:
        res = term_ask.ask(question, host=host, context=ctx)
    except llm.LLMError as e:
        return _fail(crypto.redact(str(e)), 502)
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    _record_llm_usage("terminal_ask", None)
    return jsonify({"ok": True, **res})


# ---------- T-12 会话录制与历史检索 ----------

@api_bp.get("/api/terminal/recordings")
def api_term_recordings():
    u = auth.current_user()
    q = (request.args.get("q") or "").strip()
    hid = request.args.get("host_id", type=int)
    return jsonify({"ok": True, "q": q,
                    "items": recorder.search_recordings(u["id"], q, hid, limit=40)})


@api_bp.get("/api/terminal/recordings/<int:rid>/text")
def api_term_recording_text(rid):
    """读录制正文；带 q 时只回匹配行（附行号），便于在历史里搜报错。"""
    u = auth.current_user()
    rec = db.get_term_recording(rid, u["id"])
    if not rec:
        return jsonify({"ok": False, "error": "录制不存在"}), 404
    text = recorder.to_text(rec["path"])
    q = (request.args.get("q") or "").strip().lower()
    if q:
        hits = [{"line": i, "text": ln[:400]}
                for i, ln in enumerate(text.splitlines(), 1) if q in ln.lower()]
        return jsonify({"ok": True, "q": q, "hits": hits[:200], "total": len(hits)})
    _max_file, _preview, log_tail = _term_limits()
    return jsonify({"ok": True, "text": text[-log_tail:]})


@api_bp.get("/api/terminal/recordings/<int:rid>/download")
def api_term_recording_download(rid):
    u = auth.current_user()
    rec = db.get_term_recording(rid, u["id"])
    if not rec:
        abort(404)
    text = recorder.to_text(rec["path"])
    name = f"term-{rec['host_id']}-{rid}.txt"
    return Response(text, mimetype="text/plain", headers={
        "Content-Disposition": f"attachment; filename=\"{name}\""})


@api_bp.delete("/api/terminal/recordings/<int:rid>")
def api_term_recording_delete(rid):
    u = auth.current_user()
    rec = db.get_term_recording(rid, u["id"])
    if not rec:
        return jsonify({"ok": False, "error": "录制不存在"}), 404
    try:
        os.remove(rec["path"])
    except OSError:
        pass
    db.delete_term_recording(rid, u["id"])
    return jsonify({"ok": True})


@api_bp.post("/api/terminal/<int:hid>/upload")
def api_terminal_upload(hid):
    """终端侧边栏：上传一个或多个本地文件到该主机。

    目标子目录相对用户主目录（~）解析：填 test 即传到 ~/test，
    与用户在同一个终端里 cd test 看到的路径一致。走 SFTP 断点续传。
    """
    own_host_or_404(hid)
    host = db.get_host(hid, include_secrets=True)
    # 终端上传放宽到单批 512MB：用 per-request 上限，不改全局配置，
    # 避免并发请求期间其他上传也被一并放宽（原实现改全局 + finally 改回，存在竞态）
    request.max_content_length = 512 * 1024 * 1024
    files = [f for f in request.files.getlist("file") if f and f.filename]
    if not files:
        return jsonify({"ok": False, "error": "没有选择文件"}), 400

    import posixpath
    import tempfile
    subdir = (request.form.get("path") or "").strip().strip("/")
    # 逐段过滤，禁止 .. / 绝对路径穿越
    parts = [seg for seg in subdir.split("/") if seg and seg not in (".", "..")]

    uploaded = []
    tmp_paths = []
    try:
        client = ssh_runner.get_cached_client(host)
        sftp = client.open_sftp()
        try:
            # 目标基准为用户主目录 ~；让远端 shell 展开 $HOME 并建目录，再取绝对路径供 SFTP 使用
            import shlex
            target = "$HOME" + (("/" + "/".join(shlex.quote(x) for x in parts)) if parts else "")
            ssh_runner.run(client, 'mkdir -p "' + target.replace('"', "") + '"', timeout=15)
            code, out, _ = ssh_runner.run(client, 'cd "' + target.replace('"', "") + '" && pwd', timeout=15)
            remote_dir = out.strip() if code == 0 and out.strip() else target
            for f in files:
                name = os.path.basename(f.filename.replace("\\", "/"))
                if not name or name in (".", ".."):
                    continue
                fd, local_path = tempfile.mkstemp(prefix="rekit-up-")
                os.close(fd)
                tmp_paths.append(local_path)
                f.save(local_path)
                remote_path = posixpath.join(remote_dir, name)
                ssh_runner.upload_file(sftp, local_path, remote_path)
                uploaded.append({"name": name, "path": remote_path,
                                 "size": os.path.getsize(local_path)})
        finally:
            sftp.close()
        return jsonify({"ok": True, "files": uploaded, "dir": remote_dir})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    finally:
        for p in tmp_paths:
            try:
                os.remove(p)
            except OSError:
                pass


# ---------------- 终端侧边栏：文件浏览器 / 进程管理（T-01~T-03） ----------------
def _term_write_allowed(hid):
    """文件查看模式的「允许改文件」开关，按主机记在会话里，默认关闭。

    关闭时只读：下载、上传、在终端打开所在目录都还能用；删除与改内容必须显式开启，
    免得误点把远端代码改坏。开关状态放在服务端会话里，前端绕不过去。
    """
    return bool(session.get("term_file_rw_%d" % hid))


def _term_resolve_path(client, sftp, subdir):
    """把相对子目录安全解析为 home 下的绝对路径，防止 .. / 符号链接穿越。

    返回 (home, target)；越界抛 ValueError。
    """
    import posixpath
    _, out, _ = ssh_runner.run(client, 'printf %s "$HOME"', timeout=10)
    home = (out or "").strip() or "/root"
    parts = [seg for seg in (subdir or "").split("/") if seg and seg not in (".", "..")]
    target = posixpath.join(home, *parts) if parts else home
    target = posixpath.normpath(target)
    # realpath 校验（防符号链接逃逸）
    try:
        real = sftp.normalize(target)
    except IOError:
        real = target
    if real != home and not real.startswith(home.rstrip("/") + "/"):
        raise ValueError("路径超出主目录范围")
    return home, real


def _term_safe_name(name):
    """文件名合法性：禁止斜杠、空、. 与 ..。"""
    import os as _os
    n = _os.path.basename((name or "").replace("\\", "/"))
    return n if n and n not in (".", "..") else None


def _term_limits():
    """T18：终端相关阈值统一从 config 读取，改配置即可生效。"""
    c = (config.load_config().get("terminal") or {})
    max_file = int(c.get("max_file_bytes") or 2097152)
    preview = int(c.get("preview_bytes") or 5242880)
    log_tail = int(c.get("log_tail_chars") or 400000)
    return max_file, preview, log_tail


def _fmt_size(n):
    """人类可读体积，用于错误提示与配置保持一致（如 2MB / 512KB）。"""
    n = int(n or 0)
    if n >= 1024 * 1024:
        v = n / (1024 * 1024)
        return f"{v:.0f}MB" if v >= 10 or v == int(v) else f"{v:.1f}MB"
    if n >= 1024:
        return f"{n // 1024}KB"
    return f"{n}B"


def _fail(error, status=400, **extra):
    """T7：失败响应使用真实 HTTP 状态码。

    `ok: False` 字段保留做兼容（老前端只看 body），新前端 `api()` 会按状态码抛错。
    502 = 远端/SSH/LLM 调用失败；400/413/403/409 = 参数、体积、开关、状态冲突。
    """
    payload = {"ok": False, "error": error}
    payload.update(extra)
    return jsonify(payload), status


@api_bp.get("/api/terminal/<int:hid>/files")
def api_terminal_files(hid):
    """列目录；path 相对主目录，空为主目录。"""
    import stat
    own_host_or_404(hid)
    host = db.get_host(hid, include_secrets=True)
    subdir = request.args.get("path", "")
    sftp = None
    try:
        client = ssh_runner.get_cached_client(host)
        sftp = client.open_sftp()
        home, target = _term_resolve_path(client, sftp, subdir)
        entries = []
        for attr in sftp.listdir_attr(target):
            name = attr.filename
            if name in (".", ".."):
                continue
            mode = attr.st_mode or 0
            entries.append({
                "name": name,
                "dir": bool(stat.S_ISDIR(mode)),
                "size": int(attr.st_size or 0),
                "mtime": int(attr.st_mtime or 0),
            })
        entries.sort(key=lambda x: (not x["dir"], x["name"].lower()))
        return jsonify({"ok": True, "home": home, "path": target, "entries": entries,
                        "allow_write": _term_write_allowed(hid)})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502, entries=[])
    finally:
        if sftp:
            try:
                sftp.close()
            except Exception:
                pass


# ---------------- F23 终端智能体 ----------------
# 状态机全在后端：前端只负责把「执行/拒绝/跳过」三个决定送上来，
# 它拿不到任何「直接执行」的入口（没有提交命令的接口）。

def _agent_fail(msg, code):
    """_fail 返回 (Response, status) 元组；智能体这里统一成单个 Response，
    调用方才能直接读 status_code（审计只在 200 时写）。"""
    resp, status = _fail(msg, code)
    resp.status_code = status
    return resp


def _agent_reply(fn):
    """把 term_agent 的异常收敛成 HTTP 语义。

    409 特别重要：重复点击、两个标签页同时点，都靠它给出「已经处理过」。
    """
    try:
        return jsonify({"ok": True, "data": fn()})
    except LookupError as e:
        return _agent_fail(str(e), 404)
    except PermissionError as e:
        return _agent_fail(str(e), 403)
    except term_agent.StateError as e:
        return _agent_fail(str(e), 409)
    except (ValueError, RuntimeError) as e:
        return _agent_fail(crypto.redact(str(e)), 400)
    except Exception as e:
        return _agent_fail(crypto.redact("智能体出错：%s" % e), 502)


@api_bp.get("/api/terminal/<int:hid>/agent/tasks")
def api_agent_tasks(hid):
    own_host_or_404(hid)
    limit = min(max(request.args.get("limit", type=int) or 20, 1), 50)
    return jsonify({
        "ok": True,
        "tasks": db.list_agent_tasks(hid, limit=limit),
        "ready": term_agent.ready(),
        "allow_write": _term_write_allowed(hid),
    })


@api_bp.post("/api/terminal/<int:hid>/agent/tasks")
def api_agent_task_create(hid):
    own_host_or_404(hid)
    body = request.get_json(silent=True) or {}
    uid = config.current_uid()
    # 只读观察模式（/terminal/<hid>/observe）没有服务端会话标记，由前端 READ_ONLY
    # 拦住「交给智能体」入口；后端真正的硬闸门是每一步都必须人工 approve。
    return _agent_reply(lambda: term_agent.create_task(
        uid, hid, body.get("goal"), body.get("cwd") or ""))


@api_bp.get("/api/terminal/<int:hid>/agent/tasks/<int:tid>")
def api_agent_task_detail(hid, tid):
    own_host_or_404(hid)
    uid = config.current_uid()

    def load():
        data = term_agent.detail(uid, tid)
        if data["task"]["host_id"] != hid:      # 换个 host 前缀也查不到别人的任务
            raise LookupError("任务不存在")
        return data
    return _agent_reply(load)


@api_bp.post("/api/terminal/<int:hid>/agent/tasks/<int:tid>/cancel")
def api_agent_task_cancel(hid, tid):
    own_host_or_404(hid)
    uid = config.current_uid()

    def run():
        task = db.get_agent_task(tid, uid)
        if not task or task["host_id"] != hid:
            raise LookupError("任务不存在")
        return term_agent.cancel(uid, tid)
    return _agent_reply(run)


@api_bp.post("/api/terminal/<int:hid>/agent/steps/<int:sid>/<any(approve,reject,skip):act>")
def api_agent_step_decide(hid, sid, act):
    own_host_or_404(hid)
    uid = config.current_uid()
    body = request.get_json(silent=True) or {}
    note = body.get("note") or ""

    def decide():
        step = db.get_agent_step(sid)
        if not step:
            raise LookupError("步骤不存在")
        task = db.get_agent_task(step["task_id"], uid)
        if not task or task["host_id"] != hid:
            raise LookupError("步骤不存在")
        fn = {"approve": term_agent.approve,
              "reject": term_agent.reject,
              "skip": term_agent.skip}[act]
        return fn(uid, sid, note)

    res = _agent_reply(decide)
    # 三态决定都留痕：谁、对哪条命令、做了什么决定
    if res.status_code == 200:
        try:
            db.add_audit(0, "agent", "agent_step_" + act,
                         detail={"step_id": sid, "note": note[:120]},
                         actor="web", uid=uid)
        except Exception:
            pass
    return res


@api_bp.get("/api/terminal/<int:hid>/files/preview")
def api_terminal_file_preview(hid):
    """文本文件预览前 N 行（默认 50，上限 200）。"""
    own_host_or_404(hid)
    host = db.get_host(hid, include_secrets=True)
    subdir = request.args.get("path", "")
    try:
        n = max(1, min(200, int(request.args.get("lines", 50))))
    except ValueError:
        n = 50
    sftp = None
    try:
        client = ssh_runner.get_cached_client(host)
        sftp = client.open_sftp()
        home, target = _term_resolve_path(client, sftp, subdir)
        st = sftp.stat(target)
        if stat_is_dir(st):
            return _fail("这是一个目录", 400)
        _max_file, preview_bytes, _log_tail = _term_limits()
        if int(st.st_size or 0) > preview_bytes:
            return _fail(f"文件超过 {_fmt_size(preview_bytes)}，不预览", 413)
        lines = []
        with sftp.open(target, "rb") as fh:
            for _ in range(n):
                raw = fh.readline()
                if not raw:
                    break
                lines.append(raw.decode("utf-8", "replace").rstrip("\n\r"))
        return jsonify({"ok": True, "lines": lines, "path": target,
                        "truncated": len(lines) >= n})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    finally:
        if sftp:
            try:
                sftp.close()
            except Exception:
                pass


def stat_is_dir(st):
    import stat
    return bool(stat.S_ISDIR(getattr(st, "st_mode", 0) or 0))


@api_bp.get("/api/terminal/<int:hid>/files/download")
def api_terminal_file_download(hid):
    """流式下载远程文件到浏览器。"""
    own_host_or_404(hid)
    host = db.get_host(hid, include_secrets=True)
    subdir = request.args.get("path", "")
    client = None
    sftp = None
    try:
        client = ssh_runner.get_cached_client(host)
        sftp = client.open_sftp()
        home, target = _term_resolve_path(client, sftp, subdir)
        st = sftp.stat(target)
        if stat_is_dir(st):
            return _fail("不能下载目录", 400)
        name = _term_safe_name(target.split("/")[-1]) or "download"
        try:
            from urllib.parse import quote as _quote
            disp = "attachment; filename*=UTF-8''" + _quote(name)
        except Exception:
            disp = "attachment"
        f = sftp.open(target, "rb")

        def generate():
            try:
                while True:
                    chunk = f.read(64 * 1024)
                    if not chunk:
                        break
                    yield chunk
            finally:
                try:
                    f.close()
                except Exception:
                    pass
                try:
                    sftp.close()
                except Exception:
                    pass
        return Response(generate(), mimetype="application/octet-stream",
                        headers={"Content-Disposition": disp})
    except Exception as e:
        if sftp:
            try:
                sftp.close()
            except Exception:
                pass
        return _fail(crypto.redact(str(e)), 502)


@api_bp.post("/api/terminal/<int:hid>/file-ops")
def api_terminal_file_ops(hid):
    """开关文件查看模式的「允许改文件」；关闭时只能下载 / 上传 / 在终端打开目录。"""
    own_host_or_404(hid)
    body = request.get_json(silent=True) or {}
    allow = bool(body.get("allow"))
    session["term_file_rw_%d" % hid] = allow
    return jsonify({"ok": True, "allow": allow})


@api_bp.get("/api/terminal/<int:hid>/files/raw")
def api_terminal_file_raw(hid):
    """读取完整文本内容（编辑用）；上限由 config.terminal.max_file_bytes 决定。"""
    own_host_or_404(hid)
    host = db.get_host(hid, include_secrets=True)
    max_file, _preview, _log_tail = _term_limits()
    sftp = None
    try:
        client = ssh_runner.get_cached_client(host)
        sftp = client.open_sftp()
        home, target = _term_resolve_path(client, sftp, request.args.get("path", ""))
        st = sftp.stat(target)
        if stat_is_dir(st):
            return _fail("这是一个目录", 400)
        if int(st.st_size or 0) > max_file:
            return _fail(f"文件超过 {_fmt_size(max_file)}，请在命令行里编辑", 413)
        with sftp.open(target, "rb") as fh:
            data = fh.read()
        return jsonify({"ok": True, "text": data.decode("utf-8", "replace"),
                        "path": target, "size": len(data)})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    finally:
        if sftp:
            try:
                sftp.close()
            except Exception:
                pass


@api_bp.post("/api/terminal/<int:hid>/files/write")
def api_terminal_file_write(hid):
    """覆盖写入远程文本文件；必须先开启「允许改文件」。保留原权限位。"""
    own_host_or_404(hid)
    if not _term_write_allowed(hid):
        return _fail("文件操作已关闭，先开启再编辑", 403)
    host = db.get_host(hid, include_secrets=True)
    max_file, _preview, _log_tail = _term_limits()
    body = request.get_json(silent=True) or {}
    text = body.get("content")
    if not isinstance(text, str):
        return _fail("内容不合法", 400)
    data = text.encode("utf-8")
    if len(data) > max_file:
        return _fail(f"内容超过 {_fmt_size(max_file)}，请在命令行里编辑", 413)
    sftp = None
    try:
        client = ssh_runner.get_cached_client(host)
        sftp = client.open_sftp()
        home, target = _term_resolve_path(client, sftp, body.get("path", ""))
        st = sftp.stat(target)
        if stat_is_dir(st):
            return _fail("这是一个目录", 400)
        mode = int(getattr(st, "st_mode", 0) or 0) & 0o7777
        with sftp.open(target, "wb") as fh:
            fh.write(data)
        if mode:
            try:
                sftp.chmod(target, mode)
            except Exception:
                pass
        return jsonify({"ok": True, "path": target, "bytes": len(data), "mode": mode})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    finally:
        if sftp:
            try:
                sftp.close()
            except Exception:
                pass


@api_bp.post("/api/terminal/<int:hid>/files/rename")
def api_terminal_file_rename(hid):
    """重命名文件或目录；new_name 不含路径分隔符。"""
    own_host_or_404(hid)
    if not _term_write_allowed(hid):
        return _fail("文件操作已关闭，先开启再重命名", 403)
    host = db.get_host(hid, include_secrets=True)
    body = request.get_json(silent=True) or {}
    new_name = _term_safe_name(body.get("new_name"))
    if not new_name:
        return _fail("新文件名不合法", 400)
    sftp = None
    try:
        client = ssh_runner.get_cached_client(host)
        sftp = client.open_sftp()
        home, target = _term_resolve_path(client, sftp, body.get("path", ""))
        import posixpath
        dest = posixpath.join(posixpath.dirname(target), new_name)
        if dest == target:
            return jsonify({"ok": True, "path": dest})
        sftp.rename(target, dest)
        return jsonify({"ok": True, "path": dest})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    finally:
        if sftp:
            try:
                sftp.close()
            except Exception:
                pass


@api_bp.delete("/api/terminal/<int:hid>/files")
def api_terminal_file_delete(hid):
    """删除文件或空目录（目录需 recursive=true 才递归）。"""
    own_host_or_404(hid)
    if not _term_write_allowed(hid):
        return _fail("文件操作已关闭，先开启再删除", 403)
    host = db.get_host(hid, include_secrets=True)
    subdir = request.args.get("path", "")
    recursive = request.args.get("recursive", "0") in ("1", "true", "yes")
    sftp = None
    try:
        client = ssh_runner.get_cached_client(host)
        sftp = client.open_sftp()
        home, target = _term_resolve_path(client, sftp, subdir)
        if target == home or target.rstrip("/") == home.rstrip("/"):
            return _fail("不能删除主目录本身", 400)
        st = sftp.stat(target)
        if stat_is_dir(st):
            if recursive:
                import shlex
                ssh_runner.run(client, "rm -rf -- " + shlex.quote(target), timeout=20)
            else:
                sftp.rmdir(target)
        else:
            sftp.remove(target)
        return jsonify({"ok": True})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    finally:
        if sftp:
            try:
                sftp.close()
            except Exception:
                pass


@api_bp.post("/api/terminal/<int:hid>/processes/kill")
def api_terminal_process_kill(hid):
    """终止远程进程；要求确认 PID 与真实 PID 一致，防误杀。"""
    own_host_or_404(hid)
    host = db.get_host(hid, include_secrets=True)
    body = request.get_json(silent=True) or {}
    pid = str(body.get("pid", "")).strip()
    confirm = str(body.get("confirm", "")).strip()
    if not pid.isdigit() or confirm != pid:
        return _fail("PID 确认不一致", 409)
    try:
        client = ssh_runner.get_cached_client(host)
        code, out, err = ssh_runner.run(client, "kill -TERM " + pid, timeout=10)
        if code != 0:
            return _fail((err or "终止失败").strip(), 502)
        return jsonify({"ok": True, "pid": pid})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)


@api_bp.post("/api/hosts")
def api_add_host():
    d = request.get_json(force=True)
    for k in ("name", "host", "username"):
        if not (d.get(k) or "").strip():
            return jsonify({"error": f"{k} 不能为空"}), 400
    if d.get("auth_type") == "key" and not d.get("key_path"):
        return jsonify({"error": "使用密钥登录需要填写私钥路径"}), 400
    if d.get("auth_type") != "key" and not d.get("password"):
        return jsonify({"error": "使用密码登录需要填写密码"}), 400
    try:
        price = float(d.get("gpu_price_per_hour") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "GPU 单价需为数字"}), 400
    if price < 0:
        return jsonify({"error": "GPU 单价不能为负"}), 400
    hid = db.add_host(d)
    return jsonify({"id": hid})


@api_bp.delete("/api/hosts/<int:hid>")
def api_del_host(hid):
    own_host_or_404(hid)
    db.delete_host(hid)
    return jsonify({"ok": True})


@api_bp.post("/api/hosts/<int:hid>/price")
def api_host_price(hid):
    """F14：设置单卡单价，成本核算的输入。"""
    own_host_or_404(hid)
    d = request.get_json(force=True) or {}
    if not db.set_host_price(hid, d.get("price")):
        return jsonify({"error": "单价需为不小于 0 的数字"}), 400
    return jsonify({"ok": True, "price": float(d.get("price"))})


@api_bp.post("/api/hosts/<int:hid>/test")
def api_test_host(hid):
    own_host_or_404(hid)
    host = db.get_host(hid, include_secrets=True)
    try:
        info = ssh_runner.test_connection(host)
        return jsonify({"ok": True, "info": info})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)


# ---------------- GitHub 集成 ----------------
def _github_public(row):
    """脱敏后的配置，Token 明文永不返回前端。"""
    return {
        "id": row["id"],
        "repo_full_name": row["repo_full_name"],
        "token_hint": row["token_hint"] or "",
        "default_branch": row["default_branch"] or "main",
        "provider": row.get("provider") or "github",
    }


@api_bp.get("/api/github/configs")
def api_github_configs():
    return jsonify([_github_public(r) for r in db.list_git_remotes()])


@api_bp.post("/api/github/configs")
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


@api_bp.post("/api/github/test")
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


@api_bp.delete("/api/github/configs/<int:rid>")
def api_github_delete_config(rid):
    if not db.get_git_remote(rid):
        return jsonify({"error": "配置不存在"}), 404
    db.delete_git_remote(rid)
    return jsonify({"ok": True})


@api_bp.post("/api/experiments/<int:eid>/push")
def api_experiment_push(eid):
    own_exp_or_404(eid, "write")
    d = request.get_json(force=True) or {}
    rid = d.get("config_id")
    repo = str(d.get("repo_full_name") or "").strip()
    branch = str(d.get("default_branch") or "main").strip() or "main"
    token = str(d.get("token") or "").strip()

    row = db.get_git_remote(rid) if rid else None
    if not row and repo:
        row = db.get_git_remote_by_repo(repo)
    if not row:
        return jsonify({"error": "请先在设置页配置 GitHub 仓库"}), 400

    repo = row["repo_full_name"]
    branch = branch or row["default_branch"] or "main"
    if token:
        plain = token
    else:
        plain = crypto.decrypt(row["token_enc"])
    if not plain:
        return jsonify({"error": "Token 解密失败，请重新配置"}), 400

    runs = db.list_runs(eid)
    run = next((r for r in runs if str(r.get("id")) == str(d.get("run_id"))), None) if d.get("run_id") else None
    run = run or next((r for r in runs if r.get("git_sha")), None)
    if not run or not run.get("git_sha"):
        return jsonify({"error": "该实验还没有代码快照，请先运行一次实验"}), 400

    warnings = gitlineage.scan_workspace(eid)
    if warnings and not d.get("ack_sensitive"):
        return jsonify({"error": "代码中疑似包含敏感信息，请确认后再推送",
                        "warnings": warnings, "need_ack": True}), 200

    try:
        gitlineage.validate_branch(branch)
        sha = gitlineage.push_snapshot(eid, repo, plain, branch)
    except (RuntimeError, ValueError) as e:
        db.add_audit(eid, "git", "push_failed",
                     {"repo": repo, "branch": branch, "error": str(e)})
        return jsonify({"error": str(e)}), 500

    url = gitlineage.remote_commit_url(repo, sha)
    db.update_run(run["id"], remote_url=url, remote_sha=sha)
    db.add_audit(eid, "git", "push",
                 {"repo": repo, "branch": branch, "sha": sha, "url": url},
                 decision="已推送到 GitHub", run_id=run["id"])
    bus.note(eid, f"代码快照已推送到 GitHub：{repo}", "info", run["id"])
    return jsonify({"ok": True, "sha": sha, "url": url, "repo": repo,
                    "warnings": warnings})


# ---------------- 分享链接增强 ----------------
def _share_public(row):
    return {"id": row["id"], "token": row["token"],
            "url": "/observe/" + row["token"],
            "kind": "project" if row.get("project_id") else "experiment",
            "project_id": row.get("project_id") or 0,
            "has_password": bool(row["password_hash"]),
            "expires_at": row["expires_at"], "max_views": row["max_views"],
            "views": row["views"], "redact": bool(row["redact"]),
            "revoked": bool(row["revoked"]), "created_at": row["created_at"]}


def _share_params(d):
    try:
        ttl_hours = float(d.get("ttl_hours")) if d.get("ttl_hours") not in (None, "") else 168
        if ttl_hours <= 0 or ttl_hours > 24 * 365:
            raise ValueError("有效期需在 0～8760 小时之间")
    except (TypeError, ValueError):
        raise ValueError("有效期需在 0～8760 小时之间")
    try:
        max_views = int(d.get("max_views") or 0)
        if max_views < 0 or max_views > 100000:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("访问次数无效")
    password = str(d.get("password") or "")
    salt = secrets.token_hex(8) if password else ""
    return {
        "password_hash": auth.hash_share_password(password, salt) if password else "",
        "salt": salt,
        "expires_at": time.time() + ttl_hours * 3600,
        "max_views": max_views,
        "redact": 1 if d.get("redact") else 0,
        "ttl_hours": ttl_hours,
        "password": bool(password),
    }


@api_bp.get("/api/experiments/<int:eid>/shares")
def api_list_shares(eid):
    own_exp_or_404(eid, "share")
    return jsonify([_share_public(s) for s in db.list_share_links(eid)])


@api_bp.post("/api/experiments/<int:eid>/shares")
def api_create_share(eid):
    own_exp_or_404(eid, "share")
    d = request.get_json(force=True) or {}
    try:
        p = _share_params(d)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    token = auth.make_share_token()
    db.add_share_link(token, eid, password_hash=p["password_hash"], salt=p["salt"],
                      expires_at=p["expires_at"], max_views=p["max_views"],
                      redact=p["redact"])
    db.add_audit(eid, "share", "创建分享链接",
                 {"ttl_hours": p["ttl_hours"], "password": p["password"],
                  "max_views": p["max_views"], "redact": bool(p["redact"])})
    return jsonify({"ok": True, "share": _share_public(db.get_share_link(token))})


@api_bp.get("/api/projects/<int:pid>/shares")
def api_list_project_shares(pid):
    own_project_or_404(pid, "share")
    return jsonify([_share_public(s) for s in db.list_project_share_links(pid)])


@api_bp.post("/api/projects/<int:pid>/shares")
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


@api_bp.delete("/api/shares/<int:sid>")
def api_revoke_share(sid):
    row = db.q1("SELECT * FROM share_links WHERE id=?", (sid,))
    if not row:
        return jsonify({"error": "分享链接不存在"}), 404
    if row.get("project_id"):
        own_project_or_404(row["project_id"], "share")
        db.revoke_share_link(sid)
        return jsonify({"ok": True})
    own_exp_or_404(row["experiment_id"], "share")
    db.revoke_share_link(sid)
    db.add_audit(row["experiment_id"], "share", "撤销分享链接", {"id": sid})
    return jsonify({"ok": True})


@api_bp.post("/api/share/<token>/comment")
def api_share_comment(token):
    """访客批注：凭分享 token 写入，无需登录。"""
    share = db.get_share_link(token)
    if not share or share["revoked"]:
        return jsonify({"error": "链接无效"}), 404
    if share.get("project_id"):
        return jsonify({"error": "项目视图暂不支持访客批注，请使用单实验分享链接"}), 400
    if share["expires_at"] and share["expires_at"] < time.time():
        return jsonify({"error": "链接已过期"}), 410
    if share["max_views"] and share["views"] >= share["max_views"]:
        return jsonify({"error": "访问次数已用完"}), 410
    pwd_state = _share_pwd_state(share, request.args.get("p", ""))
    if pwd_state == "locked":
        return jsonify({"error": "密码错误次数过多，锁定 10 分钟"}), 429
    if pwd_state != "ok":
        return jsonify({"error": "访问密码错误"}), 403
    # T5：同一 IP + 同一分享链接，1 分钟最多 10 条批注
    wait = _rate_hit(_rate_key("share_comment", share["id"]), 10, 60)
    if wait:
        return _too_many(wait, "批注太频繁")
    d = request.get_json(force=True) or {}
    content = str(d.get("content") or "").strip()
    if not content or len(content) > 2000:
        return jsonify({"error": "批注内容需为 1～2000 字"}), 400
    visitor = str(d.get("visitor") or "").strip()[:60] or "访客"
    with config.as_user(share["user_id"]):
        cid = db.add_share_comment(share["id"], share["experiment_id"],
                                   content, visitor=visitor)
        db.add_audit(share["experiment_id"], "share", "访客批注",
                     {"comment_id": cid, "visitor": visitor, "content": content},
                     decision="外部来源")
    return jsonify({"ok": True, "id": cid})


# ---------------- 设置 ----------------

@api_bp.post("/api/client-error")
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
        app.logger.warning("[client-error] %s %s", msg, detail.get("url"))
    return jsonify({"ok": True})


@api_bp.get("/api/settings")
def api_get_settings():
    cfg = config.load_config()
    out = json.loads(json.dumps(cfg))
    out["llm"]["api_key"] = config.mask_secret(out["llm"]["api_key"])
    if out.get("kaka"):
        out["kaka"]["api_key"] = config.mask_secret(out["kaka"].get("api_key", ""))
    if out.get("storage"):
        out["storage"]["password"] = config.mask_secret(out["storage"].get("password", ""))
    return jsonify(out)


@api_bp.post("/api/settings")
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
        key = (llm_d.get("api_key") or "").strip()
        if key and "*" not in key:
            patch["llm"]["api_key"] = key
        elif not key:
            patch["llm"]["api_key"] = cur.get("api_key", "")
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
    config.save_user_config(g._auth_user["id"], patch)
    return jsonify({"ok": True, "llm_configured": llm.is_configured(),
                    "kaka_ready": kaka._llm_ready()})


@api_bp.get("/api/settings/storage")
def api_get_storage_settings():
    """读取系统级存储配置（管理员）。密码脱敏，不返回明文。"""
    if not _require_admin():
        return jsonify({"error": "仅管理员可查看数据库配置"}), 403
    st = config.load_global_config().get("storage") or {}
    out = dict(st)
    out["password"] = config.mask_secret(out.get("password", ""))
    return jsonify(out)


@api_bp.post("/api/settings/storage")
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


@api_bp.get("/api/settings/mail")
def api_get_mail_settings():
    """读取系统级邮件配置（管理员）。密码脱敏。"""
    if not _require_admin():
        return jsonify({"error": "仅管理员可查看邮件配置"}), 403
    m = config.load_global_config().get("mail") or {}
    out = dict(m)
    out["password"] = config.mask_secret(out.get("password", ""))
    return jsonify(out)


@api_bp.post("/api/settings/mail")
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


@api_bp.post("/api/settings/mail/test")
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


@api_bp.post("/api/notify/test")
def api_test_notify():
    d = request.get_json(force=True) or {}
    url = str(d.get("webhook_url") or "").strip()
    if not url:
        cfg = config.load_config().get("notify") or {}
        url = cfg.get("webhook_url", "")
    if not url:
        return jsonify({"ok": False, "error": "请先填写 Webhook 地址"}), 400
    try:
        from core import notify
        payload = notify._payload("finished", "测试通知", "这是一条来自科研实验助手的测试消息。", "")
        r = requests.post(url, json=payload, timeout=8)
        if r.status_code >= 400:
            return _fail(f"Webhook 返回 HTTP {r.status_code}", 502)
        return jsonify({"ok": True})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)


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


@api_bp.get("/api/llm/presets")
def api_llm_presets():
    """模型厂商预设：设置页下拉、地址回显、本地服务一键填入都以此为准。"""
    cur = config.load_config().get("llm") or {}
    current = cur.get("provider") or presets.guess_provider(cur.get("base_url"))
    return jsonify({"providers": presets.PROVIDERS,
                    "local_services": presets.LOCAL_SERVICES,
                    "current": current})


@api_bp.post("/api/llm/test")
def api_test_llm():
    try:
        r = llm.chat([{"role": "user", "content": "只回复两个字：可用"}], max_tokens=16,
                     temperature=0, fast=True)
        return jsonify({"ok": True, "reply": r.strip()[:50]})
    except Exception as e:
        msg = crypto.redact(str(e))
        return _fail(msg + _llm_error_hint(msg), 502)


@api_bp.post("/api/kaka/ask")
def api_kaka_global_ask():
    """全局卡卡入口：可问任何问题，实验信息只作轻量参考。"""
    d = request.get_json(force=True) or {}
    return jsonify(kaka.ask_global(g._auth_user["id"], d.get("question")))


@api_bp.post("/api/kaka/chat")
def api_kaka_chat():
    d = request.get_json(force=True) or {}
    return jsonify(kaka.chat(g._auth_user["id"], d.get("message"), d.get("scope") or "global",
                             conversation_id=d.get("conversation_id"),
                             skill_keys=d.get("skill_keys"),
                             extra_context=d.get("context")))


@api_bp.get("/api/kaka/history")
def api_kaka_history():
    scope = request.args.get("scope") or "global"
    conv = request.args.get("conversation_id") or None
    return jsonify({"items": kaka.history(g._auth_user["id"], scope,
                                          limit=int(request.args.get("limit") or 50),
                                          conversation_id=int(conv) if conv else None),
                    "conversation_id": int(conv) if conv else None})


@api_bp.delete("/api/kaka/history")
def api_kaka_history_clear():
    scope = request.args.get("scope") or "global"
    return jsonify(kaka.clear_history(g._auth_user["id"], scope))


@api_bp.post("/api/kaka/test")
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


# ---------------- 55 卡卡技能配置 ----------------
@api_bp.get("/api/kaka/skills")
def api_kaka_skills():
    from core import kaka_advanced as ka
    return jsonify({"items": ka.market_list(uid=g._auth_user["id"]),
                    "installed": ka.installed_skills(uid=g._auth_user["id"])})


@api_bp.post("/api/kaka/skills/install")
def api_kaka_skill_install():
    from core import kaka_advanced as ka
    d = request.get_json(force=True) or {}
    r = ka.install_skill(d.get("skill_key"), d.get("config"), uid=g._auth_user["id"])
    return jsonify(r), (200 if r.get("ok") else 400)


@api_bp.post("/api/kaka/skills/set")
def api_kaka_skill_set():
    from core import kaka_advanced as ka
    d = request.get_json(force=True) or {}
    r = ka.set_skill(d.get("skill_key"), d.get("enabled"), d.get("config"), uid=g._auth_user["id"])
    return jsonify(r), (200 if r.get("ok") else 400)


@api_bp.delete("/api/kaka/skills/<skill_key>")
def api_kaka_skill_remove(skill_key):
    from core import kaka_advanced as ka
    return jsonify(ka.uninstall_skill(skill_key, uid=g._auth_user["id"]))


@api_bp.get("/api/kaka/skills/hub/search")
def api_kaka_skill_hub_search():
    """搜索 / 浏览 ClawHub（OpenClaw 官方技能市场）。q 为空时按 sort 取热门。"""
    from core import kaka_hub
    q = (request.args.get("q") or "").strip()
    sort = (request.args.get("sort") or "trending").strip()
    limit = min(50, max(1, int(request.args.get("limit") or 12)))
    r = kaka_hub.search(q=q, sort=sort, limit=limit)
    return jsonify(r), (200 if r.get("ok") else 502)


@api_bp.get("/api/kaka/skills/hub/detail")
def api_kaka_skill_hub_detail():
    from core import kaka_hub
    r = kaka_hub.detail(request.args.get("owner") or "", (request.args.get("slug") or "").strip())
    return jsonify(r), (200 if r.get("ok") else 400)


@api_bp.post("/api/kaka/skills/hub/install")
def api_kaka_skill_hub_install():
    """从 ClawHub 导入技能说明为卡卡技能；只导入文本，不执行安装脚本。"""
    from core import kaka_hub
    d = request.get_json(force=True) or {}
    r = kaka_hub.install(d.get("ref"), uid=g._auth_user["id"])
    return jsonify(r), (200 if r.get("ok") else 400)


# ---------------- 56 RSI 自进化 ----------------
@api_bp.get("/api/kaka/rsi/config")
def api_rsi_config():
    from core import kaka_advanced as ka
    out = ka.rsi_config(uid=g._auth_user["id"])
    out["applied"] = ka.applied_rules(uid=g._auth_user["id"])
    return jsonify(out)


@api_bp.post("/api/kaka/rsi/config")
def api_rsi_config_save():
    from core import kaka_advanced as ka
    return jsonify(ka.set_rsi_config(request.get_json(force=True) or {}, uid=g._auth_user["id"]))


@api_bp.get("/api/kaka/rsi/proposals")
def api_rsi_proposals():
    from core import kaka_advanced as ka
    return jsonify({"items": ka.list_proposals(status=request.args.get("status") or None,
                                               uid=g._auth_user["id"])})


@api_bp.post("/api/kaka/rsi/generate")
def api_rsi_generate():
    from core import kaka_advanced as ka
    return jsonify(ka.generate_proposals(uid=g._auth_user["id"]))


@api_bp.post("/api/kaka/rsi/decide")
def api_rsi_decide():
    from core import kaka_advanced as ka
    d = request.get_json(force=True) or {}
    r = ka.decide_proposal(d.get("id"), d.get("decision"), uid=g._auth_user["id"])
    return jsonify(r), (200 if r.get("ok") else 400)


@api_bp.get("/api/kaka/rsi/experiences")
def api_rsi_experiences():
    from core import db
    return jsonify({"items": db.list_rsi_experiences(uid=g._auth_user["id"],
                                                     limit=int(request.args.get("limit") or 50))})


@api_bp.post("/api/kaka/message/<int:mid>/feedback")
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


# ---------------- 57 上下文可视化 ----------------
@api_bp.get("/api/kaka/message/<int:mid>/context")
def api_kaka_message_context(mid):
    from core import db
    m = db.get_kaka_message(mid, uid=g._auth_user["id"])
    if not m:
        return jsonify({"error": "消息不存在或无权限"}), 404
    return jsonify({"context": m.get("context") or {}, "meta": m.get("meta") or {}})


@api_bp.get("/api/kaka/context-usage")
def api_kaka_context_usage():
    from core import context_usage as cu
    scope = (request.args.get("scope") or "global").strip() or "global"
    cid = request.args.get("conversation_id") or None
    return jsonify(cu.current_usage(g._auth_user["id"], scope=scope,
                                    conversation_id=int(cid) if cid and cid.isdigit() else None))


# ---------------- 58 SuperAgent 会话管理 ----------------
@api_bp.get("/api/kaka/conversations")
def api_kaka_conversations():
    from core import kaka_advanced as ka
    days = int(request.args.get("days") or 7)
    status = (request.args.get("status") or "").strip() or None
    return jsonify({"items": ka.recent_conversations(
        uid=g._auth_user["id"], days=days, status=status)})


@api_bp.post("/api/kaka/conversations/<int:cid>/archive")
def api_kaka_conversation_archive(cid):
    from core import kaka_advanced as ka
    return jsonify(ka.archive_conversation(cid, uid=g._auth_user["id"]))


@api_bp.post("/api/kaka/conversations/<int:cid>/trash")
def api_kaka_conversation_trash(cid):
    from core import kaka_advanced as ka
    return jsonify(ka.trash_conversation(cid, uid=g._auth_user["id"]))


@api_bp.post("/api/kaka/conversations/<int:cid>/restore")
def api_kaka_conversation_restore(cid):
    from core import kaka_advanced as ka
    return jsonify(ka.restore_conversation(cid, uid=g._auth_user["id"]))


@api_bp.delete("/api/kaka/conversations/<int:cid>")
def api_kaka_conversation_delete(cid):
    from core import kaka_advanced as ka
    r = ka.delete_conversation(cid, uid=g._auth_user["id"])
    if not r.get("ok"):
        return jsonify(r), 404
    return jsonify(r)


# ---------------- AI 可信 / 评测 / 工具沙箱 ----------------

@api_bp.get("/api/ai/eval")
def api_ai_eval_status():
    uid = g._auth_user["id"]
    return jsonify({
        "cases": len(db.list_ai_eval_cases(uid=uid)),
        "runs": ai_eval.latest(uid=uid, limit=10),
    })


@api_bp.post("/api/ai/eval/run")
def api_ai_eval_run():
    uid = g._auth_user["id"]
    return jsonify(ai_eval.run(uid=uid))


@api_bp.get("/api/ai/tools")
def api_ai_tools_list():
    return jsonify({"tools": ai_tools.describe()})


@api_bp.post("/api/ai/tools/call")
def api_ai_tools_call():
    d = request.get_json(force=True) or {}
    name = str(d.get("tool") or "")
    result = ai_tools.call(
        g._auth_user["id"], name,
        args=d.get("args") or {}, confirm=bool(d.get("confirm")))
    return jsonify(result), (200 if result.get("ok") or result.get("needs_confirm") else 400)


@api_bp.get("/api/ai/tools/audit")
def api_ai_tools_audit():
    return jsonify({"items": db.list_ai_tool_audit(uid=g._auth_user["id"], limit=50)})


# ---------------- 卡卡智能体：实验副驾 / 项目群聊 / 数据集 ----------------
@api_bp.get("/api/experiments/<int:eid>/kaka")
def api_kaka_workspace(eid):
    own_exp_or_404(eid)
    ws = kaka.workspace(eid, uid=g._auth_user["id"])
    if not ws:
        abort(404)
    return jsonify(ws)


@api_bp.post("/api/experiments/<int:eid>/kaka/ask")
def api_kaka_ask(eid):
    own_exp_or_404(eid)
    d = request.get_json(force=True) or {}
    return jsonify(kaka.ask(g._auth_user["id"], d.get("question"), eid=eid))


@api_bp.post("/api/experiments/<int:eid>/kaka/prepare")
def api_kaka_prepare(eid):
    own_exp_or_404(eid, "write")
    d = request.get_json(force=True) or {}
    feedback = str(d.get("feedback") or "")[:2000]
    result = kaka.prepare_script(eid, uid=g._auth_user["id"], feedback=feedback)
    if result.get("error"):
        return jsonify(result), 403
    # 复用现有生成任务：方案未就绪时先写方案，再写脚本
    if "plan" in result["steps"]:
        bg(eid, "plan", _job_plan, feedback or None)
    bg(eid, "code", _job_code, feedback or None)
    return jsonify(result)


@api_bp.post("/api/experiments/<int:eid>/kaka/summarize")
def api_kaka_summarize(eid):
    own_exp_or_404(eid, "write")
    d = request.get_json(force=True) or {}
    rid = int(d.get("run_id") or 0) or None
    result = kaka.summarize_result(eid, rid, uid=g._auth_user["id"])
    return jsonify(result), (200 if result.get("ok") else 400)


@api_bp.get("/api/projects/<int:pid>/messages")
def api_project_messages(pid):
    own_project_or_404(pid)
    return jsonify({"items": db.list_project_messages(pid, uid=g._auth_user["id"],
                                                      limit=int(request.args.get("limit") or 100))})


@api_bp.post("/api/projects/<int:pid>/messages")
def api_project_message_add(pid):
    own_project_or_404(pid, "write")
    d = request.get_json(force=True) or {}
    content = str(d.get("content") or "").strip()
    if not content:
        return jsonify({"error": "消息不能为空"}), 400
    mid = db.add_project_message(pid, "user", content[:2000],
                                 {"exp_id": int(d.get("exp_id") or 0)}, uid=g._auth_user["id"])
    return jsonify({"ok": True, "id": mid})


@api_bp.post("/api/projects/<int:pid>/kaka/ask")
def api_project_kaka_ask(pid):
    own_project_or_404(pid)
    d = request.get_json(force=True) or {}
    eid = int(d.get("experiment_id") or 0) or None
    result = kaka.ask(g._auth_user["id"], d.get("question"), eid=eid, pid=pid)
    db.add_project_message(pid, "kaka", str(result.get("answer") or "")[:2000],
                           {"tier": result.get("tier"), "experiment_id": eid},
                           uid=g._auth_user["id"])
    return jsonify(result)


@api_bp.get("/api/projects/<int:pid>/datasets")
def api_project_datasets(pid):
    own_project_or_404(pid)
    return jsonify({"items": db.list_project_datasets(pid, uid=g._auth_user["id"])})


@api_bp.post("/api/projects/<int:pid>/datasets")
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


@api_bp.post("/api/projects/<int:pid>/datasets/<int:did>/stats")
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


@api_bp.get("/api/projects/<int:pid>/datasets/diff")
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


@api_bp.post("/api/projects/<int:pid>/datasets/collect")
def api_project_datasets_collect(pid):
    own_project_or_404(pid, "write")
    d = request.get_json(force=True) or {}
    result = kaka.collect_datasets(
        pid, d.get("query"), d.get("papers"), uid=g._auth_user["id"],
        year_from=int(d.get("year_from") or 0) or None,
        year_to=int(d.get("year_to") or 0) or None)
    return jsonify(result), (200 if result.get("ok") else 403)


@api_bp.post("/api/projects/<int:pid>/datasets/adopt")
def api_project_datasets_adopt(pid):
    own_project_or_404(pid, "write")
    d = request.get_json(force=True) or {}
    return jsonify(kaka.adopt_datasets(pid, d.get("candidates"), uid=g._auth_user["id"]))


@api_bp.put("/api/projects/<int:pid>/datasets/<int:did>")
def api_project_dataset_update(pid, did):
    own_project_or_404(pid, "write")
    d = request.get_json(force=True) or {}
    allowed = {k: d[k] for k in ("name", "version", "paper", "evidence", "url", "url_type",
                                 "license", "status") if k in d}
    if not db.update_project_dataset(did, pid, allowed, uid=g._auth_user["id"]):
        return jsonify({"error": "没有可更新的字段或数据集不存在"}), 400
    return jsonify({"ok": True})


@api_bp.delete("/api/projects/<int:pid>/datasets/<int:did>")
def api_project_dataset_delete(pid, did):
    own_project_or_404(pid, "write")
    db.delete_project_dataset(did, pid, uid=g._auth_user["id"])
    return jsonify({"ok": True})


# ---------------- 59 项目 GPU 资源与排程 ----------------
@api_bp.get("/api/projects/<int:pid>/gpu/resources")
def api_project_gpu_resources(pid):
    own_project_or_404(pid)
    return jsonify({
        "items": db.list_project_gpu_resources(pid, uid=g._auth_user["id"]),
        "hosts": db.list_project_hosts(pid),
        "members": db.list_project_members(pid),
        "idle": db.gpu_idle_candidates(pid),
    })


@api_bp.post("/api/projects/<int:pid>/gpu/resources")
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


@api_bp.put("/api/projects/<int:pid>/gpu/resources/<int:rid>")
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


@api_bp.delete("/api/projects/<int:pid>/gpu/resources/<int:rid>")
def api_project_gpu_resource_delete(pid, rid):
    own_project_or_404(pid, "write")
    if not db.delete_project_gpu_resource(rid, pid, uid=g._auth_user["id"]):
        return jsonify({"error": "还有排队或使用中的日程，不能删除"}), 400
    return jsonify({"ok": True})


@api_bp.get("/api/projects/<int:pid>/gpu/schedule")
def api_project_gpu_schedule(pid):
    own_project_or_404(pid)
    return jsonify({"items": db.list_project_gpu_reservations(pid, uid=g._auth_user["id"])})


@api_bp.post("/api/projects/<int:pid>/gpu/schedule")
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


@api_bp.put("/api/projects/<int:pid>/gpu/schedule/<int:sid>")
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


@api_bp.delete("/api/projects/<int:pid>/gpu/schedule/<int:sid>")
def api_project_gpu_schedule_cancel(pid, sid):
    own_project_or_404(pid, "write")
    db.cancel_project_gpu_reservation(sid, pid, uid=g._auth_user["id"])
    return jsonify({"ok": True})


@api_bp.post("/api/projects/<int:pid>/reservation-settings")
def api_project_reservation_settings(pid):
    """F13：项目级「预约到点自动启动」开关。"""
    own_project_or_404(pid, "write")
    d = request.get_json(silent=True) or {}
    on = bool(d.get("auto_start"))
    db.set_project_auto_start(pid, on)
    db.add_audit(pid, "gpu", "调整预约自动启动", {"auto_start": on},
                 decision="开启" if on else "关闭")
    return jsonify({"ok": True, "auto_start": on})


@api_bp.post("/api/projects/<int:pid>/gpu/remind")
def api_project_gpu_remind(pid):
    own_project_or_404(pid, "write")
    from core import kaka
    sent = kaka.notify_idle_gpu(pid, uid=g._auth_user["id"])
    return jsonify({"ok": True, "sent": sent})


# ---------------- 62 项目级用量与成本 ----------------

@api_bp.get("/api/projects/<int:pid>/usage")
def api_project_usage(pid):
    own_project_or_404(pid)
    month = (request.args.get("month") or "").strip() or None
    return jsonify(db.project_usage(pid, month))


# ---------------- 61 全组人员目录与项目矩阵 ----------------

@api_bp.get("/api/people/directory")
def api_people_directory():
    items = db.people_directory(uid=g._auth_user["id"])
    if g._auth_user.get("role") != "admin":
        for it in items:
            it["email"] = ""
    return jsonify({"items": items})


@api_bp.get("/api/people/matrix")
def api_people_matrix():
    return jsonify(db.user_project_matrix(uid=g._auth_user["id"]))


# ---------------- 63 邀请链接与加入申请 ----------------

@api_bp.get("/api/projects/<int:pid>/invites")
def api_project_invites(pid):
    own_project_or_404(pid, "manage")
    items = db.list_project_invites(pid, uid=g._auth_user["id"])
    for it in items:
        it["url"] = "/invite/%s" % it["token"]
    return jsonify({"items": items,
                    "requests": db.list_join_requests(pid, uid=g._auth_user["id"])})


@api_bp.post("/api/projects/<int:pid>/invites")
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


@api_bp.delete("/api/projects/<int:pid>/invites/<int:iid>")
def api_project_invite_revoke(pid, iid):
    own_project_or_404(pid, "manage")
    db.revoke_project_invite(iid, pid, uid=g._auth_user["id"])
    db.add_audit(0, "project", "撤销邀请链接",
                 {"project_id": int(pid), "invite_id": int(iid)}, uid=g._auth_user["id"])
    return jsonify({"ok": True})


@api_bp.post("/api/projects/<int:pid>/join-requests/<int:rid>")
def api_join_request_decide(pid, rid):
    own_project_or_404(pid, "manage")
    d = request.get_json(silent=True) or {}
    if not db.decide_join_request(rid, pid, bool(d.get("approve")), uid=g._auth_user["id"]):
        return jsonify({"error": "申请不存在或已处理"}), 400
    return jsonify({"ok": True,
                    "requests": db.list_join_requests(pid, uid=g._auth_user["id"]),
                    "members": db.list_project_members(pid)})


@api_bp.post("/api/invites/<token>/apply")
def api_invite_apply(token):
    d = request.get_json(silent=True) or {}
    res = db.apply_project_join(token, d.get("message") or "", uid=g._auth_user["id"])
    if not res:
        return jsonify({"error": "链接已失效或项目已归档"}), 404
    if res.get("status") == "wrong_invitee":
        return jsonify({"error": "这份邀请不是发给你的，请让受邀人本人打开"}), 403
    db.add_audit(0, "project", "提交加入申请",
                 {"project_id": res["project_id"], "via": "invite"}, uid=g._auth_user["id"])
    return jsonify({"ok": True, **res})


# ---------------- 用户管理（管理员） ----------------

def _require_admin():
    u = auth.current_user()
    return u and u["role"] == "admin"


@api_bp.post("/api/users")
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


@api_bp.delete("/api/users/<int:uid>")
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


def _admin_overview_with_budget(days=14):
    """运营看板数据 + E7 月度预算。

    页面首屏与 JSON 接口共用同一份结构：前端 `renderAlerts()` 首屏就靠
    `window.__ADMIN__.budget` 画警示带，只在接口里拼 budget 会导致
    「打开页面看不到、点一次刷新才出现」。
    """
    data = db.admin_overview(days)
    try:
        limit = float((config.load_config().get("limits") or {}).get("monthly_cost") or 0)
    except (TypeError, ValueError):
        limit = 0.0
    usage = db.platform_usage()
    cost = float(usage.get("cost") or 0)
    data["budget"] = {
        "month": usage.get("month") or "",
        "limit": round(limit, 4),
        "cost": round(cost, 4),
        "llm_cost": float(usage.get("llm_cost") or 0),
        "gpu_cost": float(usage.get("gpu_cost") or 0),
        "pct": round(cost * 100 / limit, 1) if limit > 0 else 0,
        "over": bool(limit > 0 and cost >= limit),
        "warn": bool(limit > 0 and cost >= limit * 0.8),
    }
    return data


@api_bp.get("/api/admin/overview")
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


@api_bp.get("/api/admin/audit")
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


@api_bp.post("/api/users/<int:uid>/password")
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


@api_bp.post("/api/users/me/token")
def api_my_token():
    """当前用户（含普通成员）自行签发 CLI token。"""
    u = auth.current_user()
    return jsonify({"token": auth.issue_token(u["id"])})


@api_bp.post("/api/users/me/password")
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


@api_bp.get("/api/profile")
def api_get_profile():
    u = auth.current_user()
    return jsonify(db.get_profile(u["id"]))


@api_bp.post("/api/profile")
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


_AVATAR_MAX_BYTES = 4 * 1024 * 1024
_AVATAR_ALLOWED = {"image/png", "image/jpeg", "image/webp"}


def _avatar_path(uid):
    return os.path.join(config.AVATAR_DIR, f"{int(uid)}.png")


def _avatar_url(uid, profile=None, token=""):
    """头像访问地址；带版本号以便上传后浏览器强制刷新。
    <img> 无法带 Bearer 头，token 链接访问时把 token 附到 query 供鉴权。"""
    profile = profile if profile is not None else db.get_profile(uid)
    if not profile.get("avatar"):
        return ""
    ver = int(profile.get("avatar_ver") or 0)
    url = f"/api/avatar/{int(uid)}?v={ver}"
    if token:
        url += "&token=" + quote(token)
    return url


@app.get("/api/avatar/<int:uid>")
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


@api_bp.post("/api/profile/avatar")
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


@api_bp.delete("/api/profile/avatar")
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


# ---------------- 注册 Blueprint ----------------
# ---------------- 功能层 F1–F12 API ----------------

# F2：复现包（代码快照 + 环境 + 数据版本 + 启动命令）
@api_bp.get("/api/runs/<int:rid>/repro")
def api_run_repro(rid):
    run = db.q1("SELECT * FROM runs WHERE id=?", (int(rid),))
    if not run:
        return _fail("运行记录不存在", 404)
    exp = own_exp_or_404(run["experiment_id"], "read")
    from core.integration import repro
    env_text = run["env_json"] or ""
    try:
        env = json.loads(run["env_json"] or "{}")
        if isinstance(env, dict):
            env_text = "\n".join(f"{k}: {v}" for k, v in env.items())
    except Exception:
        pass
    blob = repro.build_zip(run, exp, env_text=env_text)
    limit = int((config.load_config().get("repro") or {}).get("max_bytes") or 20 * 1024 * 1024)
    if len(blob) > limit:
        return _fail("复现包过大（%s），请先清理工作区大文件" % _fmt_size(len(blob)), 413)
    db.add_audit(exp["id"], "repro", "导出复现包",
                 {"run_id": rid, "bytes": len(blob)}, decision="已导出", run_id=rid)
    return Response(blob, mimetype="application/zip", headers={
        "Content-Disposition": 'attachment; filename="%s"' % repro.bundle_name(run, exp)})


# F15：复现包反向导入校验（绿/黄/红报告 + 重建环境脚本）
@api_bp.post("/api/repro/inspect")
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


# F3：把扫描矩阵结论写进项目群
@api_bp.post("/api/batch/share")
def api_batch_share():
    d = request.get_json(force=True) or {}
    ids = _ids_arg(d.get("ids"))
    if not ids:
        return _fail("请提供实验 id", 400)
    metric = str(d.get("metric") or "").strip()
    direction = "min" if d.get("direction") == "min" else "max"
    if not metric:
        return _fail("请指定对比指标", 400)
    rows = []
    for eid in ids:
        exp = own_exp_or_404(eid, "read")
        s = (stats_mod.experiment_stats(eid).get("metrics") or {}).get(metric) or {}
        val = s.get("mean")
        if val is None:
            continue
        params = json.loads(exp.get("plan_json") or "{}").get("parameter_grid") or {}
        rows.append({"id": eid, "title": exp["title"], "value": float(val),
                     "n": s.get("n"), "params": params})
    if not rows:
        return _fail("所选实验还没有 %s 的可用结果" % metric, 400)
    rows.sort(key=lambda r: r["value"], reverse=(direction == "max"))
    best = rows[0]
    param_text = "，".join(f"{k}={v}" for k, v in (best["params"] or {}).items()) or "无显式参数"
    text = ("扫描完成：%d 组，按 %s 取%s最优 → 「%s」%s = %.4g（n=%s）。%s" % (
        len(rows), metric, "最大" if direction == "max" else "最小",
        best["title"], metric, best["value"], best["n"] or "?", param_text))
    try:
        kaka._broadcast_for_exp(ids[0], "batch_result", text, uid=g._auth_user["id"])
    except Exception:
        pass
    db.add_audit(ids[0], "batch", "播报扫描结果",
                 {"best": best, "metric": metric, "rows": len(rows)}, decision="已播报")
    return jsonify({"ok": True, "best": best, "text": text, "rows": rows})


# F4：指标护栏 + 自动处置开关
@api_bp.get("/api/experiments/<int:eid>/guard")
def api_guard_get(eid):
    own_exp_or_404(eid, "read")
    return jsonify(db.list_guard_config(eid))


@api_bp.post("/api/experiments/<int:eid>/guard")
def api_guard_set(eid):
    own_exp_or_404(eid, "write")
    d = request.get_json(force=True) or {}
    raw = d.get("rules")
    if not isinstance(raw, list):
        return _fail("rules 必须是数组", 400)
    rules = []
    for r in raw[:10]:
        if not isinstance(r, dict):
            continue
        kind = r.get("type")
        metric = str(r.get("metric") or "").strip()[:60]
        if kind not in ("no_improve", "threshold", "nan") or not metric:
            continue
        row = {"type": kind, "metric": metric}
        if kind == "threshold":
            try:
                row["value"] = float(r.get("value"))
            except (TypeError, ValueError):
                continue
            row["cmp"] = r.get("cmp") if r.get("cmp") in (
                ">", ">=", "<", "<=", "==", "!=") else ">="
            try:
                row["steps"] = max(1, min(50, int(r.get("steps") or 1)))
            except (TypeError, ValueError):
                row["steps"] = 1
        else:
            try:
                row["steps"] = max(2, min(200, int(r.get("steps") or (
                    10 if kind == "no_improve" else 5))))
            except (TypeError, ValueError):
                row["steps"] = 10 if kind == "no_improve" else 5
            if kind == "no_improve":
                row["direction"] = "min" if r.get("direction") == "min" else "max"
                try:
                    row["tol"] = abs(float(r.get("tol") or 0))
                except (TypeError, ValueError):
                    row["tol"] = 0
        rules.append(row)
    auto = d.get("auto_heal")
    db.set_guard_config(eid, rules, None if auto is None else bool(auto))
    db.add_audit(eid, "guard", "更新指标护栏",
                 {"rules": rules, "auto_heal": None if auto is None else bool(auto)},
                 decision="已保存")
    return jsonify({"ok": True, "guard": db.list_guard_config(eid)})


# F5：组间统计对比 → 写入报告（含 Holm/Bonferroni 校正）
@api_bp.post("/api/experiments/<int:eid>/stats")
def api_exp_stats_save(eid):
    own_exp_or_404(eid, "read")
    d = request.get_json(force=True) or {}
    metric = str(d.get("metric") or "").strip()
    groups = d.get("groups")
    if not metric or not isinstance(groups, dict) or len(groups) < 2:
        return _fail("需要指标名与至少两组 run", 400)
    runs = {r["id"]: r for r in db.list_runs(eid)}
    resolved = {}
    for label, ids in list(groups.items())[:8]:
        picked = [runs[i] for i in _ids_arg(ids, limit=200) if i in runs]
        if picked:
            resolved[str(label)[:40]] = picked
    if len(resolved) < 2:
        return _fail("有效分组不足两组", 400)
    res = stats_mod.compare_many(metric, resolved,
                                 aggregate=d.get("aggregate", "last"),
                                 method=d.get("method") or "holm")
    # F18：组间数据集版本不一致时，指标对比不可直接采信
    res["data_versions"] = db.dataset_version_conflicts(resolved)
    res["captured_at"] = db.now()
    latest = db.latest_run(eid)
    if latest:
        db.update_run(latest["id"], uid=g._auth_user["id"],
                      stats_json=json.dumps(res, ensure_ascii=False))
        db.add_audit(eid, "stats", "统计对比写入报告",
                     {"metric": metric, "method": res.get("method"),
                      "groups": list(resolved)}, decision="已写入")
        db.add_event(eid, latest["id"], "统计对比已写入报告", kind="stage")
    return jsonify(res)


# F6：项目看板（最近 run + 待办）
@api_bp.get("/api/projects/<int:pid>/board")
def api_project_board(pid):
    own_project_or_404(pid, "read")
    return jsonify(db.project_board(pid))


# F7：结论知识库
@api_bp.get("/api/projects/<int:pid>/conclusions")
def api_conclusions(pid):
    own_project_or_404(pid, "read")
    return jsonify({"items": db.list_conclusions(
        pid, search=(request.args.get("q") or "").strip(),
        limit=int(request.args.get("limit") or 100))})


@api_bp.post("/api/projects/<int:pid>/conclusions")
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


@api_bp.put("/api/projects/<int:pid>/conclusions/<int:cid>")
def api_conclusion_update(pid, cid):
    own_project_or_404(pid, "write")
    d = request.get_json(force=True) or {}
    db.update_conclusion(cid, pid, d, uid=g._auth_user["id"])
    return jsonify({"ok": True, "item": db.get_conclusion(cid, pid)})


@api_bp.delete("/api/projects/<int:pid>/conclusions/<int:cid>")
def api_conclusion_delete(pid, cid):
    own_project_or_404(pid, "write")
    db.delete_conclusion(cid, pid, uid=g._auth_user["id"])
    return jsonify({"ok": True})


@api_bp.get("/api/runs/<int:rid>/conclusions")
def api_run_conclusions(rid):
    run = db.q1("SELECT id, experiment_id FROM runs WHERE id=?", (int(rid),))
    if not run:
        return _fail("运行记录不存在", 404)
    own_exp_or_404(run["experiment_id"], "read")
    return jsonify({"count": db.conclusion_ref_count(rid),
                    "items": db.conclusions_referencing_run(rid)})


# F8：项目血缘 + 下游影响
@api_bp.get("/api/projects/<int:pid>/lineage")
def api_project_lineage(pid):
    own_project_or_404(pid, "read")
    return jsonify(db.project_lineage(pid))


# F10：通知订阅（邮件 + 个人 Webhook）
@api_bp.get("/api/profile/notify")
def api_notify_get():
    return jsonify(db.get_notify_subscription())


@api_bp.post("/api/profile/notify")
def api_notify_set():
    d = request.get_json(force=True) or {}
    hook = str(d.get("webhook") or "").strip()
    if hook and not _safe_url(hook):
        return _fail("Webhook 必须是 http(s) 地址", 400)
    sub = db.save_notify_subscription(d, uid=g._auth_user["id"])
    return jsonify({"ok": True, "notify": sub})


# F11：项目自定义模板
@api_bp.get("/api/projects/<int:pid>/templates")
def api_project_templates(pid):
    own_project_or_404(pid, "read")
    return jsonify({"items": db.list_project_templates(pid)})


@api_bp.post("/api/projects/<int:pid>/templates")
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


@api_bp.delete("/api/projects/<int:pid>/templates/<int:tid>")
def api_project_template_delete(pid, tid):
    own_project_or_404(pid, "write")
    db.delete_project_template(tid, pid, uid=g._auth_user["id"])
    return jsonify({"ok": True})


# F12：GPU 预约 vs 实跑对账
@api_bp.get("/api/projects/<int:pid>/gpu/reconcile")
def api_gpu_reconcile(pid):
    own_project_or_404(pid, "read")
    days = max(1, min(90, int(request.args.get("days") or 14)))
    return jsonify(db.gpu_reconcile(pid, days=days))


# ---- 好友 ----

@api_bp.get("/api/friends")
def api_friends_list():
    uid = int(g._auth_user["id"])
    return jsonify({"friends": social_friends.list_friends(uid),
                    "pending": social_friends.pending_in(uid),
                    "sent": social_friends.pending_out(uid),
                    "suggested": social_friends.suggested(uid)})


@api_bp.get("/api/friends/search")
def api_friends_search():
    return jsonify({"items": social_friends.search(
        int(g._auth_user["id"]), (request.args.get("q") or "").strip(),
        skill=(request.args.get("skill") or "").strip())})


@api_bp.get("/api/friends/resources/<int:uid>")
def api_friend_resources(uid):
    """R5：好友的资源空档。默认关闭，只有对方主动开了「共享给好友」才给看。"""
    me = int(g._auth_user["id"])
    if me == int(uid):
        return jsonify(social_resources.slots(me))
    if not social_friends.are_friends(me, int(uid)):
        return jsonify({"error": "只有好友之间才能查看资源空档"}), 403
    if social_resources.scope_of(int(uid)) != "friends":
        return jsonify({"error": "对方没有开放资源空档"}), 403
    data = social_resources.slots(int(uid))
    return jsonify(data)


@api_bp.get("/api/profile/resource-share")
def api_resource_share_get():
    uid = int(g._auth_user["id"])
    return jsonify({"scope": social_resources.scope_of(uid),
                    "summary": social_resources.slots(uid)})


@api_bp.put("/api/profile/resource-share")
def api_resource_share_put():
    uid = int(g._auth_user["id"])
    d = request.get_json(silent=True) or {}
    ok, err = social_resources.set_scope(uid, str(d.get("scope") or "off"))
    if not ok:
        return jsonify({"error": err}), 400
    return jsonify({"ok": True, "scope": social_resources.scope_of(uid),
                    "summary": social_resources.slots(uid)})


@api_bp.post("/api/friends/request")
def api_friends_request():
    uid = int(g._auth_user["id"])
    wait = _rate_hit("friend:req:%s" % uid, 10, 3600)
    if wait:
        return _too_many(wait, "好友申请太频繁")
    d = request.get_json(silent=True) or {}
    username = d.get("username") or ""
    ok, payload = social_friends.request(uid, username)
    if not ok:
        return jsonify(payload), 400
    peer = db.get_user_by_name(str(username).strip())
    db.add_audit(0, "social", "好友申请",
                 {"peer": int(peer["id"]) if peer else 0,
                  "peer_name": (peer["username"] if peer else str(username).strip()),
                  "result": payload.get("status") or ""}, uid=uid)
    return jsonify(dict(payload, ok=True))


@api_bp.post("/api/friends/<int:fid>/accept")
@api_bp.post("/api/friends/<int:fid>/decline")
@api_bp.post("/api/friends/<int:fid>/block")
def api_friend_answer(fid):
    action = request.path.rstrip("/").rsplit("/", 1)[-1]
    uid = int(g._auth_user["id"])
    row = db.q1("SELECT * FROM friendships WHERE id=?", (int(fid),))
    peer = int(row["requester_id"]) if row else 0
    ok, payload = social_friends.answer(uid, fid, action)
    if not ok:
        return jsonify(payload), 400
    label = {"accept": "接受好友申请", "decline": "拒绝好友申请",
             "block": "拉黑好友"}.get(action, "处理好友申请")
    db.add_audit(0, "social", label, {"peer": peer, "fid": int(fid)}, uid=uid)
    return jsonify(dict(payload, ok=True))


@api_bp.delete("/api/friends/<int:fid>")
def api_friend_remove(fid):
    uid = int(g._auth_user["id"])
    row = db.q1("SELECT * FROM friendships WHERE id=?", (int(fid),))
    peer = 0
    if row:
        peer = int(row["addressee_id"]) if int(row["requester_id"]) == uid else int(row["requester_id"])
    ok, payload = social_friends.unfriend(uid, fid)
    if not ok:
        return jsonify(payload), 404
    db.add_audit(0, "social", "删除好友", {"peer": peer, "fid": int(fid)}, uid=uid)
    return jsonify(dict(payload, ok=True))


@api_bp.put("/api/social/settings")
def api_social_settings():
    """社交隐私开关：隐藏导航入口 / 允许被搜索。"""
    uid = int(g._auth_user["id"])
    d = request.get_json(silent=True) or {}
    profile = dict(db.get_profile(uid) or {})
    if "hide_friends" in d:
        profile["hide_friends"] = bool(d.get("hide_friends"))
    if "discoverable" in d:
        profile["discoverable"] = "1" if d.get("discoverable") else "0"
    db.save_profile(uid, profile)
    return jsonify({"ok": True,
                    "hide_friends": bool(profile.get("hide_friends")),
                    "discoverable": str(profile.get("discoverable", "1")) != "0"})


@api_bp.put("/api/friends/alias")
def api_friend_alias():
    """单向备注名：只改我自己的视图，不影响对方。"""
    d = request.get_json(silent=True) or {}
    other = int(d.get("uid") or 0)
    uid = int(g._auth_user["id"])
    if not other or not social_friends.are_friends(uid, other):
        return jsonify({"error": "对方不是你的好友"}), 400
    social_friends.set_alias(uid, other, d.get("alias") or "")
    return jsonify({"ok": True})


# ---- 私信 ----

@api_bp.get("/api/dm/conversations")
def api_dm_conversations():
    uid = int(g._auth_user["id"])
    return jsonify({"items": social_dm.conversations(uid),
                    "unread": social_dm.unread_total(uid)})


@api_bp.get("/api/dm/unread")
def api_dm_unread():
    return jsonify({"unread": social_dm.unread_total(int(g._auth_user["id"]))})


@api_bp.get("/api/pod/summary")
def api_pod_summary():
    """底部卡片的提示汇总：未读私信 + 待处理的好友申请。"""
    uid = int(g._auth_user["id"])
    return jsonify({
        "unread": social_dm.unread_total(uid),
        "requests": len(social_friends.pending_in(uid)),
    })


@api_bp.get("/api/dm/messages")
def api_dm_messages():
    uid = int(g._auth_user["id"])
    peer = int(request.args.get("with") or 0)
    if not peer:
        return jsonify({"error": "缺少会话对象"}), 400
    data = social_dm.list_messages(uid, peer,
                                   before=int(request.args.get("before") or 0),
                                   limit=int(request.args.get("limit") or 30))
    if data is None:
        return jsonify({"error": "只有好友之间才能查看会话"}), 403
    return jsonify(data)


@api_bp.post("/api/dm/messages")
def api_dm_send():
    uid = int(g._auth_user["id"])
    wait = _rate_hit("dm:%s" % uid, 60, 60)
    if wait:
        return _too_many(wait, "发得太快了")
    # multipart = 发图片 / 文件；JSON = 文本或卡片
    upload = request.files.get("file") if request.files else None
    if upload is not None:
        msg, err = social_dm.send_attachment(uid,
                                             int(request.form.get("with") or 0),
                                             upload)
    else:
        d = request.get_json(silent=True) or {}
        msg, err = social_dm.send(uid, int(d.get("with") or 0),
                                  d.get("kind") or "text",
                                  d.get("content") or "",
                                  d.get("payload") or {})
    if err:
        return jsonify({"error": err}), (403 if "好友" in err else 400)
    return jsonify({"ok": True, "message": msg})


@api_bp.get("/api/dm/attachment/<int:mid>")
def api_dm_attachment(mid):
    """会话双方才能取附件；图片可 inline 预览，其它强制下载。"""
    uid = int(g._auth_user["id"])
    found = social_dm.attachment_of(mid, uid)
    if not found:
        return jsonify({"error": "文件不存在或无权访问"}), 404
    path, meta = found
    inline = request.args.get("inline") == "1" and str(meta.get("ext") or "").lower() in (
        "png", "jpg", "jpeg", "gif", "webp", "bmp")
    resp = send_file(str(path),
                     mimetype=(meta.get("mime") or None),
                     as_attachment=not inline,
                     download_name=meta.get("name") or path.name,
                     conditional=True)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    if inline:
        resp.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return resp


@api_bp.post("/api/dm/read")
def api_dm_read():
    uid = int(g._auth_user["id"])
    d = request.get_json(silent=True) or {}
    count = social_dm.mark_read(uid, int(d.get("with") or 0))
    return jsonify({"ok": True, "read": count, "unread": social_dm.unread_total(uid)})


@api_bp.post("/api/dm/messages/<int:mid>/recall")
def api_dm_recall(mid):
    if not social_dm.recall(int(g._auth_user["id"]), mid):
        return jsonify({"error": "只能撤回 2 分钟内自己发的消息"}), 400
    return jsonify({"ok": True})


# ---- R2 多选转发（「想拉群」的廉价替代：扇出，而不是群） ----

@api_bp.post("/api/dm/broadcast")
def api_dm_broadcast():
    uid = int(g._auth_user["id"])
    wait = _rate_hit("dm:%s" % uid, 60, 60)
    if wait:
        return _too_many(wait, "发得太快了")
    d = request.get_json(silent=True) or {}
    ids = d.get("friend_ids") or d.get("with") or []
    payload, err = social_dm.broadcast(uid, ids, d.get("kind") or "text",
                                       d.get("content") or "", d.get("payload") or {})
    if err:
        return jsonify({"error": err}), (403 if "不是好友" in err else 400)
    return jsonify(dict(payload, ok=True))


@api_bp.get("/api/dm/broadcast/<bid>")
def api_dm_broadcast_receipts(bid):
    data = social_dm.broadcast_receipts(int(g._auth_user["id"]), bid)
    if not data:
        return jsonify({"error": "没有这条群发记录"}), 404
    return jsonify(data)


# ---- R1 同行复核 / R3 复现回填 ----

@api_bp.post("/api/review/requests")
def api_review_request():
    uid = int(g._auth_user["id"])
    wait = _rate_hit("review:%s" % uid, 20, 3600)
    if wait:
        return _too_many(wait, "复核请求发得太频繁")
    d = request.get_json(silent=True) or {}
    data, err = social_review.request(
        uid, int(d.get("experiment_id") or 0), int(d.get("reviewer_id") or 0),
        d.get("scope") or "criteria", int(d.get("run_id") or 0),
        d.get("message") or "")
    if err:
        return jsonify({"error": err}), (403 if "只有好友" in err else 400)
    return jsonify({"ok": True, "request": data})


@api_bp.get("/api/review/requests")
def api_review_list():
    box = request.args.get("box") or "in"
    return jsonify({"items": social_review.list_for(int(g._auth_user["id"]), box)})


@api_bp.get("/api/review/requests/<int:rid>")
def api_review_get(rid):
    data, err = social_review.brief(int(g._auth_user["id"]), rid)
    if err:
        return jsonify({"error": err}), (404 if "不存在" in err or "已删除" in err else 403)
    return jsonify(data)


@api_bp.post("/api/review/requests/<int:rid>/accept")
@api_bp.post("/api/review/requests/<int:rid>/decline")
@api_bp.post("/api/review/requests/<int:rid>/cancel")
def api_review_answer(rid):
    action = request.path.rstrip("/").rsplit("/", 1)[-1]
    data, err = social_review.answer(int(g._auth_user["id"]), rid, action)
    if err:
        return jsonify({"error": err}), 400
    return jsonify({"ok": True, "request": data})


@api_bp.post("/api/review/requests/<int:rid>/submit")
def api_review_submit(rid):
    d = request.get_json(silent=True) or {}
    data, err = social_review.submit(int(g._auth_user["id"]), rid,
                                     d.get("verdict") or "", d.get("note") or "",
                                     d.get("answers") or [])
    if err:
        return jsonify({"error": err}), 400
    return jsonify({"ok": True, "request": data})


@api_bp.post("/api/review/requests/<int:rid>/repro")
def api_review_repro(rid):
    d = request.get_json(silent=True) or {}
    data, err = social_review.submit_repro(
        int(g._auth_user["id"]), rid, d.get("status") or "",
        d.get("metric_delta") or [], d.get("env_note") or "", d.get("log_tail") or "")
    if err:
        return jsonify({"error": err}), 400
    return jsonify(data)


@api_bp.get("/api/review/requests/<int:rid>/bundle")
def api_review_bundle(rid):
    """scope='repro' 的复核人下载复现包；授权每次实时判定。"""
    uid = int(g._auth_user["id"])
    row = db.q1("SELECT * FROM review_requests WHERE id=?", (int(rid),))
    if not row or int(row["reviewer_id"]) != uid:
        return _fail("没有这条复核", 404)
    if social_review.can_view_for_review(uid, int(row["experiment_id"]),
                                        int(row["run_id"] or 0)) != "repro":
        return _fail("复核授权已失效或不含复现权限", 403)
    exp = db.get_experiment(int(row["experiment_id"]))
    run = db.q1("SELECT * FROM runs WHERE experiment_id=? ORDER BY id DESC LIMIT 1",
                (int(row["experiment_id"]),)) if exp else None
    if not exp or not run:
        return _fail("还没有可复现的运行记录", 404)
    from core.integration import repro
    env = json.loads(run["env_json"] or "{}") if isinstance(run["env_json"], str) else {}
    env_text = "\n".join(f"{k}: {v}" for k, v in env.items()) if isinstance(env, dict) else ""
    blob = repro.build_zip(dict(run), exp, env_text=env_text)
    db.add_audit(int(row["experiment_id"]), "review", "复核人下载复现包",
                 {"review_id": int(rid)}, uid=uid)
    return Response(blob, mimetype="application/zip", headers={
        "Content-Disposition": 'attachment; filename="%s"' % repro.bundle_name(dict(run), exp)})


@api_bp.get("/api/review/experiment/<int:eid>")
def api_review_experiment(eid):
    """实验页徽标：已签署的复核 + 复现汇总（只有实验发起人能看）。"""
    own_exp_or_404(eid, "read")
    return jsonify({"review": social_review.summary_for(eid),
                    "repro": social_review.repro_summary(eid)})


# ---- R7 本周进展摘要 ----

@api_bp.get("/api/dm/digest")
def api_dm_digest():
    """生成摘要文本；只预览，不落库。确认发送走 /api/dm/messages(kind=digest_card)。"""
    return jsonify(social_digest.build(int(g._auth_user["id"]),
                                       request.args.get("days") or 7))


# ---- R6 结论附议 ----

@api_bp.post("/api/conclusions/<int:cid>/cards")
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


@api_bp.get("/api/conclusions/<int:cid>/endorsements")
def api_conclusion_endorsements(cid):
    return jsonify(social_endorse.summary(int(cid), int(g._auth_user["id"])))


@api_bp.post("/api/conclusions/<int:cid>/endorsements")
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


@api_bp.get("/api/conclusion-cards")
def api_conclusion_cards():
    """我收到的结论卡（已合并到结论维度，带附议计数）。"""
    return jsonify({"items": social_endorse.my_cards(int(g._auth_user["id"]))})


# ---- 日历共享 ----

@api_bp.get("/api/calendar/share")
def api_calendar_share_get():
    uid = int(g._auth_user["id"])
    row = db.q1("SELECT COUNT(*) AS c FROM exp_plans WHERE user_id=? AND shared=0", (uid,))
    return jsonify({"scope": calendar_share.scope_of(uid),
                    "links": calendar_share.list_links(uid),
                    "private_count": int(row["c"]) if row else 0})


@api_bp.put("/api/calendar/share")
def api_calendar_share_set():
    d = request.get_json(silent=True) or {}
    if not calendar_share.set_scope(int(g._auth_user["id"]), d.get("scope") or ""):
        return jsonify({"error": "共享范围只能是 off 或 friends"}), 400
    return jsonify({"ok": True, "scope": calendar_share.scope_of(int(g._auth_user["id"]))})


@api_bp.post("/api/calendar/share/link")
def api_calendar_share_link():
    d = request.get_json(silent=True) or {}
    link = calendar_share.create_link(int(g._auth_user["id"]), d.get("days") or 14)
    db.add_audit(0, "calendar", "生成日历只读链接",
                 {"days": link.get("days")}, uid=int(g._auth_user["id"]))
    return jsonify({"ok": True, "link": link})


@api_bp.delete("/api/calendar/share/link/<int:sid>")
def api_calendar_share_link_revoke(sid):
    ok = calendar_share.revoke(int(g._auth_user["id"]), sid)
    if not ok:
        return jsonify({"error": "链接不存在或已撤销"}), 404
    db.add_audit(0, "calendar", "撤销日历只读链接", {"share_id": int(sid)},
                 uid=int(g._auth_user["id"]))
    return jsonify({"ok": True})


@api_bp.get("/api/calendar/friend/<int:uid>")
def api_calendar_friend(uid):
    """好友日历（只读，仅日期/标题/状态）。"""
    start, end, _month = _month_range(request.args.get("month"))
    data = calendar_share.friend_calendar(int(g._auth_user["id"]), uid, start, end)
    if not data:
        return jsonify({"error": "对方没有共享日历，或你们还不是好友"}), 403
    return jsonify(data)


# ---- 好友拉进项目 ----

@api_bp.get("/api/projects/<int:pid>/friends-candidates")
def api_project_friend_candidates(pid):
    own_project_or_404(pid, "manage")
    uid = int(g._auth_user["id"])
    items = []
    for f in social_friends.list_friends(uid):
        if not db.get_project_role(pid, f["id"]):
            items.append(f)
    return jsonify({"items": items})


@api_bp.post("/api/projects/<int:pid>/invites/friends")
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


# 注：api 蓝图在文件末尾统一注册，确保后面定义的接口（导出 / 搜索 / 回收站 /
# 通知 / 账号安全）都已挂上，避免 "blueprint already registered" 报错。

# ---------------- 启动 ----------------

def bootstrap():
    """重启恢复：心跳仍在的 run 重新挂监控，心跳超时的直接判失联。

    旧库没有 heartbeat_at（值为 NULL）时按有心跳处理并立即写一次，
    由后续 monitor 循环接管；只有明确超时的才标记 lost。
    """
    for r in db.active_runs():
        uid = r.get("user_id") or 1
        with config.as_user(uid):
            if r["status"] not in ("running", "setup", "uploading"):
                continue
            # 没有 remote_dir 说明还在部署阶段就重启了，无法恢复监控
            if not r.get("remote_dir"):
                db.update_run(r["id"], status="lost", finished_at=db.now())
                bus.note(r["experiment_id"], "服务在部署阶段重启，无法恢复该任务", "warn", r["id"])
                continue
            try:
                host = db.get_host(r["host_id"], include_secrets=True)
                if not host:
                    db.update_run(r["id"], status="lost", finished_at=db.now())
                    continue
                client = ssh_runner.connect(host)
                sftp = client.open_sftp()
                exited, code = monitor._read_exit(sftp, r["remote_dir"])
                alive = monitor._is_alive(sftp, r["remote_dir"])
                sftp.close()
                client.close()
                if exited:
                    db.update_run(r["id"], status="finished" if code == "0" else "failed",
                                  finished_at=db.now(), exit_code=str(code))
                    db.update_experiment(r["experiment_id"],
                                         status="done" if code == "0" else "failed")
                elif alive:
                    monitor.watch(r["id"], r["experiment_id"], r["host_id"],
                                  r["remote_dir"], uid=uid)
                    db.touch_run(r["id"])
                    app.logger.info("[bootstrap] 恢复监控 run=%s", r["id"])
                else:
                    db.update_run(r["id"], status="lost", finished_at=db.now())
                    db.update_experiment(r["experiment_id"], status="failed")
            except Exception as e:
                app.logger.warning("[bootstrap] run=%s 恢复失败: %s", r["id"], e)
                db.update_run(r["id"], status="lost", finished_at=db.now())


def _reap_stale_runs(loop=True):
    """周期性检查心跳超时的运行任务：线程还活着就跳过，否则重新挂载或判失联。

    单进程内 monitor._runs 是真相，心跳只是跨重启的补充信号。
    """
    interval = 30
    timeout = 120
    while True:
        time.sleep(interval)
        try:
            for r in db.stale_running_runs(heartbeat_timeout=timeout):
                if (r.get("remote_dir") or "").startswith("~/demo_run"):
                    continue    # 演示数据：没有真实远程进程，跳过失联巡检
                if monitor.is_watching(r["id"]):
                    continue    # 监控线程还在，只是心跳写失败，放过
                uid = r.get("user_id") or 1
                with config.as_user(uid):
                    if r.get("remote_dir"):
                        try:
                            host = db.get_host(r["host_id"], include_secrets=True)
                            if host:
                                client = ssh_runner.connect(host, timeout=15)
                                sftp = client.open_sftp()
                                exited, code = monitor._read_exit(sftp, r["remote_dir"])
                                alive = monitor._is_alive(sftp, r["remote_dir"])
                                sftp.close()
                                client.close()
                                if exited:
                                    status = "finished" if code == "0" else "failed"
                                    db.update_run(r["id"], status=status, finished_at=db.now(),
                                                  exit_code=str(code))
                                    db.update_experiment(r["experiment_id"],
                                                         status="done" if status == "finished" else "failed")
                                    continue
                                if alive:
                                    monitor.watch(r["id"], r["experiment_id"], r["host_id"],
                                                  r["remote_dir"], uid=uid)
                                    db.touch_run(r["id"])
                                    app.logger.info("[reaper] 重新挂载监控 run=%s", r["id"])
                                    continue
                        except Exception:
                            pass
                    # 连不上或进程已消失：标记失联
                    db.update_run(r["id"], status="lost", finished_at=db.now())
                    db.update_experiment(r["experiment_id"], status="failed")
                    bus.note(r["experiment_id"], "监控线程失联且无法恢复，任务标记为失联",
                             "error", r["id"])
        except Exception as e:
            app.logger.warning("[reaper] 巡检异常: %s", e)
        if not loop:
            break


def _budget_patrol_once():
    """T20：扫描设了月度预算的项目，超限就今天播报一次（不依赖有人打开页面）。"""
    from core.agent import kaka
    from core import notify
    nc = (config.load_config().get("notify") or {})
    if notify._quiet_now(nc.get("quiet_hours", "")):
        return 0
    sent = 0
    for p in db.projects_with_budget():
        try:
            if db.budget_alert_sent_today(p["id"]):
                continue
            data = db.project_usage(p["id"])
            if not data.get("over_budget"):
                continue
            kaka.broadcast(p["id"], "budget_alert", "本月预算已超限",
                           f"已花费 {float(data.get('cost') or 0):.2f}，"
                           f"预算 {float(data.get('budget') or 0):.2f}"
                           f"（{int(float(data.get('ratio') or 0) * 100)}%），"
                           f"建议暂停非必要批量任务",
                           extra={"project_id": p["id"],
                                  "cost": data.get("cost"),
                                  "budget": data.get("budget")})
            sent += 1
        except Exception:
            app.logger.exception("[budget] 项目 #%s 巡检失败", p.get("id"))
    try:
        sent += _platform_budget_patrol()
    except Exception:
        app.logger.exception("[budget] 平台级预算巡检失败")
    return sent


def _platform_budget_patrol():
    """E7：平台月度总花费超过 limits.monthly_cost 时，给管理员发站内通知。

    同一自然月只提醒一次（靠 notifications 里 kind=platform_budget 的当月记录去重）。
    """
    cfg = config.load_config()
    try:
        limit = float((cfg.get("limits") or {}).get("monthly_cost") or 0)
    except (TypeError, ValueError):
        limit = 0.0
    if limit <= 0:
        return 0
    usage = db.platform_usage()
    cost = float(usage.get("cost") or 0)
    if cost < limit:
        return 0
    month = usage.get("month") or time.strftime("%Y-%m")
    try:
        month_start = time.mktime(time.strptime(month + "-01", "%Y-%m-%d"))
    except ValueError:
        month_start = 0
    seen = db.q1("""SELECT COUNT(*) AS n FROM notifications
                    WHERE kind='platform_budget' AND COALESCE(ts,0)>=?""", (month_start,))
    if seen and int(seen["n"] or 0):
        return 0
    pct = int(cost * 100 / limit)
    body = ("本月已花费 %.2f，阈值 %.2f（%d%%）。LLM %.2f · GPU %.2f，"
            "建议暂停非必要批量任务或提高 limits.monthly_cost。"
            % (cost, limit, pct, float(usage.get("llm_cost") or 0),
               float(usage.get("gpu_cost") or 0)))
    n = 0
    if (cfg.get("limits") or {}).get("notify_admins", True):
        for u in db.list_users():
            if (u.get("role") or "") == "admin":
                n += 1 if db.add_notification(u["id"], "平台本月花费已超阈值",
                                               kind="platform_budget", body=body,
                                               link="/admin") else 0
    return n


# ---------------- F22：全局并发上限与运行队列 ----------------

def _max_active_runs():
    """同时允许跑几个 run（默认 2，避免多个实验一起抢 GPU/LLM）。"""
    try:
        return max(1, int(os.environ.get("REKIT_MAX_ACTIVE_RUNS", "2")))
    except (TypeError, ValueError):
        return 2


def _launch_run(eid, host_id, ds_ids=None, tag="自动"):
    """装配并启动一次 run（不依赖 request），供排队执行 / 预约自动启动复用。

    与 api_run 用同一套 db / gitlineage / bus / bg 原语；没有合并成一个函数，
    是因为 api_run 还要做权限校验和响应组装，拆开反而更容易改坏。
    """
    eid = int(eid)
    exp = db.get_experiment(eid)
    if not exp:
        raise RuntimeError("实验不存在")
    if not exp.get("code_json"):
        raise RuntimeError("实验还没有代码")
    if not int(host_id or 0):
        raise RuntimeError("没有指定运行主机")
    code = json.loads(exp["code_json"])
    for f in code.get("files", []):
        try:
            f["content"] = workspace.read_file(eid, f["path"])
        except Exception:
            pass
    snapshot = []
    with db.transaction():
        run_id = db.create_run(eid, int(host_id), remote_dir="",
                               local_dir=workspace.exp_dir(eid))
        seed = int(os.environ.get("REKIT_SEED")
                   or random.SystemRandom().randint(1, 2147483647))
        db.update_run(run_id, env_json=json.dumps({"seed": seed}))
        sha = gitlineage.commit_snapshot(eid, code, run_id, message=exp["title"])
        db.update_run(run_id, git_sha=sha)
        if ds_ids:
            snapshot = db.dataset_snapshot(exp.get("project_id") or 0, ds_ids)
            if snapshot:
                db.update_run(run_id, dataset_json=json.dumps(snapshot, ensure_ascii=False))
        db.add_audit(eid, "run", f"{tag}启动",
                     {"run_id": run_id, "sha": sha, "host_id": int(host_id)},
                     decision="开始运行", run_id=run_id)
        db.add_event(eid, run_id, f"{tag}启动运行（快照 {sha[:8]}）", kind="stage")
        db.update_experiment(eid, status="running")
    bus.status(eid, "running", run_id)
    bg(eid, "run", lambda _eid, _rid=run_id, _hid=int(host_id), _code=code, _seed=seed:
       _job_run(_eid, _rid, _hid, _code, _seed))
    return run_id


def _run_queue_loop():
    """F22：有并发空位就从队列取最早的 run 启动。"""
    try:
        interval = max(5, int(os.environ.get("REKIT_QUEUE_PATROL_SEC", "10")))
    except (TypeError, ValueError):
        interval = 10
    time.sleep(min(interval, 10))
    while True:
        try:
            while db.active_run_count() < _max_active_runs():
                entry = db.queue_head()
                if not entry:
                    break
                qid = int(entry["id"])
                uid = int(entry.get("user_id") or 0)
                try:
                    with config.as_user(uid or None):
                        try:
                            ds_ids = json.loads(entry.get("dataset_ids") or "[]")
                        except Exception:
                            ds_ids = []
                        run_id = _launch_run(entry["experiment_id"], entry["host_id"],
                                             ds_ids, tag="排队")
                        db.set_queue_state(qid, "running", run_id=run_id)
                        kaka.broadcast(int(entry.get("project_id") or 0), "run_started",
                                       f"排队任务已启动（run #{run_id}）",
                                       f"实验「{entry.get('exp_title') or entry['experiment_id']}」",
                                       exp_id=int(entry["experiment_id"]), uid=uid or None)
                except Exception as e:
                    msg = crypto.redact(str(e))
                    db.set_queue_state(qid, "failed", error=msg)
                    app.logger.warning("[queue] 排队任务 %s 启动失败：%s", qid, msg)
        except Exception:
            app.logger.exception("[queue] 队列巡检异常")
        time.sleep(interval)


# ---------------- F13：GPU 预约到点闭环 ----------------

def _reservation_notify(r, kind, run_id=None):
    """站内群聊 + 预约人邮箱 + 用户 webhook；三个渠道各自失败互不影响。"""
    from core import notify
    pid = int(r.get("project_id") or 0)
    uid = int(r.get("user_id") or 0)
    start = time.strftime("%m-%d %H:%M", time.localtime(float(r.get("start_at") or 0)))
    res_name = r.get("resource_name") or f"GPU #{r.get('resource_id')}"
    # broadcast 会自动加「【预约即将开始】」这类标签，这里只放具体内容，免得标题重复
    title = {"remind": "10 分钟后开始", "started": "已自动启动",
             "noshow": "超时未启动"}.get(kind, "提醒")
    text = {
        "remind": f"你预约的 {res_name} 将于 {start} 开始，请在到点后启动运行"
                  f"（项目开启「到点自动启动」且预约填了命令时会自动起跑）。",
        "started": f"预约到点，已自动启动运行 #{run_id}（{res_name}）。",
        "noshow": f"预约 {start} 开始、{res_name} 超过 15 分钟没有关联运行，已标记爽约；"
                  f"爽约会影响之后的可预约窗口。",
    }.get(kind, "")
    if not text:
        return
    try:
        kaka.broadcast(pid, f"gpu_reservation_{kind}", title, text, uid=uid or None)
    except Exception:
        app.logger.exception("[reservation] 群聊通知失败")
    email = (r.get("email") or "").strip()
    if email:
        try:
            mail.send_mail(email, f"[ReKit] GPU 预约：{title}", text)
        except Exception as e:
            app.logger.info("[reservation] 邮件通知跳过：%s", crypto.redact(str(e)))
    try:
        notify.send_to_user(uid, "reservation", text, title=title, url_path=f"/projects/{pid}")
    except Exception:
        app.logger.info("[reservation] webhook 通知跳过")


def _autostart_reservation(r):
    """F13：预约到点自动起跑（装配逻辑复用 _launch_run）。"""
    if not int(r.get("experiment_id") or 0):
        raise RuntimeError("预约没有关联有效实验")
    run_id = _launch_run(r["experiment_id"], r.get("host_id"), None, tag="预约到点自动")
    db.set_reservation_patrol_state(r["id"], status="active", run_id=run_id)
    return run_id


def _reservation_patrol_loop():
    """F13：每 60 秒扫一遍预约：10 分钟提醒 → 到点自动启动 → 超时判爽约。"""
    try:
        interval = max(15, int(os.environ.get("REKIT_RESERVATION_PATROL_SEC", "60")))
    except (TypeError, ValueError):
        interval = 60
    time.sleep(min(interval, 20))          # 启动后错开一点，别和别的线程抢
    while True:
        try:
            handled = 0
            for r in db.gpu_patrol_candidates():
                phase = r.get("phase")
                uid = int(r.get("user_id") or 0)
                try:
                    with config.as_user(uid or None):
                        if phase == "remind":
                            _reservation_notify(r, "remind")
                            db.set_reservation_patrol_state(r["id"], remind_now=True)
                        elif phase == "start":
                            run_id = _autostart_reservation(r)
                            _reservation_notify(r, "started", run_id=run_id)
                        elif phase == "noshow":
                            db.set_reservation_patrol_state(r["id"], status="no_show")
                            _reservation_notify(r, "noshow")
                        handled += 1
                except Exception as e:
                    app.logger.warning("[reservation] 预约 %s（%s）处理失败：%s",
                                       r.get("id"), phase, crypto.redact(str(e)))
                    # 自动启动失败也标爽约：否则每分钟都会重试同一单，日志会被刷爆
                    if phase == "start":
                        try:
                            db.set_reservation_patrol_state(r["id"], status="no_show")
                        except Exception:
                            pass
            if handled:
                app.logger.info("[reservation] 处理了 %d 条预约", handled)
        except Exception:
            app.logger.exception("[reservation] 巡检异常")
        time.sleep(interval)


def _budget_patrol_loop():
    """T20：每 30 分钟巡检一次；每天每项目最多播报一次（靠群聊消息去重）。"""
    while True:
        time.sleep(1800)
        try:
            n = _budget_patrol_once()
            if n:
                app.logger.info("[budget] 已播报 %d 个超预算项目", n)
        except Exception:
            app.logger.exception("[budget] 巡检异常")


def _admin_stats_loop():
    """O8：每天 0 点写一行累计快照，供看板 KPI 卡显示「较昨日」。

    页面访问时 admin_overview() 也会兜底补写当天这一行，所以这里睡过头最多
    是「今天的快照晚几分钟」，不会缺数据；反过来线程先写了也不会重复。
    """
    from datetime import datetime, timedelta
    time.sleep(60)                    # 启动后先等一分钟，避开 bootstrap 高峰
    while True:
        try:
            db.admin_stats_write()
        except Exception as e:
            app.logger.warning("[admin-stats] 写快照失败: %s", e)
        try:
            # E1：每天一份自动备份（文件名按日期，重复调用直接跳过）
            p = data_backup.daily_backup()
            if p:
                app.logger.info("[backup] 已生成每日备份 %s", os.path.basename(p))
        except Exception as e:
            app.logger.warning("[backup] 自动备份失败: %s", e)
        now_dt = datetime.now()
        nxt = (now_dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        time.sleep(max(60, (nxt - now_dt).total_seconds()))


def _retention_loop():
    """T24：每天清一次 —— 归档过期指标明细、清理过期审计日志。

    阈值用环境变量覆盖（REKIT_METRICS_KEEP_DAYS / REKIT_AUDIT_KEEP_DAYS），
    设为 0 表示不清理。只动已结束的 run，正在跑的指标一条不删。
    """
    time.sleep(1800)                  # 启动后先等 30 分钟，避开启动高峰
    while True:
        try:
            metrics_days = int(os.environ.get("REKIT_METRICS_KEEP_DAYS", "180"))
            audit_days = int(os.environ.get("REKIT_AUDIT_KEEP_DAYS", "365"))
            if metrics_days > 0:
                r = db.archive_metrics_before(metrics_days)
                if r["rows"]:
                    app.logger.info("[retention] 归档 %d 条指标（%d 个 run）→ data/archive/",
                                    r["rows"], r["runs"])
            if audit_days > 0:
                n = db.prune_audit_log(audit_days)
                if n:
                    app.logger.info("[retention] 清理 %d 条过期审计日志", n)
            # T24：用量明细与普通事件同样按保留期归档清理（成本统计看月度，一年足够）
            if metrics_days > 0:
                u = db.prune_usage_log(metrics_days)
                if u:
                    app.logger.info("[retention] 清理 %d 条过期用量记录", u)
                ev = db.prune_events(metrics_days)
                if ev:
                    app.logger.info("[retention] 清理 %d 条过期事件", ev)
            # E5/E6/E9：回收站到期物理删除、通知与登录设备过期清理
            try:
                keep = _trash_keep_days()
                purged = db.purge_expired_trash(days=keep)
                if purged:
                    app.logger.info("[retention] 回收站清理 %d 个过期实验", purged)
                db.prune_notifications(days=90)
                db.prune_user_sessions(days=90)
            except Exception:
                app.logger.exception("[retention] 回收站/通知清理异常")
        except Exception:
            app.logger.exception("[retention] 清理异常")
        time.sleep(23.5 * 3600)       # 之后约每天一次


# ======================== H1–H5 好友与协作 ========================

@app.route("/friends")
@auth.login_required
def friends_page():
    """H1/H2/H3：好友、私信、实验卡片 —— 一个页面装下（QQ 式两栏）。"""
    _set_active("friends")
    uid = int(g._auth_user["id"])
    profile = db.get_profile(uid) or {}
    boot = {
        "me": {"id": uid, "username": g._auth_user["username"]},
        "conversations": social_dm.conversations(uid),
        "friends": social_friends.list_friends(uid),
        "pending": social_friends.pending_in(uid),
        "suggested": social_friends.suggested(uid),
        "unread": social_dm.unread_total(uid),
        "with": int(request.args.get("with") or 0),
        "experiments": [{"id": e["id"], "title": e["title"], "status": e["status"]}
                        for e in db.list_experiments(limit=60)],
        "hide_nav": bool(profile.get("hide_friends")),
    }
    return render_template("workspace/friends.html", boot=boot, active="friends",
                           embed=bool(request.args.get("embed")))


@app.route("/review/<int:rid>")
@auth.login_required
def review_page(rid):
    """R1 复核视图：独立页面，不嵌进实验页，避免误操作到实验本身。"""
    _set_active("friends")
    uid = int(g._auth_user["id"])
    data, err = social_review.brief(uid, rid)
    if err:
        return render_template("workspace/review.html", boot=None, error=err,
                               active="friends"), 403
    return render_template("workspace/review.html", boot=data, error=None,
                           active="friends")


@app.route("/review/new")
@auth.login_required
def review_new_page():
    """发起复核：从实验页「更多 → 请好友复核」进来，选人 + 选 scope + 一句话。"""
    uid = int(g._auth_user["id"])
    eid = int(request.args.get("exp") or 0)
    exp = db.get_experiment(eid, uid=uid) if eid else None
    if not exp:
        abort(404)
    runs = db.list_runs(eid)[:8]
    return render_template("workspace/review_new.html",
                           exp=dict(exp), runs=[{"id": int(r["id"]),
                                                 "status": r.get("status") or ""}
                                                for r in runs],
                           friends=social_friends.list_friends(uid),
                           active="friends")


@app.route("/cal/<token>")
def calendar_share_page(token):
    """H5：日历只读快照页，不需要登录（token 本身就是凭证）。

    失效分两种：过期给 410（Gone，语义是「曾经有、现在没了」），撤销 / 不存在给 404。
    """
    state, _row = calendar_share.resolve_state(token)
    if state == "expired":
        return render_template("public/calendar_share.html", view=None,
                               reason="expired"), 410
    view = calendar_share.public_view(token) if state == "ok" else None
    if not view:
        return render_template("public/calendar_share.html", view=None,
                               reason="gone"), 404
    return render_template("public/calendar_share.html", view=view)



# 注：服务启动块放在文件最末尾（所有路由与蓝图注册之后），
# 否则 app.run() 会阻塞，后面定义的路由永远不会注册。

# ==================== E3 指标导出（CSV） ====================
def _csv_response(header, rows, filename):
    """Excel 友好的 CSV：BOM 防中文乱码，CRLF 换行；None 写成空串。"""
    import csv
    import io
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(header)
    for row in rows:
        writer.writerow(["" if v is None else v for v in row])
    resp = Response(buf.getvalue(), mimetype="text/csv")
    resp.headers["Content-Disposition"] = 'attachment; filename="%s"' % filename
    return resp


def _csv_text(header, rows):
    import csv
    import io
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(header)
    for row in rows:
        writer.writerow(["" if v is None else v for v in row])
    return buf.getvalue()


@api_bp.get("/api/runs/<int:rid>/metrics.csv")
def api_run_metrics_csv(rid):
    """单个 run 的指标长表（一行一个指标点）。"""
    run = own_run_or_404(rid)
    rows = db.metrics_long(int(run["experiment_id"]), run_id=int(rid))
    body = [[r["run_id"], r["metric"], r["step"], r["value"], r["ts"]] for r in rows]
    return _csv_response(["run_id", "metric", "step", "value", "ts"], body,
                         "run-%d-metrics.csv" % int(rid))


@api_bp.get("/api/experiments/<int:eid>/metrics-wide.csv")
def api_exp_metrics_wide_csv(eid):
    """宽表：每个 step 一行，指标名做列；metrics=a,b 可只导出指定指标。"""
    own_exp_or_404(eid, "read")
    names = [x.strip() for x in (request.args.get("metrics") or "").split(",") if x.strip()]
    run_id = request.args.get("run_id", type=int)
    if run_id and run_id not in [int(r["id"]) for r in db.experiment_runs(eid)]:
        abort(404)
    header, body = db.metrics_wide(eid, metrics=names, run_id=run_id)
    return _csv_response(header, body, "exp-%d-metrics-wide.csv" % int(eid))


@api_bp.get("/api/experiments/<int:eid>/metrics.zip")
def api_exp_metrics_zip(eid):
    """全实验打包：每个 run 一份长表 CSV + 一份汇总宽表 + README。"""
    import io
    import zipfile
    own_exp_or_404(eid, "read")
    buf = io.BytesIO()
    header = ["run_id", "metric", "step", "value", "ts"]
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for run in db.experiment_runs(eid):
            rows = db.metrics_long(eid, run_id=int(run["id"]))
            if not rows:
                continue
            body = [[r["run_id"], r["metric"], r["step"], r["value"], r["ts"]] for r in rows]
            zf.writestr("run-%d.csv" % int(run["id"]), _csv_text(header, body))
        wide_header, wide_body = db.metrics_wide(eid)
        if wide_body:
            zf.writestr("all-runs-wide.csv", _csv_text(wide_header, wide_body))
        zf.writestr("README.txt",
                    "rekit 指标导出\n实验 #%d\n导出时间：%s\n"
                    "run-*.csv 为长表（一行一个指标点），all-runs-wide.csv 为宽表"
                    "（每 step 一行，多 run 时列名带 #runid）。\n"
                    % (int(eid), time.strftime("%Y-%m-%d %H:%M:%S")))
    resp = Response(buf.getvalue(), mimetype="application/zip")
    resp.headers["Content-Disposition"] = 'attachment; filename="exp-%d-metrics.zip"' % int(eid)
    return resp


# ==================== E4 全局搜索（⌘K） ====================
@api_bp.get("/api/search")
def api_global_search():
    """一次查实验 / 项目 / 结论 / run，前端按 ⌘K 浮层展示。"""
    user = auth.current_user()
    if not user:
        return jsonify({"q": "", "items": [], "counts": {}})
    keyword = (request.args.get("q") or "").strip()
    try:
        limit = max(1, min(20, int(request.args.get("limit") or 6)))
    except (TypeError, ValueError):
        limit = 6
    if not keyword:
        # 空串不报错，给最近的实验，方便直接回车进入
        recent = db.list_experiments(uid=user["id"], limit=limit)
        items = [{"type": "experiment", "icon": "🧪", "id": r["id"], "title": r["title"],
                  "sub": r["project_name"] or ("状态 " + str(r["status"])),
                  "href": "/exp/%d" % r["id"]} for r in recent]
        return jsonify({"q": "", "items": items, "counts": {"experiments": len(items)}})
    data = db.search_all(uid=user["id"], keyword=keyword, limit=limit)
    items = []
    for x in data["experiments"]:
        items.append({"type": "experiment", "icon": "🧪", "id": x["id"],
                      "title": x["title"],
                      "sub": x["project_name"] or ("状态 " + str(x["status"])),
                      "href": "/exp/%d" % x["id"]})
    for x in data["projects"]:
        items.append({"type": "project", "icon": "📁", "id": x["id"],
                      "title": x["name"], "sub": (x["description"] or "")[:60],
                      "href": "/project/%d" % x["id"]})
    for x in data["conclusions"]:
        items.append({"type": "conclusion", "icon": "💡", "id": x["id"],
                      "title": x["title"], "sub": x["exp_title"],
                      "href": "/exp/%d" % x["experiment_id"]})
    for x in data["runs"]:
        items.append({"type": "run", "icon": "▶", "id": x["id"],
                      "title": "run #%d" % x["id"], "sub": x["exp_title"] or "",
                      "href": "/exp/%d" % x["experiment_id"]})
    return jsonify({"q": keyword, "items": items,
                    "counts": {k: len(v) for k, v in data.items()}})


# ==================== E5 回收站 ====================
def _trash_keep_days():
    try:
        return max(1, int((config.load_config().get("trash") or {}).get("keep_days") or 30))
    except Exception:
        return 30


def _trash_exp_or_404(eid):
    """回收站里的实验（get_experiment 默认看不到已删的，这里显式放开）。"""
    exp = db.get_experiment(eid, include_deleted=True)
    if not exp or not float(exp.get("deleted_at") or 0):
        abort(404)
    if not db.role_allows(db.experiment_role(exp), "delete"):
        abort(404)
    return exp


@app.route("/trash")
@auth.login_required
def trash_page():
    """回收站：近 keep_days 天软删的自己的实验，可恢复或彻底删除。"""
    _set_active("trash")
    days = _trash_keep_days()
    rows = db.list_trash(uid=g._auth_user["id"], days=days)
    return render_template("workspace/trash.html", rows=rows, keep_days=days)


@api_bp.post("/api/trash/<int:eid>/restore")
def api_trash_restore(eid):
    _trash_exp_or_404(eid)
    ok = db.restore_experiment(eid)
    if not ok:
        return jsonify({"ok": False, "error": "恢复失败：没有删除权限"}), 403
    return jsonify({"ok": True, "id": eid})


@api_bp.delete("/api/trash/<int:eid>")
def api_trash_purge(eid):
    """彻底删除（跳过 30 天等待），二次确认由前端负责。"""
    _trash_exp_or_404(eid)
    db.purge_experiment(eid)
    return jsonify({"ok": True, "id": eid})


@api_bp.post("/api/trash/empty")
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


# ==================== E6 站内通知中心 ====================
@api_bp.get("/api/notifications")
def api_notifications():
    """铃铛下拉：未读数 + 最近若干条。"""
    uid = g._auth_user["id"]
    try:
        limit = max(1, min(50, int(request.args.get("limit") or 20)))
    except (TypeError, ValueError):
        limit = 20
    rows = db.list_notifications(uid=uid, limit=limit,
                                 unread_only=request.args.get("unread") == "1")
    return jsonify({"unread": db.unread_notification_count(uid=uid), "items": rows})


@api_bp.get("/api/notifications/count")
def api_notifications_count():
    return jsonify({"unread": db.unread_notification_count(uid=g._auth_user["id"])})


@api_bp.post("/api/notifications/read")
def api_notifications_read():
    """单条或全部标记已读：{ids:[1,2]} 或空 body 表示全部。"""
    uid = g._auth_user["id"]
    payload = request.get_json(silent=True) or {}
    ids = payload.get("ids")
    if ids:
        try:
            ids = [int(x) for x in ids][:200]
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "ids 不合法"}), 400
    db.mark_notifications_read(uid=uid, ids=ids or None)
    return jsonify({"ok": True, "unread": db.unread_notification_count(uid=uid)})


# ==================== E9 账号安全（2FA / 设备 / token 作用域） ====================
@app.route("/security")
@auth.login_required
def security_page():
    """账号安全：两步验证、登录设备、API token 策略。"""
    _set_active("settings")
    uid = g._auth_user["id"]
    return render_template("account/security.html",
                           info=db.user_security(uid=uid),
                           sessions=db.list_user_sessions(uid=uid),
                           current_sid=session.get("sid", ""),
                           totp_on=auth.totp_enabled(g._auth_user))


@api_bp.post("/api/security/totp/setup")
def api_totp_setup():
    """生成待确认的密钥（只放 session，确认验证码后才真正落库）。"""
    secret = auth.new_totp_secret()
    session["totp_pending"] = secret
    return jsonify({"secret": secret,
                    "uri": auth.provisioning_uri(g._auth_user, secret)})


@api_bp.post("/api/security/totp/enable")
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


@api_bp.post("/api/security/totp/disable")
def api_totp_disable():
    """关闭两步验证需要当前动态码，避免被拿到 session 的人直接关掉。"""
    d = request.get_json(silent=True) or {}
    if not auth.totp_verify(auth.totp_secret_of(g._auth_user), d.get("code")):
        return jsonify({"ok": False, "error": "验证码不正确"}), 400
    auth.disable_totp(g._auth_user)
    return jsonify({"ok": True})


@api_bp.post("/api/security/sessions/revoke")
def api_session_revoke():
    d = request.get_json(silent=True) or {}
    sid = str(d.get("sid") or "").strip()
    if not sid:
        return jsonify({"ok": False, "error": "缺少 sid"}), 400
    n = db.revoke_user_session(sid, uid=g._auth_user["id"])
    return jsonify({"ok": bool(n)})


@api_bp.post("/api/security/sessions/revoke-others")
def api_session_revoke_others():
    n = db.revoke_other_sessions(uid=g._auth_user["id"], keep_sid=session.get("sid", ""))
    return jsonify({"ok": True, "revoked": n})


@api_bp.post("/api/security/token/policy")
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


# ==================== E8 跨实验对比 ====================
def _compare_ids(raw):
    """`1,2,3` / `1 2 3` → [1,2,3]，去重保序，容忍脏输入。"""
    out = []
    for x in str(raw or "").replace(" ", "").split(","):
        if x.isdigit() and int(x) > 0 and int(x) not in out:
            out.append(int(x))
    return out


def _compare_csv(cmp):
    """页面表格的同一份数据：一行一个实验，每个指标拆成 均值 / 标准差 / run 数。"""
    header = ["实验", "实验ID", "状态", "项目", "已结束 run", "seed", "Python", "GPU",
              "数据集", "代码快照"]
    for n in cmp["metric_names"]:
        header += ["%s 均值" % n, "%s 标准差" % n, "%s run 数" % n]
    rows = []
    for it in cmp["experiments"]:
        ds = "；".join("%s=%s" % (d.get("name") or d.get("id") or "?", d.get("version") or "-")
                       for d in it["datasets"]) or ""
        row = [it["title"], it["id"], it["status"], it["project_name"],
               it["finished_count"], it["seed"], it["python"], it["gpu"],
               ds, (it["git_sha"] or "")[:8]]
        for n in cmp["metric_names"]:
            m = it["metrics"].get(n) or {}
            row += [m.get("mean", ""), m.get("std", ""), m.get("n", "")]
        rows.append(row)
    return header, rows


@app.get("/compare")
@auth.login_required
def compare_page():
    """E8：跨实验对比视图（?ids=1,2,3）。没有合法 ids 时退化成选择页。"""
    _set_active("exp")
    ids = _compare_ids(request.args.get("ids"))
    cmp = db.compare_experiments(ids, uid=g._auth_user["id"]) if len(ids) >= 2 else None
    if cmp is None and len(ids) >= 2:
        # 给了 ids 但取不到：权限不足或已删除，不区分两种情况
        return render_template("workspace/compare.html", cmp=None, ids=ids,
                               candidates=db.list_experiments(uid=g._auth_user["id"]),
                               reason="这些实验不存在、已删除，或你没有访问权限"), 404
    return render_template("workspace/compare.html", cmp=cmp, ids=ids,
                           candidates=db.list_experiments(uid=g._auth_user["id"]))


@api_bp.get("/api/experiments/compare")
def api_exp_compare():
    ids = _compare_ids(request.args.get("ids"))
    cmp = db.compare_experiments(ids, uid=g._auth_user["id"])
    if not cmp:
        return jsonify({"error": "请选择 2–5 个有权限的实验"}), 400
    return jsonify(cmp)


@api_bp.get("/api/experiments/compare.csv")
def api_exp_compare_csv():
    ids = _compare_ids(request.args.get("ids"))
    cmp = db.compare_experiments(ids, uid=g._auth_user["id"])
    if not cmp:
        return jsonify({"error": "请选择 2–5 个有权限的实验"}), 400
    header, rows = _compare_csv(cmp)
    return _csv_response(header, rows,
                         "compare-%s.csv" % "-".join(str(i) for i in cmp["ids"]))


# ---------------- 蓝图注册（必须放在所有 @api_bp 路由定义之后）----------------
app.register_blueprint(api_bp)

# ---------------- 进程入口（必须最后）----------------
if __name__ == "__main__":
    cfg = config.load_config()["server"]
    port = int(os.environ.get("PORT", cfg["port"]))
    scheme = os.environ.get("REKIT_SCHEME", cfg.get("scheme", "https")).lower()
    bootstrap()
    threading.Thread(target=_reap_stale_runs, daemon=True, name="stale-reaper").start()
    threading.Thread(target=_budget_patrol_loop, daemon=True, name="budget-patrol").start()
    threading.Thread(target=_retention_loop, daemon=True, name="data-retention").start()
    threading.Thread(target=_reservation_patrol_loop, daemon=True,
                     name="reservation-patrol").start()
    threading.Thread(target=_run_queue_loop, daemon=True, name="run-queue").start()
    threading.Thread(target=_admin_stats_loop, daemon=True, name="admin-stats").start()
    ssl_context = None
    if scheme == "https":
        cert, key = crypto.ensure_tls_cert(
            os.path.join(ROOT_DIR, cfg.get("ssl_cert", "data/certs/local-cert.pem")),
            os.path.join(ROOT_DIR, cfg.get("ssl_key", "data/certs/local-key.pem")))
        ssl_context = (cert, key)
    print(f"\n  科研实验助手已启动 → {scheme}://{cfg['host']}:{port}\n")
    app.run(host=cfg["host"], port=port, threaded=True, debug=False,
            use_reloader=False, ssl_context=ssl_context)
