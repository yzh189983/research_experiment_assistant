"""终端与环境快照路由：/api/terminal/*、/api/runs/<rid>/env-snapshots。

从 app.py 拆出的第六批之一。终端是「受控的 shell」：路径解析、写白名单、
速率限制都在这里；真正的执行仍走 core.execution.backend（本机=subprocess，服务器=SSH）。
"""
import json
import os
import posixpath
import time
from urllib.parse import quote

from flask import Blueprint, Response, abort, jsonify, request, session

import config
from core import auth, crypto, db, llm, ssh_runner, terminal
from core.agent import term_agent, term_assistant
from core.ai import term_ask
from core.execution import backend, policy, portforward, recorder
from web.deps import _fail, _fmt_size, log, own_host_or_404
from web.hooks import BOOT_CFG, _origin_allowed
from web.jobs import _record_llm_usage

bp = Blueprint("terminal", __name__)


@bp.get("/api/terminal/hosts")
def api_terminal_hosts():
    rows = []
    for h in db.list_hosts():
        rows.append({"id": h["id"], "name": h["name"], "host": h["host"],
                     "port": h["port"], "username": h["username"],
                     "gpu": h["gpu"]})
    return jsonify(rows)


@bp.post("/api/terminal/<int:hid>/ticket")
def api_terminal_ticket(hid):
    """每次连接前签发一次性终端票据；只读模式会限制输入。"""
    own_host_or_404(hid)
    u = auth.current_user()
    body = request.get_json(silent=True) or {}
    ttl = int(config.load_config(u["id"])["terminal"].get("ticket_ttl_sec", 60))
    read_only = bool(body.get("read_only"))
    ticket, expires_at = db.issue_terminal_ticket(u["id"], hid, ttl, read_only)
    return jsonify({"ticket": ticket, "expires_at": expires_at, "read_only": read_only})


@bp.get("/api/terminal/<int:hid>/stats")
def api_terminal_stats(hid):
    """终端侧边栏：采集该主机的 CPU / 内存 / 磁盘 / GPU 快照。"""
    own_host_or_404(hid)
    host = db.get_host(hid, include_secrets=True)
    try:
        info = ssh_runner.system_stats(host)
        return jsonify({"ok": True, "stats": info, "collected_at": db.now()})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)


@bp.get("/api/terminal/<int:hid>/gpu-processes")
def api_terminal_gpu_processes(hid):
    """T-07：GPU 上到底在跑谁的进程（含 PID / 显存占用）。"""
    own_host_or_404(hid)
    host = db.get_host(hid, include_secrets=True)
    try:
        res = ssh_runner.gpu_processes(host)
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502, gpus=[])
    return jsonify(res)


@bp.post("/api/terminal/<int:hid>/env-snapshot")
def api_env_snapshot_create(hid):
    """T-08：抓一次环境快照并入库（python / pip / conda / CUDA / 系统）。"""
    own_host_or_404(hid)
    u = auth.current_user()
    host = db.get_host(hid, include_secrets=True)
    body = request.get_json(silent=True) or {}
    try:
        facts = ssh_runner.env_facts(host)
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    label = str(body.get("label") or "").strip()[:80] or time.strftime("%Y-%m-%d %H:%M")
    sid = db.add_env_snapshot(
        hid, u["id"], experiment_id=body.get("experiment_id"), run_id=body.get("run_id"),
        label=label, **facts)
    snap = db.get_env_snapshot(sid, u["id"])
    return jsonify({"ok": True, "id": sid, "snapshot": _env_snapshot_brief(snap),
                    "packages": len([x for x in (facts.get("pip_freeze") or "").splitlines() if x.strip()])})


def _env_snapshot_brief(snap):
    if not snap:
        return None
    pip = [x for x in (snap.get("pip_freeze") or "").splitlines() if x.strip()]
    conda = [x for x in (snap.get("conda_list") or "").splitlines() if x.strip()]
    return {
        "id": snap["id"], "host_id": snap["host_id"], "label": snap.get("label") or "",
        "python_version": snap.get("python_version") or "",
        "cuda_info": snap.get("cuda_info") or "", "os_info": snap.get("os_info") or "",
        "pip_count": len(pip), "conda_count": len(conda),
        "created_at": snap.get("created_at"),
    }


@bp.get("/api/terminal/<int:hid>/env-snapshots")
def api_env_snapshot_list(hid):
    own_host_or_404(hid)
    u = auth.current_user()
    rows = db.list_env_snapshots(hid, u["id"], limit=50)
    return jsonify({"ok": True, "snapshots": rows})


@bp.get("/api/env-snapshots/<int:sid>")
def api_env_snapshot_get(sid):
    u = auth.current_user()
    snap = db.get_env_snapshot(sid, u["id"])
    if not snap:
        return jsonify({"ok": False, "error": "快照不存在"}), 404
    return jsonify({"ok": True, "snapshot": snap, "brief": _env_snapshot_brief(snap)})


@bp.delete("/api/env-snapshots/<int:sid>")
def api_env_snapshot_delete(sid):
    u = auth.current_user()
    if not db.get_env_snapshot(sid, u["id"]):
        return jsonify({"ok": False, "error": "快照不存在"}), 404
    db.delete_env_snapshot(sid, u["id"])
    return jsonify({"ok": True})


@bp.get("/api/env-snapshots/diff")
def api_env_snapshot_diff():
    """两次快照的依赖差异：新增 / 移除 / 版本变化。"""
    u = auth.current_user()
    try:
        a_id = int(request.args.get("a") or 0)
        b_id = int(request.args.get("b") or 0)
    except ValueError:
        return jsonify({"ok": False, "error": "参数不合法"}), 400
    a = db.get_env_snapshot(a_id, u["id"]) if a_id else None
    b = db.get_env_snapshot(b_id, u["id"]) if b_id else None
    if not a or not b:
        return jsonify({"ok": False, "error": "快照不存在"}), 404

    def pack(snap):
        out = {}
        for ln in (snap.get("pip_freeze") or "").splitlines():
            ln = ln.strip()
            if not ln or ln.startswith("#"):
                continue
            name, _, ver = ln.partition("==")
            out[name.lower()] = (name, ver)
        return out

    pa, pb = pack(a), pack(b)
    added = [pb[k][0] + ("==" + pb[k][1] if pb[k][1] else "") for k in pb if k not in pa]
    removed = [pa[k][0] + ("==" + pa[k][1] if pa[k][1] else "") for k in pa if k not in pb]
    changed = [{"name": pa[k][0], "from": pa[k][1], "to": pb[k][1]}
               for k in pa if k in pb and pa[k][1] != pb[k][1]]
    return jsonify({"ok": True, "added": sorted(added), "removed": sorted(removed),
                    "changed": changed, "a": _env_snapshot_brief(a),
                    "b": _env_snapshot_brief(b)})


