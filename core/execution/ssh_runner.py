"""SSH 远程执行引擎：上传代码 → 建环境 → 后台启动 → 轮询状态 → 增量读日志。

设计要点：
- 长任务（pip install / 训练）一律后台跑 + 轮询退出码文件，避免 SSH 通道超时。
- 每个 poll 新建一条 SSH 连接（3 秒一次，开销可接受），避免长时间空闲被中断。
- 日志用 sftp 按 offset 增量读，不会把整个日志反复拉回来。
"""
import json
import logging
import math
import os
import posixpath
import random
import re
import shlex
import socket
import threading
import time

import paramiko

import config
from core import db, workspace

METRIC_RE = re.compile(r"@@METRIC\s+(.+)$")
KV_RE = re.compile(r"(\w+)\s*=\s*\"?([^\s\"]+)\"?")
FALLBACK_METRIC_RE = re.compile(
    r"\b(loss|acc|accuracy|f1|auc|precision|recall|bleu|rouge-?[lL1]|exact_match|em|map)\b"
    r"\s*[:=]\s*(-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)", re.I)

MAX_LINE_CHARS = 4096                     # 单行日志上限，超出截断
_PARSE_WARN = {}                          # run_id -> 解析告警次数
_PARSE_WARN_LOCK = threading.Lock()
# H3：run 是不是试跑。日志每行都会问一次，缓存住，避免重复查库
_SMOKE_RUNS = {}
_SMOKE_LOCK = threading.Lock()


class SSHError(Exception):
    pass


def connect(host, timeout=20):
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    kw = dict(
        hostname=host["host"],
        port=int(host.get("port") or 22),
        username=host["username"],
        timeout=timeout,
        banner_timeout=timeout,
        auth_timeout=timeout,
        allow_agent=False,
        look_for_keys=False,
    )
    if host.get("auth_type") == "key":
        kw["key_filename"] = os.path.expanduser(host.get("key_path") or "~/.ssh/id_rsa")
        if host.get("password"):
            kw["passphrase"] = host["password"]
    else:
        kw["password"] = host.get("password") or ""
    try:
        client.connect(**kw)
    except paramiko.AuthenticationException:
        raise SSHError("SSH 认证失败，检查用户名/密码/私钥")
    except socket.timeout:
        raise SSHError(f"连接 {host['host']}:{kw['port']} 超时，检查网络或端口")
    except Exception as e:
        raise SSHError(f"SSH 连接失败：{e}")
    return client


# ---------- 连接复用（带 keepalive 与失效检测） ----------
_client_cache = {}
_cache_lock = threading.Lock()
_CACHE_TTL = 240  # 4 分钟复用窗口


def _host_key(host):
    return f"{host['host']}:{host.get('port', 22)}:{host['username']}:{host.get('auth_type', 'password')}"


def _alive(client):
    try:
        transport = client.get_transport()
        return bool(transport and transport.is_active())
    except Exception:
        return False


def get_cached_client(host, timeout=20):
    """复用同一台主机上的 SSH 连接，减少每轮握手。失效时重建。"""
    key = _host_key(host)
    with _cache_lock:
        entry = _client_cache.get(key)
        now = time.time()
        if entry and now - entry["ts"] < _CACHE_TTL and _alive(entry["client"]):
            entry["ts"] = now
            return entry["client"]
        if entry and entry["client"]:
            try:
                entry["client"].close()
            except Exception:
                pass
    client = connect_with_retry(host, timeout=timeout)
    try:
        transport = client.get_transport()
        if transport:
            transport.set_keepalive(30)  # 每 30s 心跳，防止空闲断开
    except Exception:
        pass
    with _cache_lock:
        _client_cache[key] = {"client": client, "ts": time.time()}
    return client


def drop_cached_client(host):
    key = _host_key(host)
    with _cache_lock:
        entry = _client_cache.pop(key, None)
    if entry and entry["client"]:
        try:
            entry["client"].close()
        except Exception:
            pass


def clear_client_cache():
    with _cache_lock:
        entries = list(_client_cache.values())
        _client_cache.clear()
    for entry in entries:
        try:
            entry["client"].close()
        except Exception:
            pass


def connect_with_retry(host, timeout=20, retries=3, base_delay=1.0):
    """连接失败时指数退避重试；认证失败不重试。"""
    last = None
    for attempt in range(retries + 1):
        try:
            return connect(host, timeout=timeout)
        except SSHError as e:
            last = e
            if "认证失败" in str(e):
                raise  # 认证问题重试无意义
            if attempt < retries:
                time.sleep(base_delay * (2 ** attempt) + random.uniform(0, 0.3))
    raise last


# ---------- SFTP 断点续传 ----------
def upload_file(sftp, local_path, remote_path, emit=None, chunk=128 * 1024):
    """大文件断点续传：先比对远端 .part 大小，从断点继续，最后原子重命名。"""
    size = os.path.getsize(local_path)
    part = remote_path + ".part"
    offset = 0
    try:
        offset = int(sftp.stat(part).st_size)
    except IOError:
        offset = 0
    # 远端已完成且大小一致则跳过
    try:
        if int(sftp.stat(remote_path).st_size) == size:
            if emit:
                emit(f"跳过未变更文件：{os.path.basename(remote_path)}")
            return
    except IOError:
        pass
    if offset > size:  # 远端脏数据，从头来
        offset = 0
    mode = "ab" if offset else "wb"
    with open(local_path, "rb") as lf, sftp.open(part, mode) as rf:
        if offset:
            lf.seek(offset)
            if emit:
                emit(f"断点续传 {os.path.basename(remote_path)}：从 {offset} B 继续")
        while True:
            data = lf.read(chunk)
            if not data:
                break
            rf.write(data)
    sftp.rename(part, remote_path)
    if emit:
        emit(f"上传 {os.path.basename(remote_path)} ({size} B)")


