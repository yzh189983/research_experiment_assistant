"""第二十版 H1：研究想法池路由。

想法是「还没决定做不做」的项目资产，不是草稿（一人一份的创建表单），
也不是结论（跑完后的沉淀）。这里只做四件事：
记录、轻量去重提示、人工评估打分（可空）、转实验时预填。

评估「让卡卡给可行性草稿」只输出风险 / 数据 / baseline 草稿并标「推断」，
不自动写分数、不自动改状态、不自动生成方案或代码。
"""
import difflib
import re

from flask import Blueprint, g, jsonify, request

from core import db
from web.deps import _fail, own_project_or_404

bp = Blueprint("ideas", __name__)

_STATUS_LABEL = {"inbox": "收件箱", "evaluating": "评估中",
                 "promoted": "已转实验", "dropped": "已放弃"}
_SCORE_KEYS = ("novelty", "feasibility", "data_ready", "cost_level")


def _project_or_404(pid, action="read"):
    """非项目成员一律 404：想法只在项目内可见，不暴露项目是否存在。"""
    from flask import abort
    project = db.get_project(pid)
    if not project or not db.get_project_role(pid):
        abort(404)
    return own_project_or_404(pid, action)


def _norm(text):
    return re.sub(r"[\s\W_]+", "", str(text or "").lower())


def _similarity(a, b):
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if na in nb or nb in na:
        return 0.85
    return difflib.SequenceMatcher(None, na, nb).ratio()


def find_similar(project_id, title, exclude_idea=0, limit=5):
    """轻量去重：只提示已有相似想法 / 结论 / 实验，不自动合并、不自动删除。"""
    title = str(title or "")
    out = {"ideas": [], "experiments": [], "conclusions": []}
    for row in db.q("SELECT id, title, status FROM research_ideas WHERE project_id=?",
                    (int(project_id),)):
        if int(row["id"]) == int(exclude_idea or 0):
            continue
        score = _similarity(title, row["title"])
        if score >= 0.7:
            out["ideas"].append({"id": int(row["id"]), "title": row["title"],
                                 "status": row["status"], "score": round(score, 2)})
    for row in db.q("SELECT id, title FROM experiments WHERE project_id=? "
                    "AND COALESCE(deleted_at,0)=0", (int(project_id),)):
        score = _similarity(title, row["title"])
        if score >= 0.7:
            out["experiments"].append({"id": int(row["id"]), "title": row["title"],
                                       "score": round(score, 2)})
    for row in db.q("SELECT id, title FROM conclusions WHERE project_id=?",
                    (int(project_id),)):
        score = _similarity(title, row["title"])
        if score >= 0.7:
            out["conclusions"].append({"id": int(row["id"]), "title": row["title"],
                                       "score": round(score, 2)})
    for key in out:
        out[key] = sorted(out[key], key=lambda x: -x["score"])[:limit]
    return out


def _idea_view(idea, with_refs=True):
    d = dict(idea or {})
    d["status_label"] = _STATUS_LABEL.get(d.get("status"), d.get("status") or "")
    scores = {k: d.get(k) for k in _SCORE_KEYS}
    d["scores"] = scores
    d["scored"] = sum(1 for v in scores.values() if v is not None)
    if with_refs:
        try:
            d["refs"] = db.list_idea_refs(d["id"])
        except Exception:
            d["refs"] = []
    return d


def _idea_or_404(iid, action="read"):
    idea = db.get_idea(iid)
    if not idea:
        return None
    _project_or_404(int(idea.get("project_id") or 0), action)
    return idea


def _clean_int(v, lo=1, hi=5):
    if v in (None, "", 0, "0"):
        return None
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise ValueError("评分需为 1–5 的整数，或留空")
    if n < lo or n > hi:
        raise ValueError("评分需在 %d–%d 之间，或留空" % (lo, hi))
    return n


