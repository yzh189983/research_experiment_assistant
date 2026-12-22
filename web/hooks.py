"""应用级钩子：HTTPS 跳转、请求上下文、CSRF、统一错误响应、静态指纹、模板全局。

原来都挂在 `app.py` 的 `@app.before_request` / `@app.errorhandler` 等装饰器上；
拆成模块后由 `register(app)` 一次性接线。注册顺序就是执行顺序，不能调换：

    1. `_force_https`       —— 最先，http 直接 308 跳走
    2. `_load_user`         —— 解析用户 + request_id
    3. `_csrf_origin_guard` —— 写请求的 Origin / CSRF 校验（依赖第 2 步的 session）
"""
import gzip as _gzip_mod
import hashlib
import json
import logging
import os
import secrets
import threading
import time
from urllib.parse import urlparse

from flask import (current_app, g, jsonify, redirect, render_template, request,
                   session, url_for)
from werkzeug.exceptions import HTTPException

import config
from core import auth, db, report
from core.errors import error_code_for
from web.constants import STATUS_MAP as _STATUS_MAP
from web.deps import _avatar_url, _boot_flags, log

# 启动时快照一次系统配置：与原 app.py 的 `_BOOT_CFG` 行为一致（不在请求里读盘）
BOOT_CFG = config.load_global_config()
SCHEME, FORCE_HTTPS = _boot_flags()

# 不需要登录就能访问的 API（其余 /api/* 在 _load_user 里统一拦）
_API_PUBLIC = {"/api/auth/login", "/api/auth/register"}

_ASSET_CACHE = {}
_ASSET_LOCK = threading.Lock()


def _force_https():
    if not FORCE_HTTPS or request.is_secure:
        return None
    if (BOOT_CFG["security"].get("trust_proxy")
            and request.headers.get("X-Forwarded-Proto", "").lower() == "https"):
        return None
    return redirect(request.url.replace("http://", "https://", 1), code=308)


def _unhandled_error(e):
    """T7：/api/* 的未捕获异常统一返回 JSON 500（带 request_id，不回传 traceback）。"""
    if isinstance(e, HTTPException):
        return e
    rid = getattr(g, "request_id", "") or "-"
    try:
        log.exception("[%s] 未处理异常 %s %s", rid, request.method, request.path)
    except Exception:
        pass
    if request.path.startswith("/api/"):
        return jsonify({"error": "服务器内部错误", "request_id": rid}), 500
    raise e


def _security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    if SCHEME == "https":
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
        resp.set_data(json.dumps(data, ensure_ascii=False))
        resp.headers["Content-Type"] = "application/json; charset=utf-8"
    except Exception:
        # 编码只是锦上添花，任何失败都不该影响原响应
        pass
    return resp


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


