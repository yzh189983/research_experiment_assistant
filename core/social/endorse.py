"""R6 结论附议：结论卡发出去，收到的人才能附议 / 有异议。

刻意不做「公开点赞」：
1. `conclusions` 不加全局可见性，权限模型一行都不改；
2. 只有**真的收到过这张卡**的人有入口（判定依据是 dm_messages 里的收件记录）；
3. 附议必须写理由（≥5 字），避免变成无成本的社交表态；
4. 同一人对同一条结论只保留一行，改主意就覆盖旧值。
"""
from __future__ import annotations

import json
import time

from core.social import dm
from core.storage import db

VERDICTS = {"endorse", "dispute"}
MIN_NOTE = 5
MAX_NOTE = 500
MAX_TARGETS = dm.MAX_BROADCAST
MAX_EVIDENCE = 5


def _loads(raw, default):
    try:
        value = json.loads(raw or "")
    except Exception:
        return default
    return value if isinstance(value, type(default)) else default


def _evidence_summary(evidence) -> list:
    """证据摘要只留指标名与数值，run_id / experiment_id 一律不带出去。"""
    out = []
    for item in evidence or []:
        if not isinstance(item, dict):
            continue
        metric = str(item.get("metric") or "").strip()[:32]
        value = item.get("value")
        if not metric or value in (None, ""):
            continue
        out.append({"metric": metric, "value": str(value)[:24]})
        if len(out) >= MAX_EVIDENCE:
            break
    return out


def _may_share(uid: int, cid: int):
    """只有结论的所有者或所在项目的成员能把卡发出去。"""
    c = db.get_conclusion(cid)
    if not c:
        return None, "结论不存在"
    pid = int(c.get("project_id") or 0)
    if int(c.get("user_id") or 0) == int(uid):
        return c, None
    if pid and db.get_project_role(pid, uid) in ("owner", "editor", "viewer"):
        return c, None
    return None, "无权分享这条结论"


def send_card(me: int, cid: int, targets):
    """把结论卡发给好友。返回 (result, error)。"""
    c, err = _may_share(int(me), int(cid))
    if err:
        return None, err
    title = str(c.get("title") or "").strip()
    if not title:
        return None, "结论还没有标题"
    payload = {
        "conclusion_id": int(cid),
        "title": title[:200],
        "conditions": str(c.get("conditions") or "")[:1000],
        "counterexamples": str(c.get("counterexamples") or "")[:1000],
        "evidence": _evidence_summary(c.get("evidence")),
        "owner_name": (db.get_user(int(me)) or {}).get("username") or "",
    }
    result, err = dm.broadcast(int(me), targets, kind="conclusion_card",
                              content="", payload=payload)
    if err:
        return None, err
    db.add_audit(0, "social", "发送结论卡",
                 {"conclusion_id": int(cid), "count": result["count"]}, uid=int(me))
    return result, None


def _received_cards(me: int) -> list:
    rows = db.q(
        """SELECT id, sender_id, payload_json, created_at FROM dm_messages
           WHERE recipient_id=? AND kind='conclusion_card' AND recalled=0
           ORDER BY id DESC LIMIT 500""", (int(me),))
    out = []
    for r in rows:
        payload = _loads(r["payload_json"], {})
        if not payload.get("conclusion_id"):
            continue
        out.append({"mid": int(r["id"]), "sender_id": int(r["sender_id"]),
                    "payload": payload, "created_at": r["created_at"] or 0})
    return out


def can_endorse(me: int, cid: int) -> bool:
    """收到过这张卡才有入口；不是好友也照样不行（发卡时已校验过好友关系）。"""
    for card in _received_cards(int(me)):
        if int(card["payload"].get("conclusion_id") or 0) == int(cid):
            return True
    return False


