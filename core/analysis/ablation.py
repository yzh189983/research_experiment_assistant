"""第二十二版 J3：消融批次与消融表。

只组织「完整模型 = 基线」与「逐项移除 = 变体」的独立 run，复用现有批次、
代码快照、参数注入（REKIT_PARAM_* / params.json）与统计口径（replication /
stats），不接管训练框架、不写「模块有效 / 显著提升」这类结论性文案。
"""
import json
import re

from core import db
from core.analysis import replication as repl_mod

MAX_SEEDS = 9
MAX_RUNS = 24
BASE_NAME = "完整模型"
PARAM_KEY_RE = re.compile(r"^[A-Za-z_][\w.\-]{0,30}$")


def _clean_params(raw, where="参数"):
    if not isinstance(raw, dict):
        raise ValueError("%s必须是 JSON 对象" % where)
    out = {}
    for k, v in raw.items():
        key = str(k or "").strip()
        if not PARAM_KEY_RE.match(key):
            raise ValueError("%s里有不合法的参数名：%s（字母 / 数字 / 下划线，不能带空格）"
                             % (where, key or "(空)"))
        if isinstance(v, (dict, list, tuple)):
            raise ValueError("%s %s 的值必须是单个标量（字符串 / 数字 / 布尔）" % (where, key))
        if v is None:
            continue
        out[key] = v
    return out


def normalize_config(d):
    """校验并规范化消融配置。

    输入：{"base": {...}, "variants": [{"name","params","note"}], "seeds": 1|N,
           "base_name": 可选}
    返回 {"base": {...}, "base_name": "完整模型",
          "variants": [{"name","params","note"}], "seeds": [int...]}
    任何不合法的输入抛 ValueError（路由转 400，文案可读）。
    """
    if not isinstance(d, dict):
        raise ValueError("请求体必须是 JSON 对象")
    base = d.get("base")
    if not isinstance(base, dict) or not base:
        raise ValueError("缺少 base 参数：请给出完整模型的参数（JSON 对象）")
    base = _clean_params(base, "base ")
    raw_variants = d.get("variants")
    if not isinstance(raw_variants, list) or not raw_variants:
        raise ValueError("消融变体不能为空：至少给 1 个变体")
    variants, names = [], set()
    for i, item in enumerate(raw_variants, 1):
        if not isinstance(item, dict):
            raise ValueError("第 %d 个变体必须是对象（含 name / params）" % i)
        name = str(item.get("name") or "").strip()
        if not name:
            raise ValueError("第 %d 个变体缺少名称" % i)
        if name in names:
            raise ValueError("变体名称重复：%s" % name)
        if name == BASE_NAME:
            raise ValueError("变体名称不能与基线名称「%s」相同" % BASE_NAME)
        names.add(name)
        params = item.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise ValueError("变体「%s」的 params 必须是 JSON 对象" % name)
        params = _clean_params(params, "变体「%s」" % name)
        variants.append({"name": name[:120], "params": params,
                         "note": str(item.get("note") or "")[:300]})
    raw_seeds = d.get("seeds", 1)
    if isinstance(raw_seeds, str) and raw_seeds.strip().isdigit():
        raw_seeds = int(raw_seeds.strip())
    if isinstance(raw_seeds, bool) or not isinstance(raw_seeds, int):
        if isinstance(raw_seeds, float) and raw_seeds.is_integer():
            raw_seeds = int(raw_seeds)
        else:
            raise ValueError("seeds 需为 1～%d 的整数" % MAX_SEEDS)
    if raw_seeds < 1 or raw_seeds > MAX_SEEDS:
        raise ValueError("seeds 需在 1～%d 之间" % MAX_SEEDS)
    total = (len(variants) + 1) * raw_seeds
    if total > MAX_RUNS:
        raise ValueError("消融批次共需 %d 个 run，超过单批上限 %d（减少变体或 seeds）"
                         % (total, MAX_RUNS))
    seeds = repl_mod.seeds_for(raw_seeds, "random")
    return {
        "base": base,
        "base_name": BASE_NAME,
        "variants": variants,
        "seeds": seeds,
        "size": raw_seeds,
    }


