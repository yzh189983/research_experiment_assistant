"""定时邮件提醒：按用户设置的频率，把实验进展摘要发到邮箱。

存储
----
提醒项存在 ``users.profile_json`` 的 ``reminders`` 键下（与个人通知订阅同一处，
不新增表，也不影响多用户隔离）。每项形如::

    {
      "id": "r-1a2b3c4d",
      "name": "每日实验进展",
      "enabled": true,
      "frequency": "daily" | "weekly" | "once",
      "time": "09:00",
      "weekday": 1,              # weekly：1=周一 … 7=周日
      "date": "2026-12-10",      # once：触发日期
      "project_id": 0,           # 0 = 全部项目
      "email": "",               # 留空 = 账号邮箱
      "include": ["running", "finished", "failed"],
      "last_sent_at": 0          # 上次发送（epoch 秒），用于去重
    }

时间语义
--------
- 按**服务器本地时区**判断（与页面显示的时间一致）；
- 到点后 ``grace_minutes`` 分钟内仍会补发一次，错过太久不打扰；
- 同一次触发只发一封：``last_sent_at`` 不早于本次计划时间即跳过；
- ``once`` 发送成功后自动置为停用，避免重复提醒。

后台线程只做「查有没有到点 → 发信 → 记录 sent」，正文生成放在
``build_digest``，可单独测试。
"""
from __future__ import annotations

import datetime
import html
import logging
import time
import uuid

import config
from core import db
from core.integration import mail

log = logging.getLogger("rekit.reminders")

FREQUENCIES = {"daily": "每天", "weekly": "每周", "once": "仅一次"}
INCLUDES = {"running": "进行中", "finished": "最近完成", "failed": "最近失败"}
_ACTIVE_EXP = ("running", "setup", "uploading", "pending")
_ACTIVE_RUN = ("running", "setup", "uploading", "pending")
_FAILED_RUN = ("failed", "lost", "stopped")
_MAX_LIST = 10
_RECENT_HOURS = 24


def _cfg():
    return config.load_global_config().get("reminders") or {}


def _max_items():
    try:
        return max(1, min(50, int(_cfg().get("max_items") or 10)))
    except (TypeError, ValueError):
        return 10


def _grace_seconds():
    try:
        return max(0, int(_cfg().get("grace_minutes") or 180)) * 60
    except (TypeError, ValueError):
        return 180 * 60


# ---------------- 校验与读取 ----------------

def normalize(item, now=None):
    """把一条用户输入整理成可落库的结构；非法时抛 ValueError（中文原因）。"""
    now = now or datetime.datetime.now()
    if not isinstance(item, dict):
        raise ValueError("提醒格式不正确")
    freq = str(item.get("frequency") or "daily").strip().lower()
    if freq not in FREQUENCIES:
        raise ValueError("提醒频率只能是每天 / 每周 / 仅一次")
    time_text = str(item.get("time") or "09:00").strip()
    try:
        hh, mm = [int(x) for x in time_text.split(":", 1)]
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("提醒时间格式应为 HH:MM，例如 09:00")
    weekday = 0
    date_text = ""
    if freq == "weekly":
        try:
            weekday = int(item.get("weekday") or 1)
        except (TypeError, ValueError):
            raise ValueError("每周提醒需要选择周几")
        if not 1 <= weekday <= 7:
            raise ValueError("周几应在 1（周一）到 7（周日）之间")
    elif freq == "once":
        date_text = str(item.get("date") or "").strip()
        try:
            datetime.date.fromisoformat(date_text)
        except ValueError:
            raise ValueError("仅一次提醒需要选择日期（YYYY-MM-DD）")
    include = item.get("include")
    if not isinstance(include, list) or not include:
        include = ["running", "finished", "failed"]
    include = [x for x in include if x in INCLUDES] or ["running", "finished", "failed"]
    try:
        project_id = int(item.get("project_id") or 0)
    except (TypeError, ValueError):
        project_id = 0
    email = str(item.get("email") or "").strip()
    if email and ("@" not in email or len(email) > 200):
        raise ValueError("收件邮箱格式不正确")
    rid = str(item.get("id") or "").strip()
    if not rid.startswith("r-") or len(rid) > 40:
        rid = "r-" + uuid.uuid4().hex[:8]
    name = str(item.get("name") or "").strip()[:80] or (
        "%s 实验进展" % FREQUENCIES[freq])
    return {
        "id": rid,
        "name": name,
        "enabled": bool(item.get("enabled", True)),
        "frequency": freq,
        "time": "%02d:%02d" % (hh, mm),
        "weekday": weekday,
        "date": date_text,
        "project_id": max(0, project_id),
        "email": email,
        "include": include,
        "last_sent_at": float(item.get("last_sent_at") or 0),
        "created_at": float(item.get("created_at") or now.timestamp()),
    }


