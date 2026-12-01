"""本机执行引擎：不连 SSH，直接在部署本应用这台机器上跑实验。

设计要点
--------
- **复用 SSH 引擎的全部约定**：代码目录、`setup.sh` / `run.sh`、`.run.pid` /
  `.run.exit`、`run.log` 文件名完全一致，所以监控轮询、日志增量读取、产物扫描
  这些上层逻辑一行都不用改。
- **LocalClient 模拟 paramiko 的最小接口**：`exec_command` + `open_sftp`，
  `LocalSFTP` 模拟 `open / stat / listdir_attr / rename`，因此
  `ssh_runner.deploy_and_launch` 里那些 `run(client, ...)`、`sftp.open(...)`
  可以原样跑在本地。
- 进程用 `start_new_session=True`（等价 setsid）启动，应用重启不会带走实验进程。
"""
import os
import shutil
import socket
import subprocess

import config
from core import db


class LocalError(Exception):
    pass


def default_workdir():
    return db.local_workdir()


def workdir_of(host=None):
    """本机运行目录：相对路径落到 data/ 下，绝对路径原样展开，确保存在。"""
    raw = str((host or {}).get("workdir") or "").strip()
    if not raw:
        raw = default_workdir()
    path = os.path.expanduser(raw)
    if not os.path.isabs(path):
        path = os.path.join(config.DATA_DIR, path)
    path = os.path.normpath(path)
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        pass
    return path


class _Channel:
    def __init__(self, code):
        self._code = int(code or 0)

    def recv_exit_status(self):
        return self._code


class _Stream:
    """模拟 paramiko 的 ChannelFile：read() 返回 bytes，channel 上带退出码。"""

    def __init__(self, data, code=0):
        self._data = data or b""
        self.channel = _Channel(code)

    def read(self, n=None):
        return self._data if n is None else self._data[:n]

    def close(self):
        pass


class _Entry:
    """模拟 SFTPAttributes：产物扫描要 filename/st_mode/st_size，文件浏览器还要 st_mtime。"""

    __slots__ = ("filename", "st_mode", "st_size", "st_mtime")

    def __init__(self, filename, st_mode, st_size, st_mtime=0):
        self.filename = filename
        self.st_mode = st_mode
        self.st_size = st_size
        self.st_mtime = st_mtime


class _LocalFile:
    """模拟 SFTPFile：读模式 read() 给 bytes；写模式既能吃 str 也能吃 bytes。"""

    def __init__(self, path, mode="r"):
        m = str(mode or "r").replace("b", "")
        if not m:
            m = "r"
        if any(flag in m for flag in ("w", "a", "x")):
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
        self._f = open(path, m + "b")

    def read(self, n=None):
        return self._f.read() if n is None else self._f.read(n)

    def write(self, data):
        if isinstance(data, str):
            data = data.encode("utf-8")
        return self._f.write(data)

    def seek(self, *args):
        return self._f.seek(*args)

    def prefetch(self, *args, **kwargs):
        """对齐 paramiko.SFTPFile 的接口：本地读不需要预取，空实现即可。"""
        return None

    def flush(self):
        self._f.flush()

    def close(self):
        self._f.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class LocalSFTP:
    """本地文件系统的 SFTP 替身；所有路径都相对主机的 workdir 解析。"""

    is_local = True

    def __init__(self, root=""):
        self.root = root or ""

    def _p(self, path):
        p = os.path.expanduser(str(path or ""))
        if not os.path.isabs(p):
            p = os.path.join(self.root, p)
        return os.path.normpath(p)

    def open(self, path, mode="r"):
        return _LocalFile(self._p(path), mode)

    def stat(self, path):
        return os.stat(self._p(path))

    def listdir_attr(self, path):
        base = self._p(path)
        out = []
        for name in os.listdir(base):
            try:
                st = os.stat(os.path.join(base, name))
            except OSError:
                continue
            out.append(_Entry(name, st.st_mode, st.st_size, st.st_mtime))
        return out

    def rename(self, src, dst):
        os.replace(self._p(src), self._p(dst))

    def remove(self, path):
        os.remove(self._p(path))

    def mkdir(self, path):
        os.makedirs(self._p(path), exist_ok=True)

    def normalize(self, path):
        return self._p(path)

    def close(self):
        pass


class LocalClient:
    """模拟 paramiko.SSHClient 的最小接口，供部署 / 监控 / 巡检复用。"""

    is_local = True

    def __init__(self, host=None):
        self.host = host or {}
        self.workdir = workdir_of(self.host)

    def open_sftp(self):
        return LocalSFTP(self.workdir)

    def exec_command(self, cmd, timeout=None, get_pty=False, environment=None):
        """cmd 已经是完整 shell 串（调用方会包 `bash -lc`），本地直接交给 sh。"""
        cwd = self.workdir if os.path.isdir(self.workdir) else config.BASE_DIR
        try:
            proc = subprocess.run(cmd, shell=True, cwd=cwd,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  timeout=timeout)
        except subprocess.TimeoutExpired:
            raise socket.timeout("本机命令执行超时")
        except OSError as exc:
            raise LocalError(str(exc))
        return _Stream(b""), _Stream(proc.stdout, proc.returncode), _Stream(proc.stderr)

    def get_transport(self):
        return None

    def close(self):
        pass


def connect(host=None, timeout=20):
    return LocalClient(host)


def copy_file(src, dst):
    """同机复制：目录先建好，直接 copy2（保留 mtime，产物大小比对不受影响）。"""
    parent = os.path.dirname(dst)
    if parent:
        os.makedirs(parent, exist_ok=True)
    shutil.copy2(src, dst)
    return os.path.getsize(dst)


def test_connection(host=None):
    """本机自检：字段与 SSH 版本保持一致，前端不用区分。"""
    client = LocalClient(host)
    py = (host or {}).get("python_bin") or "python3"
    info = {}
    code, out, _ = client.exec_command(
        "uname -srm; echo '---'; nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo '?'; "
        "echo '---'; free -g 2>/dev/null | head -2; echo '---'; "
        f"{py} --version 2>&1; echo '---'; "
        "nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>/dev/null || echo 'no-gpu'",
        timeout=20)
    parts = [p.strip() for p in (out or b"").decode("utf-8", "replace").split("---")]
    info["os"] = parts[0] if parts else ""
    info["cpu"] = parts[1] if len(parts) > 1 else ""
    info["mem"] = parts[2] if len(parts) > 2 else ""
    info["python"] = parts[3] if len(parts) > 3 else ""
    info["gpu"] = parts[4] if len(parts) > 4 else "no-gpu"
    info["has_gpu"] = "no-gpu" not in info["gpu"] and info["gpu"].strip() != ""
    return info
