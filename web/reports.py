"""检索 / 指标 / 报告导出路由：/api/search、/api/experiments/<eid>/metrics*、report.*。

从 app.py 拆出的第四批。CSV/PDF/DOCX 生成都委托给 core.report，这里只负责
按 HTTP 语义选响应类型、抓取数据、设置下载文件名。
"""

import json
import time

from flask import Blueprint, Response, abort, jsonify, request

from core import auth, db, report
from core.integration import cloud_docs
from web.deps import (_csv_response, _csv_text, _fail, own_exp_or_404,
                      own_run_or_404)

bp = Blueprint("reports", __name__)


@bp.get("/api/cloud-docs")
def api_cloud_docs_status():
    """云文档平台配置状态（敏感字段一律掩码）。"""
    return jsonify({"providers": cloud_docs.status(uid=auth.current_user()["id"])})


@bp.post("/api/cloud-docs")
def api_cloud_docs_save():
    d = request.get_json(force=True) or {}
    try:
        providers = cloud_docs.save_config(auth.current_user()["id"], d)
    except cloud_docs.CloudDocError as e:
        return _fail(str(e), 400)
    return jsonify({"ok": True, "providers": providers})


@bp.post("/api/cloud-docs/test")
def api_cloud_docs_test():
    d = request.get_json(force=True) or {}
    provider = str(d.get("provider") or "").strip()
    try:
        message = cloud_docs.test(provider, uid=auth.current_user()["id"])
    except cloud_docs.CloudDocError as e:
        return _fail(str(e), 400)
    return jsonify({"ok": True, "message": message})


@bp.post("/api/experiments/<int:eid>/export/cloud")
def api_export_cloud_doc(eid):
    """把实验报告发布到指定平台，返回可打开的文档链接。"""
    own_exp_or_404(eid, "read")
    d = request.get_json(force=True) or {}
    provider = str(d.get("provider") or "").strip()
    try:
        result = cloud_docs.publish(eid, provider, uid=auth.current_user()["id"])
    except cloud_docs.CloudDocError as e:
        return _fail(str(e), 400)
    return jsonify({"ok": True, **result})


@bp.get("/api/experiments/<int:eid>/energy")
def api_experiment_energy(eid):
    """J5：算力账（GPU 时 / kWh 实测或估算 / 成本 / 可选碳排）。只读。"""
    exp = own_exp_or_404(eid, "read")
    from core.analysis import energy as energy_mod
    return jsonify(energy_mod.experiment_energy(eid, uid=exp.get("user_id")))


@bp.get("/api/experiments/<int:eid>/metrics")
def api_metrics(eid):
    own_exp_or_404(eid, "read")
    run_id = request.args.get("run_id", type=int)
    if not run_id:
        r = db.latest_run(eid)
        run_id = r["id"] if r else None
    if not run_id:
        return jsonify({"run_id": None, "series": {}})
    # 防越权：指定的 run 必须属于本实验（也就属于当前用户）
    if not any(x["id"] == run_id for x in db.list_runs(eid)):
        abort(404)
    return jsonify({"run_id": run_id, "series": db.metrics_series(run_id)})


@bp.get("/api/experiments/<int:eid>/report.md")
def api_report_md(eid):
    own_exp_or_404(eid, "read")
    data = _report_or_404(eid)
    body = report.markdown(data)
    resp = Response(body, mimetype="text/markdown; charset=utf-8")
    resp.headers["Content-Disposition"] = (
        f"attachment; filename*=UTF-8''report_exp{eid}.md")
    return resp


