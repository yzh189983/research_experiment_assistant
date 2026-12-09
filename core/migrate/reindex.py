"""M9 派生数据重建：搬家后不能指望这些东西自己长回来。

派生数据的共同点：都能从主数据重算，但没人会想到要重算。
- FTS 搜索索引：库换了位置/换了实例，索引里可能还是旧内容；
- `gpu_samples_daily`：从 `gpu_samples` 明细重算（明细被压缩清理过的不动）；
- 头像：库说「有头像」但 `avatars/{uid}.png` 不在时，把标记清掉，
  前端自然回落到默认头像，避免满屏裂图；
- `metrics`：原始指标点没有可靠的重建来源，只报告现状，不做假动作。

全部用独立 SQLite 连接，所以既能作用于当前根，也能作用于刚 unpack 出来的目录
（那时进程里的 `config.DATA_DIR` 还没指过去）。
"""
import os
import sqlite3

import config


def _con(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _fts(conn):
    try:
        flag = conn.execute("SELECT value FROM schema_meta WHERE key='search_fts'").fetchone()
    except sqlite3.Error:
        return {"key": "fts", "title": "搜索索引", "status": "skip", "detail": "老库没有 schema_meta"}
    if not flag or str(flag["value"]) != "1":
        return {"key": "fts", "title": "搜索索引", "status": "skip",
                "detail": "FTS5 未启用，搜索走 LIKE"}
    try:
        conn.execute("DELETE FROM search_fts")
        rows = []
        for r in conn.execute("SELECT id, COALESCE(title,'') t, COALESCE(innovation,'') b FROM experiments"):
            rows.append(("experiment", r["id"], r["t"], r["b"]))
        for r in conn.execute("SELECT id, COALESCE(name,'') t, COALESCE(description,'') b FROM projects"):
            rows.append(("project", r["id"], r["t"], r["b"]))
        for r in conn.execute("SELECT id, COALESCE(title,'') t, COALESCE(body,'') b FROM conclusions"):
            rows.append(("conclusion", r["id"], r["t"], r["b"]))
        conn.executemany("INSERT INTO search_fts(kind, ref_id, title, body) VALUES(?,?,?,?)", rows)
        conn.commit()
        return {"key": "fts", "title": "搜索索引", "status": "ok", "detail": "重建 %d 条" % len(rows)}
    except sqlite3.Error as e:
        return {"key": "fts", "title": "搜索索引", "status": "fail", "detail": "重建失败：%s" % e}


def _gpu_daily(conn):
    try:
        src = conn.execute(
            "SELECT COUNT(*) c FROM (SELECT DISTINCT run_id, "
            "date(ts,'unixepoch','localtime') d, gpu_index FROM gpu_samples)").fetchone()["c"]
    except sqlite3.Error:
        return {"key": "gpu", "title": "GPU 日聚合", "status": "skip", "detail": "没有 gpu_samples 表"}
    if not src:
        return {"key": "gpu", "title": "GPU 日聚合", "status": "ok", "detail": "没有待聚合的采样"}
    try:
        conn.execute("""
            INSERT INTO gpu_samples_daily(run_id, day, gpu_index, samples,
                                          util_avg, util_max, mem_max_mb)
            SELECT run_id, day, gpu_index, samples, util_avg, util_max, mem_max_mb FROM (
                SELECT run_id, date(ts,'unixepoch','localtime') AS day, gpu_index,
                       COUNT(*) AS samples, AVG(util) AS util_avg,
                       MAX(util) AS util_max, MAX(mem_used_mb) AS mem_max_mb
                FROM gpu_samples GROUP BY run_id, day, gpu_index)
            ON CONFLICT(run_id, day, gpu_index) DO UPDATE SET
                samples=excluded.samples, util_avg=excluded.util_avg,
                util_max=excluded.util_max, mem_max_mb=excluded.mem_max_mb""")
        conn.commit()
        return {"key": "gpu", "title": "GPU 日聚合", "status": "ok", "detail": "重算 %d 组（不删原始采样）" % src}
    except sqlite3.Error as e:
        return {"key": "gpu", "title": "GPU 日聚合", "status": "fail", "detail": "重算失败：%s" % e}


def _metrics(conn):
    try:
        points = conn.execute("SELECT COUNT(*) c FROM metrics").fetchone()["c"]
        runs = conn.execute("SELECT COUNT(*) c FROM runs").fetchone()["c"]
    except sqlite3.Error:
        return {"key": "metrics", "title": "指标点", "status": "skip", "detail": "没有 metrics 表"}
    return {"key": "metrics", "title": "指标点", "status": "ok",
            "detail": "%d 个点 / %d 次运行（原始点无重建来源，保持不变）" % (points, runs)}


def _avatars(conn, fix=False, avatar_dir=None):
    """头像按 `{uid}.png` 命名、与 users 表对照。

    头像文件可能来自别的实例（users 表里没有这个 id），落地后前端看不到、
    磁盘却一直占着；这里把对不上的清掉，`fix` 才真删。
    """
    import glob
    base = avatar_dir or config.AVATAR_DIR
    if not os.path.isdir(base):
        return {"key": "avatars", "title": "头像", "status": "ok", "detail": "没有头像目录"}
    files = glob.glob(os.path.join(base, "*.png"))
    if not files:
        return {"key": "avatars", "title": "头像", "status": "ok", "detail": "没有头像文件"}
    try:
        uids = {int(r["id"]) for r in conn.execute("SELECT id FROM users")}
    except sqlite3.Error:
        return {"key": "avatars", "title": "头像", "status": "skip", "detail": "读不到 users 表"}
    orphans = [p for p in files if not os.path.basename(p)[:-4].isdigit()
               or int(os.path.basename(p)[:-4]) not in uids]
    if not orphans:
        return {"key": "avatars", "title": "头像", "status": "ok",
                "detail": "%d 个头像文件，均对得上用户" % len(files)}
    if fix:
        for p in orphans:
            try:
                os.remove(p)
            except OSError:
                continue
        return {"key": "avatars", "title": "头像", "status": "ok",
                "detail": "清理 %d 个对不上用户的头像文件" % len(orphans)}
    return {"key": "avatars", "title": "头像", "status": "warn",
            "detail": "%d 个头像文件对不上用户（加 --fix-avatars 清理）" % len(orphans)}


def run(db_path=None, fix_avatars=False, avatar_dir=None):
    """重建全部派生数据，返回 {db_path, steps, ok, failed}。"""
    db_path = db_path or config.DB_PATH
    if not os.path.exists(db_path):
        raise FileNotFoundError("找不到数据库：%s" % db_path)
    conn = _con(db_path)
    try:
        steps = [_fts(conn), _gpu_daily(conn), _metrics(conn),
                 _avatars(conn, fix_avatars, avatar_dir)]
    finally:
        conn.close()
    return {"db_path": db_path, "steps": steps,
            "ok": sum(1 for s in steps if s["status"] == "ok"),
            "failed": sum(1 for s in steps if s["status"] == "fail")}
