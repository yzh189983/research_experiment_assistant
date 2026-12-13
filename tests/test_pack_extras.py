"""M3/M4 延伸：包口令加密、单账号导出、主密钥轮换。"""
import base64
import hashlib
import json
import os
import sqlite3

import pytest

from core.migrate import keyrot, pack as pack_mod, packcrypt

SECRET = "test-master-key"


@pytest.fixture(autouse=True)
def _no_env_secret(monkeypatch):
    """整套测试的 conftest 会设 REKIT_MASTER_PASSWORD，这里只认 secret.key。"""
    monkeypatch.delenv("REKIT_MASTER_PASSWORD", raising=False)


def _fernet(secret):
    from cryptography.fernet import Fernet
    key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest())
    return Fernet(key)


def _enc(value, secret=SECRET):
    return "enc:v1:" + _fernet(secret).encrypt(value.encode()).decode()


def _make_root(tmp_path, name="root", users=("alice",), with_secret=True):
    """两三个账号的极小数据根：users/hosts/experiments/runs/metrics + workspace。"""
    root = str(tmp_path / name)
    os.makedirs(root)
    conn = sqlite3.connect(os.path.join(root, "app.db"))
    conn.executescript("""
        CREATE TABLE schema_meta(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT UNIQUE, password_hash TEXT);
        CREATE TABLE hosts(id INTEGER PRIMARY KEY, user_id INTEGER, name TEXT, password TEXT);
        CREATE TABLE experiments(id INTEGER PRIMARY KEY, user_id INTEGER, title TEXT);
        CREATE TABLE runs(id INTEGER PRIMARY KEY, user_id INTEGER, experiment_id INTEGER,
                          host_id INTEGER, remote_dir TEXT, local_dir TEXT);
        CREATE TABLE metrics(id INTEGER PRIMARY KEY, run_id INTEGER, name TEXT, value REAL);
    """)
    conn.execute("INSERT INTO schema_meta VALUES('version','23')")
    for i, username in enumerate(users, start=1):
        conn.execute("INSERT INTO users(id, username, password_hash) VALUES(?,?,?)",
                     (i, username, "h%d" % i))
        hid = conn.execute(
            "INSERT INTO hosts(user_id, name, password) VALUES(?,?,?)",
            (i, "h%d" % i, _enc("pw-%s" % username))).lastrowid
        eid = conn.execute("INSERT INTO experiments(user_id, title) VALUES(?,?)",
                           (i, "%s 的实验" % username)).lastrowid
        rid = conn.execute(
            "INSERT INTO runs(user_id, experiment_id, host_id, local_dir) VALUES(?,?,?,?)",
            (i, eid, hid, "local-runs/u%d/r1" % i)).lastrowid
        conn.execute("INSERT INTO metrics(run_id, name, value) VALUES(?,?,?)",
                     (rid, "acc", 0.9))
        ws = os.path.join(root, "workspace", "exp_%d" % eid)
        os.makedirs(ws)
        with open(os.path.join(ws, "main.py"), "w", encoding="utf-8") as f:
            f.write("print(%r)\n" % username)
    conn.commit()
    conn.close()
    if with_secret:
        with open(os.path.join(root, "secret.key"), "w", encoding="utf-8") as f:
            f.write(SECRET)
    return root


def _counts(db_path):
    conn = sqlite3.connect(db_path)
    out = {t: conn.execute('SELECT COUNT(*) FROM "%s"' % t).fetchone()[0]
           for t in ("users", "hosts", "experiments", "runs", "metrics")}
    conn.close()
    return out


def test_encrypt_file_roundtrip(tmp_path):
    src = tmp_path / "a.bin"
    src.write_bytes(b"rekit" * 5000)
    enc = tmp_path / "a.enc"
    packcrypt.encrypt_file(str(src), str(enc), "correct-horse")
    assert packcrypt.is_encrypted(str(enc))
    assert enc.read_bytes()[:9] == packcrypt.MAGIC
    out = tmp_path / "a.out"
    packcrypt.decrypt_file(str(enc), str(out), "correct-horse")
    assert out.read_bytes() == src.read_bytes()


def test_wrong_passphrase_leaves_no_plaintext(tmp_path):
    src = tmp_path / "a.bin"
    src.write_bytes(b"secret" * 1000)
    enc = tmp_path / "a.enc"
    packcrypt.encrypt_file(str(src), str(enc), "correct-horse")
    out = tmp_path / "a.out"
    with pytest.raises(packcrypt.CryptError):
        packcrypt.decrypt_file(str(enc), str(out), "wrong-horse")
    assert not out.exists()
    assert not (tmp_path / "a.out.part").exists()


def test_tampered_pack_is_rejected(tmp_path):
    src = tmp_path / "a.bin"
    src.write_bytes(b"x" * 4096)
    enc = tmp_path / "a.enc"
    packcrypt.encrypt_file(str(src), str(enc), "correct-horse")
    raw = bytearray(enc.read_bytes())
    raw[-40] ^= 0xFF          # 改密文中间一个字节
    enc.write_bytes(bytes(raw))
    with pytest.raises(packcrypt.CryptError):
        packcrypt.decrypt_file(str(enc), str(tmp_path / "o"), "correct-horse")


