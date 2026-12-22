"""第二十版 H4：运行进度预测（ETA）。

只做「基于现有数据的区间估计」，不训练新模型、不接管调度：

1. 进度来源优先级：
   a) 指标里的 step + 历史步长（最近窗口斜率）→ 外推；
   b) 日志里的 `Epoch x/y` / `step x/y` → 已知总步数；
   c) 拿不到总步数时，用同实验 / 同主机历史 run 的时长分布兜底。
2. 输出永远是一个**区间** + 依据 + 置信度，绝不展示「精确剩余 37 分钟」；
   样本不足时明确降级为「样本不足」，不硬编。
3. 提醒每类每次 run 只发一次（存 runs.eta_notified_json）；
   只提醒，不自动杀 run（自动停止是第二期，默认关）。
"""
import json
import re
import statistics
import time

from core import db

# 每类提醒的键：deadline / budget / stalled / almost_done
ALERT_KINDS = ("deadline", "budget", "stalled", "almost_done")
# 日志里的进度写法：epoch 3/50、step 120/1000、Epoch 3/50 等
_EPOCH_RE = re.compile(r"epoch\s*[:=]?\s*(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)", re.I)
_STEP_RE = re.compile(r"(?:step|iter)\s*[:=]?\s*(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)", re.I)
_IT_S_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:it|iter|step)s?\s*/\s*s", re.I)
WINDOW = 5            # 最近几个点算斜率
MIN_POINTS = 3        # 少于 3 个点不外推
STALL_SEC = 15 * 60   # 15 分钟没有推进算停滞
ALMOST_SEC = 10 * 60  # 预计 10 分钟内完成


def _pct(values, p):
    s = sorted(float(v) for v in values if v is not None)
    if not s:
        return 0.0
    k = min(len(s) - 1, max(0, int(round((len(s) - 1) * p))))
    return s[k]


def _median(values):
    s = [float(v) for v in values if v is not None]
    return statistics.median(s) if s else 0.0


def _metric_series(run_id, name=None, limit=400):
    """最近一段指标序列（name 可选）。返回 [{name, step, value, ts}]。"""
    where, args = ["run_id=?"], [int(run_id)]
    if name:
        where.append("name=?")
        args.append(str(name))
    args.append(int(limit))
    rows = db.q("SELECT name, step, value, ts FROM metrics WHERE %s ORDER BY id DESC LIMIT ?"
                % " AND ".join(where), tuple(args))
    return [dict(r) for r in reversed(rows)]


def _progress_from_metrics(rows):
    """用最近窗口的 step 增量外推「步/秒」，并尽量从日志补总步数。"""
    by_name = {}
    for r in rows:
        if r.get("step") is None or r.get("ts") is None:
            continue
        by_name.setdefault(str(r["name"]), []).append(r)
    if not by_name:
        return None
    # 选跨度最大、点数最多的那个指标：它最可能带训练步
    name, series = max(by_name.items(),
                       key=lambda kv: (len(kv[1]), float(kv[1][-1]["step"]) - float(kv[1][0]["step"])))
    if len(series) < MIN_POINTS:
        return None
    tail = series[-WINDOW:]
    dt = float(tail[-1]["ts"]) - float(tail[0]["ts"])
    ds = float(tail[-1]["step"]) - float(tail[0]["step"])
    if dt <= 0 or ds <= 0:
        return None
    steps_per_sec = ds / dt
    return {"name": name, "steps_per_sec": steps_per_sec,
            "last_step": float(tail[-1]["step"]),
            "last_ts": float(tail[-1]["ts"]),
            "points": len(tail)}


def _progress_from_log(lines):
    """从日志里读总步数 / 总 epoch（拿不到就返回 None）。"""
    for ln in reversed(list(lines or [])):
        text = str(ln)
        m = _STEP_RE.search(text)
        if m:
            cur, total = float(m.group(1)), float(m.group(2))
            if total > 0:
                return {"kind": "step", "current": cur, "total": total, "line": text[:200]}
        m = _EPOCH_RE.search(text)
        if m:
            cur, total = float(m.group(1)), float(m.group(2))
            if total > 0:
                return {"kind": "epoch", "current": cur, "total": total, "line": text[:200]}
        m = _IT_S_RE.search(text)
        if m and float(m.group(1)) > 0:
            return {"kind": "it_s", "it_s": float(m.group(1)), "line": text[:200]}
    return None


