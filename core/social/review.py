"""R1 同行复核 / R3 复现回填。

和「发一张实验快照」的区别：复核是**有时效的定向授权**——
复核人在 7 天内能看判据、报告，`scope='repro'` 时还能拿复现代码；
签署之后这条记录不可改，只能新开一轮。

不复用 share_links：它靠匿名 token，绑不到人，撤销后也留不下「谁签过字」。
"""
from __future__ import annotations

import hashlib
import json
import time

from core.social import dm, friends
from core.storage import db

SCOPES = {"criteria", "stats", "repro"}
_SCOPE_RANK = {"criteria": 1, "stats": 2, "repro": 3}
VERDICTS = {"pass", "minor", "major"}
EXPIRE_DAYS = 7
MAX_PENDING = 10          # 同一实验同时挂起的复核上限
MAX_NOTE = 2000
MAX_LOG = 4096
LOG_FORBIDDEN = ("/Users/", "/home/", "C:\\", "192.168.", "10.0.", "127.0.0.1", "localhost")


def _loads(raw, default):
    try:
        value = json.loads(raw or "")
        return value if isinstance(value, type(default)) else default
    except Exception:
        return default


def _exp_title(eid: int) -> str:
    row = db.q1("SELECT title FROM experiments WHERE id=?", (int(eid),))
    return str((row or {}).get("title") or "")[:120]


def _names(uids) -> dict:
    uids = {int(u) for u in uids if u}
    if not uids:
        return {}
    marks = ",".join("?" * len(uids))
    rows = db.q("SELECT id, username FROM users WHERE id IN (%s)" % marks, tuple(uids))
    return {int(r["id"]): r["username"] for r in rows}


def _shape(row: dict, me: int, names: dict | None = None) -> dict:
    names = names or {}
    me = int(me)
    return {
        "id": int(row["id"]),
        "experiment_id": int(row["experiment_id"]),
        "run_id": int(row["run_id"] or 0),
        "requester_id": int(row["requester_id"]),
        "reviewer_id": int(row["reviewer_id"]),
        "requester_name": names.get(int(row["requester_id"]), ""),
        "reviewer_name": names.get(int(row["reviewer_id"]), ""),
        "scope": row["scope"],
        "message": row.get("message") or "",
        "status": row["status"],
        "verdict": row.get("verdict") or "",
        "note": row.get("note") or "",
        "signature": row.get("signature") or "",
        "answers": _loads(row.get("answers_json"), []),
        "requested_at": row.get("requested_at") or 0,
        "accepted_at": row.get("accepted_at") or 0,
        "done_at": row.get("done_at") or 0,
        "expires_at": row.get("expires_at") or 0,
        "supersedes_id": int(row.get("supersedes_id") or 0),
        "mine": int(row["requester_id"]) == me,
        "exp_title": _exp_title(row["experiment_id"]),
    }


def expire_stale() -> int:
    """懒过期：过期即失权，不依赖后台任务。"""
    now = time.time()
    return db.ex_n(
        """UPDATE review_requests SET status='expired'
           WHERE status IN ('pending','accepted') AND expires_at>0 AND expires_at<?""",
        (now,))


