"""跨 run 可比性判定（第十一版 A2）。

把原先埋在 `db.compare_experiments()` 里的「数据集版本 / seed / 环境 / 快照 / run 数」
检查提炼成独立模块，补上「关键超参」与「判据锁定」两项，并给出能否做显著性检验的门禁。

两个入口：

- `compare(runs)`：一组 run 彼此之间是否可比（同实验聚合用，参数差异算 blocker）。
- `compare_groups({"A": [...], "B": [...]})`：组间比较用，参数差异是实验设计的一部分，
  记 warn；数据集 / 判据 / 环境主版本差异仍算 blocker。

判定结果每次现算、不入库：run 属性会变，缓存容易脏。
"""
import json

LEVELS = ("ok", "warn", "blocker")
_ORDER = {"ok": 0, "warn": 1, "blocker": 2}

# 环境里「主版本不同就不可比」的键
_ENV_KEYS = {
    "python": ("python", "python_version"),
    "torch": ("torch", "torch_version", "pytorch"),
    "cuda": ("cuda", "cuda_version"),
}
_GPU_KEYS = ("gpu", "gpu_name")
_SEED_KEYS = ("seed", "random_seed")


def _load(raw, kind):
    if isinstance(raw, kind):
        return raw
    try:
        val = json.loads(raw or "")
        return val if isinstance(val, kind) else kind()
    except Exception:
        return kind()


def _first(env, keys):
    for k in keys:
        v = env.get(k)
        if v not in (None, ""):
            return str(v).strip()
    return ""


def _major(ver):
    """'3.11.4' -> '3.11'，'11.8' -> '11'，非数字原样返回。"""
    parts = str(ver or "").strip().split(".")
    if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
        return ".".join(parts[:2])
    return parts[0] if parts and parts[0].isdigit() else str(ver or "")


def _criteria_locked(run):
    """判据是否锁定：优先调用方注入，其次按 experiment_id 回查（同实验才有意义）。"""
    if "criteria_locked" in run:
        return bool(run.get("criteria_locked"))
    eid = run.get("experiment_id")
    if not eid:
        return None
    try:
        from core import db as _db
        exp = _db.get_experiment(int(eid))
        return bool((exp or {}).get("criteria_locked"))
    except Exception:
        return None


def describe(run):
    """把一个 run 行压成可比性判定需要的描述。"""
    env = _load(run.get("env_json"), dict)
    datasets = _load(run.get("dataset_json"), list)
    ds = {}
    for d in datasets:
        if isinstance(d, dict):
            name = d.get("name") or ("#%s" % (d.get("id") or "?"))
            ds[str(name)] = "%s/%s" % (d.get("version") or "v1", d.get("hash") or "-")
    return {
        "run_id": run.get("id"),
        "experiment_id": run.get("experiment_id"),
        "dataset": ds,
        "params": _load(run.get("params_json"), dict),
        "criteria_locked": _criteria_locked(run),
        "python": _first(env, _ENV_KEYS["python"]),
        "torch": _first(env, _ENV_KEYS["torch"]),
        "cuda": _first(env, _ENV_KEYS["cuda"]),
        "gpu": _first(env, _GPU_KEYS),
        "seed": _first(env, _SEED_KEYS),
        "imported": str(run.get("source") or "") == "imported",
        "sha": str(run.get("git_sha") or "").strip(),
        "finished": str(run.get("status") or "") == "finished",
    }


def _distinct(values):
    """保序去重，忽略空串。"""
    out = []
    for v in values:
        if v in (None, "", {}):
            continue
        v = json.dumps(v, ensure_ascii=False, sort_keys=True) if isinstance(v, (dict, list)) else str(v)
        if v not in out:
            out.append(v)
    return out


def _factor(key, label, values, severity, why, suggestion, detail=None):
    vals = _distinct(values)
    a = vals[0] if len(vals) > 0 else ""
    b = vals[1] if len(vals) > 1 else ""
    return {
        "key": key, "label": label, "a": a, "b": b, "severity": severity,
        "why": why, "suggestion": suggestion,
        "detail": detail or {},
        "unchecked": not vals,
        "ok": len(vals) <= 1,
    }


