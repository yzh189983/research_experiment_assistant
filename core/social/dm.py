"""H2 一对一私信。

不建会话表：用有序对 `pair_key='min:max'` 把两人之间的消息串起来，
会话列表在读取时按 `MAX(id)` 聚合。好友关系是发送的硬前提。
"""
from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path

import config
from core.social import cards, friends
from core.storage import db

MAX_LEN = 2000
RECALL_WINDOW = 120  # 秒
MAX_BROADCAST = 10    # R2 一次最多发给 10 位好友
KINDS = {"text", "experiment_card", "calendar_card", "project_invite",
         "image", "file", "review_invite", "digest_card", "conclusion_card"}
MAX_DIGEST = 8000     # R7 摘要卡只存渲染文本

# 附件落盘目录：<数据根>/dm_uploads/<token><ext>，token 随机不可猜
def upload_dir():
    """私信附件目录：每次现算，不缓存 Path。

    数据根在运行期可能被切换（测试隔离、rekit unpack 后重启），
    模块级缓存会让附件写进旧根，搬迁时找不到。
    """
    return Path(config.DATA_DIR) / "dm_uploads"
MAX_FILE = 10 * 1024 * 1024  # 10 MB，受 app.MAX_CONTENT_LENGTH(12MB) 约束
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg"}
FILE_EXTS = {
    ".pdf", ".zip", ".rar", ".7z", ".tar", ".gz",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".csv", ".tsv", ".txt", ".md", ".json", ".yaml", ".yml", ".xml",
    ".py", ".ipynb", ".r", ".rmd", ".m", ".jl", ".sh",
    ".tex", ".bib", ".h5", ".hdf5", ".nc", ".fits", ".pkl", ".pth",
    ".log", ".sql", ".c", ".cpp", ".java", ".js", ".ts",
}
ALLOWED_EXTS = IMAGE_EXTS | FILE_EXTS


def pair_key(a: int, b: int) -> str:
    a, b = int(a), int(b)
    return "%d:%d" % (a, b) if a < b else "%d:%d" % (b, a)


def _loads(raw):
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _shape(row: dict, me: int, names: dict | None = None) -> dict:
    names = names or {}
    payload = _loads(row.get("payload_json"))
    if row["kind"] in ("image", "file"):
        # token 只在服务端内部使用，对外一律走 /api/dm/attachment/<id>
        payload = {k: v for k, v in payload.items() if k != "token"}
    return {
        "id": row["id"],
        "sender_id": row["sender_id"],
        "recipient_id": row["recipient_id"],
        "kind": row["kind"],
        "content": row["content"] or "",
        "payload": payload,
        "read_at": row.get("read_at") or 0,
        "recalled": bool(row.get("recalled")),
        "broadcast_id": row.get("broadcast_id") or "",
        "created_at": row.get("created_at") or 0,
        "mine": int(row["sender_id"]) == int(me),
        "sender_name": names.get(row["sender_id"], ""),
    }


def _names(uids) -> dict:
    uids = {int(u) for u in uids if u}
    if not uids:
        return {}
    marks = ",".join("?" * len(uids))
    rows = db.q("SELECT id, username FROM users WHERE id IN (%s)" % marks, tuple(uids))
    return {r["id"]: r["username"] for r in rows}


