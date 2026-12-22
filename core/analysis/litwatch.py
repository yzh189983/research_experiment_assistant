"""第二十二版 J1：文献雷达（保存检索条件 → 新论文进「待读」）。

边界：
- 只复用现有 OpenAlex / arXiv 只读检索，不抓全文 / PDF，不自动收藏；
- 第一条 watch 只建基线（把当前命中记为 seen，不推送），之后只把新命中写入候选；
- dataset_search.enabled=false / 超时 / 宕机：静默降级、记 last_error，不阻塞文献列表；
- 通知默认只发站内；用户显式开启邮件 / Webhook 且把 litwatch 加入事件白名单才外发；
- 每个 watch 单次最多推 N 条（默认 10），同一批命中不重复通知。
"""
import json
import re
import time

import config
from core import crypto, db
from core.ai import dataset_search

MAX_WATCHES_PER_PROJECT = 10
MAX_PUSH_PER_RUN = 10
MAX_SEARCH_LIMIT = 20
INTERVAL_SEC = {"daily": 86400.0, "weekly": 7 * 86400.0}
DEFAULT_INTERVAL = "weekly"
FAIL_BACKOFF_SEC = 1800.0
INTERVALS = ("daily", "weekly")


def _norm_title(title):
    return "".join(ch for ch in str(title or "").lower() if ch.isalnum())[:120]


def _doi_of(item):
    doi = str(item.get("doi") or "").strip().lower()
    if not doi:
        url = str(item.get("url") or "")
        m = re.search(r"doi\.org/(10\.[^\s?#]+)", url, flags=re.I)
        if m:
            doi = m.group(1).lower()
    return doi


def _arxiv_of(item):
    aid = str(item.get("arxiv_id") or "").strip().lower()
    if aid:
        return aid
    url = str(item.get("url") or "")
    if "arxiv.org/" in url.lower():
        m = re.search(r"arxiv\.org/(?:abs|pdf)/([^\s?#]+?)(?:\.pdf)?(?:[vV]\d+)?/?$", url)
        if m:
            return m.group(1).lower()
    return ""


def key_of(item):
    """去重键：优先 DOI，其次 arXiv id，标题归一化 + 年份仅作兜底。

    返回 (ref_key, doi, arxiv_id)。ref_key 形如 "doi:..." / "arxiv:..." /
    "title:<norm>:<year>"，与项目 refs 的去重键同一套前缀。
    """
    doi = _doi_of(item)
    if doi:
        return "doi:" + doi, doi, ""
    arxiv = _arxiv_of(item)
    if arxiv:
        return "arxiv:" + arxiv, "", arxiv
    norm = _norm_title(item.get("title"))
    try:
        year = int(item.get("year") or 0)
    except (TypeError, ValueError):
        year = 0
    return "title:%s:%s" % (norm, year), "", ""


def feed_item(watch, item, key=None, doi=None, arxiv=None):
    if key is None:
        key, doi, arxiv = key_of(item)
    return {
        "watch_id": int(watch["id"]), "project_id": int(watch["project_id"]),
        "ref_key": key, "title": str(item.get("title") or "").strip()[:500],
        "authors": str(item.get("authors") or "")[:1000],
        "year": int(item.get("year") or 0) or 0,
        "venue": str(item.get("venue") or "")[:300],
        "venue_tier": str(item.get("venue_tier") or "")[:60],
        "url": str(item.get("url") or "")[:1000],
        "doi": doi or "", "arxiv_id": arxiv or "",
        "abstract": str(item.get("abstract") or "")[:4000],
        "source": str(item.get("source") or "")[:60],
        "status": "new",
    }


def _notify_new(watch, items):
    """默认只发站内通知；显式开启邮件 / Webhook 才走 notify。"""
    n = len(items)
    if not n:
        return
    title = "文献雷达：%s 有新论文" % (watch.get("name") or watch.get("query") or "订阅")
    names = "；".join(str(x.get("title") or "")[:80] for x in items[:3])
    body = "共 %d 篇新命中：%s%s" % (n, names, " 等" if n > 3 else "")
    link = "/project/%s?tab=refs" % int(watch.get("project_id") or 0)
    try:
        db.add_notification(int(watch.get("user_id") or 0), title, kind="litwatch",
                            body=body, link=link)
    except Exception:
        pass
    # 外部通道：默认事件白名单不含 litwatch，用户显式加进 events 才发送
    try:
        cfg = (config.load_config(int(watch.get("user_id") or 0)) or {}).get("notify") or {}
        if cfg.get("enabled") and "litwatch" in (cfg.get("events") or []):
            from core.integration import notify
            notify.send_to_user(int(watch.get("user_id") or 0), "litwatch", body,
                                title=title, url_path=link)
        # 用户明确打开邮件订阅且开启了邮件服务时才发一封汇总
        prof = db.get_profile(int(watch.get("user_id") or 0)) or {}
        mail_opt = prof.get("litwatch_email")
        if mail_opt:
            from core import mail
            row = db.q1("SELECT email FROM users WHERE id=?",
                        (int(watch.get("user_id") or 0),))
            addr = (row or {}).get("email") or ""
            if addr and mail.is_enabled():
                mail.send_mail(addr, title, body + "\n\n查看：" + link)
    except Exception:
        pass


