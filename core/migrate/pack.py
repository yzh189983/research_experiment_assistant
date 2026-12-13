"""M3 全量搬迁包 `rekit pack` / `rekit unpack`。

一个 `.rekitpack` 就是「一个数据根」的可校验快照：

    MANIFEST.json      元信息（格式版本、库版本、来源、计数、凭据统计）
    CHECKSUMS.sha256   核心成员的 sha256
    db/app.db          WAL 安全的一致性快照（复用 backup._snapshot）
    secret.key         可选（--no-secret 时不含）
    config.json        存在时
    users/ avatars/ dm_uploads/ workspace/ local-runs/ recordings/ certs/

设计取舍：
- 大目录（workspace / local-runs / recordings）直接 tar 原路径，不做中间复制，
  因此几十 GB 的包不会额外占一倍磁盘；
- 也正因为如此，CHECKSUMS 只覆盖「小且关键」的成员（库、密钥、配置、账号配置、
  头像、附件、证书），大目录只记文件数与字节数；库的完整性是最要紧的那一条。
"""
import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import tarfile
import tempfile
import time

import config
from core import crypto
from core.migrate import packcrypt
from core.storage import backup as backup_mod

PACK_SUFFIX = ".rekitpack"
PACK_FORMAT = "rekit-pack/1"
FORMAT_VERSION = 1
MANIFEST_NAME = "MANIFEST.json"
CHECKSUMS_NAME = "CHECKSUMS.sha256"

# 打包时跳过的目录/文件：都是可重建或纯运行时的东西
_EXCLUDE_DIRS = {"__pycache__", ".venv", "venv", "node_modules", ".ipynb_checkpoints", ".mypy_cache", ".pytest_cache"}
_EXCLUDE_SUFFIX = (".tmp", ".pid", ".log")


class PackError(RuntimeError):
    """打包/解包过程中的可预期失败：消息直接给用户看。"""


# ---------------- 基础工具 ----------------

def _sha256_file(path, chunk=1024 * 1024):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            block = f.read(chunk)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def _dir_stats(path):
    files = 0
    size = 0
    for root, dirs, names in os.walk(path):
        dirs[:] = [d for d in dirs if d not in _EXCLUDE_DIRS]
        for n in names:
            p = os.path.join(root, n)
            try:
                size += os.path.getsize(p)
                files += 1
            except OSError:
                continue
    return {"files": files, "bytes": size}


def _tar_filter(info):
    parts = info.name.split("/")
    if any(p in _EXCLUDE_DIRS for p in parts):
        return None
    if info.name.endswith(_EXCLUDE_SUFFIX):
        return None
    return info