def _build_payload(me: int, kind: str, payload: dict):
    """卡片类消息的 payload 一律后端生成，前端只给 id，避免伪造内容。"""
    payload = payload or {}
    if kind == "experiment_card":
        eid = int(payload.get("exp_id") or 0)
        card = cards.experiment_card(eid, me)
        return card, (None if card else "实验不存在或无权查看")
    if kind == "calendar_card":
        return cards.calendar_card(me), None
    if kind == "project_invite":
        # H4 由服务端拼好（项目名 / 角色 / token），这里只负责透传并截断
        return {
            "project_id": int(payload.get("project_id") or 0),
            "project_name": str(payload.get("project_name") or "")[:80],
            "role": "editor" if payload.get("role") == "editor" else "viewer",
            "token": str(payload.get("token") or "")[:64],
        }, None
    if kind == "review_invite":
        # R1：由 review.py 拼好，只放展示用的几个字段，不把判据正文塞进消息体
        return {
            "review_id": int(payload.get("review_id") or 0),
            "exp_id": int(payload.get("exp_id") or 0),
            "exp_name": str(payload.get("exp_name") or "")[:120],
            "scope": str(payload.get("scope") or "criteria")[:16],
            "ask": str(payload.get("ask") or "")[:200],
        }, None
    if kind == "digest_card":
        # R7：只存后端渲染好的文本快照，不存 run id 列表（改了 run 也不影响已发出的卡）
        text = str(payload.get("text") or "")[:MAX_DIGEST].strip()
        return {"text": text}, (None if text else "摘要内容为空")
    if kind == "conclusion_card":
        # R6：由 endorse.py 拼好；这里只透传并截断，不信任前端随手塞的字段
        evidence = []
        for item in list(payload.get("evidence") or [])[:5]:
            if not isinstance(item, dict):
                continue
            evidence.append({"metric": str(item.get("metric") or "")[:32],
                             "value": str(item.get("value") or "")[:24]})
        return {
            "conclusion_id": int(payload.get("conclusion_id") or 0),
            "title": str(payload.get("title") or "")[:200],
            "conditions": str(payload.get("conditions") or "")[:1000],
            "counterexamples": str(payload.get("counterexamples") or "")[:1000],
            "evidence": evidence,
            "owner_name": str(payload.get("owner_name") or "")[:40],
        }, None
    return {}, None


def send(me: int, other: int, kind: str = "text", content: str = "", payload=None,
         broadcast_id: str = ""):
    me, other = int(me), int(other)
    if me == other:
        return None, "不能给自己发消息"
    if not friends.are_friends(me, other):
        return None, "只有好友之间才能私聊"
    kind = kind if kind in KINDS else "text"
    if kind in ("image", "file"):
        return None, "图片与文件请通过上传接口发送"

    body = ""
    data = {}
    if kind == "text":
        body = str(content or "").strip()
        if not body:
            return None, "消息不能为空"
        if len(body) > MAX_LEN:
            return None, "消息太长（上限 %d 字）" % MAX_LEN
    else:
        data, err = _build_payload(me, kind, payload or {})
        if err:
            return None, err
        if kind == "experiment_card" and not data:
            return None, "实验不存在"

    mid = db.ex(
        """INSERT INTO dm_messages(pair_key,sender_id,recipient_id,kind,content,payload_json,
                                   broadcast_id,created_at)
           VALUES(?,?,?,?,?,?,?,?)""",
        (pair_key(me, other), me, other, kind, body,
         json.dumps(data, ensure_ascii=False), str(broadcast_id or ""), time.time()))
    return get(mid, me), None


