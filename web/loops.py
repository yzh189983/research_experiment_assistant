"""后台常驻任务：重启恢复、心跳巡检、预算巡检、并发队列、预约自动起跑、统计与保留策略。

这些函数都在独立线程里跑，不进请求上下文，所以统一用 `config.as_user(uid)` 重设用户；
`app.py` 只在进程入口按名字起线程。
"""
import json
import os
import random
import time

import config
from core import bus, crypto, db, gitlineage, kaka, mail, monitor, ssh_runner, workspace
from core.integration import data_drift
from core.storage import backup as data_backup
from web import deps as webdeps
from web.deps import _job_run, _max_active_runs, _trash_keep_days, log


def bootstrap():
    """重启恢复：心跳仍在的 run 重新挂监控，心跳超时的直接判失联。

    旧库没有 heartbeat_at（值为 NULL）时按有心跳处理并立即写一次，
    由后续 monitor 循环接管；只有明确超时的才标记 lost。
    """
    for r in db.active_runs():
        uid = r.get("user_id") or 1
        with config.as_user(uid):
            if r["status"] not in ("running", "setup", "uploading"):
                continue
            # 没有 remote_dir 说明还在部署阶段就重启了，无法恢复监控
            if not r.get("remote_dir"):
                db.update_run(r["id"], status="lost", finished_at=db.now())
                bus.note(r["experiment_id"], "服务在部署阶段重启，无法恢复该任务", "warn", r["id"])
                continue
            try:
                host = db.get_host(r["host_id"], include_secrets=True)
                if not host:
                    db.update_run(r["id"], status="lost", finished_at=db.now())
                    continue
                client = ssh_runner.connect(host)
                sftp = client.open_sftp()
                exited, code = monitor._read_exit(sftp, r["remote_dir"])
                alive = monitor._is_alive(sftp, r["remote_dir"])
                sftp.close()
                client.close()
                if exited:
                    db.update_run(r["id"], status="finished" if code == "0" else "failed",
                                  finished_at=db.now(), exit_code=str(code))
                    db.update_experiment(r["experiment_id"],
                                         status="done" if code == "0" else "failed")
                elif alive:
                    monitor.watch(r["id"], r["experiment_id"], r["host_id"],
                                  r["remote_dir"], uid=uid)
                    db.touch_run(r["id"])
                    log.info("[bootstrap] 恢复监控 run=%s", r["id"])
                else:
                    db.update_run(r["id"], status="lost", finished_at=db.now())
                    db.update_experiment(r["experiment_id"], status="failed")
            except Exception as e:
                log.warning("[bootstrap] run=%s 恢复失败: %s", r["id"], e)
                db.update_run(r["id"], status="lost", finished_at=db.now())


def _reap_stale_runs(loop=True):
    """周期性检查心跳超时的运行任务：线程还活着就跳过，否则重新挂载或判失联。

    单进程内 monitor._runs 是真相，心跳只是跨重启的补充信号。
    """
    interval = 30
    timeout = 120
    while True:
        time.sleep(interval)
        try:
            for r in db.stale_running_runs(heartbeat_timeout=timeout):
                if (r.get("remote_dir") or "").startswith("~/demo_run"):
                    continue    # 演示数据：没有真实远程进程，跳过失联巡检
                if monitor.is_watching(r["id"]):
                    continue    # 监控线程还在，只是心跳写失败，放过
                uid = r.get("user_id") or 1
                with config.as_user(uid):
                    if r.get("remote_dir"):
                        try:
                            host = db.get_host(r["host_id"], include_secrets=True)
                            if host:
                                client = ssh_runner.connect(host, timeout=15)
                                sftp = client.open_sftp()
                                exited, code = monitor._read_exit(sftp, r["remote_dir"])
                                alive = monitor._is_alive(sftp, r["remote_dir"])
                                sftp.close()
                                client.close()
                                if exited:
                                    status = "finished" if code == "0" else "failed"
                                    db.update_run(r["id"], status=status, finished_at=db.now(),
                                                  exit_code=str(code))
                                    db.update_experiment(r["experiment_id"],
                                                         status="done" if status == "finished" else "failed")
                                    continue
                                if alive:
                                    monitor.watch(r["id"], r["experiment_id"], r["host_id"],
                                                  r["remote_dir"], uid=uid)
                                    db.touch_run(r["id"])
                                    log.info("[reaper] 重新挂载监控 run=%s", r["id"])
                                    continue
                        except Exception:
                            pass
                    # 连不上或进程已消失：标记失联
                    db.update_run(r["id"], status="lost", finished_at=db.now())
                    db.update_experiment(r["experiment_id"], status="failed")
                    bus.note(r["experiment_id"], "监控线程失联且无法恢复，任务标记为失联",
                             "error", r["id"])
        except Exception as e:
            log.warning("[reaper] 巡检异常: %s", e)
        if not loop:
            break