def _history_durations(experiment_id, host_id, exclude_run_id):
    """同实验（其次同主机）已结束 run 的时长分布（秒）。"""
    rows = db.q("""SELECT started_at, finished_at FROM runs
                   WHERE experiment_id=? AND id<>? AND status IN ('finished','failed','stopped')
                     AND COALESCE(started_at,0)>0 AND COALESCE(finished_at,0)>COALESCE(started_at,0)
                   ORDER BY id DESC LIMIT 20""",
                (int(experiment_id), int(exclude_run_id or 0)))
    vals = [float(r["finished_at"]) - float(r["started_at"]) for r in rows]
    source = "同实验历史"
    if not vals and host_id:
        rows = db.q("""SELECT started_at, finished_at FROM runs
                       WHERE host_id=? AND id<>? AND status IN ('finished','failed','stopped')
                         AND COALESCE(started_at,0)>0
                         AND COALESCE(finished_at,0)>COALESCE(started_at,0)
                       ORDER BY id DESC LIMIT 20""",
                    (int(host_id), int(exclude_run_id or 0)))
        vals = [float(r["finished_at"]) - float(r["started_at"]) for r in rows]
        source = "同主机历史"
    return vals, source


def _cost(run, hours):
    """按主机单卡单价 × 卡数折算预计花费；未设单价时明确不计费。"""
    try:
        host = db.get_host(run.get("host_id"), include_secrets=False) or {}
        price = float(host.get("gpu_price_per_hour") or 0)
        cards = float(db._run_cards(run["id"]))
    except Exception:
        price, cards = 0.0, 1.0
    if price <= 0:
        return {"cost_p50": 0.0, "cost_p90": 0.0, "billable": False,
                "price_per_hour": 0.0, "cards": cards}
    return {"cost_p50": round(hours["p50"] * price * cards, 4),
            "cost_p90": round(hours["p90"] * price * cards, 4),
            "billable": True, "price_per_hour": price, "cards": cards}