def get_items(uid):
    raw = db.get_reminders(uid)
    out = []
    for item in raw:
        try:
            out.append(normalize(item))
        except ValueError:
            # 老版本 / 手工改坏的数据不让整页报错，跳过并留日志
            log.warning("[reminders] 用户 %s 有一条无效提醒，已忽略", uid)
    return out


def save_items(uid, items):
    if not isinstance(items, list):
        raise ValueError("提醒列表格式不正确")
    if len(items) > _max_items():
        raise ValueError("每个账号最多保存 %d 条提醒" % _max_items())
    old = {str(x.get("id")): x for x in db.get_reminders(uid)}
    normalized, seen = [], set()
    for item in items:
        row = normalize(item)
        if row["id"] in seen:
            raise ValueError("提醒 ID 重复，请刷新页面后重试")
        seen.add(row["id"])
        prev = old.get(row["id"]) or {}
        # 客户端不传 last_sent_at 时，保留服务端记录，避免保存后立刻重复发送
        if "last_sent_at" not in (item or {}):
            row["last_sent_at"] = float(prev.get("last_sent_at") or 0)
        normalized.append(row)
    db.save_reminders(uid, normalized)
    return normalized


# ---------------- 时间判断 ----------------

def scheduled_at(item, now):
    """返回「本次应触发的时间」；不在触发窗口内返回 None。"""
    if not item.get("enabled", True):
        return None
    try:
        hh, mm = [int(x) for x in str(item["time"]).split(":", 1)]
    except (KeyError, ValueError):
        return None
    today = now.date()
    if item.get("frequency") == "once":
        try:
            day = datetime.date.fromisoformat(str(item.get("date")))
        except ValueError:
            return None
        target = datetime.datetime.combine(day, datetime.time(hh, mm))
    elif item.get("frequency") == "weekly":
        if now.isoweekday() != int(item.get("weekday") or 0):
            return None
        target = datetime.datetime.combine(today, datetime.time(hh, mm))
    else:
        target = datetime.datetime.combine(today, datetime.time(hh, mm))
    if now < target:
        return None
    if float(item.get("last_sent_at") or 0) >= target.timestamp():
        return None
    if (now - target).total_seconds() > _grace_seconds():
        return None
    return target


def is_due(item, now=None):
    return scheduled_at(item, now or datetime.datetime.now()) is not None


# ---------------- 摘要 ----------------

def _base_url(uid):
    server = (config.load_config(uid).get("server") or {})
    return "%s://%s:%s" % (server.get("scheme", "https"),
                           server.get("host", "127.0.0.1"),
                           server.get("port", 7788))


def _fmt_ts(ts):
    if not ts:
        return ""
    try:
        return time.strftime("%m-%d %H:%M", time.localtime(float(ts)))
    except (TypeError, ValueError, OSError):
        return ""


def _fmt_duration(seconds):
    seconds = max(0, int(seconds or 0))
    hours, rem = divmod(seconds, 3600)
    minutes, _ = divmod(rem, 60)
    if hours:
        return "%dh%02dm" % (hours, minutes)
    return "%dm" % minutes


def _recent(ts, now, hours=_RECENT_HOURS):
    ts = float(ts or 0)
    return bool(ts) and (now.timestamp() - ts) <= hours * 3600


def _project_name(uid, project_id):
    if not project_id:
        return "全部项目"
    for p in db.list_projects(uid):
        if int(p["id"]) == int(project_id):
            return "项目「%s」" % p["name"]
    return "全部项目"


