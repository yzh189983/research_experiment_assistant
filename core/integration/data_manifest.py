"""第十九版 G2：数据文件级清单、重叠与跨 split 泄漏检查。

只做只读检查：在能访问到数据的执行机上 `find` + 指纹，结果落 `dataset_files`；
不下载 URL、不改数据、不做清洗。外部 URL 明确标「未检查」，不把没查说成查过。

阈值 / 口径：
- 单文件超过 64 MB 只算首尾各 1 MB 的指纹并标 `sampled=1`，避免大 checkpoint
  把体检拖死；
- 文件数上限 5000、总时长上限（超时降级为提示）；
- 跨 split 重复比例 > 阈值（默认 0）时体检给 warn；严格模式下可 fail 阻塞。
"""
import json
import os
import shlex
import time

from core import crypto, db
from core.execution import backend, ssh_runner

DEFAULT_LIMIT = 5000
MAX_FILE_BYTES = 64 * 1024 * 1024
SAMPLE_BYTES = 1024 * 1024
SCAN_TIMEOUT = 180

_SPLIT_ALIASES = {
    "train": "train", "training": "train", "trainset": "train",
    "val": "val", "valid": "val", "validation": "val", "dev": "val",
    "test": "test", "testing": "test", "testset": "test", "eval": "test",
}


def _shell_path(path):
    """执行机上的安全路径写法：展开 ~，其余交给 shlex。"""
    text = str(path or "").strip()
    if not text:
        return '""'
    if text == "~":
        return '"$HOME"'
    if text.startswith("~/"):
        rest = text[2:]
        return '"$HOME"/' + shlex.quote(rest) if rest else '"$HOME"'
    return shlex.quote(text)


def is_external(dataset):
    return "://" in str((dataset or {}).get("url") or "")


def scan_supported(dataset):
    """只有本地路径 / 执行机能访问的数据版本才扫描。"""
    url = str((dataset or {}).get("url") or "").strip()
    return bool(url) and not is_external(dataset)


def _scan_script(root, limit=DEFAULT_LIMIT):
    qroot = _shell_path(root)
    return r"""
ROOT=%(root)s
LIMIT=%(limit)d
if [ ! -d "$ROOT" ]; then
  echo "__REKIT_MANIFEST_ERR__ 路径不存在或不是目录"
  exit 0
fi
fsize() { stat -c %%s "$1" 2>/dev/null || stat -f %%z "$1" 2>/dev/null || echo 0; }
fmtime() { stat -c %%Y "$1" 2>/dev/null || stat -f %%m "$1" 2>/dev/null || echo 0; }
fsha() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum | cut -d' ' -f1
  else shasum -a 256 | cut -d' ' -f1; fi
}
FILES=$(find "$ROOT" -type f 2>/dev/null | head -n $((LIMIT + 1)))
TOTAL=$(printf '%%s\n' "$FILES" | sed '/^$/d' | wc -l | tr -d ' ')
printf '%%s\n' "$FILES" | sed '/^$/d' | head -n "$LIMIT" | while IFS= read -r f; do
  size=$(fsize "$f")
  mtime=$(fmtime "$f")
  case "$size" in
    ''|*[!0-9]*) size=0 ;;
  esac
  if [ "$size" -gt 67108864 ]; then
    hash=$({ head -c 1048576 "$f"; tail -c 1048576 "$f"; } 2>/dev/null | fsha)
    sampled=1
  else
    hash=$(fsha < "$f")
    sampled=0
  fi
  rel=${f#"$ROOT"/}
  printf '%%s\t%%s\t%%s\t%%s\t%%s\n' "$sampled" "$size" "$mtime" "$hash" "$rel"
done
if [ "$TOTAL" -gt "$LIMIT" ]; then
  echo "__REKIT_MANIFEST_TRUNCATED__"
fi
""" % {"root": qroot, "limit": int(limit)}


