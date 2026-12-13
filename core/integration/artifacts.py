"""产物管理：run 结束后扫一遍远端输出目录，把模型 / 图表 / 数据 / 日志登记进库。

只登记、不搬运：文件仍然留在服务器上，下载时用 SFTP 流式读取，
避免把几个 G 的 checkpoint 拉进本地磁盘。
"""
import posixpath

import config
from core import db

MAX_DEPTH = 3                     # 最多往下走 3 层（输出目录常见结构）
MAX_FILES = 300                   # 单个 run 最多登记 300 个
MAX_SIZE = 2 * 1024 ** 3          # 单文件 2G 以上不登记（多半是临时大文件）
SKIP_DIRS = {".venv", "venv", "env", ".git", "__pycache__", ".cache",
             "node_modules", ".ipynb_checkpoints", "site-packages"}
SKIP_FILES = {"run.sh", "setup.sh", "params.json", "run.log", "setup.log",
              ".run.exit", ".run.pid", ".run.start", ".setup.exit", ".setup.pid",
              "snapshot.json"}

# 续跑提示要认的训练断点文件名
CKPT_HINTS = ("last.pt", "latest.pt", "checkpoint.pt", "ckpt.pt", "last.ckpt")


def classify(name):
    return db.artifact_kind(name)


def is_checkpoint(name):
    low = str(name or "").lower()
    if low in CKPT_HINTS:
        return True
    return low.startswith(("ckpt-", "checkpoint-", "epoch-")) and low.endswith(
        (".pt", ".pth", ".ckpt", ".safetensors"))


def scan_sftp(sftp, remote_dir, max_depth=MAX_DEPTH, max_files=MAX_FILES):
    """遍历远端目录，返回 [{path, name, size, kind}]，path 相对 remote_dir。"""
    out = []

    def walk(path, depth):
        if depth > max_depth or len(out) >= max_files:
            return
        try:
            entries = sftp.listdir_attr(path)
        except Exception:
            return
        for ent in entries:
            name = ent.filename
            if not name or name.startswith("."):
                continue
            full = posixpath.join(path, name)
            mode = int(getattr(ent, "st_mode", 0) or 0)
            if mode & 0o040000:                       # 目录
                if name in SKIP_DIRS:
                    continue
                walk(full, depth + 1)
                continue
            if name in SKIP_FILES:
                continue
            size = int(getattr(ent, "st_size", 0) or 0)
            if size > MAX_SIZE:
                continue
            out.append({"path": posixpath.relpath(full, remote_dir),
                        "name": name, "size": size,
                        "kind": classify(name)})
            if len(out) >= max_files:
                return

    walk(remote_dir, 1)
    return out


def register(run_id, experiment_id, items, uid=None):
    if not items:
        return 0
    return db.add_artifacts(experiment_id, run_id, items, uid=uid)


def _abs_path(artifact):
    """登记时存的是相对 run 目录的路径，续跑要的是服务器上的绝对路径。"""
    rel = artifact.get("path") or ""
    if not rel:
        return ""
    if rel.startswith("/"):
        return rel
    run = db.q1("SELECT remote_dir FROM runs WHERE id=?", (int(artifact.get("run_id") or 0),))
    # 库里存的是相对数据根的形式（或远端绝对路径），用前先还原成本机可用路径
    base = config.resolve_path((run or {}).get("remote_dir") or "")
    return posixpath.join(base, rel) if base else rel


def ckpt_summary(experiment_id, limit=20):
    """实验级断点概览：最新一个 checkpoint、有几份、最后一次 run。

    续跑提示只提示、不改训练框架：把最新断点路径交给启动命令即可。
    """
    rows = db.list_artifacts(experiment_id, limit=limit * 10)
    ckpts = [r for r in rows if r.get("kind") == "model" or is_checkpoint(r.get("name"))]
    if not ckpts:
        return {"has_checkpoint": False, "files": [], "latest": None, "latest_run": 0}
    ckpts.sort(key=lambda r: (r.get("created_at") or 0, r.get("id") or 0), reverse=True)
    latest = ckpts[0]
    return {
        "has_checkpoint": True,
        "count": len(ckpts),
        "latest": {"name": latest.get("name"), "path": latest.get("path"),
                   "abs_path": _abs_path(latest),
                   "run_id": latest.get("run_id"), "size": latest.get("size")},
        "latest_run": latest.get("run_id") or 0,
        "files": [{"name": c.get("name"), "path": c.get("path"),
                   "abs_path": _abs_path(c), "run_id": c.get("run_id"),
                   "size": c.get("size")} for c in ckpts[:limit]],
    }
