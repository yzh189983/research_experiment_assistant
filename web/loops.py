"""后台常驻任务：重启恢复、心跳巡检、预算巡检、并发队列、预约自动起跑、统计与保留策略。

这些函数都在独立线程里跑，不进请求上下文，所以统一用 `config.as_user(uid)` 重设用户；
`app.py` 只在进程入口按名字起线程。
"""
import json
import os
import random
import time

import config
from core import bus, crypto, db, gitlineage, kaka, mail, monitor, workspace
from core.integration import data_drift, reminders
from core.storage import backup as data_backup
from web import deps as webdeps
from web.deps import _job_run, _max_active_runs, _trash_keep_days, log


def bootstrap():
    """重启恢复：把活跃 run 交回执行器（租约驱动）。

    有活租约说明别的进程正在盯，直接跳过；其余交给 `worker.recover_run`
    抢租约 → 探活 → 已退出就收尾 / 还活着就重挂监控。抢不到或连不上就留给下一轮，
    不在这里直接判 lost（失联只能由「远端确认进程消失」得出）。
    """
    from core.execution import worker as executor
    for r in db.active_runs():
        if r["status"] not in ("running", "setup", "uploading"):
            continue
        lease = db.get_lease(r["id"])
        if lease and lease.get("alive"):
            continue
        with config.as_user(r.get("user_id") or 1):
            try:
                executor.recover_run(r)
            except Exception as e:
                log.warning("[bootstrap] run=%s 恢复失败: %s", r["id"], e)


def _stale_conclusion_loop(loop=True):
    """A6 兜底：证据 run 被清理/回收后，verified 结论降级成 stale。

    列表接口读前也会调一次（保证用户看到的即时正确），这里只是让「没人打开页面」
    的时候也不会长期挂着一条过期复核标记。
    """
    while True:
        time.sleep(600)
        try:
            n = db.refresh_stale_conclusions()
            if n:
                log.info("[conclusions] %s 条结论的依据已失效，标记为待复核", n)
        except Exception as e:
            log.warning("[conclusions] 降级巡检失败: %s", e)
        if not loop:
            break


_recover_retry = {}          # run_id -> 下次可再试的时间（探活失败退避）


def _reap_stale_runs(loop=True):
    """A1：租约巡检（替代「心跳超时直接判 lost」）。

    租约过期只说明原持有者可能失联，不再直接判 lost：由任意执行器接管
    （抢新 fencing），远端已退出就收尾、还活着就重挂监控、
    只有 pid 与退出码都不见了才判失联。巡检间隔默认 5s（租约 15s、续约 5s）。
    """
    from core.execution import worker as executor
    try:
        interval = max(1.0, float(os.environ.get("REKIT_LEASE_PATROL_SEC", "5")))
    except (TypeError, ValueError):
        interval = 5.0
    while True:
        time.sleep(interval)
        if executor.role() == "web":
            continue        # web 角色不碰执行状态，接管交给 worker 进程
        try:
            now = time.time()
            for r in db.active_runs_with_lease():
                if (r.get("remote_dir") or "").startswith("~/demo_run"):
                    continue    # 演示数据：没有真实远程进程，跳过巡检
                if r["lease_alive"] or monitor.is_watching(r["id"]):
                    continue    # 有活租约或本进程在盯：不用管
                if _recover_retry.get(r["id"], 0) > now:
                    continue
                with config.as_user(r.get("user_id") or 1):
                    outcome = executor.recover_run(r)
                if outcome is None:
                    _recover_retry[r["id"]] = now + 60
                else:
                    _recover_retry.pop(r["id"], None)
                    log.info("[reaper] run=%s 接管结果：%s", r["id"], outcome)
        except Exception as e:
            log.warning("[reaper] 巡检异常: %s", e)
        if not loop:
            break


