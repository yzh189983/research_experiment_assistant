"""第二十版 H5：检查点登记（哪一版权重值得留）。

只登记元数据与哈希，权重文件仍留在执行机；不复制、不托管、不做推理服务。

识别策略（识别不出就进「待确认」，不硬猜）：
- 候选：artifacts 里 kind='model' 的文件，加上可配置扩展名（.joblib/.bin/.pkl…）；
- 文件名识别 `epoch-3` / `checkpoint-1000` / `best` / `last`；
- 日志识别「saved checkpoint ... step 500」「best val_acc=0.91」等常见写法；
- 指标取该 step 最近的一行 metrics，取不到就留空并标「未关联」。
"""
import json
import posixpath
import re

import config
from core import db

DEFAULT_EXTS = (".pt", ".pth", ".ckpt", ".safetensors", ".onnx", ".h5", ".joblib",
                ".bin", ".pkl", ".pth.tar")
MAX_CHECKPOINTS = 200

_EPOCH_RE = re.compile(r"epoch[-_]?(\d+)", re.I)
_STEP_RE = re.compile(r"(?:checkpoint|ckpt|step|iter)[-_]?(\d+)", re.I)
_STAMP_RE = re.compile(r"(\d{4,})(?=\.|$)")
_LOG_SAVE_RE = re.compile(
    r"(?:saved|save|saving|writing)\s+(?:a\s+)?(?:new\s+)?(?:checkpoint|ckpt|model)"
    r".*?(?:step|iter|epoch)\s*[=:\s]\s*(\d+)", re.I)
_LOG_BEST_RE = re.compile(
    r"\bbest\b[^0-9\-]{0,40}?([\w/.\-]+)\s*[=:]\s*(-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)")
_LOG_BEST_STEP_RE = re.compile(r"\bbest\b[^\n]{0,60}?(?:step|epoch)\s*[=:\s]\s*(\d+)", re.I)


def _extra_exts():
    try:
        cfg = config.load_config().get("checkpoints") or {}
        raw = cfg.get("extensions") or []
        if isinstance(raw, str):
            raw = [x.strip() for x in raw.split(",")]
        out = tuple(str(x).lower() if str(x).startswith(".") else "." + str(x).lower()
                    for x in raw if str(x).strip())
        return tuple(dict.fromkeys(DEFAULT_EXTS + out))
    except Exception:
        return DEFAULT_EXTS


def is_candidate(name, kind=""):
    low = str(name or "").lower()
    if str(kind or "") == "model":
        return True
    return any(low.endswith(ext) for ext in _extra_exts())


def _metric_names(experiment_id):
    """实验关心的指标名：计划里的 metrics 优先，其次最近 run 出现过的。"""
    names = []
    try:
        exp = db.q1("SELECT * FROM experiments WHERE id=?", (int(experiment_id),)) or {}
        plan = json.loads(exp.get("plan_json") or "{}")
        names += [m.get("name") for m in (plan.get("metrics") or [])
                  if isinstance(m, dict) and m.get("name")]
    except Exception:
        pass
    try:
        rows = db.q("""SELECT DISTINCT m.name FROM metrics m JOIN runs r ON r.id=m.run_id
                       WHERE r.experiment_id=? LIMIT 20""", (int(experiment_id),))
        names += [r["name"] for r in rows]
    except Exception:
        pass
    return list(dict.fromkeys([n for n in names if n]))


def _metric_at(experiment_id, step=None, preferred=""):
    """取该 step 最近的指标行；没有 step 就取实验主指标的最后一个值。"""
    names = _metric_names(experiment_id)
    pick = preferred if preferred in names else (names[0] if names else "")
    if not pick:
        return "", None
    if step is None:
        # 只有 epoch / 完全没步数时不能拿「最后一个指标」冒充，宁可留空标「未关联」
        return "", None
    row = db.q1("""SELECT m.name, m.value FROM metrics m JOIN runs r ON r.id=m.run_id
                   WHERE r.experiment_id=? AND m.name=? AND m.step IS NOT NULL
                     AND ABS(COALESCE(m.step,0) - ?) < 0.51
                   ORDER BY ABS(COALESCE(m.step,0) - ?) LIMIT 1""",
                (int(experiment_id), str(pick), float(step), float(step)))
    if row:
        return row["name"], row["value"]
    row = db.q1("""SELECT m.name, m.value FROM metrics m JOIN runs r ON r.id=m.run_id
                   WHERE r.experiment_id=? AND m.name=? AND COALESCE(m.step,0) <= ?
                   ORDER BY COALESCE(m.step,0) DESC, m.id DESC LIMIT 1""",
                (int(experiment_id), str(pick), float(step)))
    if row:
        return row["name"], row["value"]
    return "", None