def broadcast(me: int, others, kind: str = "text", content: str = "",
              payload=None, broadcast_id: str = ""):
    """R2 一次发给多位好友：每人生成一条独立消息，只共用一个 broadcast_id。

    「想拉群」的真实诉求大多到这里就结束了——扇出，而不是群。
    整批校验，不做部分成功（否则发送方会以为发全了）。
    """
    me = int(me)
    seen, targets = set(), []
    for raw in list(others or []):
        try:
            uid = int(raw)
        except (TypeError, ValueError):
            return None, "收件人参数不合法"
        if uid == me:
            return None, "不能给自己发消息"
        if uid not in seen:
            seen.add(uid)
            targets.append(uid)
    if not targets:
        return None, "请选择至少一位好友"
    if len(targets) > MAX_BROADCAST:
        return None, "一次最多发给 %d 位好友" % MAX_BROADCAST
    for uid in targets:
        if not friends.are_friends(me, uid):
            return None, "收件人里有不是好友的人"

    kind = kind if kind in KINDS else "text"
    if kind in ("image", "file"):
        return None, "图片与文件请通过上传接口单独发送"

    body = ""
    data = {}
    if kind == "text":
        body = str(content or "").strip()
        if not body:
            return None, "消息不能为空"
        if len(body) > MAX_LEN:
            return None, "消息太长（上限 %d 字）" % MAX_LEN
    else:
        # 卡片只构造一次，所有人看到的是同一份快照
        data, err = _build_payload(me, kind, payload or {})
        if err:
            return None, err

    bid = str(broadcast_id or uuid.uuid4().hex)
    payload_raw = json.dumps(data, ensure_ascii=False)
    now = time.time()
    sent = []
    for uid in targets:
        mid = db.ex(
            """INSERT INTO dm_messages(pair_key,sender_id,recipient_id,kind,content,
                                       payload_json,broadcast_id,created_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (pair_key(me, uid), me, uid, kind, body, payload_raw, bid, now))
        sent.append({"id": mid, "peer": uid})
    return {"broadcast_id": bid, "sent": sent, "count": len(sent)}, None


def broadcast_receipts(me: int, bid: str):
    """R2 回执：只有发起人能看到「谁读了、谁撤了」。"""
    bid = str(bid or "")
    if not bid:
        return None
    rows = db.q(
        """SELECT recipient_id, sender_id, read_at, recalled
           FROM dm_messages WHERE broadcast_id=? ORDER BY id""", (bid,))
    if not rows:
        return None
    if any(int(r["sender_id"]) != int(me) for r in rows):
        return None
    names = _names([r["recipient_id"] for r in rows])
    return {
        "broadcast_id": bid,
        "read": sum(1 for r in rows if (r["read_at"] or 0) > 0 and not r["recalled"]),
        "total": len(rows),
        "items": [{"peer": int(r["recipient_id"]),
                   "username": names.get(r["recipient_id"], ""),
                   "read_at": r["read_at"] or 0,
                   "recalled": bool(r["recalled"])} for r in rows],
    }


def _safe_name(name: str) -> str:
    name = os.path.basename(str(name or "")).replace("\\", "")
    name = "".join(ch for ch in name if ch.isprintable())
    return name.strip()[:120] or "未命名文件"


def send_attachment(me: int, other: int, upload):
    """保存上传的文件并直接发出一条 image/file 消息。

    upload 是 Flask 的 FileStorage；文件名只用于展示，落盘用随机 token。
    """
    me, other = int(me), int(other)
    if me == other:
        return None, "不能给自己发消息"
    if not friends.are_friends(me, other):
        return None, "只有好友之间才能私聊"
    if upload is None or not getattr(upload, "filename", ""):
        return None, "请选择要发送的文件"

    raw_name = upload.filename
    ext = os.path.splitext(raw_name)[1].lower()
    if ext not in ALLOWED_EXTS:
        return None, "不支持该文件类型"

    stream = upload.stream
    try:
        stream.seek(0, os.SEEK_END)
        size = int(stream.tell())
        stream.seek(0)
    except Exception:
        size = 0
    if size <= 0:
        return None, "文件是空的"
    if size > MAX_FILE:
        return None, "文件太大（上限 %d MB）" % (MAX_FILE // (1024 * 1024))

    token = uuid.uuid4().hex
    base = upload_dir()
    base.mkdir(parents=True, exist_ok=True)
    path = base / (token + ext)
    upload.save(str(path))

    kind = "image" if ext in IMAGE_EXTS else "file"
    payload = {
        "token": token,
        "name": _safe_name(raw_name),
        "size": size,
        "ext": ext.lstrip("."),
        "mime": (getattr(upload, "mimetype", "") or "")[:80],
    }
    mid = db.ex(
        """INSERT INTO dm_messages(pair_key,sender_id,recipient_id,kind,content,payload_json,created_at)
           VALUES(?,?,?,?,?,?,?)""",
        (pair_key(me, other), me, other, kind, "",
         json.dumps(payload, ensure_ascii=False), time.time()))
    return get(mid, me), None


def attachment_of(mid: int, me: int):
    """返回 (磁盘路径, payload)；只有会话双方能取，用于鉴权下载。"""
    row = db.q1("SELECT * FROM dm_messages WHERE id=?", (int(mid),))
    if not row:
        return None
    if int(me) not in (int(row["sender_id"]), int(row["recipient_id"])):
        return None
    if row["kind"] not in ("image", "file") or row.get("recalled"):
        return None
    payload = _loads(row.get("payload_json"))
    token = str(payload.get("token") or "")
    if not token.isalnum():
        return None
    path = upload_dir() / (token + "." + str(payload.get("ext") or ""))
    if not path.is_file():
        return None
    return path, payload


def get(mid: int, me: int):
    row = db.q1("SELECT * FROM dm_messages WHERE id=?", (int(mid),))
    if not row:
        return None
    # 只有会话双方能看
    if int(me) not in (row["sender_id"], row["recipient_id"]):
        return None
    return _shape(dict(row), me, _names([row["sender_id"]]))


def list_messages(me: int, other: int, before: int = 0, limit: int = 30):
    me, other = int(me), int(other)
    if not friends.are_friends(me, other):
        return None
    limit = max(1, min(100, int(limit or 30)))
    sql = ("SELECT * FROM dm_messages WHERE pair_key=?"
           + (" AND id<?" if before else "")
           + " ORDER BY id DESC LIMIT ?")
    args = [pair_key(me, other)]
    if before:
        args.append(int(before))
    args.append(limit)
    rows = [dict(r) for r in db.q(sql, tuple(args))]
    rows.reverse()
    names = _names([me, other])
    return {
        "peer": {"id": other,
                 "username": (db.get_user(other) or {}).get("username") or "",
                 "alias": friends.alias_of(me, other)},
        "items": [_shape(r, me, names) for r in rows],
        "has_more": len(rows) == limit,
    }


def conversations(me: int):
    """会话列表：好友在前，按最后一条消息时间倒序；没聊过的也列出来方便开口。"""
    me = int(me)
    friends_list = friends.list_friends(me)
    unread = unread_by_peer(me)
    out = []
    for f in friends_list:
        peer = int(f["id"])
        last = db.q1(
            "SELECT * FROM dm_messages WHERE pair_key=? ORDER BY id DESC LIMIT 1",
            (pair_key(me, peer),))
        item = {
            "peer": {"id": peer, "username": f["username"], "alias": f["alias"]},
            "unread": int(unread.get(peer, 0)),
            "last": None,
        }
        if last:
            shaped = _shape(dict(last), me, _names([last["sender_id"]]))
            item["last"] = {
                "id": shaped["id"], "kind": shaped["kind"],
                "content": shaped["content"][:60],
                "mine": shaped["mine"], "recalled": shaped["recalled"],
                "created_at": shaped["created_at"],
                "preview": _preview(shaped),
            }
        out.append(item)
    out.sort(key=lambda x: (-(x["last"] or {}).get("created_at", 0),
                            x["peer"]["username"]))
    return out


def _preview(msg: dict) -> str:
    if msg.get("recalled"):
        return "消息已撤回"
    kind = msg.get("kind")
    if kind == "experiment_card":
        return "[实验] " + str((msg.get("payload") or {}).get("name") or "实验卡片")
    if kind == "calendar_card":
        return "[日历] 我最近的计划"
    if kind == "project_invite":
        return "[邀请] 加入项目 " + str((msg.get("payload") or {}).get("project_name") or "")
    if kind == "review_invite":
        return "[复核] " + str((msg.get("payload") or {}).get("exp_name") or "请你看一眼")
    if kind == "digest_card":
        return "[进展] 本周实验摘要"
    if kind == "conclusion_card":
        return "[结论] " + str((msg.get("payload") or {}).get("title") or "一张结论卡")
    if kind == "image":
        return "[图片]"
    if kind == "file":
        return "[文件] " + str((msg.get("payload") or {}).get("name") or "")
    return msg.get("content") or ""


def unread_by_peer(me: int) -> dict:
    rows = db.q(
        """SELECT sender_id, COUNT(*) AS c FROM dm_messages
           WHERE recipient_id=? AND read_at=0 AND recalled=0 GROUP BY sender_id""",
        (int(me),))
    return {int(r["sender_id"]): int(r["c"]) for r in rows}


def unread_total(me: int) -> int:
    row = db.q1(
        """SELECT COUNT(*) AS c FROM dm_messages
           WHERE recipient_id=? AND read_at=0 AND recalled=0""", (int(me),))
    return int(row["c"]) if row else 0


def mark_read(me: int, other: int) -> int:
    return db.ex_n(
        """UPDATE dm_messages SET read_at=? WHERE recipient_id=? AND sender_id=? AND read_at=0""",
        (time.time(), int(me), int(other)))


def recall(me: int, mid: int):
    row = db.q1("SELECT * FROM dm_messages WHERE id=?", (int(mid),))
    if not row or int(row["sender_id"]) != int(me):
        return False
    if row["recalled"]:
        return False
    if time.time() - float(row["created_at"] or 0) > RECALL_WINDOW:
        return False
    db.ex_n("UPDATE dm_messages SET recalled=1, read_at=? WHERE id=?",
            (time.time(), int(mid)))
    return True
