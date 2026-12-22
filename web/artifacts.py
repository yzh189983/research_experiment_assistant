"""产物与血缘路由：/api/*/lineage、/api/*/artifacts、产物流式下载。

从 app.py 拆出的第一批：只依赖 core + web.deps，不需要 app 里的任何全局状态。
"""
import json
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


# ---------- 第二十版 H5：检查点登记 ----------

def _checkpoint_or_404(cid, action="read"):
    from core.integration import checkpoints as ckpt_mod
    c = ckpt_mod.db.get_checkpoint(cid)
    if not c:
        abort(404)
    own_run_or_404(c["run_id"], action)
    return c


@bp.get("/api/runs/<int:rid>/checkpoints")
def api_run_checkpoints(rid):
    """run 详情的检查点小节。refresh=1 时先按远端刷新「已失效」。"""
    own_run_or_404(rid, "read")
    from core.integration import checkpoints as ckpt_mod
    if request.args.get("refresh") in ("1", "true", "yes"):
        try:
            ckpt_mod.refresh_stale(rid)
        except Exception:
            pass
    return jsonify(ckpt_mod.run_view(rid))


@bp.post("/api/runs/<int:rid>/checkpoints/scan")
def api_run_checkpoints_scan(rid):
    """按需扫描远端产物目录并重新识别检查点。"""
    own_run_or_404(rid, "write")
    from core.integration import checkpoints as ckpt_mod
    n, err = ckpt_mod.scan_remote(rid, uid=g._auth_user["id"])
    if err:
        return _fail(err, 502)
    return jsonify({"ok": True, "count": n,
                    "view": ckpt_mod.run_view(rid)})


@bp.post("/api/checkpoints/<int:cid>/role")
def api_checkpoint_role(cid):
    """标记 best / last / 取消标记。"""
    _checkpoint_or_404(cid, "write")
    d = request.get_json(force=True) or {}
    try:
        role = db.set_checkpoint_role(cid, d.get("role") or "")
    except ValueError as exc:
        return _fail(str(exc), 400)
    return jsonify({"ok": True, "role": role})


@bp.post("/api/checkpoints/<int:cid>/update")
def api_checkpoint_update(cid):
    """识别不出时人工补 step / epoch / 备注（不猜）。"""
    _checkpoint_or_404(cid, "write")
    d = request.get_json(force=True) or {}
    fields = {}
    for key in ("step", "epoch"):
        if key in d:
            if d.get(key) in (None, ""):
                fields[key] = None
            else:
                try:
                    fields[key] = float(d[key])
                except (TypeError, ValueError):
                    return _fail("%s 需要是数字" % key, 400)
    if "note" in d:
        fields["note"] = str(d.get("note") or "")[:500]
    if "role" in d:
        fields["role"] = str(d.get("role") or "")
    fields["source"] = "manual"
    db.update_checkpoint(cid, **fields)
    return jsonify({"ok": True, "checkpoint": db.get_checkpoint(cid)})


@bp.get("/api/checkpoints/<int:cid>/model-card")
def api_checkpoint_model_card(cid):
    """模型卡 Markdown / JSON（含哈希、run、commit、数据版本、seed 与标签）。"""
    _checkpoint_or_404(cid, "read")
    from core.integration import checkpoints as ckpt_mod
    fmt = "json" if (request.args.get("format") or "").lower() == "json" else "md"
    text, err = ckpt_mod.model_card(cid, fmt=fmt)
    if err:
        return _fail(err, 404)
    if fmt == "json":
        return Response(text, mimetype="application/json")
    return Response(text, mimetype="text/markdown; charset=utf-8")


@bp.get("/api/checkpoints/<int:cid>/resume-plan")
def api_checkpoint_resume_plan(cid):
    """「用此检查点评估 / 续跑」的表单预填：不改任何数据，等用户确认后启动。"""
    c = _checkpoint_or_404(cid, "read")
    from core.integration import checkpoints as ckpt_mod
    run = db.get_run(c["run_id"]) or {}
    exp = db.get_experiment(c["experiment_id"]) or {}
    try:
        ds_ids = [int(d.get("id") or 0) for d in json.loads(run.get("dataset_json") or "[]")
                  if isinstance(d, dict) and int(d.get("id") or 0)]
    except Exception:
        ds_ids = []
    return jsonify({
        "ok": True,
        "checkpoint": {"id": c["id"], "name": c.get("name"),
                       "abs_path": ckpt_mod._abs_path(run, c.get("path")),
                       "role": c.get("role") or "", "stale": bool(c.get("stale"))},
        "run_id": int(run.get("id") or 0),
        "experiment_id": int(exp.get("id") or 0),
        "host_id": int(run.get("host_id") or 0),
        "dataset_ids": ds_ids,
        "resume_ckpt": ckpt_mod._abs_path(run, c.get("path")),
        "note": "预填现有运行表单；代码与数据版本沿用原 run，仍需你确认后启动。",
    })