def run_watch(watch_id, now_ts=None, search_fn=None):
    """执行一次 watch 检查：首次只建基线；之后只落新命中候选 + 通知一次。"""
    now_ts = float(now_ts if now_ts is not None else time.time())
    watch = db.get_ref_watch(watch_id)
    if not watch:
        return {"ok": False, "skipped": "not_found", "new": 0}
    if not int(watch.get("enabled") or 0):
        return {"ok": True, "skipped": "disabled", "new": 0}
    wid, pid = int(watch["id"]), int(watch["project_id"])
    # 外部检索关闭：不发任何外部请求，也不报错；保留上次成功时间
    if not dataset_search.enabled():
        db.update_ref_watch(wid, last_run_at=now_ts,
                            last_error="外部检索已关闭（dataset_search.enabled=false）")
        return {"ok": True, "skipped": "disabled_external", "new": 0,
                "message": "暂不可用 · 外部检索已关闭"}
    limit = int((config.load_config() or {}).get("dataset_search", {}).get("max_papers") or 5)
    limit = max(limit, 10)
    limit = min(max(limit, 1), MAX_SEARCH_LIMIT)
    try:
        kwargs = {"limit": limit,
                  "year_from": int(watch.get("year_from") or 0) or None}
        if str(watch.get("authors") or "").strip():
            kwargs["authors"] = str(watch.get("authors") or "").strip()
        fn = search_fn or dataset_search.search_papers
        items = fn(str(watch.get("query") or ""), **kwargs) or []
        if not isinstance(items, list):
            items = []
    except Exception as exc:
        err = crypto.redact(str(exc))[:300]
        db.update_ref_watch(wid, last_run_at=now_ts, last_error=err or "外部检索失败")
        return {"ok": False, "skipped": "error", "new": 0, "error": err,
                "message": "暂不可用 · 上次成功时间见订阅卡片"}

    seen = set(str(x) for x in (watch.get("seen") or []))
    refs_keys = db.ref_keys_for_project(pid)
    feed_keys = db.ref_feed_keys(pid)
    baseline = not int(watch.get("baseline_done") or 0) and not float(
        watch.get("last_success_at") or 0)

    def _unique_hits():
        out, local = [], set()
        for it in items:
            if not isinstance(it, dict) or not str(it.get("title") or "").strip():
                continue
            key, doi, arxiv = key_of(it)
            if key in local:
                continue
            local.add(key)
            out.append((it, key, doi, arxiv))
        return out

    hits = _unique_hits()
    if baseline:
        # 第一条 watch（或首次运行）：只建基线，把当前命中记为 seen，不推送历史论文
        for _it, key, _doi, _arxiv in hits:
            seen.add(key)
        db.update_ref_watch(wid, baseline_done=1, seen_json=json.dumps(sorted(seen)),
                            last_run_at=now_ts, last_success_at=now_ts, last_error="")
        return {"ok": True, "baseline": True, "new": 0, "total_hits": len(hits),
                "message": "已建立基线，后续只推送新命中"}

    pushed, accepted = [], []
    for it, key, doi, arxiv in hits:
        if key in seen or key in refs_keys or key in feed_keys:
            seen.add(key)
            continue
        if len(pushed) >= MAX_PUSH_PER_RUN:
            break      # 超出的新命中留到下一次，不重复推已推过的
        item = feed_item(watch, it, key=key, doi=doi, arxiv=arxiv)
        pushed.append(item)
        accepted.append(key)
    inserted = 0
    if pushed:
        inserted = db.add_ref_feed_items(pushed)
    for k in accepted:
        seen.add(k)
    # 把本轮实际命中里已存在于 refs / 候选的键也记进 seen，避免反复比较
    for _it, key, _doi, _arxiv in hits:
        if key in refs_keys or key in feed_keys:
            seen.add(key)
    db.update_ref_watch(wid, seen_json=json.dumps(sorted(seen), ensure_ascii=False),
                        last_run_at=now_ts, last_success_at=now_ts, last_error="")
    if inserted:
        _notify_new(watch, pushed[:inserted])
    return {"ok": True, "baseline": False, "new": int(inserted),
            "total_hits": len(hits), "items": pushed[:inserted],
            "candidates": db.list_ref_feed_items(pid, watch_id=wid, status="new")[:inserted]}


def due_watches(now_ts=None):
    """按 interval / 失败退避筛出到点的 enabled watch。"""
    now_ts = float(now_ts if now_ts is not None else time.time())
    out = []
    for w in db.q("SELECT * FROM ref_watches WHERE enabled=1 ORDER BY id"):
        w = dict(w)
        last = float(w.get("last_run_at") or 0)
        if not last:
            out.append(w)
            continue
        interval = INTERVAL_SEC.get(str(w.get("interval") or DEFAULT_INTERVAL),
                                    INTERVAL_SEC[DEFAULT_INTERVAL])
        # 上次失败：至少退避 30 分钟再重试，不狂刷外部 API
        wait = interval
        if str(w.get("last_error") or "").strip():
            wait = max(FAIL_BACKOFF_SEC, min(interval, FAIL_BACKOFF_SEC))
        if now_ts - last >= wait:
            out.append(w)
    return out


def patrol_once(now_ts=None, search_fn=None):
    """后台巡检：串行处理到点的 enabled watch（失败退避，不影响其他 watch）。"""
    now_ts = float(now_ts if now_ts is not None else time.time())
    results = []
    for watch in due_watches(now_ts):
        uid = int(watch.get("user_id") or 0)
        try:
            with config.as_user(uid or None):
                res = run_watch(int(watch["id"]), now_ts=now_ts, search_fn=search_fn)
        except Exception as exc:
            res = {"ok": False, "skipped": "exception", "new": 0,
                   "error": crypto.redact(str(exc))[:300]}
        results.append({"watch_id": int(watch["id"]),
                        "project_id": int(watch.get("project_id") or 0), **res})
    return results