@bp.get("/api/projects/<int:pid>/ideas")
def api_ideas_list(pid):
    _project_or_404(pid, "read")
    status = str(request.args.get("status") or "")
    if status and status not in _STATUS_LABEL:
        return _fail("状态不合法", 400)
    items = db.list_ideas(pid, status=status,
                          tag=request.args.get("tag") or "",
                          keyword=request.args.get("q") or "")
    groups = {k: 0 for k in _STATUS_LABEL}
    for it in items:
        groups[it.get("status") or "inbox"] = groups.get(it.get("status") or "inbox", 0) + 1
    return jsonify({"items": [_idea_view(i) for i in items],
                    "total": len(items), "groups": groups,
                    "labels": _STATUS_LABEL})


@bp.get("/api/projects/<int:pid>/ideas/duplicates")
def api_ideas_duplicates(pid):
    """录入前的查重提示。只读，不合并、不删除。"""
    _project_or_404(pid, "read")
    return jsonify(find_similar(pid, request.args.get("title") or "",
                                exclude_idea=int(request.args.get("exclude") or 0)))


@bp.post("/api/projects/<int:pid>/ideas")
def api_ideas_create(pid):
    _project_or_404(pid, "write")
    d = request.get_json(force=True) or {}
    title = str(d.get("title") or "").strip()
    if not title:
        return _fail("想法标题不能为空", 400)
    fields = {"pitch": str(d.get("pitch") or "")[:500],
              "detail": str(d.get("detail") or "")[:20000],
              "source": str(d.get("source") or "")[:1000],
              "tags": str(d.get("tags") or "")[:300],
              "status": "inbox"}
    try:
        for key in _SCORE_KEYS:
            fields[key] = _clean_int(d.get(key))
    except ValueError as exc:
        return _fail(str(exc), 400)
    iid = db.create_idea(pid, title, uid=g._auth_user["id"], **fields)
    db.add_audit(0, "idea", "录入研究想法", {"idea_id": iid, "title": title},
                 uid=g._auth_user["id"], project_id=pid)
    return jsonify({"ok": True, "idea": _idea_view(db.get_idea(iid)),
                    "duplicates": find_similar(pid, title, exclude_idea=iid)})


@bp.get("/api/ideas/<int:iid>")
def api_idea_get(iid):
    idea = _idea_or_404(iid)
    if not idea:
        return _fail("想法不存在", 404)
    return jsonify(_idea_view(idea))


@bp.put("/api/ideas/<int:iid>")
def api_idea_update(iid):
    idea = _idea_or_404(iid, "write")
    if not idea:
        return _fail("想法不存在", 404)
    d = request.get_json(force=True) or {}
    fields = {}
    for key in ("title", "pitch", "detail", "source", "tags"):
        if key in d:
            fields[key] = str(d.get(key) or "")[:20000 if key == "detail" else 1000]
    try:
        for key in _SCORE_KEYS:
            if key in d:
                fields[key] = _clean_int(d.get(key))
    except ValueError as exc:
        return _fail(str(exc), 400)
    if "status" in d:
        status = str(d.get("status") or "")
        if status not in _STATUS_LABEL:
            return _fail("状态不合法", 400)
        fields["status"] = status
    if fields.get("status") == "dropped" and not str(
            d.get("decision_note") or idea.get("decision_note") or "").strip():
        return _fail("放弃时请写一句原因（半年后回看时最有用）", 400)
    if fields.get("status") == "promoted":
        return _fail("「已转实验」只能通过转实验流程设置", 400)
    if "decision_note" in d:
        fields["decision_note"] = str(d.get("decision_note") or "")[:2000]
    db.update_idea(iid, **fields)
    db.add_audit(0, "idea", "更新研究想法",
                 {"idea_id": iid, "fields": list(fields)}, uid=g._auth_user["id"],
                 project_id=int(idea.get("project_id") or 0))
    return jsonify({"ok": True, "idea": _idea_view(db.get_idea(iid))})


