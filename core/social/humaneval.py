"""E3 人工评估与盲评：多评者打分、一致性统计与结果汇总。

只做「项目内小规模评者」：不做众包 / 付费标注，不做 IRT。
统计口径：
- 连续分：均值 / 标准差 / 95% CI；两臂胜率；ICC(2,1) 绝对一致性；
- 分类题：Cohen's κ（取同题前两位评者的配对）；
- 分歧题：任一维度两位评者相差 ≥ 2 分。
"""
import json
import math
import statistics

from core import db

DEFAULT_RUBRIC = [
    {"key": "quality", "label": "整体质量", "min": 1, "max": 5, "type": "scale",
     "hint": "1=很差，5=很好"},
]

DISAGREE_GAP = 2.0


def _load(raw, default):
    try:
        val = json.loads(raw or "")
        return val if isinstance(val, type(default)) else default
    except Exception:
        return default


def clean_rubric(rubric):
    if not isinstance(rubric, list) or not rubric:
        return list(DEFAULT_RUBRIC)
    out = []
    for item in rubric[:10]:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        if not key:
            continue
        try:
            lo = float(item.get("min", 1))
            hi = float(item.get("max", 5))
        except (TypeError, ValueError):
            lo, hi = 1.0, 5.0
        if hi <= lo:
            hi = lo + 4
        out.append({
            "key": key[:40], "label": str(item.get("label") or key)[:80],
            "min": lo, "max": hi,
            "type": "category" if str(item.get("type") or "") in
                    ("category", "categorical", "choice") else "scale",
            "hint": str(item.get("hint") or "")[:200],
        })
    return out or list(DEFAULT_RUBRIC)


def _scores_map(assignment):
    return assignment.get("scores") or {}


def _overall(scores, rubric):
    vals = []
    for r in rubric:
        try:
            vals.append(float(scores.get(r["key"])))
        except (TypeError, ValueError):
            continue
    return statistics.fmean(vals) if vals else None


def _mean_ci(values):
    vals = [v for v in values if v is not None]
    if not vals:
        return {"n": 0, "mean": None, "std": None, "ci95": None}
    mean = statistics.fmean(vals)
    sd = statistics.stdev(vals) if len(vals) > 1 else 0.0
    ci = 1.96 * sd / math.sqrt(len(vals)) if len(vals) > 1 else 0.0
    return {"n": len(vals), "mean": round(mean, 6), "std": round(sd, 6),
            "ci95": round(ci, 6)}


def cohen_kappa(pairs):
    """pairs: [(rater1, rater2)] 离散标签；返回 kappa（不可算时 None）。"""
    pairs = [(a, b) for a, b in pairs if a is not None and b is not None]
    if len(pairs) < 2:
        return None
    labels = sorted({a for a, _ in pairs} | {b for _, b in pairs})
    n = len(pairs)
    po = sum(1 for a, b in pairs if a == b) / float(n)
    ca = {l: sum(1 for a, _ in pairs if a == l) / float(n) for l in labels}
    cb = {l: sum(1 for _, b in pairs if b == l) / float(n) for l in labels}
    pe = sum(ca[l] * cb[l] for l in labels)
    if pe >= 1.0:
        return 1.0
    return round((po - pe) / (1.0 - pe), 6)


def icc_2_1(matrix):
    """ICC(2,1) 绝对一致性，单评者；matrix 为 subjects × raters 的完整数据。"""
    rows = [r for r in matrix if len(r) == len(matrix[0])] if matrix else []
    n, k = len(rows), (len(rows[0]) if rows else 0)
    if n < 2 or k < 2:
        return None
    grand = statistics.fmean([x for r in rows for x in r])
    row_means = [statistics.fmean(r) for r in rows]
    col_means = [statistics.fmean([rows[i][j] for i in range(n)]) for j in range(k)]
    ssr = k * sum((m - grand) ** 2 for m in row_means)
    ssc = n * sum((m - grand) ** 2 for m in col_means)
    sse = sum((rows[i][j] - row_means[i] - col_means[j] + grand) ** 2
              for i in range(n) for j in range(k))
    msr = ssr / (n - 1)
    msc = ssc / (k - 1)
    mse = sse / ((n - 1) * (k - 1)) if (n - 1) * (k - 1) else 0.0
    denom = msr + (k - 1) * mse + k * (msc - mse) / n
    if not denom:
        return None
    return round((msr - mse) / denom, 6)