def parse_name(name):
    """从文件名识别 step / epoch / 角色；识别不出返回空。"""
    base = posixpath.basename(str(name or ""))
    low = base.lower()
    out = {"step": None, "epoch": None, "role": ""}
    m = _EPOCH_RE.search(base)
    if m:
        out["epoch"] = float(m.group(1))
    m = _STEP_RE.search(base)
    if m:
        out["step"] = float(m.group(1))
    if not out["step"] and not out["epoch"]:
        m = _STAMP_RE.search(base)
        if m:
            out["step"] = float(m.group(1))
    if "best" in low:
        out["role"] = "best"
    elif re.search(r"(?:^|[-_.])last(?:[-_.]|$)", low):
        out["role"] = "last"
    return out


def parse_log(lines):
    """从日志里识别保存检查点的 step / epoch 与 best 指标。"""
    out = {"saved_step": None, "saved_epoch": None,
           "best_metric": "", "best_value": None, "best_step": None, "line": ""}
    for raw in (lines or []):
        text = str(raw)
        m = _LOG_SAVE_RE.search(text)
        if m:
            out["saved_step"] = float(m.group(1))
            out["line"] = text[:200]
        m = _LOG_BEST_RE.search(text)
        if m:
            try:
                out["best_metric"] = m.group(1).strip("[]()")
                out["best_value"] = float(m.group(2))
            except ValueError:
                pass
        m = _LOG_BEST_STEP_RE.search(text)
        if m:
            out["best_step"] = float(m.group(1))
    return out


def _artifact_rows(run_id):
    return [dict(r) for r in db.q(
        "SELECT * FROM artifacts WHERE run_id=? ORDER BY id", (int(run_id),))]


def sync_run(run_id, experiment_id, uid=None, log_lines=None):
    """把某个 run 的产物登记成检查点元数据。返回写入的条数。"""
    # 不按当前上下文过滤：收尾扫描发生在后台线程，用户上下文可能是默认 admin
    run = db.q1("SELECT * FROM runs WHERE id=?", (int(run_id),)) or {}
    exp = db.q1("SELECT * FROM experiments WHERE id=?", (int(experiment_id),)) or {}
    rows = [a for a in _artifact_rows(run_id)
            if is_candidate(a.get("name"), a.get("kind"))]
    if not rows:
        return 0
    if log_lines is None:
        log_lines = (run.get("log_tail") or "").split("\n")
    loginfo = parse_log(log_lines)
    if len(rows) > MAX_CHECKPOINTS:
        rows = rows[:MAX_CHECKPOINTS]
    project_id = int(exp.get("project_id") or 0)
    owner = uid or exp.get("user_id") or run.get("user_id")
    n = 0
    for a in rows:
        info = parse_name(a.get("name"))
        step, epoch = info["step"], info["epoch"]
        role = info["role"]
        source = "name"
        if step is None and epoch is None and loginfo["saved_step"] is not None:
            # 文件名没有步数：只有恰好一个候选时才用日志里的保存步数，不批量猜
            if len(rows) == 1:
                step = loginfo["saved_step"]
                source = "log"
        metric_name, metric_value = _metric_at(experiment_id, step)
        if metric_value is None and loginfo["best_value"] is not None and step is not None:
            metric_name, metric_value = loginfo["best_metric"], loginfo["best_value"]
            source = "log"
        if not role and loginfo["best_step"] is not None and step == loginfo["best_step"]:
            role = "best"
            source = "log"
        if not role and len(rows) == 1:
            role = "last" if str(run.get("status")) == "finished" else ""
        db.upsert_checkpoint({
            "user_id": owner, "project_id": project_id,
            "experiment_id": int(experiment_id), "run_id": int(run_id),
            "artifact_id": int(a.get("id") or 0), "path": a.get("path") or "",
            "name": a.get("name") or "", "step": step, "epoch": epoch,
            "metric_name": metric_name or "", "metric_value": metric_value,
            "role": role or "", "source": source, "note": "",
            "size": int(a.get("size") or 0), "sha256": a.get("sha256") or "",
            "stale": 0,
        })
        n += 1
    return n


