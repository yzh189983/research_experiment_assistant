"""第十八版实验能力扩展路由：E1 回归看护 / E2 外部导入 / E3 人工评估 / E4 指标字典。

E5 环境体检在 `web/runs.py`（与启动同一条链路），E6 Slurm 在主机与执行/监控链路。
"""
import json
import time

from flask import Blueprint, g, jsonify, request

from core import db
from core.analysis import metric_defs
from core.execution import envcheck  # noqa: F401  （保持路由模块与体检同层加载）
from core.integration import importers
from core.social import humaneval
from web.deps import _csv_response, own_exp_or_404, own_project_or_404

bp = Blueprint("capabilities", __name__)


def _json():
    return request.get_json(force=True, silent=True) or {}


# ==================== E4 指标字典 ====================

def _metric_def_payload(row):
    return {
        "id": row.get("id"), "project_id": row.get("project_id"),
        "experiment_id": row.get("experiment_id"),
        "name": row.get("name"), "aliases": row.get("aliases") or [],
        "unit": row.get("unit") or "", "direction": row.get("direction") or "",
        "agg": row.get("agg") or "", "decimals": row.get("decimals") or 0,
        "description": row.get("description") or "",
    }


def _save_metric_def(pid, eid=0):
    d = _json()
    name = str(d.get("name") or "").strip()
    if not name:
        return jsonify({"error": "请填写指标名"}), 400
    aliases = d.get("aliases")
    if isinstance(aliases, str):
        aliases = metric_defs.parse_aliases(aliases)
    try:
        did = db.save_metric_def(
            pid, name, experiment_id=eid,
            aliases=aliases or d.get("aliases_json") or [],
            unit=d.get("unit") or "", direction=d.get("direction") or "",
            agg=d.get("agg") or "", decimals=d.get("decimals") or 0,
            description=d.get("description") or "")
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    metric_defs.invalidate(pid, eid)
    metric_defs.invalidate(pid, 0)
    row = db.get_metric_def(did) if did else None
    return jsonify({"ok": bool(did), "item": _metric_def_payload(row) if row else None})


@bp.get("/api/projects/<int:pid>/metric-defs")
def api_project_metric_defs(pid):
    own_project_or_404(pid, "read")
    rows = db.list_metric_defs(pid)
    return jsonify({"items": [_metric_def_payload(r) for r in rows],
                    "suggestions": metric_defs.BUILTIN_SUGGESTIONS})


@bp.post("/api/projects/<int:pid>/metric-defs")
def api_project_metric_def_save(pid):
    own_project_or_404(pid, "write")
    return _save_metric_def(pid)


@bp.delete("/api/projects/<int:pid>/metric-defs/<int:did>")
def api_project_metric_def_delete(pid, did):
    own_project_or_404(pid, "write")
    row = db.get_metric_def(did)
    if not row or int(row.get("project_id") or 0) != pid:
        return jsonify({"error": "指标定义不存在"}), 404
    ok = db.delete_metric_def(did)
    metric_defs.invalidate(pid)
    return jsonify({"ok": ok})


@bp.get("/api/experiments/<int:eid>/metric-defs")
def api_exp_metric_defs(eid):
    own_exp_or_404(eid, "read")
    exp = db.get_experiment(eid)
    pid = exp.get("project_id") or 0
    rows = db.list_metric_defs(pid, experiment_id=eid)
    return jsonify({"items": [_metric_def_payload(r) for r in rows],
                    "project_id": pid,
                    "suggestions": metric_defs.BUILTIN_SUGGESTIONS})


@bp.post("/api/experiments/<int:eid>/metric-defs")
def api_exp_metric_def_save(eid):
    own_exp_or_404(eid, "write")
    exp = db.get_experiment(eid)
    return _save_metric_def(exp.get("project_id") or 0, eid)


