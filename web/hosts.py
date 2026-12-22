"""主机路由：/api/hosts*（增删改查、连通性自检、单价、GPU 进程）。

从 app.py 拆出的第六批之二。密码/私钥等敏感字段在 core.storage.db 的
_host_public 白名单里就被过滤掉了，这里拿到的永远是脱敏后的 dict。
"""
import re
import threading

from flask import Blueprint, jsonify, request

from core import crypto, db, ssh_runner
from web.deps import _elapsed_text, _fail, _host_activity_by_host, own_host_or_404

bp = Blueprint("hosts", __name__)


@bp.get("/api/hosts/<int:hid>/cost-estimate")
def api_host_cost_estimate(hid):
    """跑前成本预估：按该主机历史卡时给区间（不拦截启动）。"""
    own_host_or_404(hid)
    try:
        eid = int(request.args.get("experiment_id") or 0)
    except (TypeError, ValueError):
        eid = 0
    est = db.predict_run_cost(hid, eid or None)
    return jsonify(est)


@bp.get("/api/hosts")
def api_hosts():
    return jsonify(db.list_hosts())


def _scan_python_processes(host):
    """SSH 到目标机器扫 Python 进程；结果短缓存，避免页面轮询频繁连 SSH。"""
    key = (host["id"], host["host"], host["port"], host["username"])
    now_ts = db.now()
    with _PROCESS_CACHE_LOCK:
        cached = _PROCESS_CACHE.get(key)
        if cached and now_ts - cached["ts"] < _PROCESS_CACHE_TTL:
            return cached["items"]

    client = ssh_runner.connect(host, timeout=8)
    try:
        code, out, err = ssh_runner.run(
            client, "ps -eo pid,ppid,etimes,pcpu,pmem --no-headers", timeout=12)
        if code != 0:
            raise RuntimeError((err or "远程 ps 执行失败").strip())

        metas, pids = [], []
        for line in out.splitlines():
            parts = line.strip().split()
            if len(parts) < 5 or not parts[0].isdigit() or not parts[1].isdigit():
                continue
            pid, ppid, etimes, cpu, mem = parts[:5]
            metas.append((pid, ppid, etimes, cpu, mem))
            pids.append(pid)

        # ps 的 args 在非 UTF-8 locale 下会把中文路径变成 "?"；
        # /proc/<pid>/cmdline 是原始字节，能正确保留中文路径。
        cmds = {}
        if pids:
            cmdline_cmd = ("for p in " + " ".join(pids) +
                           "; do printf '%s\\t' \"$p\"; "
                           "tr '\\0' ' ' < /proc/$p/cmdline 2>/dev/null || true; echo; done")
            code2, out2, _ = ssh_runner.run(client, cmdline_cmd, timeout=12)
            if code2 == 0:
                for ln in out2.splitlines():
                    if "\t" in ln:
                        pid, cmd = ln.split("\t", 1)
                        cmds[pid.strip()] = cmd.strip()
            if not cmds:
                code3, out3, _ = ssh_runner.run(
                    client, "LANG=C.UTF-8 LC_ALL=C.UTF-8 ps -eo pid,args --no-headers",
                    timeout=12)
                if code3 == 0:
                    for ln in out3.splitlines():
                        parts = ln.strip().split(None, 1)
                        if len(parts) == 2 and parts[0].isdigit():
                            cmds[parts[0]] = parts[1]
    finally:
        client.close()

    items = []
    for pid, ppid, etimes, cpu, mem in metas:
        cmd = cmds.get(pid, "")
        if not cmd:
            continue
        low = cmd.lower()
        if not _PY_CMD_RE.search(cmd):
            continue
        if ".py" not in cmd and " -m " not in low:
            continue
        if any(x in low for x in ("ps -eo", "grep ", "bash -lc", "sshd:")):
            continue
        if any(x in low for x in _LIBRARY_PATH_HINTS):
            continue
        script = _extract_script(cmd)
        try:
            cpu_s = f"{float(cpu):.1f}%"
            mem_s = f"{float(mem):.1f}%"
        except ValueError:
            cpu_s = mem_s = "—"
        items.append((float(etimes or 0), {
            "pid": pid,
            "ppid": ppid,
            "script": script[:200],
            "command": cmd[:300],
            "elapsed": _elapsed_text(now_ts - float(etimes or 0), now_ts),
            "cpu": cpu_s,
            "mem": mem_s,
            "progress": {"percent": None, "text": "手动脚本，进度未知",
                         "source": "进程扫描"},
        }))
    items.sort(key=lambda x: x[0])
    items = [item for _, item in items][:20]

    with _PROCESS_CACHE_LOCK:
        _PROCESS_CACHE[key] = {"ts": db.now(), "items": items}
    return items