@bp.post("/api/ideas/<int:iid>/status")
def api_idea_status(iid):
    idea = _idea_or_404(iid, "write")
    if not idea:
        return _fail("想法不存在", 404)
    d = request.get_json(force=True) or {}
    status = str(d.get("status") or "")
    if status not in _STATUS_LABEL or status == "promoted":
        return _fail("状态不合法", 400)
    note = str(d.get("decision_note") or "")[:2000]
    if status == "dropped" and not note.strip():
        return _fail("放弃时请写一句原因（进审计，方便半年后回看）", 400)
    db.set_idea_status(iid, status, note=note)
    db.add_audit(0, "idea", "想法状态变更",
                 {"idea_id": iid, "from": idea.get("status"), "to": status,
                  "note": note}, decision=note, uid=g._auth_user["id"],
                 project_id=int(idea.get("project_id") or 0))
    return jsonify({"ok": True, "idea": _idea_view(db.get_idea(iid))})


@bp.delete("/api/ideas/<int:iid>")
def api_idea_delete(iid):
    idea = _idea_or_404(iid, "write")
    if not idea:
        return _fail("想法不存在", 404)
    db.delete_idea(iid)
    db.add_audit(0, "idea", "删除研究想法",
                 {"idea_id": iid, "title": idea.get("title")},
                 decision="删除", uid=g._auth_user["id"],
                 project_id=int(idea.get("project_id") or 0))
    return jsonify({"ok": True})


@bp.get("/api/ideas/<int:iid>/prefill")
def api_idea_prefill(iid):
    """「转为实验」的预填：只带标题 / 正文 / 关联文献，不生成方案或代码。"""
    idea = _idea_or_404(iid)
    if not idea:
        return _fail("想法不存在", 404)
    refs = db.list_idea_refs(iid)
    title = str(idea.get("title") or "").strip()
    detail = str(idea.get("detail") or "").strip()
    pitch = str(idea.get("pitch") or "").strip()
    innovation = detail or pitch or title
    if len(innovation) < 10:
        # 创建实验要求创新点 ≥10 字：正文太短时把标题 / 一句话一起带上，
        # 别让预填完却点不了「创建实验」。
        innovation = "：".join(x for x in (title, pitch, detail) if x) or title
    if len(innovation) < 10:
        innovation = (innovation + "（来自研究想法池）").strip()
    pid = int(idea.get("project_id") or 0)
    return jsonify({
        "ok": True,
        "idea_id": int(iid),
        "project_id": pid,
        "title": idea.get("title") or "",
        "innovation": innovation[:2000],
        "note": idea.get("pitch") or "",
        "refs": [{"id": r["id"], "title": r.get("title") or "",
                  "authors": r.get("authors") or "", "year": r.get("year") or "",
                  "relation": r.get("relation") or "related"} for r in refs],
        "hint": "创建实验后请回来点「已转为实验」，把来源想法与文献一起挂上。",
    })


@bp.post("/api/ideas/<int:iid>/promote")
def api_idea_promote(iid):
    """创建实验成功后回填：状态置 promoted 并记录实验 id，文献跟着进实验。"""
    idea = _idea_or_404(iid, "write")
    if not idea:
        return _fail("想法不存在", 404)
    d = request.get_json(force=True) or {}
    try:
        eid = int(d.get("experiment_id") or 0)
    except (TypeError, ValueError):
        return _fail("experiment_id 不合法", 400)
    exp = db.get_experiment(eid) if eid else None
    if not exp or int(exp.get("project_id") or 0) != int(idea.get("project_id") or 0):
        return _fail("实验不存在或不在同一个项目里", 404)
    note = str(d.get("decision_note") or "")[:2000]
    db.set_idea_status(iid, "promoted", note=note, experiment_id=eid)
    linked = 0
    for ref in db.list_idea_refs(iid):
        rel = str(ref.get("relation") or "related")
        db.link_experiment_ref(eid, int(ref["id"]),
                               "source" if rel == "source" else
                               ("baseline" if rel == "contrast" else "related"))
        linked += 1
    db.add_audit(0, "idea", "想法转为实验",
                 {"idea_id": iid, "experiment_id": eid, "linked_refs": linked,
                  "note": note}, decision="转为实验", uid=g._auth_user["id"],
                 project_id=int(idea.get("project_id") or 0))
    db.add_audit(eid, "idea", "由研究想法转来",
                 {"idea_id": iid, "title": idea.get("title")},
                 decision="来源想法", uid=g._auth_user["id"])
    return jsonify({"ok": True, "experiment_id": eid, "linked_refs": linked,
                    "idea": _idea_view(db.get_idea(iid))})


