"""A1：独立执行器。

Web 进程只负责入队与读状态；执行（部署 / 启动 / 监控）交给持有租约的执行器。
默认 `REKIT_ROLE=all` 时行为与原来一致（请求内起后台线程），
`REKIT_ROLE=web` 不执行、`REKIT_ROLE=worker` 只轮询 pending 队列。

租约在 `web.deps._job_run` 里抢，抢不到就放弃——多进程同时拉起同一个
run 时，最终只有一个能进入部署流程。
"""
import json
import logging
import os
import socket
import threading
import time
import uuid

import config
from core import bus, db

log = logging.getLogger(__name__)

TERMINAL = {"finished", "failed", "stopped", "lost", "cancelled", "canceled"}
_OWNER = None
_lock = threading.Lock()


def role():
    """web | worker | all（默认 all，保持单进程部署的既有行为）。"""
    value = (os.environ.get("REKIT_ROLE") or "all").strip().lower()
    return value if value in ("web", "worker", "all") else "all"


def owner_id():
    """执行器身份：主机 + 进程 + 随机尾巴，重启后不会撞上自己的旧租约。"""
    global _OWNER
    with _lock:
        if not _OWNER:
            _OWNER = "%s:%s:%s" % (socket.gethostname(), os.getpid(),
                                   uuid.uuid4().hex[:6])
        return _OWNER


def start_heartbeat(run_id, owner, fencing, ttl=db.LEASE_TTL):
    """后台续约；返回 stop 事件。

    发现租约被别人接管时立刻通知 monitor 停止盯这个 run（旧执行器不再写状态），
    并且自己停掉——继续写只会和新技术上的执行器打架。
    """
    stop = threading.Event()

    def _beat():
        try:
            while not stop.wait(db.LEASE_RENEW_SEC):
                try:
                    # 先看是否已经收尾：结束态就不必再续约，静默释放即可
                    row = db.q1("SELECT status FROM runs WHERE id=?", (int(run_id),))
                    if not row or (row["status"] or "") in TERMINAL:
                        return
                    if not db.renew_lease(run_id, owner, fencing, ttl):
                        log.warning("run=%s 租约已被接管，本进程停止执行", run_id)
                        try:
                            from core.execution import monitor
                            monitor.revoke_lease(run_id, owner, fencing)
                        except Exception:
                            pass
                        return
                except Exception as e:
                    # 单次写库失败不算失主：租约还在，下一轮继续续
                    log.warning("run=%s 续约失败：%s", run_id, e)
        finally:
            # 正常结束（或被接管）都尝试释放；fencing 已变时是空操作
            try:
                db.release_lease(run_id, owner, fencing)
            except Exception:
                pass

    th = threading.Thread(target=_beat, daemon=True, name="lease-hb-%s" % run_id)
    th.start()
    return stop


def _rebuild(run):
    """从库里还原执行所需的上下文（worker 进程里没有请求上下文）。"""
    exp = db.get_experiment(run["experiment_id"])
    if not exp:
        raise RuntimeError("实验不存在")
    code = json.loads(exp.get("code_json") or "{}")
    if not code.get("files"):
        raise RuntimeError("实验还没有代码，先执行「生成代码」")
    try:
        env = json.loads(run.get("env_json") or "{}")
    except Exception:
        env = {}
    try:
        params = json.loads(run.get("params_json") or "{}")
    except Exception:
        params = {}
    return exp, code, env.get("seed", 42), params


def recover_run(run, ttl=db.LEASE_TTL):
    """接管一条活跃 run：抢租约 → 探活 → 已退出就收尾，还活着就重挂监控。

    返回 `"finished" / "failed"`（远端已结束）、`"watching"`（已接管监控）、
    `"lost"`（确认远端进程消失）、`None`（抢不到租约或暂时连不上，留给下一轮）。
    """
    from core.execution import monitor

    rid = int(run["id"])
    exp_id = int(run["experiment_id"])
    host_id = int(run.get("host_id") or 0)
    remote_dir = config.resolve_path(run.get("remote_dir") or "")
    owner = owner_id()
    # 本进程已经在盯这个 run：不用再抢一次
    if monitor.is_watching(rid):
        return "watching"
    fencing = db.acquire_lease(rid, owner, ttl=ttl)
    if not fencing:
        return None
    # 抢到之后先读一次现状，幂等重放：状态可能已经被别的执行器改过
    row = db.q1("SELECT status, remote_dir FROM runs WHERE id=?", (rid,))
    if not row or (row["status"] or "") in TERMINAL:
        db.release_lease(rid, owner, fencing)
        return None
    remote_dir = config.resolve_path(row["remote_dir"] or remote_dir)
    if not remote_dir:
        _guarded_finish(rid, owner, fencing, exp_id, "lost",
                        "服务在部署阶段重启，无法恢复该任务")
        return "lost"

    monitor.set_lease(rid, owner, fencing)
    start_heartbeat(rid, owner, fencing, ttl=ttl)
    host = None
    try:
        host = db.get_host(host_id, include_secrets=True)
        if not host:
            _guarded_finish(rid, owner, fencing, exp_id, "lost", "运行主机已删除，无法恢复监控")
            return "lost"
        probe = monitor.probe(host, remote_dir)
    except Exception as e:
        # 连不上不等于进程没了：释放租约，下一轮再试，绝不直接判失联
        log.warning("run=%s 接管探活失败：%s", rid, e)
        db.release_lease(rid, owner, fencing)
        monitor.revoke_lease(rid, owner, fencing)
        return None

    uid = run.get("user_id") or 1
    if probe["exited"]:
        code = probe["exit_code"]
        status = "finished" if code == "0" else "failed"
        _guarded_finish(rid, owner, fencing, exp_id, status,
                        f"重启后确认进程已退出，exit_code={code}", exit_code=str(code))
        return status
    if probe["alive"]:
        with config.as_user(uid):
            monitor.watch(rid, exp_id, host_id, remote_dir, uid=uid)
        db.touch_run(rid)
        log.info("[recover] run=%s 已接管监控", rid)
        return "watching"
    _guarded_finish(rid, owner, fencing, exp_id, "lost",
                    "远端进程与退出码都不存在，任务标记为失联")
    return "lost"