@bp.get("/api/experiments/<int:eid>/report.docx")
def api_report_docx(eid):
    own_exp_or_404(eid, "read")
    data = _report_or_404(eid)
    try:
        content = report.docx_bytes(data)
    except ImportError:
        return jsonify({"error": "服务器未安装 python-docx，无法导出 Word；请导出 Markdown 或打印 PDF"}), 501
    resp = Response(content, mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    resp.headers["Content-Disposition"] = (
        f"attachment; filename*=UTF-8''report_exp{eid}.docx")
    return resp


@bp.get("/api/experiments/<int:eid>/report.tex")
def api_report_tex(eid):
    own_exp_or_404(eid, "read")
    data = _report_or_404(eid)
    from core.analysis import report_tex
    style = (request.args.get("style") or "neurips").lower()
    body = report_tex.latex_bytes(data, style)
    db.add_audit(eid, "report", "导出 LaTeX 报告",
                 {"style": style, "bytes": len(body)}, decision="已导出")
    resp = Response(body, mimetype="application/x-tex; charset=utf-8")
    resp.headers["Content-Disposition"] = (
        f"attachment; filename*=UTF-8''report_exp{eid}_{style}.tex")
    return resp


@bp.get("/api/experiments/<int:eid>/report.pdf")
def api_report_pdf(eid):
    own_exp_or_404(eid, "read")
    data = _report_or_404(eid)
    from core.analysis import report_tex
    style = (request.args.get("style") or "neurips").lower()
    blob = report_tex.pdf_bytes(data, style)
    if not blob:
        return _fail("服务器没有可用的 pandoc + TeX 引擎，请下载 .tex 后本地编译"
                     "（xelatex main.tex）", 501)
    db.add_audit(eid, "report", "导出 PDF 报告",
                 {"style": style, "bytes": len(blob)}, decision="已导出")
    resp = Response(blob, mimetype="application/pdf")
    resp.headers["Content-Disposition"] = (
        f"attachment; filename*=UTF-8''report_exp{eid}_{style}.pdf")
    return resp


@bp.get("/api/experiments/<int:eid>/report/print")
def api_report_print_data(eid):
    """打印页用的结构化数据（含核验/审计/复现配置）。"""
    own_exp_or_404(eid, "read")
    return jsonify(_report_or_404(eid))


@bp.get("/api/env-snapshots/<int:sid>/export")
def api_env_snapshot_export(sid):
    """导出 requirements.txt / environment.yml / 原始文本。"""
    u = auth.current_user()
    snap = db.get_env_snapshot(sid, u["id"])
    if not snap:
        abort(404)
    fmt = (request.args.get("format") or "requirements").lower()
    if fmt in ("yml", "yaml", "conda"):
        body = (snap.get("conda_list") or "").strip() + "\n"
        if not body.strip():
            body = "# 该主机没有 conda，或采集时 conda list 不可用\n"
        name = f"environment-{sid}.yml"
        mime = "text/yaml"
        if not body.startswith("name:") and not body.startswith("channels:"):
            body = "# conda list --export\n" + body
    elif fmt in ("txt", "raw"):
        body = "\n".join(x for x in [
            f"# 环境快照 #{sid}  {snap.get('label') or ''}",
            f"# 采集时间：{time.strftime('%Y-%m-%d %H:%M', time.localtime(snap.get('created_at') or 0))}",
            f"# Python：{snap.get('python_version') or '未知'}",
            f"# CUDA/驱动：{snap.get('cuda_info') or '未知'}",
            f"# 系统：{snap.get('os_info') or '未知'}",
            "", "## pip freeze", (snap.get("pip_freeze") or "").strip(),
            "", "## conda list --export", (snap.get("conda_list") or "").strip(),
        ] if x is not None) + "\n"
        name = f"env-snapshot-{sid}.txt"
        mime = "text/plain"
    else:
        body = (snap.get("pip_freeze") or "").strip() + "\n"
        name = f"requirements-{sid}.txt"
        mime = "text/plain"
    return Response(body, mimetype=mime, headers={
        "Content-Disposition": f"attachment; filename=\"{name}\""})


@bp.get("/api/runs/<int:rid>/metrics.csv")
def api_run_metrics_csv(rid):
    """单个 run 的指标长表（一行一个指标点）。"""
    run = own_run_or_404(rid)
    rows = db.metrics_long(int(run["experiment_id"]), run_id=int(rid))
    body = [[r["run_id"], r["metric"], r["step"], r["value"], r["ts"]] for r in rows]
    return _csv_response(["run_id", "metric", "step", "value", "ts"], body,
                         "run-%d-metrics.csv" % int(rid))


@bp.get("/api/experiments/<int:eid>/metrics-wide.csv")
def api_exp_metrics_wide_csv(eid):
    """宽表：每个 step 一行，指标名做列；metrics=a,b 可只导出指定指标。"""
    own_exp_or_404(eid, "read")
    names = [x.strip() for x in (request.args.get("metrics") or "").split(",") if x.strip()]
    run_id = request.args.get("run_id", type=int)
    if run_id and run_id not in [int(r["id"]) for r in db.experiment_runs(eid)]:
        abort(404)
    header, body = db.metrics_wide(eid, metrics=names, run_id=run_id)
    return _csv_response(header, body, "exp-%d-metrics-wide.csv" % int(eid))


@bp.get("/api/experiments/<int:eid>/metrics.zip")
def api_exp_metrics_zip(eid):
    """全实验打包：每个 run 一份长表 CSV + 一份汇总宽表 + README。"""
    import io
    import zipfile
    own_exp_or_404(eid, "read")
    buf = io.BytesIO()
    header = ["run_id", "metric", "step", "value", "ts"]
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for run in db.experiment_runs(eid):
            rows = db.metrics_long(eid, run_id=int(run["id"]))
            if not rows:
                continue
            body = [[r["run_id"], r["metric"], r["step"], r["value"], r["ts"]] for r in rows]
            zf.writestr("run-%d.csv" % int(run["id"]), _csv_text(header, body))
        wide_header, wide_body = db.metrics_wide(eid)
        if wide_body:
            zf.writestr("all-runs-wide.csv", _csv_text(wide_header, wide_body))
        zf.writestr("README.txt",
                    "rekit 指标导出\n实验 #%d\n导出时间：%s\n"
                    "run-*.csv 为长表（一行一个指标点），all-runs-wide.csv 为宽表"
                    "（每 step 一行，多 run 时列名带 #runid）。\n"
                    % (int(eid), time.strftime("%Y-%m-%d %H:%M:%S")))
    resp = Response(buf.getvalue(), mimetype="application/zip")
    resp.headers["Content-Disposition"] = 'attachment; filename="exp-%d-metrics.zip"' % int(eid)
    return resp


@bp.get("/api/search")
def api_global_search():
    """一次查实验 / 项目 / 结论 / run，前端按 ⌘K 浮层展示。

    R5：支持 `offset`、`type`（只看某一类）与 `with_total`（返回每类命中总数，
    供浮层「查看全部 N 条」与结果页分页使用）。
    """
    user = auth.current_user()
    if not user:
        return jsonify({"q": "", "items": [], "counts": {}})
    keyword = (request.args.get("q") or "").strip()
    try:
        limit = max(1, min(20, int(request.args.get("limit") or 6)))
    except (TypeError, ValueError):
        limit = 6
    try:
        offset = max(0, int(request.args.get("offset") or 0))
    except (TypeError, ValueError):
        offset = 0
    typ = (request.args.get("type") or "").strip()
    if typ not in ("", "experiment", "project", "conclusion", "run",
                   "host", "dataset", "idea", "ref"):
        typ = ""
    if not keyword:
        # 空串不报错，给最近的实验，方便直接回车进入
        recent = db.list_experiments(uid=user["id"], limit=limit)
        items = [{"type": "experiment", "icon": "🧪", "id": r["id"], "title": r["title"],
                  "sub": r["project_name"] or ("状态 " + str(r["status"])),
                  "href": "/exp/%d" % r["id"]} for r in recent]
        return jsonify({"q": "", "items": items, "counts": {"experiments": len(items)}})
    data = db.search_all(uid=user["id"], keyword=keyword, limit=limit, offset=offset)
    if typ:
        data = {k: (v if k == typ + "s" else []) for k, v in data.items()}
    items = []
    for x in data["experiments"]:
        items.append({"type": "experiment", "icon": "🧪", "id": x["id"],
                      "title": x["title"],
                      "sub": x["project_name"] or ("状态 " + str(x["status"])),
                      "href": "/exp/%d" % x["id"]})
    for x in data["projects"]:
        items.append({"type": "project", "icon": "📁", "id": x["id"],
                      "title": x["name"], "sub": (x["description"] or "")[:60],
                      "href": "/project/%d" % x["id"]})
    for x in data["conclusions"]:
        items.append({"type": "conclusion", "icon": "💡", "id": x["id"],
                      "title": x["title"], "sub": x["exp_title"],
                      "href": "/exp/%d" % x["experiment_id"]})
    for x in data["runs"]:
        items.append({"type": "run", "icon": "▶", "id": x["id"],
                      "title": "run #%d" % x["id"], "sub": x["exp_title"] or "",
                      "href": "/exp/%d" % x["experiment_id"]})
    # F2：新四类排在旧四类之后，结构保持 {type, icon, id, title, sub, href}
    for x in data["hosts"]:
        items.append({"type": "host", "icon": "🖥", "id": x["id"],
                      "title": x["name"] or x["host"], "sub": x.get("host") or "",
                      "href": "/hosts"})
    for x in data["datasets"]:
        sub = " · ".join(v for v in (x.get("project_name"), x.get("version"),
                                     (x.get("paper") or "")[:60]) if v)
        items.append({"type": "dataset", "icon": "🗃", "id": x["id"],
                      "title": x["name"], "sub": sub,
                      "href": "/project/%d?tab=datasets" % x["project_id"]})
    for x in data["ideas"]:
        sub = " · ".join(v for v in (x.get("project_name"),
                                     (x.get("pitch") or "")[:60],
                                     x.get("status")) if v)
        items.append({"type": "idea", "icon": "🌱", "id": x["id"],
                      "title": x["title"], "sub": sub,
                      "href": "/project/%d?tab=ideas" % x["project_id"]})
    for x in data["refs"]:
        sub = " · ".join(v for v in ((x.get("authors") or "")[:60], x.get("venue"),
                                     str(x.get("year") or "")) if v)
        items.append({"type": "ref", "icon": "📚", "id": x["id"],
                      "title": x["title"], "sub": sub,
                      "href": "/project/%d?tab=refs" % x["project_id"]})
    payload = {"q": keyword, "items": items,
               "counts": {k: len(v) for k, v in data.items()}}
    if request.args.get("with_total") in ("1", "true", "yes"):
        payload["totals"] = db.search_counts(uid=user["id"], keyword=keyword)
    return jsonify(payload)


def _report_or_404(eid):
    data = report.build(eid)
    if data is None:
        abort(404)
    return data


def _json_or_empty(raw):
    try:
        return json.loads(raw or "") or {}
    except Exception:
        return {}


@bp.get("/api/experiments/<int:eid>/runs.csv")
def api_exp_runs_csv(eid):
    """附录：run 明细表 —— 一行一个 run，给表格软件做二次分析。

    列固定为：run 号 / 状态 / 耗时 / 种子 / 参数 / 判据 / 结论 / 花费 / 产物数 / commit。
    参数取实验级 parameters_json（所有 run 共享同一套自变量），
    seed 取 `env_json.seed`（没有就留空，不猜）。
    """
    own_exp_or_404(eid, "read")
    exp = db.get_experiment(eid) or {}
    params = _json_or_empty(exp.get("parameters_json"))
    costs = {int(x["run_id"]): x for x in
             (db.experiment_gpu_cost(eid) or {}).get("runs", [])}
    arts = {}
    for a in db.list_artifacts(eid, limit=20000):
        rid = int(a.get("run_id") or 0)
        arts[rid] = arts.get(rid, 0) + 1

    header = ["run_id", "status", "exit_code", "started_at", "finished_at",
              "duration_min", "seed", "params", "criteria", "verdict",
              "gpu_hours", "cost", "artifacts", "git_sha"]
    body = []
    for r in sorted(db.list_runs(eid), key=lambda x: int(x["id"])):
        env = _json_or_empty(r.get("env_json"))
        summ = _json_or_empty(r.get("summary_json"))
        crit = ((summ.get("verification") or {}).get("criteria") or {})
        dur = summ.get("duration")
        if not dur and r.get("started_at") and r.get("finished_at"):
            dur = float(r["finished_at"]) - float(r["started_at"])
        cost = costs.get(int(r["id"])) or {}
        body.append([
            int(r["id"]), r.get("status") or "", r.get("exit_code") or "",
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["started_at"]))
            if r.get("started_at") else "",
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["finished_at"]))
            if r.get("finished_at") else "",
            round(float(dur) / 60.0, 2) if dur else "",
            env.get("seed", ""),
            json.dumps(params, ensure_ascii=False) if params else "",
            crit.get("summary") or ("" if not crit else
                                    ("通过" if not crit.get("failed") else
                                     "未通过：" + ", ".join(map(str, crit.get("failed") or [])))),
            summ.get("verdict", ""), round(float(cost.get("gpu_hours") or 0), 3),
            round(float(cost.get("cost") or 0), 4), arts.get(int(r["id"]), 0),
            r.get("git_sha") or "",
        ])
    return _csv_response(header, body, "exp-%d-runs.csv" % int(eid))
