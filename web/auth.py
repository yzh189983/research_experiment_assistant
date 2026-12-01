"""认证 API：/api/auth/*（CLI / 脚本登录、当前用户、签发 token、自助注册）。

页面侧的表单登录在 `web/pages.py`，两边共用 `web.deps` 里的失败计数。
"""
import time

from flask import Blueprint, jsonify, request

from core import auth, db
from web.deps import (_auth_clear_fail, _auth_locked_for, _auth_record_fail,
                      _create_account, _rate_hit, _rate_key, _registration_enabled,
                      _too_many)

bp = Blueprint("auth", __name__)


@bp.post("/api/auth/login")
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


@bp.get("/api/auth/me")
def api_auth_me():
    u = auth.current_user()
    if not u:
        return jsonify({"error": "未登录"}), 401
    return jsonify({"id": u["id"], "username": u["username"], "role": u["role"]})


@bp.post("/api/auth/token")
def api_auth_token():
    """已登录（session）时签发/轮换 token，供网页端拿去配 CLI。"""
    u = auth.current_user()
    if not u:
        return jsonify({"error": "未登录"}), 401
    return jsonify({"token": auth.issue_token(u["id"])})


@bp.post("/api/auth/register")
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
