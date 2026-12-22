"""实验监控循环：盯进程、盯日志、盯 GPU，结束就自动总结。

线程模型（T29）：按**主机**分片。同一台主机上的所有 run 由同一个 worker 线程
轮流巡检，线程数 = 活跃主机数，不随 run 数线性增长。
（原来是每个 run 一条线程：50 组批量实验 = 50 条线程 + 50 条 SSH 会话。）
"""
import collections
import json
import logging
import posixpath
import threading
import time
import traceback

import config
from core import bus, db, ssh_runner

log = logging.getLogger(__name__)

MAX_RUNTIME_SEC = 24 * 3600        # 最长盯 24 小时
# H3：试跑最长 10 分钟，到点按停止逻辑收尾，不占着执行机
SMOKE_TIMEOUT_SEC = 600
DEAD_CONFIRM_TICKS = 3             # 连续 3 次确认进程死了才算失败
CONN_FAIL_TICKS = 5                # 连续 5 次连不上判定失联
CFG_TTL_SEC = 300                  # monitor 配置缓存时长（load_config 每次都读盘）
MAX_LIMIT_STOP_ATTEMPTS = 3        # J6：停止失败最多重试次数（事件里可见，不静默）

_runs = {}             # run_id -> 巡检参数（在盯就意味着"活着"）
_states = {}           # run_id -> 每 run 的循环状态（offset / dead_ticks / ...）
_leases = {}           # run_id -> (owner, fencing)  A1：本进程持有的执行权
_host_workers = {}     # host_id -> worker 线程
_lock = threading.Lock()

GPU_FLUSH_SEC = 30     # GPU 采样先进缓冲，最多攒 30 秒写一次库
GPU_FLUSH_ROWS = 240   # 或攒够 240 行就写
_gpu_buf = []          # 待落库的采样行
_gpu_buf_lock = threading.Lock()
_gpu_buf_at = [0.0]    # 上次落库时间


def is_watching(run_id):
    with _lock:
        return run_id in _runs


def watching_count():
    """当前在盯的 run 数（/healthz 与测试用）。"""
    with _lock:
        return len(_runs)


def set_lease(run_id, owner, fencing):
    """A1：登记本进程对该 run 的执行权，巡检时用它判断是否还被允许写状态。"""
    with _lock:
        _leases[int(run_id)] = (str(owner), int(fencing))


def revoke_lease(run_id, owner, fencing):
    """租约被接管：让巡检尽快停手（不标记失败，任务的新主人会接手）。"""
    with _lock:
        if _leases.get(int(run_id)) == (str(owner), int(fencing)):
            _leases.pop(int(run_id), None)
            spec = _runs.get(int(run_id))
            if spec:
                spec["lease_lost"] = True


def lease_of(run_id):
    """本进程持有的 (owner, fencing)；没有则 None。"""
    with _lock:
        return _leases.get(int(run_id))


def probe(host, remote_dir, timeout=15):
    """单 run 探活：远端是不是还活着、退出码是什么。

    bootstrap / 租约巡检 / 接管都只需要这一个判定，所以从巡检循环里抽出来，
    不再各写一份「连上去看两个文件」。
    """
    from core.execution import backend
    client = backend.connect(host, timeout=timeout)
    try:
        sftp = client.open_sftp()
        try:
            exited, code = _read_exit(sftp, remote_dir)
            alive = _is_alive(sftp, remote_dir)
        finally:
            try:
                sftp.close()
            except Exception:
                pass
        return {"exited": exited, "exit_code": code, "alive": alive}
    finally:
        try:
            client.close()
        except Exception:
            pass


def watch(run_id, exp_id, host_id, remote_dir, interval=None, uid=None, purpose="full"):
    if purpose not in ("full", "smoke"):
        purpose = "full"
    if interval is None:
        interval = config.load_config()["monitor"]["interval_sec"]
    # 监控在独立线程里跑，ContextVar 不会跨线程继承，显式带上 uid
    if uid is None:
        uid = config.current_uid()
    host_id = int(host_id or 0)
    with _lock:
        if run_id in _runs:                 # 已在盯，幂等返回
            return _host_workers.get(host_id)
        _runs[run_id] = {
            "run_id": run_id, "exp_id": exp_id, "host_id": host_id,
            "remote_dir": remote_dir,
            "interval": max(1, int(interval or 10)),
            "uid": uid,
            "purpose": purpose,
            "lease": _leases.get(run_id),
        }
        _states[run_id] = {
            "t0": time.time(), "offset": 0, "dead_ticks": 0, "fail_ticks": 0,
            "recent": collections.deque(maxlen=300), "tick": 0,
            "cfg": None, "cfg_at": 0.0, "host": None,
        }
    return _spawn_host_worker(host_id)


def _spawn_host_worker(host_id):
    """确保该主机有一个 worker 在跑；已有活线程则复用。"""
    with _lock:
        cur = _host_workers.get(host_id)
        if cur is not None and cur.is_alive():
            return cur
        th = threading.Thread(target=_host_loop, args=(host_id,),
                              daemon=True, name="monitor-host-%s" % host_id)
        _host_workers[host_id] = th
    th.start()
    return th