@bp.get("/api/terminal/<int:hid>/forwards")
def api_forwards_list(hid):
    own_host_or_404(hid)
    u = auth.current_user()
    return jsonify({"ok": True, "items": portforward.manager().list(uid=u["id"], host_id=hid)})


@bp.post("/api/terminal/<int:hid>/forwards")
def api_forwards_create(hid):
    """把远端端口映射到本机 127.0.0.1，方便开 TensorBoard / Jupyter。"""
    own_host_or_404(hid)
    u = auth.current_user()
    body = request.get_json(silent=True) or {}
    host = db.get_host(hid, include_secrets=True)
    try:
        info = portforward.manager().start(
            host,
            remote_port=body.get("remote_port"),
            remote_host=str(body.get("remote_host") or "127.0.0.1").strip(),
            local_port=body.get("local_port") or 0,
            uid=u["id"])
    except portforward.ForwardError as e:
        return _fail(str(e), 502)
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    return jsonify({"ok": True, "item": info})


@bp.post("/api/terminal/<int:hid>/forwards/<fid>/probe")
def api_forwards_probe(hid, fid):
    """重新识别转发目标的服务入口（如 Jupyter 的 /jupyter/?token=），让链接能直接打开。"""
    own_host_or_404(hid)
    u = auth.current_user()
    try:
        info = portforward.manager().probe(fid, uid=u["id"])
    except portforward.ForwardError as e:
        return _fail(str(e), 502)
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    return jsonify({"ok": True, "item": info})


@bp.delete("/api/terminal/<int:hid>/forwards/<fid>")
def api_forwards_stop(hid, fid):
    own_host_or_404(hid)
    u = auth.current_user()
    try:
        portforward.manager().stop(fid, u["id"])
    except portforward.ForwardError as e:
        return _fail(str(e), 502)
    return jsonify({"ok": True})


@bp.post("/api/terminal/<int:hid>/ask-command")
def api_terminal_ask_command(hid):
    """只生成命令、不执行；返回解释、备选与本地危险扫描结果。"""
    own_host_or_404(hid)
    body = request.get_json(silent=True) or {}
    question = str(body.get("question") or "").strip()
    if not question:
        return jsonify({"ok": False, "error": "先说一下你想干什么"}), 400
    if len(question) > 1000:
        return jsonify({"ok": False, "error": "问题太长了，精简到 1000 字以内"}), 400
    if not term_ask.ready():
        return _fail("还没有配置模型 API Key，先到「设置 → 大模型」里填一个再问",
                     400, need_llm=True)
    host = db.get_host(hid, include_secrets=True)
    ctx = body.get("context") if isinstance(body.get("context"), dict) else None
    try:
        res = term_ask.ask(question, host=host, context=ctx,
                           model=llm.pick_model(body.get("model")))
    except llm.LLMError as e:
        return _fail(crypto.redact(str(e)), 502)
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    _record_llm_usage("terminal_ask", None)
    return jsonify({"ok": True, **res})


@bp.get("/api/terminal/recordings")
def api_term_recordings():
    u = auth.current_user()
    q = (request.args.get("q") or "").strip()
    hid = request.args.get("host_id", type=int)
    return jsonify({"ok": True, "q": q,
                    "items": recorder.search_recordings(u["id"], q, hid, limit=40)})


@bp.get("/api/terminal/recordings/<int:rid>/text")
def api_term_recording_text(rid):
    """读录制正文；带 q 时只回匹配行（附行号），便于在历史里搜报错。"""
    u = auth.current_user()
    rec = db.get_term_recording(rid, u["id"])
    if not rec:
        return jsonify({"ok": False, "error": "录制不存在"}), 404
    text = recorder.to_text(rec["path"])
    q = (request.args.get("q") or "").strip().lower()
    if q:
        hits = [{"line": i, "text": ln[:400]}
                for i, ln in enumerate(text.splitlines(), 1) if q in ln.lower()]
        return jsonify({"ok": True, "q": q, "hits": hits[:200], "total": len(hits)})
    _max_file, _preview, log_tail = _term_limits()
    return jsonify({"ok": True, "text": text[-log_tail:]})


@bp.get("/api/terminal/recordings/<int:rid>/download")
def api_term_recording_download(rid):
    u = auth.current_user()
    rec = db.get_term_recording(rid, u["id"])
    if not rec:
        abort(404)
    text = recorder.to_text(rec["path"])
    name = f"term-{rec['host_id']}-{rid}.txt"
    return Response(text, mimetype="text/plain", headers={
        "Content-Disposition": f"attachment; filename=\"{name}\""})


@bp.delete("/api/terminal/recordings/<int:rid>")
def api_term_recording_delete(rid):
    u = auth.current_user()
    rec = db.get_term_recording(rid, u["id"])
    if not rec:
        return jsonify({"ok": False, "error": "录制不存在"}), 404
    try:
        os.remove(rec["path"])
    except OSError:
        pass
    db.delete_term_recording(rid, u["id"])
    return jsonify({"ok": True})