def build_items_from_runs(run_ids, ab=False):
    """从 run 的总结里抽一段待评文本；A/B 时按顺序两两成对。"""
    items = []
    runs = []
    for rid in run_ids or []:
        try:
            run = db.get_run(int(rid))
        except Exception:
            run = None
        if run:
            runs.append(run)
    if ab:
        for i in range(0, len(runs) - 1, 2):
            pair = runs[i:i + 2]
            pos = i // 2
            for arm, run in zip(("A", "B"), pair):
                items.append({"run_id": run["id"], "arm": arm, "position": pos,
                              "payload": run_payload(run)})
        return items
    for i, run in enumerate(runs):
        items.append({"run_id": run["id"], "arm": "", "position": i,
                      "payload": run_payload(run)})
    return items


def run_payload(run):
    """给评分页看的文本：优先总结里的论文段落 / 关键发现，其次日志尾。"""
    summary = _load(run.get("summary_json"), {})
    for key in ("paper_paragraph", "one_liner", "verdict"):
        val = summary.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()[:3500]
    findings = summary.get("key_findings")
    if isinstance(findings, list) and findings:
        return "\n".join("- " + str(x) for x in findings)[:3500]
    tail = str(run.get("log_tail") or "").strip()
    return tail[-3000:]


def task_payload(tid, uid=None):
    """评分页数据：盲化时不带 run / 实验名与臂信息。"""
    data = db.eval_task_data(tid, uid=uid)
    if not data:
        return None
    task = data["task"]
    blind = bool(task.get("blind"))
    rubric = clean_rubric(task.get("rubric") or _load(task.get("rubric_json"), []))
    assignments = data["assignments"]
    by_item = {}
    for a in assignments:
        by_item.setdefault(a["item_id"], []).append(a)
    items = []
    for item in data["items"]:
        row = {
            "id": item["id"], "payload": item.get("payload") or "",
            "position": item.get("position") or 0,
        }
        if not blind:
            row["run_id"] = item.get("run_id") or 0
            row["arm"] = item.get("arm") or ""
        items.append(row)
    # 盲评顺序：由任务 id 与题目 id 决定，刷新稳定但不按 A/B 排
    if blind:
        items.sort(key=lambda x: ((x["position"] * 37 + x["id"] * 2654435761) % 997,
                                  x["id"]))
    else:
        items.sort(key=lambda x: (x["position"], x["id"]))
    stats = compute(tid, data=data, rubric=rubric)
    done = len([a for a in data["assignments"] if a.get("status") == "done"])
    expected = len(data["assignments"])
    revealed = (not blind) or task.get("status") == "closed" or \
        (expected > 0 and done >= expected)
    return {"task": {k: task.get(k) for k in
                     ("id", "title", "blind", "status", "experiment_id", "user_id")},
            "rubric": rubric, "items": items,
            "stats": stats if revealed else None,
            "revealed": revealed}


def _completed(data):
    return [a for a in data["assignments"] if a.get("status") == "done"]


