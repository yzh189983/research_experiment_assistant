"""本地实验工作区：把生成的代码落盘，支持读取/编辑。

所有落盘/读取路径都必须经过 `_safe_join`：LLM 生成的 `path` 属于外部输入，
一旦出现 `../` 或绝对路径就会写到工作区之外，因此统一在这里拦截。
"""
import json
import logging
import os
import shutil

from config import WORKSPACE_DIR
from core.infra import textfix

MAX_REL_PATH = 512          # 单个相对路径长度上限
MAX_FILE_BYTES = 8 * 1024 * 1024   # 单文件写入上限（与复现包保持一致）


def _norm_eid(experiment_id):
    """实验 ID 只允许正整数，避免 `exp_../x` 这类拼接。"""
    s = str(experiment_id).strip()
    if not s.isdigit() or int(s) <= 0:
        raise ValueError("非法实验 ID")
    return s


def exp_dir(experiment_id):
    d = os.path.join(WORKSPACE_DIR, "exp_" + _norm_eid(experiment_id))
    os.makedirs(d, exist_ok=True)
    return d


def _safe_join(base, rel_path):
    """把相对路径安全地拼到 base 下；越界、绝对路径、`..` 一律拒绝。"""
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise ValueError("非法路径：不能为空")
    if len(rel_path) > MAX_REL_PATH:
        raise ValueError("非法路径：长度超限")

    rel = rel_path.replace("\\", "/").strip()
    if rel.startswith("/") or os.path.isabs(rel) or (len(rel) > 1 and rel[1] == ":"):
        raise ValueError("非法路径：不允许绝对路径")
    if any(seg == ".." for seg in rel.split("/")):
        raise ValueError("非法路径：不允许包含 ..")

    base_real = os.path.realpath(base)
    full = os.path.realpath(os.path.join(base_real, rel))
    try:
        inside = full == base_real or os.path.commonpath([base_real, full]) == base_real
    except ValueError:
        inside = False
    if not inside:
        raise ValueError("非法路径：越出工作区")
    return full


def write_files(experiment_id, code):
    """落盘生成的文件；非法路径跳过并记日志，不影响其余文件。"""
    d = exp_dir(experiment_id)
    written, skipped = [], []
    for f in code.get("files", []) or []:
        rel = (f or {}).get("path")
        content = textfix.fix_str((f or {}).get("content") or "")
        try:
            p = _safe_join(d, rel)
        except ValueError as exc:
            skipped.append((rel, str(exc)))
            continue
        if len(content.encode("utf-8")) > MAX_FILE_BYTES:
            skipped.append((rel, "文件过大"))
            continue
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(content)
        written.append(rel)

    if skipped:
        logging.warning("实验 %s 有 %d 个文件未落盘：%s", experiment_id,
                        len(skipped), "; ".join(f"{r}（{why}）" for r, why in skipped[:5]))
    if not written and skipped:
        raise ValueError("代码文件路径全部非法，拒绝落盘")

    with open(os.path.join(d, ".code_meta.json"), "w", encoding="utf-8") as fh:
        json.dump(textfix.fix_tree({k: v for k, v in code.items() if k != "files"}),
                  fh, ensure_ascii=False, indent=2)
    return d


def list_files(experiment_id):
    d = exp_dir(experiment_id)
    out = []
    for root, dirs, files in os.walk(d):
        dirs[:] = [x for x in dirs if not x.startswith(".") and x != "__pycache__"]
        for fn in files:
            if fn.startswith("."):
                continue
            full = os.path.join(root, fn)
            rel = os.path.relpath(full, d)
            out.append({
                "path": rel,
                "size": os.path.getsize(full),
            })
    out.sort(key=lambda x: (x["path"] != "main.py", x["path"]))
    return out


def read_file(experiment_id, rel_path):
    d = exp_dir(experiment_id)
    full = _safe_join(d, rel_path)
    if not os.path.exists(full):
        return ""
    with open(full, "r", encoding="utf-8", errors="replace") as fh:
        return fh.read()


def save_file(experiment_id, rel_path, content):
    d = exp_dir(experiment_id)
    full = _safe_join(d, rel_path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as fh:
        fh.write(content)
    return rel_path


def cleanup(experiment_id):
    d = os.path.join(WORKSPACE_DIR, "exp_" + _norm_eid(experiment_id))
    if os.path.isdir(d):
        shutil.rmtree(d, ignore_errors=True)


def newest_mtime(experiment_id):
    """工作区里最新的文件修改时间（H3：判断试跑之后代码有没有再改过）。"""
    d = exp_dir(experiment_id)
    newest = 0.0
    for root, dirs, files in os.walk(d):
        dirs[:] = [x for x in dirs if not x.startswith(".") and x != "__pycache__"]
        for fn in files:
            if fn.startswith("."):
                continue
            try:
                newest = max(newest, os.path.getmtime(os.path.join(root, fn)))
            except OSError:
                continue
    return newest