def parse_scan_output(out):
    """解析清单脚本输出。返回 (files, error, truncated)。"""
    files, error, truncated = [], "", False
    for line in (out or "").splitlines():
        if line.startswith("__REKIT_MANIFEST_ERR__"):
            error = line[len("__REKIT_MANIFEST_ERR__"):].strip()
            continue
        if line == "__REKIT_MANIFEST_TRUNCATED__":
            truncated = True
            continue
        parts = line.split("\t", 4)
        if len(parts) != 5:
            continue
        sampled, size, mtime, digest, rel = parts
        if not rel:
            continue
        try:
            files.append({"rel_path": rel, "size": int(float(size or 0)),
                          "mtime": float(mtime or 0), "sha256": digest,
                          "sampled": 1 if sampled == "1" else 0})
        except (TypeError, ValueError):
            continue
    return files, error, truncated


def generate(dataset, host, limit=DEFAULT_LIMIT):
    """在 host 上扫描 dataset.url 指向的目录，返回 {ok, files, meta}。

    异常一律降级成 error 文案，不抛出（体检 / 页面都不该被扫描拖坏）。
    """
    ds = dict(dataset or {})
    if not scan_supported(ds):
        return {"ok": False, "files": [],
                "error": "外部 URL 不下载扫描，请把数据放到执行机能访问的目录再生成清单"}
    if not host:
        return {"ok": False, "files": [], "error": "找不到执行机，无法生成数据清单"}
    root = str(ds.get("url") or "").strip().rstrip("/")
    client = None
    t0 = time.time()
    try:
        client = backend.connect(host, timeout=20)
        code, out, err = ssh_runner.run(client, _scan_script(root, limit=limit),
                                        timeout=SCAN_TIMEOUT)
        files, scan_err, truncated = parse_scan_output(out)
        if scan_err:
            return {"ok": False, "files": [], "error": scan_err}
        if code != 0 and not files:
            return {"ok": False, "files": [],
                    "error": crypto.redact((err or "扫描失败"))[:300]}
        meta = {
            "host_id": int(host.get("id") or 0),
            "host_name": host.get("name") or "",
            "root": root,
            "file_count": len(files),
            "truncated": bool(truncated),
            "sampled": sum(1 for f in files if f.get("sampled")),
            "duration_ms": int((time.time() - t0) * 1000),
            "scanned_at": db.now(),
        }
        return {"ok": True, "files": files, "meta": meta, "error": ""}
    except Exception as exc:
        return {"ok": False, "files": [],
                "error": crypto.redact("扫描数据目录失败：%s" % exc)[:300]}
    finally:
        if client is not None and not getattr(client, "is_local", False):
            try:
                backend.drop(host)
            except Exception:
                pass


def save_manifest(dataset, files, meta):
    """把扫描结果落库；空清单也记录「扫过、0 个文件」。"""
    ds = dict(dataset or {})
    return db.replace_dataset_files(ds.get("id"), ds.get("project_id"), files, meta)


def split_of(rel_path):
    """按顶层目录判断 train / val / test；其余归 other。"""
    first = str(rel_path or "").replace("\\", "/").split("/", 1)[0].strip().lower()
    return _SPLIT_ALIASES.get(first, "other")


def _dup_groups(files):
    """按 sha256 归组，返回 [(sha, [file...])]，只保留真正重复的组。"""
    by_hash = {}
    for f in files:
        digest = str(f.get("sha256") or "")
        if not digest:
            continue
        by_hash.setdefault(digest, []).append(f)
    return [(h, rows) for h, rows in by_hash.items() if len(rows) > 1]


