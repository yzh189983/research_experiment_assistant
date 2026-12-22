"""第二十版 H2：数据集同步路由。

只在项目「数据集」页暴露：建传输任务、看进度、取消、登记为数据版本。
传输本身在后台线程跑（core/integration/data_sync.py），页面每 2 秒轮询一次进度。
"""
import json
import os

from flask import Blueprint, g, jsonify, request

from core import db
from core.integration import data_sync
from web.deps import _fail, own_project_or_404

bp = Blueprint("datasync", __name__)


@bp.post("/api/projects/<int:pid>/transfers")
def api_transfer_create(pid):
    """建一个「本机 ↔ 执行机」的数据集搬运任务。"""
    own_project_or_404(pid, "write")
    d = request.get_json(force=True) or {}
    direction = "pull" if str(d.get("direction") or "").lower() == "pull" else "push"
    uid = g._auth_user["id"]
    try:
        src_hid = int(d.get("source_host_id") or 0)
        dst_hid = int(d.get("target_host_id") or 0)
    except (TypeError, ValueError):
        return _fail("主机参数不合法", 400)
    try:
        src_path = data_sync.normalize_path(d.get("source_path"))
        dst_path = data_sync.normalize_path(d.get("target_path"))
    except ValueError as exc:
        return _fail(str(exc), 400)
    if src_hid and dst_hid and src_hid == dst_hid:
        return _fail("源和目标是同一台机器，请用本机路径直接复制", 400)
    # 只允许用户自己的主机
    try:
        src_host = data_sync._host_or_error(src_hid, uid, "源主机")
        dst_host = data_sync._host_or_error(dst_hid, uid, "目标主机")
    except ValueError as exc:
        return _fail(str(exc), 403)
    # 主机到主机直连不做：明确告诉用户先 pull 再 push
    if src_host and dst_host and not data_sync._is_local_host(src_host) \
            and not data_sync._is_local_host(dst_host):
        return _fail("不支持主机到主机直连：请先 pull 到本机，再 push 到目标机", 400)
    dataset_id = 0
    if d.get("dataset_id"):
        try:
            dataset_id = int(d["dataset_id"])
        except (TypeError, ValueError):
            return _fail("dataset_id 不合法", 400)
        ds = db.q1("SELECT id FROM project_datasets WHERE id=? AND project_id=?",
                   (dataset_id, pid))
        if not ds:
            return _fail("数据集不属于这个项目", 404)
    # 目标已存在且非空：要求二次确认（不传 --delete，但仍会覆盖同名文件）
    if not d.get("confirm_overwrite"):
        exists = False
        try:
            if not dst_host or data_sync._is_local_host(dst_host):
                full = os.path.abspath(os.path.expanduser(dst_path))
                exists = os.path.isdir(full) and bool(os.listdir(full))
            else:
                from core.execution import backend
                from core.execution import ssh_runner
                import shlex
                client = backend.connect(dst_host, timeout=15)
                try:
                    _, out, _ = ssh_runner.run(
                        client,
                        "if [ -d %s ] && [ -n \"$(ls -A %s 2>/dev/null)\" ]; then echo yes; fi"
                        % (shlex.quote(dst_path), shlex.quote(dst_path)), timeout=20)
                    exists = (out or "").strip() == "yes"
                finally:
                    client.close()
        except Exception:
            exists = False
        if exists:
            return jsonify({"error": "目标目录已存在且非空，确认后再开始（不会删除多余文件）",
                            "need_confirm": True, "target_path": dst_path}), 409
    tid = db.create_transfer({
        "user_id": uid, "project_id": pid, "dataset_id": dataset_id,
        "direction": direction, "source_host_id": src_hid,
        "target_host_id": dst_hid, "source_path": src_path,
        "target_path": dst_path, "state": "queued",
    }, uid=uid)
    db.add_audit(0, "dataset", "创建数据同步任务",
                 {"transfer_id": tid, "direction": direction,
                  "source_host_id": src_hid, "target_host_id": dst_hid,
                  "source_path": src_path, "target_path": dst_path},
                 uid=uid, project_id=pid)
    data_sync.start_worker(tid, uid)
    return jsonify({"ok": True, "transfer_id": tid,
                    "transfer": _view(db.get_transfer(tid))})


def _view(t):
    if not t:
        return None
    out = dict(t)
    for key in ("manifest_json", "verify_json"):
        try:
            out[key[:-5]] = json.loads(out.get(key) or "{}")
        except Exception:
            out[key[:-5]] = {}
    out.pop("manifest_json", None)
    out.pop("verify_json", None)
    return out


@bp.get("/api/projects/<int:pid>/transfers")
def api_transfer_list(pid):
    own_project_or_404(pid, "read")
    items = db.list_transfers(project_id=pid, uid=g._auth_user["id"], limit=30)
    return jsonify({"items": [_view(t) for t in items]})


@bp.get("/api/transfers/<int:tid>")
def api_transfer_get(tid):
    t = db.get_transfer(tid, uid=g._auth_user["id"])
    if not t:
        return _fail("传输任务不存在", 404)
    return jsonify(_view(t))


@bp.post("/api/transfers/<int:tid>/cancel")
def api_transfer_cancel(tid):
    t = db.get_transfer(tid, uid=g._auth_user["id"])
    if not t:
        return _fail("传输任务不存在", 404)
    own_project_or_404(int(t.get("project_id") or 0), "write")
    if not db.cancel_transfer(tid, uid=g._auth_user["id"]):
        return _fail("任务已经结束，不能取消", 400)
    return jsonify({"ok": True})


@bp.post("/api/transfers/<int:tid>/register")
def api_transfer_register(tid):
    """传输完成后登记为数据版本 / 绑定到现有版本（由用户确认）。"""
    t = db.get_transfer(tid, uid=g._auth_user["id"])
    if not t:
        return _fail("传输任务不存在", 404)
    own_project_or_404(int(t.get("project_id") or 0), "write")
    d = request.get_json(force=True) or {}
    try:
        ds_id = int(d.get("dataset_id") or 0)
    except (TypeError, ValueError):
        ds_id = 0
    result = data_sync.register_version(
        tid, name=str(d.get("name") or "")[:160],
        version=str(d.get("version") or "")[:80], dataset_id=ds_id,
        uid=g._auth_user["id"])
    if not result.get("ok"):
        return _fail(result.get("note") or "登记失败", 400)
    db.add_audit(0, "dataset", "数据同步登记为数据版本",
                 {"transfer_id": tid, **result}, uid=g._auth_user["id"],
                 project_id=int(t.get("project_id") or 0))
    return jsonify({"ok": True, **result,
                    "dataset": db.q1("SELECT * FROM project_datasets WHERE id=?",
                                     (int(result["dataset_id"]),))})