@bp.get("/api/hosts/activity")
def api_hosts_activity():
    """服务器页轮询用：按 host 返回当前运行脚本与进度。"""
    return jsonify({"hosts": _host_activity_by_host(), "server_now": db.now()})


@bp.get("/api/hosts/<int:hid>/processes")
def api_host_processes(hid):
    """扫描目标服务器上手动运行的 Python 脚本，不写入数据库。"""
    own_host_or_404(hid)
    host = db.get_host(hid, include_secrets=True)
    try:
        return jsonify({"ok": True, "processes": _scan_python_processes(host),
                        "scanned_at": db.now()})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502, processes=[])


@bp.post("/api/hosts")
def api_add_host():
    d = request.get_json(force=True)
    for k in ("name", "host", "username"):
        if not (d.get(k) or "").strip():
            return jsonify({"error": f"{k} 不能为空"}), 400
    if d.get("auth_type") == "key" and not d.get("key_path"):
        return jsonify({"error": "使用密钥登录需要填写私钥路径"}), 400
    if d.get("auth_type") != "key" and not d.get("password"):
        return jsonify({"error": "使用密码登录需要填写密码"}), 400
    try:
        price = float(d.get("gpu_price_per_hour") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "GPU 单价需为数字"}), 400
    if price < 0:
        return jsonify({"error": "GPU 单价不能为负"}), 400
    hid = db.add_host(d)
    return jsonify({"id": hid})


@bp.post("/api/hosts/<int:hid>")
@bp.put("/api/hosts/<int:hid>")
def api_update_host(hid):
    """R6：编辑服务器配置，不用删了重建。

    密码 / 私钥路径留空表示不修改；切换认证方式时校验新凭据是否可用。
    """
    host = own_host_or_404(hid)
    if (host.get("kind") or "ssh") == "local":
        return jsonify({"error": "「本机」是内置执行位置，不能编辑"}), 400
    d = request.get_json(force=True) or {}
    for k in ("name", "host", "username"):
        if not str(d.get(k) or "").strip():
            return jsonify({"error": f"{k} 不能为空"}), 400
    existing = db.get_host(hid, include_secrets=True) or {}
    auth_type = d.get("auth_type") or existing.get("auth_type") or "password"
    if auth_type == "key":
        if not (str(d.get("key_path") or "").strip() or existing.get("key_path")):
            return jsonify({"error": "使用密钥登录需要填写私钥路径"}), 400
    else:
        if not (str(d.get("password") or "") or existing.get("password")):
            return jsonify({"error": "使用密码登录需要填写密码"}), 400
    try:
        price = float(d.get("gpu_price_per_hour") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "GPU 单价需为数字"}), 400
    if price < 0:
        return jsonify({"error": "GPU 单价不能为负"}), 400
    if not db.update_host(hid, d):
        return jsonify({"error": "保存失败：服务器不存在或无权修改"}), 400
    return jsonify({"ok": True, "host": db.get_host(hid)})


@bp.delete("/api/hosts/<int:hid>")
def api_del_host(hid):
    own_host_or_404(hid)
    if not db.delete_host(hid):
        return jsonify({"error": "「本机」是内置执行位置，不能删除"}), 400
    return jsonify({"ok": True})


@bp.post("/api/hosts/<int:hid>/price")
def api_host_price(hid):
    """F14：设置单卡单价，成本核算的输入。"""
    own_host_or_404(hid)
    d = request.get_json(force=True) or {}
    if not db.set_host_price(hid, d.get("price")):
        return jsonify({"error": "单价需为不小于 0 的数字"}), 400
    return jsonify({"ok": True, "price": float(d.get("price"))})


@bp.post("/api/hosts/<int:hid>/test")
def api_test_host(hid):
    own_host_or_404(hid)
    host = db.get_host(hid, include_secrets=True)
    try:
        info = ssh_runner.test_connection(host)
        if str(host.get("scheduler") or "").lower() == "slurm":
            try:
                from core.execution import backend
                client = backend.connect(host, timeout=15)
                rc, out, err = ssh_runner.run(client, "sbatch --version 2>&1", timeout=10)
                text = (out or err or "").strip()
                info["scheduler"] = "slurm"
                info["slurm"] = text[:200]
                info["slurm_ok"] = int(rc) == 0
            except Exception as exc:
                info["scheduler"] = "slurm"
                info["slurm_ok"] = False
                info["slurm"] = str(exc)[:200]
        return jsonify({"ok": True, "info": info})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)