@bp.post("/api/terminal/<int:hid>/upload")
def api_terminal_upload(hid):
    """终端侧边栏：上传一个或多个本地文件到该主机。

    目标子目录相对用户主目录（~）解析：填 test 即传到 ~/test，
    与用户在同一个终端里 cd test 看到的路径一致。走 SFTP 断点续传。
    """
    own_host_or_404(hid)
    host = db.get_host(hid, include_secrets=True)
    # 终端上传放宽到单批 512MB：用 per-request 上限，不改全局配置，
    # 避免并发请求期间其他上传也被一并放宽（原实现改全局 + finally 改回，存在竞态）
    request.max_content_length = 512 * 1024 * 1024
    files = [f for f in request.files.getlist("file") if f and f.filename]
    if not files:
        return jsonify({"ok": False, "error": "没有选择文件"}), 400

    import posixpath
    import tempfile
    subdir = (request.form.get("path") or "").strip().strip("/")
    # 逐段过滤，禁止 .. / 绝对路径穿越
    parts = [seg for seg in subdir.split("/") if seg and seg not in (".", "..")]

    uploaded = []
    tmp_paths = []
    try:
        client = backend.connect(host)
        sftp = client.open_sftp()
        try:
            # 目标基准为用户主目录 ~；让远端 shell 展开 $HOME 并建目录，再取绝对路径供 SFTP 使用
            import shlex
            target = "$HOME" + (("/" + "/".join(shlex.quote(x) for x in parts)) if parts else "")
            ssh_runner.run(client, 'mkdir -p "' + target.replace('"', "") + '"', timeout=15)
            code, out, _ = ssh_runner.run(client, 'cd "' + target.replace('"', "") + '" && pwd', timeout=15)
            remote_dir = out.strip() if code == 0 and out.strip() else target
            for f in files:
                name = os.path.basename(f.filename.replace("\\", "/"))
                if not name or name in (".", ".."):
                    continue
                fd, local_path = tempfile.mkstemp(prefix="rekit-up-")
                os.close(fd)
                tmp_paths.append(local_path)
                f.save(local_path)
                remote_path = posixpath.join(remote_dir, name)
                ssh_runner.upload_file(sftp, local_path, remote_path)
                uploaded.append({"name": name, "path": remote_path,
                                 "size": os.path.getsize(local_path)})
        finally:
            sftp.close()
        return jsonify({"ok": True, "files": uploaded, "dir": remote_dir})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    finally:
        for p in tmp_paths:
            try:
                os.remove(p)
            except OSError:
                pass


def _term_write_allowed(hid):
    """文件查看模式的「允许改文件」开关，按主机记在会话里，默认关闭。

    关闭时只读：下载、上传、在终端打开所在目录都还能用；删除与改内容必须显式开启，
    免得误点把远端代码改坏。开关状态放在服务端会话里，前端绕不过去。
    """
    return bool(session.get("term_file_rw_%d" % hid))


def _term_resolve_path(client, sftp, subdir):
    """把相对子目录安全解析为 home 下的绝对路径，防止 .. / 符号链接穿越。

    返回 (home, target)；越界抛 ValueError。
    """
    import posixpath
    if getattr(client, "is_local", False):
        # 本机执行的「主目录」= 该用户的本机运行目录，别把部署机的 $HOME 整个暴露出来
        home = posixpath.normpath(str(getattr(client, "workdir", "") or "/"))
    else:
        _, out, _ = ssh_runner.run(client, 'printf %s "$HOME"', timeout=10)
        home = (out or "").strip() or "/root"
    parts = [seg for seg in (subdir or "").split("/") if seg and seg not in (".", "..")]
    target = posixpath.join(home, *parts) if parts else home
    target = posixpath.normpath(target)
    # realpath 校验（防符号链接逃逸）
    try:
        real = sftp.normalize(target)
    except IOError:
        real = target
    if real != home and not real.startswith(home.rstrip("/") + "/"):
        raise ValueError("路径超出主目录范围")
    return home, real


def _term_safe_name(name):
    """文件名合法性：禁止斜杠、空、. 与 ..。"""
    import os as _os
    n = _os.path.basename((name or "").replace("\\", "/"))
    return n if n and n not in (".", "..") else None


def _term_limits():
    """T18：终端相关阈值统一从 config 读取，改配置即可生效。"""
    c = (config.load_config().get("terminal") or {})
    max_file = int(c.get("max_file_bytes") or 2097152)
    preview = int(c.get("preview_bytes") or 5242880)
    log_tail = int(c.get("log_tail_chars") or 400000)
    return max_file, preview, log_tail


@bp.get("/api/terminal/<int:hid>/files")
def api_terminal_files(hid):
    """列目录；path 相对主目录，空为主目录。"""
    import stat
    own_host_or_404(hid)
    host = db.get_host(hid, include_secrets=True)
    subdir = request.args.get("path", "")
    sftp = None
    try:
        client = backend.connect(host)
        sftp = client.open_sftp()
        home, target = _term_resolve_path(client, sftp, subdir)
        entries = []
        for attr in sftp.listdir_attr(target):
            name = attr.filename
            if name in (".", ".."):
                continue
            mode = attr.st_mode or 0
            entries.append({
                "name": name,
                "dir": bool(stat.S_ISDIR(mode)),
                "hidden": name.startswith("."),
                "size": int(attr.st_size or 0),
                "mtime": int(attr.st_mtime or 0),
            })
        entries.sort(key=lambda x: (not x["dir"], x["name"].lower()))
        return jsonify({"ok": True, "home": home, "path": target, "entries": entries,
                        "allow_write": _term_write_allowed(hid)})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502, entries=[])
    finally:
        if sftp:
            try:
                sftp.close()
            except Exception:
                pass


def _agent_reply(fn):
    """把 term_agent 的异常收敛成 HTTP 语义。

    409 特别重要：重复点击、两个标签页同时点，都靠它给出「已经处理过」。
    """
    try:
        return jsonify({"ok": True, "data": fn()})
    except LookupError as e:
        return _agent_fail(str(e), 404)
    except PermissionError as e:
        return _agent_fail(str(e), 403)
    except term_agent.StateError as e:
        return _agent_fail(str(e), 409)
    except (ValueError, RuntimeError) as e:
        return _agent_fail(crypto.redact(str(e)), 400)
    except Exception as e:
        return _agent_fail(crypto.redact("智能体出错：%s" % e), 502)


