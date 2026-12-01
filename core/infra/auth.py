"""鉴权层：session（浏览器）+ Bearer token（CLI/脚本）+ WebSocket 握手校验。

依赖 werkzeug 的密码哈希（Flask 自带，无需额外装包）。
"""
import base64
import functools
import hashlib
import hmac
import os
import secrets
import struct
import time

from flask import g, jsonify, redirect, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

import config
from core import crypto, db

SESSION_KEY = "uid"
TOKEN_FILE_NAME = "cli_token"


def token_path():
    import os
    return os.path.join(config.DATA_DIR, TOKEN_FILE_NAME)


# ---------------- 密码 ----------------
# T28：首选 argon2id（argon2-cffi，内存硬、抗 GPU 爆破，参数取 OWASP 推荐
# m=19MiB, t=2, p=1）；没装依赖时退回 werkzeug 的 scrypt，功能不受影响。
# 老哈希（pbkdf2 / scrypt / 旧参数 argon2）在下次登录成功时就地重写，用户无感。
try:
    from argon2 import PasswordHasher
    from argon2.exceptions import InvalidHash, VerificationError, VerifyMismatchError

    _ARGON2 = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)
    PASSWORD_METHOD = "argon2id"
except Exception:                       # pragma: no cover - 缺依赖时的回退路径
    _ARGON2 = None
    PASSWORD_METHOD = "scrypt"


def hash_password(pw):
    if _ARGON2 is not None:
        return _ARGON2.hash(str(pw))
    return generate_password_hash(pw, method=PASSWORD_METHOD)


def _argon2_ok(stored, pw):
    if _ARGON2 is None:
        return False
    try:
        _ARGON2.verify(stored, str(pw))
        return True
    except (VerifyMismatchError, VerificationError, InvalidHash):
        return False
    except Exception:
        return False


def need_rehash(stored):
    """当前哈希是否落后于首选算法/参数（用于登录后透明升级）。"""
    stored = str(stored or "")
    if not stored:
        return False
    if _ARGON2 is not None:
        if not stored.startswith("$argon2"):
            return True
        try:
            return _ARGON2.check_needs_rehash(stored)
        except Exception:
            return True
    return not stored.startswith(PASSWORD_METHOD + ":")


def verify_password(user, pw):
    try:
        stored = user["password_hash"] or ""
    except Exception:
        return False
    if not stored:
        return False
    if stored.startswith("$argon2"):
        ok = _argon2_ok(stored, pw)
    else:
        try:
            ok = check_password_hash(stored, pw)
        except Exception:
            return False
    if ok and need_rehash(stored):
        # 透明升级：老 pbkdf2/scrypt 哈希在本次登录后换成 argon2id
        try:
            db.update_user(user["id"], password_hash=hash_password(pw))
        except Exception:
            pass
    return ok


# ---------------- API token ----------------
def _token_digest(token, salt):
    return hashlib.sha256(f"{salt}:{token}".encode()).hexdigest()


def _token_lookup(token):
    """T6：不可逆的定位哈希，配合 users.token_lookup 唯一索引，避免逐个用户比较。"""
    return hashlib.sha256(f"lookup:{token}".encode()).hexdigest()


def issue_token(uid, save_local=False, scope="write", days=0):
    """生成新 token，只把摘要存库，明文返回给调用方。

    E9：scope=read 时该 token 只能读（GET/HEAD），days>0 时到期自动失效。
    """
    token = secrets.token_urlsafe(32)
    salt = secrets.token_hex(16)
    db.update_user(uid, api_token_hash=_token_digest(token, salt), token_salt=salt,
                   token_lookup=_token_lookup(token))
    try:
        db.set_token_policy(uid, scope=scope, days=days)
    except Exception:
        pass          # 老库还没迁移到 v12 时不影响签发
    if save_local:
        import os
        config.ensure_dirs()
        p = token_path()
        with open(p, "w", encoding="utf-8") as f:
            f.write(crypto.encrypt(token.strip()))
        try:
            os.chmod(p, 0o600)
        except Exception:
            pass
    return token