def expand(config):
    """把规范化配置展开成串行执行的 run 列表。

    顺序：每个 seed 下先基线再各变体；同一批所有变体共用同一组 seed，
    避免「消融掉了别的变量」。每个变体参数 = base 合并 variant.params。
    """
    combos = []
    for seed in (config.get("seeds") or []):
        groups = [{"name": config.get("base_name") or BASE_NAME, "role": "base",
                   "params": dict(config.get("base") or {}), "note": ""}]
        for v in (config.get("variants") or []):
            merged = dict(config.get("base") or {})
            merged.update(v.get("params") or {})
            groups.append({"name": v.get("name"), "role": "variant",
                           "params": merged, "note": v.get("note") or ""})
        for g in groups:
            combos.append({"name": g["name"], "role": g["role"],
                           "params": g["params"], "note": g["note"],
                           "seed": int(seed)})
    return combos


def related_run_ids(run):
    """占位：消融 run 关系由 batch_id 与 ablation_json 表达。"""
    return []


def _loads(text, default):
    try:
        v = json.loads(text or "")
        return v if isinstance(v, type(default)) else default
    except Exception:
        return default


def _last_metric(run, name):
    vals = _loads(run.get("metrics_json"), [])
    for m in vals if isinstance(vals, list) else []:
        if not isinstance(m, dict) or m.get("name") != name:
            continue
        v = m.get("last")
        if v is None:
            v = m.get("value")
        try:
            return float(v) if v is not None else None
        except (TypeError, ValueError):
            return None
    return None


def _primary_metric(exp, runs, explicit=""):
    if explicit:
        return str(explicit)
    try:
        crit = _loads(exp.get("criteria_json"), {})
        for key in ("success", "failure"):
            for item in (crit.get(key) or []):
                if isinstance(item, dict) and item.get("metric"):
                    return str(item["metric"])
    except Exception:
        pass
    try:
        plan = _loads(exp.get("plan_json"), {})
        for item in (plan.get("metrics") or []):
            name = item.get("name") if isinstance(item, dict) else item
            if name:
                return str(name)
    except Exception:
        pass
    # 兜底：任一 run 的第一个指标（按 name 排序保证稳定）
    for r in runs or []:
        vals = _loads(r.get("metrics_json"), [])
        names = sorted(str(m.get("name")) for m in vals
                       if isinstance(m, dict) and m.get("name"))
        if names:
            return names[0]
    return ""


def metric_direction(exp, name):
    """主指标方向：指标字典 > 方案 metrics[].higher_better > 常见命名兜底。"""
    if not name:
        return "higher"
    eid = int((exp or {}).get("id") or 0)
    try:
        from core.analysis import metric_defs
        d = metric_defs.direction_for_experiment(eid, name, default="")
        if d in ("higher", "lower"):
            return d
    except Exception:
        pass
    try:
        plan = _loads((exp or {}).get("plan_json"), {})
        for m in (plan.get("metrics") or []):
            if isinstance(m, dict) and str(m.get("name") or "") == name:
                if m.get("higher_better") is False:
                    return "lower"
                if m.get("higher_better") is True:
                    return "higher"
    except Exception:
        pass
    low = str(name).lower()
    if any(k in low for k in ("loss", "err", "error", "ppl", "perplexity", "wer",
                              "mae", "mse", "rmse", "cer", "latency", "time")):
        return "lower"
    return "higher"


def _duration(run, now_ts=None):
    import time
    start = float(run.get("started_at") or 0)
    if not start:
        return 0.0
    end = float(run.get("finished_at") or 0)
    if not end:
        if str(run.get("status") or "") in ("finished", "failed", "lost", "stopped",
                                            "cancelled", "canceled"):
            end = start
        else:
            end = float(now_ts or time.time())
    return max(0.0, end - start)


def _variant_of(run):
    data = _loads(run.get("ablation_json"), {})
    if isinstance(data, dict) and data.get("variant"):
        return str(data.get("variant")), str(data.get("role") or "variant")
    return "", "variant"


def batch_config(batch):
    raw = batch.get("variants")
    if raw is None:
        raw = _loads(batch.get("variants_json"), [])
    if isinstance(raw, dict):
        return raw
    # 兼容只有 matrix_json 的旧数据
    try:
        m = json.loads(batch.get("matrix_json") or "{}")
    except Exception:
        m = {}
    if isinstance(m, dict) and m.get("base") is not None:
        return m
    return {}


