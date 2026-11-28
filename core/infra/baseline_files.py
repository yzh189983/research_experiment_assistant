"""实验的 baseline 代码：用户上传的「改造起点」。

创新点大多是在已有代码上做优化，所以新建实验时可以把 baseline 一起带上来。
文件放在 `<workspace>/exp_<id>/.baseline/`：

- 点开头，`workspace.list_files()` 会跳过，不会混进「实验文件」列表；
- 目录结构与用户上传时一致，代码生成时按这份结构改造；
- 只存文本类代码/配置，二进制直接拒掉（避免 zip 塞满磁盘）。
"""
import io
import os
import re
import shutil
import zipfile

from config import WORKSPACE_DIR

BASELINE_DIR = ".baseline"

# 允许的文本类后缀：代码、notebook、配置、说明
CODE_EXTS = {
    ".py", ".ipynb", ".md", ".markdown", ".txt", ".json", ".yaml", ".yml",
    ".toml", ".cfg", ".ini", ".sh", ".bash", ".r", ".jl", ".cpp", ".cc",
    ".c", ".h", ".hpp", ".java", ".js", ".ts", ".vue", ".sql", ".csv", ".tsv",
}

# 全局 MAX_CONTENT_LENGTH 是 12 MB，这里留出 form 开销，别让它先撞 413
MAX_FILE_BYTES = 4 * 1024 * 1024      # 单个文件 4 MB
MAX_TOTAL_BYTES = 10 * 1024 * 1024    # 单次上传 10 MB
MAX_FILES = 200
SUMMARY_BUDGET = 12000                # 拼进 prompt 的字符上限

_SKIP_DIRS = {"__MACOSX", "__pycache__", ".git", ".idea", ".vscode", "node_modules",
              ".venv", "venv", "dist", "build"}


def _root(experiment_id):
    d = os.path.join(WORKSPACE_DIR, f"exp_{experiment_id}", BASELINE_DIR)
    os.makedirs(d, exist_ok=True)
    return d


def _clean_rel(name):
    """把用户/压缩包里的路径规整成安全相对路径，非法返回 None。"""
    name = str(name or "").replace("\\", "/").strip()
    if not name or name.endswith("/"):
        return None
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        return None
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    if any(p in _SKIP_DIRS for p in parts):
        return None
    rel = "/".join(parts)
    ext = os.path.splitext(rel)[1].lower()
    if ext not in CODE_EXTS:
        return None
    return rel


def _ext_ok(rel):
    return os.path.splitext(rel)[1].lower() in CODE_EXTS


PATH_FIELD = "file:"      # 选整个文件夹时，字段名写成 file:<webkitRelativePath>


def collect_uploads(multi):
    """把 request.files 摊平成 [(相对路径, FileStorage)]。

    前端有两种传法：
    - `files` / `file`：普通多选，文件名本身就是相对路径；
    - `file:<相对路径>`：选整个文件夹，逐项带上 `webkitRelativePath`，
      这样 `src/model.py` 能按原结构落盘。
    """
    out = []
    for key in multi.keys():
        if key.startswith(PATH_FIELD):
            rel = key[len(PATH_FIELD):]
            for fs in multi.getlist(key):
                out.append((rel, fs))
        elif key in ("files", "file"):
            for fs in multi.getlist(key):
                out.append((getattr(fs, "filename", "") or "", fs))
    return out