def leak(dataset_id):
    """同一版本内跨 split 的重复比例与重复文件列表（只读）。"""
    files = db.list_dataset_files(dataset_id)
    info = db.dataset_manifest_info(dataset_id)
    groups = _dup_groups(files)
    cross, within = [], []
    involved = set()
    for digest, rows in groups:
        splits = {split_of(f.get("rel_path")) for f in rows}
        paths = sorted({f.get("rel_path") for f in rows})
        item = {"sha256": digest, "paths": paths, "splits": sorted(splits),
                "sampled": any(f.get("sampled") for f in rows)}
        if len(splits) > 1:
            cross.append(item)
            involved.update(paths)
        else:
            within.append(item)
    total = len(files)
    ratio = (len(involved) / total) if total else 0.0
    split_counts = {}
    for f in files:
        key = split_of(f.get("rel_path"))
        split_counts[key] = split_counts.get(key, 0) + 1
    return {
        "dataset_id": int(dataset_id),
        "checked": bool(files),
        "generated_at": info.get("generated_at") or 0,
        "file_count": total,
        "split_counts": split_counts,
        "cross_split_groups": cross,
        "within_split_groups": within,
        "cross_split_ratio": round(ratio, 4),
        "sampled": sum(1 for f in files if f.get("sampled")),
        "source": info.get("meta") or {},
        "note": "" if files else "还没有生成文件清单，无法检查跨 split 重复",
    }


def overlap(project_id, a_id, b_id):
    """两个数据版本的重叠：相同 / 变化 / 新增 / 删除 + 重复文件。"""
    info_a = db.dataset_manifest_info(a_id)
    info_b = db.dataset_manifest_info(b_id)
    rows_a = db.list_dataset_files(a_id)
    rows_b = db.list_dataset_files(b_id)
    map_a = {str(f.get("rel_path")): f for f in rows_a}
    map_b = {str(f.get("rel_path")): f for f in rows_b}
    same, changed, added, removed = [], [], [], []
    for path, fa in map_a.items():
        fb = map_b.get(path)
        if not fb:
            removed.append({"rel_path": path, "sha256": fa.get("sha256"),
                            "sampled": bool(fa.get("sampled"))})
        elif str(fa.get("sha256") or "") == str(fb.get("sha256") or ""):
            same.append({"rel_path": path, "sha256": fa.get("sha256")})
        else:
            changed.append({"rel_path": path,
                            "sha256_a": fa.get("sha256"),
                            "sha256_b": fb.get("sha256"),
                            "sampled": bool(fa.get("sampled") or fb.get("sampled"))})
    for path, row in map_b.items():
        if path not in map_a:
            added.append({"rel_path": path, "sha256": row.get("sha256"),
                          "sampled": bool(row.get("sampled"))})
    large = [x for x in (same + changed + added + removed) if x.get("sampled")]
    base = max(len(map_a), len(map_b))
    return {
        "ok": True,
        "a": {"id": int(a_id), "files": len(map_a), "manifest": info_a},
        "b": {"id": int(b_id), "files": len(map_b), "manifest": info_b},
        "counts": {"same": len(same), "changed": len(changed),
                   "added": len(added), "removed": len(removed)},
        "overlap_ratio": round(len(same) / base, 4) if base else 0.0,
        "same": same[:500], "changed": changed[:500],
        "added": added[:500], "removed": removed[:500],
        "sampled": large,
        "duplicates_a": _dup_list(rows_a),
        "duplicates_b": _dup_list(rows_b),
        "note": _overlap_note(info_a, info_b),
    }


def _dup_list(files):
    out = []
    for digest, rows in _dup_groups(files):
        out.append({"sha256": digest,
                    "paths": sorted({f.get("rel_path") for f in rows}),
                    "sampled": any(f.get("sampled") for f in rows)})
    return out[:200]


def _overlap_note(info_a, info_b):
    missing = [x for x in (("A", info_a), ("B", info_b)) if not x[1].get("files")]
    if missing:
        return "、".join(x[0] for x in missing) + " 还没有文件清单，对比只包含已有清单的一侧"
    return ""


