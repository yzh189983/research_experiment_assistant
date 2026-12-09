"""F2 复现包：把「跑出这个结果」所需的一切打成一个 zip。

包含：
  - code/          该 run 的代码快照（优先 git archive 指定 SHA，失败则打包工作区）
  - env.txt        环境（Python / 关键包版本 / CUDA）
  - data.json      数据版本清单（F1 的 dataset_json，含 name/version/hash/url）
  - run.json       run + 实验的元信息（命令、主机、目录、种子、指标摘要）
  - launch.sh      在远程机上一键复跑
  - README.md      说明与已知差异

模块本身不依赖 app，方便单测；上限由调用方按 config.repro.max_bytes 校验。
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import zipfile

import config
from core import workspace
from core.integration import gitlineage

MAX_CODE_BYTES = 8 * 1024 * 1024      # 单个代码文件上限
_SKIP_DIRS = {".git", "__pycache__", ".ipynb_checkpoints", "node_modules", ".venv", "venv"}


def _git_archive(repo, sha):
    """git archive 指定 commit → tar.gz 字节；不可用时返回 None。"""
    if not sha or not gitlineage.available():
        return None
    if not os.path.isdir(os.path.join(repo, ".git")):
        return None
    try:
        proc = subprocess.run(
            ["git", "archive", "--format=tar.gz", sha],
            cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    except Exception:
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    return proc.stdout


def _workspace_files(repo):
    """兜底：直接收集工作区文件（跳过 .git / 缓存 / 超大文件）。"""
    out = []
    for root, dirs, files in os.walk(repo):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for name in files:
            path = os.path.join(root, name)
            try:
                if os.path.getsize(path) > MAX_CODE_BYTES:
                    continue
                with open(path, "rb") as fh:
                    out.append((os.path.relpath(path, repo), fh.read()))
            except OSError:
                continue
    return out


def _env_of(run):
    try:
        env = json.loads(run.get("env_json") or "{}")
    except Exception:
        env = {}
    return env if isinstance(env, dict) else {}


def _seed_of(run):
    """种子记录在 env_json.seed（run 表没有独立 seed 列）。"""
    seed = _env_of(run).get("seed")
    if seed in (None, ""):
        seed = run.get("seed")
    return seed


def _entry_of(exp):
    try:
        code = json.loads(exp.get("code_json") or "{}")
    except Exception:
        code = {}
    return ((code.get("entry") if isinstance(code, dict) else None) or "main.py")


def _host_of(run):
    try:
        from core.storage import db
        row = db.q1("SELECT * FROM hosts WHERE id=?", (int(run.get("host_id") or 0),))
        return dict(row) if row else {}
    except Exception:
        return {}


def _launch_script(run, exp, host=None):
    """生成与远端 run.sh 等价的启动脚本：.venv 优先、SEED 环境变量、真正的入口文件。"""
    host = host or _host_of(run)
    remote = config.resolve_path(run.get("remote_dir") or "")
    seed = _seed_of(run)
    entry = _entry_of(exp)
    pybase = host.get("python_bin") or "python3"
    cmd = run.get("command") or '"$PY" -u %s' % entry
    lines = [
        "#!/usr/bin/env bash",
        "# 自动生成：复现 run #%s（实验 %s）" % (run.get("id"), exp.get("id")),
        "set -euo pipefail",
        'cd "$(dirname "$0")"',
        'PY=".venv/bin/python"',
        '[ -x "$PY" ] || PY="%s"' % pybase,
    ]
    if seed not in (None, ""):
        lines.append("export SEED=%s" % int(seed))
    if remote:
        lines.append("# 原始运行目录：%s" % remote)
    lines.append('echo "[repro] entry=%s seed=${SEED:-unset}"' % entry)
    lines.append(cmd)
    return "\n".join(lines) + "\n"


def _run_cost(run):
    """F14：本次运行的预估 GPU 花费；取不到就返回 None（不影响打包）。"""
    try:
        from core.storage.db import run_gpu_cost
        return run_gpu_cost(int(run.get("id")))
    except Exception:
        return None


def _readme(run, exp, host=None):
    host = host or _host_of(run)
    ds = []
    try:
        ds = json.loads(run.get("dataset_json") or "[]")
    except Exception:
        ds = []
    seed = _seed_of(run)
    lines = [
        "# 复现说明：%s" % (exp.get("title") or exp.get("name") or ("实验 %s" % exp.get("id"))),
        "",
        "- run：`#%s`" % run.get("id"),
        "- 代码版本：`%s`" % ((run.get("git_sha") or "") or "（无快照）"),
        "- 主机：`%s`" % (host.get("name") or host.get("host") or run.get("host_id") or "—"),
        "- 远程目录：`%s`" % (run.get("remote_dir") or "—"),
        "- 入口：`%s`" % _entry_of(exp),
        "- 种子：`%s`" % (seed if seed not in (None, "") else "未记录"),
    ]
    cost = _run_cost(run)
    if cost and cost.get("billable"):
        lines.append("- 本次预估成本：`%s` 元（%s GPU·小时 × %s 张卡 × %s 元/卡·时）" % (
            cost.get("cost"), cost.get("gpu_hours"), cost.get("cards"), cost.get("price")))
    elif cost:
        lines.append("- 本次预估成本：主机未设置 GPU 单价，未计入（可在「服务器」页补）")
    lines += [
        "",
        "## 数据版本",
        "",
    ]
    if ds:
        for d in ds:
            lines.append("- %s `%s`（hash `%s`）%s" % (
                d.get("name"), d.get("version"), d.get("hash") or "-", d.get("url") or ""))
    else:
        lines.append("- 该 run 未绑定数据版本（建议在实验页选择数据集后重跑）")
    lines += [
        "",
        "## 怎么复现",
        "",
        "1. 解压本包，`tar -xzf code.tar.gz -C <你的工作目录>`（或直接使用 code/ 目录）",
        "2. 按 `env.txt` 准备环境",
        "3. 用 `data.json` 里的版本核对数据",
        "4. `bash launch.sh`",
        "",
        "## 可能的差异",
        "",
        "- 机器型号 / CUDA 版本可能与原始运行不同，指标会有小幅波动",
        "- 未记录随机种子的步骤仍不可严格复现",
    ]
    return "\n".join(lines) + "\n"


def build_zip(run, exp, env_text="", extra_files=None):
    """生成复现包字节流。run/exp 为 dict 或 sqlite Row 的 dict 形式。"""
    run = dict(run)
    exp = dict(exp)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        eid = exp.get("id") or run.get("experiment_id")
        repo = workspace.exp_dir(eid) if eid else ""
        blob = _git_archive(repo, (run.get("git_sha") or "").strip()) if repo else None
        if blob:
            z.writestr("code.tar.gz", blob)
        elif repo and os.path.isdir(repo):
            for rel, data in _workspace_files(repo):
                z.writestr("code/" + rel.replace(os.sep, "/"), data)

        z.writestr("env.txt", env_text or "（未采集到环境快照）\n")
        z.writestr("data.json", json.dumps(
            json.loads(run.get("dataset_json") or "[]"), ensure_ascii=False, indent=2))
        host = _host_of(run)
        cost = _run_cost(run)
        meta = {
            "run": {k: run.get(k) for k in (
                "id", "experiment_id", "status", "command", "git_sha",
                "host_id", "remote_dir", "local_dir", "started_at", "finished_at",
                "exit_code", "env_json")},
            "experiment": {k: exp.get(k) for k in (
                "id", "name", "title", "project_id", "template_id", "tags")},
            "repro": {"entry": _entry_of(exp), "seed": _seed_of(run),
                      "python": host.get("python_bin") or "python3",
                      "hostname": host.get("name") or host.get("host") or ""},
            "cost": cost,          # F14：本次运行的预估 GPU 花费
            "exported_at": __import__("time").time(),
        }
        z.writestr("run.json", json.dumps(meta, ensure_ascii=False, indent=2))
        z.writestr("launch.sh", _launch_script(run, exp, host))
        z.writestr("README.md", _readme(run, exp, host))
        for name, data in (extra_files or {}).items():
            z.writestr(name, data)
    return buf.getvalue()


def bundle_name(run, exp):
    """下载文件名：repro-exp<eid>-run<rid>.zip"""
    eid = exp.get("id") or run.get("experiment_id") or 0
    return "repro-exp%s-run%s.zip" % (eid, run.get("id") or 0)