def revoke_token(uid):
    db.update_user(uid, api_token_hash="", token_salt="", token_lookup="")
    try:
        import os
        os.remove(token_path())
    except Exception:
        pass


def read_local_token():
    try:
        with open(token_path(), "r", encoding="utf-8") as f:
            return crypto.decrypt(f.read().strip())
    except Exception:
        return ""


def migrate_local_token():
    """把历史上明文保存的 data/cli_token 原地加密。"""
    try:
        with open(token_path(), "r", encoding="utf-8") as f:
            raw = f.read().strip()
    except Exception:
        return
    if not raw or raw.startswith(crypto.PREFIX):
        return
    with open(token_path(), "w", encoding="utf-8") as f:
        f.write(crypto.encrypt(raw))
    try:
        import os
        os.chmod(token_path(), 0o600)
    except Exception:
        pass


def _token_expired(u):
    """E9：token 是否过期（0 表示长期有效）。"""
    exp = float(u.get("token_expires_at") or 0)
    return bool(exp and time.time() > exp)


def user_by_token(token):
    if not token:
        return None
    # T6：先按不可逆定位哈希走唯一索引；老库没有该值时退化为一次全表扫描并回填。
    hit = db.q1("SELECT id FROM users WHERE token_lookup=? AND api_token_hash!=''",
                (_token_lookup(token),))
    if hit:
        u = db.get_user(hit["id"])
        if u and hmac.compare_digest(_token_digest(token, u.get("token_salt") or ""),
                                     u.get("api_token_hash") or ""):
            return None if _token_expired(u) else u
        return None
    rows = db.q("SELECT * FROM users WHERE api_token_hash!=''")
    for r in rows:
        u = dict(r)
        if hmac.compare_digest(_token_digest(token, u.get("token_salt") or ""),
                               u["api_token_hash"]):
            try:
                db.update_user(u["id"], token_lookup=_token_lookup(token))
            except Exception:
                pass
            return None if _token_expired(u) else u
    return None


# ---------------- 登录态解析 ----------------
def _bearer_token():
    h = request.headers.get("Authorization", "")
    if h.lower().startswith("bearer "):
        return h[7:].strip()
    return ""


def current_user():
    """返回当前登录用户 dict，未登录返回 None。优先 session，其次 Bearer/query token。"""
    if getattr(g, "_auth_user", None) is not None:
        return g._auth_user
    user = None
    uid = session.get(SESSION_KEY)
    if uid:
        # E9：登录设备被踢下线后，旧 session 立即失效
        sid = session.get("sid")
        if sid and not db.session_alive(sid, uid):
            session.clear()
            uid = None
        if uid:
            user = db.get_user(uid)
    if not user:
        token = _bearer_token() or request.args.get("token", "")
        if token:
            user = user_by_token(token)
    if user:
        g._auth_user = user
        g._auth_via_token = bool(_bearer_token() or request.args.get("token", ""))
        # 同步到 config 上下文，db 层据此自动过滤
        config.set_current_uid(user["id"])
    return user


def login_user(uid, remember=False):
    session.clear()
    session[SESSION_KEY] = int(uid)
    session.permanent = bool(remember)
    # E9：一个会话 = 一台设备，可在「账号安全」页单独踢下线
    try:
        session["sid"] = db.create_user_session(
            uid, ip=request.remote_addr or "", ua=request.headers.get("User-Agent", ""))
    except Exception:
        pass
    db.update_user(uid, last_login=db.now())
    g._auth_user = db.get_user(uid)
    config.set_current_uid(int(uid))


def logout_user():
    session.clear()
    g._auth_user = None
    config.set_current_uid(None)


# ---------------- 装饰器 ----------------
def login_required(fn):
    """页面用：未登录跳转 /login，记录 next。"""

    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        if not current_user():
            return redirect(url_for("pages.login_page", next=request.full_path.rstrip("?&")))
        return fn(*args, **kwargs)

    return wrapped