@bp.post("/api/ideas/<int:iid>/feasibility")
def api_idea_feasibility(iid):
    """让卡卡给可行性草稿：只输出风险 / 所需数据 / 可能 baseline，标「推断」。

    不写分数、不改状态、不建实验。
    """
    idea = _idea_or_404(iid, "read")
    if not idea:
        return _fail("想法不存在", 404)
    from core import llm
    if not llm.is_configured():
        return jsonify({"ok": False, "error": "还没有配置大模型，无法生成可行性草稿",
                        "draft": "", "inferred": True}), 400
    prompt = (
        "你在帮实验室评估一个还没决定做不做的研究想法。只给判断草稿，不要下结论、不要打分。\n"
        "想法标题：%s\n一句话：%s\n正文：%s\n"
        "请按下面四段输出，每段 1–3 条，尽量具体：\n"
        "1. 主要风险（为什么可能做不出来）\n"
        "2. 需要的数据（是否公开可得、规模）\n"
        "3. 可能的 baseline（论文或现成方法）\n"
        "4. 最小可行验证（一周能做完的一步）\n"
        "开头写一行：以上为模型推断，需人工判断。" % (
            idea.get("title") or "", idea.get("pitch") or "",
            (idea.get("detail") or "")[:4000])
    )
    try:
        text = llm.chat([{"role": "user", "content": prompt}],
                        system="你是严谨的科研评审助手，只给可核对的要点，不夸大。",
                        temperature=0.4, max_tokens=1800)
    except Exception as exc:
        return jsonify({"ok": False, "error": "生成失败：%s" % str(exc)[:200],
                        "draft": "", "inferred": True}), 502
    text = (text or "").strip()
    if "模型推断" not in text:
        text = "以上为模型推断，需人工判断。\n\n" + text
    db.add_audit(0, "idea", "生成可行性草稿",
                 {"idea_id": iid, "chars": len(text)},
                 decision="仅推断，不写分数", uid=g._auth_user["id"],
                 project_id=int(idea.get("project_id") or 0))
    return jsonify({"ok": True, "draft": text, "inferred": True,
                    "note": "草稿不自动写入分数、不自动改状态；是否采纳由你判断。"})


@bp.post("/api/ideas/<int:iid>/refs")
def api_idea_refs_link(iid):
    idea = _idea_or_404(iid, "write")
    if not idea:
        return _fail("想法不存在", 404)
    d = request.get_json(force=True) or {}
    try:
        ref_id = int(d.get("ref_id") or 0)
    except (TypeError, ValueError):
        ref_id = 0
    ref = db.get_ref(ref_id) if ref_id else None
    if not ref or int(ref.get("project_id") or 0) != int(idea.get("project_id") or 0):
        return _fail("文献不存在或不在同一个项目里", 404)
    db.link_idea_ref(iid, ref_id, str(d.get("relation") or "related"))
    return jsonify({"ok": True, "idea": _idea_view(db.get_idea(iid))})


@bp.delete("/api/ideas/<int:iid>/refs/<int:ref_id>")
def api_idea_refs_unlink(iid, ref_id):
    idea = _idea_or_404(iid, "write")
    if not idea:
        return _fail("想法不存在", 404)
    db.unlink_idea_ref(iid, ref_id)
    return jsonify({"ok": True, "idea": _idea_view(db.get_idea(iid))})