def _host_loop(host_id):
    """一台主机一个 worker：把该主机上的 run 轮流各巡检一次，跑完一轮睡 interval。"""
    try:
        while True:
            with _lock:
                batch = [(dict(_runs[rid]), _states[rid]) for rid in list(_runs)
                         if _runs[rid]["host_id"] == host_id]
            if not batch:
                return
            for spec, st in batch:
                try:
                    with config.as_user(spec["uid"]):
                        alive = _tick(spec, st)
                except Exception:
                    # 单个 run 的意外异常不能拖垮同一主机上其他 run 的巡检
                    traceback.print_exc()
                    alive = True
                if not alive:
                    _forget(spec["run_id"])
            time.sleep(min(s["interval"] for s, _ in batch))
    finally:
        respawn = False
        with _lock:
            if _host_workers.get(host_id) is threading.current_thread():
                _host_workers.pop(host_id, None)
                respawn = any(s["host_id"] == host_id for s in _runs.values())
        if respawn:
            # watch() 恰好卡在线程退出的瞬间登记了新 run：补一个 worker，避免漏盯
            _spawn_host_worker(host_id)


def _forget(run_id):
    with _lock:
        _runs.pop(run_id, None)
        _states.pop(run_id, None)


def _buffer_gpu(spec, gpus):
    """把一次 GPU 采样塞进缓冲区，攒够时间或条数再整批写库。"""
    ts = time.time()
    rows = []
    for g in gpus:
        try:
            idx = int(g.get("index"))
        except (TypeError, ValueError):
            idx = -1
        rows.append({
            "run_id": spec["run_id"], "experiment_id": spec["exp_id"],
            "host_id": spec["host_id"], "gpu_index": idx,
            "name": g.get("name") or "", "util": g.get("util"),
            "mem_used_mb": g.get("mem_used"), "mem_total_mb": g.get("mem_total"),
            "power_w": g.get("power_w"), "power_limit_w": g.get("power_limit_w"),
            "ts": ts,
        })
    with _gpu_buf_lock:
        _gpu_buf.extend(rows)
        due = (len(_gpu_buf) >= GPU_FLUSH_ROWS
               or ts - (_gpu_buf_at[0] or ts) >= GPU_FLUSH_SEC)
    if due:
        flush_gpu_samples()


def flush_gpu_samples():
    """把缓冲区批量写库；失败只丢这一批，绝不打断监控循环。"""
    with _gpu_buf_lock:
        batch = list(_gpu_buf)
        del _gpu_buf[:]
        _gpu_buf_at[0] = time.time()
    if not batch:
        return 0
    try:
        return db.add_gpu_samples(batch)
    except Exception:
        traceback.print_exc()
        return 0


def _monitor_cfg(st):
    """monitor 配置带 TTL 缓存：原实现每 run 取一次，现在每 tick 会取，必须缓存。"""
    now = time.time()
    if st["cfg"] is None or now - st["cfg_at"] > CFG_TTL_SEC:
        st["cfg"] = config.load_config()["monitor"]
        st["cfg_at"] = now
    return st["cfg"]