def _budget_patrol_once():
    """T20 + A5：预算巡检 —— 软阈值只提醒，硬阈值提醒并熔断排队任务。

    只把 `queued` 置 `blocked_budget`，已在跑的 run 不杀（避免浪费已花成本）。
    """
    from core.agent import kaka
    from core import notify
    cfg = config.load_config()
    nc = (cfg.get("notify") or {})
    if notify._quiet_now(nc.get("quiet_hours", "")):
        return 0
    try:
        soft = float((cfg.get("limits") or {}).get("budget_soft_ratio") or 0.8)
    except (TypeError, ValueError):
        soft = 0.8
    soft = min(max(soft, 0.05), 1.0)
    sent = 0
    try:
        db.expire_command_approvals()      # A7：超时审批顺带清理，避免长期 pending
    except Exception:
        log.exception("[policy] 审批超时清理失败")
    for p in db.projects_with_budget():
        try:
            st = db.budget_status(p["id"])
            budget = float(st.get("budget") or 0)
            used = float(st.get("used") or 0)
            if budget <= 0:
                continue
            pct = used / budget
            if pct >= 1:
                if not db.budget_alert_sent_today(p["id"]):
                    kaka.broadcast(p["id"], "budget_alert", "本月预算已超限",
                                   f"已占用 {used:.2f}，预算 {budget:.2f}"
                                   f"（{int(pct * 100)}%），新的运行将被挂起",
                                   extra={"project_id": p["id"], "cost": used,
                                          "budget": budget})
                    sent += 1
                blocked = db.block_queued_runs(p["id"])
                if blocked:
                    kaka.broadcast(p["id"], "budget_fuse", "已暂停排队任务",
                                   f"预算用尽，{blocked} 个排队中的运行已挂起；"
                                   f"调高预算或等新月份后可在队列页放行",
                                   extra={"project_id": p["id"], "blocked": blocked})
                    sent += 1
            elif pct >= soft and not db.budget_alert_sent_today(p["id"], kind="budget_warn"):
                kaka.broadcast(p["id"], "budget_warn", "本月预算接近上限",
                               f"已占用 {used:.2f} / {budget:.2f}"
                               f"（{int(pct * 100)}%），超过后将挂起新运行",
                               extra={"project_id": p["id"], "cost": used,
                                      "budget": budget, "ratio": round(pct, 3)})
                sent += 1
        except Exception:
            log.exception("[budget] 项目 #%s 巡检失败", p.get("id"))
    try:
        sent += _platform_budget_patrol()
    except Exception:
        log.exception("[budget] 平台级预算巡检失败")
    return sent


def _platform_budget_patrol():
    """E7：平台月度总花费超过 limits.monthly_cost 时，给管理员发站内通知。

    同一自然月只提醒一次（靠 notifications 里 kind=platform_budget 的当月记录去重）。
    """
    cfg = config.load_config()
    try:
        limit = float((cfg.get("limits") or {}).get("monthly_cost") or 0)
    except (TypeError, ValueError):
        limit = 0.0
    if limit <= 0:
        return 0
    usage = db.platform_usage()
    cost = float(usage.get("cost") or 0)
    if cost < limit:
        return 0
    month = usage.get("month") or time.strftime("%Y-%m")
    try:
        month_start = time.mktime(time.strptime(month + "-01", "%Y-%m-%d"))
    except ValueError:
        month_start = 0
    seen = db.q1("""SELECT COUNT(*) AS n FROM notifications
                    WHERE kind='platform_budget' AND COALESCE(ts,0)>=?""", (month_start,))
    if seen and int(seen["n"] or 0):
        return 0
    pct = int(cost * 100 / limit)
    body = ("本月已花费 %.2f，阈值 %.2f（%d%%）。LLM %.2f · GPU %.2f，"
            "建议暂停非必要批量任务或提高 limits.monthly_cost。"
            % (cost, limit, pct, float(usage.get("llm_cost") or 0),
               float(usage.get("gpu_cost") or 0)))
    n = 0
    if (cfg.get("limits") or {}).get("notify_admins", True):
        for u in db.list_users():
            if (u.get("role") or "") == "admin":
                n += 1 if db.add_notification(u["id"], "平台本月花费已超阈值",
                                               kind="platform_budget", body=body,
                                               link="/admin") else 0
    return n


