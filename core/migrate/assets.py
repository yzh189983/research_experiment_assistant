"""M8 文件资产清单：以库为真相核对本地文件，清理崩溃残留。

判定口径（口径太宽会把虚拟环境、数据集误判成「孤儿」，所以定得很紧）：

- 只有**本机执行**的 run（`remote_dir` 以 `local-runs/` 开头）参与核对；
  远端 SSH run 的产物本来就在服务器上，本地没有副本是正常的；
- 孤儿只在 run 目录内、深度 <= 3、扩展名属于产物白名单的文件里找；
- 运行脚本 / 参数 / 日志（`artifacts.SKIP_FILES`）永远不算孤儿——它们不登记是设计。
"""
import os

import config
from core import db
from core.integration import artifacts as art_mod

PRODUCT_EXTS = {".csv", ".tsv", ".json", ".jsonl", ".npy", ".npz", ".parquet",
                ".png", ".jpg", ".jpeg", ".svg", ".pdf", ".pt", ".pth", ".ckpt",
                ".safetensors", ".zip", ".xlsx", ".md", ".txt", ".tex", ".log",
                ".html", ".onnx", ".pkl"}
MAX_DEPTH = 3


def _local_run_dirs():
    """{run_id: 本机绝对目录}，只含 local-runs 下的 run。"""
    out = {}
    try:
        rows = db.q("SELECT id, remote_dir FROM runs WHERE remote_dir LIKE 'local-runs/%'")
    except Exception:
        return out
    for r in rows:
        d = config.resolve_path(r["remote_dir"] or "")
        if d:
            out[int(r["id"])] = d
    return out


def verify():
    """对照库与磁盘，返回 {missing, orphans, local_runs, artifacts, remote_artifacts}。

    missing：`artifacts` 行在、文件不在（多半是搬迁漏了文件）；
    orphans：目录里有产物、库里没登记（多半是 run 崩溃前的残留）。
    """
    run_dirs = _local_run_dirs()
    try:
        arts = db.q("SELECT id, run_id, name, path FROM artifacts WHERE run_id > 0")
    except Exception:
        arts = []

    registered = {}
    missing = []
    remote_artifacts = 0
    for a in arts:
        rid = int(a["run_id"] or 0)
        base = run_dirs.get(rid)
        if not base:
            remote_artifacts += 1
            continue
        rel = str(a["path"] or "").replace("\\", "/").strip("/")
        registered.setdefault(rid, set()).add(rel)
        full = os.path.join(base, *rel.split("/")) if rel else base
        if not os.path.isfile(full):
            missing.append({"artifact_id": a["id"], "run_id": rid,
                            "name": a["name"] or rel, "expected": full})

    orphans = []
    for rid, base in run_dirs.items():
        if not os.path.isdir(base):
            continue
        known = registered.get(rid, set())
        for root, dirs, names in os.walk(base):
            rel_root = os.path.relpath(root, base).replace(os.sep, "/")
            depth = 0 if rel_root == "." else rel_root.count("/") + 1
            dirs[:] = [d for d in dirs
                       if d not in art_mod.SKIP_DIRS and not d.startswith(".")]
            if depth >= MAX_DEPTH:
                dirs[:] = []
            for n in names:
                if n.startswith(".") or n in art_mod.SKIP_FILES:
                    continue
                if os.path.splitext(n)[1].lower() not in PRODUCT_EXTS:
                    continue
                rel = n if rel_root == "." else rel_root + "/" + n
                if rel in known:
                    continue
                p = os.path.join(root, n)
                try:
                    size = os.path.getsize(p)
                except OSError:
                    continue
                orphans.append({"run_id": rid, "path": p, "rel": rel, "bytes": size})

    return {"missing": missing, "orphans": orphans,
            "local_runs": len(run_dirs), "artifacts": len(arts),
            "remote_artifacts": remote_artifacts}


def prune_orphans(orphans, dry_run=True):
    """删第二类（文件有库无）。dry_run 只统计，方便先看体积再决定。"""
    removed, freed = [], 0
    for o in orphans:
        if dry_run:
            removed.append(o)
            freed += o["bytes"]
            continue
        try:
            os.remove(o["path"])
        except OSError:
            continue
        removed.append(o)
        freed += o["bytes"]
    return {"removed": removed, "bytes": freed, "dry_run": dry_run}
