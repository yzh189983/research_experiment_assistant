"""第十九版 G3：文献卡片与引用闭环路由。

项目级落库 / 检索 / 导出，实验级关联。所有入口走项目 / 实验权限；
外部检索失败静默降级为空并允许手工 BibTeX，不阻塞实验链路。
"""
from flask import Blueprint, Response, g, jsonify, request

import config
from core import crypto, db
from core.ai import dataset_search
from core.analysis import litwatch as litwatch_mod
from core.analysis import refs as refs_mod
from web.deps import _fail, own_exp_or_404, own_project_or_404

bp = Blueprint("literature", __name__)


@bp.get("/api/projects/<int:pid>/refs")
def api_project_refs(pid):
    own_project_or_404(pid)
    keyword = (request.args.get("q") or "").strip()
    items = db.list_refs(pid, keyword=keyword)
    return jsonify({"items": items, "online": dataset_search.enabled(),
                    "counts": {"total": len(items)}})


@bp.post("/api/projects/<int:pid>/refs/search")
def api_project_refs_search(pid):
    """调现有 OpenAlex / arXiv 检索；结果不落库，一键收藏才写。"""
    own_project_or_404(pid, "read")
    d = request.get_json(force=True) or {}
    query = str(d.get("query") or "").strip()
    if not query:
        return jsonify({"error": "请填写检索关键词"}), 400
    if not dataset_search.enabled():
        return jsonify({"ok": True, "items": [], "enabled": False,
                        "message": "外部检索已关闭；可手动粘贴 BibTeX 添加"})
    try:
        items = dataset_search.search_papers(
            query, limit=int(d.get("limit") or 8),
            year_from=int(d.get("year_from") or 0) or None,
            year_to=int(d.get("year_to") or 0) or None)
    except Exception:
        items = []
    return jsonify({"ok": True, "items": items, "enabled": True})


@bp.post("/api/projects/<int:pid>/refs")
def api_project_refs_add(pid):
    """收藏：支持单条或 {items:[...]} 批量；DOI / 标题+年份去重。"""
    own_project_or_404(pid, "write")
    d = request.get_json(force=True) or {}
    raw = d.get("items") if isinstance(d.get("items"), list) else [d]
    created, merged, failed = [], [], []
    for item in raw[:50]:
        if not isinstance(item, dict):
            continue
        rid, is_new = refs_mod.add_metadata(pid, item, uid=g._auth_user["id"])
        if not rid:
            failed.append(str(item.get("title") or "")[:80])
        elif is_new:
            created.append(rid)
        else:
            merged.append(rid)
    if not created and not merged:
        return jsonify({"error": "没有可收藏的文献（标题不能为空）"}), 400
    db.add_audit(0, "ref", "收藏文献",
                 {"created": created, "merged": merged, "failed": failed},
                 uid=g._auth_user["id"], project_id=pid)
    return jsonify({"ok": True, "created": created, "merged": merged,
                    "items": db.list_refs(pid)})


@bp.post("/api/projects/<int:pid>/refs/bibtex")
def api_project_refs_bibtex(pid):
    """手贴 BibTeX（离线 / 搜不到时兜底）。"""
    own_project_or_404(pid, "write")
    d = request.get_json(force=True) or {}
    text = str(d.get("bibtex") or "").strip()
    try:
        added = refs_mod.add_from_bibtex(pid, text, uid=g._auth_user["id"])
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    db.add_audit(0, "ref", "粘贴 BibTeX 添加文献",
                 {"added": [x["id"] for x in added]},
                 uid=g._auth_user["id"], project_id=pid)
    return jsonify({"ok": True, "items": added, "refs": db.list_refs(pid)})


@bp.put("/api/projects/<int:pid>/refs/<int:rid>")
def api_project_ref_update(pid, rid):
    own_project_or_404(pid, "write")
    if not db.get_ref(rid) or int(db.get_ref(rid).get("project_id") or 0) != int(pid):
        return jsonify({"error": "文献不存在"}), 404
    d = request.get_json(force=True) or {}
    if not db.update_ref(rid, pid, d, uid=g._auth_user["id"]):
        return jsonify({"error": "没有可更新的字段"}), 400
    return jsonify({"ok": True, "item": db.get_ref(rid)})