def table_for_batch(batch_id, metric="", now_ts=None):
    """算一张消融表（一个批次一行一个变体，含失败 / 缺失行）。

    返回 {"batch_id", "experiment_id", "metric", "direction", "base_name",
          "has_base", "empty", "note", "rows": [...]}
    """
    batch = db.get_run_batch(batch_id)
    if not batch:
        return None
    if str(batch.get("kind") or "matrix") != "ablation":
        return None
    cfg = batch_config(batch) or {}
    exp = db.q1("SELECT * FROM experiments WHERE id=?",
                (int(batch.get("experiment_id") or 0),)) or {}
    runs = [dict(r) for r in db.q(
        "SELECT * FROM runs WHERE batch_id=? AND COALESCE(purpose,'full')<>'smoke' "
        "ORDER BY id", (int(batch_id),))]
    name = _primary_metric(exp, runs, explicit=metric)
    direction = metric_direction(exp, name)

    base_name = str(cfg.get("base_name") or BASE_NAME)
    configured = [{"name": base_name, "role": "base",
                   "note": ""}]
    for v in (cfg.get("variants") or []):
        if isinstance(v, dict) and v.get("name"):
            configured.append({"name": str(v["name"]), "role": "variant",
                               "note": v.get("note") or ""})
    # 配置缺失时以 run 上的 ablation_json 兜底补行（不丢失败 / 历史 run）
    if not (cfg.get("variants") or []):
        seen = {c["name"] for c in configured}
        for r in runs:
            vn, role = _variant_of(r)
            if vn and vn not in seen:
                configured.append({"name": vn, "role": role, "note": ""})
                seen.add(vn)

    groups = {}
    for r in runs:
        vn, role = _variant_of(r)
        if not vn:
            # 老数据 / 手工 run：按基线处理，避免整行消失
            vn, role = base_name, "base"
        groups.setdefault(vn, []).append(r)

    # 成本表（现有成本口径：GPU 卡时 × 主机单价 + LLM 用量）
    try:
        gpu_cost = {int(x["run_id"]): float(x.get("cost") or 0)
                    for x in db.gpu_cost_rows(experiment_id=int(exp.get("id") or 0))}
    except Exception:
        gpu_cost = {}
    try:
        llm_rows = db.q("""SELECT run_id, SUM(cost) AS c FROM usage_log
                           WHERE run_id IN (SELECT id FROM runs WHERE batch_id=?)
                           GROUP BY run_id""", (int(batch_id),))
        llm_cost = {int(r["run_id"]): float(r["c"] or 0) for r in llm_rows}
    except Exception:
        llm_cost = {}

    rows = []
    base_stats = None
    for item in configured:
        vn = item["name"]
        rs = groups.get(vn, [])
        finished = [r for r in rs if str(r.get("status") or "") == "finished"]
        values = []
        if name:
            for r in finished:
                v = _last_metric(r, name)
                if v is not None:
                    values.append(v)
        st = repl_mod._stats(values) if values else {"n": 0}
        costs = [gpu_cost.get(int(r["id"]), 0.0) + llm_cost.get(int(r["id"]), 0.0)
                 for r in rs]
        durs = [_duration(r, now_ts=now_ts) for r in rs]
        status = "ok"
        if not rs:
            status = "missing"
        elif not finished:
            status = "failed"
        elif len(finished) < len(rs) or (cfg.get("seeds") and len(rs) < len(cfg["seeds"])):
            status = "partial"
        elif values and len(values) < len(finished):
            status = "partial"
        elif not values and name:
            status = "failed"
        row = {
            "variant": vn, "role": item["role"], "note": item.get("note") or "",
            "metric": name, "direction": direction,
            "n": int(st.get("n") or 0),
            "mean": st.get("mean"), "std": st.get("std"),
            "ci95": st.get("ci95"),
            "values": st.get("values") or [],
            "status": status,
            "status_label": {"ok": "完成", "partial": "部分完成",
                             "failed": "失败", "missing": "缺失"}[status],
            "runs": [{"id": int(r["id"]), "status": r.get("status"),
                      "seed": (_loads(r.get("env_json"), {}) or {}).get("seed")}
                     for r in rs],
            "cost_mean": round(sum(costs) / len(costs), 4) if costs else None,
            "duration_mean": round(sum(durs) / len(durs), 1) if durs else None,
            "delta": None, "ci95_delta": None, "within_noise": None,
            "cost_delta": None, "duration_delta": None,
        }
        if item["role"] == "base":
            base_stats = row
            row["delta"] = 0.0 if st.get("n") else None
        rows.append(row)

    has_base = bool(base_stats and base_stats.get("n"))
    base_mean = base_stats.get("mean") if has_base else None
    base_std = float(base_stats.get("std") or 0) if has_base else 0.0
    for row in rows:
        if row["role"] == "base":
            continue
        if not has_base or row.get("mean") is None:
            continue
        raw_diff = float(row["mean"]) - float(base_mean)
        signed = raw_diff if direction != "lower" else -raw_diff
        row["raw_diff"] = round(raw_diff, 6)
        row["delta"] = round(signed, 6)
        # seeds>1：差值是否落在种子噪声内（复用 H6 的边界：不自动判显著）
        if int(row.get("n") or 0) >= 2 or int((base_stats or {}).get("n") or 0) >= 2:
            noise = float(row.get("std") or 0.0)
            if noise <= 0 and base_std > 0:
                noise = base_std
            row["within_noise"] = bool(abs(raw_diff) <= noise)
        if row.get("cost_mean") is not None and base_stats.get("cost_mean") is not None:
            row["cost_delta"] = round(float(row["cost_mean"]) - float(base_stats["cost_mean"]), 4)
        if row.get("duration_mean") is not None and base_stats.get("duration_mean") is not None:
            row["duration_delta"] = round(
                float(row["duration_mean"]) - float(base_stats["duration_mean"]), 1)

    finished_any = any(r.get("n") for r in rows)
    empty = not finished_any
    if empty:
        note = "全部变体缺失或失败，暂无可用消融结果（缺失 / 失败的行仍列出）"
    elif not has_base:
        note = "无基线，不计算 Δ"
    else:
        note = ("Δ = 变体均值 − 基线均值（按主指标方向取正负，正向表示更好）；"
                "不自动判显著，结论由人写。")
    return {
        "batch_id": int(batch_id),
        "experiment_id": int(batch.get("experiment_id") or 0),
        "kind": "ablation",
        "metric": name, "direction": direction,
        "base_name": base_name,
        "has_base": has_base,
        "empty": empty,
        "note": note,
        "seeds": cfg.get("seeds") or [],
        "rows": rows,
    }