def estimate(run, now_ts=None, log_lines=None):
    """给一个 run 算 ETA 区间。run 是 runs 行（dict）；异常一律降级，不抛。"""
    now_ts = float(now_ts or time.time())
    run = dict(run or {})
    rid = int(run.get("id") or 0)
    if not rid or not run.get("experiment_id"):
        # 拿不到 run（权限 / 已删除）：明确降级为样本不足，不抛异常打断监控
        return {"run_id": rid, "elapsed_sec": 0, "remaining_sec": None,
                "remaining_p50_sec": None, "remaining_p90_sec": None,
                "finish_at_p50": 0, "finish_at_p90": 0, "hours_p50": 0.0,
                "hours_p90": 0.0, "cost_p50": 0.0, "cost_p90": 0.0,
                "billable": False, "cards": 1, "confidence": "low",
                "basis": "样本不足：读不到这个 run 的记录", "samples": 0,
                "done": False, "status": "", "updated_at": now_ts}
    started = float(run.get("started_at") or 0)
    elapsed = max(0.0, now_ts - started) if started else 0.0
    status = str(run.get("status") or "")
    done = status in ("finished", "failed", "lost", "stopped", "cancelled", "canceled")

    rows = _metric_series(rid)
    prog = _progress_from_metrics(rows)
    log_prog = _progress_from_log(log_lines or [])
    hist, hist_source = _history_durations(run.get("experiment_id"),
                                           run.get("host_id"), rid)

    remaining = {"p50": None, "p90": None}
    confidence, basis, samples = "low", "", 0
    total_steps = None
    if log_prog and log_prog.get("kind") == "step":
        total_steps = log_prog["total"]
        cur = log_prog["current"]
        if prog and prog["steps_per_sec"] > 0:
            remaining["p50"] = max(0.0, (total_steps - cur) / prog["steps_per_sec"])
            # p90 用 1.5 倍留出速度波动/评测停顿
            remaining["p90"] = remaining["p50"] * 1.5
            confidence = "high" if prog["points"] >= WINDOW else "medium"
            basis = "按最近 %d 个指标点线性外推（日志给出总步数 %d）" % (
                prog["points"], int(total_steps))
            samples = prog["points"]
        elif hist:
            remaining["p50"] = max(0.0, _median(hist) - elapsed)
            remaining["p90"] = max(0.0, _pct(hist, 0.9) - elapsed)
            confidence, basis = "low", "没有可用步长，改用%s的时长分布" % hist_source
            samples = len(hist)
    elif prog:
        # 有步长但没总步数：用历史 run 的最大 step 推断总量（样本不足就只说「至少还能跑」）
        max_steps = []
        for h in db.q("""SELECT MAX(m.step) AS s FROM metrics m
                         JOIN runs r ON r.id=m.run_id
                         WHERE r.experiment_id=? AND r.id<>? AND m.step IS NOT NULL
                           AND COALESCE(r.purpose,'full')<>'smoke'
                         GROUP BY r.id ORDER BY r.id DESC LIMIT 10""",
                      (int(run.get("experiment_id") or 0), rid)):
            if h.get("s"):
                max_steps.append(float(h["s"]))
        if max_steps and prog["steps_per_sec"] > 0:
            total = _median(max_steps)
            left = max(0.0, total - prog["last_step"])
            remaining["p50"] = left / prog["steps_per_sec"]
            remaining["p90"] = remaining["p50"] * 1.5
            confidence, samples = "low", prog["points"]
            basis = "按最近 %d 个点的步长外推，总步数取历史 run 的中位数（%d）" % (
                prog["points"], int(total))
        else:
            basis = ("有训练步长（%.4f step/s），但日志里没有总步数、历史 run 也不够，"
                     "暂时只给不出剩余时间" % prog["steps_per_sec"])
            confidence, samples = "low", prog["points"]
    elif hist:
        remaining["p50"] = max(0.0, _median(hist) - elapsed)
        remaining["p90"] = max(0.0, _pct(hist, 0.9) - elapsed)
        confidence, samples = "low", len(hist)
        basis = "拿不到训练步，按%s %d 次 run 的时长分布" % (hist_source, len(hist))
    else:
        basis = "样本不足：还没有指标 / 日志进度，也没有可用的历史 run"

    if remaining["p50"] is not None:
        remaining["p50"] = max(0.0, float(remaining["p50"]))
        remaining["p90"] = max(remaining["p50"], float(remaining["p90"] or remaining["p50"]))
        hours = {"p50": remaining["p50"] / 3600.0, "p90": remaining["p90"] / 3600.0}
        cost = _cost(run, hours)
        finish_p50 = now_ts + remaining["p50"]
        finish_p90 = now_ts + remaining["p90"]
    else:
        hours, cost = {"p50": 0.0, "p90": 0.0}, _cost(run, {"p50": 0.0, "p90": 0.0})
        finish_p50 = finish_p90 = 0.0

    data = {
        "run_id": rid,
        "elapsed_sec": int(elapsed),
        "remaining_sec": None if remaining["p50"] is None else int(remaining["p50"]),
        "remaining_p50_sec": None if remaining["p50"] is None else int(remaining["p50"]),
        "remaining_p90_sec": None if remaining["p90"] is None else int(remaining["p90"]),
        "finish_at_p50": int(finish_p50),
        "finish_at_p90": int(finish_p90),
        "hours_p50": round(hours["p50"], 3),
        "hours_p90": round(hours["p90"], 3),
        "cost_p50": cost["cost_p50"],
        "cost_p90": cost["cost_p90"],
        "billable": cost["billable"],
        "cards": cost["cards"],
        "confidence": confidence,
        "basis": basis,
        "samples": samples,
        "done": done,
        "status": status,
        "updated_at": now_ts,
    }
    if prog:
        data["steps_per_sec"] = round(prog["steps_per_sec"], 6)
        data["last_step"] = prog["last_step"]
    if log_prog:
        data["log_progress"] = log_prog
    return data


def save(run_id, data):
    try:
        db.ex("UPDATE runs SET eta_json=? WHERE id=?",
              (json.dumps(data, ensure_ascii=False), int(run_id)))
    except Exception:
        pass
    return data


def load(run):
    try:
        return json.loads((run or {}).get("eta_json") or "{}") or None
    except Exception:
        return None


def _notified(run):
    try:
        return set(json.loads((run or {}).get("eta_notified_json") or "[]") or [])
    except Exception:
        return set()


def _mark_notified(run_id, kinds):
    try:
        db.ex("UPDATE runs SET eta_notified_json=? WHERE id=?",
              (json.dumps(sorted(set(kinds)), ensure_ascii=False), int(run_id)))
    except Exception:
        pass