def api_required(fn):
    """API 用：未登录返回 401 JSON。"""

    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        if not current_user():
            return jsonify({"error": "未登录或登录已失效，请先登录"}), 401
        return fn(*args, **kwargs)

    return wrapped


# ---------------- 初始化 ----------------
def ensure_admin():
    """首次启动创建 admin，密码取环境变量 REKIT_ADMIN_PASSWORD，否则随机并落盘提示。"""
    if db.count_users() > 0:
        return None
    import os
    pw = os.environ.get("REKIT_ADMIN_PASSWORD") or secrets.token_urlsafe(10)
    uid = db.add_user("admin", hash_password(pw), role="admin")
    if not os.environ.get("REKIT_ADMIN_PASSWORD"):
        p = os.path.join(config.DATA_DIR, "admin_initial_password.txt")
        with open(p, "w", encoding="utf-8") as f:
            f.write(f"username: admin\npassword: {crypto.encrypt(pw)}\n")
        try:
            os.chmod(p, 0o600)
        except Exception:
            pass
        print("\n  [auth] 已创建管理员 admin，初始密码已加密；用 ./rekit admin-password 查看\n")
    return pw


def migrate_admin_password_file():
    """把历史上明文保存的初始密码文件原地加密。"""
    path = os.path.join(config.DATA_DIR, "admin_initial_password.txt")
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except Exception:
        return
    changed = False
    for i, line in enumerate(lines):
        if line.strip().startswith("password:"):
            pw = line.split(":", 1)[1].strip()
            if pw and not pw.startswith(crypto.PREFIX):
                lines[i] = f"password: {crypto.encrypt(pw)}\n"
                changed = True
    if changed:
        with open(path, "w", encoding="utf-8") as f:
            f.writelines(lines)


def get_initial_admin_password():
    """读取并解密 admin 初始密码文件（若已改密，此值可能失效）。"""
    try:
        with open(os.path.join(config.DATA_DIR, "admin_initial_password.txt"),
                  "r", encoding="utf-8") as f:
            for line in f:
                if line.strip().startswith("password:"):
                    return crypto.decrypt(line.split(":", 1)[1].strip())
    except Exception:
        pass
    return ""


# ---------------- 只读观察链接 ----------------
def _observe_key():
    return hashlib.sha256(config.get_or_create_secret_key().encode("utf-8")).digest()


def make_observe_token(uid, exp_id, ttl_sec=7 * 24 * 3600):
    expires = int(time.time()) + int(ttl_sec)
    payload = f"{uid}:{exp_id}:{expires}"
    sig = hmac.new(_observe_key(), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:16]
    raw = f"{payload}:{sig}"
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def verify_observe_token(token):
    """返回 (uid, exp_id)，签名无效或过期返回 None。"""
    try:
        raw = base64.urlsafe_b64decode(str(token) + "=" * (-len(token) % 4)).decode("utf-8")
        uid_s, exp_s, expires_s, sig = raw.split(":")
        payload = f"{uid_s}:{exp_s}:{expires_s}"
        expected = hmac.new(_observe_key(), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:16]
        if not hmac.compare_digest(sig, expected) or int(expires_s) < time.time():
            return None
        return int(uid_s), int(exp_s)
    except Exception:
        return None


# ---------------- 增强分享链接 ----------------
def make_share_token():
    """生成不可预测的分享 token（独立入库，可撤销/计数）。"""
    return "s_" + secrets.token_urlsafe(18)


SHARE_KDF_ROUNDS = 120_000          # 无 argon2 依赖时 PBKDF2-HMAC-SHA256 轮数