@bp.delete("/api/projects/<int:pid>/refs/<int:rid>")
def api_project_ref_delete(pid, rid):
    own_project_or_404(pid, "write")
    ref = db.get_ref(rid)
    if not ref or int(ref.get("project_id") or 0) != int(pid):
        return jsonify({"error": "文献不存在"}), 404
    db.delete_ref(rid, pid)
    return jsonify({"ok": True})


@bp.get("/api/projects/<int:pid>/refs.bib")
def api_project_refs_bib(pid):
    own_project_or_404(pid, "read")
    body = refs_mod.to_bibtex(db.list_refs(pid, limit=500))
    return Response(body or "% 还没有文献\n", mimetype="text/plain; charset=utf-8",
                    headers={"Content-Disposition":
                             f"attachment; filename*=UTF-8''project{pid}-refs.bib"})


@bp.get("/api/experiments/<int:eid>/refs")
def api_experiment_refs(eid):
    own_exp_or_404(eid, "read")
    exp = db.get_experiment(eid) or {}
    return jsonify({"items": refs_mod.experiment_refs(eid),
                    "project_id": int(exp.get("project_id") or 0),
                    "relations": [{"value": k, "label": v} for k, v in
                                  (("source", "来源"), ("related", "相关工作"),
                                   ("baseline", "基线"))]})


@bp.post("/api/experiments/<int:eid>/refs")
def api_experiment_ref_link(eid):
    exp = own_exp_or_404(eid, "write")
    d = request.get_json(force=True) or {}
    try:
        rid = int(d.get("ref_id") or 0)
    except (TypeError, ValueError):
        rid = 0
    ref = db.get_ref(rid) if rid else None
    if not ref or int(ref.get("project_id") or 0) != int(exp.get("project_id") or 0):
        return jsonify({"error": "文献不在本项目里"}), 400
    db.link_experiment_ref(eid, rid, str(d.get("relation") or "source"),
                           uid=g._auth_user["id"])
    db.add_audit(eid, "ref", "关联参考文献",
                 {"ref_id": rid, "title": ref.get("title"),
                  "relation": d.get("relation") or "source"},
                 uid=g._auth_user["id"])
    return jsonify({"ok": True, "items": refs_mod.experiment_refs(eid)})


@bp.delete("/api/experiments/<int:eid>/refs/<int:rid>")
def api_experiment_ref_unlink(eid, rid):
    own_exp_or_404(eid, "write")
    db.unlink_experiment_ref(eid, rid)
    return jsonify({"ok": True, "items": refs_mod.experiment_refs(eid)})


@bp.get("/api/experiments/<int:eid>/refs.bib")
def api_experiment_refs_bib(eid):
    own_exp_or_404(eid, "read")
    items = refs_mod.experiment_refs(eid)
    body = refs_mod.to_bibtex(items)
    return Response(body or "% 该实验还没有关联参考文献\n",
                    mimetype="text/plain; charset=utf-8",
                    headers={"Content-Disposition":
                             f"attachment; filename*=UTF-8''experiment{eid}-refs.bib"})


# ==================== 第二十二版 J1：文献雷达 ====================

def _project_guard(pid, action="read"):
    """文献雷达只在项目内可见：非成员一律 404，不暴露项目是否存在。"""
    from flask import abort
    if not db.get_project_role(int(pid)):
        abort(404)
    return own_project_or_404(int(pid), action)


def _watch_or_404(wid, action="read"):
    watch = db.get_ref_watch(wid)
    if not watch:
        from flask import abort
        abort(404)
    _project_guard(int(watch.get("project_id") or 0), action)
    return watch


def _watch_view(w):
    out = {k: v for k, v in dict(w).items() if k not in ("seen_json", "seen")}
    out["last_error"] = crypto.redact(str(out.get("last_error") or ""))[:300] if out.get("last_error") else ""
    out["enabled"] = bool(out.get("enabled"))
    out["interval"] = out.get("interval") or "weekly"
    out["seen_count"] = len(w.get("seen") or [])
    return out


@bp.get("/api/projects/<int:pid>/watches")
def api_project_watches(pid):
    _project_guard(pid, "read")
    return jsonify({"items": [_watch_view(w) for w in db.list_ref_watches(pid)],
                    "online": dataset_search.enabled(),
                    "max_watches": litwatch_mod.MAX_WATCHES_PER_PROJECT,
                    "max_push": litwatch_mod.MAX_PUSH_PER_RUN,
                    "intervals": list(litwatch_mod.INTERVALS)})