def _project_remaining_budget(project_id):
    budget = db.project_monthly_budget(project_id)
    if budget <= 0:
        return None
    month = time.strftime("%Y-%m")
    used = max(db.budget_ledger_sum(project_id, month=month)["amount"],
               db.budget_month_actual(project_id, month=month)["total"])
    return max(0.0, round(budget - used, 4))


def _notify(run, exp, title, body, link):
    """站内通知 + 卡卡播报（复用现有通道，不另建）。"""
    try:
        recipients = set()
        pid = int(exp.get("project_id") or 0)
        if pid:
            for m in db.q("SELECT user_id FROM project_members WHERE project_id=?", (pid,)):
                recipients.add(int(m["user_id"]))
        if exp.get("user_id"):
            recipients.add(int(exp["user_id"]))
        db.notify_many(recipients, title, kind="eta", body=body, link=link)
    except Exception:
        pass
    try:
        from core import kaka
        kaka._broadcast_for_exp(int(run.get("experiment_id") or 0), "run_eta",
                                body[:180], uid=exp.get("user_id"))
    except Exception:
        pass


def _project_alerts_on(project_id):
    if not project_id:
        return True
    row = db.q1("SELECT COALESCE(eta_alerts,1) AS v FROM projects WHERE id=?",
                (int(project_id),))
    return bool((row or {}).get("v", 1))


def check_alerts(run, eta, now_ts=None):
    """到达提醒：预计超期 / 超预算 / 停滞 / 即将完成。每类每 run 只发一次。

    只提醒，不自动停止 run。
    """
    now_ts = float(now_ts or time.time())
    rid = int(run.get("id") or 0)
    exp = db.get_experiment(run.get("experiment_id")) or {}
    pid = int(exp.get("project_id") or 0)
    if not _project_alerts_on(pid):
        return []
    notified = _notified(run)
    fired = []
    deadline = float(run.get("deadline_at") or 0)
    finish_p90 = float(eta.get("finish_at_p90") or 0)

    if (deadline and deadline > now_ts and finish_p90
            and finish_p90 > deadline and "deadline" not in notified):
        fired.append(("deadline",
                      "预计会超过「最晚跑完时间」",
                      "run #%s 预计 %s 之后才结束（最晚要求 %s），可以停掉、换小配置或调整期限。"
                      % (rid, time.strftime("%m-%d %H:%M", time.localtime(finish_p90)),
                         time.strftime("%m-%d %H:%M", time.localtime(deadline)))))
    remaining = _project_remaining_budget(pid) if pid else None
    if (remaining is not None and eta.get("billable")
            and float(eta.get("cost_p90") or 0) > remaining
            and "budget" not in notified):
        fired.append(("budget", "预计会超出项目本月剩余额度",
                      "run #%s 预计再花 ¥%.2f–%.2f，本月只剩 ¥%.2f；不会自动停止，请你决定。"
                      % (rid, float(eta.get("cost_p50") or 0),
                         float(eta.get("cost_p90") or 0), remaining)))
    # 停滞：最近 15 分钟既没有新指标、也没有日志增长
    last_metric = db.q1("SELECT MAX(ts) AS t FROM metrics WHERE run_id=?", (rid,)) or {}
    last_log = db.q1("SELECT MAX(ts) AS t FROM stream_events WHERE run_id=?", (rid,)) or {}
    last_ts = max(float(last_metric.get("t") or 0), float(last_log.get("t") or 0))
    if last_ts and now_ts - last_ts > STALL_SEC and "stalled" not in notified:
        fired.append(("stalled", "运行可能卡住了",
                      "run #%s 已经 %d 分钟没有新指标 / 日志推进，检查是否卡在数据加载或死锁。"
                      % (rid, int((now_ts - last_ts) / 60))))
    if (eta.get("remaining_sec") is not None
            and float(eta.get("remaining_sec") or 0) <= ALMOST_SEC
            and "almost_done" not in notified):
        fired.append(("almost_done", "预计 10 分钟内完成",
                      "run #%s 预计还需 %d 分钟，可以准备下一组实验。"
                      % (rid, max(1, int(float(eta.get("remaining_sec") or 0) / 60)))))
    if fired:
        _mark_notified(rid, notified | {k for k, _, _ in fired})
        for key, title, text in fired:
            _notify(run, exp, title, text, "/exp/%s" % int(run.get("experiment_id") or 0))
    return [k for k, _, _ in fired]