def scan_remote(run_id, uid=None):
    """按需扫描远端目录：先登记产物，再同步检查点。返回 (count, error)。"""
    run = db.get_run(run_id)
    if not run:
        return 0, "运行记录不存在"
    remote_dir = run.get("remote_dir") or ""
    if not remote_dir:
        return 0, "这次运行没有远端目录，无法扫描"
    host = db.get_host(run["host_id"], include_secrets=True)
    if not host:
        return 0, "主机不存在"
    from core.execution import backend
    from core.integration import artifacts as artifacts_mod
    client = None
    try:
        client = backend.connect(host, timeout=15)
        sftp = client.open_sftp()
        try:
            items = artifacts_mod.scan_sftp(sftp, remote_dir)
            # 远端有、库里没有 / 大小变了：按当前文件补 sha256 与大小
            for it in items:
                if not is_candidate(it.get("name"), it.get("kind")):
                    continue
                try:
                    full = posixpath.join(remote_dir, it["path"])
                    st = sftp.stat(full)
                    it["size"] = int(getattr(st, "st_size", it.get("size") or 0) or 0)
                except Exception:
                    continue
        finally:
            sftp.close()
        artifacts_mod.register(run_id, run["experiment_id"], items, uid=uid)
    except Exception as exc:
        return 0, "扫描失败：%s" % str(exc)[:300]
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
    n = sync_run(run_id, run["experiment_id"], uid=uid)
    return n, ""


def refresh_stale(run_id, uid=None):
    """刷新远端文件状态：不存在 / 大小变化 → 标「已失效」。返回变更条数。"""
    rows = db.list_checkpoints(run_id=run_id)
    if not rows:
        return 0
    run = db.get_run(run_id) or {}
    host = db.get_host(run.get("host_id"), include_secrets=True) if run else None
    if not host or not run.get("remote_dir"):
        return 0
    from core.execution import backend
    changed = 0
    client = None
    try:
        client = backend.connect(host, timeout=15)
        sftp = client.open_sftp()
        try:
            for c in rows:
                full = posixpath.join(run["remote_dir"], c["path"])
                try:
                    st = sftp.stat(full)
                    size = int(getattr(st, "st_size", 0) or 0)
                    stale = 1 if (c.get("size") and size != int(c["size"])) else 0
                except Exception:
                    stale = 1
                if stale != int(c.get("stale") or 0):
                    db.mark_checkpoint_stale(c["id"], stale)
                    changed += 1
                elif c.get("size") and size != int(c["size"]):   # pragma: no cover
                    db.update_checkpoint(c["id"], size=size)
        finally:
            sftp.close()
    except Exception:
        return changed
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
    return changed


def _abs_path(run, path):
    base = config.resolve_path(run.get("remote_dir") or "")
    if not path:
        return ""
    if path.startswith("/"):
        return path
    return posixpath.join(base, path) if base else path