@bp.post("/api/terminal/<int:hid>/assistant")
def api_terminal_assistant(hid):
    """文件助手统一入口：一条消息自动分到卡卡问答或终端智能体任务。

    前端只保留一个输入框；这里复用原有的问答与任务两条链路，
    任务仍然落库为 awaiting 步骤、每条命令都要人工放行。
    """
    own_host_or_404(hid)
    body = request.get_json(silent=True) or {}
    message = str(body.get("message") or "").strip()
    if not message:
        return _fail("消息不能为空", 400)
    if len(message) > 2000:
        return _fail("消息太长了，精简到 2000 字以内", 400)
    uid = config.current_uid()
    model = llm.pick_model(body.get("model"))
    file_info = body.get("file") if isinstance(body.get("file"), dict) else {}
    file_path = str(file_info.get("path") or file_info.get("rel") or "").strip()
    ctx = str(body.get("context") or "")[:8000]
    cwd = str(body.get("cwd") or "").strip()[:500]
    force = "answer" if body.get("force") == "answer" else None
    try:
        res = term_assistant.respond(
            uid, hid, message, context=ctx, cwd=cwd, file_path=file_path,
            read_only=bool(body.get("read_only")), model=model, force=force)
    except PermissionError as e:
        return _fail(crypto.redact(str(e)), 403)
    except term_agent.StateError as e:
        return _fail(crypto.redact(str(e)), 409)
    except llm.LLMError as e:
        return _fail(crypto.redact(str(e)), 502)
    except (ValueError, RuntimeError) as e:
        return _fail(crypto.redact(str(e)), 400)
    except Exception as e:
        return _fail(crypto.redact("文件助手出错：%s" % e), 502)
    if res.get("kind") == "answer" and res.get("source") == "llm":
        _record_llm_usage("terminal_ask", None)
    return jsonify({"ok": True, **res})


@bp.get("/api/terminal/<int:hid>/agent/tasks")
def api_agent_tasks(hid):
    own_host_or_404(hid)
    limit = min(max(request.args.get("limit", type=int) or 20, 1), 50)
    return jsonify({
        "ok": True,
        "tasks": db.list_agent_tasks(hid, limit=limit),
        "ready": term_agent.ready(),
        "allow_write": _term_write_allowed(hid),
    })


@bp.post("/api/terminal/<int:hid>/agent/tasks")
def api_agent_task_create(hid):
    own_host_or_404(hid)
    body = request.get_json(silent=True) or {}
    uid = config.current_uid()
    # 只读观察模式（/terminal/<hid>/observe）没有服务端会话标记，由前端 READ_ONLY
    # 拦住「交给智能体」入口；后端真正的硬闸门是每一步都必须人工 approve。
    return _agent_reply(lambda: term_agent.create_task(
        uid, hid, body.get("goal"), body.get("cwd") or ""))


@bp.get("/api/terminal/<int:hid>/agent/tasks/<int:tid>")
def api_agent_task_detail(hid, tid):
    own_host_or_404(hid)
    uid = config.current_uid()

    def load():
        data = term_agent.detail(uid, tid)
        if data["task"]["host_id"] != hid:      # 换个 host 前缀也查不到别人的任务
            raise LookupError("任务不存在")
        return data
    return _agent_reply(load)


@bp.post("/api/terminal/<int:hid>/agent/tasks/<int:tid>/cancel")
def api_agent_task_cancel(hid, tid):
    own_host_or_404(hid)
    uid = config.current_uid()

    def run():
        task = db.get_agent_task(tid, uid)
        if not task or task["host_id"] != hid:
            raise LookupError("任务不存在")
        return term_agent.cancel(uid, tid)
    return _agent_reply(run)


@bp.post("/api/terminal/<int:hid>/agent/steps/<int:sid>/<any(approve,reject,skip):act>")
def api_agent_step_decide(hid, sid, act):
    own_host_or_404(hid)
    uid = config.current_uid()
    body = request.get_json(silent=True) or {}
    note = body.get("note") or ""

    def decide():
        step = db.get_agent_step(sid)
        if not step:
            raise LookupError("步骤不存在")
        task = db.get_agent_task(step["task_id"], uid)
        if not task or task["host_id"] != hid:
            raise LookupError("步骤不存在")
        fn = {"approve": term_agent.approve,
              "reject": term_agent.reject,
              "skip": term_agent.skip}[act]
        return fn(uid, sid, note)

    res = _agent_reply(decide)
    # 三态决定都留痕：谁、对哪条命令、做了什么决定
    if res.status_code == 200:
        try:
            db.add_audit(0, "agent", "agent_step_" + act,
                         detail={"step_id": sid, "note": note[:120]},
                         actor="web", uid=uid)
        except Exception:
            pass
    return res


# 文件预览分类：图片/PDF 由浏览器原生展示，其余按文本分页读取；常见二进制容器不强行解码。
_TERM_IMAGE_MIMES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    ".ico": "image/x-icon",
}
_TERM_BINARY_EXTS = {
    ".zip", ".tar", ".tgz", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".pt", ".ckpt", ".safetensors", ".onnx", ".h5", ".hdf5", ".npy", ".npz",
    ".pkl", ".pickle", ".joblib", ".mat", ".parquet", ".arrow", ".feather",
    ".db", ".sqlite", ".sqlite3", ".xlsx", ".xls", ".docx", ".doc",
    ".pptx", ".ppt", ".mp3", ".wav", ".flac", ".ogg", ".mp4", ".avi",
    ".mov", ".mkv", ".webm", ".so", ".dll", ".dylib", ".exe", ".pyc", ".pyo",
    ".class", ".jar", ".o", ".a", ".wasm", ".ttf", ".otf", ".woff", ".woff2",
    ".eot", ".bin",
}
# 搜索时跳过依赖/构建/缓存类大目录，避免在 home 或项目根上递归卡住。
_TERM_SEARCH_SKIP_DIRS = {
    ".git", ".hg", ".svn", ".next", ".pnpm-store", ".turbo", ".yarn",
    "node_modules", "__pycache__", ".venv", "venv", "env", "miniconda3",
    "anaconda3", "miniforge3", "mambaforge", ".cache", ".npm", ".local",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".ipynb_checkpoints",
    "build", "coverage", "dist", ".tox", ".eggs",
}


def _term_preview_kind(name):
    ext = posixpath.splitext(name or "")[1].lower()
    if ext in _TERM_IMAGE_MIMES:
        return "image"
    if ext == ".pdf":
        return "pdf"
    if ext in _TERM_BINARY_EXTS:
        return "binary"
    return "text"


def _term_image_magic_ok(ext, data):
    """按文件头核对图片类型，防止把别的内容当图片内联返回。"""
    if ext == ".png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in (".jpg", ".jpeg"):
        return data.startswith(b"\xff\xd8\xff")
    if ext == ".gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    if ext == ".webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if ext == ".bmp":
        return data.startswith(b"BM")
    if ext == ".ico":
        return data.startswith(b"\x00\x00\x01\x00")
    return False


