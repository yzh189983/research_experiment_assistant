"""M5 导入前体检：九项检查，每项给「通过 / 警告 / 失败」三态。

为什么值得单独做：搬迁之后出问题的现象都很像——
「库能打开但搜不到」「实验在但文件没了」「API Key 全空」。
逐项检查把「看起来正常」拆成能定位的条目，也给上线前当检查表用。
"""
import os

import config
from core import crypto, db
from core.migrate import assets as assets_mod
from core.migrate import pack as pack_mod
from core.storage import db_backend, maintenance, migrations

OK, WARN, FAIL = "ok", "warn", "fail"
_ICON = {OK: "✓", WARN: "!", FAIL: "✕"}


def _r(key, title, status, detail, items=None):
    return {"key": key, "title": title, "status": status, "detail": detail,
            "icon": _ICON[status], "items": items or []}


# ---------------- 1. 版本 ----------------

def _check_version():
    try:
        version = migrations.version_of(db.get_conn())
    except Exception as e:
        return _r("version", "库结构版本", FAIL, "读不到 schema_meta：%s" % e)
    current = migrations.CURRENT_VERSION
    if version > current:
        return _r("version", "库结构版本", FAIL,
                  "库 v%d 高于程序 v%d：换回高版本程序，或 rekit snapshot restore"
                  % (version, current))
    if version < current:
        return _r("version", "库结构版本", WARN,
                  "库 v%d 待迁移到 v%d（启动服务会自动迁移并留快照）" % (version, current))
    return _r("version", "库结构版本", OK, "v%d，与程序一致" % version)


# ---------------- 2. 密钥 ----------------

def _check_secrets():
    try:
        res = pack_mod.check_secrets()
    except Exception as e:
        return _r("secrets", "凭据可解密", FAIL, "校验过程出错：%s" % e)
    if res["total"] == 0:
        return _r("secrets", "凭据可解密", OK, "没有加密凭据")
    if res["failures"]:
        return _r("secrets", "凭据可解密", FAIL,
                  "%d / %d 条解不开（密钥不匹配或凭据来自别的实例）"
                  % (len(res["failures"]), res["total"]),
                  res["failures"][:20])
    return _r("secrets", "凭据可解密", OK, "%d 条全部可解密" % res["total"])


# ---------------- 3. 路径 ----------------

def _check_paths():
    try:
        rows = db.q("SELECT id, remote_dir, local_dir FROM runs")
    except Exception as e:
        return _r("paths", "库内路径", FAIL, "查 runs 失败：%s" % e)

    absolute, missing = 0, []
    for r in rows:
        for key in ("remote_dir", "local_dir"):
            raw = (r[key] or "").strip()
            if not raw:
                continue
            if raw.startswith("/"):
                absolute += 1
                continue
            # 只有本机执行的产物目录必须在位；远端 run 的文件在服务器上
            if raw.startswith("local-runs/") and not os.path.isdir(config.resolve_path(raw)):
                missing.append({"run_id": r["id"], "path": config.resolve_path(raw)})

    if missing:
        return _r("paths", "库内路径", WARN,
                  "%d 个本机产物目录不存在（搬迁可能漏了 local-runs）" % len(missing),
                  [m["path"] for m in missing[:10]])
    if absolute:
        return _r("paths", "库内路径", WARN,
                  "%d 条路径仍是绝对路径（换机后会悬空，可 rekit relocate 批量改）" % absolute)
    return _r("paths", "库内路径", OK, "%d 条 run 路径正常" % len(rows))


# ---------------- 4. 文件 ----------------

def _check_files():
    try:
        res = assets_mod.verify()
    except Exception as e:
        return _r("files", "文件与库对照", WARN, "核对失败：%s" % e)
    missing, orphans = res["missing"], res["orphans"]
    if missing:
        return _r("files", "文件与库对照", WARN,
                  "库有文件无 %d 项（本机 run %d 个）" % (len(missing), res["local_runs"]),
                  [m["expected"] for m in missing[:10]])
    if orphans:
        freed = sum(o["bytes"] for o in orphans) / 1048576.0
        return _r("files", "文件与库对照", OK,
                  "登记齐全；另有 %d 个未登记文件（%.1f MB），可 assets prune 清理"
                  % (len(orphans), freed))
    return _r("files", "文件与库对照", OK, "提交清单一致")


# ---------------- 5. 磁盘 ----------------

def _check_disk():
    usage = maintenance.disk_free()
    if not usage:
        return _r("disk", "磁盘余量", WARN, "读不到磁盘信息")
    total, _used, free = usage.total, usage.used, usage.free
    data_size = maintenance.dir_size(config.DATA_DIR)
    detail = "数据根 %.1f MB，磁盘剩余 %.1f GB" % (data_size / 1048576.0, free / 1073741824.0)
    if free < 1024 ** 3:
        return _r("disk", "磁盘余量", FAIL, detail + "：不足 1 GB，迁移会中途失败")
    if free < 5 * 1024 ** 3:
        return _r("disk", "磁盘余量", WARN, detail + "：建议先清备份或换盘")
    return _r("disk", "磁盘余量", OK, detail)


# ---------------- 6. 外部库 ----------------