def run(client, cmd, timeout=60, login_shell=True):
    """执行命令并返回 (exit_code, stdout, stderr)。"""
    full = f"bash -lc {shlex.quote(cmd)}" if login_shell else cmd
    try:
        stdin, stdout, stderr = client.exec_command(full, timeout=timeout)
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        code = stdout.channel.recv_exit_status()
        return code, out, err
    except socket.timeout:
        raise SSHError("远程命令超时")


def _connect_any(host, timeout=20):
    """按执行后端取连接：SSH 走连接池，本机返回本地 client（延迟导入避免循环依赖）。"""
    from core.execution import backend as _backend
    return _backend.connect(host, timeout=timeout)


def connection_info(client, host):
    """在一条已连上的连接上采集环境信息（连通性自检用，不负责关连接）。"""
    info = {}
    code, out, _ = run(client, "uname -srm; echo '---'; nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo '?'; "
                               "echo '---'; free -g 2>/dev/null | head -2; echo '---'; "
                               f"{host.get('python_bin') or 'python3'} --version 2>&1; echo '---'; "
                               "nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>/dev/null || echo 'no-gpu'")
    parts = [p.strip() for p in out.split("---")]
    info["os"] = parts[0] if parts else ""
    info["cpu"] = parts[1] if len(parts) > 1 else ""
    info["mem"] = parts[2] if len(parts) > 2 else ""
    info["python"] = parts[3] if len(parts) > 3 else ""
    info["gpu"] = parts[4] if len(parts) > 4 else "no-gpu"
    info["has_gpu"] = "no-gpu" not in info["gpu"] and info["gpu"].strip() != ""
    return info


def test_connection(host):
    """连通性自检，返回环境信息（本机走本地执行，命令保持一致）。"""
    client = _connect_any(host)
    try:
        return connection_info(client, host)
    finally:
        client.close()


# ---------- 部署 ----------

SETUP_SH = r"""#!/usr/bin/env bash
cd "$(dirname "$0")" || exit 1
rm -f .setup.exit
PYBASE=__PYBASE__
FAIL=0

echo "[setup] 基础解释器: $($PYBASE --version 2>&1)"

if [ ! -x .venv/bin/python ]; then
  echo "[setup] 创建虚拟环境 .venv"
  $PYBASE -m venv .venv 2>&1 | tail -20
  if [ ! -x .venv/bin/python ]; then
    echo "[setup] venv 创建失败（可能缺 python3-venv），退化为系统 Python"
  fi
fi

PY=".venv/bin/python"
PIP=".venv/bin/pip"
[ -x "$PY" ] || PY="$PYBASE"
if [ -x "$PIP" ]; then
  $PIP install --upgrade pip -q 2>&1 | tail -3
fi

if [ -s requirements.txt ] && grep -qEv '^\s*(#|$)' requirements.txt; then
  echo "[setup] 安装依赖（这一步可能比较久）"
  INDEX="${PIP_INDEX_URL:-https://pypi.tuna.tsinghua.edu.cn/simple}"
  if [ -x "$PIP" ]; then
    $PIP install -i "$INDEX" --timeout 120 -r requirements.txt 2>&1 | tail -40
    rc=${PIPESTATUS[0]}
    if [ "$rc" != "0" ]; then
      echo "[setup] 镜像源安装失败(rc=$rc)，改用默认源重试"
      $PIP install --timeout 120 -r requirements.txt 2>&1 | tail -40
      rc=${PIPESTATUS[0]}
    fi
  else
    $PY -m pip install -i "$INDEX" --timeout 120 -r requirements.txt 2>&1 | tail -40
    rc=${PIPESTATUS[0]}
  fi
  if [ "$rc" != "0" ]; then
    echo "[setup] ✕ 依赖安装失败 rc=$rc"
    FAIL=1
  else
    echo "[setup] ✓ 依赖安装完成"
  fi
else
  echo "[setup] requirements.txt 为空，跳过依赖安装"
fi

echo "[setup] 环境信息"
$PY -c "import sys; print('[setup] python', sys.version.split()[0])" 2>&1
$PY -c "import torch; print('[setup] torch', torch.__version__, 'cuda', torch.cuda.is_available())" 2>&1 | tail -2

echo "$FAIL" > .setup.exit
echo "[setup] done (exit=$FAIL)"
"""

RUN_SH = r"""#!/usr/bin/env bash
cd "$(dirname "$0")" || exit 1
rm -f .run.exit
PY=".venv/bin/python"
[ -x "$PY" ] || PY=__PYBASE__
echo "$$" > .run.pid
date +%s > .run.start
export SEED=__SEED__
__SMOKE_ENV__
__DL_ENV__
__PARAMS__
echo "[run] $(date '+%F %T') 启动 $PY __ENTRY__ seed=$SEED"
"$PY" -u __ENTRY__
code=$?
echo "[run] $(date '+%F %T') 进程结束 exit_code=$code"
echo "$code" > .run.exit
rm -f .run.pid
exit $code
"""


def _resolve_remote_home(client, path, is_local=False):
    """把 ``~/x`` 展开成远端真实家目录。

    paramiko 的 SFTP 不认 ``~``；而主机默认 workdir 就是 ``~/research-runs``。
    不展开的话会真的在当前目录下建一个名为 ``~`` 的文件夹。本机执行直接
    os.path.expanduser，远端执行时问一次 `$HOME`。
    """
    path = str(path or "")
    if not (path == "~" or path.startswith("~/")):
        return path
    if is_local:
        return os.path.expanduser(path)
    try:
        rc, out, _ = run(client, 'printf %s "$HOME"', login_shell=False)
        home = (out or "").strip()
        if rc == 0 and home.startswith("/"):
            return home + ("" if path == "~" else path[1:])
    except Exception:
        pass
    return path