def _probe_host_from_form(d):
    """把添加/编辑服务器表单里的连接参数组装成临时 host（不落库）。

    编辑已有主机（带 host_id）时，密码 / 私钥路径留空沿用已保存的值，与「保存
    修改」语义一致；切换认证方式时不沿用另一种凭据。返回 (host, error)。
    """
    from core.execution import browse as browse_mod
    try:
        hid = int(d.get("host_id") or 0)
    except (TypeError, ValueError):
        return None, "host_id 非法"
    existing = {}
    if hid:
        own_host_or_404(hid)
        existing = db.get_host(hid, include_secrets=True) or {}
        if (existing.get("kind") or "ssh") == "local":
            return None, "「本机」不需要填写 SSH 连接"
    hostname = str(d.get("host") or "").strip()
    username = str(d.get("username") or "").strip()
    if not hostname:
        return None, "请先填写服务器地址"
    if not username:
        return None, "请先填写用户名"
    try:
        port = int(d.get("port") or 22)
    except (TypeError, ValueError):
        return None, "端口需为数字"
    if not (1 <= port <= 65535):
        return None, "端口需在 1–65535 之间"
    auth_type = d.get("auth_type") or existing.get("auth_type") or "password"
    if auth_type not in ("password", "key"):
        auth_type = "password"
    password = str(d.get("password") or "")
    key_path = str(d.get("key_path") or "").strip()
    same_auth = auth_type == (existing.get("auth_type") or "password")
    if hid and same_auth:
        if not password:
            password = str(existing.get("password") or "")
        if not key_path:
            key_path = str(existing.get("key_path") or "")
    if auth_type == "key":
        if not key_path:
            return None, "使用密钥登录需要填写私钥路径"
    elif not password:
        return None, "使用密码登录需要填写密码"
    workdir = (str(d.get("workdir") or "").strip()
               or str(existing.get("workdir") or "").strip()
               or browse_mod.DEFAULT_WORKDIR)
    python_bin = (str(d.get("python_bin") or "").strip()
                  or str(existing.get("python_bin") or "").strip() or "python3")
    return {
        "id": hid, "kind": "ssh",
        "name": str(d.get("name") or existing.get("name") or hostname).strip() or hostname,
        "host": hostname, "port": port, "username": username,
        "auth_type": auth_type, "password": password, "key_path": key_path,
        "python_bin": python_bin, "workdir": workdir,
        "scheduler": ("slurm"
                      if str(d.get("scheduler") or existing.get("scheduler") or "").lower() == "slurm"
                      else "none"),
    }, None


@bp.post("/api/hosts/probe")
def api_probe_host():
    """服务器表单的工作目录下拉框：自动测试连接并列出候选目录。

    打开下拉框时前端自动调用。用表单里的连接参数新开 SSH 连接（不落库），
    校验凭据、采集环境信息并列出目录；编辑已有主机时密码 / 私钥可留空。
    """
    from core.execution import browse as browse_mod
    d = request.get_json(silent=True) or {}
    host, err = _probe_host_from_form(d)
    if err:
        return _fail(err, 400)
    try:
        data, info = browse_mod.probe(host, path=d.get("path") or "")
    except browse_mod.BrowseError as e:
        return _fail(str(e), 400)
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    out = {"ok": True, "info": info}
    out.update(data)
    return jsonify(out)


def _ssh_hosts():
    return [h for h in db.list_hosts() if (h.get("kind") or "ssh") != "local"]


def _resolve_exec_host(hid, local):
    """把「没带 host_id」收敛成一个可用主机。

    - local=1 → 本机；
    - 只带一台 SSH 服务器 → 就用它（前端偶发丢 host_id 时也不至于直接报错）；
    - 多台 → 返回 0，让调用方提示用户明确选择。
    """
    if hid:
        return int(hid), False
    if local:
        return db.ensure_local_host(), True
    hosts = _ssh_hosts()
    if len(hosts) == 1:
        return int(hosts[0]["id"]), False
    return 0, False


