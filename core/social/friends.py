"""H1 好友关系：申请、接受、拒绝、拉黑、备注名。

关系表按「一个方向一行」存：`requester_id` 发起、`addressee_id` 处理。
`accepted` 之后不区分方向，查询时两个方向都扫。
备注名 (`alias`) 是单向的，存在 `users.profile_json.friend_alias` 里，
不动关系表，避免「我改个备注把对方看到的也改了」。
"""
from __future__ import annotations

import json
import time

from core.storage import db

MAX_FRIENDS = 200            # 好友上限，防刷
MAX_PENDING = 50             # 待处理申请上限
RESEND_COOLDOWN = 7 * 24 * 3600   # 被拒后 7 天内不能重复申请

STATUS_LABEL = {
    "pending": "待处理",
    "accepted": "已是好友",
    "declined": "已拒绝",
    "blocked": "已拉黑",
}


def _pair(a: int, b: int):
    return (int(a), int(b), int(b), int(a))


def raw_between(a: int, b: int):
    """取两人之间的那一行关系（不分方向）。"""
    return db.q1(
        """SELECT * FROM friendships
           WHERE (requester_id=? AND addressee_id=?)
              OR (requester_id=? AND addressee_id=?)""",
        _pair(a, b))


def relation(me: int, other: int) -> dict:
    """给前端用的关系描述：none / pending_out / pending_in / accepted / declined / blocked。"""
    if not me or not other or int(me) == int(other):
        return {"status": "none", "id": 0}
    row = raw_between(me, other)
    if not row:
        return {"status": "none", "id": 0}
    if row["status"] == "accepted":
        return {"status": "accepted", "id": row["id"]}
    if row["status"] == "blocked":
        return {"status": "blocked", "id": row["id"]}
    if row["status"] == "declined":
        return {"status": "declined", "id": row["id"]}
    direction = "pending_out" if row["requester_id"] == int(me) else "pending_in"
    return {"status": direction, "id": row["id"]}


def are_friends(a: int, b: int) -> bool:
    return relation(a, b).get("status") == "accepted"


def friend_ids(uid: int) -> set:
    rows = db.q(
        """SELECT requester_id, addressee_id FROM friendships
           WHERE status='accepted' AND (requester_id=? OR addressee_id=?)""",
        (int(uid), int(uid)))
    out = set()
    for r in rows:
        out.add(r["addressee_id"] if r["requester_id"] == int(uid) else r["requester_id"])
    return out


def _alias_map(uid: int) -> dict:
    profile = db.get_profile(uid) or {}
    raw = profile.get("friend_alias") or {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v or "")[:40] for k, v in raw.items()}


def alias_of(uid: int, other: int) -> str:
    return _alias_map(uid).get(str(int(other)), "")


def set_alias(uid: int, other: int, alias: str) -> bool:
    profile = db.get_profile(uid) or {}
    mapping = profile.get("friend_alias")
    if not isinstance(mapping, dict):
        mapping = {}
    alias = str(alias or "").strip()[:40]
    if alias:
        mapping[str(int(other))] = alias
    else:
        mapping.pop(str(int(other)), None)
    profile["friend_alias"] = mapping
    db.save_profile(uid, profile)
    return True


def _user_public(uid: int) -> dict:
    from core.social import skills as skills_mod
    u = db.get_user(uid) or {}
    profile = db.get_profile(uid) or {}
    fields = str(profile.get("research_fields") or "")[:80]
    return {
        "id": u.get("id"),
        "username": u.get("username") or "",
        "research_fields": fields,
        "skills": skills_mod.of(uid),
    }