def launch_cmd(script, log_file):
    """跨平台后台启动：优先 setsid（Linux），没有就退回 nohup（macOS/BSD）。

    两种方式都用 nohup + stdin 接 /dev/null，确保 SSH 通道关闭后进程继续跑。
    """
    return (
        f"if command -v setsid >/dev/null 2>&1; then "
        f"setsid nohup bash {script} > {log_file} 2>&1 < /dev/null & "
        f"else nohup bash {script} > {log_file} 2>&1 < /dev/null & fi; "
        f"sleep 1; echo started"
    )


def _param_env_name(key):
    """参数名 → 环境变量名：lr → REKIT_PARAM_LR，batch-size → REKIT_PARAM_BATCH_SIZE。"""
    name = "".join(ch if ch.isalnum() else "_" for ch in str(key)).strip("_").upper()
    return "REKIT_PARAM_" + (name or "X")


# 下载来源 → 运行环境变量。生成代码会按这个来源选择 huggingface_hub / 魔搭，
# 但即便代码自己没判断，这些变量也能让 huggingface_hub 走镜像。
DOWNLOAD_SOURCES = ("", "hf", "hf-mirror", "modelscope")


def download_env_block(source):
    """把实验选择的下载来源变成 run.sh 里的 export 行（空来源保持原样）。"""
    src = str(source or "").strip().lower()
    if src not in DOWNLOAD_SOURCES:
        src = ""
    lines = []
    if src:
        lines.append("export REKIT_DOWNLOAD_SOURCE=%s" % shlex.quote(src))
    if src == "hf-mirror":
        lines.append("export HF_ENDPOINT=https://hf-mirror.com")
        lines.append("export HUGGINGFACE_HUB_ENDPOINT=https://hf-mirror.com")
    elif src == "modelscope":
        # 魔搭 SDK 自己认 modelscope.cn；这个变量给生成代码做显式分支
        lines.append("export MODELSCOPE_ENDPOINT=https://www.modelscope.cn")
    return "\n".join(lines)


def _param_env_block(params):
    """把批量运行的一组参数变成 run.sh 里的 export，外加一份 params.json 便于脚本读取。"""
    lines = []
    for k, v in (params or {}).items():
        lines.append("export %s=%s" % (_param_env_name(k), shlex.quote(str(v))))
        lines.append('echo "[params] %s=%s"' % (k, v))
    return "\n".join(lines)