def _dataset_factors(descs):
    names = sorted({n for d in descs for n in d["dataset"]})
    factors = []
    imported = any(d.get("imported") for d in descs)
    for name in names:
        detail = {str(d["run_id"]): d["dataset"].get(name, "未绑定") for d in descs}
        vals = list(detail.values())
        if len({v for v in vals if v != "未绑定"}) > 1:
            # E2：外部导入 run 常常没带数据快照，降级为 warn，避免永远不可比
            sev = "warn" if imported else "blocker"
            factors.append(_factor(
                "dataset:%s" % name, "数据集「%s」版本" % name, vals, sev,
                "同一数据集取了不同版本/指纹，指标绝对值不可直接比较"
                if sev == "blocker" else
                "外部导入的 run 没带数据版本，无法确认是否同一版数据",
                "分别报告，或把 baseline 回到同一版本重跑；确认版本后用同一指纹再跑"
                if sev == "blocker" else "补一份带数据版本的导入清单，或在结论里注明",
                detail))
        elif imported and any(v == "未绑定" for v in vals) and \
                any(v != "未绑定" for v in vals):
            detail2 = {str(d["run_id"]): d["dataset"].get(name, "未绑定") for d in descs}
            factors.append(_factor(
                "dataset:%s" % name, "数据集「%s」版本" % name,
                list(detail2.values()), "warn",
                "一方是外部导入、没有数据快照，无法确认与另一方同版",
                "补导入清单里的数据集信息，或在结论里注明", detail2))
    return factors


def _metric_semantics_factor(descs):
    """E4：同名指标在指标字典里单位 / 方向不同 → warn，并说明以哪边为准。

    只看「显式登记过」的指标；未登记时行为与升级前一致，不产生噪声。
    """
    eids = sorted({int(d["experiment_id"]) for d in descs
                   if d.get("experiment_id")})
    rids = [int(d["run_id"]) for d in descs if d.get("run_id")]
    if not eids or not rids:
        return []
    try:
        from core import db
        from core.analysis import metric_defs
    except Exception:
        return []
    projects = {}
    for eid in eids:
        exp = db.q1("SELECT project_id FROM experiments WHERE id=?", (eid,))
        projects[eid] = int((exp or {}).get("project_id") or 0)
    ph = ",".join("?" * len(rids))
    names = sorted({str(r["name"]) for r in db.q(
        f"SELECT DISTINCT name FROM metrics WHERE run_id IN ({ph})", tuple(rids))
        if r["name"]})
    factors = []
    for name in names:
        seen = {}
        for eid in eids:
            entry = metric_defs.resolve(projects[eid], name, experiment_id=eid)
            if not entry:
                continue
            seen[eid] = (entry.get("unit") or "", entry.get("direction") or "")
        if len(seen) < 2:
            continue
        units = {v[0] for v in seen.values() if v[0]}
        dirs = {v[1] for v in seen.values() if v[1]}
        if len(units) > 1 or len(dirs) > 1:
            detail = {str(eid): ("单位 %s / 方向 %s" % (u or "未填", dr or "未填"))
                      for eid, (u, dr) in seen.items()}
            factors.append(_factor(
                "metric:%s" % name, "指标「%s」口径" % name,
                list(detail.values()), "warn",
                "同名指标的单位或优化方向不同，画在一起会被读成同一件事",
                "统一登记单位与方向；确属不同口径时换一个指标名再对比", detail))
    return factors


def _criteria_factors(descs):
    vals = [d["criteria_locked"] for d in descs if d["criteria_locked"] is not None]
    if len(set(vals)) > 1:
        detail = {str(d["run_id"]): ("已锁定" if d["criteria_locked"] else "未锁定")
                  for d in descs if d["criteria_locked"] is not None}
        return [_factor(
            "criteria", "判据锁定状态", vals, "blocker",
            "一方在判据锁定后跑、另一方没有，事后改判据的空间不对等",
            "锁定判据后重跑未锁定的那组，或把该组排除在统计表之外", detail)]
    return []