def _collect(uid, item, now):
    exps = db.list_experiments(uid=uid, project_id=item.get("project_id") or None)
    active, finished, failed = [], [], []
    for exp in exps:
        run = db.latest_run(exp["id"], uid=uid) or {}
        status = (exp.get("status") or "")
        run_status = (run.get("status") or "")
        started = run.get("started_at") or 0
        if status in _ACTIVE_EXP or run_status in _ACTIVE_RUN:
            elapsed = (now.timestamp() - float(started)) if started else 0
            active.append({"exp": exp, "run": run, "elapsed": elapsed})
        elif run_status == "finished" and _recent(run.get("finished_at"), now):
            finished.append({"exp": exp, "run": run})
        elif run_status in _FAILED_RUN and _recent(run.get("finished_at") or run.get("started_at"), now):
            failed.append({"exp": exp, "run": run})
    return active, finished, failed


def build_digest(uid, item, now=None):
    """返回 (subject, text, html)。只读，不发送。"""
    now = now or datetime.datetime.now()
    active, finished, failed = _collect(uid, item, now)
    include = set(item.get("include") or ["running", "finished", "failed"])
    scope = _project_name(uid, item.get("project_id"))
    stamp = now.strftime("%Y-%m-%d %H:%M")
    subject = "科研实验助手 · 实验进展提醒（%s）" % now.strftime("%m-%d %H:%M")

    lines = ["科研实验助手 · 实验进展提醒", "生成时间：%s" % stamp, "提醒范围：%s" % scope, ""]
    html_parts = ['<div style="font-family:-apple-system,Segoe UI,PingFang SC,sans-serif;'
                  'line-height:1.7;color:#222">',
                  '<h2 style="color:#0F5F46;margin:0 0 8px">实验进展提醒</h2>',
                  '<p style="color:#666;margin:0 0 14px">生成时间：%s · 提醒范围：%s</p>'
                  % (html.escape(stamp), html.escape(scope))]

    def _line(exp, run, suffix, href):
        return "- [%s] %s%s\n  查看：%s" % (
            exp.get("status") or "—", exp.get("title") or ("实验 #%s" % exp["id"]),
            suffix, href)

    def _html_line(exp, run, suffix, href):
        return ('<li style="margin:4px 0"><a href="%s" style="color:#0F5F46">%s</a>%s</li>'
                % (html.escape(href), html.escape(exp.get("title") or ("实验 #%s" % exp["id"])),
                   html.escape(suffix)))

    base = _base_url(uid)

    if "running" in include and active:
        lines.append("【进行中】%d 个" % len(active))
        html_parts.append("<h3>进行中（%d）</h3><ul>" % len(active))
        for row in active[:_MAX_LIST]:
            exp, run = row["exp"], row["run"]
            suffix = " · 运行中"
            if run.get("id"):
                suffix += "（run #%s，已运行 %s）" % (run["id"], _fmt_duration(row["elapsed"]))
            href = "%s/exp/%s" % (base, exp["id"])
            lines.append(_line(exp, run, suffix, href))
            html_parts.append(_html_line(exp, run, suffix, href))
        if len(active) > _MAX_LIST:
            lines.append("…另有 %d 个进行中实验" % (len(active) - _MAX_LIST))
        lines.append("")
        html_parts.append("</ul>")

    if "finished" in include and finished:
        lines.append("【最近 %d 小时完成】%d 个" % (_RECENT_HOURS, len(finished)))
        html_parts.append("<h3>最近完成（%d）</h3><ul>" % len(finished))
        for row in finished[:_MAX_LIST]:
            exp, run = row["exp"], row["run"]
            suffix = " · 完成于 %s" % _fmt_ts(run.get("finished_at"))
            href = "%s/exp/%s" % (base, exp["id"])
            lines.append(_line(exp, run, suffix, href))
            html_parts.append(_html_line(exp, run, suffix, href))
        if len(finished) > _MAX_LIST:
            lines.append("…另有 %d 个已完成实验" % (len(finished) - _MAX_LIST))
        lines.append("")
        html_parts.append("</ul>")

    if "failed" in include and failed:
        lines.append("【最近 %d 小时失败】%d 个" % (_RECENT_HOURS, len(failed)))
        html_parts.append("<h3>最近失败（%d）</h3><ul>" % len(failed))
        for row in failed[:_MAX_LIST]:
            exp, run = row["exp"], row["run"]
            suffix = " · 失败于 %s" % _fmt_ts(run.get("finished_at") or run.get("started_at"))
            href = "%s/exp/%s" % (base, exp["id"])
            lines.append(_line(exp, run, suffix, href))
            html_parts.append(_html_line(exp, run, suffix, href))
        if len(failed) > _MAX_LIST:
            lines.append("…另有 %d 个失败实验" % (len(failed) - _MAX_LIST))
        lines.append("")
        html_parts.append("</ul>")

    if not (("running" in include and active) or ("finished" in include and finished)
            or ("failed" in include and failed)):
        lines.append("最近 %d 小时内没有需要提醒的实验动态。" % _RECENT_HOURS)
        html_parts.append("<p>最近 %d 小时内没有需要提醒的实验动态。</p>" % _RECENT_HOURS)

    lines.extend(["", "打开工作台：%s" % base,
                  "如不需要，可在「设置 → 定时邮件提醒」中关闭或调整。"])
    html_parts.append('<p style="margin-top:18px"><a href="%s">打开工作台</a></p>'
                      % html.escape(base))
    html_parts.append('<p style="color:#999;font-size:12px">如不需要，可在「设置 → 定时邮件提醒」中关闭或调整。</p>')
    html_parts.append("</div>")
    return subject, "\n".join(lines), "".join(html_parts)


