"""E5 开跑前环境体检：依赖 / 磁盘 / 显存 / 数据路径。

定位与 `rekit doctor` 分工：
- doctor 管「服务 / 账号 / 主机」全局健康；
- envcheck 管「这一次实验、这一台机器」。

约束：
- 每项检查都有超时（默认 10 秒），任何一项自身异常都降级为 warn / fail，
  绝不让体检成为新的失败点；
- 只读：不写审计、不建 run；只在「强制跳过」时由启动接口写审计；
- 结果缓存 10 分钟，同一实验同一主机重复点不重复跑命令。
"""
import json
import re
import shlex
import threading
import time

from core import db
from core.execution import backend, ssh_runner

CACHE_TTL = 600
_MAX_IMPORTS = 10
_ITEM_TIMEOUT = 10

_CACHE = {}
_LOCK = threading.Lock()

_STDLIB = {
    "os", "sys", "json", "time", "math", "random", "re", "datetime", "pathlib",
    "typing", "collections", "itertools", "functools", "argparse", "logging",
    "subprocess", "shutil", "glob", "copy", "csv", "pickle", "sqlite3", "socket",
    "threading", "multiprocessing", "warnings", "traceback", "tempfile", "io",
    "hashlib", "base64", "uuid", "dataclasses", "enum", "abc", "contextlib",
    "unittest", "statistics", "textwrap", "string", "struct", "queue", "signal",
    "platform", "zipfile", "tarfile", "gzip", "urllib", "http", "ssl", "email",
    "secrets", "decimal", "fractions", "numbers", "operator", "heapq", "bisect",
    "weakref", "gc", "inspect", "importlib", "pkgutil", "site", "sysconfig",
}

_IMPORT_RE = re.compile(r"^\s*(?:from\s+([A-Za-z_][\w]*)|import\s+([A-Za-z_][\w]*))",
                        re.M)


def _item(key, label, status, detail, fix=""):
    return {"key": key, "label": label, "status": status,
            "detail": str(detail or "")[:600], "fix": str(fix or "")[:300]}


def _shell_path(path):
    """远端路径的安全写法：展开 ~，其余部分交给 shlex 转义。"""
    text = str(path or "").strip()
    if not text:
        return '""'
    if text == "~":
        return '"$HOME"'
    if text.startswith("~/"):
        rest = text[2:]
        return '"$HOME"/' + shlex.quote(rest) if rest else '"$HOME"'
    return shlex.quote(text)


def _run(client, cmd, timeout=_ITEM_TIMEOUT):
    try:
        code, out, err = ssh_runner.run(client, cmd, timeout=timeout)
        return code, (out or ""), (err or "")
    except Exception as exc:                       # 超时 / 连接断 / 本机异常
        return 124, "", str(exc)


def _cache_key(eid, host_id, ds_ids, params):
    try:
        p = json.dumps(params or {}, ensure_ascii=False, sort_keys=True)
    except Exception:
        p = str(params or "")
    return (int(eid or 0), int(host_id or 0), tuple(sorted(int(x) for x in (ds_ids or []))), p)


def _requirements(exp):
    """从实验代码里提取需要 import 的第三方包（去重、去标准库、限流）。"""
    names = []
    raw = exp.get("code_json") or ""
    try:
        code = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except Exception:
        code = {}
    for f in (code.get("files") or []):
        path = str(f.get("path") or "")
        if not path.endswith(".py"):
            continue
        content = str(f.get("content") or "")
        for top, imp in _IMPORT_RE.findall(content):
            name = (top or imp).strip()
            if not name or name in _STDLIB or name.startswith("_"):
                continue
            if name not in names:
                names.append(name)
    return names[:_MAX_IMPORTS]


