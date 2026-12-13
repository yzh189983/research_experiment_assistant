"""M3/M4：搬迁包的打包、校验、落地与凭据检查。"""
import io
import json
import os
import sqlite3
import tarfile

import pytest

from core import crypto
from core.migrate import pack as pack_mod


def _make_root(tmp_path, secret_value=None):
    """造一个最小数据根：库 + 密钥 + 一个用户配置。"""
    root = str(tmp_path / "src")
    os.makedirs(root)
    db = os.path.join(root, "app.db")
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE schema_meta(key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO schema_meta VALUES('version','23')")
    conn.execute("CREATE TABLE hosts(id INTEGER PRIMARY KEY, password TEXT)")
    conn.execute("CREATE TABLE users(id INTEGER PRIMARY KEY, totp_secret TEXT)")
    conn.execute("CREATE TABLE runs(id INTEGER PRIMARY KEY, remote_dir TEXT)")
    conn.execute("INSERT INTO runs(remote_dir) VALUES('local-runs/u1/e1')")
    if secret_value:
        conn.commit()
        conn.close()
        os.environ["REKIT_MASTER_PASSWORD"] = secret_value
        try:
            enc = crypto.encrypt("sk-test")
        finally:
            os.environ.pop("REKIT_MASTER_PASSWORD", None)
        conn = sqlite3.connect(db)
        conn.execute("INSERT INTO hosts(password) VALUES(?)", (enc,))
    conn.commit()
    conn.close()

    if secret_value:
        with open(os.path.join(root, "secret.key"), "w", encoding="utf-8") as f:
            f.write(secret_value)
    os.makedirs(os.path.join(root, "users", "1"))
    with open(os.path.join(root, "users", "1", "config.json"), "w", encoding="utf-8") as f:
        json.dump({"llm": {"api_key": "plain"}}, f)
    return root


def test_pack_unpack_roundtrip(tmp_path):
    src = _make_root(tmp_path, secret_value="test-master")
    out = str(tmp_path / "packs")
    res = pack_mod.create_pack(out_dir=out, include_workspace=False, data_dir=src)
    assert os.path.exists(res["path"])
    assert res["manifest"]["schema_version"] == 23
    assert res["manifest"]["secrets"]["total"] == 1

    dst = str(tmp_path / "dst")
    report = pack_mod.unpack_pack(res["path"], into=dst, set_default=False)
    assert report["secrets"]["ok"] == 1
    assert not report["secrets"]["failures"]

    conn = sqlite3.connect(os.path.join(dst, "app.db"))
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
    conn.close()
    assert os.path.exists(os.path.join(dst, "secret.key"))
    assert os.path.exists(os.path.join(dst, "users", "1", "config.json"))
    # 落地后必须自带 data_dir，否则下次启动回落到默认目录
    with open(os.path.join(dst, "config.json"), encoding="utf-8") as f:
        assert json.load(f)["data_dir"] == dst
    # 包封装用的元文件不该留在数据根里
    assert not os.path.exists(os.path.join(dst, pack_mod.CHECKSUMS_NAME))


def test_tampered_pack_rejected(tmp_path):
    src = _make_root(tmp_path, secret_value="test-master")
    res = pack_mod.create_pack(out_dir=str(tmp_path / "packs"), include_workspace=False, data_dir=src)

    tampered = str(tmp_path / "bad.rekitpack")
    with tarfile.open(res["path"]) as tf:
        members = [(m, tf.extractfile(m).read()) for m in tf.getmembers() if m.isfile()]
    with tarfile.open(tampered, "w:gz") as out:
        for m, data in members:
            if m.name == "db/app.db":
                data = bytes([data[0] ^ 0xFF]) + data[1:]
            info = tarfile.TarInfo(m.name)
            info.size = len(data)
            info.mtime = m.mtime
            out.addfile(info, io.BytesIO(data))

    with pytest.raises(pack_mod.PackError, match="校验失败"):
        pack_mod.verify_pack(tampered)


def test_missing_secret_blocks_unpack(tmp_path):
    src = _make_root(tmp_path, secret_value="test-master")
    res = pack_mod.create_pack(out_dir=str(tmp_path / "packs"), include_workspace=False,
                               include_secret=False, data_dir=src)
    dst = str(tmp_path / "dst")
    with pytest.raises(pack_mod.PackError, match="secret.key"):
        pack_mod.unpack_pack(res["path"], into=dst, set_default=False)
    # 明确放行时才能落地
    report = pack_mod.unpack_pack(res["path"], into=dst, set_default=False, allow_no_secret=True)
    assert report["secrets"]["total"] == 1
    assert report["secrets"]["ok"] == 0


def test_scan_secrets_counts_three_sources(tmp_path):
    src = _make_root(tmp_path, secret_value="test-master")
    stats = pack_mod.scan_secrets(src)
    assert stats["db"] == 1
    assert stats["user_config"] == 0
    assert stats["total"] == 1


def _make_merge_root(root, username="alice", password_hash="hash-a", title="实验"):
    """两侧结构一致的极小实例：users / experiments / runs / metrics。"""
    os.makedirs(root)
    db = os.path.join(root, "app.db")
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE schema_meta(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT UNIQUE, password_hash TEXT);
        CREATE TABLE experiments(id INTEGER PRIMARY KEY, user_id INTEGER, title TEXT);
        CREATE TABLE runs(id INTEGER PRIMARY KEY, user_id INTEGER, experiment_id INTEGER, local_dir TEXT);
        CREATE TABLE metrics(id INTEGER PRIMARY KEY, run_id INTEGER, name TEXT);
    """)
    conn.execute("INSERT INTO schema_meta VALUES('version','23')")
    uid = conn.execute("INSERT INTO users(username, password_hash) VALUES(?,?)",
                       (username, password_hash)).lastrowid
    eid = conn.execute("INSERT INTO experiments(user_id, title) VALUES(?,?)",
                       (uid, title)).lastrowid
    rid = conn.execute("INSERT INTO runs(user_id, experiment_id, local_dir) VALUES(?,?,?)",
                       (uid, eid, "local-runs/u%d/r1" % uid)).lastrowid
    conn.execute("INSERT INTO metrics(run_id, name) VALUES(?, 'acc')", (rid,))
    conn.commit()
    conn.close()
    return uid, eid, rid


def test_unpack_merge_into_existing_instance(tmp_path):
    src = str(tmp_path / "src")
    _make_merge_root(src, title="源库实验")
    out = str(tmp_path / "packs")
    res = pack_mod.create_pack(out_dir=out, include_workspace=False, data_dir=src)

    dst = str(tmp_path / "dst")
    _make_merge_root(dst, title="目标库已有实验")

    report = pack_mod.unpack_pack(res["path"], into=dst, set_default=False, merge=True)

    conn = sqlite3.connect(os.path.join(dst, "app.db"))
    assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM experiments").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 2
    # 曲线跟着新 run 走，不挂到别人 run 上
    assert conn.execute("SELECT COUNT(*) FROM metrics").fetchone()[0] == 2
    conn.close()

    assert report["merge"]["plan"][0]["action"] == "merge"
    assert os.path.exists(report["backup"])
    with open(report["report_path"], encoding="utf-8") as f:
        data = json.load(f)
    assert data["merge"]["user_map"]
    # 并库不该把源的 config.json 盖过来
    assert not os.path.exists(os.path.join(dst, "unpack-report.json.tmp"))