def deploy_and_launch(run_id, host_id, experiment_id, code, seed=None, params=None,
                      purpose="full", files_dir=None):
    """整个部署流程。同步执行，由调用方放到线程里跑。

    purpose='smoke'（H3）时额外注入 REKIT_SMOKE=1 与 REKIT_SMOKE_OUTPUT=smoke，
    让生成代码把步数截短、跳过外部副作用、产物写到 smoke/。

    params：批量运行的这一组参数，按 REKIT_PARAM_<KEY> 注入 run.sh 环境，
    同时写一份 params.json 到远端目录，方便脚本自己读（不接管用户的训练框架）。

    files_dir：代码文件所在的本机目录（默认实验工作区）。H6 的多种子重复要跑
    某个历史代码快照，会把快照落到隐藏暂存目录后从这里上传，不改当前工作区。
    """
    # 后台线程没有请求上下文，get_host 会按「当前用户」过滤而查不到别人的主机，
    # 所以先按实验归属回填用户再取（本机记录同理）。
    exp = db.get_experiment(experiment_id)
    owner = (exp or {}).get("user_id")
    host = db.get_host(host_id, include_secrets=True, uid=owner) if owner else None
    if not host:
        host = db.get_host(host_id, include_secrets=True)
    if not host:
        raise RuntimeError(f"找不到运行主机（host_id={host_id}），可能已被删除，请在实验页重新选择执行位置")
    cfg = config.load_config()
    interval = cfg["monitor"]["interval_sec"]
    if not params:
        try:
            params = json.loads((db.get_run(run_id) or {}).get("params_json") or "{}")
        except Exception:
            params = {}

    def emit(msg, level="info"):
        bus_log(experiment_id, msg, run_id)
        db.add_event(experiment_id, run_id, msg, kind="stage", level=level)

    # 实验可以指定代码在服务器上的父目录；不指定就沿用主机 workdir。
    from core.execution import remote_paths
    effective_exp = exp or {"id": experiment_id}
    remote_dir = remote_paths.run_dir(host, effective_exp, run_id)
    local_dir = workspace.exp_dir(experiment_id)
    src_dir = files_dir or local_dir
    db.update_run(run_id, status="uploading", remote_dir=remote_dir, local_dir=local_dir)
    bus_status(experiment_id, "uploading", run_id)

    client = None
    try:
        from core.execution import backend as backend_mod
        if backend_mod.is_local(host):
            emit(f"本机执行，工作目录 {remote_dir}")
        else:
            emit(f"连接 {host['username']}@{host['host']}:{host.get('port') or 22}")
        client = backend_mod.connect_fresh(host)
        emit("本机就绪" if backend_mod.is_local(host) else "SSH 连接成功")

        # ~ 只在本机/家目录展开后才有意义，SFTP 不认；展开后把真实路径回写 run
        remote_dir = _resolve_remote_home(client, remote_dir,
                                          is_local=backend_mod.is_local(host))
        db.update_run(run_id, remote_dir=remote_dir)
        rc, _, err = run(client, f"mkdir -p {shlex.quote(remote_dir)}")
        if rc != 0:
            raise SSHError(f"创建运行目录失败：{err}")

        # 上传（本机是直接复制）
        sftp = client.open_sftp()
        files = [f["path"] for f in code.get("files", [])]
        for rel in files:
            local_path = os.path.join(src_dir, rel)
            if not os.path.exists(local_path):
                continue
            remote_path = posixpath.join(remote_dir, rel)
            parent = posixpath.dirname(remote_path)
            if parent and parent != remote_dir:
                run(client, f"mkdir -p {shlex.quote(parent)}")
            backend_mod.copy_file(sftp, local_path, remote_path, emit=emit)

        pybase = host.get("python_bin") or "python3"
        entry = code.get("entry") or "main.py"
        setup_sh = SETUP_SH.replace("__PYBASE__", pybase)
        smoke_env = ""
        if str(purpose or "").lower() == "smoke":
            smoke_env = ("export REKIT_SMOKE=1\n"
                         "export REKIT_SMOKE_OUTPUT=smoke\n"
                         'echo "[smoke] 试跑模式：步数截短、跳过外部副作用"')
        run_sh = (RUN_SH.replace("__PYBASE__", pybase)
                  .replace("__ENTRY__", entry)
                  .replace("__SMOKE_ENV__", smoke_env)
                  .replace("__DL_ENV__", download_env_block((exp or {}).get("download_source")))
                  .replace("__PARAMS__", _param_env_block(params))
                  .replace("__SEED__", str(seed if seed is not None else 42)))
        with sftp.open(posixpath.join(remote_dir, "setup.sh"), "w") as f:
            f.write(setup_sh)
        with sftp.open(posixpath.join(remote_dir, "run.sh"), "w") as f:
            f.write(run_sh)
        if params:
            with sftp.open(posixpath.join(remote_dir, "params.json"), "w") as f:
                f.write(json.dumps(params, ensure_ascii=False, indent=2))
        sftp.close()

        # 建环境（后台 + 轮询）
        db.update_run(run_id, status="setup")
        bus_status(experiment_id, "setup", run_id)
        emit("开始准备运行环境（创建 venv / 安装依赖）")
        run(client, f"cd {shlex.quote(remote_dir)} && chmod +x setup.sh run.sh && "
                    f"rm -f .setup.exit .setup.pid setup.log && "
                    + launch_cmd("setup.sh", "setup.log"))

        _poll_until(client, remote_dir, ".setup.exit", experiment_id, run_id,
                    "setup.log", interval, timeout=3600)
        rc, out, _ = run(client, f"cd {shlex.quote(remote_dir)} && cat .setup.exit 2>/dev/null || echo 1")
        setup_rc = out.strip()
        if setup_rc != "0":
            raise SSHError(f"环境准备失败（退出码 {setup_rc}），请看上方日志。可以先在代码里减少依赖。")
        emit("环境就绪")

        # 环境固化：精确依赖 + 硬件快照，随 run 存档
        try:
            run_row = db.get_run(run_id) or {}
            env_snapshot = {}
            try:
                env_snapshot = json.loads(run_row.get("env_json") or "{}")
            except Exception:
                env_snapshot = {}
            _, pip_out, _ = run(
                client,
                f"cd {shlex.quote(remote_dir)} && .venv/bin/python -m pip freeze 2>/dev/null | head -200",
                timeout=60)
            _, gpu_out, _ = run(client, "nvidia-smi 2>/dev/null | head -40 || true", timeout=30)
            _, py_out, _ = run(
                client,
                f"cd {shlex.quote(remote_dir)} && .venv/bin/python -c "
                "\"import sys; print(sys.version.split()[0])\" 2>/dev/null || true",
                timeout=30)
            env_snapshot.update({
                "seed": seed if seed is not None else env_snapshot.get("seed", 42),
                "python": py_out.strip(),
                "pip_freeze": pip_out.strip(),
                "nvidia_smi": gpu_out.strip(),
                "remote_dir": remote_dir,
                "host": f"{host.get('username')}@{host.get('host')}:{host.get('port') or 22}",
                "captured_at": time.time(),
            })
            db.update_run(run_id, env_json=json.dumps(env_snapshot, ensure_ascii=False))
            emit("已保存 seed / 依赖版本 / 硬件环境快照")
        except Exception as e:
            emit(f"环境快照采集失败（不影响运行）：{e}", "warn")

        # 60：启动前确认这张物理卡没有被其他项目占用，被占用就不启动
        try:
            gate = db.gpu_gate_for_run(run_id, experiment_id, uid=config.current_uid())
        except Exception:
            gate = None
        if gate and gate.get("blocked"):
            emit("GPU 已被占用，暂不启动：" + (gate.get("reason") or ""), "warn")
            raise RuntimeError(gate.get("reason") or "GPU 已被其他项目占用")

        # 启动实验
        db.update_run(run_id, status="running")
        try:
            db.bind_gpu_reservation_for_run(run_id, experiment_id, uid=config.current_uid())
        except Exception:
            pass
        bus_status(experiment_id, "running", run_id)
        from core.execution import slurm as slurm_mod
        if slurm_mod.is_slurm(host):
            emit("提交到 Slurm 集群队列")
            try:
                job_id = slurm_mod.submit(client, host, remote_dir, run_id,
                                          experiment_id, entry=entry)
            except Exception as exc:
                raise SSHError(f"Slurm 提交失败：{exc}")
            db.update_run(run_id, pid=str(job_id),
                          external_json=json.dumps({
                              "scheduler": "slurm", "job_id": str(job_id),
                              "submitted_at": time.time()}, ensure_ascii=False))
            emit(f"已提交 Slurm 作业 {job_id}，日志：{remote_dir}/run.log（集群侧输出）")
            emit("Slurm 后端不提供逐秒 GPU 采样：计算节点不可直连时降级为不支持", "warn")
        else:
            emit("启动实验进程")
            run(client, f"cd {shlex.quote(remote_dir)} && rm -f run.log .run.exit .run.pid && "
                        + launch_cmd("run.sh", "run.log"))
            time.sleep(1.2)
            rc, out, _ = run(client, f"cd {shlex.quote(remote_dir)} && cat .run.pid 2>/dev/null || echo")
            pid = out.strip()
            db.update_run(run_id, pid=pid)
            emit(f"实验已启动，PID={pid or '未知'}，日志：{remote_dir}/run.log")
        db.update_experiment(experiment_id, status="running")

        client.close()
        client = None

        # 进入监控循环
        from core import monitor
        monitor.watch(run_id, experiment_id, host_id, remote_dir, interval,
                      purpose=purpose)

    except Exception as e:
        msg = f"部署失败：{e}"
        bus_log(experiment_id, msg, run_id)
        bus_status(experiment_id, "failed", run_id, {"error": str(e)})
        bus_note(experiment_id, msg, "error", run_id)
        db.add_event(experiment_id, run_id, msg, kind="error", level="error")
        db.update_run(run_id, status="failed", finished_at=db.now())
        try:
            released = db.release_gpu_reservation_for_run(run_id)
            if released:
                from core import kaka
                kaka.notify_idle_gpu(released["project_id"], uid=config.current_uid())
        except Exception:
            pass
        db.update_experiment(experiment_id, status="failed")
        if client:
            try:
                client.close()
            except Exception:
                pass
        bus_summary(experiment_id, {"error": str(e)}, run_id)