def search(me: int, term: str, limit: int = 10, skill: str = "") -> list:
    """用户名前缀 + 技能标签筛选，返回不含邮箱的最小信息。

    R4：`q` 为空但有 `skill` 时，按标签筛 discoverable 的人；
    两者都为空返回空，避免把全站用户列出来。
    """
    term = str(term or "").strip()
    skill = str(skill or "").strip()
    if len(term) < 2 and not skill:
        return []

    # M1：一条 SQL 把「用户 + 资料 + 与我的关系」一起取回，避免每人 3 次回库。
    sql = ("SELECT u.id, u.username, u.profile_json,"
           " f.requester_id AS rel_requester, f.status AS rel_status"
           " FROM users u LEFT JOIN friendships f"
           "   ON (f.requester_id=? AND f.addressee_id=u.id)"
           "   OR (f.addressee_id=? AND f.requester_id=u.id)"
           " WHERE u.id<>?")
    args = [int(me), int(me), int(me)]
    if len(term) >= 2:
        sql += " AND u.username LIKE ?"
        args.append(term + "%")
    sql += " ORDER BY u.username LIMIT ?"
    # 技能/可见性在内存里过滤，先多取一些候选
    args.append((int(limit) * (6 if skill else 1)) or 10)

    out = []
    from core.social import skills as skills_mod
    for r in db.q(sql, tuple(args)):
        try:
            profile = json.loads(r["profile_json"] or "{}") or {}
        except Exception:
            profile = {}
        if str(profile.get("discoverable", "1")) in ("0", "false", "False"):
            continue
        if skill and not skills_mod.matches_profile(profile, skill):
            continue
        out.append({
            "id": r["id"],
            "username": r["username"] or "",
            "research_fields": str(profile.get("research_fields") or "")[:80],
            "skills": skills_mod.of_profile(profile),
            "relation": _status_from_row(me, r),
        })
        if len(out) >= int(limit):
            break
    return out


def _status_from_row(me: int, row) -> str:
    """把联表查出的关系行翻译成与 `relation()` 一致的状态文案。"""
    status = row["rel_status"]
    if not status:
        return "none"
    if status == "pending":
        return "pending_out" if int(row["rel_requester"] or 0) == int(me) else "pending_in"
    return str(status)


def _discoverable(uid: int) -> bool:
    profile = db.get_profile(uid) or {}
    return str(profile.get("discoverable", "1")) not in ("0", "false", "False")


def request(me: int, username: str):
    """发起好友申请。返回 (ok, payload)；payload 里带 status 供前端更新按钮。"""
    me = int(me)
    target = db.get_user_by_name(str(username or "").strip())
    if not target:
        return False, {"error": "用户不存在"}
    other = int(target["id"])
    if other == me:
        return False, {"error": "不能加自己为好友"}
    if not _discoverable(other):
        return False, {"error": "对方关闭了被搜索，暂时无法添加"}

    row = raw_between(me, other)
    if row:
        st = row["status"]
        if st == "accepted":
            return True, {"status": "accepted", "message": "你们已经是好友"}
        if st == "blocked":
            return False, {"error": "无法向该用户发送申请"}
        if st == "pending" and row["requester_id"] == me:
            return True, {"status": "pending_out", "message": "申请已发送，等待对方处理"}
        if st == "pending" and row["addressee_id"] == me:
            # 对方先申请了我：我再申请一次视为接受
            _set_status(row["id"], "accepted")
            return True, {"status": "accepted", "message": "已互加为好友"}
        if st == "declined":
            if float(row["updated_at"] or 0) + RESEND_COOLDOWN > time.time():
                left = int((float(row["updated_at"] or 0) + RESEND_COOLDOWN - time.time()) / 86400) + 1
                return False, {"error": "对方刚拒绝过，%d 天后再试" % left}
            _set_status(row["id"], "pending", requester=me, addressee=other)
            return True, {"status": "pending_out", "message": "申请已重新发送"}

    if len(friend_ids(me)) >= MAX_FRIENDS:
        return False, {"error": "好友数量已达上限（%d）" % MAX_FRIENDS}
    pending = db.q1(
        "SELECT COUNT(*) AS c FROM friendships WHERE addressee_id=? AND status='pending'",
        (me,))
    if pending and int(pending["c"]) >= MAX_PENDING:
        return False, {"error": "待处理申请太多，先处理一下"}

    t = time.time()
    try:
        db.ex(
            """INSERT INTO friendships(requester_id,addressee_id,status,created_at,updated_at)
               VALUES(?,?,?,?,?)""",
            (me, other, "pending", t, t))
    except db.IntegrityError:
        # 并发下两边同时申请：谁先插进去算谁的，这里再读一次
        again = raw_between(me, other)
        if again and again["status"] == "accepted":
            return True, {"status": "accepted", "message": "已互加为好友"}
    return True, {"status": "pending_out", "message": "申请已发送"}


def _set_status(fid: int, status: str, requester=None, addressee=None):
    sets = ["status=?", "updated_at=?"]
    args = [status, time.time()]
    if requester is not None:
        sets.append("requester_id=?")
        args.append(int(requester))
    if addressee is not None:
        sets.append("addressee_id=?")
        args.append(int(addressee))
    args.append(int(fid))
    return db.ex_n("UPDATE friendships SET %s WHERE id=?" % ",".join(sets),
                   tuple(args)) > 0