def _launch_run(eid, host_id, ds_ids=None, tag="自动", purpose="full"):
    """装配并启动一次 run（不依赖 request），供排队执行 / 预约自动启动复用。

    与 api_run 用同一套 db / gitlineage / bus / bg 原语；没有合并成一个函数，
    是因为 api_run 还要做权限校验和响应组装，拆开反而更容易改坏。
    """
    eid = int(eid)
    exp = db.get_experiment(eid)
    if not exp:
        raise RuntimeError("实验不存在")
    if not exp.get("code_json"):
        raise RuntimeError("实验还没有代码")
    if not int(host_id or 0):
        raise RuntimeError("没有指定运行主机")
    code = json.loads(exp["code_json"])
    for f in code.get("files", []):
        try:
            f["content"] = workspace.read_file(eid, f["path"])
        except Exception:
            pass
    # A5：排队 / 预约启动同样先预扣，预算不足就抛 BudgetExceeded，由调用方挂起
    project_id = int(exp.get("project_id") or 0)
    reservation = None
    purpose = "smoke" if str(purpose or "").lower() == "smoke" else "full"
    if project_id:
        est = db.estimate_run_budget(eid, host_id)
        amount = est["amount"]
        if purpose == "smoke":
            from core.execution import smoke as smoke_mod
            amount = round(float(amount or 0) * smoke_mod.SMOKE_BUDGET_RATIO, 4)
        reservation = db.budget_reserve(project_id, amount,
                                        note=("%s启动预扣（实验 #%s）"
                                              % ("试跑" if purpose == "smoke" else "排队", eid)))
        if not reservation["ok"]:
            raise db.BudgetExceeded(reservation.get("reason") or "本月预算不足",
                                    {"budget": reservation, "estimate": est})
    snapshot = []
    try:
        with db.transaction():
            run_id = db.create_run(eid, int(host_id), remote_dir="",
                                   local_dir=workspace.exp_dir(eid), tag=tag,
                                   purpose=purpose)
            if reservation and reservation.get("reservation_id"):
                db.budget_bind_run(reservation["reservation_id"], run_id)
            seed = int(os.environ.get("REKIT_SEED")
                       or random.SystemRandom().randint(1, 2147483647))
            db.update_run(run_id, env_json=json.dumps({"seed": seed}))
            sha = gitlineage.commit_snapshot(eid, code, run_id, message=exp["title"])
            db.update_run(run_id, git_sha=sha)
            if ds_ids:
                snapshot = db.dataset_snapshot(exp.get("project_id") or 0, ds_ids)
                if snapshot:
                    db.update_run(run_id,
                                  dataset_json=json.dumps(snapshot, ensure_ascii=False))
            db.add_audit(eid, "run", f"{tag}启动",
                         {"run_id": run_id, "sha": sha, "host_id": int(host_id)},
                         decision="开始运行", run_id=run_id)
            db.add_event(eid, run_id, f"{tag}启动运行（快照 {sha[:8]}）", kind="stage")
            db.update_experiment(eid, status="running")
    except Exception:
        if reservation and reservation.get("reservation_id"):
            db.budget_cancel_reservation(reservation["reservation_id"])
        raise
    bus.status(eid, "running", run_id)
    try:
        data_drift.warn_on_start(eid, run_id)      # 数据被换过就提醒，不拦启动
    except Exception as e:
        log.warning("[data_drift] 检查失败：%s", crypto.redact(str(e)))
    webdeps.bg(eid, "run", lambda _eid, _rid=run_id, _hid=int(host_id), _code=code,
               _seed=seed: _job_run(_eid, _rid, _hid, _code, _seed, purpose=purpose))
    return run_id




def _next_queue_entry(now_ts=None):
    """G6：按优先级取队首，并优先让「当前项目并发没到上限」的任务先跑。

    全都被项目公平挡住而全局仍有空位时放开（不做硬配额），避免一个项目
    自己把队列堵死。
    """
    candidates = db.queue_candidates(now_ts=now_ts, limit=50)
    if not candidates:
        return None
    try:
        per = max(0, int(os.environ.get("REKIT_MAX_PROJECT_RUNS", "1")))
    except (TypeError, ValueError):
        per = 1
    if per:
        for entry in candidates:
            pid = int(entry.get("project_id") or 0)
            if pid and db.active_project_run_count(pid) >= per:
                continue
            return entry
    return candidates[0]


