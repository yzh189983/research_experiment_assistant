"""第十九版 G3：文献卡片与引用闭环路由。

项目级落库 / 检索 / 导出，实验级关联。所有入口走项目 / 实验权限；
外部检索失败静默降级为空并允许手工 BibTeX，不阻塞实验链路。
"""
from flask import Blueprint, Response, g, jsonify, request

from core import db
from core.ai import dataset_search
from core.analysis import refs as refs_mod
from web.deps import own_exp_or_404, own_project_or_404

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
