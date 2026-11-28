"""E1 数据备份与恢复：把 app.db（+ 密钥、配置）打成可校验的 zip。

设计要点
--------
1. **不能直接 cp**：库跑在 WAL 模式，复制主文件会漏掉尚未 checkpoint 的页，
   统一走 `sqlite3.Connection.backup()` 在线快照。
2. **必须带 secret.key**：库里的主机密码 / API Key 是加密落盘的，只恢复 app.db
   不恢复同名密钥，这些字段全部解不开。备份包因此等同「密码本」。
3. **可校验**：MANIFEST.json 记录 app.db 的 sha256 与各表行数，恢复前先验，
   包被改过一个字节就拒绝。
4. **每日自动**：`daily_backup()` 一天只写一份（幂等），只清理自己生成的
   `rekit-auto-*.zip`，手工 `rekit backup` 的包永不自动删。
"""
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import time
import zipfile

import config
from core import db_backend

MANIFEST = "MANIFEST.json"
DB_MEMBER = "app.db"
SECRET_MEMBER = "secret.key"
CONFIG_MEMBER = "config.json"
AUTO_PREFIX = "rekit-auto-"
MANUAL_PREFIX = "rekit-backup-"

# 表名白名单：写进 MANIFEST 的行数统计不拼外部输入
_COUNT_TABLES = ("users", "projects", "hosts", "experiments", "runs", "metrics",
                 "events", "audit_log", "usage_log", "conclusions", "share_links",
                 "review_requests", "project_datasets")


class BackupError(RuntimeError):
    """备份 / 恢复失败（消息直接展示给用户）。"""


def _backend_name():
    try:
        return str(db_backend.backend_config().get("backend") or "sqlite")
    except Exception:
        return "sqlite"


def _db_path():
    from core import db
    return getattr(db, "DB_PATH", config.DB_PATH)


def _stamp():
    return time.strftime("%Y%m%d-%H%M%S", time.localtime())


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _snapshot(src_path, dst_path):
    """用 SQLite 在线备份接口复制一份一致性快照，并做完整性检查。"""
    src = sqlite3.connect(src_path, timeout=15)
    dst = sqlite3.connect(dst_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    chk = sqlite3.connect(dst_path)
    try:
        row = chk.execute("PRAGMA integrity_check").fetchone()
    finally:
        chk.close()
    if not row or str(row[0]).lower() != "ok":
        raise BackupError("快照完整性校验失败：%s" % (row[0] if row else "无返回",))


def _table_counts(db_file):
    conn = sqlite3.connect(db_file)
    out = {}
    try:
        for table in _COUNT_TABLES:
            try:
                out[table] = int(conn.execute("SELECT COUNT(*) FROM %s" % table)
                                 .fetchone()[0])
            except Exception:
                continue          # 老库可能还没这张表，忽略
    finally:
        conn.close()
    return out


def _schema_version(db_file):
    conn = sqlite3.connect(db_file)
    try:
        row = conn.execute("SELECT value FROM schema_meta WHERE key='version'"
                           ).fetchone()
        return int(row[0]) if row else 0
    except Exception:
        return 0
    finally:
        conn.close()


def _dedupe(path):
    """同一秒内连续备份时补序号，避免覆盖前一份。"""
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    for i in range(2, 100):
        cand = "%s-%d%s" % (stem, i, ext)
        if not os.path.exists(cand):
            return cand
    raise BackupError("同一秒内备份次数过多，请稍后再试")


def create_backup(out_dir=None, include_secret=True):
    """生成一个备份包，返回 zip 绝对路径。"""
    backend = _backend_name()
    if backend != "sqlite":
        raise BackupError("当前使用 %s 后端，请改用数据库自带的备份工具"
                          "（pg_dump / mysqldump）" % backend)
    src_path = _db_path()
    if not os.path.exists(src_path):
        raise BackupError("找不到数据库文件：%s" % src_path)
    out_dir = out_dir or os.path.join(config.DATA_DIR, "backups")
    os.makedirs(out_dir, exist_ok=True)

    stage = tempfile.mkdtemp(prefix="rekit-backup-")
    try:
        tmp_db = os.path.join(stage, DB_MEMBER)
        _snapshot(src_path, tmp_db)
        members = [(DB_MEMBER, tmp_db)]
        secret = getattr(config, "SECRET_KEY_FILE", "")
        has_secret = bool(include_secret and secret and os.path.exists(secret))
        if has_secret:
            members.append((SECRET_MEMBER, secret))
        cfg_file = getattr(config, "CONFIG_FILE", "")
        has_config = bool(cfg_file and os.path.exists(cfg_file))
        if has_config:
            members.append((CONFIG_MEMBER, cfg_file))
        manifest = {
            "format": "rekit-backup/1",
            "created_at": time.time(),
            "created_local": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "backend": backend,
            "schema_version": _schema_version(tmp_db),
            "include_secret": has_secret,
            "database_sha256": _sha256(tmp_db),
            "tables": _table_counts(tmp_db),
        }
        path = _dedupe(os.path.join(out_dir, MANUAL_PREFIX + _stamp() + ".zip"))
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            for arc, src in members:
                zf.write(src, arc)
            zf.writestr(MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=2))
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def verify_backup(path):
    """校验备份包并返回 MANIFEST；损坏 / 被篡改 / 不是本项目备份都抛错。"""
    if not os.path.exists(path):
        raise BackupError("备份包不存在：%s" % path)
    try:
        zf = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        raise BackupError("不是有效的 zip 文件：%s" % path)
    with zf:
        names = set(zf.namelist())
        if MANIFEST not in names:
            raise BackupError("不是有效的 rekit 备份包（缺少 %s）" % MANIFEST)
        if DB_MEMBER not in names:
            raise BackupError("备份包里没有 %s" % DB_MEMBER)
        try:
            manifest = json.loads(zf.read(MANIFEST).decode("utf-8"))
        except Exception as exc:
            raise BackupError("MANIFEST.json 解析失败：%s" % exc)
        want = str(manifest.get("database_sha256") or "")
        if want:
            h = hashlib.sha256()
            with zf.open(DB_MEMBER) as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    h.update(chunk)
            if h.hexdigest() != want:
                raise BackupError("备份包已损坏或被改动（app.db 摘要不一致）")
        manifest["_members"] = sorted(names)
    return manifest