def _run_queue_loop():
    """F22：有并发空位就从队列取最早的 run 启动。"""
    try:
        interval = max(5, int(os.environ.get("REKIT_QUEUE_PATROL_SEC", "10")))
    except (TypeError, ValueError):
        interval = 10
    time.sleep(min(interval, 10))
    while True:
        try:
            while db.active_run_count() < _max_active_runs():
                entry = _next_queue_entry()
                if not entry:
                    break
                qid = int(entry["id"])
                uid = int(entry.get("user_id") or 0)
                try:
                    with config.as_user(uid or None):
                        try:
                            ds_ids = json.loads(entry.get("dataset_ids") or "[]")
                        except Exception:
                            ds_ids = []
                        run_id = _launch_run(entry["experiment_id"], entry["host_id"],
                                             ds_ids, tag="排队",
                                             purpose=entry.get("purpose") or "full")
                        db.set_queue_state(qid, "running", run_id=run_id)
                        kaka.broadcast(int(entry.get("project_id") or 0), "run_started",
                                       f"排队任务已启动（run #{run_id}）",
                                       f"实验「{entry.get('exp_title') or entry['experiment_id']}」",
                                       exp_id=int(entry["experiment_id"]), uid=uid or None)
                except db.BudgetExceeded as e:
                    msg = crypto.redact(str(e))
                    db.set_queue_state(qid, "blocked_budget", error=msg)
                    log.info("[queue] 排队任务 %s 因预算不足挂起：%s", qid, msg)
                    break        # 预算不足时继续取下一个也只是同样被拒
                except Exception as e:
                    msg = crypto.redact(str(e))
                    db.set_queue_state(qid, "failed", error=msg)
                    log.warning("[queue] 排队任务 %s 启动失败：%s", qid, msg)
        except Exception:
            log.exception("[queue] 队列巡检异常")
        time.sleep(interval)


def _reservation_notify(r, kind, run_id=None):
    """站内群聊 + 预约人邮箱 + 用户 webhook；三个渠道各自失败互不影响。"""
    from core import notify
    pid = int(r.get("project_id") or 0)
    uid = int(r.get("user_id") or 0)
    start = time.strftime("%m-%d %H:%M", time.localtime(float(r.get("start_at") or 0)))
    res_name = r.get("resource_name") or f"GPU #{r.get('resource_id')}"
    # broadcast 会自动加「【预约即将开始】」这类标签，这里只放具体内容，免得标题重复
    title = {"remind": "10 分钟后开始", "started": "已自动启动",
             "noshow": "超时未启动"}.get(kind, "提醒")
    text = {
        "remind": f"你预约的 {res_name} 将于 {start} 开始，请在到点后启动运行"
                  f"（项目开启「到点自动启动」且预约填了命令时会自动起跑）。",
        "started": f"预约到点，已自动启动运行 #{run_id}（{res_name}）。",
        "noshow": f"预约 {start} 开始、{res_name} 超过 15 分钟没有关联运行，已标记爽约；"
                  f"爽约会影响之后的可预约窗口。",
    }.get(kind, "")
    if not text:
        return
    try:
        kaka.broadcast(pid, f"gpu_reservation_{kind}", title, text, uid=uid or None)
    except Exception:
        log.exception("[reservation] 群聊通知失败")
    email = (r.get("email") or "").strip()
    if email:
        try:
            mail.send_mail(email, f"[ReKit] GPU 预约：{title}", text)
        except Exception as e:
            log.info("[reservation] 邮件通知跳过：%s", crypto.redact(str(e)))
    try:
        notify.send_to_user(uid, "reservation", text, title=title, url_path=f"/projects/{pid}")
    except Exception:
        log.info("[reservation] webhook 通知跳过")


def _autostart_reservation(r):
    """F13：预约到点自动起跑（装配逻辑复用 _launch_run）。"""
    if not int(r.get("experiment_id") or 0):
        raise RuntimeError("预约没有关联有效实验")
    run_id = _launch_run(r["experiment_id"], r.get("host_id"), None, tag="预约到点自动")
    db.set_reservation_patrol_state(r["id"], status="active", run_id=run_id)
    return run_id