def report_section(experiment_id, limit=10):
    """实验报告 / 对比页 / 论文素材包用的消融表（按批次倒序）。"""
    out = []
    rows = db.q("SELECT id FROM run_batches WHERE experiment_id=? AND kind='ablation' "
                "ORDER BY id DESC LIMIT ?", (int(experiment_id), int(limit)))
    for b in rows:
        try:
            t = table_for_batch(int(b["id"]))
        except Exception:
            t = None
        if t:
            out.append(t)
    return out


def markdown_lines(tables, fmt=None):
    """把消融表渲染成 Markdown；None / 空表不输出任何行。"""
    if not tables:
        return []
    out = ["**消融表**", ""]
    for t in tables:
        out.append("消融批次 #%s · 主指标 %s（%s）" % (
            t.get("batch_id"), t.get("metric") or "—",
            "越高越好" if t.get("direction") != "lower" else "越低越好"))
        out.append("")
        out.append("| 变体 | 主指标（n / 均值 ± 标准差） | 相对完整模型的 Δ | 95% CI | 成本 / 耗时 Δ | 状态 |")
        out.append("|---|---|---|---|---|---|")
        for r in t.get("rows") or []:
            n = int(r.get("n") or 0)
            if n:
                val = ("%s ± %s（n=%d）" % (fmt(r.get("mean")), fmt(r.get("std")), n)
                       if n > 1 else "%s（n=1）" % fmt(r.get("mean")))
            else:
                val = "—"
            if r.get("role") == "base":
                delta = "0（基线）"
            elif not t.get("has_base"):
                delta = "无基线"
            elif r.get("delta") is None:
                delta = "—"
            else:
                delta = "%+.4g" % float(r.get("delta")) if fmt is None else "%+g" % float(r.get("delta"))
                if r.get("within_noise") is not None:
                    delta += "（落在种子噪声内）" if r.get("within_noise") else "（超出种子噪声）"
            ci = r.get("ci95")
            if isinstance(ci, (list, tuple)) and len(ci) == 2:
                ci_txt = "[%s, %s]" % (fmt(ci[0]), fmt(ci[1]))
            else:
                ci_txt = "样本不足"
            parts = []
            if r.get("cost_delta") is not None:
                parts.append("成本 %+.2f" % float(r["cost_delta"]))
            if r.get("duration_delta") is not None:
                parts.append("耗时 %+.1fs" % float(r["duration_delta"]))
            if r.get("role") == "base":
                parts.append("基线")
            out.append("| %s | %s | %s | %s | %s | %s |" % (
                str(r.get("variant") or ""), val, delta, ci_txt,
                "；".join(parts) or "—", r.get("status_label") or r.get("status") or ""))
        out.append("")
        out.append("> %s" % (t.get("note") or ""))
        out.append("")
    return out
