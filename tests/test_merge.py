"""M7：多实例并库——账号归并、id 重映射、文件目录跟随改名。"""
import os
import shutil
import sqlite3
import subprocess
import sys

import pytest

import config
from core.migrate import merge


@pytest.fixture(scope="module")
def clean_db(tmp_path_factory):
    """在子进程里跑一遍 init_db，拿到一个「干净且跑完全部迁移」的库。

    不直接复制当前测试库：全量跑时别的用例会往共享库里塞用户/审计行，
    克隆出来的目标库带着别人的脏数据，断言会被污染。
    """
    root = tmp_path_factory.mktemp("merge-base")
    env = dict(os.environ)
    env["REKIT_DATA_DIR"] = str(root / "data")
    env.setdefault("REKIT_MASTER_PASSWORD", "rekit-test-master-password-2026")
    code = "import config; from core.storage import db; db.init_db()"
    subprocess.run([sys.executable, "-c", code], env=env, check=True,
                   cwd=config.BASE_DIR, stdout=subprocess.DEVNULL)
    return str(root / "data" / "app.db")


def _clone(src, path):
    shutil.copy2(src, path)
    return path


def _add_user(path, username, password_hash, role="user"):
    conn = sqlite3.connect(path)
    cur = conn.execute(
        "INSERT INTO users (username, password_hash, role) VALUES (?,?,?)",
        (username, password_hash, role))
    uid = cur.lastrowid
    conn.commit()
    conn.close()
    return uid


def _add_experiment(path, uid, title):
    conn = sqlite3.connect(path)
    cur = conn.execute(
        "INSERT INTO experiments (user_id, title, innovation, status) VALUES (?,?,?,?)",
        (uid, title, "创新点", "draft"))
    eid = cur.lastrowid
    conn.commit()
    conn.close()
    return eid


def _add_run(path, uid, eid, local_dir):
    conn = sqlite3.connect(path)
    # host_id NOT NULL：借测试库里已有的主机，没有就造一个
    row = conn.execute("SELECT id FROM hosts LIMIT 1").fetchone()
    if row:
        hid = row[0]
    else:
        hid = conn.execute(
            "INSERT INTO hosts (user_id, name, host, username) VALUES (?,?,?,?)",
            (uid, "h", "127.0.0.1", "root")).lastrowid
    cur = conn.execute(
        "INSERT INTO runs (user_id, experiment_id, host_id, local_dir, status) VALUES (?,?,?,?,?)",
        (uid, eid, hid, local_dir, "done"))
    rid = cur.lastrowid
    conn.commit()
    conn.close()
    return rid


def _add_metric(path, rid, name="acc", value=0.9):
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO metrics (run_id, name, value, step) VALUES (?,?,?,?)",
                 (rid, name, value, 1))
    conn.commit()
    conn.close()


def _uid(path, username):
    conn = sqlite3.connect(path)
    row = conn.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
    conn.close()
    return row[0] if row else None


def _paths(tmp_path, clean_db):
    src = _clone(clean_db, str(tmp_path / "src.db"))
    dst = _clone(clean_db, str(tmp_path / "dst.db"))
    return src, dst


def test_same_name_same_password_reuses_account_and_remaps_ids(tmp_path, clean_db):
    src, dst = _paths(tmp_path, clean_db)
    dst_uid = _add_user(dst, "alice", "hash-a")
    # 目标库里已经有一条 id=1 的实验（别人的），源库也会从 id 开始排，
    # 这正是「直接 INSERT 会串数据」的场景
    _add_experiment(dst, dst_uid, "目标库已有实验")

    src_uid = _add_user(src, "alice", "hash-a")
    eid = _add_experiment(src, src_uid, "源库实验")
    rid = _add_run(src, src_uid, eid, "local-runs/u%d/demo" % src_uid)
    _add_metric(src, rid)

    report = merge.merge(src, dst)
    assert report["plan"][0]["action"] == "merge"
    assert report["user_map"][src_uid] == dst_uid

    conn = sqlite3.connect(dst)
    row = conn.execute("SELECT id, user_id FROM experiments WHERE title='源库实验'").fetchone()
    assert row is not None and row[1] == dst_uid
    new_eid = row[0]

    # run 必须挂到新实验 id 上，曲线必须挂到新 run id 上
    run = conn.execute("SELECT id, experiment_id, user_id, local_dir FROM runs WHERE experiment_id=?",
                       (new_eid,)).fetchone()
    assert run is not None
    assert run[1] == new_eid and run[2] == dst_uid
    assert "/u%d/" % dst_uid in run[3]
    assert conn.execute("SELECT COUNT(*) FROM metrics WHERE run_id=?", (run[0],)).fetchone()[0] == 1
    conn.close()

    assert not report["conflicts"]