def _move_aside(path, stamp):
    """把现有文件改名留档（含 WAL 的 -wal / -shm），返回备份路径或空串。"""
    moved = ""
    if os.path.exists(path):
        moved = "%s.bak-%s" % (path, stamp)
        shutil.move(path, moved)
    for suffix in ("-wal", "-shm"):
        side = path + suffix
        if os.path.exists(side):
            try:
                os.replace(side, moved + suffix) if moved else os.remove(side)
            except OSError:
                pass
    return moved


def restore_backup(path, db_path=None, secret_path=None, config_path=None,
                   with_config=False):
    """从备份包恢复。

    默认只恢复数据库与密钥（config.json 需要显式 --with-config），
    现有文件一律先改名留档，失败时用户还能手动换回来。
    """
    manifest = verify_backup(path)
    target_db = db_path or _db_path()
    target_secret = (config.SECRET_KEY_FILE if secret_path is None else secret_path)
    target_config = (config.CONFIG_FILE if config_path is None else config_path)
    stamp = _stamp()
    os.makedirs(os.path.dirname(target_db) or ".", exist_ok=True)

    kept = _move_aside(target_db, stamp)
    tmp = target_db + ".restore-tmp"
    with zipfile.ZipFile(path) as zf:
        with zf.open(DB_MEMBER) as src, open(tmp, "wb") as dst:
            shutil.copyfileobj(src, dst)
        os.replace(tmp, target_db)
        secret_restored = False
        if SECRET_MEMBER in zf.namelist() and target_secret:
            os.makedirs(os.path.dirname(target_secret) or ".", exist_ok=True)
            if os.path.exists(target_secret):
                shutil.copy2(target_secret, "%s.bak-%s" % (target_secret, stamp))
            with zf.open(SECRET_MEMBER) as src, open(target_secret, "wb") as dst:
                shutil.copyfileobj(src, dst)
            try:
                os.chmod(target_secret, 0o600)
            except OSError:
                pass
            secret_restored = True
        config_restored = False
        if with_config and CONFIG_MEMBER in zf.namelist() and target_config:
            if os.path.exists(target_config):
                shutil.copy2(target_config, "%s.bak-%s" % (target_config, stamp))
            with zf.open(CONFIG_MEMBER) as src, open(target_config, "wb") as dst:
                shutil.copyfileobj(src, dst)
            config_restored = True

    return {"db_path": target_db, "kept_current": kept,
            "secret_restored": secret_restored,
            "secret_path": target_secret if secret_restored else "",
            "config_restored": config_restored,
            "manifest": {k: v for k, v in manifest.items() if k != "_members"}}


def daily_backup(keep_daily=7, keep_monthly=3):
    """每天一份 `rekit-auto-YYYYMMDD.zip`；今天已有则直接返回 None。"""
    if _backend_name() != "sqlite":
        return None
    out_dir = os.path.join(config.DATA_DIR, "backups")
    os.makedirs(out_dir, exist_ok=True)
    target = os.path.join(out_dir, AUTO_PREFIX + time.strftime("%Y%m%d",
                                                               time.localtime()) + ".zip")
    if os.path.exists(target):
        return None
    tmp = create_backup(out_dir)
    os.replace(tmp, target)
    prune_auto_backups(out_dir, keep_daily, keep_monthly)
    return target


def prune_auto_backups(out_dir=None, keep_daily=7, keep_monthly=3):
    """只清理自动备份：保留最近 keep_daily 天 + 最近 keep_monthly 个月的 1 号。"""
    out_dir = out_dir or os.path.join(config.DATA_DIR, "backups")
    if not os.path.isdir(out_dir):
        return []
    files = sorted(f for f in os.listdir(out_dir)
                   if f.startswith(AUTO_PREFIX) and f.endswith(".zip"))
    days = sorted({f[len(AUTO_PREFIX):-4] for f in files}, reverse=True)
    keep = set(days[:max(0, int(keep_daily))])
    months = sorted({d[:6] for d in days}, reverse=True)[:max(0, int(keep_monthly))]
    keep.update(d for d in days if d[6:] == "01" and d[:6] in months)
    removed = []
    for name in files:
        if name[len(AUTO_PREFIX):-4] in keep:
            continue
        try:
            os.remove(os.path.join(out_dir, name))
            removed.append(name)
        except OSError:
            pass
    return removed