@bp.delete("/api/experiments/<int:eid>/metric-defs/<int:did>")
def api_exp_metric_def_delete(eid, did):
    own_exp_or_404(eid, "write")
    exp = db.get_experiment(eid)
    row = db.get_metric_def(did)
    if not row or int(row.get("project_id") or 0) != int(exp.get("project_id") or 0):
        return jsonify({"error": "指标定义不存在"}), 404
    if row.get("experiment_id") not in (0, eid):
        return jsonify({"error": "指标定义不属于这个实验"}), 404
    ok = db.delete_metric_def(did)
    metric_defs.invalidate(exp.get("project_id") or 0, eid)
    metric_defs.invalidate(exp.get("project_id") or 0, 0)
    return jsonify({"ok": ok})


# ==================== E1 回归看护 ====================

@bp.get("/api/experiments/<int:eid>/regression-watch")
def api_regression_watch(eid):
    own_exp_or_404(eid, "read")
    exp = db.get_experiment(eid)
    watch = db.get_regression_watch(eid)
    baseline = db.get_run(int((watch or {}).get("baseline_run_id") or 0)) if \
        (watch or {}).get("baseline_run_id") else None
    runs = db.q("SELECT id,status,started_at,finished_at,tag FROM runs "
                "WHERE experiment_id=? AND tag='回归' ORDER BY id DESC LIMIT 10", (eid,))
    return jsonify({
        "watch": watch,
        "baseline": _run_brief(baseline),
        "finished_runs": [_run_brief(r) for r in db.q(
            "SELECT id,status,started_at,finished_at,tag FROM runs "
            "WHERE experiment_id=? AND status='finished' ORDER BY id DESC LIMIT 30",
            (eid,))],
        "regression_runs": [dict(r) for r in runs],
        "experiment": {"id": eid, "title": exp.get("title")},
    })


def _run_brief(run):
    if not run:
        return None
    d = dict(run)
    return {"id": d.get("id"), "status": d.get("status"),
            "started_at": d.get("started_at"), "finished_at": d.get("finished_at"),
            "tag": d.get("tag") or ""}


@bp.post("/api/experiments/<int:eid>/regression-watch")
def api_regression_watch_save(eid):
    exp = own_exp_or_404(eid, "write")
    d = _json()
    watch = db.get_regression_watch(eid)
    enabled = bool(d.get("enabled", (watch or {}).get("enabled")))
    cadence = "daily" if str(d.get("cadence") or (watch or {}).get("cadence")
                             or "weekly") == "daily" else "weekly"
    baseline_id = d.get("baseline_run_id", (watch or {}).get("baseline_run_id") or 0)
    try:
        baseline_id = int(baseline_id or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "基线 run 参数不合法"}), 400
    if baseline_id:
        base = db.get_run(baseline_id)
        if not base or int(base.get("experiment_id") or 0) != eid:
            return jsonify({"error": "基线 run 不属于这个实验"}), 400
        if str(base.get("status")) != "finished":
            return jsonify({"error": "基线必须是已结束（finished）的 run"}), 400
    elif enabled:
        latest = db.latest_run(eid)
        if latest and str(latest.get("status")) == "finished":
            baseline_id = latest["id"]
        else:
            return jsonify({"error": "请先选一次已结束的 run 作为回归基线"}), 400
    tolerance = d.get("tolerance")
    if tolerance is None:
        tolerance = (watch or {}).get("tolerance") or {}
    if not isinstance(tolerance, dict):
        try:
            tolerance = json.loads(str(d.get("tolerance") or "{}"))
        except Exception:
            tolerance = {}
    if d.get("run_now"):
        enabled = True          # 「立即跑一次」本身就意味着开启
    fields = {"enabled": enabled, "cadence": cadence,
              "baseline_run_id": baseline_id, "tolerance": tolerance}
    if enabled:
        now = time.time()
        interval = 86400.0 if cadence == "daily" else 7 * 86400.0
        current_next = float((watch or {}).get("next_run_at") or 0)
        if d.get("run_now"):
            fields["next_run_at"] = now
        elif not (watch or {}).get("enabled") or current_next <= 0:
            fields["next_run_at"] = now + interval
        else:
            fields["next_run_at"] = current_next
    fields["next_reason"] = ""
    saved = db.upsert_regression_watch(eid, **fields)
    return jsonify({"ok": bool(saved), "watch": saved,
                    "experiment": {"id": eid, "title": exp.get("title")}})