def _guarded_finish(rid, owner, fencing, exp_id, status, message, exit_code=None):
    """接管路径的收尾：写入带 fencing，且不重复发通知（新持有者才写）。"""
    fields = {"status": status, "finished_at": db.now()}
    if exit_code is not None:
        fields["exit_code"] = str(exit_code)
    if not db.finish_run_guarded(rid, owner, fencing, **fields):
        db.release_lease(rid, owner, fencing)
        return False
    db.update_experiment(exp_id, status="done" if status == "finished" else "failed")
    level = "info" if status == "finished" else "error"
    bus.note(exp_id, message, level, rid)
    db.add_event(exp_id, rid, message, kind="stage", level=level)
    bus.status(exp_id, "done" if status == "finished" else "failed", rid,
               {"run_status": status, "finished_at": fields["finished_at"]})
    try:
        db.settle_run_budget(rid)
    except Exception:
        pass
    # 租约交给续约线程释放：它看到结束态会自己停手，避免这里与心跳抢着删
    return True


class Executor:
    """轮询 pending run 并执行；并发上限沿用 REKIT_MAX_ACTIVE_RUNS。"""

    def __init__(self, poll=5.0, max_parallel=None):
        self.poll = float(poll)
        self.max_parallel = int(max_parallel or self._max_parallel())
        self._thread = None
        self._stop = threading.Event()
        self._active = {}          # run_id -> thread
        self._retry_at = {}        # run_id -> 下次可重试时间（探活失败退避）

    @staticmethod
    def _max_parallel():
        try:
            return max(1, int(os.environ.get("REKIT_MAX_ACTIVE_RUNS", "2")))
        except (TypeError, ValueError):
            return 2

    def start(self):
        if self._thread and self._thread.is_alive():
            return self._thread
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="run-executor")
        self._thread.start()
        log.info("[executor] 启动，owner=%s 并发=%s", owner_id(), self.max_parallel)
        return self._thread

    def stop(self):
        self._stop.set()

    def _loop(self):
        from core.execution import monitor
        while not self._stop.is_set():
            try:
                self._reap()
                try:
                    db.beat("executor", role())     # A8：/healthz 靠它判执行器死活
                except Exception:
                    pass
                now = time.time()
                for run in db.claimable_runs(limit=max(4, self.max_parallel * 2)):
                    if len(self._active) >= self.max_parallel:
                        break
                    rid = run["id"]
                    if rid in self._active or monitor.is_watching(rid):
                        continue
                    if self._retry_at.get(rid, 0) > now:
                        continue        # 上一轮探活失败：退避，别把日志刷爆
                    self._dispatch(run)
            except Exception as e:
                log.warning("[executor] 轮询异常：%s", e)
            self._stop.wait(self.poll)

    def _reap(self):
        for rid, th in list(self._active.items()):
            if not th.is_alive():
                self._active.pop(rid, None)

    def _dispatch(self, run):
        th = threading.Thread(target=self._run, args=(run,), daemon=True,
                              name="exec-run-%s" % run["id"])
        self._active[run["id"]] = th
        th.start()

    def _run(self, run):
        from web.deps import _job_run
        rid = run["id"]
        # 活跃 run（进程已起、状态 running/setup/uploading）：接管后重挂监控，
        # 不能重新部署，否则会盖掉正在跑的进程与已经写好的日志
        if (run.get("status") or "") in ("running", "setup", "uploading"):
            outcome = recover_run(run)
            if outcome is None:
                self._retry_at[rid] = time.time() + 60
            return
        try:
            exp, code, seed, params = _rebuild(run)
        except Exception as e:
            db.update_run(rid, status="failed", finished_at=db.now())
            db.update_experiment(run["experiment_id"], status="failed")
            bus.note(run["experiment_id"], "执行器无法启动该任务：%s" % e, "error", rid)
            return
        try:
            with config.as_user(exp.get("user_id") or 1):
                _job_run(exp["id"], rid, run["host_id"], code, seed=seed, params=params,
                         purpose=run.get("purpose") or "full")
        except Exception as e:
            log.exception("[executor] run=%s 执行失败", rid)
            db.update_run(rid, status="failed", finished_at=db.now())
            bus.note(run["experiment_id"], "执行失败：%s" % e, "error", rid)


def start_if_needed():
    """按角色启动执行器；web 角色什么都不做。"""
    if role() == "web":
        return None
    return Executor().start()