@bp.get("/api/terminal/<int:hid>/files/preview")
def api_terminal_file_preview(hid):
    """文件预览：文本按行分页（每页上限 200 行），图片/PDF 只回元数据。

    offset 用于「加载更多」；返回 eof 让前端知道是否还能继续读，避免把正好
    200 行的文件误标成截断。文本先嗅探文件头，含 NUL 字节的按二进制处理。
    """
    own_host_or_404(hid)
    host = db.get_host(hid, include_secrets=True)
    subdir = request.args.get("path", "")
    try:
        n = max(1, min(200, int(request.args.get("lines", 200))))
    except ValueError:
        n = 200
    try:
        offset = max(0, min(50000, int(request.args.get("offset", 0))))
    except ValueError:
        offset = 0
    sftp = None
    try:
        client = backend.connect(host)
        sftp = client.open_sftp()
        home, target = _term_resolve_path(client, sftp, subdir)
        st = sftp.stat(target)
        if stat_is_dir(st):
            return _fail("这是一个目录", 400)
        _max_file, preview_bytes, _log_tail = _term_limits()
        size = int(st.st_size or 0)
        mtime = int(st.st_mtime or 0)
        name = posixpath.basename(target)
        kind = _term_preview_kind(name)
        if size > preview_bytes:
            return _fail(f"文件超过 {_fmt_size(preview_bytes)}，不预览", 413)
        base = {"ok": True, "path": target, "size": size, "mtime": mtime,
                "kind": kind}
        if kind == "image":
            base["mime"] = _TERM_IMAGE_MIMES[posixpath.splitext(name)[1].lower()]
            return jsonify(base)
        if kind == "pdf":
            base["mime"] = "application/pdf"
            return jsonify(base)
        if kind == "binary":
            return jsonify(base)
        with sftp.open(target, "rb") as fh:
            data = fh.read(preview_bytes + 1)
        if len(data) > preview_bytes:
            return _fail(f"文件超过 {_fmt_size(preview_bytes)}，不预览", 413)
        if b"\x00" in data[:8192]:
            base["kind"] = "binary"
            return jsonify(base)
        all_lines = data.decode("utf-8", "replace").splitlines()
        lines = all_lines[offset:offset + n]
        next_offset = offset + len(lines)
        eof = next_offset >= len(all_lines)
        return jsonify({**base, "lines": lines, "offset": offset,
                        "next_offset": next_offset, "eof": eof,
                        "truncated": not eof})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    finally:
        if sftp:
            try:
                sftp.close()
            except Exception:
                pass


@bp.get("/api/terminal/<int:hid>/files/blob")
def api_terminal_file_blob(hid):
    """内联返回图片 / PDF 字节，供预览区 <img> / <iframe> 使用。

    仅放行按扩展名和文件头核对过的图片与 PDF；HTML/SVG 等可执行内容仍走文本
    预览，避免在这个同源地址上直接渲染。
    """
    own_host_or_404(hid)
    host = db.get_host(hid, include_secrets=True)
    subdir = request.args.get("path", "")
    sftp = None
    try:
        client = backend.connect(host)
        sftp = client.open_sftp()
        home, target = _term_resolve_path(client, sftp, subdir)
        st = sftp.stat(target)
        if stat_is_dir(st):
            return _fail("这是一个目录", 400)
        _max_file, preview_bytes, _log_tail = _term_limits()
        if int(st.st_size or 0) > preview_bytes:
            return _fail(f"文件超过 {_fmt_size(preview_bytes)}，不预览", 413)
        name = posixpath.basename(target)
        ext = posixpath.splitext(name)[1].lower()
        kind = _term_preview_kind(name)
        if kind not in ("image", "pdf"):
            return _fail("这个文件不支持内联预览", 415)
        with sftp.open(target, "rb") as fh:
            data = fh.read(preview_bytes + 1)
        if len(data) > preview_bytes:
            return _fail(f"文件超过 {_fmt_size(preview_bytes)}，不预览", 413)
        if kind == "image":
            mime = _TERM_IMAGE_MIMES[ext]
            if not _term_image_magic_ok(ext, data):
                return _fail("图片内容与扩展名不符", 415)
        else:
            if not data.startswith(b"%PDF"):
                return _fail("PDF 内容不合法", 415)
            mime = "application/pdf"
        resp = Response(data, mimetype=mime)
        resp.headers["Content-Disposition"] = "inline; filename*=UTF-8''" + quote(name)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Cache-Control"] = "private, no-store"
        if kind == "image":
            resp.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'"
        return resp
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    finally:
        if sftp:
            try:
                sftp.close()
            except Exception:
                pass


@bp.get("/api/terminal/<int:hid>/files/search")
def api_terminal_file_search(hid):
    """按名称或相对路径搜索主目录下的文件（BFS，带目录数/耗时上限）。

    与 Fun Harness 的文件搜索一致：默认隐藏点文件、跳过依赖与构建目录，
    限定时间内返回部分结果并标记 incomplete，避免在大 home 上无限递归。
    """
    own_host_or_404(hid)
    host = db.get_host(hid, include_secrets=True)
    q = str(request.args.get("q") or "").strip()
    show_hidden = request.args.get("hidden", "0") in ("1", "true", "yes")
    try:
        limit = max(1, min(200, int(request.args.get("limit", 80))))
    except ValueError:
        limit = 80
    if not q:
        return jsonify({"ok": True, "q": "", "items": [], "incomplete": False,
                        "scanned": 0})
    ql = q.lower()
    match_path = "/" in ql
    sftp = None
    try:
        client = backend.connect(host)
        sftp = client.open_sftp()
        home, target = _term_resolve_path(client, sftp, "")
        deadline = time.monotonic() + 4.0
        queue = [(target, "")]
        items = []
        dirs_done = 0
        entries_seen = 0
        scanned_dirs = 0
        incomplete = False
        while queue:
            if dirs_done >= 160 or entries_seen >= 6000 or time.monotonic() > deadline:
                incomplete = True
                break
            path, rel = queue.pop(0)
            dirs_done += 1
            scanned_dirs += 1
            try:
                attrs = sftp.listdir_attr(path)
            except Exception:
                continue
            for attr in attrs:
                name = attr.filename
                if name in (".", ".."):
                    continue
                entries_seen += 1
                if entries_seen > 6000:
                    incomplete = True
                    break
                is_dir = stat_is_dir(attr)
                if is_dir and name in _TERM_SEARCH_SKIP_DIRS:
                    continue
                ei = {"name": name, "rel": f"{rel}/{name}" if rel else name,
                      "dir": is_dir, "size": int(attr.st_size or 0),
                      "mtime": int(attr.st_mtime or 0),
                      "hidden": name.startswith(".")}
                if ei["hidden"] and not show_hidden:
                    continue
                if is_dir:
                    # 符号链接按文件处理，避免跟随到主目录之外
                    queue.append((posixpath.join(path, name), ei["rel"]))
                hay = ei["rel"].lower() if match_path else name.lower()
                if ql in hay:
                    items.append(ei)
        def _sort_key(x):
            # 名称完全匹配、前缀匹配优先，其次目录优先、路径字典序
            nl = x["name"].lower()
            rank = 0 if nl == ql else (1 if nl.startswith(ql) else 2)
            return (rank, 0 if x["dir"] else 1, x["rel"].lower())
        items.sort(key=_sort_key)
        total = len(items)
        return jsonify({"ok": True, "q": q, "home": home,
                        "items": items[:limit], "total": total,
                        "truncated": total > limit, "limit": limit,
                        "incomplete": incomplete, "scanned": scanned_dirs})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    finally:
        if sftp:
            try:
                sftp.close()
            except Exception:
                pass