def _csrf_origin_guard():
    """T3：POST/PUT/PATCH/DELETE 的 /api/* 请求必须通过 Origin 校验。

    浏览器同源 POST 会带 Origin（与 Host 相同即通过）；curl / CLI 无 Origin 直接放行。
    与 WebSocket 握手复用同一套 `_origin_allowed()` 白名单。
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


def _origin_allowed():
    """Origin 白名单：同源放行，`security.allowed_origins` 里的外部域名也放行。"""
    origin = request.headers.get("Origin") or request.headers.get("Sec-WebSocket-Origin")
    if not origin:
        return True
    o = urlparse(origin)
    allowed = {request.host.lower()}
    for item in (BOOT_CFG["security"].get("allowed_origins") or []):
        allowed.add(str(item).lower())
    if o.netloc.lower() not in allowed:
        return False
    if SCHEME == "https" and o.scheme not in ("https", "wss"):
        return False
    return True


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


def _asset_url(filename):
    """T30：给静态资源带上内容指纹，配合一年期缓存头实现可靠失效。

    指纹取 (mtime, size)，改文件即换 URL；进程内缓存，热更新也能生效。
    """
    try:
        st = os.stat(os.path.join(current_app.static_folder, filename))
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


def status_badge(st):
    cls, label = _STATUS_MAP.get(st, ("idle", st or "未知"))
    return f'<span class="badge {cls}"><i class="dot"></i>{label}</span>'


def status_label(st):
    """F1：只取状态文案（不含徽章 HTML），首页卡片最近运行一行用。"""
    return _STATUS_MAP.get(st, ("idle", st or "未知"))[1]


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


def _too_large(e):
    """J2：超过全局上传上限时返回可读 JSON（API）或普通文本，而不是默认 HTML 错误页。"""
    msg = "上传内容超过大小上限（单个预测文件最多 32MB；模型文稿等其它上传上限 12MB）"
    if request.path.startswith("/api/"):
        return jsonify({"error": msg}), 413
    return msg, 413


def _ts_filter(value):
    return report.db_time(value)


def _ds_filter(value):
    return value.get("name", "") if isinstance(value, dict) else str(value)


def _not_found(e):
    if request.path.startswith("/api/"):
        return jsonify({"error": "资源不存在或无权限访问"}), 404
    return render_template("errors/error.html", code=404, title="这个页面不存在",
                           tip="链接可能已被删除或过期。复核链接只有收到邀请的人能打开；"
                               "「请好友复核」页只有实验发起人能进。"), 404


def _forbidden(e):
    if request.path.startswith("/api/"):
        return jsonify({"error": "当前项目角色无权执行此操作"}), 403
    return render_template("errors/error.html", code=403, title="没有权限打开",
                           tip="这条内容不属于当前账号，或对方已经撤销了分享。"
                               "换用被邀请的账号登录，或回到好友页继续。"), 403


_access_log = logging.getLogger("rekit.access")


def _access_start():
    g._access_t0 = time.time()


def _access_finish(resp):
    """A8：一条访问日志带全 方法/路径/状态/耗时/用户，JSON 模式下直接可查。"""
    t0 = getattr(g, "_access_t0", None)
    if t0 is None:
        return resp
    if request.path.startswith("/static/") or request.path == "/healthz":
        return resp
    dur = round((time.time() - t0) * 1000, 1)
    user = getattr(g, "_auth_user", None) or {}
    try:
        _access_log.info("%s %s %s %.1fms", request.method, request.path,
                         resp.status_code, dur,
                         extra={"method": request.method, "path": request.path,
                                "status": resp.status_code, "duration_ms": dur,
                                "user_id": user.get("id") or 0})
    except Exception:
        pass
    return resp


_COMPRESSIBLE = ("application/json", "text/html", "text/plain", "text/css",
                 "text/javascript", "application/javascript", "image/svg+xml")


def _gzip_response(resp):
    """A8：对文本响应做 gzip；SSE / 下载流 / 已编码响应一律跳过。

    跳过流式响应是硬要求：压缩会攒满缓冲区，实时日志就变成「跑完才出」，
    还会把 `text/event-stream` 的分帧打乱。
    """
    try:
        if resp.direct_passthrough or resp.status_code < 200 \
                or resp.status_code in (204, 304):
            return resp
        if "gzip" not in (request.headers.get("Accept-Encoding") or "").lower():
            return resp
        if resp.headers.get("Content-Encoding"):
            return resp
        if resp.mimetype == "text/event-stream" or resp.mimetype not in _COMPRESSIBLE:
            return resp
        data = resp.get_data()
        if len(data) < 1024:          # 小响应压缩反而更大
            return resp
        packed = _gzip_mod.compress(data, 6)
        if len(packed) >= len(data):
            return resp
        resp.set_data(packed)
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Content-Length"] = str(len(packed))
        resp.headers["Vary"] = "Accept-Encoding"
    except Exception:
        pass                          # 压缩失败不影响原响应
    return resp


def register(app):
    """把上面这些钩子接到 app 上；调用点只有 `app.py` 一处。"""
    app.before_request(_force_https)
    app.before_request(_access_start)
    app.before_request(_load_user)
    app.before_request(_csrf_origin_guard)
    # after_request 后注册先执行：gzip 放最前注册 → 最后执行，压到的是最终字节
    app.after_request(_gzip_response)
    app.after_request(_security_headers)
    app.after_request(_attach_error_code)
    app.after_request(_access_finish)
    app.errorhandler(Exception)(_unhandled_error)
    app.errorhandler(404)(_not_found)
    app.errorhandler(403)(_forbidden)
    app.errorhandler(413)(_too_large)
    app.context_processor(_inject_user)
    app.template_filter("timestamp")(_ts_filter)
    app.template_filter("dataset_name")(_ds_filter)
    app.jinja_env.globals["statusBadge"] = status_badge
    app.jinja_env.globals["statusLabel"] = status_label