@bp.post("/api/projects/<int:pid>/watches")
def api_project_watch_create(pid):
    _project_guard(pid, "write")
    d = request.get_json(silent=True) or {}
    query = str(d.get("query") or "").strip()
    if not query:
        return _fail("请填写检索关键词", 400)
    if len(query) > 300:
        return _fail("检索关键词过长（最多 300 字）", 400)
    interval = str(d.get("interval") or "weekly").strip().lower()
    if interval not in litwatch_mod.INTERVALS:
        return _fail("巡检频率只能是 daily 或 weekly", 400)
    try:
        year_from = int(d.get("year_from") or 0)
    except (TypeError, ValueError):
        return _fail("起始年份需为整数", 400)
    if year_from < 0 or year_from > 2100:
        return _fail("起始年份需在 0–2100 之间", 400)
    name = str(d.get("name") or "").strip()[:120] or query[:60]
    authors = str(d.get("authors") or "").strip()[:200]
    n = db.q1("SELECT COUNT(*) AS n FROM ref_watches WHERE project_id=?", (int(pid),))
    if int((n or {}).get("n") or 0) >= litwatch_mod.MAX_WATCHES_PER_PROJECT:
        return _fail("每个项目最多 %d 条文献订阅，请先停用或删除不用的订阅"
                     % litwatch_mod.MAX_WATCHES_PER_PROJECT, 400)
    wid = db.create_ref_watch(pid, g._auth_user["id"], name, query,
                              authors=authors, year_from=year_from, interval=interval)
    if not wid:
        return _fail("创建订阅失败", 500)
    db.add_audit(0, "ref", "创建文献订阅",
                 {"watch_id": int(wid), "name": name, "query": query,
                  "authors": authors, "year_from": year_from, "interval": interval},
                 uid=g._auth_user["id"], project_id=pid)
    return jsonify({"ok": True, "watch": _watch_view(db.get_ref_watch(wid)),
                    "intervals": list(litwatch_mod.INTERVALS)})


@bp.put("/api/watches/<int:wid>")
def api_watch_update(wid):
    watch = _watch_or_404(wid, "write")
    d = request.get_json(silent=True) or {}
    fields = {}
    if "name" in d:
        fields["name"] = str(d.get("name") or "").strip()[:120] or watch.get("name") or ""
    if "query" in d:
        q = str(d.get("query") or "").strip()
        if not q:
            return _fail("检索关键词不能为空", 400)
        fields["query"] = q[:300]
    if "authors" in d:
        fields["authors"] = str(d.get("authors") or "").strip()[:200]
    if "year_from" in d:
        try:
            y = int(d.get("year_from") or 0)
        except (TypeError, ValueError):
            return _fail("起始年份需为整数", 400)
        if y < 0 or y > 2100:
            return _fail("起始年份需在 0–2100 之间", 400)
        fields["year_from"] = y
    if "interval" in d:
        iv = str(d.get("interval") or "").strip().lower()
        if iv not in litwatch_mod.INTERVALS:
            return _fail("巡检频率只能是 daily 或 weekly", 400)
        fields["interval"] = iv
    if "enabled" in d:
        fields["enabled"] = 1 if d.get("enabled") else 0
    if not fields:
        return _fail("没有可更新的字段", 400)
    db.update_ref_watch(wid, **fields)
    db.add_audit(0, "ref", "更新文献订阅",
                 {"watch_id": int(wid), **fields}, uid=g._auth_user["id"],
                 project_id=int(watch["project_id"]))
    return jsonify({"ok": True, "watch": _watch_view(db.get_ref_watch(wid))})


@bp.delete("/api/watches/<int:wid>")
def api_watch_delete(wid):
    watch = _watch_or_404(wid, "write")
    db.delete_ref_watch(wid)
    db.add_audit(0, "ref", "删除文献订阅",
                 {"watch_id": int(wid), "name": watch.get("name")},
                 uid=g._auth_user["id"], project_id=int(watch["project_id"]))
    return jsonify({"ok": True})


@bp.post("/api/watches/<int:wid>/run")
def api_watch_run(wid):
    watch = _watch_or_404(wid, "write")
    if not int(watch.get("enabled") or 0):
        return _fail("订阅已关闭，开启后再检查", 400)
    with config.as_user(int(watch.get("user_id") or g._auth_user["id"])):
        res = litwatch_mod.run_watch(wid)
    db.add_audit(0, "ref", "立即检查文献订阅",
                 {"watch_id": int(wid), "new": res.get("new", 0),
                  "baseline": bool(res.get("baseline")), "error": res.get("error") or ""},
                 uid=g._auth_user["id"], project_id=int(watch["project_id"]))
    return jsonify({"ok": True, "result": {
        k: v for k, v in res.items() if k not in ("items", "candidates")},
        "watch": _watch_view(db.get_ref_watch(wid))})