def compute(tid, data=None, rubric=None):
    """一致性 / 胜率 / 分歧题；data 可传入避免重复查询。"""
    data = data or db.eval_task_data(tid)
    if not data:
        return None
    task = data["task"]
    rubric = rubric or clean_rubric(task.get("rubric") or
                                    _load(task.get("rubric_json"), []))
    assignments = _completed(data)
    items = {int(i["id"]): i for i in data["items"]}
    raters = sorted({int(a["rater_id"]) for a in assignments})
    per_item = {}
    for a in assignments:
        per_item.setdefault(int(a["item_id"]), {})[int(a["rater_id"])] = a

    # 1) 整体 / 各维度均值
    dimensions = []
    for r in rubric:
        values = []
        for a in assignments:
            try:
                values.append(float(_scores_map(a).get(r["key"])))
            except (TypeError, ValueError):
                continue
        dimensions.append(dict(r, **_mean_ci(values)))

    # 2) 评者间 ICC(2,1)：只取被所有评者都评过的题
    icc = None
    if len(raters) >= 2:
        complete_items = [iid for iid, m in per_item.items()
                          if len(m) == len(raters)]
        matrix = []
        for iid in complete_items:
            row = []
            for rid in raters:
                a = per_item[iid].get(rid)
                row.append(_overall(_scores_map(a), rubric) if a else None)
            if all(v is not None for v in row):
                matrix.append(row)
        icc = icc_2_1(matrix)

    # 3) 分类维度 Cohen's κ（每道题取前两位评者）
    kappas = {}
    for r in rubric:
        if r.get("type") != "category":
            continue
        pairs = []
        for iid, m in per_item.items():
            vals = []
            for rid in sorted(m):
                try:
                    vals.append(float(_scores_map(m[rid]).get(r["key"])))
                except (TypeError, ValueError):
                    continue
            if len(vals) >= 2:
                pairs.append((vals[0], vals[1]))
        k = cohen_kappa(pairs)
        if k is not None:
            kappas[r["key"]] = k

    # 4) A/B 两臂胜率：按 position 配对，逐对比较两臂均值
    pair_map = {}
    for item in data["items"]:
        arm = item.get("arm") or ""
        if arm in ("A", "B"):
            pair_map.setdefault(item.get("position") or 0, {})[arm] = item
    pair_wins = {"pairs": 0, "a_wins": 0, "b_wins": 0, "ties": 0}
    for pair in pair_map.values():
        if "A" not in pair or "B" not in pair:
            continue
        vals = {}
        for arm in ("A", "B"):
            vv = []
            for a in assignments:
                if int(a["item_id"]) == int(pair[arm]["id"]):
                    val = _overall(_scores_map(a), rubric)
                    if val is not None:
                        vv.append(val)
            vals[arm] = statistics.fmean(vv) if vv else None
        if vals["A"] is None or vals["B"] is None:
            continue
        pair_wins["pairs"] += 1
        if vals["A"] > vals["B"]:
            pair_wins["a_wins"] += 1
        elif vals["B"] > vals["A"]:
            pair_wins["b_wins"] += 1
        else:
            pair_wins["ties"] += 1

    arm_stats = {}
    for item in data["items"]:
        arm = item.get("arm") or ""
        if not arm:
            continue
        vals = []
        for a in assignments:
            if int(a["item_id"]) == int(item["id"]):
                v = _overall(_scores_map(a), rubric)
                if v is not None:
                    vals.append(v)
        arm_stats.setdefault(arm, {"scores": []})["scores"].extend(vals)
    arms = {}
    for arm, d in arm_stats.items():
        arms[arm] = _mean_ci(d["scores"])
    win_rate = None
    if "A" in arms and "B" in arms:
        a_mean = arms["A"]["mean"] or 0
        b_mean = arms["B"]["mean"] or 0
        winner = "A" if a_mean > b_mean else ("B" if b_mean > a_mean else "tie")
        win_rate = dict(pair_wins, winner=winner,
                        A=arms["A"]["mean"], B=arms["B"]["mean"],
                        rate_a=(round(pair_wins["a_wins"] / float(pair_wins["pairs"]), 4)
                                if pair_wins["pairs"] else None))

    # 5) 分歧题：任两评者同一维度差 ≥ 2
    disagreements = []
    for iid, m in per_item.items():
        if len(m) < 2:
            continue
        worst = 0.0
        where = ""
        for r in rubric:
            vals = []
            for a in m.values():
                try:
                    vals.append(float(_scores_map(a).get(r["key"])))
                except (TypeError, ValueError):
                    continue
            if len(vals) >= 2:
                gap = max(vals) - min(vals)
                if gap > worst:
                    worst = gap
                    where = r["label"]
        if worst >= DISAGREE_GAP:
            item = items.get(iid) or {}
            disagreements.append({
                "item_id": iid, "position": item.get("position") or 0,
                "arm": item.get("arm") or "", "gap": round(worst, 2),
                "dimension": where,
                "scores": {str(rid): _overall(_scores_map(a), rubric)
                           for rid, a in m.items()},
            })
    disagreements.sort(key=lambda x: -x["gap"])
    return {
        "task_id": int(task["id"]),
        "status": task.get("status"),
        "rater_count": len(raters),
        "item_count": len(data["items"]),
        "completed": len(assignments),
        "expected": len(data["assignments"]),
        "dimensions": dimensions,
        "icc": icc,
        "kappas": kappas,
        "arms": arms,
        "win_rate": win_rate,
        "disagreements": disagreements[:30],
    }


def summary_for_experiment(eid, uid=None):
    """报告用：每个任务的进度与关键一致性数字。"""
    out = []
    for task in db.list_eval_tasks(eid, uid=uid):
        try:
            stats = compute(task["id"], data=db.eval_task_data(task["id"], uid=uid))
        except Exception:
            stats = None
        if not stats:
            continue
        out.append({
            "id": task["id"], "title": task.get("title"),
            "status": task.get("status"), "blind": task.get("blind"),
            "item_count": stats.get("item_count"),
            "expected": stats.get("expected"), "completed": stats.get("completed"),
            "rater_count": stats.get("rater_count"),
            "icc": stats.get("icc"), "kappas": stats.get("kappas"),
            "win_rate": stats.get("win_rate"),
            "arms": stats.get("arms"),
            "disagreements": stats.get("disagreements")[:5],
            "ratings": [{
                "rater_id": a.get("rater_id"), "rater": a.get("rater_name"),
                "item_id": a.get("item_id"), "run_id": a.get("run_id"),
                "arm": a.get("arm") or "", "status": a.get("status"),
                "scores": a.get("scores") or {}, "comment": a.get("comment") or "",
                "submitted_at": a.get("submitted_at"),
            } for a in db.list_eval_assignments(task["id"], uid=uid)][:200],
        })
    return out