def _poll_until(client, remote_dir, flag_file, exp_id, run_id, log_file, interval, timeout=3600):
    """等一个 flag 文件出现，期间把日志增量推给前端。"""
    offset = 0
    t0 = time.time()
    sftp = None
    try:
        sftp = client.open_sftp()
        while time.time() - t0 < timeout:
            time.sleep(interval)
            offset = _stream_log(sftp, remote_dir, log_file, offset, exp_id, run_id)
            if _exists(sftp, remote_dir, flag_file):
                offset = _stream_log(sftp, remote_dir, log_file, offset, exp_id, run_id)
                return True
        return False
    finally:
        if sftp:
            try:
                sftp.close()
            except Exception:
                pass


def _exists(sftp, remote_dir, name):
    try:
        sftp.stat(posixpath.join(remote_dir, name))
        return True
    except IOError:
        return False


def _stream_log(sftp, remote_dir, log_file, offset, exp_id, run_id, sink=None):
    """增量读日志，逐行推给前端，返回新 offset。"""
    path = posixpath.join(remote_dir, log_file)
    try:
        st = sftp.stat(path)
    except IOError:
        return offset
    size = st.st_size
    if size < offset:      # 文件被重写
        offset = 0
    if size == offset:
        return offset
    limit = 256 * 1024
    start = max(offset, size - limit) if size - offset > limit else offset
    try:
        with sftp.open(path, "rb") as f:
            f.seek(start)
            data = f.read(size - start)
    except IOError:
        return offset
    text = data.decode("utf-8", "replace")
    if start != offset:
        # 中间有跳过，只保留完整行
        nl = text.find("\n")
        text = text[nl + 1:] if nl >= 0 else ""
    lines = text.split("\n")
    complete = lines[:-1]
    new_offset = size - len(lines[-1].encode("utf-8")) if lines else size
    for ln in complete:
        push_log_line(exp_id, run_id, ln, sink)
    return new_offset


def push_log_line(exp_id, run_id, line, sink=None):
    if line is None:
        return
    line = line.rstrip("\r")
    if not line.strip():
        return
    if len(line) > MAX_LINE_CHARS:
        # 单行超长（进度条 / 二进制杂质）截断，避免刷爆 stream_events
        line = line[:MAX_LINE_CHARS] + "…（已截断）"
    bus_log(exp_id, line, run_id)
    if sink is not None:
        sink(line)
    _maybe_metric(exp_id, run_id, line)


def _note_parse_warn(run_id, reason):
    """记一次指标解析失败：同一 run 只在前几次和每 100 次打日志，避免刷屏。"""
    with _PARSE_WARN_LOCK:
        if len(_PARSE_WARN) > 2000:
            _PARSE_WARN.clear()
        n = _PARSE_WARN.get(run_id, 0) + 1
        _PARSE_WARN[run_id] = n
    if n <= 3 or n % 100 == 0:
        logging.warning("run %s 指标解析告警（累计 %d 次）：%s", run_id, n, reason)


def parse_warn_count(run_id):
    """某个 run 累计的指标解析告警数，供实验页提示。"""
    with _PARSE_WARN_LOCK:
        return _PARSE_WARN.get(run_id, 0)


def _is_smoke_run(run_id):
    """H3：试跑 run 的 @@METRIC 只留在日志里，绝不进 metrics 表。"""
    with _SMOKE_LOCK:
        cached = _SMOKE_RUNS.get(run_id)
    if cached is not None:
        return cached
    try:
        row = db.q1("SELECT purpose FROM runs WHERE id=?", (int(run_id),))
        smoke = str((row or {}).get("purpose") or "full") == "smoke"
    except Exception:
        smoke = False
    with _SMOKE_LOCK:
        if len(_SMOKE_RUNS) > 2000:
            _SMOKE_RUNS.clear()
        _SMOKE_RUNS[run_id] = smoke
    return smoke


