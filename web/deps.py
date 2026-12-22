"""Web 层公共依赖：权限校验、失败响应、后台任务、CSV 输出。

拆 `app.py` 时最先下沉这一层：各路由模块（`web/artifacts.py` / `web/runs.py` /
`web/kaka.py` / `web/reports.py`）都只依赖这里，绝不 import `app`，否则就是循环导入。

注意：这里的函数语义与原 `app.py` 中的实现逐行一致，改动任何一个都会影响所有路由，
所以只允许「搬位置」，不允许「顺手优化」。
"""
import csv
import io
import itertools
import json
import logging
import os
import re
import secrets
import threading
import time
from urllib.parse import quote
from datetime import date, timedelta

from flask import Response, abort, jsonify, request, url_for

import config
from core import auth, bus, crypto, db, ssh_runner

log = logging.getLogger("rekit.web")


def _boot_flags():
    """(scheme, force_https)：与 app.py 启动时一致的协议判定，供页面拼绝对链接。"""
    cfg = config.load_global_config()
    scheme = os.environ.get("REKIT_SCHEME", cfg["server"].get("scheme", "http")).lower()
    force = os.environ.get(
        "REKIT_FORCE_HTTPS",
        str(cfg["server"].get("force_https", scheme == "https"))).lower() \
        not in ("0", "false", "no")
    return scheme, force


# 一次参数网格批量运行的上限（与前端提示保持一致）
MAX_BATCH = 24
# 兼容 app.py 的旧名字，搬模块期间两处都在用
_MAX_BATCH = MAX_BATCH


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
                log.exception("后台任务 %s 失败", kind)
                msg = crypto.redact(f"{kind} 失败：{e}")
                bus.publish(exp_id, {"type": "job", "kind": kind, "state": "error", "error": msg})
                bus.note(exp_id, msg, "error")
                db.add_event(exp_id, None, msg, kind="error", level="error")

    threading.Thread(target=runner, daemon=True).start()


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


def _csv_response(header, rows, filename):
    """Excel 友好的 CSV：BOM 防中文乱码，CRLF 换行；None 写成空串。"""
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
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(header)
    for row in rows:
        writer.writerow(["" if v is None else v for v in row])
    return buf.getvalue()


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


def _copilot_gate(exp, expected):
    if exp.get("mode") != "copilot":
        return None
    checkpoint = exp.get("checkpoint") or ""
    if checkpoint and checkpoint != expected:
        return f"副驾驶模式：请先在「{checkpoint}」检查点确认后再继续"
    return None


def _max_active_runs():
    """同时允许跑几个 run（默认 2，避免多个实验一起抢 GPU/LLM）。"""
    try:
        return max(1, int(os.environ.get("REKIT_MAX_ACTIVE_RUNS", "2")))
    except (TypeError, ValueError):
        return 2


def _job_run(exp_id, run_id, host_id, code, seed=42, params=None, purpose="full"):
    """A1：抢到租约才执行；租约随监控线程一直续到 run 结束。

    抢不到说明另一个进程（或另一个 worker）已经在跑这个 run，
    这里直接放弃，不重复部署、不覆盖别人的状态。

    H3：purpose='smoke' 表示试跑，会注入 REKIT_SMOKE=1 并走短超时。
    """
    from core.execution import monitor, worker
    owner = worker.owner_id()
    fencing = db.acquire_lease(run_id, owner)
    if not fencing:
        lease = db.get_lease(run_id) or {}
        log.warning("run=%s 已由 %s 持有执行权，跳过", run_id, lease.get("owner"))
        return False
    monitor.set_lease(run_id, owner, fencing)
    worker.start_heartbeat(run_id, owner, fencing)
    try:
        ssh_runner.deploy_and_launch(run_id, host_id, exp_id, code, seed=seed,
                                     params=params, purpose=purpose)
    except Exception:
        db.release_lease(run_id, owner, fencing)
        monitor.revoke_lease(run_id, owner, fencing)
        raise
    return True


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


def _compare_ids(raw):
    """`1,2,3` / `1 2 3` → [1,2,3]，去重保序，容忍脏输入。"""
    out = []
    for x in str(raw or "").replace(" ", "").split(","):
        if x.isdigit() and int(x) > 0 and int(x) not in out:
            out.append(int(x))
    return out


def _fmt_num(value):
    try:
        n = float(value)
    except (TypeError, ValueError):
        return str(value)
    return str(int(n)) if n.is_integer() else f"{n:g}"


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


# ---------------- T4 / T5：进程内限流 ----------------
_RATE_LOCK = threading.Lock()
_AUTH_FAILS = {}      # key -> {"fails": n, "lock_until": ts}
_RATE_HITS = {}       # key -> [ts, ...] 滑动窗口

SHARE_PWD_MAX_FAIL = 10
SHARE_PWD_FAIL_WINDOW = 600


def _client_ip():
    ip = (request.headers.get("X-Forwarded-For") or request.remote_addr or "")
    return ip.split(",")[0].strip() or "unknown"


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


def _rate_key(prefix, extra=""):
    return f"{prefix}|{_client_ip()}|{extra}"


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


def _registration_enabled():
    return bool(config.load_global_config()["auth"].get("allow_registration", True))


def _safe_next(nxt):
    nxt = nxt or ""
    # 没有 next 时默认落到实验台（IA1：工作台已并入 `/`）；有 next（来自 login_required 的原访问页）则尊重它
    return nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("pages.index")


def _safe_url(value):
    value = str(value or "").strip()
    return value if value.lower().startswith(("http://", "https://")) else ""


_PROFILE_FIELDS = (
    "name", "title", "affiliation", "research_fields", "keywords",
    "bio", "skills", "education", "experience", "email",
    "orcid", "scholar", "github", "website",
)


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


def _safe_json(raw, default=None):
    """把库里存的 JSON 字符串解析成对象；坏数据退回默认值，不让模板列表整页挂掉。"""
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw or "")
    except Exception:
        return default if default is not None else {}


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


def current_user_ok():
    return auth.current_user() is not None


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


_AVATAR_MAX_BYTES = 4 * 1024 * 1024
_AVATAR_ALLOWED = {"image/png", "image/jpeg", "image/webp"}