def check_for_datasets(project_id, ds_ids, strict=False):
    """体检用的摘要：跨 split 重复比例、清单状态、未检查的数据版本。

    返回 (checks, has_fail)：checks 是 envcheck._item 形状的列表。
    """
    items, has_fail = [], False
    for did in (ds_ids or []):
        row = db.q1("SELECT * FROM project_datasets WHERE id=?", (int(did),))
        if not row:
            continue
        ds = dict(row)
        name = ds.get("name") or ("#%s" % did)
        if is_external(ds):
            items.append({"key": "data:%s:overlap" % name, "label": "数据「%s」" % name,
                          "status": "warn",
                          "detail": "外部 URL 不在体检中下载扫描，重叠 / 泄漏未检查：%s"
                                    % str(ds.get("url") or "")[:160],
                          "fix": "把数据放到执行机能访问的目录，生成清单后再检查"})
            continue
        info = db.dataset_manifest_info(did)
        if not info.get("files"):
            items.append({"key": "data:%s:overlap" % name, "label": "数据「%s」" % name,
                          "status": "warn",
                          "detail": "还没有文件清单，跨 split 重复未检查",
                          "fix": "在项目「数据集」页生成清单后再体检"})
            continue
        result = leak(did)
        ratio = float(result.get("cross_split_ratio") or 0)
        if ratio > 0:
            paths = []
            for g in result.get("cross_split_groups") or []:
                paths += g.get("paths") or []
            paths = sorted(set(paths))[:6]
            status = "fail" if strict else "warn"
            has_fail = has_fail or strict
            items.append({
                "key": "data:%s:overlap" % name, "label": "数据「%s」" % name,
                "status": status,
                "detail": "跨 split 重复 %.1f%%（%d 组）：%s"
                          % (ratio * 100, len(result.get("cross_split_groups") or []),
                             "、".join(paths)),
                "fix": "重新划分 train / val / test，避免验证集与训练集共用文件"})
        else:
            items.append({"key": "data:%s:overlap" % name, "label": "数据「%s」" % name,
                          "status": "ok",
                          "detail": "清单 %d 个文件，未发现跨 split 重复%s"
                                    % (result.get("file_count") or 0,
                                       "（含采样指纹）" if result.get("sampled") else "")})
        if int(result.get("sampled") or 0) and (result.get("file_count") or 0) > 0:
            ratio_sampled = (result.get("sampled") or 0) / float(result["file_count"])
            if ratio_sampled > 0.2:
                items.append({"key": "data:%s:sampled" % name,
                              "label": "数据「%s」采样" % name, "status": "warn",
                              "detail": "%d/%d 个文件只算了首尾指纹，重复比例是近似值"
                                        % (result.get("sampled"), result["file_count"]),
                              "fix": "需要精确结论时，缩小单文件体积或单独核对大文件"})
    return items, has_fail


def report_section(dataset_json):
    """实验报告里的「数据检查」一节：只汇总已生成清单的版本，不现场扫描。"""
    try:
        rows = json.loads(dataset_json or "[]")
    except Exception:
        rows = []
    out = []
    for ds in rows:
        did = int(ds.get("id") or 0)
        if not did:
            continue
        name = ds.get("name") or ("#%s" % did)
        url = str(ds.get("url") or "")
        item = {"id": did, "name": name, "url": url, "checked": False,
                "external": "://" in url}
        if item["external"]:
            item["note"] = "外部 URL，未检查重叠 / 泄漏"
            out.append(item)
            continue
        info = db.dataset_manifest_info(did)
        item["generated_at"] = info.get("generated_at") or 0
        item["file_count"] = info.get("files") or 0
        item["source"] = info.get("meta") or {}
        if not info.get("files"):
            item["note"] = "未生成文件清单，未检查"
            out.append(item)
            continue
        result = leak(did)
        item.update({"checked": True,
                     "cross_split_ratio": result.get("cross_split_ratio") or 0,
                     "cross_split_count": len(result.get("cross_split_groups") or []),
                     "sampled": result.get("sampled") or 0,
                     "paths": sorted({p for g in (result.get("cross_split_groups") or [])
                                      for p in (g.get("paths") or [])})[:20]})
        if result.get("sampled"):
            item["note"] = "部分文件只算首尾指纹，重复比例为近似值"
        out.append(item)
    return out