def answer(me: int, fid: int, action: str):
    """处理一条待处理申请：accept / decline / block。"""
    row = db.q1("SELECT * FROM friendships WHERE id=?", (int(fid),))
    if not row or row["addressee_id"] != int(me):
        return False, {"error": "申请不存在或已处理"}
    if row["status"] != "pending":
        return False, {"error": "该申请已处理过"}
    if action == "accept":
        _set_status(fid, "accepted")
        return True, {"status": "accepted", "message": "已添加为好友"}
    if action == "decline":
        _set_status(fid, "declined")
        return True, {"status": "declined", "message": "已拒绝"}
    if action == "block":
        _set_status(fid, "blocked")
        return True, {"status": "blocked", "message": "已拉黑"}
    return False, {"error": "未知操作"}


def block(me: int, other: int):
    """直接拉黑（不要求先有申请）；已有关系就改状态，没有就插一条 blocked。"""
    me, other = int(me), int(other)
    if me == other:
        return False, {"error": "不能拉黑自己"}
    if not db.get_user(other):
        return False, {"error": "用户不存在"}
    row = raw_between(me, other)
    if row:
        _set_status(row["id"], "blocked")
    else:
        t = time.time()
        db.ex("""INSERT INTO friendships(requester_id,addressee_id,status,created_at,updated_at)
                 VALUES(?,?,?,?,?)""", (me, other, "blocked", t, t))
    db.add_audit(0, "social", "拉黑好友", {"peer": other}, uid=me)
    return True, {"status": "blocked", "message": "已拉黑，对方无法再给你发消息"}


def unfriend(me: int, fid: int):
    row = db.q1("SELECT * FROM friendships WHERE id=?", (int(fid),))
    if not row or int(me) not in (row["requester_id"], row["addressee_id"]):
        return False, {"error": "关系不存在"}
    db.ex_n("DELETE FROM friendships WHERE id=?", (int(fid),))
    return True, {"status": "none", "message": "已删除好友"}


def list_friends(me: int) -> list:
    rows = db.q(
        """SELECT f.*, u.username,
                  CASE WHEN f.requester_id=? THEN f.addressee_id ELSE f.requester_id END AS peer_id
           FROM friendships f
           JOIN users u ON u.id = CASE WHEN f.requester_id=? THEN f.addressee_id ELSE f.requester_id END
           WHERE f.status='accepted' AND (f.requester_id=? OR f.addressee_id=?)
           ORDER BY u.username""",
        (int(me), int(me), int(me), int(me)))
    aliases = _alias_map(me)
    from core.social import skills as skills_mod
    out = []
    for r in rows:
        peer = int(r["peer_id"])
        profile = db.get_profile(peer) or {}
        out.append({
            "id": peer,
            "fid": r["id"],
            "username": r["username"],
            "alias": aliases.get(str(peer), ""),
            "research_fields": str(profile.get("research_fields") or "")[:80],
            "skills": skills_mod.of(peer),
        })
    return out


def pending_in(me: int) -> list:
    rows = db.q(
        """SELECT f.*, u.username FROM friendships f JOIN users u ON u.id=f.requester_id
           WHERE f.addressee_id=? AND f.status='pending' ORDER BY f.id DESC""",
        (int(me),))
    return [{"fid": r["id"], "id": r["requester_id"], "username": r["username"],
             "created_at": r["created_at"]} for r in rows]


def pending_out(me: int) -> list:
    rows = db.q(
        """SELECT f.*, u.username FROM friendships f JOIN users u ON u.id=f.addressee_id
           WHERE f.requester_id=? AND f.status='pending' ORDER BY f.id DESC""",
        (int(me),))
    return [{"fid": r["id"], "id": r["addressee_id"], "username": r["username"],
             "created_at": r["created_at"]} for r in rows]


def suggested(me: int, limit: int = 6) -> list:
    """「可能认识」：好友的好友里、还不是好友的人。不做推荐算法，只做一跳。"""
    friends = friend_ids(me)
    if not friends:
        return []
    counts = {}
    for fid in friends:
        for peer in friend_ids(fid):
            if peer == int(me) or peer in friends:
                continue
            counts[peer] = counts.get(peer, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:int(limit)]
    out = []
    for uid, mutual in ranked:
        info = _user_public(uid)
        info["mutual"] = mutual
        info["relation"] = relation(me, uid)["status"]
        out.append(info)
    return out