def _reservation_patrol_loop():
    """F13：每 60 秒扫一遍预约：10 分钟提醒 → 到点自动启动 → 超时判爽约。"""
    try:
        interval = max(15, int(os.environ.get("REKIT_RESERVATION_PATROL_SEC", "60")))
    except (TypeError, ValueError):
        interval = 60
    time.sleep(min(interval, 20))          # 启动后错开一点，别和别的线程抢
    while True:
        try:
            handled = 0
            for r in db.gpu_patrol_candidates():
                phase = r.get("phase")
                uid = int(r.get("user_id") or 0)
                try:
                    with config.as_user(uid or None):
                        if phase == "remind":
                            _reservation_notify(r, "remind")
                            db.set_reservation_patrol_state(r["id"], remind_now=True)
                        elif phase == "start":
                            run_id = _autostart_reservation(r)
                            _reservation_notify(r, "started", run_id=run_id)
                        elif phase == "noshow":
                            db.set_reservation_patrol_state(r["id"], status="no_show")
                            _reservation_notify(r, "noshow")
                        handled += 1
                except Exception as e:
                    log.warning("[reservation] 预约 %s（%s）处理失败：%s",
                                       r.get("id"), phase, crypto.redact(str(e)))
                    # 自动启动失败也标爽约：否则每分钟都会重试同一单，日志会被刷爆
                    if phase == "start":
                        try:
                            db.set_reservation_patrol_state(r["id"], status="no_show")
                        except Exception:
                            pass
            if handled:
                log.info("[reservation] 处理了 %d 条预约", handled)
        except Exception:
            log.exception("[reservation] 巡检异常")
        time.sleep(interval)


def _budget_patrol_loop():
    """T20：每 30 分钟巡检一次；每天每项目最多播报一次（靠群聊消息去重）。"""
    while True:
        time.sleep(1800)
        try:
            n = _budget_patrol_once()
            if n:
                log.info("[budget] 已播报 %d 个超预算项目", n)
        except Exception:
            log.exception("[budget] 巡检异常")