def _env_factors(descs, cross_group=False):
    factors = []
    for key, label in (("python", "Python 版本"), ("torch", "PyTorch 版本"),
                       ("cuda", "CUDA 版本")):
        detail = {str(d["run_id"]): (d[key] or "未记录") for d in descs}
        vals = [d[key] for d in descs if d[key]]
        if len(set(vals)) > 1:
            majors = {_major(v) for v in vals}
            sev = "blocker" if len(majors) > 1 else "warn"
            factors.append(_factor(
                key, label, vals, sev,
                "依赖主版本不同，数值与耗时都可能有系统性差异" if sev == "blocker"
                else "依赖小版本不同，通常可比，但数值可能轻微漂移",
                "用同一环境快照重跑，或在结论里注明环境差异", detail))
    detail = {str(d["run_id"]): (d["gpu"] or "未记录") for d in descs}
    gpus = [d["gpu"] for d in descs if d["gpu"]]
    if len(set(gpus)) > 1:
        factors.append(_factor(
            "gpu", "GPU 型号", gpus, "warn",
            "GPU 型号不同，耗时不可比，数值也可能受算子实现影响",
            "耗时类结论按型号分别报告", detail))
    return factors


_SEED_KEYS = {"seed", "seeds", "random_seed", "seed_num"}


def _is_seed_key(key):
    """seed 是「重复运行」维度，不是实验变量；由 _seed_factor 单独按 warn 提示。"""
    k = str(key or "").strip().lower()
    return k in _SEED_KEYS or k.startswith("seed")


def _param_keys(descs, grid_whitelist):
    wl = set(grid_whitelist or ())
    keys = set()
    for d in descs:
        keys.update(d["params"].keys())
    return sorted(k for k in keys if k not in wl and not _is_seed_key(k))


def _param_factors(descs, grid_whitelist, severity, detail_extra=None):
    factors = []
    for key in _param_keys(descs, grid_whitelist):
        detail = {str(d["run_id"]): d["params"].get(key, "未设置") for d in descs}
        vals = list(detail.values())
        if len({json.dumps(v, ensure_ascii=False, sort_keys=True) for v in vals}) > 1:
            factors.append(_factor(
                "param:%s" % key, "超参「%s」" % key, vals, severity,
                "该超参不同，指标差异无法与超参影响分开",
                "固定该超参重跑，或把它列为实验变量单独报告（批量网格内属预期差异）",
                detail))
    return factors


def _sha_factor(descs, severity="warn"):
    detail = {str(d["run_id"]): (d["sha"] or "未记录") for d in descs}
    shas = [d["sha"] for d in descs if d["sha"]]
    if len(set(shas)) > 1:
        return [_factor(
            "git_sha", "代码快照", shas, severity,
            "代码快照不同：可能是方法差异，也可能只是无关提交",
            "在结论里写明方法差异；无关提交造成的差异可忽略", detail)]
    return []


def _seed_factor(descs):
    detail = {str(d["run_id"]): (d["seed"] or "未记录") for d in descs}
    seeds = [d["seed"] for d in descs if d["seed"]]
    if len(set(seeds)) > 1:
        return [_factor(
            "seed", "随机种子", seeds, "warn",
            "不同 seed 混在一起做检验，方差里混入了种子效应",
            "每个 seed 各报一条，或固定种子后重跑；多 seed 请按 seed 分层", detail)]
    if len(seeds) == 1 and len(descs) > 1:
        return [_factor(
            "seed", "随机种子", seeds, "warn",
            "所有 run 用同一个 seed，方差被低估，p 值偏乐观",
            "补 2–3 个不同 seed 再检验", detail)]
    return []


def _sample_factor(descs):
    finished = [d for d in descs if d["finished"]]
    if len(descs) > 1 and len(finished) < 2:
        return [_factor(
            "samples", "样本量", ["%d 个已结束 run" % len(finished)], "warn",
            "只有一个已结束 run，均值等于单次结果，没有方差",
            "至少再跑 1 次同条件 run 再谈显著性", {})]
    return []


def _result(factors, checked_runs):
    blockers = [f for f in factors if f["severity"] == "blocker" and not f["ok"]]
    warns = [f for f in factors if f["severity"] == "warn" and not f["ok"]]
    level = "blocker" if blockers else ("warn" if warns else "ok")
    return {
        "comparable": not blockers,
        "level": level,
        "factors": factors,
        "blockers": [f["key"] for f in blockers],
        "warnings": [f["key"] for f in warns],
        "test_allowed": not blockers,
        "checked_runs": checked_runs,
        "summary": _summary(blockers, warns),
    }


def _summary(blockers, warns):
    if blockers:
        return "；".join("%s（%s）" % (f["label"], f["why"]) for f in blockers[:4])
    if warns:
        return "可检验，但需注意：" + "；".join(f["label"] for f in warns[:4])
    return ""