def test_encrypted_pack_end_to_end(tmp_path):
    root = _make_root(tmp_path, "src")
    res = pack_mod.create_pack(out_dir=str(tmp_path / "packs"), data_dir=root,
                               include_workspace=False, encrypt=True,
                               passphrase="correct-horse")
    assert res["path"].endswith(".rekitpack.enc")
    assert packcrypt.is_encrypted(res["path"])

    # 没有口令就不该能读 manifest
    with pytest.raises(pack_mod.PackError):
        pack_mod.verify_pack(res["path"], passphrase="wrong-horse")

    info = pack_mod.verify_pack(res["path"], passphrase="correct-horse")
    assert info["encrypted"] is True
    assert info["manifest"]["options"]["encrypted"] is True

    dst = str(tmp_path / "dst")
    report = pack_mod.unpack_pack(res["path"], into=dst, set_default=False,
                                  passphrase="correct-horse")
    assert report["target"] == dst
    assert _counts(os.path.join(dst, "app.db"))["experiments"] == 1


def test_only_user_export_excludes_others(tmp_path):
    root = _make_root(tmp_path, "multi", users=("alice", "bob"))
    res = pack_mod.create_pack(out_dir=str(tmp_path / "packs"), data_dir=root,
                               only_user="alice")
    manifest = res["manifest"]
    assert manifest["only_user"]["username"] == "alice"

    dst = str(tmp_path / "dst")
    pack_mod.unpack_pack(res["path"], into=dst, set_default=False)

    conn = sqlite3.connect(os.path.join(dst, "app.db"))
    names = [r[0] for r in conn.execute("SELECT username FROM users ORDER BY id")]
    titles = [r[0] for r in conn.execute("SELECT title FROM experiments")]
    conn.close()
    assert names == ["alice"]
    assert titles == ["alice 的实验"]

    ws = sorted(os.listdir(os.path.join(dst, "workspace")))
    assert len(ws) == 1 and ws[0].startswith("exp_")
    with open(os.path.join(dst, "workspace", ws[0], "main.py"), encoding="utf-8") as f:
        assert "alice" in f.read()
    # 别人的本机运行目录不该出现
    assert not os.path.exists(os.path.join(dst, "local-runs", "u2"))


def test_only_user_keeps_shared_host_it_references(tmp_path):
    """alice 的 run 用了 bob 的主机：主机行要补进来，但 bob 的 run 不能跟进来。"""
    root = _make_root(tmp_path, "shared", users=("alice", "bob"))
    conn = sqlite3.connect(os.path.join(root, "app.db"))
    conn.execute("UPDATE runs SET host_id=2 WHERE user_id=1")
    conn.commit()
    conn.close()

    res = pack_mod.create_pack(out_dir=str(tmp_path / "packs"), data_dir=root,
                               include_workspace=False, only_user="alice")
    dst = str(tmp_path / "dst")
    pack_mod.unpack_pack(res["path"], into=dst, set_default=False)

    conn = sqlite3.connect(os.path.join(dst, "app.db"))
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
    # alice 自己的 host 1 + 被 run 引用的 bob 的 host 2，但 bob 的 run 不进来
    assert conn.execute("SELECT COUNT(*) FROM hosts").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM hosts WHERE id=2").fetchone()[0] == 1
    conn.close()


def test_key_rotate_reencrypts_db_and_configs(tmp_path):
    root = _make_root(tmp_path, "rot", users=("alice", "bob"))
    os.makedirs(os.path.join(root, "users", "1"))
    with open(os.path.join(root, "users", "1", "config.json"), "w", encoding="utf-8") as f:
        json.dump({"llm": {"api_key": _enc("sk-alice")}}, f)

    before = keyrot.verify(os.path.join(root, "app.db"), SECRET)
    assert before["ok"] is True

    report = keyrot.rotate(new_password="next-master-key", data_dir=root)
    assert report["db_rows"] == 2          # 两个用户的 hosts.password
    assert report["config_values"] == 1
    assert report["backup"] and os.path.exists(report["backup"])
    with open(os.path.join(root, "secret.key"), encoding="utf-8") as f:
        assert f.read() == "next-master-key"

    conn = sqlite3.connect(os.path.join(root, "app.db"))
    values = [r[0] for r in conn.execute("SELECT password FROM hosts")]
    conn.close()
    for value in values:
        plain = _fernet("next-master-key").decrypt(value[len("enc:v1:"):].encode()).decode()
        assert plain.startswith("pw-")
    with open(os.path.join(root, "users", "1", "config.json"), encoding="utf-8") as f:
        store = json.load(f)
    assert _fernet("next-master-key").decrypt(
        store["llm"]["api_key"][len("enc:v1:"):].encode()).decode() == "sk-alice"
    assert keyrot.verify(os.path.join(root, "app.db"), "next-master-key")["ok"] is True


def test_key_rotate_refuses_when_old_key_cannot_open_everything(tmp_path):
    root = _make_root(tmp_path, "bad")
    conn = sqlite3.connect(os.path.join(root, "app.db"))
    conn.execute("INSERT INTO hosts(user_id, name, password) VALUES(1,'alien',?)",
                 (_enc("pw-alien", "another-key"),))
    conn.commit()
    conn.close()

    with pytest.raises(keyrot.RotateError) as exc:
        keyrot.rotate(new_password="next-master-key", data_dir=root)
    assert "解不开" in str(exc.value)
    # 失败时不能动 secret.key，否则旧数据的钥匙就丢了
    with open(os.path.join(root, "secret.key"), encoding="utf-8") as f:
        assert f.read() == SECRET


def test_key_rotate_dry_run_changes_nothing(tmp_path):
    root = _make_root(tmp_path, "dry")
    before = os.path.getsize(os.path.join(root, "app.db"))
    report = keyrot.rotate(new_password="next-master-key", data_dir=root, dry_run=True)
    assert report["db_rows"] == 1
    assert os.path.getsize(os.path.join(root, "app.db")) == before
    with open(os.path.join(root, "secret.key"), encoding="utf-8") as f:
        assert f.read() == SECRET
