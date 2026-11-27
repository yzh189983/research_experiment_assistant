"""H3 消息卡片：把「实验情况」与「最近日历」做成只读快照。

卡片在**发送那一刻**固化成 JSON，之后源对象改了也不回溯——
聊天记录里看到的应该是当时的事实，不是实时状态。
快照里不放路径、主机、日志，只放用户可读的摘要。
"""
from __future__ import annotations

import time
from datetime import date, timedelta

from core.storage import db


def experiment_card(eid: int, me: int):
    """发送者视角的实验快照；无权访问返回 None。"""
    exp = db.get_experiment(int(eid), uid=int(me))
    if not exp:
        return None
    project = db.q1("SELECT name FROM projects WHERE id=?", (exp["project_id"],)) or {}
    run = db.q1(
        "SELECT id, status FROM runs WHERE experiment_id=? ORDER BY id DESC LIMIT 1",
        (int(eid),))
    metrics = []
    if run:
        series = db.metrics_series(run["id"], limit=20)
        for name in list(series)[:3]:
            pts = series[name]
            if pts:
                metrics.append({"k": str(name)[:40],
                                "v": pts[-1].get("v"),
                                "step": pts[-1].get("s")})
    titles = []
    try:
        for c in db.list_conclusions(exp["project_id"], limit=3, uid=int(me)):
            titles.append({"id": c.get("id"), "title": str(c.get("title") or "")[:120]})
    except Exception:
        titles = []
    return {
        "exp_id": int(eid),
        "name": str(exp.get("title") or "")[:120],
        "project_id": int(exp.get("project_id") or 0),
        "project_name": str(project.get("name") or "")[:80],
        "status": str(exp.get("status") or ""),
        "metrics": metrics,
        "conclusion_titles": titles,
        "snapshot_at": time.time(),
    }


def calendar_card(me: int):
    """未来 7 天里「愿意共享」的计划摘要，用于在聊天里发一句「我这周在做什么」。"""
    today = date.today()
    end = today + timedelta(days=7)
    items = db.list_shared_plans(int(me), today.isoformat(), end.isoformat())
    user = db.get_user(int(me)) or {}
    return {
        "owner_id": int(me),
        "owner_name": user.get("username") or "",
        "days": 7,
        "items": [{"date": r.get("plan_date"), "title": r.get("title"),
                   "status": r.get("status")} for r in items[:12]],
        "snapshot_at": time.time(),
    }
