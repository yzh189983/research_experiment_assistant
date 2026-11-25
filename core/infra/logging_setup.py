"""统一日志配置（T8）。

背景：原来关键路径（终端、进程、后台回收）用 `print` 输出，没有级别、时间、
请求上下文，线上排查只能靠翻 stdout。这里统一成：

    2026-11-24 10:00:00 INFO  [a1b2c3] core.storage.bus: SSE 队列已满，丢弃 1 条

- `[a1b2c3]` 是请求级 `request_id`（响应头 `X-Request-ID` 同值），无请求上下文时为 `-`；
- 所有日志过一遍 `RedactFilter`，避免把密码/Key/token 打进日志；
- 级别用 `REKIT_LOG_LEVEL`（默认 INFO）控制。
"""
import logging
import os

from flask import g, has_request_context

from core import crypto


class RequestIdFilter(logging.Filter):
    """把当前请求的 request_id 注入日志记录。"""

    def filter(self, record):
        rid = "-"
        if has_request_context():
            try:
                rid = getattr(g, "request_id", "-") or "-"
            except Exception:
                rid = "-"
        record.rid = rid
        return True


class RedactFilter(logging.Filter):
    """日志脱敏：命中 crypto.redact 的敏感串替换为 ***。"""

    def filter(self, record):
        try:
            msg = record.getMessage()
            red = crypto.redact(msg)
            if red != msg:
                record.msg = red
                record.args = ()
        except Exception:
            pass
        return True


_configured = False


def setup_logging(level=None):
    """幂等地配置 root logger（重复调用无副作用）。"""
    global _configured
    if _configured:
        return logging.getLogger()
    level_name = str(level or os.environ.get("REKIT_LOG_LEVEL") or "INFO").upper()
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)-5s [%(rid)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S")
    handlers = [logging.StreamHandler()]

    # 落盘 + 轮转：以 nohup / 服务方式启动时 stdout 往往没人接，日志必须留一份
    try:
        import config
        from logging.handlers import RotatingFileHandler
        log_dir = os.environ.get("REKIT_LOG_DIR") or os.path.join(config.DATA_DIR, "logs")
        os.makedirs(log_dir, exist_ok=True)
        handlers.append(RotatingFileHandler(
            os.path.join(log_dir, "rekit.log"),
            maxBytes=20 * 1024 * 1024, backupCount=5, encoding="utf-8"))
    except Exception:
        pass                      # 目录不可写时退回只打 stdout，不阻塞启动

    for handler in handlers:
        handler.setFormatter(fmt)
        handler.addFilter(RequestIdFilter())
        handler.addFilter(RedactFilter())

    root = logging.getLogger()
    root.setLevel(getattr(logging, level_name, logging.INFO))
    for handler in handlers:
        root.addHandler(handler)
    _configured = True
    return root
