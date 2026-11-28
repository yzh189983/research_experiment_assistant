"""H5 日历共享：两档（给好友看 / 只读链接），都能随时关。

共享内容只有 `日期 / 标题 / 状态 / 预计工时`；
`note`（完成结果、没做的原因）、关联项目与实验一律不露。
逐条粒度由 `exp_plans.shared` 控制，默认 1。
"""
from __future__ import annotations

import secrets
import time
from datetime import date, timedelta

from core.social import friends
from core.storage import db

SCOPES = ("off", "friends")
MAX_DAYS = 90
_LINK_FIELDS = ("id", "token", "days", "views", "expires_at", "revoked", "created_at")


def scope_of(uid: int) -> str:
    profile = db.get_profile(uid) or {}
    scope = str(profile.get("calendar_scope") or "off")
    return scope if scope in SCOPES else "off"


def set_scope(uid: int, scope: str) -> bool:
    if scope not in SCOPES:
        return False
    profile = db.get_profile(uid) or {}
    profile["calendar_scope"] = scope
    db.save_profile(uid, profile)
    return True


def create_link(uid: int, days: int = 14):
    try:
        days = max(1, min(MAX_DAYS, int(days or 14)))
    except (TypeError, ValueError):
        days = 14
    token = secrets.token_urlsafe(18)
    now = time.time()
    sid = db.ex(
        """INSERT INTO calendar_shares(token,user_id,days,views,expires_at,revoked,created_at)
           VALUES(?,?,?,?,?,?,?)""",
        (token, int(uid), days, 0, now + days * 86400, 0, now))
    row = db.q1("SELECT * FROM calendar_shares WHERE id=?", (sid,))
    return _link_out(row)


def _link_out(row) -> dict:
    if not row:
        return {}
    row = dict(row)            # db.q 返回 sqlite3.Row，没有 .get
    out = {k: row.get(k) for k in _LINK_FIELDS if k in row}
    out["url"] = "/cal/" + str(row.get("token") or "")
    return out


def list_links(uid: int) -> list:
    rows = db.q("SELECT * FROM calendar_shares WHERE user_id=? ORDER BY id DESC LIMIT 20",
                (int(uid),))
    return [_link_out(r) for r in rows]


def revoke(uid: int, sid: int) -> bool:
    return db.ex_n(
        "UPDATE calendar_shares SET revoked=1 WHERE id=? AND user_id=?",
        (int(sid), int(uid))) > 0


def resolve_state(token: str):
    """把「链接为什么不可用」区分开：missing / revoked / expired / ok。

    页面按状态给不同码（过期 410、撤销 404），用户能看懂是「到期了」还是「被关了」。
    """
    token = str(token or "").strip()
    if not token or len(token) > 96:
        return "missing", None
    row = db.q1("SELECT * FROM calendar_shares WHERE token=?", (token,))
    if not row:
        return "missing", None
    if row["revoked"]:
        return "revoked", dict(row)
    if row["expires_at"] and float(row["expires_at"]) < time.time():
        return "expired", dict(row)
    return "ok", dict(row)


def resolve(token: str):
    """校验只读链接；返回分享记录的 dict（含 user_id），失效返回 None。"""
    state, row = resolve_state(token)
    if state != "ok":
        return None
    db.ex_n("UPDATE calendar_shares SET views=views+1 WHERE id=?", (row["id"],))
    return row


def friend_calendar(me: int, other: int, start: str, end: str):
    """好友视角：对方必须开了 friends 共享且你们是好友。"""
    me, other = int(me), int(other)
    if me == other:
        return {"owner": _owner(other), "items": db.list_shared_plans(me, start, end),
                "scope": "self"}
    if scope_of(other) != "friends":
        return None
    if not friends.are_friends(me, other):
        return None
    return {"owner": _owner(other),
            "items": db.list_shared_plans(other, start, end),
            "scope": "friends"}


def _owner(uid: int) -> dict:
    u = db.get_user(int(uid)) or {}
    return {"id": int(uid), "username": u.get("username") or ""}


def public_view(token: str):
    """只读链接视角：不校验登录，只校验 token 本身；窗口 = 今天起 days 天。"""
    row = resolve(token)
    if not row:
        return None
    days = int(row.get("days") or 14)
    start = date.today()
    end = start + timedelta(days=max(0, days - 1))
    return {"owner": _owner(row["user_id"]),
            "items": db.list_shared_plans(row["user_id"], start.isoformat(), end.isoformat()),
            "scope": "link", "days": days, "start": start.isoformat(),
            "end": end.isoformat(), "expires_at": row.get("expires_at")}
