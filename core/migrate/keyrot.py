"""主密钥轮换：换 secret.key 并把库内 / 配置文件里的凭据重加密。

为什么需要它：`secret.key` 一旦泄露（拷错目录、误传到网盘、同事离职），
只删文件没用——库里的密文还是用旧钥匙加的。必须原地重加密。

口径：
- 旧密钥优先取 `REKIT_MASTER_PASSWORD`（运行时实际生效的那个），否则 `secret.key`；
- 新密钥来自 `--to`，不给就随机生成；
- **一条都解不开就整体放弃**：部分成功会让另一半凭据永久失效；
- 旧 `secret.key` 留一份 `.bak-<时间>`，确认新密钥可用后再删。
"""
import base64
import hashlib
import json
import os
import sqlite3
import time

import config
from core.infra.crypto import PREFIX

try:
    from cryptography.fernet import Fernet
except Exception:  # pragma: no cover
    Fernet = None

_SECRET_COLS = ("password", "api_key", "token", "secret", "private_key")
_SKIP_TABLES = {"search_fts", "search_fts_data", "search_fts_idx",
                "search_fts_content", "search_fts_docsize", "search_fts_config"}


class RotateError(RuntimeError):
    """轮换失败：消息直接给用户看。"""


def _fernet(secret):
    if Fernet is None:
        raise RotateError("缺少 cryptography 依赖：pip install cryptography")
    key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode("utf-8")).digest())
    return Fernet(key)


def _decrypt(f, value):
    try:
        return f.decrypt(value[len(PREFIX):].encode("ascii")).decode("utf-8")
    except Exception:
        return None


def _encrypt(f, value):
    return PREFIX + f.encrypt(value.encode("utf-8")).decode("ascii")


