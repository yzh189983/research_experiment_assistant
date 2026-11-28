"""E1 备份与恢复：快照、清单校验、篡改拒绝、恢复留档、自动备份清理。"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import config  # noqa: E402
from core import db  # noqa: E402
from core.storage import backup  # noqa: E402


def _make_db(path, users=3):
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE schema_meta(key TEXT PRIMARY KEY, value TEXT);"
        "CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT);"
        "CREATE TABLE experiments(id INTEGER PRIMARY KEY, title TEXT);")
    conn.execute("INSERT INTO schema_meta(key,value) VALUES('version','11')")
    for i in range(1, users + 1):
        conn.execute("INSERT INTO users(id,username) VALUES(?,?)", (i, "u%d" % i))
    conn.execute("INSERT INTO experiments(id,title) VALUES(1,'lr-sweep')")
    conn.commit()
    conn.close()


class BackupTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rekit-bk-")
        self.old_db = db.DB_PATH
        self.old_secret = config.SECRET_KEY_FILE
        self.old_config = config.CONFIG_FILE
        self.old_data = config.DATA_DIR
        config.DATA_DIR = self.tmp          # daily_backup 默认落在 DATA_DIR/backups
        self.src = os.path.join(self.tmp, "src.db")
        _make_db(self.src)
        db.DB_PATH = self.src
        self.secret = os.path.join(self.tmp, "secret.key")
        with open(self.secret, "wb") as f:
            f.write(b"test-secret-key-material")
        config.SECRET_KEY_FILE = self.secret
        self.cfg = os.path.join(self.tmp, "config.json")
        with open(self.cfg, "w", encoding="utf-8") as f:
            json.dump({"llm": {"model": "test"}}, f)
        config.CONFIG_FILE = self.cfg
        self.out = os.path.join(self.tmp, "backups")

    def tearDown(self):
        db.DB_PATH = self.old_db
        config.SECRET_KEY_FILE = self.old_secret
        config.CONFIG_FILE = self.old_config
        config.DATA_DIR = self.old_data
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _zip(self, path):
        return zipfile.ZipFile(path)

    # ---------- 生成与校验 ----------
    def test_create_backup_members_and_manifest(self):
        path = backup.create_backup(self.out)
        self.assertTrue(os.path.exists(path))
        self.assertEqual(os.path.getsize(path) > 0, True)
        with self._zip(path) as zf:
            names = set(zf.namelist())
            self.assertEqual(names, {backup.DB_MEMBER, backup.SECRET_MEMBER,
                                     backup.CONFIG_MEMBER, backup.MANIFEST})
        manifest = backup.verify_backup(path)
        self.assertEqual(manifest["format"], "rekit-backup/1")
        self.assertEqual(manifest["schema_version"], 11)
        self.assertEqual(manifest["tables"]["users"], 3)
        self.assertEqual(manifest["tables"]["experiments"], 1)
        self.assertTrue(manifest["include_secret"])

    def test_manifest_counts_missing_tables(self):
        path = backup.create_backup(self.out)
        manifest = backup.verify_backup(path)
        # 老库没有这些表时不应报错，直接跳过
        self.assertNotIn("metrics", manifest["tables"])

    def test_no_secret_flag(self):
        path = backup.create_backup(self.out, include_secret=False)
        with self._zip(path) as zf:
            self.assertNotIn(backup.SECRET_MEMBER, zf.namelist())
        self.assertFalse(backup.verify_backup(path)["include_secret"])

    def test_tampered_package_rejected(self):
        path = backup.create_backup(self.out)
        bad = os.path.join(self.tmp, "bad.zip")
        with zipfile.ZipFile(path) as src, zipfile.ZipFile(bad, "w") as dst:
            for info in src.infolist():
                data = src.read(info.filename)
                if info.filename == backup.DB_MEMBER:
                    data = data + b"\x00"
                dst.writestr(info, data)
        with self.assertRaises(backup.BackupError):
            backup.verify_backup(bad)

    def test_missing_database(self):
        db.DB_PATH = os.path.join(self.tmp, "nope.db")
        with self.assertRaises(backup.BackupError):
            backup.create_backup(self.out)

    def test_not_a_backup(self):
        junk = os.path.join(self.tmp, "junk.zip")
        with zipfile.ZipFile(junk, "w") as zf:
            zf.writestr("readme.txt", "hi")
        with self.assertRaises(backup.BackupError):
            backup.verify_backup(junk)

    # ---------- 恢复 ----------
    def test_restore_roundtrip_and_keep_current(self):
        path = backup.create_backup(self.out)
        # 备份后再改库，恢复应回到备份时刻
        conn = sqlite3.connect(self.src)
        conn.execute("DELETE FROM users WHERE id=3")
        conn.commit()
        conn.close()

        dst_db = os.path.join(self.tmp, "restored", "app.db")
        os.makedirs(os.path.dirname(dst_db))
        _make_db(dst_db, users=1)          # 已有旧库，用于验证留档
        dst_secret = os.path.join(self.tmp, "restored", "secret.key")
        dst_cfg = os.path.join(self.tmp, "restored", "config.json")

        res = backup.restore_backup(path, db_path=dst_db, secret_path=dst_secret,
                                    config_path=dst_cfg, with_config=True)
        self.assertTrue(os.path.exists(res["kept_current"]))
        self.assertTrue(res["secret_restored"])
        self.assertTrue(res["config_restored"])

        conn = sqlite3.connect(dst_db)
        try:
            rows = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            ver = conn.execute("SELECT value FROM schema_meta WHERE key='version'"
                               ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(rows, 3)          # 备份时刻的行数
        self.assertEqual(ver, "11")
        with open(dst_secret, "rb") as f:
            self.assertEqual(f.read(), b"test-secret-key-material")
        with open(dst_cfg, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["llm"]["model"], "test")

    def test_restore_does_not_touch_config_by_default(self):
        path = backup.create_backup(self.out)
        dst_cfg = os.path.join(self.tmp, "keep-config.json")
        with open(dst_cfg, "w", encoding="utf-8") as f:
            json.dump({"llm": {"model": "keep-me"}}, f)
        backup.restore_backup(path, db_path=os.path.join(self.tmp, "r.db"),
                              secret_path=os.path.join(self.tmp, "r.key"),
                              config_path=dst_cfg)
        with open(dst_cfg, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["llm"]["model"], "keep-me")

    # ---------- 自动备份与清理 ----------
    def test_daily_backup_idempotent(self):
        first = backup.daily_backup()
        self.assertTrue(first and os.path.exists(first))
        self.assertIsNone(backup.daily_backup())   # 今天已有一份
        self.assertEqual(len(os.listdir(self.out)), 1)

    def test_prune_auto_backups_keeps_daily_and_monthly(self):
        os.makedirs(self.out, exist_ok=True)
        days = ["202601%02d" % i for i in range(1, 11)]
        for d in days:
            open(os.path.join(self.out, backup.AUTO_PREFIX + d + ".zip"), "w").close()
        manual = os.path.join(self.out, backup.MANUAL_PREFIX + "20200101-000000.zip")
        open(manual, "w").close()

        removed = backup.prune_auto_backups(self.out, keep_daily=3, keep_monthly=1)
        left = sorted(os.listdir(self.out))
        # 保留最近 3 天 + 每月 1 号，手工包不动
        self.assertEqual(left, [backup.AUTO_PREFIX + "20260101.zip",
                                backup.AUTO_PREFIX + "20260108.zip",
                                backup.AUTO_PREFIX + "20260109.zip",
                                backup.AUTO_PREFIX + "20260110.zip",
                                backup.MANUAL_PREFIX + "20200101-000000.zip"])
        self.assertEqual(len(removed), 6)


if __name__ == "__main__":
    unittest.main()