def _iter_enc_values(obj, prefix=""):
    """遍历配置 JSON，产出 (键路径, enc:v1: 值)。"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _iter_enc_values(v, "%s.%s" % (prefix, k) if prefix else str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _iter_enc_values(v, "%s[%d]" % (prefix, i))
    elif isinstance(obj, str) and obj.startswith(crypto.PREFIX):
        yield prefix, obj


def _json_enc_count(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return 0, []
    items = list(_iter_enc_values(data))
    return len(items), items


# ---------------- 凭据统计与校验（M4） ----------------

_DB_SECRET_COLS = (("hosts", "password", "id"), ("users", "totp_secret", "id"))


def _open_ro(db_file):
    return sqlite3.connect("file:%s?mode=ro" % db_file, uri=True)


def scan_secrets(data_dir=None, db_file=None):
    """统计凭据散落情况：库里几条、全局配置几条、每用户配置几条。"""
    data_dir = os.path.abspath(data_dir or config.DATA_DIR)
    db_file = db_file or os.path.join(data_dir, "app.db")
    out = {"db": 0, "global_config": 0, "user_config": 0, "total": 0}

    if os.path.exists(db_file):
        try:
            conn = _open_ro(db_file)
            try:
                for table, col, _id in _DB_SECRET_COLS:
                    try:
                        n = conn.execute(
                            'SELECT COUNT(*) FROM "%s" WHERE "%s" LIKE ?' % (table, col),
                            (crypto.PREFIX + "%",)).fetchone()[0]
                    except sqlite3.Error:
                        n = 0
                    out["db"] += int(n or 0)
            finally:
                conn.close()
        except sqlite3.Error:
            pass

    n, _ = _json_enc_count(os.path.join(data_dir, "config.json"))
    out["global_config"] = n

    users_dir = os.path.join(data_dir, "users")
    if os.path.isdir(users_dir):
        for name in sorted(os.listdir(users_dir)):
            p = os.path.join(users_dir, name, "config.json")
            if os.path.isfile(p):
                out["user_config"] += _json_enc_count(p)[0]

    out["total"] = out["db"] + out["global_config"] + out["user_config"]
    return out


def check_secrets(data_dir=None, db_file=None, secret_file=None):
    """逐条试解凭据，返回 {total, ok, failures}。

    失败项带位置：库是「表.字段#行id」，配置是「文件:键路径」。
    校验用的密钥优先级：显式传入的 secret_file > 当前环境的 REKIT_MASTER_PASSWORD > 当前数据根。
    """
    data_dir = os.path.abspath(data_dir or config.DATA_DIR)
    db_file = db_file or os.path.join(data_dir, "app.db")
    failures = []
    total = ok = 0

    old_env = os.environ.get("REKIT_MASTER_PASSWORD")
    if secret_file and os.path.exists(secret_file):
        try:
            with open(secret_file, "r", encoding="utf-8") as f:
                os.environ["REKIT_MASTER_PASSWORD"] = f.read().strip()
        except Exception:
            pass

    def _try(value, where):
        nonlocal total, ok
        total += 1
        if crypto.decrypt(value):
            ok += 1
        else:
            failures.append(where)

    try:
        if os.path.exists(db_file):
            try:
                conn = _open_ro(db_file)
                try:
                    for table, col, idcol in _DB_SECRET_COLS:
                        try:
                            rows = conn.execute(
                                'SELECT %s, "%s" FROM "%s" WHERE "%s" LIKE ?' % (idcol, col, table, col),
                                (crypto.PREFIX + "%",)).fetchall()
                        except sqlite3.Error:
                            continue
                        for rid, val in rows:
                            _try(val, "%s.%s#%s" % (table, col, rid))
                finally:
                    conn.close()
            except sqlite3.Error:
                pass

        cfg = os.path.join(data_dir, "config.json")
        n, items = _json_enc_count(cfg)
        for keypath, val in items:
            _try(val, "config.json:%s" % keypath)

        users_dir = os.path.join(data_dir, "users")
        if os.path.isdir(users_dir):
            for name in sorted(os.listdir(users_dir)):
                p = os.path.join(users_dir, name, "config.json")
                if not os.path.isfile(p):
                    continue
                for keypath, val in _json_enc_count(p)[1]:
                    _try(val, "users/%s/config.json:%s" % (name, keypath))
    finally:
        if secret_file:
            if old_env is None:
                os.environ.pop("REKIT_MASTER_PASSWORD", None)
            else:
                os.environ["REKIT_MASTER_PASSWORD"] = old_env

    return {"total": total, "ok": ok, "failures": failures}


# ---------------- 打包 ----------------

def _member_checksums(data_dir, db_stage, include_secret, secret_file, cfg_file):
    """算出需要写进 CHECKSUMS 的成员：小且关键，不含 workspace/local-runs。"""
    items = [("db/app.db", db_stage)]
    if include_secret and secret_file and os.path.exists(secret_file):
        items.append(("secret.key", secret_file))
    if cfg_file and os.path.exists(cfg_file):
        items.append(("config.json", cfg_file))
    for d in ("users", "certs", "avatars", "dm_uploads"):
        base = os.path.join(data_dir, d)
        if not os.path.isdir(base):
            continue
        for root, dirs, names in os.walk(base):
            dirs[:] = [x for x in dirs if x not in _EXCLUDE_DIRS]
            for n in names:
                p = os.path.join(root, n)
                rel = os.path.relpath(p, data_dir).replace(os.sep, "/")
                items.append((rel, p))
    return items


def _resolve_user(conn, who):
    text = str(who).strip()
    row = None
    if text.isdigit():
        row = conn.execute("SELECT * FROM users WHERE id=?", (int(text),)).fetchone()
    if row is None:
        row = conn.execute("SELECT * FROM users WHERE username=?", (text,)).fetchone()
    if row is None:
        raise PackError("找不到用户：%s" % who)
    return row


def _export_root(data_dir, db_file, only_user):
    """把单个账号的数据裁成一个临时数据根，之后复用整套打包逻辑。

    「只导出某个用户」不能靠 unpack 端过滤：包里带着别人的 workspace 和附件，
    到了对方手里就等于把整个实例送出去了，所以必须在这里裁干净。
    """
    from core.migrate import merge as merge_mod

    root = tempfile.mkdtemp(prefix="rekit-only-user-")
    src = merge_mod._open(db_file)
    try:
        user = _resolve_user(src, only_user)
        rows = merge_mod.export_rows(src, [user["id"]])
        dst = sqlite3.connect(os.path.join(root, "app.db"))
        try:
            ddl = list(src.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL "
                "AND name NOT LIKE 'sqlite_%'"))
            order = {"table": 0, "index": 1, "view": 2, "trigger": 3}
            for item in sorted(ddl, key=lambda r: order.get(r[0], 9)):
                if item[1].startswith("search_fts_"):
                    continue    # FTS 影子表由 CREATE VIRTUAL TABLE 自动建
                try:
                    dst.execute(item[2])
                except sqlite3.Error:
                    continue
            # schema_meta 是版本戳，必须带过去，否则落地时被当成 v0 重新迁移
            try:
                for r in src.execute("SELECT * FROM schema_meta"):
                    dst.execute("INSERT OR REPLACE INTO schema_meta VALUES (?,?)", tuple(r))
            except sqlite3.Error:
                pass
            for table, ids in rows.items():
                if table in merge_mod._SKIP_TABLES or not ids:
                    continue
                for row in merge_mod._select_in(src, table, "id", sorted(ids)):
                    cols = list(row.keys())
                    dst.execute(
                        'INSERT OR IGNORE INTO "%s" (%s) VALUES (%s)' % (
                            table, ",".join('"%s"' % c for c in cols),
                            ",".join("?" * len(cols))),
                        [row[c] for c in cols])
            dst.commit()
        finally:
            dst.close()
    finally:
        src.close()

    def _copy(from_path, to_path):
        if os.path.isdir(from_path):
            shutil.copytree(from_path, to_path, dirs_exist_ok=True)
        elif os.path.exists(from_path):
            os.makedirs(os.path.dirname(to_path), exist_ok=True)
            shutil.copy2(from_path, to_path)

    uid = user["id"]
    _copy(os.path.join(data_dir, "secret.key"), os.path.join(root, "secret.key"))
    _copy(os.path.join(data_dir, "users", str(uid)),
          os.path.join(root, "users", str(uid)))
    _copy(os.path.join(data_dir, "avatars", "%d.png" % uid),
          os.path.join(root, "avatars", "%d.png" % uid))
    _copy(os.path.join(data_dir, "local-runs", "u%d" % uid),
          os.path.join(root, "local-runs", "u%d" % uid))
    for eid in sorted(rows.get("experiments") or ()):
        _copy(os.path.join(data_dir, "workspace", "exp_%d" % eid),
              os.path.join(root, "workspace", "exp_%d" % eid))
    return root, {"id": uid, "username": user["username"]}


def create_pack(out_dir=None, include_secret=True, include_workspace=True,
                include_recordings=False, include_certs=True, compress=True,
                data_dir=None, db_file=None, progress=None,
                only_user=None, encrypt=False, passphrase=None):
    """打一个搬迁包，返回 {path, bytes, manifest}。

    only_user: 只导出某个账号（用户名或 uid），产物是「只含他/她数据」的独立包。
    encrypt:   用口令加密成 `.rekitpack.enc`（口令走 --passphrase / 环境变量）。

    progress: 可选回调 (stage_text)，给 CLI 打印进度用。
    """
    src_root = os.path.abspath(data_dir or config.DATA_DIR)
    src_db = db_file or os.path.join(src_root, "app.db")
    tmp_root = None
    only_meta = None
    try:
        if only_user:
            if progress:
                progress("裁剪单账号数据（%s）" % only_user)
            tmp_root, only_meta = _export_root(src_root, src_db, only_user)
        res = _write_pack(
            data_dir=tmp_root or src_root,
            db_file=os.path.join(tmp_root, "app.db") if tmp_root else src_db,
            out_dir=out_dir, include_secret=include_secret,
            include_workspace=include_workspace,
            include_recordings=include_recordings, include_certs=include_certs,
            compress=compress, progress=progress,
            extra_manifest={"only_user": only_meta},
            extra_options={"encrypted": bool(encrypt)})

        if encrypt:
            if progress:
                progress("按口令加密搬迁包")
            enc_path = res["path"] + ".enc"
            try:
                packcrypt.encrypt_file(
                    res["path"], enc_path, passphrase,
                    progress=(lambda done, total: progress(
                        "加密 %.0f%%" % (100.0 * done / max(total, 1)))) if progress else None)
            except packcrypt.CryptError as e:
                raise PackError(str(e))
            os.remove(res["path"])
            res["path"] = enc_path
            res["bytes"] = os.path.getsize(enc_path)
            res["encrypted"] = True
            if packcrypt.weak(passphrase):
                res["weak_passphrase"] = True
        return res
    finally:
        if tmp_root:
            shutil.rmtree(tmp_root, ignore_errors=True)


def _write_pack(data_dir=None, db_file=None, out_dir=None, include_secret=True,
                include_workspace=True, include_recordings=False,
                include_certs=True, compress=True, progress=None,
                extra_manifest=None, extra_options=None):
    """把已经准备好的数据根写成包（不含单账号裁剪 / 加密，二者在入口处理）。"""
    data_dir = os.path.abspath(data_dir or config.DATA_DIR)
    db_file = db_file or os.path.join(data_dir, "app.db")
    if not os.path.exists(db_file):
        raise PackError("找不到数据库：%s" % db_file)
    if backup_mod._backend_name() != "sqlite":
        raise PackError("当前使用 %s 后端，pack 只支持 SQLite；请先 pg_dump 导库再单独拷文件"
                        % backup_mod._backend_name())

    out_dir = os.path.abspath(out_dir or os.path.join(data_dir, "backups"))
    os.makedirs(out_dir, exist_ok=True)
    target = os.path.join(out_dir, "rekit-%s%s" % (time.strftime("%Y%m%d-%H%M%S"), PACK_SUFFIX))

    secret_file = os.path.join(data_dir, "secret.key")
    cfg_file = os.path.join(data_dir, "config.json")

    tmp = tempfile.mkdtemp(prefix="rekit-pack-")
    try:
        if progress:
            progress("快照数据库（WAL 安全）")
        db_stage = os.path.join(tmp, "app.db")
        backup_mod._snapshot(db_file, db_stage)

        checks = _member_checksums(data_dir, db_stage, include_secret, secret_file, cfg_file)
        checks_lines = ["%s  %s" % (_sha256_file(p), arc) for arc, p in checks]

        # 只有大目录走「整目录 tar」；users / avatars / dm_uploads / certs 已逐文件写进
        # CHECKSUMS，这里再整目录添加会产生重复成员，包体积白白翻倍。
        dirs = []
        for d, flag in (("workspace", include_workspace),
                        ("local-runs", include_workspace),
                        ("recordings", include_recordings)):
            p = os.path.join(data_dir, d)
            if flag and os.path.isdir(p):
                dirs.append((d, p))

        if progress:
            progress("统计目录体积")
        dir_stats = {arc: _dir_stats(p) for arc, p in dirs}

        manifest = {
            "format": PACK_FORMAT,
            "format_version": FORMAT_VERSION,
            "schema_version": backup_mod._schema_version(db_stage),
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "created_epoch": int(time.time()),
            "hostname": socket.gethostname(),
            "data_root": data_dir,
            "backend": backup_mod._backend_name(),
            "options": {
                "include_secret": bool(include_secret and os.path.exists(secret_file)),
                "include_workspace": bool(include_workspace),
                "include_recordings": bool(include_recordings),
                "include_certs": bool(include_certs),
            },
            "counts": backup_mod._table_counts(db_stage),
            "secrets": scan_secrets(data_dir, db_file),
            "checksums": CHECKSUMS_NAME,
            "checksums_scope": [arc for arc, _ in checks],
            "dirs": dir_stats,
        }
        if extra_manifest:
            manifest.update(extra_manifest)
        if extra_options:
            manifest.setdefault("options", {}).update(extra_options)
        secrets_check = check_secrets(data_dir, db_file)
        manifest_path = os.path.join(tmp, MANIFEST_NAME)
        with open(manifest_path, "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
        checks_path = os.path.join(tmp, CHECKSUMS_NAME)
        with open(checks_path, "w", encoding="utf-8") as f:
            f.write("\n".join(checks_lines) + "\n")

        if progress:
            progress("写入搬迁包")
        mode = "w:gz" if compress else "w"
        with tarfile.open(target, mode) as tf:
            tf.add(manifest_path, arcname=MANIFEST_NAME)
            tf.add(checks_path, arcname=CHECKSUMS_NAME)
            for arc, src in checks:
                tf.add(src, arcname=arc)
            for arc, src in dirs:
                tf.add(src, arcname=arc, recursive=True, filter=_tar_filter)
    except Exception:
        try:
            if os.path.exists(target):
                os.remove(target)
        except OSError:
            pass
        raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return {"path": target, "bytes": os.path.getsize(target), "manifest": manifest,
            "secrets_check": secrets_check}


# ---------------- 校验与解包 ----------------

def _open_tar(path):
    try:
        return tarfile.open(path, "r:gz")
    except tarfile.TarError:
        return tarfile.open(path, "r")


def read_manifest(path):
    with _open_tar(path) as tf:
        try:
            f = tf.extractfile(MANIFEST_NAME)
        except KeyError:
            raise PackError("不是有效的搬迁包：缺少 %s" % MANIFEST_NAME)
        if f is None:
            raise PackError("不是有效的搬迁包：%s 不可读" % MANIFEST_NAME)
        return json.loads(f.read().decode("utf-8"))


def _maybe_decrypt(path, passphrase):
    """加密包先解到临时目录，返回 (明文路径, 待清理目录)。"""
    if not os.path.exists(path):
        raise PackError("找不到搬迁包：%s" % path)
    if not packcrypt.is_encrypted(path):
        return path, None
    tmp = tempfile.mkdtemp(prefix="rekit-dec-")
    name = os.path.basename(path)
    if name.endswith(".enc"):
        name = name[:-4]
    plain = os.path.join(tmp, name or "rekit.rekitpack")
    try:
        packcrypt.decrypt_file(path, plain, passphrase)
    except packcrypt.CryptError as e:
        shutil.rmtree(tmp, ignore_errors=True)
        raise PackError(str(e))
    return plain, tmp


def verify_pack(path, passphrase=None):
    """校验包：格式版本 + 每个 CHECKSUMS 成员。返回 {manifest, checked, failed}。"""
    path, cleanup = _maybe_decrypt(path, passphrase)
    try:
        return _verify_plain(path, encrypted=bool(cleanup))
    finally:
        if cleanup:
            shutil.rmtree(cleanup, ignore_errors=True)


def _verify_plain(path, encrypted=False):
    if not os.path.exists(path):
        raise PackError("找不到搬迁包：%s" % path)
    manifest = read_manifest(path)
    if manifest.get("format") != PACK_FORMAT:
        raise PackError("无法识别的包格式：%s" % manifest.get("format"))
    if int(manifest.get("format_version") or 0) > FORMAT_VERSION:
        raise PackError("包格式 v%s 高于当前程序支持的 v%s，请升级程序"
                        % (manifest.get("format_version"), FORMAT_VERSION))

    expected = {}
    with _open_tar(path) as tf:
        f = tf.extractfile(CHECKSUMS_NAME)
        if f is None:
            raise PackError("包内缺少 %s" % CHECKSUMS_NAME)
        for line in f.read().decode("utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            digest, _, name = line.partition("  ")
            if digest and name:
                expected[name] = digest

        failed = []
        for name, digest in expected.items():
            try:
                member = tf.extractfile(name)
            except KeyError:
                failed.append({"member": name, "reason": "包内缺失"})
                continue
            if member is None:
                failed.append({"member": name, "reason": "不是普通文件"})
                continue
            h = hashlib.sha256()
            while True:
                block = member.read(1024 * 1024)
                if not block:
                    break
                h.update(block)
            if h.hexdigest() != digest:
                failed.append({"member": name, "reason": "sha256 不匹配"})
    if failed:
        raise PackError("包校验失败：%s" % "；".join("%s（%s）" % (x["member"], x["reason"]) for x in failed[:3]))
    return {"manifest": manifest, "checked": len(expected), "failed": [],
            "encrypted": encrypted}


def _safe_extract(tf, dest):
    """解压到 dest，拒绝绝对路径与路径穿越；跳过链接。"""
    for m in tf.getmembers():
        name = m.name.replace("\\", "/")
        if name.startswith("/") or ".." in name.split("/"):
            raise PackError("包内路径异常：%s" % name)
        if m.islnk() or m.issym():
            continue
        tf.extract(m, dest)


def unpack_pack(path, into=None, dry_run=False, force=False, allow_no_secret=False,
                set_default=True, merge=False, user_rename=None, user_skip=None,
                with_sessions=False, passphrase=None):
    """把搬迁包落地到数据根。默认要求目标为空；force 才覆盖。

    merge=True 时不覆盖而是并库（M7）：账号按 username 归并、数据重映射，
    文件目录按新的 uid / 实验 id 改名后并入，原实例先自动备份。
    加密包需给 passphrase，先解密到临时目录再走同一套流程。

    返回报告：{target, manifest, secrets, written}
    """
    path, cleanup = _maybe_decrypt(path, passphrase)
    try:
        return _unpack_plain(path, into=into, dry_run=dry_run, force=force,
                             allow_no_secret=allow_no_secret, set_default=set_default,
                             merge=merge, user_rename=user_rename,
                             user_skip=user_skip, with_sessions=with_sessions)
    finally:
        if cleanup:
            shutil.rmtree(cleanup, ignore_errors=True)


def _unpack_plain(path, into=None, dry_run=False, force=False, allow_no_secret=False,
                  set_default=True, merge=False, user_rename=None, user_skip=None,
                  with_sessions=False):
    info = verify_pack(path)
    manifest = info["manifest"]
    target = os.path.abspath(into or config.DATA_DIR)
    exists = os.path.isdir(target)
    nonempty = exists and os.listdir(target)
    can_merge = merge and os.path.exists(os.path.join(target, "app.db"))

    if nonempty and not force and not dry_run and not can_merge:
        raise PackError("目标目录非空：%s\n  加 --force 覆盖、--merge 并库，或换一个空目录" % target)

    if dry_run:
        out = {"target": target, "manifest": manifest, "secrets": None,
               "written": [], "dry_run": True}
        if can_merge:
            from core.migrate import merge as merge_mod
            src_db, dst_db = _stage_db_only(path), os.path.join(target, "app.db")
            try:
                out["merge_plan"] = merge_mod.merge(
                    src_db, dst_db, rename=merge_mod.parse_rename(user_rename),
                    skip=user_skip, with_sessions=with_sessions, dry_run=True)
            except merge_mod.MergeError as e:
                raise PackError(str(e))
            finally:
                shutil.rmtree(os.path.dirname(src_db), ignore_errors=True)
        return out

    parent = os.path.dirname(target) or "."
    os.makedirs(parent, exist_ok=True)
    stage = tempfile.mkdtemp(prefix="rekit-unpack-", dir=parent)
    try:
        with _open_tar(path) as tf:
            _safe_extract(tf, stage)

        # db/app.db → app.db：包内用 db/ 子目录只是为了结构清楚，落地要摊平
        staged_db = os.path.join(stage, "db", "app.db")
        if os.path.exists(staged_db):
            shutil.move(staged_db, os.path.join(stage, "app.db"))
            shutil.rmtree(os.path.join(stage, "db"), ignore_errors=True)

        final_db = os.path.join(stage, "app.db")
        if not os.path.exists(final_db):
            raise PackError("包内没有数据库快照，拒绝落地")

        if can_merge:
            return _merge_into(stage, target, final_db, manifest, path,
                               user_rename, user_skip, with_sessions)

        secret_stage = os.path.join(stage, "secret.key")
        if not os.path.exists(secret_stage) and not allow_no_secret:
            total = int((manifest.get("secrets") or {}).get("total") or 0)
            if total > 0:
                raise PackError(
                    "包内不含 secret.key，但有 %d 条加密凭据：恢复后它们全部不可用。\n"
                    "  请改用包含密钥的包；确实要从零开始填凭据就加 --allow-no-secret" % total)
        secrets = check_secrets(stage, final_db, secret_stage if os.path.exists(secret_stage) else None)

        # M9：搬家后派生数据（FTS、GPU 日聚合、头像标记）不会自己长回来，落地时顺手重建
        try:
            from core.migrate import reindex as reindex_mod
            reindex_mod.run(db_path=final_db, avatar_dir=os.path.join(stage, "avatars"))
        except Exception:
            pass

        # 包封装用的元文件不是数据；SQLite 在校验时生成的 -wal/-shm 也不属于包内容
        for meta in (MANIFEST_NAME, CHECKSUMS_NAME, "app.db-wal", "app.db-shm"):
            p = os.path.join(stage, meta)
            if os.path.exists(p):
                os.remove(p)

        written = sorted(os.listdir(stage))
        if exists and os.listdir(target) and force:
            old_db = os.path.join(target, "app.db")
            if os.path.exists(old_db):
                stamp = time.strftime("%Y%m%d-%H%M%S")
                shutil.copy2(old_db, "%s.bak-%s" % (old_db, stamp))

        if not exists:
            shutil.move(stage, target)
            stage = None
        else:
            for name in written:
                src = os.path.join(stage, name)
                dst = os.path.join(target, name)
                if os.path.isdir(src):
                    if os.path.exists(dst):
                        shutil.rmtree(dst, ignore_errors=True)
                    shutil.move(src, dst)
                else:
                    if os.path.exists(dst):
                        os.remove(dst)
                    shutil.move(src, dst)
    finally:
        if stage:
            shutil.rmtree(stage, ignore_errors=True)

    # 自举闭环：新根自己的配置要有 data_dir，引导目录的配置也要指过来，
    # 否则「落地成功、启动却读到空库」——这是搬迁里最难排查的一类失败。
    _write_data_root(target)
    boot = _write_boot_pointer(target) if set_default else None

    return {"target": target, "manifest": manifest, "secrets": secrets,
            "written": written, "dry_run": False, "boot_pointer": boot}


def _stage_db_only(path):
    """dry-run 时只取包内库到临时目录，用于给出并库预览。"""
    tmp = tempfile.mkdtemp(prefix="rekit-merge-preview-")
    with _open_tar(path) as tf:
        member = tf.extractfile("db/app.db")
        if member is None:
            shutil.rmtree(tmp, ignore_errors=True)
            raise PackError("包内没有数据库快照")
        dst = os.path.join(tmp, "app.db")
        with open(dst, "wb") as f:
            shutil.copyfileobj(member, f)
    return dst


def _copy_missing(src, dst):
    if os.path.isdir(src):
        os.makedirs(dst, exist_ok=True)
        for name in os.listdir(src):
            _copy_missing(os.path.join(src, name), os.path.join(dst, name))
    elif not os.path.exists(dst):
        os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
        shutil.copy2(src, dst)


def _merge_assets(stage, target, user_map):
    """账号附属文件按新 uid 落位；目标已有同名文件时保留目标（不覆盖头像/配置）。"""
    for sub in ("certs", "recordings", "dm_uploads"):
        src = os.path.join(stage, sub)
        if os.path.isdir(src):
            _copy_missing(src, os.path.join(target, sub))

    # 只落「目标库里真实存在的账号」：包里的孤儿配置（用户已删、文件还在）
    # 不跟着并进来，否则会把已注销账号的凭据一起带进新实例。
    conn = sqlite3.connect(os.path.join(target, "app.db"))
    try:
        valid = {r[0] for r in conn.execute("SELECT id FROM users")}
    finally:
        conn.close()
    valid |= set(user_map.values())

    src = os.path.join(stage, "avatars")
    if os.path.isdir(src):
        for name in os.listdir(src):
            m = re.match(r"^(\d+)\.png$", name)
            if m and int(m.group(1)) not in valid:
                continue
            new_name = ("%d.png" % user_map[int(m.group(1))]) if (
                m and int(m.group(1)) in user_map) else name
            _copy_missing(os.path.join(src, name),
                          os.path.join(target, "avatars", new_name))

    src = os.path.join(stage, "users")
    if os.path.isdir(src):
        for name in os.listdir(src):
            if name.isdigit() and int(name) not in valid:
                continue
            new_name = ("%d" % user_map[int(name)]) if (
                name.isdigit() and int(name) in user_map) else name
            _copy_missing(os.path.join(src, name),
                          os.path.join(target, "users", new_name))


def _merge_into(stage, target, src_db, manifest, pack_path, user_rename, user_skip,
                with_sessions):
    """M7：把包里的一份数据并进已有实例（不覆盖、先备份）。"""
    from core.migrate import merge as merge_mod

    dst_db = os.path.join(target, "app.db")
    src_key = os.path.join(stage, "secret.key")
    dst_key = os.path.join(target, "secret.key")
    if (os.path.exists(src_key) and os.path.exists(dst_key)
            and _sha256_file(src_key) != _sha256_file(dst_key)):
        raise PackError(
            "两边的 secret.key 不同：并进来的主机密码 / API Key 会解不开。\n"
            "  先统一主密钥（REKIT_MASTER_PASSWORD），或改用 --force 整包覆盖")
    if os.path.exists(src_key) and not os.path.exists(dst_key):
        shutil.copy2(src_key, dst_key)

    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = "%s.bak-%s" % (dst_db, stamp)
    shutil.copy2(dst_db, backup)

    try:
        report = merge_mod.merge(src_db, dst_db,
                                 rename=merge_mod.parse_rename(user_rename),
                                 skip=user_skip, with_sessions=with_sessions)
    except merge_mod.MergeError as e:
        raise PackError(str(e))
    moved = merge_mod.move_files(stage, target, report)
    _merge_assets(stage, target, report.get("user_map") or {})

    try:
        from core.migrate import reindex as reindex_mod
        reindex_mod.run(db_path=dst_db, avatar_dir=os.path.join(target, "avatars"))
    except Exception:
        pass

    report_path = os.path.join(target, "unpack-report.json")
    try:
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump({"created_at": stamp, "source_pack": os.path.basename(pack_path),
                       "backup": os.path.basename(backup), "merge": report},
                      f, ensure_ascii=False, indent=2)
    except OSError:
        report_path = None

    secrets = check_secrets(target, dst_db, dst_key if os.path.exists(dst_key) else None)
    return {"target": target, "manifest": manifest, "secrets": secrets,
            "written": sorted(os.listdir(target)), "dry_run": False,
            "merge": report, "moved": moved, "backup": backup,
            "report_path": report_path}


def _write_data_root(target):
    path = os.path.join(target, "config.json")
    data = {}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f) or {}
        except Exception:
            data = {}
    if data.get("data_dir") == target and os.path.exists(path):
        return
    data["data_dir"] = target
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _write_boot_pointer(target):
    """把代码旁 data/config.json 的 data_dir 指向新根，返回写入的文件路径。

    程序启动时先读这个「引导配置」才知道数据根在哪；不指过来的话，
    unpack 完直接启动会静默回落默认 data/，表现为「数据没了」。
    引导目录不可写时返回 None，由调用方提示改用 REKIT_DATA_DIR。
    """
    boot_dir = os.path.join(config.BASE_DIR, "data")
    if os.path.abspath(boot_dir) == os.path.abspath(target):
        return None
    path = os.path.join(boot_dir, "config.json")
    data = {}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f) or {}
        except Exception:
            data = {}
    if data.get("data_dir") == target:
        return path
    data["data_dir"] = target
    try:
        if not os.path.isdir(boot_dir):
            os.makedirs(boot_dir, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        return None
    return path