def _read_secret_file(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return (f.read() or "").strip()
    except OSError:
        return ""


def _current_secret(data_dir):
    env = (os.environ.get("REKIT_MASTER_PASSWORD") or "").strip()
    file_secret = _read_secret_file(os.path.join(data_dir, "secret.key"))
    if env and file_secret and env != file_secret:
        raise RotateError(
            "环境变量 REKIT_MASTER_PASSWORD 与 secret.key 不一致，程序实际用的是环境变量。\n"
            "  先统一（去掉环境变量或同步 secret.key）再轮换，否则会算错旧密钥")
    secret = env or file_secret
    if not secret:
        raise RotateError("既没有 REKIT_MASTER_PASSWORD 也没有 secret.key，无法确定旧密钥")
    return secret, ("env" if env else "secret.key")


def _text_columns(conn, table):
    out = []
    for row in conn.execute('PRAGMA table_info("%s")' % table):
        # PRAGMA 字段：cid, name, type, notnull, dflt_value, pk
        ctype = (row[2] or "").upper()
        if not ctype or any(t in ctype for t in ("CHAR", "CLOB", "TEXT")):
            out.append(row[1])
    return out


def _scan_db(conn):
    """[(表, 列, rowid, 密文)]，只挑真正存的密文。"""
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    hits = []
    for table in tables:
        if table in _SKIP_TABLES:
            continue
        for col in _text_columns(conn, table):
            sql = 'SELECT rowid, "%s" FROM "%s" WHERE "%s" LIKE ?' % (col, table, col)
            try:
                rows = conn.execute(sql, (PREFIX + "%",)).fetchall()
            except sqlite3.Error:
                continue
            for rowid, value in rows:
                hits.append((table, col, rowid, value))
    return hits


def _walk_json(node, fn, path=""):
    """递归改写 JSON 里的字符串值；fn(值, 键路径)，返回改动条数。"""
    n = 0
    if isinstance(node, dict):
        for key, val in list(node.items()):
            child = "%s.%s" % (path, key) if path else str(key)
            if isinstance(val, str):
                new = fn(val, child)
                if new is not None and new != val:
                    node[key] = new
                    n += 1
            else:
                n += _walk_json(val, fn, child)
    elif isinstance(node, list):
        for i, val in enumerate(node):
            child = "%s[%d]" % (path, i)
            if isinstance(val, str):
                new = fn(val, child)
                if new is not None and new != val:
                    node[i] = new
                    n += 1
            else:
                n += _walk_json(val, fn, child)
    return n


def _config_files(data_dir):
    paths = [os.path.join(data_dir, "config.json")]
    users_dir = os.path.join(data_dir, "users")
    if os.path.isdir(users_dir):
        for name in sorted(os.listdir(users_dir)):
            p = os.path.join(users_dir, name, "config.json")
            if os.path.exists(p):
                paths.append(p)
    return [p for p in paths if os.path.exists(p)]


def rotate(new_password=None, data_dir=None, db_file=None, dry_run=False, force=False):
    """换主密钥并重加密全部凭据。返回报告（dry_run 时只统计不写）。"""
    from core.migrate import packcrypt

    data_dir = os.path.abspath(data_dir or config.DATA_DIR)
    db_file = db_file or os.path.join(data_dir, "app.db")
    if not os.path.exists(db_file):
        raise RotateError("找不到数据库：%s" % db_file)

    old_secret, old_source = _current_secret(data_dir)
    new_secret = (new_password or "").strip() or packcrypt.new_password()
    if new_secret == old_secret:
        raise RotateError("新旧密钥相同，无需轮换")

    old_f = _fernet(old_secret)
    new_f = _fernet(new_secret)

    conn = sqlite3.connect(db_file)
    conn.row_factory = sqlite3.Row
    try:
        hits = _scan_db(conn)
        failures = []
        updates = []
        for table, col, rowid, value in hits:
            plain = _decrypt(old_f, value)
            if plain is None:
                failures.append("%s.%s#%s" % (table, col, rowid))
                continue
            updates.append((table, col, rowid, plain))

        config_changes = []
        for path in _config_files(data_dir):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, ValueError):
                continue
            changed = {"n": 0, "failed": 0}

            rel_path = os.path.relpath(path, data_dir)

            def _fn(val, key_path, _cfg=changed, _rel=rel_path):
                if not val.startswith(PREFIX):
                    return None
                plain = _decrypt(old_f, val)
                if plain is None:
                    _cfg["failed"] += 1
                    failures.append("%s:%s" % (_rel, key_path))
                    return None
                _cfg["n"] += 1
                return _encrypt(new_f, plain)

            _walk_json(data, _fn)
            if changed["n"]:
                config_changes.append((path, data, changed["n"]))

        report = {
            "data_dir": data_dir,
            "old_source": old_source,
            "db_rows": len(updates),
            "config_values": sum(c[2] for c in config_changes),
            "config_files": len(config_changes),
            "failures": failures,
            "dry_run": bool(dry_run),
            "new_secret": None,
            "backup": None,
        }

        if failures and not force:
            raise RotateError(
                "%d 条凭据用旧密钥解不开（例：%s）。\n"
                "  这些值换新密钥后仍不可用，轮换不会让情况变好；"
                "确需继续加 --force" % (len(failures), ", ".join(failures[:3])))

        if dry_run:
            return report

        conn.execute("BEGIN IMMEDIATE")
        try:
            for table, col, rowid, plain in updates:
                conn.execute(
                    'UPDATE "%s" SET "%s"=? WHERE rowid=?' % (table, col),
                    (_encrypt(new_f, plain), rowid))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    finally:
        conn.close()

    for path, data, _n in config_changes:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)

    key_path = os.path.join(data_dir, "secret.key")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if os.path.exists(key_path):
        backup = "%s.bak-%s" % (key_path, stamp)
        with open(key_path, "r", encoding="utf-8") as f:
            old_text = f.read()
        with open(backup, "w", encoding="utf-8") as f:
            f.write(old_text)
        try:
            os.chmod(backup, 0o600)
        except OSError:
            pass
        report["backup"] = backup
    with open(key_path, "w", encoding="utf-8") as f:
        f.write(new_secret)
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass

    report["new_secret"] = new_secret
    report["verified"] = verify(db_file, new_secret)
    return report


def verify(db_file, secret=None, data_dir=None):
    """用指定密钥复检：库内还有几条解不开。"""
    data_dir = data_dir or os.path.dirname(db_file)
    secret = secret or _current_secret(data_dir)[0]
    f = _fernet(secret)
    conn = sqlite3.connect(db_file)
    try:
        bad = [h for h in _scan_db(conn) if _decrypt(f, h[3]) is None]
    finally:
        conn.close()
    return {"ok": len(bad) == 0, "failed": len(bad),
            "sample": ["%s.%s#%s" % (t, c, r) for t, c, r, _ in bad[:3]]}