def _parse_gpu(out):
    """返回 [(free_mb, total_mb)]，解析失败返回 []。"""
    rows = []
    for line in (out or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2:
            continue
        try:
            rows.append((float(parts[0]), float(parts[1])))
        except (TypeError, ValueError):
            continue
    return rows


def _check_python(client, host):
    py = shlex.quote(str(host.get("python_bin") or "python3"))
    code, out, err = _run(client, f"{py} --version 2>&1")
    text = (out or err or "").strip()
    if code != 0:
        return [_item("python", "解释器", "fail",
                      f"找不到可用的 Python（{host.get('python_bin') or 'python3'}）：{text[:200]}",
                      "在服务器上安装 Python 3，或在主机设置里改 python_bin")]
    checks = [_item("python", "解释器", "ok", text)]
    code, out, err = _run(client, f"{py} -c 'import venv, ensurepip; print(\"ok\")'")
    if code != 0:
        checks.append(_item("venv", "虚拟环境", "fail",
                            f"python -m venv 不可用：{(err or out)[:200]}",
                            "安装 python3-venv（Debian/Ubuntu: apt install python3-venv）"))
    else:
        checks.append(_item("venv", "虚拟环境", "ok", "venv / ensurepip 可用"))
    return checks


def _check_deps(client, host, exp):
    reqs = _requirements(exp)
    if not reqs:
        return [_item("deps", "依赖", "warn", "还没有代码或代码里没有第三方依赖，跳过 import 检查")]
    py = shlex.quote(str(host.get("python_bin") or "python3"))
    missing = []
    for name in reqs:
        code, out, err = _run(client, f"{py} -c 'import {name}' 2>&1")
        if code != 0:
            missing.append(name)
    if missing:
        return [_item("deps", "依赖", "fail",
                      "缺少依赖：" + "、".join(missing[:8]),
                      "pip install -r requirements.txt，或先补 requirements.txt 后再装")]
    return [_item("deps", "依赖", "ok", "已检查 %d 个 import：%s"
                  % (len(reqs), "、".join(reqs[:6])))]


def _check_disk(client, host, params):
    workdir = str(host.get("workdir") or "~/research-runs")
    try:
        need = max(0.0, float((params or {}).get("disk_gb") or 1.0))
    except (TypeError, ValueError):
        need = 1.0
    qwork = _shell_path(workdir)
    code, out, err = _run(
        client, f"mkdir -p {qwork} 2>/dev/null; "
                f"df -Pk {qwork} 2>/dev/null | tail -1")
    if code != 0 or not out.strip():
        return [_item("disk", "磁盘", "warn",
                      f"无法读取工作目录 {workdir} 的磁盘余量：{(err or out)[:160]}",
                      "确认工作目录存在且当前用户可读写")]
    parts = out.split()
    try:
        avail_gb = float(parts[3]) / 1024.0 / 1024.0
    except (IndexError, ValueError):
        return [_item("disk", "磁盘", "warn", f"磁盘信息无法解析：{out.strip()[:160]}")]
    if avail_gb < max(0.2, need * 0.2):
        return [_item("disk", "磁盘", "fail",
                      f"剩余 {avail_gb:.2f} GB，低于本次预估 {need:.1f} GB 的安全线",
                      "清理工作目录或换一台磁盘更大的主机")]
    if avail_gb < need:
        return [_item("disk", "磁盘", "warn",
                      f"剩余 {avail_gb:.2f} GB，低于本次预估 {need:.1f} GB",
                      "清理旧产物 / 换大磁盘主机；磁盘不足可能导致部署中途失败")]
    return [_item("disk", "磁盘", "ok", f"剩余 {avail_gb:.1f} GB（预估需要 {need:.1f} GB）")]


def _check_gpu(client, host, params):
    try:
        need = max(0.0, float((params or {}).get("gpu_gb") or 0))
    except (TypeError, ValueError):
        need = 0.0
    code, out, err = _run(
        client, "nvidia-smi --query-gpu=memory.free,memory.total "
                "--format=csv,noheader,nounits 2>/dev/null")
    gpus = _parse_gpu(out) if code == 0 else []
    if not gpus:
        if need > 0:
            return [_item("gpu", "显存", "fail",
                          f"要求 {need:.1f} GB 显存，但没有检测到可用 GPU",
                          "确认 nvidia-smi 可用、驱动已装；或改用有 GPU 的主机")]
        return [_item("gpu", "显存", "ok", "未要求 GPU；本机没有检测到 nvidia-smi")]
    free_mb = max(f[0] for f in gpus)
    total_mb = max(f[1] for f in gpus)
    free_gb = free_mb / 1024.0
    if need > 0 and free_gb < need:
        return [_item("gpu", "显存", "fail",
                      f"要求 {need:.1f} GB，最大空闲仅 {free_gb:.1f} GB（共 {total_mb / 1024:.1f} GB）",
                      "等 GPU 空闲、换卡，或调低 batch / 模型规模")]
    return [_item("gpu", "显存", "ok",
                  f"最大空闲 {free_gb:.1f} GB / 共 {total_mb / 1024:.1f} GB"
                  + (f"；本次要求 {need:.1f} GB" if need else ""))]


def _check_data(client, exp, ds_ids):
    ids = [int(x) for x in (ds_ids or []) if str(x).isdigit()]
    if not ids:
        return [_item("data", "数据", "ok", "本次没有绑定项目数据版本")]
    rows = []
    for did in ids:
        row = db.q1("SELECT * FROM project_datasets WHERE id=?", (did,))
        if row:
            rows.append(dict(row))
    if not rows:
        return [_item("data", "数据", "warn", "选择的数据版本不存在或已被删除")]
    checks = []
    for row in rows:
        url = str(row.get("url") or "").strip()
        name = row.get("name") or ("#%s" % row.get("id"))
        if not url:
            checks.append(_item("data:%s" % name, "数据「%s」" % name, "warn",
                                "没有登记路径 / URL，无法校验"))
            continue
        if "://" in url:
            checks.append(_item("data:%s" % name, "数据「%s」" % name, "warn",
                                "外部 URL 不在体检中下载校验：%s" % url[:160],
                                "在部署脚本里自行确认下载可达"))
            continue
        qurl = _shell_path(url)
        code, out, err = _run(client, f"test -e {qurl} && echo ok || echo missing")
        if "ok" in out:
            code2, out2, _ = _run(client, f"test -r {qurl} && echo r || echo x")
            if "r" not in out2:
                checks.append(_item("data:%s" % name, "数据「%s」" % name, "fail",
                                    f"路径存在但不可读：{url}", "检查文件权限"))
            else:
                checks.append(_item("data:%s" % name, "数据「%s」" % name, "ok",
                                    f"路径存在且可读：{url}"))
        else:
            checks.append(_item("data:%s" % name, "数据「%s」" % name, "fail",
                                f"路径不存在：{url}",
                                "确认数据集已上传 / 路径没有写错"))
    # G2：有文件清单时再查跨 split 重复；严格模式（项目设置）下把重复当阻塞项。
    try:
        from core.integration import data_manifest
        strict = db.dataset_check_strict(exp.get("project_id") or 0)
        extra, _has_fail = data_manifest.check_for_datasets(
            exp.get("project_id") or 0, ids, strict=strict)
        checks += extra
    except Exception as exc:
        checks.append(_item("data:manifest", "数据清单", "warn",
                            f"重叠检查未能完成：{exc}",
                            "可稍后重试；这不代表数据有问题"))
    return checks


def _check_ports(client, params):
    ports = []
    for p in ((params or {}).get("ports") or []):
        try:
            ports.append(int(p))
        except (TypeError, ValueError):
            continue
    if not ports:
        return []
    checks = []
    for port in ports[:8]:
        code, out, err = _run(client, f"ss -ltn 2>/dev/null | grep -q ':{port} ' && echo used || true")
        if "used" in out:
            checks.append(_item("port:%s" % port, "端口 %s" % port, "warn",
                                "已被占用", "换一个端口或先停掉占用它的进程"))
        else:
            checks.append(_item("port:%s" % port, "端口 %s" % port, "ok", "空闲"))
    return checks


def run(eid, host_id, dataset_ids=None, params=None, force=False, uid=None):
    """执行体检。host 由调用方校验归属后传入 host_id。"""
    eid, host_id = int(eid), int(host_id or 0)
    exp = db.get_experiment(eid, uid=uid)
    if not exp:
        raise ValueError("实验不存在")
    key = _cache_key(eid, host_id, dataset_ids, params)
    now = time.time()
    if not force:
        with _LOCK:
            hit = _CACHE.get(key)
        if hit and now - hit[0] < CACHE_TTL:
            result = dict(hit[1])
            result["cached"] = True
            return result
    host = db.get_host(host_id, uid=uid, include_secrets=True) if host_id else None
    if not host:
        result = {
            "ok": False, "cached": False, "checked_at": now,
            "host": {"id": host_id, "name": ""},
            "checks": [_item("host", "主机", "fail", "主机不存在或不属于当前账号")],
            "summary": "主机不可用，体检未执行",
        }
        return result
    checks = []
    client = None
    try:
        client = backend.connect(host, timeout=_ITEM_TIMEOUT)
    except Exception as exc:
        result = {
            "ok": False, "cached": False, "checked_at": now,
            "host": {"id": host_id, "name": host.get("name") or ""},
            "checks": [_item("host", "主机连接", "fail",
                             f"连不上 {host.get('host')}：{exc}",
                             "检查网络 / 端口 / 账号密码，或先在服务器页点「测试连接」")],
            "summary": "主机连不上，其余检查已跳过",
        }
        return result
    try:
        checks += _check_python(client, host)
        checks += _check_deps(client, host, exp)
        checks += _check_disk(client, host, params)
        checks += _check_gpu(client, host, params)
        checks += _check_data(client, exp, dataset_ids)
        checks += _check_ports(client, params)
    except Exception as exc:                       # 任何未预期异常都降级
        checks.append(_item("__envcheck__", "体检自身", "warn",
                            f"部分检查未能完成：{exc}",
                            "可稍后重试；这是体检工具的问题，不代表实验不能跑"))
    finally:
        if client is not None and not getattr(client, "is_local", False):
            try:
                backend.drop(host)
            except Exception:
                pass
    fails = [c for c in checks if c["status"] == "fail"]
    warns = [c for c in checks if c["status"] == "warn"]
    if fails:
        summary = "有 %d 项阻塞项需要先处理：%s" % (
            len(fails), "、".join(c["label"] for c in fails[:4]))
    elif warns:
        summary = "可以开跑，但有 %d 项提醒：%s" % (
            len(warns), "、".join(c["label"] for c in warns[:4]))
    else:
        summary = "全部检查通过"
    result = {
        "ok": not fails, "cached": False, "checked_at": now,
        "host": {"id": host_id, "name": host.get("name") or ""},
        "checks": checks, "summary": summary,
        "fails": [c["key"] for c in fails], "warns": [c["key"] for c in warns],
    }
    with _LOCK:
        _CACHE[key] = (now, result)
        if len(_CACHE) > 200:                       # 简单上限，避免长期占内存
            for k in list(_CACHE)[:50]:
                _CACHE.pop(k, None)
    return result


def clear_cache():
    with _LOCK:
        _CACHE.clear()
