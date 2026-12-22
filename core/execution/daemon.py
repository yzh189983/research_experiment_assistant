"""A8：常驻执行器进程 —— 生产环境把「Web」和「干活」拆成两个进程。

    REKIT_ROLE=web     gunicorn app:app        # 只服务 HTTP / WebSocket
    REKIT_ROLE=worker  python -m core.execution.daemon   # 队列 + 巡检 + 回收

拆开的原因：gunicorn 多 worker 各自开线程跑队列会重复抢 run（靠租约兜底但白忙），
而且 Flask 开发服务器不适合放公网。这里只跑后台任务，不监听端口。
"""
import signal
import threading

from core.infra import logging_setup
from web import loops
from core.execution import worker as executor


def main():
    logging_setup.setup_logging()
    from web.deps import log
    loops.bootstrap()
    for target, name in (
            (loops._reap_stale_runs, "stale-reaper"),
            (loops._budget_patrol_loop, "budget-patrol"),
            (loops._retention_loop, "data-retention"),
            (loops._reservation_patrol_loop, "reservation-patrol"),
            (loops._run_queue_loop, "run-queue"),
            (loops._admin_stats_loop, "admin-stats"),
            (loops._reminder_loop, "reminders"),
            (loops._regression_patrol_loop, "regression-patrol"),
            (loops._litwatch_loop, "litwatch-patrol"),
    ):
        threading.Thread(target=target, daemon=True, name=name).start()
    executor.start()
    log.info("[daemon] 执行器已启动（role=%s, owner=%s）",
             executor.role(), executor.owner_id())

    stop = threading.Event()

    def _bye(signum, _frame):
        log.info("[daemon] 收到信号 %s，准备退出", signum)
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _bye)
        except (ValueError, OSError):
            pass
    try:
        while not stop.wait(1.0):
            pass
    finally:
        executor.stop()
        log.info("[daemon] 已退出")


if __name__ == "__main__":
    main()