def test_same_name_different_password_is_skipped_then_rename_works(tmp_path, clean_db):
    src, dst = _paths(tmp_path, clean_db)
    _add_user(dst, "alice", "hash-1")
    src_uid = _add_user(src, "alice", "hash-2")
    _add_experiment(src, src_uid, "同名不同密码")

    report = merge.merge(src, dst)
    assert report["plan"][0]["action"] == "skip"
    assert report["totals"]["rows"] == 0
    conn = sqlite3.connect(dst)
    assert conn.execute("SELECT COUNT(*) FROM experiments WHERE title='同名不同密码'").fetchone()[0] == 0
    conn.close()

    report = merge.merge(src, dst, rename={"alice": "alice-2"})
    assert report["plan"][0]["action"] == "new"
    conn = sqlite3.connect(dst)
    assert conn.execute("SELECT COUNT(*) FROM users WHERE username='alice-2'").fetchone()[0] == 1
    row = conn.execute("SELECT user_id FROM experiments WHERE title='同名不同密码'").fetchone()
    assert row is not None
    assert row[0] == _uid(dst, "alice-2")
    conn.close()


def test_dry_run_does_not_write(tmp_path, clean_db):
    src, dst = _paths(tmp_path, clean_db)
    src_uid = _add_user(src, "bob", "hb")
    _add_experiment(src, src_uid, "bob 的实验")
    before = sqlite3.connect(dst).execute("SELECT COUNT(*) FROM experiments").fetchone()[0]

    report = merge.merge(src, dst, dry_run=True)
    assert report["dry_run"] is True
    assert report["totals"]["rows"] >= 1
    after = sqlite3.connect(dst).execute("SELECT COUNT(*) FROM experiments").fetchone()[0]
    assert before == after


def test_no_dangling_user_ids_after_merge(tmp_path, clean_db):
    src, dst = _paths(tmp_path, clean_db)
    _add_user(dst, "carol", "hc")
    src_uid = _add_user(src, "dave", "hd")
    eid = _add_experiment(src, src_uid, "dave 的实验")
    rid = _add_run(src, src_uid, eid, "local-runs/u%d/run" % src_uid)
    _add_metric(src, rid)

    merge.merge(src, dst)

    conn = sqlite3.connect(dst)
    tables = merge._tables(conn)
    for t, info in tables.items():
        if "user_id" not in info["cols"]:
            continue
        bad = conn.execute(
            'SELECT COUNT(*) FROM "%s" WHERE user_id IS NOT NULL AND user_id != 0 '
            'AND user_id NOT IN (SELECT id FROM users)' % t).fetchone()[0]
        assert bad == 0, "%s 有 %d 行悬空 user_id" % (t, bad)
    conn.close()


def test_move_files_follows_new_ids(tmp_path):
    stage = tmp_path / "stage"
    target = tmp_path / "target"
    (stage / "workspace" / "exp_5").mkdir(parents=True)
    (stage / "workspace" / "exp_5" / "main.py").write_text("print(1)")
    (stage / "local-runs" / "u3" / "demo").mkdir(parents=True)
    (stage / "local-runs" / "u3" / "demo" / "metrics.csv").write_text("step,acc\n1,0.9")

    report = {"file_moves": {"workspace": {5: 9}, "local_runs": {3: 1}}}
    moved = merge.move_files(str(stage), str(target), report)

    assert moved == {"workspace": 1, "local_runs": 1}
    assert (target / "workspace" / "exp_9" / "main.py").exists()
    assert (target / "local-runs" / "u1" / "demo" / "metrics.csv").exists()