def stat_is_dir(st):
    import stat
    return bool(stat.S_ISDIR(getattr(st, "st_mode", 0) or 0))


@bp.get("/api/terminal/<int:hid>/files/download")
def api_terminal_file_download(hid):
    """流式下载远程文件到浏览器。"""
    own_host_or_404(hid)
    host = db.get_host(hid, include_secrets=True)
    subdir = request.args.get("path", "")
    client = None
    sftp = None
    try:
        client = backend.connect(host)
        sftp = client.open_sftp()
        home, target = _term_resolve_path(client, sftp, subdir)
        st = sftp.stat(target)
        if stat_is_dir(st):
            return _fail("不能下载目录", 400)
        name = _term_safe_name(target.split("/")[-1]) or "download"
        try:
            from urllib.parse import quote as _quote
            disp = "attachment; filename*=UTF-8''" + _quote(name)
        except Exception:
            disp = "attachment"
        f = sftp.open(target, "rb")

        def generate():
            try:
                while True:
                    chunk = f.read(64 * 1024)
                    if not chunk:
                        break
                    yield chunk
            finally:
                try:
                    f.close()
                except Exception:
                    pass
                try:
                    sftp.close()
                except Exception:
                    pass
        return Response(generate(), mimetype="application/octet-stream",
                        headers={"Content-Disposition": disp})
    except Exception as e:
        if sftp:
            try:
                sftp.close()
            except Exception:
                pass
        return _fail(crypto.redact(str(e)), 502)


@bp.post("/api/terminal/<int:hid>/file-ops")
def api_terminal_file_ops(hid):
    """开关文件查看模式的「允许改文件」；关闭时只能下载 / 上传 / 在终端打开目录。"""
    own_host_or_404(hid)
    body = request.get_json(silent=True) or {}
    allow = bool(body.get("allow"))
    session["term_file_rw_%d" % hid] = allow
    return jsonify({"ok": True, "allow": allow})


@bp.get("/api/terminal/<int:hid>/files/raw")
def api_terminal_file_raw(hid):
    """读取完整文本内容（编辑用）；上限由 config.terminal.max_file_bytes 决定。"""
    own_host_or_404(hid)
    host = db.get_host(hid, include_secrets=True)
    max_file, _preview, _log_tail = _term_limits()
    sftp = None
    try:
        client = backend.connect(host)
        sftp = client.open_sftp()
        home, target = _term_resolve_path(client, sftp, request.args.get("path", ""))
        st = sftp.stat(target)
        if stat_is_dir(st):
            return _fail("这是一个目录", 400)
        if int(st.st_size or 0) > max_file:
            return _fail(f"文件超过 {_fmt_size(max_file)}，请在命令行里编辑", 413)
        with sftp.open(target, "rb") as fh:
            data = fh.read()
        return jsonify({"ok": True, "text": data.decode("utf-8", "replace"),
                        "path": target, "size": len(data)})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    finally:
        if sftp:
            try:
                sftp.close()
            except Exception:
                pass


@bp.post("/api/terminal/<int:hid>/files/write")
def api_terminal_file_write(hid):
    """覆盖写入远程文本文件；必须先开启「允许改文件」。保留原权限位。"""
    own_host_or_404(hid)
    if not _term_write_allowed(hid):
        return _fail("文件操作已关闭，先开启再编辑", 403)
    host = db.get_host(hid, include_secrets=True)
    max_file, _preview, _log_tail = _term_limits()
    body = request.get_json(silent=True) or {}
    text = body.get("content")
    if not isinstance(text, str):
        return _fail("内容不合法", 400)
    data = text.encode("utf-8")
    if len(data) > max_file:
        return _fail(f"内容超过 {_fmt_size(max_file)}，请在命令行里编辑", 413)
    sftp = None
    try:
        client = backend.connect(host)
        sftp = client.open_sftp()
        home, target = _term_resolve_path(client, sftp, body.get("path", ""))
        st = sftp.stat(target)
        if stat_is_dir(st):
            return _fail("这是一个目录", 400)
        mode = int(getattr(st, "st_mode", 0) or 0) & 0o7777
        with sftp.open(target, "wb") as fh:
            fh.write(data)
        if mode:
            try:
                sftp.chmod(target, mode)
            except Exception:
                pass
        return jsonify({"ok": True, "path": target, "bytes": len(data), "mode": mode})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    finally:
        if sftp:
            try:
                sftp.close()
            except Exception:
                pass


@bp.post("/api/terminal/<int:hid>/files/rename")
def api_terminal_file_rename(hid):
    """重命名文件或目录；new_name 不含路径分隔符。"""
    own_host_or_404(hid)
    if not _term_write_allowed(hid):
        return _fail("文件操作已关闭，先开启再重命名", 403)
    host = db.get_host(hid, include_secrets=True)
    body = request.get_json(silent=True) or {}
    new_name = _term_safe_name(body.get("new_name"))
    if not new_name:
        return _fail("新文件名不合法", 400)
    sftp = None
    try:
        client = backend.connect(host)
        sftp = client.open_sftp()
        home, target = _term_resolve_path(client, sftp, body.get("path", ""))
        import posixpath
        dest = posixpath.join(posixpath.dirname(target), new_name)
        if dest == target:
            return jsonify({"ok": True, "path": dest})
        sftp.rename(target, dest)
        return jsonify({"ok": True, "path": dest})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    finally:
        if sftp:
            try:
                sftp.close()
            except Exception:
                pass