def _admin_stats_loop():
    """O8：每天 0 点写一行累计快照，供看板 KPI 卡显示「较昨日」。

    页面访问时 admin_overview() 也会兜底补写当天这一行，所以这里睡过头最多
    是「今天的快照晚几分钟」，不会缺数据；反过来线程先写了也不会重复。
    """
    from datetime import datetime, timedelta
    time.sleep(60)                    # 启动后先等一分钟，避开 bootstrap 高峰
    while True:
        try:
            db.admin_stats_write()
        except Exception as e:
            log.warning("[admin-stats] 写快照失败: %s", e)
        try:
            # E1：每天一份自动备份（文件名按日期，重复调用直接跳过）
            p = data_backup.daily_backup()
            if p:
                log.info("[backup] 已生成每日备份 %s", os.path.basename(p))
        except Exception as e:
            log.warning("[backup] 自动备份失败: %s", e)
        now_dt = datetime.now()
        nxt = (now_dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        time.sleep(max(60, (nxt - now_dt).total_seconds()))


def _retention_loop():
    """T24：每天清一次 —— 归档过期指标明细、清理过期审计日志。

    阈值用环境变量覆盖（REKIT_METRICS_KEEP_DAYS / REKIT_AUDIT_KEEP_DAYS），
    设为 0 表示不清理。只动已结束的 run，正在跑的指标一条不删。
    """
    time.sleep(1800)                  # 启动后先等 30 分钟，避开启动高峰
    while True:
        try:
            metrics_days = int(os.environ.get("REKIT_METRICS_KEEP_DAYS", "180"))
            audit_days = int(os.environ.get("REKIT_AUDIT_KEEP_DAYS", "365"))
            if metrics_days > 0:
                r = db.archive_metrics_before(metrics_days)
                if r["rows"]:
                    log.info("[retention] 归档 %d 条指标（%d 个 run）→ data/archive/",
                                    r["rows"], r["runs"])
            if audit_days > 0:
                n = db.prune_audit_log(audit_days)
                if n:
                    log.info("[retention] 清理 %d 条过期审计日志", n)
            # T24：用量明细与普通事件同样按保留期归档清理（成本统计看月度，一年足够）
            if metrics_days > 0:
                u = db.prune_usage_log(metrics_days)
                if u:
                    log.info("[retention] 清理 %d 条过期用量记录", u)
                ev = db.prune_events(metrics_days)
                if ev:
                    log.info("[retention] 清理 %d 条过期事件", ev)
            # GPU 采样：超保留期压成按天聚合，再删明细
            gpu_days = int(os.environ.get("REKIT_GPU_KEEP_DAYS", "7"))
            if gpu_days > 0:
                agg, removed = db.compact_gpu_samples(gpu_days)
                if removed:
                    log.info("[retention] GPU 采样归档 %d 组、清理 %d 条明细", agg, removed)
            # E5/E6/E9：回收站到期物理删除、通知与登录设备过期清理
            try:
                keep = _trash_keep_days()
                purged = db.purge_expired_trash(days=keep)
                if purged:
                    log.info("[retention] 回收站清理 %d 个过期实验", purged)
                db.prune_notifications(days=90)
                db.prune_user_sessions(days=90)
            except Exception:
                log.exception("[retention] 回收站/通知清理异常")
        except Exception:
            log.exception("[retention] 清理异常")
        time.sleep(23.5 * 3600)       # 之后约每天一次


def _reminder_loop():
    """定时邮件提醒：每 ``reminders.poll_seconds`` 秒扫一遍用户设置。

    只在 worker / all 角色跑，避免 web + worker 双进程重复发信；单进程部署
    （role=all）照常工作。发送失败只记日志，不抛出、不影响巡检主流程。
    """
    from core.execution import worker as executor
    try:
        interval = max(5, int((config.load_global_config().get("reminders") or {})
                              .get("poll_seconds") or 30))
    except (TypeError, ValueError):
        interval = 30
    time.sleep(15)                    # 启动后错开，别和 bootstrap / 备份抢
    while True:
        try:
            if executor.role() != "web":
                stats = reminders.run_due()
                if stats.get("sent"):
                    log.info("[reminders] 本轮发送 %d 封", stats["sent"])
        except Exception:
            log.exception("[reminders] 巡检异常")
        time.sleep(interval)


# ==================== E1 回归看护 ====================

_REGRESSION_ACTIVE = ("pending", "uploading", "setup", "running")


def _regression_notify(exp, watch, title, body, kind="regression"):
    """站内通知 + webhook，两个渠道各自失败互不影响。"""
    try:
        db.add_notification(exp.get("user_id"), title, kind=kind, body=body,
                            link="/exp/%s" % exp.get("id"))
    except Exception:
        log.exception("[regression] 站内通知失败")
    try:
        from core import notify
        notify.send_to_user(exp.get("user_id") or 0, "regression", body,
                            title=title, url_path="/exp/%s" % exp.get("id"))
    except Exception as e:
        log.info("[regression] webhook 通知跳过：%s", crypto.redact(str(e)))


def _watch_host(exp, baseline_run):
    """回归 run 落点：实验默认主机 > 基线主机 > 上一次 run 的主机。"""
    if str(exp.get("exec_target") or "").lower() == "local":
        try:
            return db.ensure_local_host(exp.get("user_id"))
        except Exception:
            return 0
    for hid in (exp.get("default_host_id"), (baseline_run or {}).get("host_id")):
        try:
            hid = int(hid or 0)
        except (TypeError, ValueError):
            continue
        if hid and db.get_host(hid, uid=exp.get("user_id")):
            return hid
    last = db.latest_run(exp["id"], uid=exp.get("user_id"))
    try:
        hid = int((last or {}).get("host_id") or 0)
        if hid and db.get_host(hid, uid=exp.get("user_id")):
            return hid
    except Exception:
        pass
    return 0


def _regression_patrol_once(now_ts=None):
    """扫一轮回归看护：先收「已跑完待判定」的，再起到点的。返回处理条数。

    可被测试直接调用（不依赖线程与睡眠）。
    """
    from core.analysis import regression as regression_mod
    ts = time.time() if now_ts is None else float(now_ts)
    handled = 0
    try:
        watches = db.list_regression_watches(enabled_only=True)
    except Exception:
        log.exception("[regression] 读取看护列表失败")
        return 0
    for watch in watches:
        eid = int(watch.get("experiment_id") or 0)
        try:
            with config.as_user(watch.get("user_id") or None):
                exp = db.get_experiment(eid)
                if not exp:
                    continue
                baseline = db.get_run(int(watch.get("baseline_run_id") or 0)) if \
                    watch.get("baseline_run_id") else None
                rows = db.q(
                    "SELECT * FROM runs WHERE experiment_id=? AND tag='回归' "
                    "ORDER BY id DESC LIMIT 1", (eid,))
                last_reg = dict(rows[0]) if rows else None
                last_result = watch.get("last_result") or {}

                # 1) 已经有回归 run 在跑：等它结束，不顺延也不重复起
                if last_reg and last_reg.get("status") in _REGRESSION_ACTIVE:
                    if not watch.get("next_reason"):
                        db.set_regression_watch_state(
                            watch["id"], next_reason="回归 run #%s 运行中" % last_reg["id"])
                    continue

                # 2) 跑完还没判：与基线比，写结果并安排下一轮
                if last_reg and last_result.get("new_run_id") != last_reg.get("id"):
                    handled += 1
                    next_at = regression_mod.next_run_at(watch.get("cadence"), ts)
                    if last_reg.get("status") != "finished":
                        summary = "回归 run #%s 未正常结束（%s）" % (
                            last_reg.get("id"), last_reg.get("status"))
                        db.set_regression_watch_state(
                            watch["id"], last_status="error",
                            last_result={"status": "error", "summary": summary,
                                         "new_run_id": last_reg.get("id"),
                                         "baseline_run_id": baseline and baseline["id"],
                                         "checked_at": ts},
                            next_run_at=next_at, next_reason="")
                        _regression_notify(
                            exp, watch, "回归看护：本次回归运行失败",
                            "实验「%s」的回归 run #%s 未正常结束（%s），"
                            "下一次将在 %s 重试。" % (
                                exp.get("title"), last_reg.get("id"),
                                last_reg.get("status"),
                                time.strftime("%m-%d %H:%M", time.localtime(next_at))))
                        continue
                    result = regression_mod.evaluate(
                        baseline, last_reg, tolerance=watch.get("tolerance") or {},
                        exp=exp)
                    result["checked_at"] = ts
                    db.set_regression_watch_state(
                        watch["id"], last_status=result.get("status"),
                        last_result=result, last_run_at=last_reg.get("finished_at") or ts,
                        next_run_at=next_at, next_reason="")
                    label = {"pass": "通过", "regressed": "退化", "improved": "改善",
                             "incomparable": "不可比"}.get(result.get("status"),
                                                          result.get("status"))
                    _regression_notify(
                        exp, watch, "回归看护：%s" % label,
                        "实验「%s」的回归 run #%s 与基线 #%s 相比：%s。"
                        "下次回归：%s。" % (
                            exp.get("title"), last_reg.get("id"),
                            result.get("baseline_run_id"),
                            result.get("summary") or label,
                            time.strftime("%m-%d %H:%M", time.localtime(next_at))))
                    continue

                # 3) 到点：起一条新的回归 run
                if not int(watch.get("next_run_at") or 0) or \
                        float(watch.get("next_run_at") or 0) > ts:
                    continue
                handled += 1
                if not baseline:
                    db.set_regression_watch_state(
                        watch["id"], last_status="error",
                        next_run_at=regression_mod.next_run_at(watch.get("cadence"), ts),
                        next_reason="基线 run 已不存在，请重新选择")
                    _regression_notify(exp, watch, "回归看护暂停",
                                       "实验「%s」的基线 run 已不存在，"
                                       "请重新选择基线后再开启。" % exp.get("title"))
                    continue
                host_id = _watch_host(exp, baseline)
                if not host_id:
                    db.set_regression_watch_state(
                        watch["id"], next_reason="没有可用的运行主机",
                        next_run_at=ts + 3600)
                    _regression_notify(exp, watch, "回归看护顺延",
                                       "实验「%s」没有可用的运行主机，本次回归已顺延 1 小时；"
                                       "先在主机页恢复连接。" % exp.get("title"))
                    continue
                ds_ids = []
                try:
                    ds_ids = [int(x.get("id")) for x in
                              json.loads(baseline.get("dataset_json") or "[]")
                              if isinstance(x, dict) and x.get("id")]
                except Exception:
                    ds_ids = []
                try:
                    run_id = _launch_run(eid, host_id, ds_ids, tag="回归")
                except db.BudgetExceeded as exc:
                    msg = crypto.redact(str(exc))
                    db.set_regression_watch_state(
                        watch["id"], next_reason="预算不足：%s" % msg,
                        last_status="blocked_budget", next_run_at=ts + 86400)
                    _regression_notify(
                        exp, watch, "回归看护暂停：预算不足",
                        "实验「%s」的回归 run 因预算不足未创建：%s。"
                        "恢复条件：调高项目月度预算或等下月额度重置；"
                        "本次已顺延 24 小时。" % (exp.get("title"), msg))
                    continue
                except Exception as exc:
                    msg = crypto.redact(str(exc))
                    db.set_regression_watch_state(
                        watch["id"], next_reason="启动失败：%s" % msg,
                        last_status="error", next_run_at=ts + 3600)
                    _regression_notify(exp, watch, "回归看护：启动失败",
                                       "实验「%s」的回归 run 没能启动：%s；"
                                       "已顺延 1 小时重试。" % (exp.get("title"), msg))
                    continue
                db.set_regression_watch_state(
                    watch["id"], last_run_at=ts, next_reason="",
                    last_status="running", next_run_at=ts + 600,
                    last_result={"status": "running", "new_run_id": run_id,
                                 "baseline_run_id": baseline["id"]})
        except Exception as e:
            log.warning("[regression] 看护 %s 处理失败：%s", watch.get("id"),
                        crypto.redact(str(e)))
    if handled:
        log.info("[regression] 本轮处理了 %d 条看护", handled)
    return handled


def _regression_patrol_loop():
    try:
        interval = max(15, int(os.environ.get("REKIT_REGRESSION_PATROL_SEC", "60")))
    except (TypeError, ValueError):
        interval = 60
    time.sleep(min(interval, 20))
    while True:
        try:
            _regression_patrol_once()
        except Exception:
            log.exception("[regression] 巡检异常")
        time.sleep(interval)


def _iteration_patrol_loop():
    """G4：推进开启了「自动执行」的迭代计划（只对 auto 计划动）。

    人工确认的计划不在这里自动起跑；页面读取时也会懒推进一次。
    """
    try:
        interval = max(15, int(os.environ.get("REKIT_ITERATION_PATROL_SEC", "30")))
    except (TypeError, ValueError):
        interval = 30
    time.sleep(min(interval, 15))
    while True:
        try:
            from web import iterations as iterations_mod
            for plan in db.active_iteration_plans():
                if not int(plan.get("auto") or 0):
                    continue
                try:
                    with config.as_user(int(plan.get("user_id") or 0) or None):
                        iterations_mod.advance_plan(int(plan["id"]))
                except Exception as e:
                    log.warning("[iteration] 计划 %s 推进失败：%s", plan.get("id"),
                                crypto.redact(str(e)))
        except Exception:
            log.exception("[iteration] 巡检异常")
        time.sleep(interval)


def _litwatch_loop():
    """J1：文献雷达巡检（只在存在 enabled watch 时工作；串行、失败退避）。"""
    try:
        interval = max(30, int(os.environ.get("REKIT_LITWATCH_PATROL_SEC", "300")))
    except (TypeError, ValueError):
        interval = 300
    time.sleep(min(interval, 20))
    while True:
        try:
            from core.analysis import litwatch
            litwatch.patrol_once()
        except Exception:
            log.exception("[litwatch] 巡检异常")
        time.sleep(interval)
