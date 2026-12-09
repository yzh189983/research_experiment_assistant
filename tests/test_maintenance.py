"""M5/M6/M9：快照清理、版本护栏、体检与派生数据重建。"""
import os
import time

import pytest

import config
from core import db
from core.migrate import doctor, reindex
from core.storage import maintenance, migrations


def _fake_snapshot(version, mtime_offset=0):
    path = "%s.pre-v%d" % (config.DB_PATH, version)
    with open(path, "wb") as f:
        f.write(b"x")
    ts = time.time() - 1000 + mtime_offset
    os.utime(path, (ts, ts))
    return path


def _clear_snapshots():
    """整个 session 共用一个临时 data 目录，先把上一轮留下的快照清掉。"""
    for item in maintenance.list_snapshots():
        os.remove(item["path"])


def test_prune_keeps_three_newest():
    _clear_snapshots()
    for i, v in enumerate((17, 18, 19, 20, 21)):
        _fake_snapshot(v, i)
    removed = maintenance.prune_snapshots()
    assert len(removed) == 2
    names = [s["name"] for s in maintenance.list_snapshots()]
    assert len(names) == 3
    assert "app.db.pre-v21" in names and "app.db.pre-v20" in names


def test_side_files_are_not_snapshots():
    # 只放旁文件、不放主文件：glob 能匹配到它，正则必须把它排除。
    # 若同时建主文件，list_snapshots() 里的只读 sqlite 连接会顺手清掉这个
    # 无效 -wal，测试反而验证不到过滤逻辑。
    side = config.DB_PATH + ".pre-v30-wal"
    with open(side, "wb") as f:
        f.write(b"y")
    try:
        names = [s["name"] for s in maintenance.list_snapshots()]
        assert not any(n.endswith("-wal") for n in names)
        assert "app.db.pre-v30-wal" not in names
    finally:
        try:
            os.remove(side)
        except OSError:
            pass


def test_schema_too_new_blocks_init():
    conn = db.get_conn()
    conn.execute("UPDATE schema_meta SET value='999' WHERE key='version'")
    conn.commit()
    try:
        with pytest.raises(migrations.SchemaTooNew) as exc:
            db.init_db()
        assert "999" in str(exc.value)
        assert "v%d" % migrations.CURRENT_VERSION in str(exc.value)
    finally:
        conn.execute("UPDATE schema_meta SET value=? WHERE key='version'",
                     (str(migrations.CURRENT_VERSION),))
        conn.commit()


def test_doctor_has_nine_checks():
    report = doctor.run()
    assert len(report["checks"]) == 9
    assert {c["status"] for c in report["checks"]} <= {"ok", "warn", "fail"}
    assert report["exit_code"] in (0, 1)


def test_reindex_is_idempotent():
    first = reindex.run()
    second = reindex.run()
    assert first["failed"] == 0
    assert second["failed"] == 0
    assert [s["key"] for s in first["steps"]] == [s["key"] for s in second["steps"]]