# ==================== E2 外部实验导入 ====================

def _import_payload():
    """兼容 multipart 文件上传与 JSON 文本两种提交方式。"""
    f = request.files.get("file")
    if f is not None:
        source = request.form.get("source") or "auto"
        filename = f.filename or "upload.csv"
        return source, filename, f.read(), None, {}
    d = _json()
    source = d.get("source") or "auto"
    filename = str(d.get("filename") or "import.csv")
    text = d.get("text") or d.get("content") or ""
    return source, filename, text.encode("utf-8") if isinstance(text, str) else text, \
        text if isinstance(text, str) else None, d.get("mapping") or {}


@bp.get("/api/imports/sources")
def api_import_sources():
    return jsonify({"sources": importers.sources(),
                    "hint": "先用 CSV 兜底；TensorBoard / W&B / MLflow 是可选项。"})


@bp.post("/api/experiments/<int:eid>/import/preview")
def api_import_preview(eid):
    own_exp_or_404(eid, "write")
    source, filename, data, text, mapping = _import_payload()
    try:
        parsed = importers.parse(source, filename, data, text=text, mapping=mapping)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    runs = parsed["runs"]
    first = runs[0]
    sample = first["metrics"][:20]
    existing = []
    for draft in runs[:20]:
        try:
            meta = json.loads(draft.get("external_json") or "{}")
        except Exception:
            meta = {}
        hit = db.find_imported_run(meta.get("source") or source,
                                   draft["external_id"])
        if hit:
            existing.append({"external_id": draft["external_id"],
                             "run_id": hit["id"]})
    return jsonify({
        "ok": True, "format": parsed.get("format"), "warnings": parsed.get("warnings") or [],
        "run_count": len(runs), "metric_count": sum(len(r["metrics"]) for r in runs),
        "sample": sample, "runs": [{"external_id": r["external_id"],
                                    "metric_count": len(r["metrics"])} for r in runs[:30]],
        "existing": existing,
    })


@bp.post("/api/experiments/<int:eid>/import")
def api_import_commit(eid):
    exp = own_exp_or_404(eid, "write")
    source, filename, data, text, mapping = _import_payload()
    try:
        parsed = importers.parse(source, filename, data, text=text, mapping=mapping)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    created, duplicated, failed = [], [], []
    for draft in parsed["runs"]:
        ext = draft["external_id"]
        try:
            meta = json.loads(draft.get("external_json") or "{}")
        except Exception:
            meta = {}
        src = str(meta.get("source") or source or "csv")
        old = db.find_imported_run(src, ext)
        if old:
            duplicated.append({"external_id": ext, "run_id": old["id"],
                               "experiment_id": old.get("experiment_id")})
            continue
        try:
            rid = db.create_imported_run(
                eid, src, ext, external_json=draft.get("external_json"),
                metrics=[(m["name"], m["value"], m["step"]) for m in draft["metrics"]],
                params=draft.get("params"), dataset=draft.get("dataset"),
                env=draft.get("env"), summary=draft.get("summary"),
                started_at=draft.get("started_at"), finished_at=draft.get("finished_at"))
            created.append({"external_id": ext, "run_id": rid})
        except Exception as exc:
            failed.append({"external_id": ext, "error": str(exc)[:200]})
    if created:
        db.add_audit(eid, "import", "导入外部运行",
                     {"source": source, "filename": filename,
                      "created": created, "duplicated": duplicated},
                     decision="导入")
    return jsonify({"ok": bool(created), "created": created,
                    "duplicated": duplicated, "failed": failed,
                    "experiment": {"id": eid, "title": exp.get("title")}})


