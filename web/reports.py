"""检索 / 指标 / 报告导出路由：/api/search、/api/experiments/<eid>/metrics*、report.*。

从 app.py 拆出的第四批。CSV/PDF/DOCX 生成都委托给 core.report，这里只负责
按 HTTP 语义选响应类型、抓取数据、设置下载文件名。
"""

import time

from flask import Blueprint, Response, abort, jsonify, request

from core import auth, db, report
from web.deps import (_csv_response, _csv_text, _fail, own_exp_or_404,
                      own_run_or_404)

bp = Blueprint("reports", __name__)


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
    """一次查实验 / 项目 / 结论 / run，前端按 ⌘K 浮层展示。"""
    user = auth.current_user()
    if not user:
        return jsonify({"q": "", "items": [], "counts": {}})
    keyword = (request.args.get("q") or "").strip()
    try:
        limit = max(1, min(20, int(request.args.get("limit") or 6)))
    except (TypeError, ValueError):
        limit = 6
    if not keyword:
        # 空串不报错，给最近的实验，方便直接回车进入
        recent = db.list_experiments(uid=user["id"], limit=limit)
        items = [{"type": "experiment", "icon": "🧪", "id": r["id"], "title": r["title"],
                  "sub": r["project_name"] or ("状态 " + str(r["status"])),
                  "href": "/exp/%d" % r["id"]} for r in recent]
        return jsonify({"q": "", "items": items, "counts": {"experiments": len(items)}})
    data = db.search_all(uid=user["id"], keyword=keyword, limit=limit)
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
    return jsonify({"q": keyword, "items": items,
                    "counts": {k: len(v) for k, v in data.items()}})


def _report_or_404(eid):
    data = report.build(eid)
    if data is None:
        abort(404)
    return data
