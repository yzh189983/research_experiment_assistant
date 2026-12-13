"""数据根的「杂物」管理：迁移快照、备份包、目录占用（M5/M6/M10 共用）。

两类历史文件都会随升级/每日备份悄悄累积（坑 6）：
- `app.db.pre-v{旧版本}`：迁移前快照，由 `db._pre_migration_snapshot` 生成；
- `backups/rekit-auto-*.zip`：每日自动备份，由 `backup.auto_backup` 生成。

这里只做「列清单 / 算体积 / 清理 / 磁盘余量」，恢复动作仍在 `db` 层
（要关连接、清 -wal），避免本模块反向依赖数据层造成循环导入。
"""
import glob
import os
import re
import shutil
import sqlite3

import config
from core.storage import migrations

KEEP_SNAPSHOTS = 3          # 迁移前快照保留份数（坑 6）
SNAPSHOT_SUFFIX = ".pre-v"
# 只认 `app.db.pre-v22` 这种；不加约束会把 `-wal`/`-shm` 也当成快照，
# 单独删掉旁文件而留下主文件，反而制造出不一致的快照（实测踩到过）。
_SNAPSHOT_RE = re.compile(r"^app\.db\.pre-v\d+$")


# ---------------- 迁移快照 ----------------

def _sqlite_version(path):
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
        try:
            return migrations.version_of(conn)
        finally:
            conn.close()
    except Exception:
        return 0


def list_snapshots():
    """迁移前快照，按时间倒序：[{path, name, bytes, mtime, version}]。"""
    out = []
    for p in glob.glob(config.DB_PATH + SNAPSHOT_SUFFIX + "*"):
        if not _SNAPSHOT_RE.match(os.path.basename(p)):
            continue
        try:
            st = os.stat(p)
        except OSError:
            continue
        if not os.path.isfile(p):
            continue
        out.append({"path": p, "name": os.path.basename(p),
                    "bytes": st.st_size, "mtime": st.st_mtime,
                    "version": _sqlite_version(p)})
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


def prune_snapshots(keep=KEEP_SNAPSHOTS):
    """只留最近 keep 份迁移快照，返回被删掉的清单（含体积，便于写日志）。"""
    removed = []
    for item in list_snapshots()[keep:]:
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(item["path"] + suffix)
            except OSError:
                continue
        removed.append(item)
    return removed


# ---------------- 备份包 ----------------

def list_backups():
    """`backups/*.zip` 清单，按时间倒序；auto 前缀表示可被自动清理。"""
    out = []
    for p in glob.glob(os.path.join(config.BACKUP_DIR, "*.zip")):
        try:
            st = os.stat(p)
        except OSError:
            continue
        name = os.path.basename(p)
        out.append({"path": p, "name": name, "bytes": st.st_size, "mtime": st.st_mtime,
                    "auto": name.startswith("rekit-auto-")})
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


# ---------------- 占用与余量 ----------------

def dir_size(path):
    total = 0
    for root, dirs, names in os.walk(path):
        dirs[:] = [d for d in dirs if d not in ("__pycache__", "node_modules", ".venv")]
        for n in names:
            try:
                total += os.path.getsize(os.path.join(root, n))
            except OSError:
                continue
    return total


def usage_breakdown():
    """数据根各目录占用（M10 的占比条、M5 的磁盘项都读它）。"""
    items = [
        ("数据库", [config.DB_PATH]),                       # 主库 + -wal/-shm 单独算
        ("workspace", [config.WORKSPACE_DIR]),
        ("local-runs", [config.LOCAL_RUNS_DIR]),
        ("附件", [config.DM_UPLOAD_DIR]),
        ("头像", [config.AVATAR_DIR]),
        ("录像", [config.RECORDINGS_DIR]),
        ("证书", [config.CERTS_DIR]),
        ("备份", [config.BACKUP_DIR]),
    ]
    out = []
    for label, paths in items:
        size = 0
        for p in paths:
            if os.path.isfile(p):
                try:
                    size += os.path.getsize(p)
                except OSError:
                    pass
            elif os.path.isdir(p):
                size += dir_size(p)
        if label == "数据库":
            for suffix in ("-wal", "-shm"):
                try:
                    size += os.path.getsize(config.DB_PATH + suffix)
                except OSError:
                    pass
        out.append({"label": label, "bytes": size})
    total = sum(x["bytes"] for x in out)
    for x in out:
        x["pct"] = round(x["bytes"] * 100.0 / total, 1) if total else 0.0
    return {"data_dir": config.DATA_DIR, "total": total, "items": out}


def disk_free(path=None):
    try:
        return shutil.disk_usage(path or config.DATA_DIR)
    except OSError:
        return None