def _maybe_metric(exp_id, run_id, line):
    line = line[:MAX_LINE_CHARS]
    if _is_smoke_run(run_id):
        # 试跑：日志照常推给前端，但指标不落库（不进统计 / 对比 / 报告）
        if METRIC_RE.search(line):
            return
    m = METRIC_RE.search(line)
    if m:
        body = m.group(1).strip()
        name = value = step = None
        if body.startswith("{"):
            try:
                d = json.loads(body)
                name = d.get("name")
                value = d.get("value")
                step = d.get("step")
            except Exception as exc:
                _note_parse_warn(run_id, f"JSON 无法解析（{exc}）")
                return
        else:
            kv = dict(KV_RE.findall(body))
            name = kv.get("name")
            value = kv.get("value")
            step = kv.get("step")
        if name and value is not None:
            try:
                fv = float(value)
            except (TypeError, ValueError):
                _note_parse_warn(run_id, f"value 不是数字：{value!r}")
                return
            if not math.isfinite(fv):
                # nan / inf 一旦入库，曲线和统计都会被污染
                _note_parse_warn(run_id, f"拒绝非有限值：{name}={value!r}")
                return
            try:
                fs = float(step) if step not in (None, "") else None
            except (TypeError, ValueError):
                fs = None
            if fs is not None and not math.isfinite(fs):
                fs = None
            # E4：只把「显式登记过的别名」换成规范名，未登记的原样落库
            try:
                from core.analysis import metric_defs as _metric_defs
                metric_name = _metric_defs.canonicalize_for_experiment(exp_id, str(name))
            except Exception:
                metric_name = str(name)
            db.add_metric(run_id, metric_name, fv, fs)
            bus_metric(exp_id, metric_name, fv, fs, run_id)
        else:
            _note_parse_warn(run_id, f"缺少 name/value：{body[:120]}")
        return
    # 兜底：识别常见的 loss/acc 写法（只在含 epoch/step 或 stage 关键词时）
    if re.search(r"(epoch|step|iter|loss|acc)", line, re.I):
        for nm, val in FALLBACK_METRIC_RE.findall(line):
            try:
                f = float(val)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(f):
                _note_parse_warn(run_id, f"兜底解析到非有限值：{nm}={val}")
                continue
            try:
                try:
                    from core.analysis import metric_defs as _metric_defs
                    metric_name = _metric_defs.canonicalize_for_experiment(
                        exp_id, nm.lower())
                except Exception:
                    metric_name = nm.lower()
                db.add_metric(run_id, metric_name, f, None)
                bus_metric(exp_id, metric_name, f, None, run_id)
            except Exception:
                pass


def read_tail(run_id, n=200):
    """从 runs.log_tail 取历史日志。"""
    r = db.get_run(run_id)
    if not r or not r.get("log_tail"):
        return []
    return r["log_tail"].split("\n")[-n:]


def append_tail(run_id, line):
    """单行追加（保留兼容）。"""
    flush_tail(run_id, [line])


def flush_tail(run_id, lines):
    """把一批日志行并入 runs.log_tail，只保留最近 300 行。

    每轮 poll 调用一次，避免每行日志都写一次库。
    """
    if not lines:
        return
    r = db.get_run(run_id)
    tail = [x for x in ((r.get("log_tail") or "").split("\n")) if x] if r else []
    tail.extend(lines)
    db.update_run(run_id, log_tail="\n".join(tail[-300:]))


def _opt_float(text):
    """可选数值列：驱动不支持功耗时返回 [N/A] / [Not Supported]，一律 None。"""
    try:
        v = float(str(text).strip())
        return v if v == v else None
    except (TypeError, ValueError):
        return None


def parse_gpu(out):
    gpus = []
    for ln in (out or "").strip().split("\n"):
        parts = [p.strip() for p in ln.split(",")]
        if len(parts) >= 5 and parts[0].isdigit():
            try:
                gpus.append({
                    "index": parts[0],
                    "name": parts[1],
                    "util": float(parts[2]),
                    "mem_used": float(parts[3]),
                    "mem_total": float(parts[4]),
                    # J5：追加列（power.draw,power.limit）；旧驱动回退查询时缺列 → None
                    "power_w": _opt_float(parts[5]) if len(parts) >= 6 else None,
                    "power_limit_w": _opt_float(parts[6]) if len(parts) >= 7 else None,
                })
            except ValueError:
                continue
    return gpus


# ---------- 主机资源快照（终端侧边栏 / 监控用） ----------
_STATS_CMD = (
    "echo '<<CPU>>'; "
    "nproc 2>/dev/null || echo '?'; "
    "echo '<<LOAD>>'; "
    "cat /proc/loadavg 2>/dev/null | awk '{print $1}' || echo '?'; "
    "echo '<<CPUUSAGE>>'; "
    "top -bn1 2>/dev/null | awk '/^%Cpu/{gsub(/[^0-9.]/,\"\",$8); print 100-$8; exit}' || true; "
    "echo '<<MEM>>'; "
    "free -m 2>/dev/null | awk '/^Mem:/{print $2\" \"$3\" \"$7}'; "
    "echo '<<SWAP>>'; "
    "free -m 2>/dev/null | awk '/^Swap:/{print $2\" \"$3}'; "
    "echo '<<DISK>>'; "
    "(df -h __WD__ 2>/dev/null || df -h ~ 2>/dev/null) | tail -1; "
    "echo '<<GPU>>'; "
    "nvidia-smi --query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu "
    "--format=csv,noheader,nounits 2>/dev/null || true"
)


def _f(v, default=0.0):
    try:
        return float(str(v).strip())
    except (ValueError, TypeError):
        return default


def _human(nbytes):
    try:
        n = float(nbytes)
    except (TypeError, ValueError):
        return ""
    for unit in ("B", "K", "M", "G", "T"):
        if abs(n) < 1024 or unit == "T":
            return f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}B"
        n /= 1024
    return ""