def hash_share_password(password, salt):
    """分享链接密码：argon2id 优先（盐由 PH 随机生成，salt 混入待哈希串），
    无依赖时退回 PBKDF2-HMAC-SHA256，格式 pbkdf2:<轮数>:<hex>。"""
    secret = "%s:%s" % (salt, password)
    if _ARGON2 is not None:
        return _ARGON2.hash(secret)
    digest = hashlib.pbkdf2_hmac(
        "sha256", str(password).encode("utf-8"), str(salt).encode("utf-8"), SHARE_KDF_ROUNDS)
    return "pbkdf2:%d:%s" % (SHARE_KDF_ROUNDS, digest.hex())


def share_hash_needs_rehash(password_hash):
    """分享密码哈希是否需要升级（老裸 sha256 / pbkdf2 / 旧 argon2 参数）。"""
    stored = str(password_hash or "")
    if not stored:
        return False
    if _ARGON2 is None:
        return not stored.startswith("pbkdf2:")
    if not stored.startswith("$argon2"):
        return True
    try:
        return _ARGON2.check_needs_rehash(stored)
    except Exception:
        return True


def verify_share_password(password, salt, password_hash):
    """兼容三种格式：argon2id、pbkdf2:<rounds>:<hex>、老 salt+sha256 的裸 hex。"""
    if not password_hash:
        return True
    pw = str(password or "")
    stored = str(password_hash)
    if stored.startswith("$argon2"):
        return _argon2_ok(stored, "%s:%s" % (salt, pw))
    if stored.startswith("pbkdf2:"):
        try:
            _, rounds_s, hexd = stored.split(":", 2)
            expect = hashlib.pbkdf2_hmac(
                "sha256", pw.encode("utf-8"), str(salt).encode("utf-8"), int(rounds_s)).hex()
        except Exception:
            return False
        return hmac.compare_digest(expect, hexd)
    legacy = hashlib.sha256((str(salt) + pw).encode("utf-8")).hexdigest()
    return hmac.compare_digest(legacy, stored)

# ---------------- E9 两步验证（TOTP，RFC 6238，纯标准库） ----------------
def new_totp_secret():
    """生成 20 字节随机密钥（base32，去掉补位符，Google Authenticator 可直接扫）。"""
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def totp_code(secret, ts=None, digits=6, step=30):
    """按时间片算 6 位验证码。密钥非法时返回空串。"""
    secret = str(secret or "").strip().upper().replace(" ", "")
    if not secret:
        return ""
    pad = "=" * (-len(secret) % 8)
    try:
        key = base64.b32decode(secret + pad)
    except Exception:
        return ""
    counter = int((ts if ts is not None else time.time()) // step)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    off = digest[-1] & 0x0F
    num = (struct.unpack(">I", digest[off:off + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(num).zfill(digits)


def totp_verify(secret, code, window=1):
    """校验验证码，允许前后各 window 个时间片（容忍手机时钟漂移）。"""
    code = str(code or "").strip().replace(" ", "")
    if not secret or len(code) != 6 or not code.isdigit():
        return False
    t = time.time()
    return any(hmac.compare_digest(totp_code(secret, t + i * 30), code)
               for i in range(-window, window + 1))


def totp_secret_of(user):
    """取用户密钥（落库时用 crypto 加密，这里解密；旧明文也能读）。"""
    raw = str((user or {}).get("totp_secret") or "")
    if not raw:
        return ""
    try:
        return crypto.decrypt(raw) if raw.startswith(crypto.PREFIX) else raw
    except Exception:
        return ""


def provisioning_uri(user, secret, issuer="Rekit"):
    """otpauth:// 链接，前端画成二维码。"""
    from urllib.parse import quote
    name = str((user or {}).get("username") or "user")
    return ("otpauth://totp/%s:%s?secret=%s&issuer=%s&digits=6&period=30"
            % (quote(issuer), quote(name), secret, quote(issuer)))


def enable_totp(user, secret):
    """开启两步验证：密钥加密后落库。"""
    db.save_totp_secret(user["id"], crypto.encrypt(secret), enabled=True)


def disable_totp(user):
    db.save_totp_secret(user["id"], "", enabled=False)


def totp_enabled(user):
    return bool(int((user or {}).get("totp_enabled") or 0))