def refresh(run_id, now_ts=None, check=True):
    """监控线程每 60 秒调一次：算 → 落库 → 提醒。

    失败静默降级，绝不打断监控循环。
    """
    try:
        run = db.get_run(run_id)
        if not run:
            return None
        if str(run.get("purpose") or "full") == "smoke":
            return None
        if str(run.get("status") or "") not in ("pending", "uploading", "setup", "running"):
            return load(dict(run))
        lines = (run.get("log_tail") or "").split("\n")
        data = estimate(dict(run), now_ts=now_ts, log_lines=lines)
        save(run_id, data)
        if check:
            check_alerts(dict(run), data, now_ts=now_ts)
        return data
    except Exception:
        import traceback
        traceback.print_exc()
        return None


def finalize(run_id):
    """run 结束时记「预计 vs 实际」误差，供按月校准。"""
    try:
        run = db.get_run(run_id)
        if not run:
            return
        data = load(dict(run))
        if not data:
            return
        started = float(run.get("started_at") or 0)
        finished = float(run.get("finished_at") or 0) or db.now()
        actual = max(0.0, finished - started)
        pred = data.get("remaining_p50_sec")
        if pred is None or not started:
            data["final"] = {"actual_sec": int(actual), "predicted_sec": None,
                             "error_ratio": None, "available": False}
        else:
            data["final"] = {
                "actual_sec": int(actual),
                "predicted_sec": int(float(data.get("elapsed_sec") or 0) + float(pred)),
                "predicted_remaining_sec": int(pred),
                "error_ratio": round(
                    (float(pred) - (actual - float(data.get("elapsed_sec") or 0)))
                    / max(1.0, actual - float(data.get("elapsed_sec") or 0)), 4),
                "available": True,
            }
        data["done"] = True
        data["finished_at"] = int(finished)
        save(run_id, data)
    except Exception:
        pass


def project_summary(project_id, month=None, limit=200):
    """项目设置里的「ETA 准不准」：按月汇总预计 vs 实际误差。"""
    month = month or time.strftime("%Y-%m")
    rows = [dict(r) for r in db.q(
        """SELECT eta_json, started_at, finished_at FROM runs r
           JOIN experiments e ON e.id=r.experiment_id
           WHERE e.project_id=? AND COALESCE(r.purpose,'full')<>'smoke'
             AND r.status IN ('finished','failed','stopped','lost')
           ORDER BY r.id DESC LIMIT ?""",
        (int(project_id or 0), int(limit)))]
    errors, samples, available = [], 0, 0
    for r in rows:
        fin = float(r.get("finished_at") or 0)
        if time.strftime("%Y-%m", time.localtime(fin)) != month:
            continue
        try:
            data = json.loads(r.get("eta_json") or "{}") or {}
        except Exception:
            data = {}
        samples += 1
        final = data.get("final") or {}
        if final.get("available") and final.get("error_ratio") is not None:
            available += 1
            errors.append(abs(float(final["error_ratio"])))
    return {
        "month": month,
        "samples": samples,
        "available": available,
        "median_abs_error": round(_median(errors), 4) if errors else None,
        "p90_abs_error": round(_pct(errors, 0.9), 4) if errors else None,
        "note": ("ETA 只用于排期参考，不参与自动停止或自动决策；"
                 "误差 =（预计剩余 − 实际剩余）/ 实际剩余。"),
    }


def queue_eta(items=None, now_ts=None):
    """排队项「预计开始」区间：按当前在跑的 run 的 ETA 估算空出顺序。

    明确写「按当前运行估算，不保证」；拿不到任何 ETA 时返回空。
    """
    now_ts = float(now_ts or time.time())
    items = items if items is not None else db.list_run_queue(limit=50)
    running = [dict(r) for r in db.q(
        """SELECT * FROM runs WHERE status IN ('pending','uploading','setup','running')
           ORDER BY id""")]
    frees = []
    for r in running:
        data = load(r) or {}
        rem = data.get("remaining_sec")
        frees.append((now_ts + float(rem)) if rem is not None else None)
    if not any(f is not None for f in frees):
        return {}
    frees = [f for f in frees if f is not None]
    out, offset = {}, 0.0
    queued = [it for it in items if str(it.get("state")) == "queued"]
    for i, it in enumerate(queued):
        start = min(frees) + offset if frees else now_ts
        out[int(it["id"])] = {
            "start_at": int(start),
            "start_at_latest": int(start + ALMOST_SEC),
            "note": "按当前运行估算，不保证",
        }
        offset += ALMOST_SEC
    return out
