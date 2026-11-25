"""F10 个人订阅：实验完成 / 失败 / 护栏触发 → 邮件 + Webhook 双通道。

- 开关按用户存在 `users.profile_json` 的 `notify` 键（见 db.get_notify_subscription）
- 同一 run 的完成/失败只推一次（靠 runs.notified_at 抢占）
- 异步发送，失败只记日志，不影响监控主流程
"""
from __future__ import annotations

import logging
import threading

import config
from core import db
from core.integration import mail, notify

log = logging.getLogger("rekit.subs")

_EVENT_FLAGS = {"finished": "on_finish", "failed": "on_fail", "guard": "on_guard"}


def _base_url(uid):
    server = (config.load_config(uid).get("server") or {}) if uid else {}
    return "%s://%s:%s" % (server.get("scheme", "https"),
                           server.get("host", "127.0.0.1"),
                           server.get("port", 7788))


def push_run_event(uid, event, exp_id, run_id, title, message, url_path=""):
    """按用户订阅推送一条 run 事件（异步、去重）。"""
    flag = _EVENT_FLAGS.get(event)
    if not flag or not uid or not run_id:
        return False
    sub = db.get_notify_subscription(uid)
    if not sub.get(flag):
        return False
    # 完成/失败同一 run 只发一次；护栏事件由调用方保证每次触发只调一次
    if event in ("finished", "failed") and db.mark_run_notified(run_id) != 1:
        return False

    def _run():
        try:
            link = (_base_url(uid) + url_path) if url_path else ""
            body = message + (("\n\n查看：%s" % link) if link else "")
            if sub.get("email") and mail.is_enabled():
                row = db.q1("SELECT email FROM users WHERE id=?", (int(uid),))
                addr = (row["email"] if row else "") or ""
                if addr:
                    mail.send_mail(addr, title, body)
            if sub.get("webhook"):
                notify._post(sub["webhook"],
                             notify._payload(event, title, message, link))
        except Exception as e:  # 绝不抛出到监控线程
            log.warning("订阅通知失败: %s", e)

    threading.Thread(target=_run, daemon=True, name="subs-%s" % run_id).start()
    return True