def _check_backend():
    cfg = db_backend.backend_config()
    backend = cfg.get("backend") or "sqlite"
    if backend == "sqlite":
        return _r("backend", "存储后端", OK, "SQLite（%s）" % config.DB_PATH)
    try:
        db.q1("SELECT 1 AS ok")
    except Exception as e:
        return _r("backend", "存储后端", FAIL,
                  "%s 连不上：%s" % (backend, e))
    return _r("backend", "存储后端", OK,
              "%s %s:%s/%s 连通" % (backend, cfg.get("host"), cfg.get("port"),
                                    cfg.get("database")))


# ---------------- 7. 搜索索引 ----------------

def _check_search():
    try:
        row = db.q1("SELECT value FROM schema_meta WHERE key='search_fts'")
    except Exception:
        row = None
    if not row or str(row.get("value")) != "1":
        return _r("search", "搜索索引", WARN, "FTS5 未启用，搜索回退为 LIKE（能搜但慢）")
    try:
        n_fts = db.q1("SELECT COUNT(*) AS c FROM search_fts")["c"]
        n_main = (db.q1("SELECT COUNT(*) AS c FROM experiments")["c"]
                  + db.q1("SELECT COUNT(*) AS c FROM projects")["c"]
                  + db.q1("SELECT COUNT(*) AS c FROM conclusions")["c"])
    except Exception as e:
        return _r("search", "搜索索引", WARN, "索引表异常：%s" % e)
    if n_main == 0:
        return _r("search", "搜索索引", OK, "还没有可索引的内容")
    if abs(n_fts - n_main) > max(5, int(n_main * 0.05)):
        return _r("search", "搜索索引", WARN,
                  "索引 %d 条 / 主表 %d 条，建议 rekit reindex 重建" % (n_fts, n_main))
    return _r("search", "搜索索引", OK, "索引 %d 条，与主表一致（%d）" % (n_fts, n_main))


# ---------------- 8. 残留 ----------------

def _check_residue():
    items = []
    pid_file = os.path.join(config.BASE_DIR, "data", "server.pid")
    if os.path.exists(pid_file):
        try:
            with open(pid_file, "r", encoding="utf-8") as f:
                pid = int((f.read() or "0").strip() or 0)
        except Exception:
            pid = 0
        alive = False
        if pid > 0:
            try:
                os.kill(pid, 0)
                alive = True
            except OSError:
                alive = False
        if pid and not alive:
            items.append(pid_file + " 指向已退出的进程 %d" % pid)
    wal = config.DB_PATH + "-wal"
    if os.path.exists(wal):
        try:
            size = os.path.getsize(wal)
        except OSError:
            size = 0
        if size > 64 * 1024 * 1024:
            items.append("%s 已 %.0f MB，异常偏大（可能有未提交的长事务）"
                         % (wal, size / 1048576.0))
    if items:
        return _r("residue", "运行残留", WARN, "%d 项可清理的残留" % len(items), items)
    return _r("residue", "运行残留", OK, "无残留 pid / 异常 WAL")


# ---------------- 9. 主机私钥 ----------------

def _check_host_keys():
    try:
        rows = db.q("SELECT id, name, auth_type, key_path FROM hosts")
    except Exception as e:
        return _r("hosts", "主机私钥", WARN, "查 hosts 失败：%s" % e)
    referenced, missing = 0, []
    for r in rows:
        path = crypto.decrypt(r["key_path"] or "") or ""
        path = path.strip()
        if not path or "BEGIN" in path:          # 内联私钥内容，不是路径
            continue
        if not (path.startswith("/") or path.startswith("~")):
            continue
        referenced += 1
        real = os.path.expanduser(path)
        if not os.path.isfile(real):
            missing.append("%s（%s）" % (r["name"] or ("host#%s" % r["id"]), real))
    if missing:
        return _r("hosts", "主机私钥", FAIL,
                  "%d / %d 台主机引用的私钥文件不在本机（换机后最常见的失效点）"
                  % (len(missing), referenced), missing[:10])
    if referenced:
        return _r("hosts", "主机私钥", OK, "%d 台主机引用了本机私钥，文件都在" % referenced)
    return _r("hosts", "主机私钥", OK, "没有引用本机私钥的主机")


CHECKS = (_check_version, _check_secrets, _check_paths, _check_files, _check_disk,
          _check_backend, _check_search, _check_residue, _check_host_keys)


def run():
    """跑全部检查，返回 {ok, warn, fail, checks, data_root, version}。

    「失败」项存在时调用方应给非 0 退出码，可直接当上线检查表。
    """
    checks = []
    for fn in CHECKS:
        try:
            checks.append(fn())
        except Exception as e:      # 单项崩了不影响其余项
            checks.append(_r(fn.__name__, fn.__name__, FAIL, "检查本身出错：%s" % e))
    summary = {OK: 0, WARN: 0, FAIL: 0}
    for c in checks:
        summary[c["status"]] += 1
    info = config.data_root_info()
    return {"checks": checks, "ok": summary[OK], "warn": summary[WARN],
            "fail": summary[FAIL], "data_root": info, "version": migrations.CURRENT_VERSION,
            "exit_code": 1 if summary[FAIL] else 0}