def _sign(row: dict) -> str:
    raw = "|".join(str(row.get(k) or "") for k in (
        "id", "experiment_id", "run_id", "scope", "verdict", "note",
        "reviewer_id", "done_at"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def request(me: int, eid: int, reviewer_id: int, scope: str = "criteria",
            run_id: int = 0, message: str = ""):
    """发起复核：必须是自己的实验、必须是好友；同一 scope 只允许一条有效记录。"""
    me, eid, reviewer_id = int(me), int(eid), int(reviewer_id)
    expire_stale()
    if not db.get_experiment(eid, uid=me):
        return None, "实验不存在或无权操作"
    if reviewer_id == me:
        return None, "不能请自己复核"
    if not friends.are_friends(me, reviewer_id):
        return None, "只有好友才能发起复核"
    scope = scope if scope in SCOPES else "criteria"
    run_id = int(run_id or 0)
    message = str(message or "").strip()[:200]

    existing = db.q1(
        """SELECT * FROM review_requests
           WHERE experiment_id=? AND run_id=? AND requester_id=? AND reviewer_id=?
             AND scope=?""",
        (eid, run_id, me, reviewer_id, scope))
    if existing:
        return None, "这个复核请求已经发出过了"

    pending = db.q1(
        """SELECT COUNT(*) AS c FROM review_requests
           WHERE experiment_id=? AND status IN ('pending','accepted')""", (eid,))
    if pending and int(pending["c"]) >= MAX_PENDING:
        return None, "这个实验挂起的复核太多了（上限 %d）" % MAX_PENDING

    now = time.time()
    rid = db.ex(
        """INSERT INTO review_requests(experiment_id,run_id,requester_id,reviewer_id,
                                       scope,message,status,requested_at,expires_at)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (eid, run_id, me, reviewer_id, scope, message, "pending", now,
         now + EXPIRE_DAYS * 86400))

    # 顺手给对方发一条私信，让对方在会话里就能点到复核视图
    dm.send(me, reviewer_id, "review_invite", "", {
        "review_id": rid, "exp_id": eid, "exp_name": _exp_title(eid),
        "scope": scope, "ask": message,
    })
    db.add_audit(eid, "review", "发起同行复核",
                 {"review_id": rid, "reviewer": reviewer_id, "scope": scope}, uid=me)
    return get(me, rid), None


def answer(me: int, rid: int, action: str):
    """受理 / 拒绝（复核人），撤销（发起人，仅 done 之前）。"""
    me, rid = int(me), int(rid)
    row = db.q1("SELECT * FROM review_requests WHERE id=?", (rid,))
    if not row:
        return None, "复核请求不存在"
    status = row["status"]
    if action == "cancel":
        if int(row["requester_id"]) != me:
            return None, "只有发起人能撤销"
        if status == "done":
            return None, "已签署的复核不能撤销"
        if status not in ("pending", "accepted"):
            return None, "当前状态不能撤销"
        db.ex("UPDATE review_requests SET status='cancelled' WHERE id=?", (rid,))
        db.add_audit(int(row["experiment_id"]), "review", "撤销复核",
                     {"review_id": rid}, uid=me)
        return get(me, rid), None

    if int(row["reviewer_id"]) != me:
        return None, "只有被邀请的复核人能处理"
    if status != "pending":
        return None, "这条请求已经处理过了"
    target = "accepted" if action == "accept" else "declined"
    db.ex("UPDATE review_requests SET status=?, accepted_at=? WHERE id=?",
          (target, time.time() if action == "accept" else 0, rid))
    db.add_audit(int(row["experiment_id"]), "review",
                 "接受复核" if action == "accept" else "拒绝复核",
                 {"review_id": rid}, uid=me)
    return get(me, rid), None


def submit(me: int, rid: int, verdict: str, note: str, answers=None):
    """签署：一次写入，之后不可改；要改只能新开一条 supersedes。"""
    me, rid = int(me), int(rid)
    expire_stale()
    row = db.q1("SELECT * FROM review_requests WHERE id=?", (rid,))
    if not row:
        return None, "复核请求不存在"
    if int(row["reviewer_id"]) != me:
        return None, "只有被邀请的复核人能提交"
    if row["status"] != "accepted":
        return None, "请先接受这条复核请求"
    verdict = verdict if verdict in VERDICTS else ""
    if not verdict:
        return None, "请选择复核结论"
    note = str(note or "").strip()
    if len(note) < 5:
        return None, "复核意见至少写 5 个字"
    if len(note) > MAX_NOTE:
        return None, "复核意见太长（上限 %d 字）" % MAX_NOTE

    done_at = time.time()
    merged = {"id": rid, "experiment_id": int(row["experiment_id"]),
              "run_id": int(row["run_id"] or 0), "scope": row["scope"],
              "verdict": verdict, "note": note, "reviewer_id": me,
              "done_at": done_at}
    signature = _sign(merged)
    db.ex(
        """UPDATE review_requests
           SET status='done', verdict=?, note=?, answers_json=?, done_at=?, signature=?
           WHERE id=?""",
        (verdict, note, json.dumps(answers or [], ensure_ascii=False), done_at,
         signature, rid))
    db.add_audit(int(row["experiment_id"]), "review", "签署复核意见",
                 {"review_id": rid, "verdict": verdict, "signature": signature[:16]},
                 uid=me)
    return get(me, rid), None


def get(me: int, rid: int):
    """只有发起人和复核人能看整条记录。"""
    row = db.q1("SELECT * FROM review_requests WHERE id=?", (int(rid),))
    if not row:
        return None
    if int(me) not in (int(row["requester_id"]), int(row["reviewer_id"])):
        return None
    names = _names([row["requester_id"], row["reviewer_id"]])
    return _shape(dict(row), me, names)


def list_for(me: int, box: str = "in"):
    expire_stale()
    me = int(me)
    column = "reviewer_id" if box != "out" else "requester_id"
    rows = db.q(
        "SELECT * FROM review_requests WHERE %s=? ORDER BY id DESC LIMIT 100" % column,
        (me,))
    if not rows:
        return []
    names = _names([r["requester_id"] for r in rows] + [r["reviewer_id"] for r in rows])
    return [_shape(dict(r), me, names) for r in rows]


def can_view_for_review(uid: int, eid: int, run_id: int = 0):
    """复核授权：返回可用的 scope（多档取最宽），没有权限返回 None。

    每次请求都实时判定，撤销 / 过期立即失权——不缓存、不延长。
    """
    expire_stale()
    rows = db.q(
        """SELECT scope, run_id FROM review_requests
           WHERE reviewer_id=? AND experiment_id=? AND status='accepted'""",
        (int(uid), int(eid)))
    best = None
    for r in rows:
        if int(run_id or 0) and int(r["run_id"] or 0) not in (0, int(run_id)):
            continue
        if best is None or _SCOPE_RANK.get(r["scope"], 0) > _SCOPE_RANK.get(best, 0):
            best = r["scope"]
    return best


def brief(me: int, rid: int):
    """复核视图的数据：按 scope 只给最小可见集，绝不含 host / 路径 / 终端输出。

    这里刻意不复用 report.markdown()——那一节带 host、pip freeze 与日志片段。
    """
    row = db.q1("SELECT * FROM review_requests WHERE id=?", (int(rid),))
    if not row:
        return None, "复核请求不存在"
    if int(me) not in (int(row["requester_id"]), int(row["reviewer_id"])):
        return None, "无权查看这条复核"
    eid = int(row["experiment_id"])
    # 当事人身份上面已经校验过，这里按「发起人」的身份取实验，
    # 避免复核人没有实验读权限时拿不到标题与判据。
    exp = (db.get_experiment(eid, uid=int(row["requester_id"]))
           or dict(db.q1("SELECT * FROM experiments WHERE id=?", (eid,)) or {}))
    if not exp:
        return None, "实验已删除"
    scope = row["scope"]
    plan = _loads(exp.get("plan_json"), {})
    criteria = _loads(exp.get("criteria_json"), {})
    run_id = int(row["run_id"] or 0)
    runs = db.list_runs(eid)
    if run_id:
        runs = [r for r in runs if int(r["id"]) == run_id]
    latest = runs[0] if runs else {}
    latest_id = int(latest.get("id") or 0)

    metrics = []
    series = db.metrics_series(latest_id, limit=60) if latest_id else {}
    for name, pts in list(series.items())[:8]:
        metrics.append({"k": str(name)[:40], "points": pts})

    data = {
        "id": int(row["id"]),
        "experiment_id": eid,
        "run_id": run_id,
        "scope": scope,
        "status": row["status"],
        "ask": row.get("message") or "",
        "exp_title": str(exp.get("title") or "")[:120],
        "exp_status": exp.get("status") or "",
        "innovation": str(exp.get("innovation") or "")[:2000],
        "criteria_locked": bool(exp.get("criteria_locked")),
        "criteria_locked_at": exp.get("criteria_locked_at") or 0,
        "plan": {
            "core_claim": str(plan.get("core_claim") or plan.get("title") or "")[:500],
            "hypothesis": [str(x)[:300] for x in (plan.get("hypothesis") or [])][:6],
            "metrics": plan.get("metrics") or [],
            "success_criteria": plan.get("success_criteria") or "",
            "failure_criteria": plan.get("failure_criteria") or "",
        },
        "criteria": {
            "success": criteria.get("success") or [],
            "failure": criteria.get("failure") or [],
        },
        "metrics": metrics,
        "summary": {},
        "runs": [],
        "verdict": row.get("verdict") or "",
        "note": row.get("note") or "",
        "signature": row.get("signature") or "",
        "done_at": row.get("done_at") or 0,
        "expires_at": row.get("expires_at") or 0,
        "answers": _loads(row.get("answers_json"), []),
        "role": "reviewer" if int(me) == int(row["reviewer_id"]) else "requester",
        "requester_id": int(row["requester_id"]),
        "reviewer_id": int(row["reviewer_id"]),
    }

    summary = _loads((latest or {}).get("summary_json"), {})
    data["summary"] = {
        "verdict": summary.get("verdict") or "",
        "one_liner": str(summary.get("one_liner") or "")[:300],
        "key_findings": [str(x)[:300] for x in (summary.get("key_findings") or [])][:6],
        "limitations": [str(x)[:300] for x in (summary.get("limitations") or [])][:6],
    }

    if scope in ("stats", "repro"):
        data["runs"] = [{"id": int(r["id"]), "status": r.get("status") or "",
                         "started_at": r.get("started_at") or 0,
                         "finished_at": r.get("finished_at") or 0,
                         "git_sha": (r.get("git_sha") or "")[:12]}
                        for r in runs[:20]]
        if scope == "stats":
            data["metrics"] = [
                {"k": str(name)[:40], "points": pts}
                for name, pts in list(series.items())[:8]]

    if scope == "repro":
        code = _loads(exp.get("code_json"), {})
        names = []
        for key in list(code)[:40]:
            names.append(str(key).replace("\\", "/").rsplit("/", 1)[-1][:80])
        data["code_files"] = names
        data["repro_ready"] = bool(latest_id)

    attempt = db.q1("SELECT * FROM repro_attempts WHERE review_request_id=?", (int(rid),))
    if attempt:
        data["repro"] = {"status": attempt["status"],
                         "metric_delta": _loads(attempt.get("metric_delta_json"), []),
                         "env_note": attempt.get("env_note") or "",
                         "log_tail": attempt.get("log_tail") or "",
                         "created_at": attempt.get("created_at") or 0}
    return data, None


def summary_for(eid: int) -> dict:
    """实验页徽标：已签署的复核按结论计数。"""
    rows = db.q(
        """SELECT verdict, COUNT(*) AS c FROM review_requests
           WHERE experiment_id=? AND status='done' GROUP BY verdict""", (int(eid),))
    counts = {r["verdict"]: int(r["c"]) for r in rows}
    total = sum(counts.values())
    return {"done": total, "pass": counts.get("pass", 0),
            "minor": counts.get("minor", 0), "major": counts.get("major", 0),
            "label": "已复核 · %d 人" % total if total else ""}


# ---- R3 复现回填 ----

def _scrub(text: str) -> str:
    """日志片段脱敏：出现绝对路径 / 内网地址就整体拒绝，而不是静默保存。"""
    text = str(text or "")
    if len(text) > MAX_LOG:
        text = text[:MAX_LOG]
    lowered = text.lower()
    for bad in LOG_FORBIDDEN:
        if bad.lower() in lowered:
            return ""
    return text


def submit_repro(me: int, rid: int, status: str, metric_delta=None,
                 env_note: str = "", log_tail: str = ""):
    """scope='repro' 的复核人跑完复现包后回填结果。"""
    me, rid = int(me), int(rid)
    row = db.q1("SELECT * FROM review_requests WHERE id=?", (rid,))
    if not row:
        return None, "复核请求不存在"
    if int(row["reviewer_id"]) != me or row["scope"] != "repro":
        return None, "只有复现复核人可以回填"
    status = status if status in ("ok", "diff", "fail") else ""
    if not status:
        return None, "请选择复现结果"
    clean_log = _scrub(log_tail)
    if log_tail and not clean_log:
        return None, "日志里含有本机路径或内网地址，请去掉后再提交"

    delta = []
    for item in list(metric_delta or [])[:20]:
        if not isinstance(item, dict):
            continue
        delta.append({"k": str(item.get("k") or "")[:40],
                      "mine": item.get("mine"), "theirs": item.get("theirs")})

    db.ex(
        """INSERT INTO repro_attempts(review_request_id,reviewer_id,status,
               metric_delta_json,env_note,log_tail,created_at)
           VALUES(?,?,?,?,?,?,?)
           ON CONFLICT(review_request_id,reviewer_id) DO UPDATE SET
               status=excluded.status, metric_delta_json=excluded.metric_delta_json,
               env_note=excluded.env_note, log_tail=excluded.log_tail,
               created_at=excluded.created_at""",
        (rid, me, status, json.dumps(delta, ensure_ascii=False),
         str(env_note or "")[:500], clean_log, time.time()))
    db.add_audit(int(row["experiment_id"]), "review", "回填复现结果",
                 {"review_id": rid, "result": status}, uid=me)
    return {"ok": True, "status": status}, None


def repro_summary(eid: int) -> dict:
    rows = db.q(
        """SELECT a.status, COUNT(*) AS c FROM repro_attempts a
           JOIN review_requests r ON r.id=a.review_request_id
           WHERE r.experiment_id=? GROUP BY a.status""", (int(eid),))
    counts = {r["status"]: int(r["c"]) for r in rows}
    total = sum(counts.values())
    label = ""
    if total:
        label = "%d 人复现 · %d 成功" % (total, counts.get("ok", 0))
        if counts.get("diff"):
            label += " · %d 指标差异" % counts["diff"]
    items = []
    for row in db.q(
        """SELECT a.review_request_id, a.status, a.metric_delta_json, a.env_note,
                  a.created_at, u.username
           FROM repro_attempts a
           JOIN review_requests r ON r.id=a.review_request_id
           LEFT JOIN users u ON u.id=a.reviewer_id
           WHERE r.experiment_id=? ORDER BY a.created_at DESC LIMIT 20""", (int(eid),)):
        try:
            delta = json.loads(row["metric_delta_json"] or "[]")
        except Exception:
            delta = []
        items.append({"review_id": int(row["review_request_id"]),
                      "reviewer": str(row["username"] or "好友"),
                      "status": str(row["status"] or ""),
                      "metric_delta": delta if isinstance(delta, list) else [],
                      "env_note": str(row["env_note"] or ""),
                      "at": float(row["created_at"] or 0)})
    return {"total": total, "ok": counts.get("ok", 0),
            "diff": counts.get("diff", 0), "fail": counts.get("fail", 0),
            "label": label, "items": items}