def _local_stats(host=None):
    """本机读数用 Python 直接采：不依赖 free/top 这些 Linux 专属命令。"""
    import platform
    import shutil as _shutil
    workdir = (host or {}).get("workdir") or ""
    cpu = {"cores": str(os.cpu_count() or ""), "load": None, "usage": None}
    try:
        cpu["load"] = f"{os.getloadavg()[0]:.2f}"
    except Exception:
        pass

    mem, swap = {}, {}
    try:
        if os.path.exists("/proc/meminfo"):
            info = {}
            with open("/proc/meminfo", "r") as f:
                for line in f:
                    k, _, v = line.partition(":")
                    info[k.strip()] = v.strip().split()[0] if v.strip() else "0"
            total = float(info.get("MemTotal", 0)) / 1024
            avail = float(info.get("MemAvailable", info.get("MemFree", 0))) / 1024
            mem = {"total": round(total), "used": round(total - avail),
                   "avail": round(avail),
                   "percent": round((total - avail) / total * 100, 1) if total else None}
        elif platform.system() == "Darwin":
            import subprocess as _sp
            total = float(_sp.check_output(["sysctl", "-n", "hw.memsize"]).strip()) / 1048576
            vm = _sp.check_output(["vm_stat"]).decode("utf-8", "replace")
            page = 4096
            if "page size of" in vm:
                try:
                    page = int(vm.split("page size of")[1].split("bytes")[0].strip())
                except (ValueError, IndexError):
                    page = 4096
            free_pages = 0
            for line in vm.splitlines():
                if line.startswith("Pages free") or line.startswith("Pages inactive"):
                    digits = "".join(ch for ch in line.split(":")[-1] if ch.isdigit())
                    if digits:
                        free_pages += int(digits)
            avail = free_pages * page / 1048576
            mem = {"total": round(total), "used": round(max(total - avail, 0)),
                   "avail": round(avail),
                   "percent": round(max(total - avail, 0) / total * 100, 1) if total else None}
    except Exception:
        mem = {}

    disk = {}
    try:
        usage = _shutil.disk_usage(workdir or os.path.expanduser("~"))
        disk = {"total": _human(usage.total), "used": _human(usage.used),
                "avail": _human(usage.free),
                "percent": str(round(usage.used / usage.total * 100)) if usage.total else "",
                "path": workdir or "~"}
    except Exception:
        disk = {}

    gpus = []
    try:
        import subprocess as _sp
        out = _sp.check_output(
            ["nvidia-smi", "--query-gpu=index,name,utilization.gpu,memory.used,"
                             "memory.total,temperature.gpu",
             "--format=csv,noheader,nounits"], timeout=8).decode("utf-8", "replace")
        for ln in out.splitlines():
            parts = [x.strip() for x in ln.split(",")]
            if len(parts) >= 5 and parts[0].isdigit():
                gpus.append({"index": parts[0], "name": parts[1], "util": _f(parts[2]),
                             "mem_used": _f(parts[3]), "mem_total": _f(parts[4]),
                             "temp": _f(parts[5]) if len(parts) >= 6 else None})
    except Exception:
        gpus = []

    if not any([cpu.get("cores"), mem, disk]):
        raise SSHError("未能采集到本机状态")
    return {"cpu": cpu, "mem": mem, "swap": swap, "disk": disk,
            "gpus": gpus, "has_gpu": bool(gpus)}


def system_stats(host, timeout=15):
    """采集单台主机 CPU / 内存 / 磁盘 / GPU 快照，供终端侧边栏展示。

    返回 dict：cpu{cores,load,usage}、mem{total,used,avail,percent}、
    swap{total,used}、disk{total,used,avail,percent,path}、gpus[]、has_gpu。
    单项采集失败不影响其它项，全部失败时抛 SSHError。
    """
    from core.execution import backend as _backend
    if _backend.is_local(host):
        return _local_stats(host)
    client = _connect_any(host, timeout=timeout)
    wd = shlex.quote(host.get("workdir") or "~")
    code, out, err = run(client, _STATS_CMD.replace("__WD__", wd), timeout=timeout)

    sections = {}
    cur = None
    for line in (out or "").splitlines():
        m = re.match(r"^<<([A-Z]+)>>$", line.strip())
        if m:
            cur = m.group(1)
            sections[cur] = []
        elif cur is not None:
            sections[cur].append(line.strip())

    def one(key, idx=0, default=""):
        rows = sections.get(key) or []
        return rows[idx] if len(rows) > idx else default

    # CPU
    cores = one("CPU") or None
    cpu = {
        "cores": cores if cores and cores != "?" else None,
        "load": one("LOAD") or None,
        "usage": round(_f(one("CPUUSAGE"), -1), 1),
    }
    if cpu["usage"] < 0:
        cpu["usage"] = None

    # 内存 / Swap（MB）
    mem_parts = one("MEM").split()
    mem = {}
    if len(mem_parts) >= 3:
        total, used, avail = _f(mem_parts[0]), _f(mem_parts[1]), _f(mem_parts[2])
        mem = {"total": total, "used": used, "avail": avail,
               "percent": round(used / total * 100, 1) if total else None}
    swap_parts = one("SWAP").split()
    swap = {}
    if len(swap_parts) >= 2:
        swap = {"total": _f(swap_parts[0]), "used": _f(swap_parts[1])}

    # 磁盘（df -h 最后一行）
    disk = {}
    disk_line = one("DISK")
    if disk_line:
        p = disk_line.split()
        if len(p) >= 6:
            disk = {"total": p[1], "used": p[2], "avail": p[3],
                    "percent": p[4].rstrip("%"), "path": p[5]}

    # GPU（复用 parse_gpu 的字段，另加温度）
    gpu_rows = sections.get("GPU") or []
    gpus = []
    for ln in gpu_rows:
        parts = [x.strip() for x in ln.split(",")]
        if len(parts) >= 5 and parts[0].isdigit():
            gpus.append({
                "index": parts[0], "name": parts[1],
                "util": _f(parts[2]), "mem_used": _f(parts[3]), "mem_total": _f(parts[4]),
                "temp": _f(parts[5]) if len(parts) >= 6 else None,
            })

    if not any([cpu["cores"], mem, disk]):
        raise SSHError("未能采集到主机状态，请检查远程命令权限")

    return {"cpu": cpu, "mem": mem, "swap": swap, "disk": disk,
            "gpus": gpus, "has_gpu": bool(gpus)}


# 延迟导入，避免循环依赖
def bus_log(exp_id, msg, run_id=None):
    from core import bus
    bus.log(exp_id, msg, run_id)


def bus_status(exp_id, st, run_id=None, extra=None):
    from core import bus
    bus.status(exp_id, st, run_id, extra)


def bus_metric(exp_id, name, value, step, run_id):
    from core import bus
    bus.metric(exp_id, name, value, step, run_id)