def endorse(me: int, cid: int, verdict: str, note: str):
    """附议 / 有异议。同一人同一结论重复提交只覆盖，不新增行。"""
    me, cid = int(me), int(cid)
    verdict = str(verdict or "").strip()
    if verdict not in VERDICTS:
        return None, "表态只能是附议或有异议"
    note = str(note or "").strip()
    if len(note) < MIN_NOTE:
        return None, "请写一句理由（至少 %d 字）" % MIN_NOTE
    if len(note) > MAX_NOTE:
        return None, "理由太长（上限 %d 字）" % MAX_NOTE
    if not db.get_conclusion(cid):
        return None, "结论不存在"
    if not can_endorse(me, cid):
        return None, "只有收到这张结论卡的人才能表态"

    existed = db.q1(
        "SELECT id FROM conclusion_endorsements WHERE conclusion_id=? AND user_id=?",
        (cid, me))
    now = time.time()
    if existed:
        db.ex_n(
            """UPDATE conclusion_endorsements SET verdict=?, note=?, created_at=?
               WHERE id=?""", (verdict, note, now, int(existed["id"])))
    else:
        db.ex(
            """INSERT INTO conclusion_endorsements(conclusion_id,user_id,verdict,note,created_at)
               VALUES(?,?,?,?,?)""", (cid, me, verdict, note, now))
    return {"conclusion_id": cid, "verdict": verdict, "note": note,
            "updated": bool(existed)}, None


def _stale_basis(cid: int, project_id: int) -> bool:
    """F7 血缘：引用了「已变更上游」的结论标灰，别让人拿旧结论做决策。

    project_id=0 是个人工作区，同样有 fork 血缘，不能直接短路。
    """
    if project_id is None:
        return False
    try:
        lineage = db.project_lineage(int(project_id))
    except Exception:
        return False
    for node in lineage.get("stale_conclusions") or []:
        if int(node.get("id") or 0) == int(cid):
            return True
    for node in lineage.get("nodes") or []:
        for item in node.get("stale_conclusions") or []:
            if int(item.get("id") or 0) == int(cid):
                return True
    return False


def summary(cid: int, me: int = 0) -> dict:
    """计数 + 明细；明细只给结论所有者看，避免变成公开的「谁反对你」。"""
    c = db.get_conclusion(int(cid))
    if not c:
        return {"endorse": 0, "dispute": 0, "total": 0, "mine": "", "items": [],
                "stale_basis": False}
    rows = [dict(r) for r in db.q(
        """SELECT e.user_id, e.verdict, e.note, e.created_at, u.username
           FROM conclusion_endorsements e JOIN users u ON u.id=e.user_id
           WHERE e.conclusion_id=? ORDER BY e.id""", (int(cid),))]
    counts = {"endorse": 0, "dispute": 0}
    for r in rows:
        if r["verdict"] in counts:
            counts[r["verdict"]] += 1
    owner = int(c.get("user_id") or 0)
    viewer = int(me or 0)
    return {
        "conclusion_id": int(cid),
        "endorse": counts["endorse"],
        "dispute": counts["dispute"],
        "total": len(rows),
        "mine": next((r["verdict"] for r in rows if int(r["user_id"]) == viewer), ""),
        "items": rows if viewer and viewer in (owner,) else [],
        "stale_basis": _stale_basis(int(cid), int(c.get("project_id") or 0)),
    }


def my_cards(me: int) -> list:
    """我收到的结论卡（去重到结论维度，取最近一张）。"""
    seen, out = set(), []
    for card in _received_cards(int(me)):
        cid = int(card["payload"].get("conclusion_id") or 0)
        if not cid or cid in seen:
            continue
        seen.add(cid)
        s = summary(cid, int(me))
        out.append({
            "conclusion_id": cid,
            "title": str(card["payload"].get("title") or "")[:200],
            "conditions": str(card["payload"].get("conditions") or "")[:400],
            "counterexamples": str(card["payload"].get("counterexamples") or "")[:400],
            "evidence": card["payload"].get("evidence") or [],
            "owner_name": str(card["payload"].get("owner_name") or "")[:40],
            "endorse": s["endorse"], "dispute": s["dispute"],
            "mine": s["mine"], "stale_basis": s["stale_basis"],
            "received_at": card["created_at"],
        })
    return out