@bp.get("/api/projects/<int:pid>/watch-items")
def api_project_watch_items(pid):
    _project_guard(pid, "read")
    status = str(request.args.get("status") or "new").strip().lower()
    if status not in ("new", "saved", "ignored", "all"):
        status = "new"
    wid = int(request.args.get("watch_id") or 0)
    items = db.list_ref_feed_items(pid, watch_id=wid, status=status,
                                   limit=min(200, int(request.args.get("limit") or 100)))
    watches = {int(w["id"]): w.get("name") or w.get("query") or ""
               for w in db.list_ref_watches(pid)}
    for it in items:
        it["watch_name"] = watches.get(int(it.get("watch_id") or 0), "")
        it["status_label"] = {"new": "待读", "saved": "已收藏 / 已转想法",
                              "ignored": "已忽略"}.get(it.get("status"), it.get("status"))
    return jsonify({"items": items, "status": status,
                    "counts": {s: db.q1(
                        "SELECT COUNT(*) AS n FROM ref_feed_items WHERE project_id=? AND status=?",
                        (int(pid), s))["n"] for s in ("new", "saved", "ignored")},
                    "online": dataset_search.enabled(),
                    "intervals": list(litwatch_mod.INTERVALS)})


def _feed_item_or_404(iid, action="write"):
    item = db.get_ref_feed_item(iid)
    if not item:
        from flask import abort
        abort(404)
    _project_guard(int(item.get("project_id") or 0), action)
    return item


@bp.post("/api/watch-items/<int:iid>/save")
def api_watch_item_save(iid):
    item = _feed_item_or_404(iid, "write")
    pid = int(item["project_id"])
    rid, created = refs_mod.add_metadata(pid, {
        "title": item.get("title"), "authors": item.get("authors"),
        "year": item.get("year"), "venue": item.get("venue"),
        "venue_tier": item.get("venue_tier"), "doi": item.get("doi"),
        "url": item.get("url"), "abstract": item.get("abstract")},
        uid=g._auth_user["id"])
    if not rid:
        return _fail("这篇候选缺少标题，无法收藏", 400)
    db.update_ref_feed_item(iid, "saved")
    db.add_audit(0, "ref", "文献雷达候选收藏为文献",
                 {"item_id": int(iid), "ref_id": int(rid), "created": bool(created),
                  "title": item.get("title")},
                 uid=g._auth_user["id"], project_id=pid)
    return jsonify({"ok": True, "ref_id": int(rid), "created": bool(created),
                    "item": db.get_ref_feed_item(iid)})


@bp.post("/api/watch-items/<int:iid>/idea")
def api_watch_item_idea(iid):
    item = _feed_item_or_404(iid, "write")
    pid = int(item["project_id"])
    title = str(item.get("title") or "").strip()[:300]
    if not title:
        return _fail("这篇候选缺少标题，无法转为想法", 400)
    iid_new = db.create_idea(
        pid, title, uid=g._auth_user["id"],
        pitch=str(item.get("abstract") or "")[:1200],
        detail="来源：文献雷达（%s）%s" % (
            item.get("source") or "检索", (" " + item.get("url")) if item.get("url") else ""),
        source=str(item.get("url") or "")[:300])
    db.update_ref_feed_item(iid, "saved")
    db.add_audit(0, "ref", "文献雷达候选转为想法",
                 {"item_id": int(iid), "idea_id": int(iid_new), "title": title},
                 uid=g._auth_user["id"], project_id=pid)
    return jsonify({"ok": True, "idea_id": int(iid_new),
                    "item": db.get_ref_feed_item(iid)})


@bp.post("/api/watch-items/<int:iid>/ignore")
def api_watch_item_ignore(iid):
    item = _feed_item_or_404(iid, "write")
    db.update_ref_feed_item(iid, "ignored")
    db.add_audit(0, "ref", "忽略文献雷达候选",
                 {"item_id": int(iid), "title": item.get("title")},
                 uid=g._auth_user["id"], project_id=int(item["project_id"]))
    return jsonify({"ok": True, "item": db.get_ref_feed_item(iid)})