# ---------------- 发送 ----------------

def _send(uid, item, now):
    addr = str(item.get("email") or "").strip()
    if not addr:
        user = db.get_user(uid) or {}
        addr = str(user.get("email") or "").strip()
    if not addr:
        return False, "账号没有邮箱，且提醒未指定收件地址"
    subject, text, html_body = build_digest(uid, item, now)
    try:
        mail.send_mail(addr, subject, text, html=html_body)
    except mail.MailError as exc:
        return False, str(exc)
    return True, ""


def run_due(now=None):
    """扫一遍所有用户的提醒，发送到点的那些。返回统计（供测试与日志）。"""
    now = now or datetime.datetime.now()
    stats = {"users": 0, "sent": 0, "skipped": 0, "errors": []}
    if not _cfg().get("enabled", True):
        return stats
    if not mail.is_enabled():
        log.debug("[reminders] 邮件未配置，跳过本轮")
        return stats
    for user in db.list_users():
        uid = int(user["id"])
        stats["users"] += 1
        with config.as_user(uid):
            for item in get_items(uid):
                target = scheduled_at(item, now)
                if not target:
                    stats["skipped"] += 1
                    continue
                try:
                    ok, err = _send(uid, item, now)
                except Exception as exc:      # 单条失败不能拖垮整轮巡检
                    ok, err = False, str(exc)
                if not ok:
                    stats["skipped"] += 1
                    if len(stats["errors"]) < 20:
                        stats["errors"].append({"user_id": uid, "reminder_id": item["id"],
                                                "error": err})
                    log.warning("[reminders] 用户 %s 提醒 %s 发送失败: %s",
                                uid, item["id"], err)
                    continue
                db.mark_reminder_sent(uid, item["id"], now.timestamp(),
                                      disable=(item["frequency"] == "once"))
                stats["sent"] += 1
                log.info("[reminders] 用户 %s 提醒 %s 已发送", uid, item["id"])
    return stats


def send_test(uid, to_addr=None):
    """立即给当前用户发一封示例摘要（不写入 last_sent_at）。"""
    item = {"frequency": "daily", "time": "09:00", "name": "测试提醒",
            "include": ["running", "finished", "failed"], "project_id": 0,
            "email": str(to_addr or "").strip()}
    if item["email"] and "@" not in item["email"]:
        raise ValueError("收件邮箱格式不正确")
    addr = item["email"] or str((db.get_user(uid) or {}).get("email") or "").strip()
    if not addr:
        raise ValueError("账号没有邮箱，请填写收件地址或先在账号设置里绑定邮箱")
    now = datetime.datetime.now()
    subject, text, html_body = build_digest(uid, item, now)
    mail.send_mail(addr, subject, text, html=html_body)
    return addr