def compare(runs, grid_whitelist=None, strict_params=True):
    """一组 run 之间是否可比（同实验聚合）。

    返回 {"comparable", "level", "factors", "test_allowed", ...}；
    blocker 存在时 `test_allowed=False`。
    """
    descs = [describe(r) for r in (runs or [])]
    if len(descs) < 2:
        return _result([], [d["run_id"] for d in descs])
    factors = []
    factors += _dataset_factors(descs)
    factors += _metric_semantics_factor(descs)
    factors += _criteria_factors(descs)
    imported = any(d.get("imported") for d in descs)
    factors += _param_factors(descs, grid_whitelist,
                              "warn" if (imported or not strict_params) else "blocker")
    factors += _env_factors(descs)
    factors += _sha_factor(descs)
    factors += _seed_factor(descs)
    factors += _sample_factor(descs)
    return _result(factors, [d["run_id"] for d in descs])


def compare_groups(groups, grid_whitelist=None):
    """组间比较（A/B/C）。参数差异属实验设计，记 warn；其余判据同 `compare`。

    组内不一致（同一组里参数/数据集就不同）仍按 blocker 处理——那说明分组本身错了。
    """
    labels = list(groups or {})
    payload = {str(k): [dict(r) for r in (groups[k] or [])] for k in labels}
    all_runs = [r for rs in payload.values() for r in rs]
    descs = [describe(r) for r in all_runs]
    factors = []
    # 组内一致性
    for label, rs in payload.items():
        within = compare(rs, grid_whitelist=grid_whitelist)
        for f in within["factors"]:
            if f["severity"] == "blocker" and not f["ok"]:
                f = dict(f)
                f["label"] = "%s 组内%s" % (label, f["label"])
                factors.append(f)
    # 组间：数据集 / 判据 / 环境 / 快照 / 种子 / 参数
    factors += _dataset_factors(descs)
    factors += _criteria_factors(descs)
    factors += _env_factors(descs, cross_group=True)
    factors += _sha_factor(descs)
    factors += _seed_factor(descs)
    factors += _param_factors(descs, grid_whitelist, "warn")
    for label, rs in payload.items():
        if not rs:
            factors.append({
                "key": "group:%s" % label, "label": "%s 组为空" % label,
                "a": "", "b": "", "severity": "blocker", "why": "该组没有 run",
                "suggestion": "重新选择该组的 run", "detail": {}, "unchecked": False,
                "ok": False,
            })
    return _result(factors, [d["run_id"] for d in descs])


def split_comparable(runs, grid_whitelist=None):
    """把 run 分成「可一起统计的多数派」与「被排除的少数派」。

    规则：按 blocker 因素（数据集 + 判据 + 关键超参）分组，取成员最多的一组；
    并列时取 id 最大的（最近）。没有 blocker 时全部保留。
    """
    descs = [describe(r) for r in (runs or [])]
    comp = compare(runs, grid_whitelist=grid_whitelist)
    if comp["test_allowed"] or len(descs) < 2:
        return {"kept": list(runs or []), "excluded": [], "comparability": comp}
    by_id = {d["run_id"]: d for d in descs}

    def _sig(d):
        keys = tuple(sorted(d["dataset"].items()))
        params = {k: v for k, v in d["params"].items()
                  if k not in set(grid_whitelist or ())}
        return (keys, bool(d["criteria_locked"]), json.dumps(params, sort_keys=True,
                                                             ensure_ascii=False))

    clusters = {}
    for d in descs:
        clusters.setdefault(_sig(d), []).append(d["run_id"])
    best = max(clusters.values(), key=lambda ids: (len(ids), max(ids)))
    kept_ids = set(best)
    excluded = []
    for d in descs:
        if d["run_id"] in kept_ids:
            continue
        reasons = []
        if d["dataset"] != by_id[best[0]]["dataset"]:
            reasons.append("数据集版本不同")
        if d["criteria_locked"] != by_id[best[0]]["criteria_locked"]:
            reasons.append("判据锁定状态不同")
        if json.dumps(d["params"], sort_keys=True) != json.dumps(
                by_id[best[0]]["params"], sort_keys=True):
            reasons.append("关键超参不同")
        excluded.append({"run_id": d["run_id"],
                         "why": "、".join(reasons) or "与多数派不可比"})
    return {"kept": [r for r in (runs or []) if r.get("id") in kept_ids],
            "excluded": excluded, "comparability": comp}
