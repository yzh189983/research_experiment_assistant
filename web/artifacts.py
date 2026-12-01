"""产物与血缘路由：/api/*/lineage、/api/*/artifacts、产物流式下载。

从 app.py 拆出的第一批：只依赖 core + web.deps，不需要 app 里的任何全局状态。
"""
import posixpath
from urllib.parse import quote

from flask import Blueprint, Response, abort, g, jsonify, request, stream_with_context

from core import crypto, db
from core.execution import backend
from web.deps import _fail, own_exp_or_404, own_project_or_404, own_run_or_404

bp = Blueprint("artifacts", __name__)


@bp.get("/api/projects/<int:pid>/lineage")
def api_project_lineage(pid):
    own_project_or_404(pid, "read")
    return jsonify(db.project_lineage(pid))


@bp.get("/api/experiments/<int:eid>/lineage")
def api_experiment_lineage(eid):
    own_exp_or_404(eid, "read")
    depth = request.args.get("depth", type=int) or 3
    return jsonify(db.experiment_lineage(eid, depth=depth, uid=g._auth_user["id"]))


@bp.get("/api/experiments/<int:eid>/artifacts")
def api_artifacts(eid):
    own_exp_or_404(eid, "read")
    from core.integration import artifacts as artifacts_mod
    run_id = request.args.get("run_id", type=int)
    return jsonify({"items": db.list_artifacts(eid, run_id=run_id),
                    "checkpoint": artifacts_mod.ckpt_summary(eid)})


@bp.post("/api/runs/<int:rid>/artifacts/scan")
def api_artifacts_scan(rid):
    """手动重新扫描远端输出目录（自动扫描在 run 收尾时已经跑过一次）。"""
    run = own_run_or_404(rid, "write")
    remote_dir = run.get("remote_dir") or ""
    if not remote_dir:
        return _fail("这次运行没有远端目录，无法扫描", 400)
    host = db.get_host(run["host_id"], include_secrets=True)
    if not host:
        return _fail("主机不存在", 400)
    from core.integration import artifacts as artifacts_mod
    try:
        client = backend.connect(host, timeout=15)
        sftp = client.open_sftp()
        try:
            items = artifacts_mod.scan_sftp(sftp, remote_dir)
        finally:
            sftp.close()
    except Exception as e:
        return _fail("扫描失败：%s" % crypto.redact(str(e)), 502)
    n = artifacts_mod.register(rid, run["experiment_id"], items, uid=g._auth_user["id"])
    return jsonify({"ok": True, "count": n,
                    "items": db.list_artifacts(run["experiment_id"], run_id=rid)})


@bp.get("/api/artifacts/<int:aid>/download")
def api_artifact_download(aid):
    """流式下载远端产物（不落本地临时文件，大模型文件也能下）。"""
    art = db.get_artifact(aid, uid=g._auth_user["id"])
    if not art:
        abort(404)
    run = db.q1("SELECT * FROM runs WHERE id=?", (int(art["run_id"] or 0),))
    if not run or not run["remote_dir"]:
        return _fail("找不到产物所属的运行记录", 404)
    host = db.get_host(run["host_id"], include_secrets=True)
    if not host:
        return _fail("运行所在主机已删除，无法下载", 400)
    remote = posixpath.join(run["remote_dir"], art["path"])
    try:
        client = backend.connect(host, timeout=20)
        sftp = client.open_sftp()
        fh = sftp.open(remote, "rb")
        if hasattr(fh, "prefetch"):
            fh.prefetch()
    except Exception as e:
        return _fail("打开远端文件失败：%s" % crypto.redact(str(e)), 502)

    def _gen():
        try:
            while True:
                chunk = fh.read(256 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            try:
                fh.close()
            except Exception:
                pass
            try:
                sftp.close()
            except Exception:
                pass

    resp = Response(stream_with_context(_gen()), mimetype="application/octet-stream")
    resp.headers["Content-Disposition"] = "attachment; filename*=UTF-8''%s" % quote(art["name"] or "artifact")
    if art.get("size"):
        resp.headers["Content-Length"] = str(int(art["size"]))
    return resp
