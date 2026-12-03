"""N3 失败聚类：把散在各实验里的失败 run 归成「同一类问题」。

约束（见第十三版文档 N3）：

- 指纹取 `runs.log_tail`（入库时只保留最近 300 行）+ `exit_code`，不跨机读日志文件，
  200 个失败 run 也只查一次库；
- 归一化去掉路径 / 数字 / 时间戳 / 十六进制 / 日志级别前缀，再取第一条命中
  ``Error|Exception|FAILED|Killed`` 的行作种子，``sha1`` 前 12 位作签名；
- 没有日志的 run 归入「无日志」类，不静默丢掉；
- 「标记忽略」只写审计（``stage='note'``），下次查询照常返回并带 ``ignored`` 标记，
  不隐藏数据；
- 只回答「同样的问题还出现在哪」，不做自动修复。
"""
import copy
import hashlib
import json
import re
import time

from core import db
from core.ai import diagnose
from core.analysis import guard

TAIL_LINES = 40          # 每条日志只看末尾 40 行
RUNS_LIMIT = 800         # 单次聚类最多看这么多失败 run（保护）
CLUSTER_RUN_LIMIT = 200  # 单个聚类最多返回的 run 明细
CACHE_TTL = 60           # 秒
NO_LOG_SIG = "nolog"

_cache = {}

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_LEVEL = re.compile(r"^\s*(?:\[)?(?:DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL|TRACE)(?:\])?\s*[:\-]?\s*")
_TS = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?")
_CLOCK = re.compile(r"\b\d{1,2}:\d{2}:\d{2}(?:[.,]\d+)?\b")
_ABS_PATH = re.compile(r"(?:[A-Za-z]:\\|/)(?:[\w.\-]+[\\/])+[\w.\-]*")
_HEX = re.compile(r"\b0x[0-9a-fA-F]+\b|\b[0-9a-fA-F]{8,}\b")
_NUM = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")
_SEED = re.compile(r"Error|Exception|FAILED|Killed")


def normalize(line):
    """一行日志 -> 稳定指纹用的归一化文本（去掉易变的部分）。"""
    s = _ANSI.sub("", str(line or "")).strip()
    s = _LEVEL.sub("", s)
    s = _TS.sub("<ts>", s)
    s = _CLOCK.sub("<ts>", s)
    s = _ABS_PATH.sub("<path>", s)
    s = _HEX.sub("<hex>", s)
    s = _NUM.sub("<n>", s)
    return re.sub(r"\s+", " ", s).strip()


def _tail_lines(log_tail):
    lines = [ln for ln in str(log_tail or "").split("\n") if ln.strip()]
    return lines[-TAIL_LINES:]


def signature_of(log_tail, exit_code=""):
    """(signature, normalized_seed)；没有日志时返回无日志签名。"""
    lines = _tail_lines(log_tail)
    if not lines:
        return NO_LOG_SIG, ""
    seed = ""
    for line in lines:                      # 第一条命中的报错行更有代表性
        if _SEED.search(line):
            seed = line
            break
    if not seed:
        seed = lines[-1]                    # 没命中关键字就退化成「最后一行」
    norm = normalize(seed)
    raw = "%s|%s" % (norm, str(exit_code or ""))
    return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()[:12], norm


def _ignored_map(project_id):
    """签名 -> {ts, user}：按 id 升序覆盖，「取消忽略」会把标记撤掉。"""
    out = {}
    rows = db.q("""SELECT a.action, a.detail_json, a.ts, u.username
                   FROM audit_log a LEFT JOIN users u ON u.id=a.user_id
                   WHERE a.project_id=? AND a.stage='note'
                     AND a.action IN ('忽略失败聚类','取消忽略失败聚类')
                   ORDER BY a.id""", (int(project_id),))
    for r in rows:
        try:
            sig = str((json.loads(r["detail_json"] or "{}") or {}).get("signature") or "")
        except Exception:
            sig = ""
        if not sig:
            continue
        if r["action"] == "取消忽略失败聚类":
            out.pop(sig, None)
        else:
            out[sig] = {"ts": r["ts"], "user": r["username"] or ""}
    return out


def _row(run):
    return {
        "id": run["id"],
        "experiment_id": run["experiment_id"],
        "experiment_title": run.get("exp_title") or "",
        "status": run.get("status") or "",
        "exit_code": str(run.get("exit_code") or ""),
        "at": run.get("finished_at") or run.get("started_at"),
    }