@bp.delete("/api/terminal/<int:hid>/files")
def api_terminal_file_delete(hid):
    """删除文件或空目录（目录需 recursive=true 才递归）。"""
    own_host_or_404(hid)
    if not _term_write_allowed(hid):
        return _fail("文件操作已关闭，先开启再删除", 403)
    host = db.get_host(hid, include_secrets=True)
    subdir = request.args.get("path", "")
    recursive = request.args.get("recursive", "0") in ("1", "true", "yes")
    sftp = None
    try:
        client = backend.connect(host)
        sftp = client.open_sftp()
        home, target = _term_resolve_path(client, sftp, subdir)
        if target == home or target.rstrip("/") == home.rstrip("/"):
            return _fail("不能删除主目录本身", 400)
        st = sftp.stat(target)
        if stat_is_dir(st):
            if recursive:
                import shlex
                ssh_runner.run(client, "rm -rf -- " + shlex.quote(target), timeout=20)
            else:
                sftp.rmdir(target)
        else:
            sftp.remove(target)
        return jsonify({"ok": True})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    finally:
        if sftp:
            try:
                sftp.close()
            except Exception:
                pass


@bp.post("/api/terminal/<int:hid>/processes/kill")
def api_terminal_process_kill(hid):
    """终止远程进程；要求确认 PID 与真实 PID 一致，防误杀。"""
    own_host_or_404(hid)
    host = db.get_host(hid, include_secrets=True)
    body = request.get_json(silent=True) or {}
    pid = str(body.get("pid", "")).strip()
    confirm = str(body.get("confirm", "")).strip()
    if not pid.isdigit() or confirm != pid:
        return _fail("PID 确认不一致", 409)
    try:
        client = backend.connect(host)
        code, out, err = ssh_runner.run(client, "kill -TERM " + pid, timeout=10)
        if code != 0:
            return _fail((err or "终止失败").strip(), 502)
        return jsonify({"ok": True, "pid": pid})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)


def _agent_fail(msg, code):
    """_fail 返回 (Response, status) 元组；智能体这里统一成单个 Response，
    调用方才能直接读 status_code（审计只在 200 时写）。"""
    resp, status = _fail(msg, code)
    resp.status_code = status
    return resp


# ---------------- 网页终端（WebSocket） ----------------
# Flask 的 blueprint 不支持注册 WebSocket，所以这里用注册函数：app.py 建好 Sock 后调用一次。
# 握手同样过 `_origin_allowed()`（与 /api/* 的 CSRF Origin 校验共用白名单）。

def register_ws(sock):
    sock.route("/ws/terminal/<int:hid>")(_ws_terminal)