def model_card(checkpoint_id, fmt="md"):
    """模型卡：回答「这个数字来自哪版权重」。只读，不复制文件。"""
    c = db.get_checkpoint(checkpoint_id)
    if not c:
        return None, "检查点不存在"
    run = db.get_run(c["run_id"]) or {}
    exp = db.get_experiment(c["experiment_id"]) or {}
    try:
        env = json.loads(run.get("env_json") or "{}")
    except Exception:
        env = {}
    try:
        datasets = json.loads(run.get("dataset_json") or "[]")
    except Exception:
        datasets = []
    data = {
        "name": c.get("name"), "path": c.get("path"),
        "abs_path": _abs_path(run, c.get("path")),
        "sha256": c.get("sha256"), "size": c.get("size"),
        "step": c.get("step"), "epoch": c.get("epoch"),
        "metric": {"name": c.get("metric_name"), "value": c.get("metric_value")},
        "role": c.get("role") or "regular", "role_source": c.get("source"),
        "stale": bool(c.get("stale")),
        "experiment": {"id": exp.get("id"), "title": exp.get("title")},
        "run": {"id": run.get("id"), "status": run.get("status"),
                "git_sha": run.get("git_sha"), "started_at": run.get("started_at"),
                "finished_at": run.get("finished_at")},
        "seed": env.get("seed"), "datasets": datasets,
        "note": c.get("note") or "",
        "generated_at": db.now(),
        "disclaimer": "角色标签可能是规则或人工标记，不构成统计结论；文件未复制，仍在执行机。",
    }
    if fmt == "json":
        return json.dumps(data, ensure_ascii=False, indent=2), ""
    metric = ""
    if data["metric"]["name"]:
        metric = "%s = %s" % (data["metric"]["name"], data["metric"]["value"])
    ds = "、".join("%s %s" % (d.get("name") or "", d.get("version") or "")
                   for d in datasets if isinstance(d, dict)) or "未绑定数据版本"
    md = "\n".join([
        "# 模型卡 · %s" % (data["name"] or "检查点"),
        "",
        "- 实验：%s（#%s）" % (data["experiment"]["title"] or "", data["experiment"]["id"]),
        "- 运行：run #%s（%s）" % (data["run"]["id"], data["run"]["status"] or ""),
        "- 代码快照：%s" % (data["run"]["git_sha"] or "未锁定"),
        "- 数据版本：%s" % ds,
        "- 随机种子：%s" % (data["seed"] if data["seed"] is not None else "未记录"),
        "- 检查点：step=%s epoch=%s 标签=%s（来源 %s）"
        % (data["step"] if data["step"] is not None else "—",
           data["epoch"] if data["epoch"] is not None else "—",
           data["role"], data["role_source"] or "name"),
        "- 指标：%s" % (metric or "未关联"),
        "- 路径：`%s`" % (data["abs_path"] or data["path"] or ""),
        "- SHA256：`%s`" % (data["sha256"] or "未计算"),
        "- 大小：%s 字节" % (data["size"] or 0),
        "- 状态：%s" % ("已失效（远端文件不存在或大小变化）" if data["stale"] else "可用"),
        "",
        "> %s" % data["disclaimer"],
        "",
    ])
    return md, ""


def run_view(run_id, uid=None):
    """run 详情里的检查点小节数据：列表 + 是否需要手动补。"""
    run = db.get_run(run_id) or {}
    rows = db.list_checkpoints(run_id=run_id)
    items = []
    for c in rows:
        items.append({
            "id": c["id"], "name": c.get("name"), "path": c.get("path"),
            "abs_path": _abs_path(run, c.get("path")),
            "step": c.get("step"), "epoch": c.get("epoch"),
            "metric_name": c.get("metric_name"), "metric_value": c.get("metric_value"),
            "role": c.get("role") or "", "source": c.get("source") or "name",
            "size": c.get("size") or 0, "sha256": c.get("sha256") or "",
            "stale": bool(c.get("stale")), "note": c.get("note") or "",
            "artifact_id": c.get("artifact_id") or 0,
        })
    unsorted = [i for i in items if i["step"] is None and i["epoch"] is None]
    return {
        "run_id": int(run_id),
        "enabled": bool(items),
        "items": items,
        "pending": [i["id"] for i in unsorted],
        "best": next((i["id"] for i in items if i["role"] == "best"), 0),
        "note": ("没有识别出的检查点。可点「扫描」从远端产物目录重新识别；"
                 "识别不出的会留在「待确认」，可手动补 step / 标签。"
                 if not items else ""),
    }
