"""R5 资源空档共享：只告诉好友「我这边什么时候有闲卡」，不告诉他在哪台机器上。

刻意只出四样东西：卡型号、显存、未来 48h 的空闲时段、是否可借。
**绝不输出** host / IP / 端口 / 工作目录 / 占用人 / 正在跑的实验名——
这些字段连 SQL 都不查，避免哪天顺手拼进返回值。
"""
from __future__ import annotations

import time

from core.storage import db

SCOPES = {"off", "friends"}
DEFAULT_SCOPE = "off"
HORIZON = 48 * 3600          # 只看未来 48 小时
STEP = 30 * 60               # 以 30 分钟为切块粒度
MIN_SLOT = 4                 # 连续空 2 小时以上才算「一段空档」
MAX_SLOTS = 6                # 最多展示 6 段，免得卡片过长
MAX_MODELS = 6


def scope_of(uid: int) -> str:
    profile = db.get_profile(int(uid)) or {}
    value = str(profile.get("resource_scope") or DEFAULT_SCOPE)
    return value if value in SCOPES else DEFAULT_SCOPE


def set_scope(uid: int, scope: str):
    scope = str(scope or DEFAULT_SCOPE)
    if scope not in SCOPES:
        return False, "只能选「不共享」或「共享给好友」"
    profile = dict(db.get_profile(int(uid)) or {})
    profile["resource_scope"] = scope
    db.save_profile(int(uid), profile)
    return True, ""


def _resources(uid: int) -> list:
    """用户可见项目里登记过的卡；只取展示需要的四列。"""
    pids = db.visible_project_ids(uid)
    if not pids:
        return []
    marks = ",".join("?" * len(pids))
    return [dict(r) for r in db.q(
        """SELECT id, name, memory_mb, status FROM project_gpu_resources
           WHERE project_id IN (%s) ORDER BY name, memory_mb DESC LIMIT ?""" % marks,
        tuple(pids) + (MAX_MODELS * 4,))]


def _busy(resource_ids, now, until) -> dict:
    if not resource_ids:
        return {}
    marks = ",".join("?" * len(resource_ids))
    rows = db.q(
        """SELECT resource_id, start_at, end_at FROM project_gpu_reservations
           WHERE resource_id IN (%s) AND end_at>? AND start_at<?
             AND status IN ('queued','active')""" % marks,
        tuple(resource_ids) + (float(now), float(until)))
    out = {}
    for r in rows:
        out.setdefault(int(r["resource_id"]), []).append(
            (float(r["start_at"] or 0), float(r["end_at"] or 0)))
    return out


def _day_prefix(start: float) -> str:
    a = time.localtime(start)
    today = time.localtime(time.time())
    if a.tm_yday == today.tm_yday:
        return "今天 "
    if a.tm_yday == today.tm_yday + 1:
        return "明天 "
    return "%02d-%02d " % (a.tm_mon, a.tm_mday)


def _label(start: float, end: float) -> str:
    hours = int(round((end - start) / 3600.0))
    if hours >= 24:
        return "%s%d 小时空闲" % (_day_prefix(start), hours)
    a = time.localtime(start)
    b = time.localtime(end)
    hour_a = a.tm_hour
    hour_b = b.tm_hour or 24
    if b.tm_yday != a.tm_yday:
        return "%s%02d:00–%s%02d:00" % (_day_prefix(start), hour_a,
                                        _day_prefix(end), hour_b % 24 or 24)
    return "%s%02d:00–%02d:00" % (_day_prefix(start), hour_a, hour_b % 24 or 24)


def _free_slots(start: float, end: float, busy) -> list:
    """把窗口切成 STEP 的块，标记被预约覆盖的块，再合并成连续段。"""
    n = int((end - start) // STEP)
    if n <= 0:
        return []
    free = [True] * n
    for a, b in busy:
        lo = max(0, int((a - start) // STEP))
        hi = min(n, int((b - start + STEP - 1) // STEP))
        for i in range(lo, hi):
            free[i] = False

    out, i = [], 0
    while i < n:
        if not free[i]:
            i += 1
            continue
        j = i
        while j < n and free[j]:
            j += 1
        if j - i >= MIN_SLOT:
            s = start + i * STEP
            e = start + j * STEP
            out.append({"start": s, "end": e, "label": _label(s, e)})
        i = j
    return out


def slots(uid: int) -> dict:
    """生成某个用户的资源空档摘要；调用方负责好友关系与开关校验。"""
    now = time.time()
    until = now + HORIZON
    items = _resources(int(uid))
    if not items:
        return {"registered": False, "scope": scope_of(uid), "models": []}
    busy = _busy([int(r["id"]) for r in items], now, until)

    models, used = [], set()
    for r in items:
        name = str(r.get("name") or "").strip() or "未命名显卡"
        mem = int(r.get("memory_mb") or 0)
        key = (name, mem)
        if key in used:
            continue
        used.add(key)
        windows = _free_slots(now, until, busy.get(int(r["id"]), []))
        if not windows:
            continue
        models.append({
            "name": name[:40],
            "memory_mb": mem,
            "borrowable": str(r.get("status") or "active") == "active",
            "free": windows[:MAX_SLOTS],
        })
        if len(models) >= MAX_MODELS:
            break
    return {"registered": True, "scope": scope_of(uid), "models": models}