def _ws_terminal(ws, hid):
    """单线程轮转：wsproto 不是线程安全的，收发必须串行。"""
    def _ws_error(msg):
        try:
            ws.send(json.dumps({"type": "error", "message": msg}, ensure_ascii=False))
        except Exception:
            pass

    if not _origin_allowed():
        _ws_error("Origin 校验失败，拒绝建立终端连接")
        return
    u = auth.current_user()
    if not u:
        _ws_error("未登录，无法打开终端")
        return
    config.set_current_uid(u["id"])
    if not db.get_host(hid):
        _ws_error("服务器不存在或无权限")
        return

    ticket = db.consume_terminal_ticket(request.args.get("ticket"), u["id"], hid)
    if not ticket:
        if not os.environ.get("REKIT_ALLOW_LEGACY_WS"):
            _ws_error("终端票据无效或已使用，请重新打开终端")
            return
        ticket = {"read_only": False}
    read_only = bool(ticket.get("read_only"))
    # A7：命令策略上下文。终端本身属于个人主机，默认按 owner 判定；
    # 从项目页带 pid 打开时按项目角色判定（成员 → 触发 member 规则）。
    policy_pid = request.args.get("pid", type=int) or 0
    policy_role = (db.get_project_role(policy_pid, u["id"]) if policy_pid else "owner") or "owner"

    def _policy_audit(cmd, ev, decision):
        """审计写到项目 owner 名下，owner 在审计页才看得到成员干了什么。"""
        try:
            owner = 0
            if policy_pid:
                p = db.get_project(policy_pid)
                owner = int((p or {}).get("owner_id") or 0)
            db.add_audit(0, "terminal", "命令策略：" + decision,
                         {"command": cmd, "role": policy_role,
                          "operator": u["username"],
                          "action": ev.get("action"),
                          "rule": ev.get("rule"),
                          "normalized": ev.get("normalized")},
                         decision=decision, actor="terminal",
                         uid=owner or u["id"])
        except Exception:
            log.exception("[policy] 终端审计写入失败")

    # A7：行级门禁。字符照常回显，只在回车时判定整行；deny 用 kill-line 抹掉。
    gate = policy.LineGate()
    held = None        # 等待 owner 审批的命令，未批准绝不送进 shell

    def _policy_input(text):
        """返回要转发给 shell 的文本；被拦下的命令在这里就被吃掉。"""
        nonlocal held
        if read_only:
            return text
        out = []
        for kind, payload in gate.feed(text):
            if kind == "text":
                out.append(payload)
                continue
            ev = policy.evaluate(payload, project_id=policy_pid, role=policy_role)
            act = ev["action"]
            if act == "deny":
                out.append("\x15\r")
                out.append("\r\n[策略拒绝] %s（规则：%s）\r\n"
                           % (payload[:200], (ev.get("rule") or {}).get("note") or "内置"))
                _policy_audit(payload, ev, "拒绝")
            elif act == "approve" and policy.needs_owner_approval(ev, policy_role):
                if held:
                    out.append("\x15\r\r\n[策略] 上一条命令仍在等待审批，请稍候\r\n")
                    continue
                row = db.create_command_approval(
                    policy_pid, payload, action="approve", source="terminal",
                    matched_rule=(ev.get("rule") or {}).get("note") or "",
                    requested_by=u["id"], requester_role=policy_role,
                    target_kind="terminal")
                held = {"id": row["id"], "command": payload}
                out.append("\x15\r")
                out.append("\r\n[策略] 已提交审批 #%s，owner 通过后才执行\r\n" % row["id"])
                _policy_audit(payload, ev, "提交审批")
            else:
                out.append("\r")
                if act != "allow":
                    _policy_audit(payload, ev, "放行（%s）" % act)
        return "".join(out)

    def _poll_held():
        """审批有结果前，挂起的命令一个字都不往 shell 里写。"""
        nonlocal held
        if not held:
            return
        try:
            row = db.get_command_approval(held["id"])
        except Exception:
            held = None
            return
        if not row:
            held = None
            return
        status = row.get("status")
        if status == "pending" and float(row.get("expires_at") or 0) <= time.time():
            db.expire_command_approvals()
            try:
                row = db.get_command_approval(held["id"])
                status = (row or {}).get("status") or "expired"
            except Exception:
                status = "expired"
        if status == "approved":
            sess.send(held["command"] + "\r")
            sess.send("\r\n[策略] 审批 #%s 已通过，开始执行\r\n" % row["id"])
            held = None
        elif status in ("rejected", "expired"):
            sess.send("\x15\r")
            sess.send("\r\n[策略] 审批 #%s %s，命令未执行\r\n"
                      % (row["id"], "被拒绝" if status == "rejected" else "超时"))
            held = None

    cols = request.args.get("cols", type=int) or 120
    rows = request.args.get("rows", type=int) or 32
    term_cfg = BOOT_CFG["terminal"]
    rec = None          # T-12 录制器，可由前端控制帧随时开关
    rec_title = ""
    idle_timeout = max(30, int(term_cfg.get("idle_timeout_sec", 900)))
    max_seconds = max(60, int(term_cfg.get("max_seconds", 14400)))
    last_seen = started_at = last_poll = time.time()
    log.info("[ws-term] 连接 host=%s user=%s %sx%s read_only=%s",
                    hid, u["username"], cols, rows, read_only)
    try:
        sess = terminal.TerminalSession(hid, cols, rows)
    except Exception as e:
        log.warning("[ws-term] 会话建立失败: %s: %s", type(e).__name__, e)
        log.exception("终端会话异常")
        try:
            ws.send(json.dumps({"type": "error", "message": crypto.redact(str(e))}, ensure_ascii=False))
        except Exception:
            pass
        return

    reason = "unknown"
    try:
        ws.send(json.dumps({"type": "ready", "host": sess.host["name"],
                            "cols": sess.cols, "rows": sess.rows,
                            "read_only": read_only}, ensure_ascii=False))
    except Exception as e:
        log.warning("[ws-term] ready 帧发送失败: %s: %s", type(e).__name__, e)
        sess.close()
        return

    try:
        while True:
            # simple-websocket 收到对端关闭后会把 connected 置 False
            if not getattr(ws, "connected", True):
                reason = "client closed"
                break

            now = time.time()
            if now - last_seen > idle_timeout or now - started_at > max_seconds:
                reason = "session timeout"
                _ws_error("终端因超时已自动断开")
                break
            if now - last_poll > 0.5:
                last_poll = now
                _poll_held()          # 审批通过后即使没有新输入也能接着执行

            data, ended = sess.read_nowait()
            if data:
                try:
                    ws.send(data)
                except Exception as e:
                    reason = f"send failed: {type(e).__name__}: {e}"
                    break
                if rec is not None:
                    rec.write(data)
                    if rec.stopped:
                        try:
                            ws.send(json.dumps({"type": "record", "recording": False,
                                                "reason": rec.stop_reason,
                                                "bytes": rec.bytes, "frames": rec.frames},
                                               ensure_ascii=False))
                        except Exception:
                            pass
                        rec = None
            if ended:
                reason = "remote shell ended"
                try:
                    ws.send(json.dumps({"type": "exit"}))
                except Exception:
                    pass
                break

            # 有输出积压时不等待前端输入，先把屏幕刷出去
            timeout = 0 if sess.has_pending() else 0.02
            try:
                # 注意：simple-websocket 1.x 超时返回 None，不是抛 TimeoutError
                msg = ws.receive(timeout=timeout)
            except TimeoutError:
                continue
            except Exception as e:
                # 对端正常挂断也会走到这里，别当成异常
                if type(e).__name__ == "ConnectionClosed":
                    reason = "client closed"
                else:
                    reason = f"receive failed: {type(e).__name__}: {e}"
                break
            if msg is None:
                continue

            last_seen = time.time()
            if isinstance(msg, bytes):
                if not read_only:
                    sess.send(_policy_input(msg.decode("utf-8", "ignore")))
                continue

            if msg.startswith("{"):
                try:
                    obj = json.loads(msg)
                except Exception:
                    obj = None
                if isinstance(obj, dict):
                    t = obj.get("type")
                    if t == "input" and not read_only:
                        sess.send(_policy_input(obj.get("data") or ""))
                    elif t == "resize":
                        sess.resize(obj.get("cols"), obj.get("rows"))
                    elif t == "record":
                        want = bool(obj.get("on"))
                        if want and rec is None:
                            rec_title = str(obj.get("title") or sess.host["name"])[:120]
                            rec = recorder.TerminalRecorder(
                                u["id"], hid, title=rec_title, read_only=read_only,
                                step_id=request.args.get("step_id", type=int) or 0,
                                task_id=request.args.get("task_id", type=int) or 0)
                        elif not want and rec is not None:
                            rec.stop("用户停止")
                            rec = None
                        try:
                            ws.send(json.dumps(
                                {"type": "record",
                                 "recording": bool(rec),
                                 "bytes": rec.bytes if rec else 0,
                                 "frames": rec.frames if rec else 0,
                                 "limit": recorder.MAX_BYTES},
                                ensure_ascii=False))
                        except Exception:
                            pass
                    elif t == "ping":
                        try:
                            ws.send(json.dumps({"type": "pong"}))
                        except Exception:
                            pass
                    continue
            if not read_only:
                sess.send(_policy_input(str(msg)))
    except Exception as e:
        reason = f"loop crashed: {type(e).__name__}: {e}"
        log.exception("终端会话异常")
    finally:
        log.info("[ws-term] 关闭 host=%s (%s)", hid, reason)
        if rec is not None:
            try:
                rec.stop("会话结束")
            except Exception:
                pass
        sess.close()
