"""F15：复现包反向导入校验。

拿到别人给的 `repro-*.zip`，不知道「我这台机器能不能复现出同样的数」。
这里把 build_zip 的清单反过来读：commit 是否记录、环境与当前解释器差异、
数据版本 hash 是否与项目里登记的一致、种子是否显式，最后给绿/黄/红三档。

不执行包里任何脚本，纯静态解析 + 与本机已装包版本比对。
"""
from __future__ import annotations

import io
import json
import re
import zipfile

from core.integration import gitlineage

MAX_BYTES = 20 * 1024 * 1024
MAX_ENTRIES = 4000

_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_PKG_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:==|:\s*)\s*([0-9][^\s#]*)$")
_SKIP_ENV_KEYS = {"python", "python_version", "cuda", "cudnn", "os", "platform",
                  "gpu", "torch_cuda", "driver", "hostname", "created_at"}


def _worst(levels):
    order = {"green": 0, "yellow": 1, "red": 2}
    return max(levels or ["green"], key=lambda x: order.get(x, 0))


def parse_env(text):
    """把 env.txt / env_json 文本解析成 {包名小写: 版本}。

    兼容 build_zip 的 `key: value` 与常见 `pkg==1.2.3`，忽略 python/cuda 等系统键。
    """
    out = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = _PKG_RE.match(line)
        if not m:
            continue
        name, ver = m.group(1), m.group(2).strip()
        if name.lower() in _SKIP_ENV_KEYS:
            continue
        if not re.match(r"^\d", ver):
            continue
        out[name.lower()] = ver
    return out


def _local_version(name):
    try:
        from importlib.metadata import version
        return version(name)
    except Exception:
        return None


def _env_check(env_map):
    missing, mismatch = [], []
    for name, ver in list(env_map.items())[:60]:
        here = _local_version(name)
        if here is None:
            missing.append({"name": name, "pinned": ver})
        elif str(here) != str(ver):
            mismatch.append({"name": name, "pinned": ver, "local": str(here)})
    if not env_map:
        return {"id": "env", "title": "环境依赖", "level": "yellow",
                "detail": "包里没有可解析的依赖清单（env.txt 为空或格式未知）"}
    if missing or mismatch:
        parts = []
        if missing:
            parts.append("本机缺 %d 个：%s" % (
                len(missing), "、".join(x["name"] for x in missing[:5])))
        if mismatch:
            parts.append("%d 个版本不一致：%s" % (len(mismatch), "、".join(
                "%s（包内 %s / 本机 %s）" % (x["name"], x["pinned"], x["local"])
                for x in mismatch[:3])))
        return {"id": "env", "title": "环境依赖", "level": "yellow",
                "detail": "；".join(parts),
                "missing": missing[:20], "mismatch": mismatch[:20]}
    return {"id": "env", "title": "环境依赖", "level": "green",
            "detail": "本机已装 %d 个依赖且版本一致" % len(env_map)}


def _data_check(ds, project_datasets=None):
    if not ds:
        return {"id": "data", "title": "数据版本", "level": "yellow",
                "detail": "该复现包未绑定数据版本，无法核对数据是否被替换"}
    unknown = [d for d in ds if not (d.get("hash") or "").strip()]
    if unknown:
        return {"id": "data", "title": "数据版本", "level": "yellow",
                "detail": "%d 个数据集没有 content_hash：%s" % (
                    len(unknown), "、".join(str(x.get("name")) for x in unknown[:5]))}
    if project_datasets is None:
        return {"id": "data", "title": "数据版本", "level": "green",
                "detail": "%d 个数据集均带指纹（未指定项目，未做跨库核对）" % len(ds)}
    diffs = []
    for d in ds:
        key = str(d.get("name") or "").strip().lower()
        cur = project_datasets.get(key)
        if not cur:
            diffs.append("%s 项目里没有同名数据集" % d.get("name"))
        elif (cur.get("content_hash") or "") != (d.get("hash") or ""):
            diffs.append("%s 指纹不同（包内 %s / 项目 %s）" % (
                d.get("name"), str(d.get("hash"))[:8], str(cur.get("content_hash"))[:8]))
    if diffs:
        return {"id": "data", "title": "数据版本", "level": "red",
                "detail": "；".join(diffs[:5])}
    return {"id": "data", "title": "数据版本", "level": "green",
            "detail": "数据指纹与项目登记的版本一致"}


def _commit_check(sha):
    sha = (sha or "").strip()
    if not sha:
        return {"id": "commit", "title": "代码版本", "level": "red",
                "detail": "未记录 git commit，无法确认代码快照对应哪一版"}
    if not _SHA_RE.match(sha.lower()):
        return {"id": "commit", "title": "代码版本", "level": "yellow",
                "detail": "commit 字段格式异常：%s" % sha[:40]}
    if not gitlineage.available():
        return {"id": "commit", "title": "代码版本", "level": "yellow",
                "detail": "已记录 commit %s，但本机没有 git，无法核对" % sha[:8]}
    return {"id": "commit", "title": "代码版本", "level": "green",
            "detail": "已记录 commit %s（导入侧无仓库，未做存在性核对）" % sha[:8]}


def _seed_check(seed, launch_text):
    explicit = seed not in (None, "", "0", 0) or "SEED=" in (launch_text or "")
    if explicit:
        return {"id": "seed", "title": "随机种子", "level": "green",
                "detail": "种子已显式记录：%s" % (seed if seed not in (None, "") else "见 launch.sh")}
    return {"id": "seed", "title": "随机种子", "level": "yellow",
            "detail": "未显式记录种子，同机重跑也可能有波动"}


def setup_script(env_map, python_hint=""):
    """按包内依赖清单生成重建环境的 setup.sh（只装 pin 得住的包）。"""
    pins = ["%s==%s" % (n, v) for n, v in list(env_map.items())[:60]]
    lines = [
        "#!/usr/bin/env bash",
        "# 由复现包校验生成：重建与原始运行一致的环境",
        "set -euo pipefail",
        'cd "$(dirname "$0")"',
        'python3 -m venv .venv 2>/dev/null || true',
        'PY=".venv/bin/python"; [ -x "$PY" ] || PY=python3',
        '"$PY" -m pip install --upgrade pip',
    ]
    if python_hint:
        lines.append("# 原始运行环境：%s" % python_hint)
    if pins:
        lines.append('"$PY" -m pip install ' + " ".join(pins))
    else:
        lines.append('echo "包内没有可解析的依赖清单，请按 README 手工准备环境" >&2')
    lines.append('echo "[setup] done: $("$PY" -V)"')
    return "\n".join(lines) + "\n"


def inspect_zip(blob, project_datasets=None):
    """解析复现包并给出可复现性报告。

    project_datasets: {数据集名小写: {"content_hash": ...}}，给了才做跨库核对。
    """
    if not blob:
        raise ValueError("空文件")
    if len(blob) > MAX_BYTES:
        raise ValueError("复现包超过 %d MB，拒绝解析" % (MAX_BYTES // 1024 // 1024))
    try:
        zf = zipfile.ZipFile(io.BytesIO(blob))
    except zipfile.BadZipFile:
        raise ValueError("不是合法的 zip 文件")
    names = zf.namelist()
    if len(names) > MAX_ENTRIES:
        raise ValueError("zip 条目过多（%d），拒绝解析" % len(names))

    def _read(name, cap=512 * 1024):
        try:
            return zf.read(name)[:cap].decode("utf-8", "replace")
        except KeyError:
            return ""

    meta = {}
    raw_meta = _read("run.json")
    if raw_meta:
        try:
            meta = json.loads(raw_meta)
        except Exception:
            meta = {}
    run = (meta.get("run") or {}) if isinstance(meta, dict) else {}
    repro = (meta.get("repro") or {}) if isinstance(meta, dict) else {}

    ds = []
    try:
        ds = json.loads(_read("data.json", cap=1024 * 1024) or "[]")
        ds = ds if isinstance(ds, list) else []
    except Exception:
        ds = []

    env_map = parse_env(_read("env.txt", cap=256 * 1024))
    launch_text = _read("launch.sh")
    has_code = any(n.startswith("code/") for n in names) or "code.tar.gz" in names

    checks = [
        _commit_check(run.get("git_sha")),
        _env_check(env_map),
        _data_check(ds, project_datasets),
        _seed_check(repro.get("seed"), launch_text),
        {"id": "payload", "title": "代码快照", "level": "green" if has_code else "yellow",
         "detail": "包内含代码（%d 个文件）" % sum(1 for n in names if n.startswith("code/"))
         if has_code else "包里没有 code/ 或 code.tar.gz，只能按 README 手工重建"},
    ]
    level = _worst([c["level"] for c in checks])
    judge = {"green": "可复现：环境、数据与种子都有据可查",
             "yellow": "有条件复现：存在未记录项，指标可能有偏差",
             "red": "不宜直接比较：数据/代码版本对不上"}[level]
    return {
        "level": level, "judge": judge, "checks": checks,
        "summary": {
            "experiment": (meta.get("experiment") or {}).get("title") or "",
            "run_id": run.get("id"), "command": run.get("command") or "",
            "entry": repro.get("entry") or "", "seed": repro.get("seed"),
            "datasets": [{"name": d.get("name"), "version": d.get("version"),
                          "hash": d.get("hash")} for d in ds[:20]],
            "env_count": len(env_map),
            "files": len(names),
            "exported_at": meta.get("exported_at"),
        },
        "setup_sh": setup_script(env_map, repro.get("python") or ""),
    }