@bp.get("/api/experiments/<int:eid>/imports")
def api_imports(eid):
    own_exp_or_404(eid, "read")
    runs = db.list_imported_runs(eid)
    out = []
    for run in runs:
        try:
            meta = json.loads(run.get("external_json") or "{}")
        except Exception:
            meta = {}
        out.append({"run_id": run["id"], "source": run.get("source"),
                    "external_id": run.get("external_id"),
                    "name": meta.get("filename") or run.get("external_id"),
                    "imported_at": meta.get("imported_at"),
                    "metric_count": db.q1(
                        "SELECT COUNT(*) AS n FROM metrics WHERE run_id=?",
                        (run["id"],))["n"],
                    "status": run.get("status")})
    return jsonify({"items": out})


# ==================== E3 人工评估 ====================

def _items_from_request(eid, d):
    items = d.get("items")
    if isinstance(items, list) and items:
        out = []
        for pos, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            out.append({"run_id": item.get("run_id") or 0,
                        "payload": item.get("payload") or "",
                        "arm": item.get("arm") or "",
                        "position": item.get("position", pos)})
        return out
    run_ids = [int(x) for x in (d.get("run_ids") or []) if str(x).isdigit()]
    if not run_ids:
        return []
    return humaneval.build_items_from_runs(run_ids, ab=bool(d.get("ab")))


@bp.get("/api/experiments/<int:eid>/eval-tasks")
def api_eval_tasks(eid):
    own_exp_or_404(eid, "read")
    tasks = db.list_eval_tasks(eid)
    out = []
    for task in tasks:
        out.append({
            "id": task["id"], "title": task["title"], "blind": task["blind"],
            "status": task["status"], "rubric": task["rubric"],
            "item_count": task.get("item_count"),
            "assignment_count": task.get("assignment_count"),
            "done_count": task.get("done_count"),
            "my_pending": task.get("my_pending"),
            "is_creator": task.get("is_creator"),
            "created_at": task.get("created_at"),
        })
    return jsonify({"items": out})


@bp.post("/api/experiments/<int:eid>/eval-tasks")
def api_eval_task_create(eid):
    exp = own_exp_or_404(eid, "write")
    d = _json()
    rubric = humaneval.clean_rubric(d.get("rubric"))
    items = _items_from_request(eid, d)
    if not items:
        return jsonify({"error": "请至少选一个 run 或提供待评文本"}), 400
    tid = db.create_eval_task(
        eid, str(d.get("title") or "人工评估"), rubric=rubric,
        blind=bool(d.get("blind", True)), items=items)
    if not tid:
        return jsonify({"error": "创建评估任务失败"}), 400
    rater_ids = [int(x) for x in (d.get("rater_ids") or []) if str(x).isdigit()]
    if not rater_ids:
        rater_ids = [uid for uid in db.project_member_ids(exp.get("project_id") or 0)
                     if uid != g._auth_user["id"]]
    added = 0
    message = ""
    if rater_ids:
        added, message = db.assign_eval_raters(tid, rater_ids)
    return jsonify({"ok": True, "task_id": tid, "assigned": added,
                    "warning": message})


@bp.get("/api/eval-tasks/<int:tid>")
def api_eval_task(tid):
    task = db.get_eval_task(tid)
    if not task:
        return jsonify({"error": "任务不存在或无权访问"}), 404
    payload = humaneval.task_payload(tid)
    mine = db.list_my_eval_assignments(tid, g._auth_user["id"])
    creator = int(task.get("user_id") or 0) == int(g._auth_user["id"])
    if task.get("blind") and not creator:
        for a in mine:
            a.pop("run_id", None)
            a.pop("arm", None)
    stats = payload.get("stats") if payload else None
    if stats is None and creator:
        stats = humaneval.compute(tid)      # 创建者看进度与一致性，但不能改分
    return jsonify({"task": payload["task"] if payload else task,
                    "rubric": payload["rubric"] if payload else task["rubric"],
                    "items": payload["items"] if payload else [],
                    "stats": stats,
                    "mine": mine,
                    "is_creator": bool(task.get("is_creator")),
                    "assignments": db.list_eval_assignments(tid)
                    if int(task.get("user_id") or 0) == int(g._auth_user["id"]) else [],
                    })