def save_upload(experiment_id, files):
    """保存一组上传文件（多文件、整个文件夹或多文件 zip）。

    返回 {count, bytes, files:[...]}。`files` 每项可以是 FileStorage
    （用它自己的 filename 当相对路径），也可以是 (相对路径, FileStorage)，
    以便保留文件夹结构。zip 会被就地展开；不合法条目只跳过，全被跳过则抛 ValueError。
    """
    root = _root(experiment_id)
    kept, total = [], 0
    for item in files or []:
        if isinstance(item, (tuple, list)) and len(item) == 2:
            relname, fs = item
        else:
            fs, relname = item, ""
        name = relname or getattr(fs, "filename", "") or ""
        if not name:
            continue
        raw = fs.read()
        if not raw:
            continue
        if len(raw) > MAX_FILE_BYTES:
            raise ValueError(f"{name} 超过单文件 4 MB 限制")
        if total + len(raw) > MAX_TOTAL_BYTES:
            raise ValueError("baseline 代码总大小超过 10 MB，请只上传核心代码")

        if name.lower().endswith(".zip"):
            try:
                added, size = _unpack_zip(root, raw, total)
            except zipfile.BadZipFile:
                raise ValueError(f"{name} 不是有效的 zip 压缩包")
            if added:
                kept.extend(added)
                total += size
            continue

        rel = _clean_rel(name)
        if not rel or not _ext_ok(rel):
            continue  # 路径不安全或后缀不在白名单，跳过

        full = os.path.join(root, *rel.split("/"))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as fh:
            fh.write(raw)
        kept.append(rel)
        total += len(raw)
        if len(kept) > MAX_FILES:
            raise ValueError(f"文件太多（上限 {MAX_FILES} 个），请只上传核心代码")

    if not kept:
        raise ValueError("没有可保存的代码文件（支持 .py/.ipynb/.zip 等文本类文件）")
    return {"count": len(kept), "bytes": total, "files": sorted(set(kept))}


def _unpack_zip(root, raw, used_bytes):
    added, size = [], 0
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = _clean_rel(info.filename)
            if not rel or not _ext_ok(rel):
                continue
            if info.file_size > MAX_FILE_BYTES:
                continue
            if used_bytes + size + info.file_size > MAX_TOTAL_BYTES:
                raise ValueError("解压后总大小超过 10 MB，请精简 baseline 代码")
            data = zf.read(info)
            full = os.path.join(root, *rel.split("/"))
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as fh:
                fh.write(data)
            added.append(rel)
            size += len(data)
            if len(added) > MAX_FILES:
                raise ValueError(f"压缩包内文件太多（上限 {MAX_FILES} 个）")
    return added, size


def list_baseline(experiment_id):
    d = os.path.join(WORKSPACE_DIR, f"exp_{experiment_id}", BASELINE_DIR)
    if not os.path.isdir(d):
        return []
    out = []
    for base, dirs, names in os.walk(d):
        dirs[:] = [x for x in dirs if not x.startswith(".")]
        for fn in names:
            if fn.startswith("."):
                continue
            full = os.path.join(base, fn)
            out.append({"path": os.path.relpath(full, d).replace(os.sep, "/"),
                        "size": os.path.getsize(full)})
    out.sort(key=lambda x: x["path"])
    return out


def summary(experiment_id, budget=SUMMARY_BUDGET):
    """给 LLM 看的 baseline 摘要：文件树 + 尽量多的源码片段（按字节预算截断）。"""
    files = list_baseline(experiment_id)
    if not files:
        return ""
    d = os.path.join(WORKSPACE_DIR, f"exp_{experiment_id}", BASELINE_DIR)
    tree = "\n".join(f"- {f['path']}（{f['size']} B）" for f in files)
    chunks, used = [], 0
    for f in files:
        if used >= budget:
            break
        try:
            with open(os.path.join(d, *f["path"].split("/")), "r",
                      encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        room = budget - used
        body = text[:room]
        if len(text) > room:
            body += "\n…（已截断）"
        chunks.append(f"### {f['path']}\n```\n{body}\n```")
        used += len(body)
    return "baseline 代码文件清单：\n" + tree + "\n\n关键文件内容：\n" + "\n\n".join(chunks)


def clear(experiment_id):
    d = os.path.join(WORKSPACE_DIR, f"exp_{experiment_id}", BASELINE_DIR)
    if os.path.isdir(d):
        shutil.rmtree(d, ignore_errors=True)