def _budget_patrol_once():
    """T20：扫描设了月度预算的项目，超限就今天播报一次（不依赖有人打开页面）。"""
    from core.agent import kaka
    from core import notify
    nc = (config.load_config().get("notify") or {})
    if notify._quiet_now(nc.get("quiet_hours", "")):
        return 0
    sent = 0
    for p in db.projects_with_budget():
        try:
            if db.budget_alert_sent_today(p["id"]):
                continue
            data = db.project_usage(p["id"])
            if not data.get("over_budget"):
                continue
            kaka.broadcast(p["id"], "budget_alert", "本月预算已超限",
                           f"已花费 {float(data.get('cost') or 0):.2f}，"
                           f"预算 {float(data.get('budget') or 0):.2f}"
                           f"（{int(float(data.get('ratio') or 0) * 100)}%），"
                           f"建议暂停非必要批量任务",
                           extra={"project_id": p["id"],
                                  "cost": data.get("cost"),
                                  "budget": data.get("budget")})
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


def _launch_run(eid, host_id, ds_ids=None, tag="自动"):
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
    snapshot = []
    with db.transaction():
        run_id = db.create_run(eid, int(host_id), remote_dir="",
                               local_dir=workspace.exp_dir(eid))
        seed = int(os.environ.get("REKIT_SEED")
                   or random.SystemRandom().randint(1, 2147483647))
        db.update_run(run_id, env_json=json.dumps({"seed": seed}))
        sha = gitlineage.commit_snapshot(eid, code, run_id, message=exp["title"])
        db.update_run(run_id, git_sha=sha)
        if ds_ids:
            snapshot = db.dataset_snapshot(exp.get("project_id") or 0, ds_ids)
            if snapshot:
                db.update_run(run_id, dataset_json=json.dumps(snapshot, ensure_ascii=False))
        db.add_audit(eid, "run", f"{tag}启动",
                     {"run_id": run_id, "sha": sha, "host_id": int(host_id)},
                     decision="开始运行", run_id=run_id)
        db.add_event(eid, run_id, f"{tag}启动运行（快照 {sha[:8]}）", kind="stage")
        db.update_experiment(eid, status="running")
    bus.status(eid, "running", run_id)
    try:
        data_drift.warn_on_start(eid, run_id)      # 数据被换过就提醒，不拦启动
    except Exception as e:
        log.warning("[data_drift] 检查失败：%s", crypto.redact(str(e)))
    webdeps.bg(eid, "run", lambda _eid, _rid=run_id, _hid=int(host_id), _code=code, _seed=seed:
       _job_run(_eid, _rid, _hid, _code, _seed))
    return run_id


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
                entry = db.queue_head()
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
                                             ds_ids, tag="排队")
                        db.set_queue_state(qid, "running", run_id=run_id)
                        kaka.broadcast(int(entry.get("project_id") or 0), "run_started",
                                       f"排队任务已启动（run #{run_id}）",
                                       f"实验「{entry.get('exp_title') or entry['experiment_id']}」",
                                       exp_id=int(entry["experiment_id"]), uid=uid or None)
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