@bp.get("/api/eval-tasks/<int:tid>/results")
def api_eval_results(tid):
    task = db.get_eval_task(tid)
    if not task:
        return jsonify({"error": "任务不存在或无权访问"}), 404
    payload = humaneval.task_payload(tid)
    if payload and not payload.get("revealed") and \
            int(task.get("user_id") or 0) != int(g._auth_user["id"]):
        return jsonify({"error": "盲评还没评完，结果暂不揭晓"}), 403
    return jsonify({"task": task, "stats": humaneval.compute(tid)})


@bp.post("/api/eval-tasks/<int:tid>/assign")
def api_eval_assign(tid):
    d = _json()
    rater_ids = [int(x) for x in (d.get("rater_ids") or []) if str(x).isdigit()]
    if not rater_ids:
        return jsonify({"error": "请选择评者"}), 400
    added, message = db.assign_eval_raters(tid, rater_ids)
    if not added and message:
        return jsonify({"error": message}), 400
    return jsonify({"ok": True, "assigned": added, "warning": message})


@bp.get("/api/eval-tasks/<int:tid>/my-assignments")
def api_eval_my_assignments(tid):
    task = db.get_eval_task(tid)
    if not task:
        return jsonify({"error": "任务不存在或无权访问"}), 404
    payload = humaneval.task_payload(tid)
    mine = db.list_my_eval_assignments(tid, g._auth_user["id"])
    if task.get("blind") and int(task.get("user_id") or 0) != int(g._auth_user["id"]):
        for a in mine:
            a.pop("run_id", None)
            a.pop("arm", None)
    return jsonify({"task": payload["task"], "rubric": payload["rubric"],
                    "items": {str(i["id"]): i for i in payload["items"]},
                    "mine": mine})


@bp.post("/api/eval-assignments/<int:aid>/rating")
def api_eval_rating(aid):
    d = _json()
    ok, message = db.submit_eval_rating(
        aid, g._auth_user["id"], scores=d.get("scores") or {},
        comment=d.get("comment") or "")
    if not ok:
        return jsonify({"error": message}), 400
    return jsonify({"ok": True})


@bp.get("/api/eval-tasks/<int:tid>/ratings.csv")
def api_eval_ratings_csv(tid):
    """E3：评分表导出 CSV（仅任务创建者 / 实验 owner）。"""
    task = db.get_eval_task(tid)
    if not task:
        return jsonify({"error": "任务不存在或无权访问"}), 404
    exp = db.get_experiment(task["experiment_id"])
    role = db.experiment_role(exp) if exp else ""
    if int(task.get("user_id") or 0) != int(g._auth_user["id"]) and role != "owner":
        return jsonify({"error": "只有任务创建者或实验 owner 可以导出评分表"}), 403
    rows = []
    for a in db.list_eval_assignments(tid):
        scores = a.get("scores") or {}
        rows.append([a["rater_name"], a["item_id"], a.get("run_id") or "",
                     a.get("arm") or "", a["status"],
                     json.dumps(scores, ensure_ascii=False) if scores else "",
                     a.get("comment") or "",
                     time.strftime("%Y-%m-%d %H:%M:%S",
                                   time.localtime(a["submitted_at"]))
                     if a.get("submitted_at") else ""])
    return _csv_response(["评者", "题目", "run", "臂", "状态", "分数", "备注", "提交时间"],
                         rows, "eval-task-%s.csv" % tid)


@bp.post("/api/eval-tasks/<int:tid>/close")
def api_eval_close(tid):
    d = _json()
    ok = db.close_eval_task(tid, closed=bool(d.get("closed", True)))
    if not ok:
        return jsonify({"error": "只有任务创建者可以关闭任务"}), 403
    return jsonify({"ok": True})


@bp.delete("/api/eval-tasks/<int:tid>")
def api_eval_delete(tid):
    ok = db.delete_eval_task(tid)
    if not ok:
        return jsonify({"error": "只有任务创建者可以删除任务"}), 403
    return jsonify({"ok": True})