def _no_host_error():
    hosts = _ssh_hosts()
    if hosts:
        return jsonify({"error": "有多台服务器，请先选择一台：%s" %
                                 "、".join(h.get("name") or ("#%s" % h.get("id")) for h in hosts)}), 400
    return jsonify({"error": "还没有服务器：先在「服务器」页添加，或在「跑在哪」选本机"}), 400


@bp.post("/api/download-check")
def api_download_check():
    """创建实验前探测目标机器能否下载 HF 数据集/模型。

    请求体：{"host_id": 3} 或 {"exec_target": "local"}；返回三个站点的连通性
    与建议来源（hf-mirror / modelscope），前端据此预选下载源。
    """
    d = request.get_json(silent=True) or {}
    try:
        hid = int(d.get("host_id") or 0)
    except (TypeError, ValueError):
        hid = 0
    local = str(d.get("exec_target") or "") == "local"
    hid, local = _resolve_exec_host(hid, local)
    if not hid:
        return _no_host_error()
    if not db.get_host(hid):
        return jsonify({"error": "服务器不存在或不属于你"}), 400
    host = db.get_host(hid, include_secrets=True)
    from core.integration import download_check
    res = download_check.check(host)
    if not res.get("ok"):
        return _fail(res.get("summary") or res.get("error") or "检测失败", 502)
    return jsonify(res)


@bp.post("/api/gpu-check")
def api_gpu_check():
    """检测目标机器是否有可用 GPU；与下载检测共用同一套主机解析。"""
    d = request.get_json(silent=True) or {}
    try:
        hid = int(d.get("host_id") or 0)
    except (TypeError, ValueError):
        hid = 0
    local = str(d.get("exec_target") or "") == "local"
    hid, local = _resolve_exec_host(hid, local)
    if not hid:
        return _no_host_error()
    host = db.get_host(hid, include_secrets=True)
    if not host:
        return jsonify({"error": "服务器不存在或不属于你"}), 400
    from core.execution import gpu_probe
    res = gpu_probe.check(host)
    if not res.get("ok"):
        return _fail(res.get("summary") or res.get("error") or "检测失败", 502)
    return jsonify(res)


def _browse_target(args):
    """从 query/JSON 里解析 host_id / local，返回 (host_id, local)。"""
    try:
        hid = int(args.get("host_id") or 0)
    except (TypeError, ValueError):
        hid = 0
    local = str(args.get("local") or "").lower() in ("1", "true", "yes")
    if hid:
        own_host_or_404(hid)
        return hid, False
    hid, local = _resolve_exec_host(0, local)
    return hid, local


@bp.get("/api/browse")
def api_browse():
    """可视化选目录：列出一层子目录，供「代码放哪」弹窗逐级选择。"""
    from core.execution import browse as browse_mod
    hid, local = _browse_target(request.args)
    if not hid:
        return _no_host_error()
    try:
        data = browse_mod.browse(host_id=hid, local=local,
                                 path=request.args.get("path") or "")
    except browse_mod.BrowseError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    return jsonify(data)


@bp.post("/api/browse/mkdir")
def api_browse_mkdir():
    """在选中的目录下新建一个文件夹。"""
    from core.execution import browse as browse_mod
    d = request.get_json(silent=True) or {}
    hid, local = _browse_target(d)
    if not hid:
        return _no_host_error()
    try:
        path = browse_mod.mkdir(host_id=hid, local=local,
                                parent=d.get("path") or "", name=d.get("name") or "")
    except browse_mod.BrowseError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    return jsonify({"ok": True, "path": path})


_PROCESS_CACHE = {}
_PROCESS_CACHE_TTL = 15
_PROCESS_CACHE_LOCK = threading.Lock()
_PY_CMD_RE = re.compile(r"(^|[\s/])python([0-9.]*)($|\s)", re.I)
_PY_SCRIPT_RE = re.compile(r"""(?:^|\s)(['"]?)([^\s'"]+\.py)\1""")
_LIBRARY_PATH_HINTS = (
    "site-packages/", "dist-packages/", "torch/_inductor/", "compile_worker",
    "multiprocessing.spawn", "multiprocessing.resource_tracker",
    "/init/jupyter/", "jupyter_config.py", "ipykernel_launcher",
)


def _extract_script(cmd):
    for m in _PY_SCRIPT_RE.finditer(cmd):
        token = m.group(2)
        if token.startswith("-") or "=" in token:
            continue
        return token
    m = re.search(r"-m\s+([^\s]+)", cmd, re.I)
    if m:
        return "module:" + m.group(1)
    return cmd.split()[0] if cmd.split() else "python"