def build(project_id, days=30, uid=None):
    """聚一次；返回 {clusters, totals, note}。只读，不写库。"""
    pid = int(project_id)
    days = int(days or 0)
    where = ["e.project_id=?", "r.status IN ('failed','lost')"]
    args = [pid]
    if days > 0:
        where.append("COALESCE(r.finished_at, r.started_at, 0) >= ?")
        args.append(db.now() - days * 86400)
    runs = [dict(r) for r in db.q(
        "SELECT r.id, r.experiment_id, r.exit_code, r.log_tail, r.status,"
        "       r.finished_at, r.started_at, COALESCE(e.title,'') AS exp_title"
        "  FROM runs r JOIN experiments e ON e.id=r.experiment_id"
        " WHERE " + " AND ".join(where) +
        " ORDER BY r.id DESC LIMIT ?", tuple(args + [RUNS_LIMIT]))]

    groups = {}
    for run in runs:
        sig, norm = signature_of(run.get("log_tail"), run.get("exit_code"))
        g = groups.get(sig)
        if g is None:
            g = groups[sig] = {
                "signature": sig, "normalized": norm, "sample": "",
                "runs": [], "run_count": 0, "experiment_ids": set(),
                "experiments": [], "exit_codes": [], "first_at": None, "last_at": None,
            }
        if not g["sample"]:
            lines = _tail_lines(run.get("log_tail"))
            seed = next((ln for ln in lines if _SEED.search(ln)), lines[-1] if lines else "")
            g["sample"] = str(seed).strip()[:300]
        code = str(run.get("exit_code") or "")
        if code and code not in g["exit_codes"]:
            g["exit_codes"].append(code)
        if run["experiment_id"] not in g["experiment_ids"]:
            g["experiment_ids"].add(run["experiment_id"])
            g["experiments"].append({"id": run["experiment_id"],
                                     "title": run.get("exp_title") or ""})
        at = run.get("finished_at") or run.get("started_at")
        if at:
            g["first_at"] = at if not g["first_at"] else min(g["first_at"], at)
            g["last_at"] = at if not g["last_at"] else max(g["last_at"], at)
        g["run_count"] += 1
        if len(g["runs"]) < CLUSTER_RUN_LIMIT:
            g["runs"].append(_row(run))
        g["_log_tail"] = g.get("_log_tail") or run.get("log_tail")
        g["_exit_code"] = g.get("_exit_code") or code

    ignored = _ignored_map(pid)
    out = []
    for sig, g in groups.items():
        dg = diagnose.diagnose(g.get("_log_tail") or "", g.get("_exit_code") or "", "failed")
        heal = guard.plan_heal(dg or {})
        mark = ignored.get(sig)
        out.append({
            "signature": sig,
            "label": (dg or {}).get("signature") or ("无日志" if sig == NO_LOG_SIG
                                                     else (g["normalized"][:80] or "未识别")),
            "sample": g["sample"] or "（这次运行没有留下日志）",
            "run_count": g["run_count"],
            "experiment_count": len(g["experiment_ids"]),
            "experiments": g["experiments"],
            "exit_codes": g["exit_codes"],
            "first_at": g["first_at"],
            "last_at": g["last_at"],
            "runs": g["runs"],
            "cause": (dg or {}).get("cause") or "",
            "severity": (dg or {}).get("severity") or "",
            "fixes": (dg or {}).get("fixes") or [],
            "heal": heal,
            "ignored": bool(mark),
            "ignored_at": (mark or {}).get("ts"),
            "ignored_by": (mark or {}).get("user") or "",
        })
    out.sort(key=lambda x: (x["ignored"], -x["run_count"], -(x["last_at"] or 0)))
    return {
        "project_id": pid, "days": days,
        "clusters": out,
        "totals": {"clusters": len(out), "runs": len(runs),
                   "ignored": sum(1 for c in out if c["ignored"])},
        "note": "同类失败只做归类提示，不会自动修复；「忽略」只加标记，数据仍在。",
    }


def clusters(project_id, days=30, uid=None):
    """带 60 秒内存缓存的入口。"""
    key = (int(project_id), int(days or 0))
    now = time.time()
    hit = _cache.get(key)
    if hit and now - hit[0] < CACHE_TTL:
        return copy.deepcopy(hit[1])
    data = build(project_id, days=days, uid=uid)
    _cache[key] = (now, copy.deepcopy(data))
    return data


def invalidate(project_id=None):
    """忽略标记变化后清缓存，保证下次查询立刻看到新标记。"""
    if project_id is None:
        _cache.clear()
        return
    pid = int(project_id)
    for key in [k for k in _cache if k[0] == pid]:
        _cache.pop(key, None)


def find(project_id, signature):
    """按签名取一个聚类（不走缓存，用于校验后写审计）。"""
    for c in build(project_id, days=0).get("clusters") or []:
        if c["signature"] == str(signature):
            return c
    return None