def bus_note(exp_id, msg, level, run_id):
    from core import bus
    bus.note(exp_id, msg, level, run_id)


def bus_summary(exp_id, data, run_id):
    from core import bus
    bus.summary(exp_id, data, run_id)


# ---------- 终端侧边栏增强：日志尾随 / GPU 进程归属 / 环境事实采集 ----------

def tail_log(host, remote_dir, name="run.log", offset=0, limit=192 * 1024, timeout=15):
    """按字节 offset 增量读取远程日志，返回 (text, new_offset, size, exists)。

    与 _stream_log 的区别：不做指标解析、不推事件总线，纯文件读，
    专供前端「日志尾随」面板轮询使用。offset 超过文件大小时自动回退到 0（文件被重写）。
    """
    if not remote_dir:
        return "", 0, 0, False
    client = _connect_any(host, timeout=timeout)
    path = posixpath.join(remote_dir, name)
    sftp = client.open_sftp()
    try:
        try:
            size = sftp.stat(path).st_size
        except IOError:
            return "", offset, 0, False
        if size < offset:
            offset = 0
        if size <= offset:
            return "", offset, size, True
        start = max(offset, size - limit) if size - offset > limit else offset
        with sftp.open(path, "rb") as f:
            f.seek(start)
            data = f.read(size - start)
        text = data.decode("utf-8", "replace")
        if start != offset:
            nl = text.find("\n")
            text = text[nl + 1:] if nl >= 0 else ""
        return text, size, size, True
    except (IOError, OSError):
        return "", offset, 0, False
    finally:
        try:
            sftp.close()
        except Exception:
            pass


_GPU_APPS_CMD = (
    "nvidia-smi --query-gpu=index,uuid,name --format=csv,noheader 2>/dev/null; "
    "echo '<<APPS>>'; "
    "nvidia-smi --query-compute-apps=gpu_uuid,pid,process_name,used_memory "
    "--format=csv,noheader 2>/dev/null; "
    "echo '<<PS>>'; "
    "nvidia-smi --query-gpu=index,memory.used,memory.total --format=csv,noheader 2>/dev/null"
)


def gpu_processes(host, timeout=15):
    """T-07：GPU 占用进程归属。

    返回 {"ok": bool, "gpus": [{"index","uuid","name","mem_used","mem_total","apps":[...]}]}；
    无 GPU 或命令不可用时 ok=False 且 gpus 为空，不抛异常。
    """
    try:
        client = _connect_any(host, timeout=timeout)
        _, out, _ = run(client, _GPU_APPS_CMD, timeout=timeout, login_shell=False)
    except Exception:
        return {"ok": False, "gpus": [], "error": "采集失败"}
    head, _, rest = (out or "").partition("<<APPS>>")
    apps_part, _, ps_part = rest.partition("<<PS>>")

    gpus, by_uuid = [], {}
    for ln in head.splitlines():
        cols = [c.strip() for c in ln.split(",")]
        if len(cols) < 2:
            continue
        idx, uuid = cols[0], cols[1]
        name = ",".join(cols[2:]).strip() if len(cols) > 2 else ""
        g = {"index": idx, "uuid": uuid, "name": name,
             "mem_used": "", "mem_total": "", "apps": []}
        gpus.append(g)
        by_uuid[uuid] = g

    # apps_part：gpu_uuid,pid,process_name,used_memory
    for ln in apps_part.splitlines():
        cols = [c.strip() for c in ln.split(",")]
        if len(cols) < 3:
            continue
        g = by_uuid.get(cols[0])
        if not g:
            continue
        name = ",".join(cols[2:-1]).strip() or cols[2]
        g["apps"].append({"pid": cols[1], "name": name, "mem": cols[-1]})

    # ps_part：index,memory.used,memory.total
    by_index = {g["index"]: g for g in gpus}
    for ln in ps_part.splitlines():
        cols = [c.strip() for c in ln.split(",")]
        if len(cols) < 3:
            continue
        g = by_index.get(cols[0])
        if g:
            g["mem_used"], g["mem_total"] = cols[1], cols[2]
    return {"ok": bool(gpus), "gpus": gpus}


def env_facts(host, timeout=40):
    """T-08：一次性采集可留存的环境事实（python / pip / conda / CUDA / OS）。"""
    client = _connect_any(host, timeout=timeout)
    py = shlex.quote(host.get("python_bin") or "python3")
    cmd = "\n".join([
        "echo '<<PY>>'", f"{py} -V 2>&1 | head -3",
        "echo '<<PIP>>'", f"{py} -m pip freeze 2>/dev/null | head -400",
        "echo '<<CONDA>>'", "conda list --export 2>/dev/null | head -400",
        "echo '<<CUDA>>'", "nvidia-smi --query-gpu=name,driver_version,memory.total "
                            "--format=csv,noheader 2>/dev/null | head -8",
        "echo '<<NVCC>>'", "nvcc --version 2>/dev/null | tail -2",
        "echo '<<OS>>'", "uname -srm; lsb_release -ds 2>/dev/null | head -1; "
                         "nproc 2>/dev/null; free -g 2>/dev/null | sed -n '2p'",
    ])
    code, out, err = run(client, cmd, timeout=timeout)
    if code not in (0, None) and not out:
        raise SSHError(err.strip()[:200] or "环境采集失败")

    sections, cur = {}, None
    for ln in (out or "").splitlines():
        m = re.match(r"^<<([A-Z]+)>>$", ln.strip())
        if m:
            cur = m.group(1)
            sections[cur] = []
        elif cur:
            sections[cur].append(ln.rstrip())
    joined = lambda k: "\n".join(sections.get(k) or []).strip()  # noqa: E731
    return {
        "python_version": joined("PY"),
        "pip_freeze": joined("PIP"),
        "conda_list": joined("CONDA"),
        "cuda_info": "\n".join(x for x in (joined("CUDA"), joined("NVCC")) if x),
        "os_info": joined("OS"),
    }