def _tick(spec, st):
    """巡检一个 run 一次。返回 False 表示该 run 已结束，不必再盯。"""
    run_id, exp_id = spec["run_id"], spec["exp_id"]
    host_id, remote_dir, interval = spec["host_id"], spec["remote_dir"], spec["interval"]
    st["tick"] += 1
    tick = st["tick"]

    # A1：执行权丢给别人就立刻停手——旧进程继续写状态会把新进程的记录搅乱
    lease = spec.get("lease")
    if spec.get("lease_lost") or (lease and not db.lease_valid(run_id, lease[0], lease[1])):
        bus.note(exp_id, "该 run 的执行权已由其它执行器接管，本进程停止监控",
                 "warn", run_id)
        return False

    # 心跳：让重启后的 bootstrap 能区分"真在跑"和"监控已死但状态还是 running"
    try:
        db.touch_run(run_id)
    except Exception:
        pass
    smoke = spec.get("purpose") == "smoke"
    limit = SMOKE_TIMEOUT_SEC if smoke else MAX_RUNTIME_SEC
    if time.time() - st["t0"] > limit:
        if smoke:
            try:
                _stop_smoke_process(spec, st["host"])
                _drain(st["host"] or db.get_host(host_id, include_secrets=True) or {},
                       remote_dir, st["offset"], exp_id, run_id,
                       st["recent"].append, st["recent"])
            except Exception:
                pass
            _finish(run_id, exp_id, "failed",
                    "试跑超过 %d 分钟，已按停止逻辑收尾" % (SMOKE_TIMEOUT_SEC // 60),
                    lease=lease, timed_out=True)
        else:
            _finish(run_id, exp_id, "failed", "超过最长监控时长，已停止监控（远程进程可能仍在跑）",
                    lease=lease)
        return False

    host = st["host"]
    if host is None:                      # 主机信息只取一次（与原实现一致）
        host = db.get_host(host_id, include_secrets=True) or {}
        st["host"] = host

    client = None
    try:
        from core.execution import backend
        client = backend.connect(host, timeout=15)
        st["fail_ticks"] = 0
        sftp = client.open_sftp()

        # 1) 增量日志
        st["offset"] = ssh_runner._stream_log(
            sftp, remote_dir, "run.log", st["offset"], exp_id, run_id, st["recent"].append)
        if st["recent"]:
            ssh_runner.flush_tail(run_id, list(st["recent"]))

        # 2) 退出码 / 进程存活。Slurm 后端看队列状态，不看登录节点的进程。
        slurm_mode = str(host.get("scheduler") or "").lower() == "slurm"
        if slurm_mode:
            from core.execution import slurm as slurm_mod
            run_row = db.get_run(run_id) or {}
            job = slurm_mod.status(client, slurm_mod.job_id_of(run_row))
            exited = bool(job.get("finished"))
            code = str(job.get("exit_code") or "")
            alive = bool(job.get("alive"))
        else:
            exited, code = _read_exit(sftp, remote_dir)
            alive = _is_alive(sftp, remote_dir)

        # 3) GPU 快照（约每 10 秒一次）。集群作业在计算节点，登录节点采不到，
        #    按文档降级为「该后端不支持」，等 sacct 的成本靠现有统计兜底。
        if host.get("gpu") and not slurm_mode and tick % max(1, int(10 / max(interval, 1))) == 0:
            try:
                # J5：追加 power.draw,power.limit；旧驱动不认这些字段时回退原查询，不报错
                _, out, _ = ssh_runner.run(
                    client, "nvidia-smi --query-gpu=index,name,utilization.gpu,memory.used,"
                            "memory.total,power.draw,power.limit "
                            "--format=csv,noheader,nounits 2>/dev/null || true", timeout=15)
                gpus = ssh_runner.parse_gpu(out)
                if not gpus:
                    _, out, _ = ssh_runner.run(
                        client, "nvidia-smi --query-gpu=index,name,utilization.gpu,memory.used,"
                                "memory.total --format=csv,noheader,nounits 2>/dev/null || true",
                        timeout=15)
                    gpus = ssh_runner.parse_gpu(out)
                if gpus:
                    bus.gpu(exp_id, gpus, run_id)
                    _buffer_gpu(spec, gpus)
            except Exception:
                pass

        sftp.close()
        # client 由缓存池管理，不在这里关闭；异常分支才 drop
        client = None

        # H4：ETA 每 60 秒刷新一次（不是每 tick），失败静默、不影响 run
        if not smoke and tick % max(1, int(round(60.0 / max(1, int(interval))))) == 0:
            try:
                from core.analysis import eta as eta_mod
                eta_mod.refresh(run_id)
            except Exception:
                pass

        if exited:
            # 把最后一点日志读完
            _drain(host, remote_dir, st["offset"], exp_id, run_id, st["recent"].append, st["recent"])
            if not smoke:
                _collect_artifacts(host, remote_dir, run_id, exp_id)
            status = "finished" if code == "0" else "failed"
            _finish(run_id, exp_id, status, f"进程退出，exit_code={code}", exit_code=code,
                    lease=lease)
            return False

        if not alive:
            st["dead_ticks"] += 1
            if st["dead_ticks"] >= DEAD_CONFIRM_TICKS:
                _drain(host, remote_dir, st["offset"], exp_id, run_id, st["recent"].append, st["recent"])
                if not smoke:
                    _collect_artifacts(host, remote_dir, run_id, exp_id)
                _finish(run_id, exp_id, "failed",
                        "进程已消失且没有写入退出码（可能被 OOM 杀掉或异常中断）", lease=lease)
                return False
        else:
            st["dead_ticks"] = 0

        # 卡住提醒（日志长时间不增长）
        if tick % 40 == 0:
            _check_stall(run_id, exp_id, st["offset"], _monitor_cfg(st))

        # F4/J6：指标护栏与运行上限（每 5 个 tick 检查一次，触发则停 run 并收尾）
        if tick % 5 == 0:
            stop_message = _check_guards(run_id, exp_id, host, remote_dir)
            if stop_message:
                _finish(run_id, exp_id, "stopped", stop_message, lease=lease)
                return False

    except Exception as e:
        traceback.print_exc()
        st["fail_ticks"] += 1
        if client:
            try:
                ssh_runner.drop_cached_client(host)
            except Exception:
                pass
        if st["fail_ticks"] == 3:
            bus.note(exp_id, f"监控连接异常：{e}，正在重试…", "warn", run_id)
        if st["fail_ticks"] >= CONN_FAIL_TICKS:
            _finish(run_id, exp_id, "lost",
                    f"连续 {st['fail_ticks']} 次无法连接服务器，监控中止：{e}", lease=lease)
            return False
    return True


def _stop_smoke_process(spec, host=None):
    """试跑超时：按现有停止方式杀远端进程（Slurm 走 cancel）。"""
    host = host or db.get_host(spec.get("host_id"), include_secrets=True) or {}
    remote_dir = spec.get("remote_dir") or ""
    try:
        from core.execution import backend
        client = backend.connect(host, timeout=15)
        try:
            if str(host.get("scheduler") or "").lower() == "slurm":
                from core.execution import slurm as slurm_mod
                run_row = db.get_run(spec["run_id"]) or {}
                slurm_mod.cancel(client, slurm_mod.job_id_of(run_row))
            else:
                ssh_runner.run(client, f"cd {remote_dir} && [ -f .run.pid ] && "
                                       f"kill $(cat .run.pid) || true")
        finally:
            try:
                client.close()
            except Exception:
                pass
    except Exception:
        pass


def _finish_smoke(run_id, exp_id, status, message, exit_code=None, timed_out=False):
    """把试跑结论写进 runs.smoke_json：成功标记、失败项、最后 50 行日志。

    只写元数据，不动 metrics（试跑的 @@METRIC 在解析阶段就被丢掉了）。
    """
    try:
        from core.execution import smoke as smoke_mod
        lines = ssh_runner.read_tail(run_id, n=200)
        started = float((db.get_run(run_id) or {}).get("started_at") or 0)
        duration = int(time.time() - started) if started else 0
        if status != "finished":
            result = smoke_mod.result_from_log(lines, exit_code=exit_code or "1",
                                               duration=duration, timed_out=timed_out)
            result["ok"] = False
            if not result.get("reason"):
                result["reason"] = message
        else:
            result = smoke_mod.result_from_log(lines, exit_code=exit_code or "0",
                                               duration=duration)
        result["checked_at"] = db.now()
        if status == "finished" and not result["ok"]:
            result["ok"] = False
            result["reason"] = result.get("reason") or "没有看到 %s" % smoke_mod.OK_MARK
        db.update_run(run_id, smoke_json=json.dumps(result, ensure_ascii=False))
        db.add_event(exp_id, run_id,
                     "试跑结论：%s" % ("通过" if result["ok"] else
                                      (result.get("reason") or "失败")),
                     kind="stage", level="info" if result["ok"] else "warn")
    except Exception:
        traceback.print_exc()


def _read_exit(sftp, remote_dir):
    try:
        with sftp.open(posixpath.join(remote_dir, ".run.exit"), "r") as f:
            v = f.read().decode("utf-8", "replace").strip()
        return True, v or "0"
    except IOError:
        return False, ""


def _is_alive(sftp, remote_dir):
    try:
        with sftp.open(posixpath.join(remote_dir, ".run.pid"), "r") as f:
            pid = f.read().decode("utf-8", "replace").strip()
        return bool(pid)
    except IOError:
        return False


_offset_cache = {}
_warn_cache = {}


def _stall_seconds(cfg):
    """卡住提醒的等待秒数：基准值按技能参数 metric_watch.patience 等比缩放。

    RSI 自进化批准「减少过早告警」后，技能配置里的 patience 变化会立刻作用到这里。
    """
    base = float(cfg.get("stall_warn_sec") or 120)
    try:
        from core import kaka_advanced as ka
        for s in ka.installed_skills(uid=None):
            if s.get("key") == "metric_watch":
                p = float((s.get("config") or {}).get("patience") or 6)
                return base * max(1.0, min(60.0, p)) / 6.0
    except Exception:
        pass
    return base


def _check_stall(run_id, exp_id, offset, cfg):
    key = run_id
    prev = _offset_cache.get(key)
    limit = _stall_seconds(cfg)
    if prev is not None and offset <= prev[0] and time.time() - prev[1] > limit:
        idle = int(time.time() - prev[1])
        bus.note(exp_id, f"日志已 {idle} 秒没有增长，实验可能卡住了", "warn", run_id)
        # 56 RSI：把真实告警记成 warning 行为，供「减少过早告警」提案统计
        if time.time() - (_warn_cache.get(key) or 0) > 60:
            _warn_cache[key] = time.time()
            try:
                from core import kaka_advanced as ka
                ka.record_experience("warning", context=f"run #{run_id} 日志 {idle} 秒无增长",
                                     outcome=f"exp={exp_id}", uid=None)
            except Exception:
                pass
        _offset_cache[key] = (offset, time.time())
    elif prev is None or offset > prev[0]:
        _offset_cache[key] = (offset, time.time())


def _stop_run_process(host, remote_dir, run_id):
    """J6：走现有停止通道杀进程（Slurm cancel / 本机 & SSH kill），返回 (ok, detail)。"""
    try:
        from core.execution import backend
        client = backend.connect(host, timeout=15)
        if str((host or {}).get("scheduler") or "").lower() == "slurm":
            from core.execution import slurm as slurm_mod
            run_row = db.get_run(run_id) or {}
            ok, detail = slurm_mod.cancel(client, slurm_mod.job_id_of(run_row))
            return bool(ok), str(detail or "")
        cmd = "cd %s && [ -f .run.pid ] && kill $(cat .run.pid) || true"
        if remote_dir:
            import shlex
            cmd = cmd % shlex.quote(remote_dir)
        else:
            cmd = "[ -f .run.pid ] && kill $(cat .run.pid) || true"
        rc, out, err = ssh_runner.run(client, cmd, timeout=20)
        if rc != 0:
            return False, (out or err or "停止命令返回非零退出码")[:200]
        return True, ""
    except Exception as exc:
        return False, str(exc)[:200]


def _limit_event_count(run_id, pattern):
    try:
        row = db.q1("SELECT COUNT(*) AS n FROM events WHERE run_id=? AND message LIKE ?",
                    (int(run_id), pattern + "%"))
        return int((row or {}).get("n") or 0)
    except Exception:
        return 0


def _check_limits(run_id, exp_id, host, remote_dir):
    """J6：运行上限（时长 / 成本 / 最晚跑完）。返回停止消息或 None。

    触发后走现有停止路径；成功时写审计 / 通知 / 卡卡播报（事件由 _finish 写），
    失败时写事件并按有上限次数重试，绝不误报「已停止」。
    """
    try:
        cfg = db.list_guard_config(exp_id)
        limits = cfg.get("limits") or {}
        from core.analysis import guard as guard_mod
        if not guard_mod.limits_enabled(limits):
            return None
        run = db.get_run(run_id) or {}
        if not run:
            return None
        price = float((host or {}).get("gpu_price_per_hour") or 0)
        cost = None
        lim = guard_mod.normalize_limits(limits)
        if lim.get("max_cost") and price > 0:
            started = float(run.get("started_at") or 0)
            if started > 0:
                hours = max(0.0, time.time() - started) / 3600.0
                try:
                    cards = db._run_cards(run_id)
                except Exception:
                    cards = 1
                cost = hours * cards * price
        fired = set()
        for kind, prefix in guard_mod.LIMIT_EVENT_PREFIX.items():
            if _limit_event_count(run_id, prefix):
                fired.add(kind)
        res = guard_mod.check_limits(limits, run, now_ts=time.time(), cost=cost,
                                     price=price, fired=fired)
        if not res.get("triggered"):
            return None
        kind = res.get("kind") or ""
        label = guard_mod.LIMIT_LABELS.get(kind, kind)
        # 停止失败重试有上限：从事件里读历史失败次数（进程重启后仍生效）
        fail_prefix = "运行上限停止失败：%s" % label
        fails = _limit_event_count(run_id, fail_prefix)
        if fails >= MAX_LIMIT_STOP_ATTEMPTS:
            sticky = "运行上限停止重试已达上限"
            if not _limit_event_count(run_id, sticky):
                db.add_event(exp_id, run_id,
                             "%s：%s（已尝试 %d 次，不再自动重试）" % (sticky, label, fails),
                             kind="stage", level="error")
            return None
        ok, detail = _stop_run_process(host, remote_dir, run_id)
        if not ok:
            db.add_event(exp_id, run_id,
                         "%s（第 %d/%d 次）：%s" % (
                             fail_prefix, fails + 1, MAX_LIMIT_STOP_ATTEMPTS,
                             crypto_redact(detail or "停止命令失败")),
                         kind="stage", level="error")
            bus.note(exp_id, "运行上限停止失败：%s（将重试）" % (detail or label),
                     "error", run_id)
            return None
        message = res.get("message") or ("达到运行上限：%s，已自动停止" % label)
        reason = res.get("reason") or label
        db.add_audit(exp_id, "guard", "运行上限触发",
                     {"kind": kind, "label": label, "reason": reason,
                      "limits": lim, "cost": cost, "price": price},
                     decision=message, run_id=run_id)
        try:
            from core.integration import subscriptions
            exp = db.get_experiment(exp_id) or {}
            subscriptions.push_run_event(
                exp.get("user_id"), "guard", exp_id, run_id,
                f"运行上限触发：{exp.get('title') or ('实验 %s' % exp_id)}",
                reason, url_path=f"/exp/{exp_id}")
        except Exception:
            pass
        try:
            from core import kaka
            kaka._broadcast_for_exp(exp_id, "run_guard", reason[:180])
        except Exception:
            pass
        return message
    except Exception:
        traceback.print_exc()
        return None


def crypto_redact(text):
    try:
        from core import crypto
        return crypto.redact(str(text or ""))
    except Exception:
        return str(text or "")


def _check_guards(run_id, exp_id, host, remote_dir):
    """检查指标护栏与运行上限。触发并成功停止返回消息（交给 _finish 收尾），否则 None。"""
    # ---- 指标护栏（现有能力，规则只看指标曲线） ----
    try:
        cfg = db.list_guard_config(exp_id)
        rules = cfg.get("rules") or []
        if rules:
            from core.analysis import guard as guard_mod
            # E4：规则漏写 direction 时从指标字典取；未登记保持原默认
            try:
                from core.analysis import metric_defs
                exp = db.get_experiment(exp_id) or {}
                pid = exp.get("project_id") or 0
                for rule in rules:
                    if not isinstance(rule, dict) or not rule.get("metric"):
                        continue
                    if rule.get("type") == "no_improve" and not rule.get("direction"):
                        d = metric_defs.direction(pid, rule["metric"],
                                                  experiment_id=int(exp_id), default="")
                        if d == "higher":
                            rule["direction"] = "max"
                        elif d == "lower":
                            rule["direction"] = "min"
            except Exception:
                pass
            names = sorted({r.get("metric") for r in rules
                            if isinstance(r, dict) and r.get("metric")})
            for name in names:
                rows = db.q("SELECT step, value FROM metrics WHERE run_id=? AND name=? ORDER BY id",
                            (int(run_id), name))
                if not rows:
                    continue
                subset = [r for r in rules if isinstance(r, dict) and r.get("metric") == name]
                res = guard_mod.check_rules(subset, [(r["step"], r["value"]) for r in rows])
                if not res.get("triggered"):
                    continue
                reason = res.get("reason") or "指标触发护栏"
                ok, detail = _stop_run_process(host, remote_dir, run_id)
                if not ok:
                    db.add_event(exp_id, run_id, "指标护栏触发，但停止失败：%s" % detail[:200],
                                 kind="stage", level="error")
                db.add_event(exp_id, run_id, f"护栏触发：{reason}，已自动停止",
                             kind="stage", level="warn")
                bus.note(exp_id, f"护栏触发，已停止运行：{reason}", "warn", run_id)
                exp = db.get_experiment(exp_id) or {}
                try:
                    from core.integration import subscriptions
                    subscriptions.push_run_event(
                        exp.get("user_id"), "guard", exp_id, run_id,
                        f"护栏触发：{exp.get('title') or ('实验 %s' % exp_id)}",
                        reason, url_path=f"/exp/{exp_id}")
                except Exception:
                    pass
                return "指标护栏触发，已自动停止"
    except Exception:
        traceback.print_exc()
    # ---- J6：运行上限（默认关闭；与指标护栏区分文案） ----
    return _check_limits(run_id, exp_id, host, remote_dir)


def _maybe_auto_heal(run_id, exp_id):
    """F9：失败后按诊断自动处置（reallocate 换更大显存的卡 / retry 原地重试）。

    同一实验 10 分钟内只自动处置一次，避免失败循环；无法处置时只记建议。
    """
    exp = db.get_experiment(exp_id)
    run = db.q1("SELECT * FROM runs WHERE id=?", (int(run_id),))
    if not exp or not run:
        return None
    if not db.list_guard_config(exp_id).get("auto_heal"):
        return None
    if db.q1("SELECT id FROM events WHERE experiment_id=? AND kind='heal' AND ts>? "
             "ORDER BY id DESC LIMIT 1", (int(exp_id), time.time() - 600)):
        return None
    try:
        diagnosis = json.loads(run["diagnosis_json"] or "{}")
    except Exception:
        diagnosis = {}
    if not diagnosis:
        return None

    from core.analysis import guard as guard_mod
    plan = guard_mod.plan_heal(diagnosis)
    if plan["action"] == "repair":
        return _start_auto_repair(exp_id, run_id, exp, plan.get("note") or "按报错修复代码")
    if plan["action"] == "notify":
        db.add_event(exp_id, run_id, f"自动处置建议：{plan['note']}",
                     kind="stage", level="warn")
        return None

    try:
        code = json.loads(exp.get("code_json") or "{}")
    except Exception:
        code = {}
    if not code.get("files"):
        db.add_event(exp_id, run_id,
                     f"自动处置建议：{plan['note']}（缺少代码快照，未自动重跑）",
                     kind="stage", level="warn")
        return None

    host_id = int(run["host_id"] or 0)
    note = plan["note"]
    if plan["action"] == "reallocate":
        pid = int(exp.get("project_id") or 0)
        resources = db.list_project_gpu_resources(pid) if pid else []
        cur_mem = max([int(r.get("memory_mb") or 0) for r in resources
                       if int(r.get("host_id") or 0) == host_id] or [0])
        cands = [r for r in resources
                 if int(r.get("host_id") or 0) != host_id
                 and int(r.get("memory_mb") or 0) > cur_mem]
        if cands:
            pick = max(cands, key=lambda r: int(r.get("memory_mb") or 0))
            host_id = int(pick["host_id"])
            note = "%s（换到 %s，显存 %s MB）" % (
                plan["note"], pick.get("host_name") or ("主机 %s" % host_id),
                pick.get("memory_mb") or "?")
        else:
            note = "%s；项目里没有更大显存的卡，改为原地重试" % plan["note"]

    try:
        seed = int(json.loads(run["env_json"] or "{}").get("seed") or 42)
    except Exception:
        seed = 42
    nrid = db.create_run(exp_id, host_id, run["remote_dir"] or "",
                         run["local_dir"] or "", uid=exp.get("user_id"))
    db.update_run(nrid, uid=exp.get("user_id"),
                  git_sha=run["git_sha"] or "",
                  dataset_json=run["dataset_json"] or "",
                  env_json=run["env_json"] or "")
    db.add_event(exp_id, run_id, f"自动处置：{note} → 已排新 run #{nrid}",
                 kind="heal", level="warn")
    bus.note(exp_id, f"自动处置：{note}，新 run #{nrid} 正在启动", "warn", run_id)
    try:
        from core import kaka
        kaka._broadcast_for_exp(exp_id, "run_healed",
                                f"{note}，已排 run #{nrid}", uid=exp.get("user_id"))
    except Exception:
        pass

    def _launch():
        try:
            with config.as_user(exp.get("user_id")):
                ssh_runner.deploy_and_launch(nrid, host_id, exp_id, code, seed=seed)
        except Exception:
            import traceback
            traceback.print_exc()
            db.update_run(nrid, uid=exp.get("user_id"), status="failed")
            db.add_event(exp_id, nrid, "自动重排失败，请手动重试",
                         kind="stage", level="error")

    threading.Thread(target=_launch, daemon=True, name="heal-%s" % nrid).start()
    return nrid


def _start_auto_repair(exp_id, run_id, exp, note):
    """F9：代码类报错交给 AI 修代码后重跑。

    修复本身要调 LLM、可能几十秒，不能堵住主机巡检线程；这里另起线程。
    10 分钟冷却由 `_maybe_auto_heal` 统一控制，避免失败循环。
    """
    db.add_event(exp_id, run_id, "自动处置：%s → AI 修复后重跑" % note,
                 kind="heal", level="warn")
    bus.note(exp_id, "检测到代码类报错，AI 正在按报错修复并准备重跑", "warn", run_id)

    def work():
        try:
            from web.jobs import _job_repair
            with config.as_user(exp.get("user_id")):
                _job_repair(exp_id, run_id=run_id, rerun=True, auto=True)
        except Exception as e:
            traceback.print_exc()
            try:
                db.add_event(exp_id, run_id, "AI 自动修复失败：%s" % str(e)[:300],
                             kind="error", level="error")
            except Exception:
                pass

    threading.Thread(target=work, daemon=True, name="auto-repair-%s" % run_id).start()
    return "repair"


def _drain(host, remote_dir, offset, exp_id, run_id, sink, recent):
    try:
        from core.execution import backend
        client = backend.connect(host, timeout=15)
        sftp = client.open_sftp()
        for _ in range(3):
            offset = ssh_runner._stream_log(sftp, remote_dir, "run.log", offset, exp_id, run_id, sink)
        sftp.close()
    except Exception:
        ssh_runner.drop_cached_client(host)
    if recent:
        ssh_runner.flush_tail(run_id, list(recent))


def _collect_artifacts(host, remote_dir, run_id, exp_id):
    """run 收尾时扫一遍远端产物目录并登记；扫描失败不影响收尾流程。"""
    try:
        from core.integration import artifacts as artifacts_mod
        from core.execution import backend
        client = backend.connect(host, timeout=15)
        sftp = client.open_sftp()
        try:
            items = artifacts_mod.scan_sftp(sftp, remote_dir)
        finally:
            try:
                sftp.close()
            except Exception:
                pass
        if not items:
            return
        # 监控跑在后台线程，上下文里可能没有登录用户：按实验归属回填，别落到默认 admin
        owner = (db.get_experiment(exp_id) or {}).get("user_id") or config.current_uid()
        artifacts_mod.register(run_id, exp_id, items, uid=owner)
        db.add_event(exp_id, run_id, "已登记产物 %d 个" % len(items), kind="stage")
        # H5：把模型文件登记成检查点元数据（只登记，不复制权重）
        try:
            from core.integration import checkpoints as ckpt_mod
            n = ckpt_mod.sync_run(run_id, exp_id, uid=owner)
            if n:
                db.add_event(exp_id, run_id, "已登记检查点 %d 个" % n, kind="stage")
        except Exception:
            pass
    except Exception:
        pass          # 产物是增强能力，扫不到不能影响 run 收尾


def _finish(run_id, exp_id, status, message, exit_code=None, lease=None,
            timed_out=False):
    flush_gpu_samples()               # run 收尾时把缓冲里的采样先落库
    run_row = db.get_run(run_id) or {}
    smoke = str(run_row.get("purpose") or "full") == "smoke"
    if smoke:
        _finish_smoke(run_id, exp_id, status, message, exit_code, timed_out)
    fields = {"status": status, "finished_at": db.now()}
    if exit_code is not None:
        fields["exit_code"] = str(exit_code)
    lease = lease or lease_of(run_id)
    if lease:
        # A1：结束态写入带 fencing —— 租约已被别的执行器接管时，
        # 这里的迟到写入会被丢弃，避免覆盖新 worker 的结论与总结。
        if not db.finish_run_guarded(run_id, lease[0], lease[1], **fields):
            log.warning("run=%s 租约已易主，放弃写入结束态（%s）", run_id, status)
            return
    else:
        db.update_run(run_id, **fields)
    # H4：记录「预计 vs 实际」，供项目设置里按月校准
    if not smoke:
        try:
            from core.analysis import eta as eta_mod
            eta_mod.finalize(run_id)
        except Exception:
            pass
    if smoke:
        # H3：试跑不触发结论失效、不改实验状态、不进通知 / 播报 / 总结
        try:
            db.release_gpu_reservation_for_run(run_id)
        except Exception:
            pass
        try:
            db.settle_run_budget(run_id)
        except Exception:
            pass
        bus.status(exp_id, status, run_id, {"run_status": status, "purpose": "smoke"})
        db.add_event(exp_id, run_id, message, kind="stage",
                     level="info" if status == "finished" else "warn")
        bus.note(exp_id, "试跑" + ("通过" if status == "finished" else "失败：%s" % message),
                 "info" if status == "finished" else "warn", run_id)
        return
    # A6：这个 run 是某些结论的证据——它重新跑过，原来的复核状态就不再可信
    try:
        db.invalidate_conclusions_for_run(run_id)
    except Exception:
        pass
    # A5：结算实际花费并退回预扣（没有预扣的 run 自动跳过）
    try:
        db.settle_run_budget(run_id)
    except Exception:
        pass
    level = "info" if status == "finished" else "error"
    bus.note(exp_id, message, level, run_id)
    db.add_event(exp_id, run_id, message, kind="stage", level=level)

    exp_status = "done" if status == "finished" else "failed"
    db.update_experiment(exp_id, status=exp_status)
    # T10：把 run 的终态字段一起推给前端，页面可直接就地更新，不必再拉一次全量 run 列表
    bus.status(exp_id, exp_status, run_id, {
        "run_status": status,
        "finished_at": fields["finished_at"],
        "exit_code": fields.get("exit_code"),
    })

    # 卡卡播报：运行完成 / 失败（项目群聊，继承项目角色）
    try:
        from core import kaka
        kaka._broadcast_for_exp(
            exp_id, "run_finished" if status == "finished" else "run_failed",
            f"run #{run_id} {status}", uid=config.current_uid())
    except Exception:
        pass

    # E6：站内通知（顶栏铃铛），和卡卡群播报互补
    try:
        exp = db.get_experiment(exp_id) or {}
        recipients = set()
        pid = int(exp.get("project_id") or 0)
        if pid:
            for m in db.q("SELECT user_id FROM project_members WHERE project_id=?", (pid,)):
                recipients.add(int(m["user_id"]))
        if exp.get("user_id"):
            recipients.add(int(exp["user_id"]))
        db.notify_many(recipients,
                       "run #%d %s" % (run_id, "完成" if status == "finished" else "失败"),
                       kind="run",
                       body="实验《%s》" % (exp.get("title") or ""),
                       link="/exp/%d" % int(exp_id))
    except Exception:
        pass

    # run 结束：释放自动占用的 GPU 排程，空闲时在项目群提醒
    try:
        released = db.release_gpu_reservation_for_run(run_id)
        if released:
            kaka.notify_idle_gpu(released["project_id"], uid=config.current_uid())
    except Exception:
        pass

    # 失败自动诊断（规则签名，立即可用）
    if status != "finished":
        try:
            from core import diagnose
            dg = diagnose.diagnose_run(run_id)
            if dg:
                import json as _json
                db.update_run(run_id, diagnosis_json=_json.dumps(dg, ensure_ascii=False))
                db.add_event(exp_id, run_id,
                             f"失败诊断：{dg['cause']} — {', '.join(dg['fixes'][:2])}",
                             kind="stage", level="error")
                bus.note(exp_id, f"诊断：{dg['cause']}", "error", run_id)
        except Exception:
            pass

    # F9：按诊断自动处置（只有 failed 且实验开了自动开关才动手）
    if status == "failed":
        try:
            _maybe_auto_heal(run_id, exp_id)
        except Exception:
            import traceback
            traceback.print_exc()

    # Webhook 通知（完成 / 失败）
    try:
        from core import notify
        notify_event = "finished" if status == "finished" else "failed"
        notify.send(notify_event, exp_id, message=message,
                    url_path=f"/exp/{exp_id}")
    except Exception:
        pass

    # F10：用户订阅（邮件 + 个人 Webhook，同一 run 只推一次）
    try:
        from core.integration import subscriptions
        exp_row = db.get_experiment(exp_id) or {}
        ev = "finished" if status == "finished" else "failed"
        title = (exp_row.get("title") or ("实验 %s" % exp_id)) + \
                ("完成" if ev == "finished" else "失败")
        subscriptions.push_run_event(exp_row.get("user_id"), ev, exp_id, run_id,
                                     title, message, url_path="/exp/%s" % exp_id)
    except Exception:
        pass

    # 自动总结
    from core import summarizer
    try:
        summary = summarizer.summarize(run_id, exp_id, status=status)
        try:
            from core import kaka
            verdict = (summary or {}).get("verdict") or (summary or {}).get("one_liner") or "结果已生成"
            kaka._broadcast_for_exp(exp_id, "summary_ready", verdict[:180],
                                    uid=config.current_uid())
        except Exception:
            pass
    except Exception as e:
        msg = f"结果总结失败：{e}"
        bus.note(exp_id, msg, "error", run_id)
        db.add_event(exp_id, run_id, msg, kind="error", level="error")
        bus.summary(exp_id, {"error": str(e)}, run_id)
