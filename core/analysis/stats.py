"""多 run 统计汇总与显著性检验（纯标准库实现）。

- 对同一实验的多个 finished run 计算 mean ± std、95% 置信区间
- 两组成对/独立样本比较：Welch t 检验（用正态近似给 p 值，避免引入 scipy）与
  Mann-Whitney U（小样本正态近似）
- 单一指标的多 run 汇总与"是否达到判据"的统计版判定
"""
import math
import statistics

from core import db


def _mean(xs):
    return sum(xs) / len(xs) if xs else 0.0


def _std(xs):
    return statistics.stdev(xs) if len(xs) > 1 else 0.0


def _normal_sf(z):
    """标准正态生存函数 P(Z > z)，用 erf 近似。"""
    return 0.5 * math.erfc(z / math.sqrt(2.0))


def _t_p_two_sided(t, df):
    """t 分布双尾 p 值（正态近似，df 大时准确；小样本保守提示）。"""
    if df <= 0 or not math.isfinite(t):
        return 1.0
    # 用 Cornish-Fisher 修正的正态近似
    z = abs(t)
    try:
        correction = 1 - 1 / (4 * df)
        z = z * correction
    except Exception:
        pass
    return min(1.0, 2 * _normal_sf(z))


def _welch_t(a, b):
    """Welch t 检验：返回 (t, df, p)。"""
    if len(a) < 2 or len(b) < 2:
        return 0.0, 0.0, 1.0
    ma, mb = _mean(a), _mean(b)
    va, vb = _std(a) ** 2, _std(b) ** 2
    na, nb = len(a), len(b)
    se2 = va / na + vb / nb
    if se2 <= 0:
        return 0.0, 0.0, 1.0
    t = (ma - mb) / math.sqrt(se2)
    df = se2 ** 2 / ((va / na) ** 2 / (na - 1) + (vb / nb) ** 2 / (nb - 1))
    return t, df, _t_p_two_sided(t, df)


def _mann_whitney_u(a, b):
    """Mann-Whitney U（正态近似，含并列校正）：返回 (U, z, p)。"""
    na, nb = len(a), len(b)
    if not na or not nb:
        return 0.0, 0.0, 1.0
    combined = [(v, 0) for v in a] + [(v, 1) for v in b]
    combined.sort(key=lambda x: x[0])
    ranks = [0.0] * len(combined)
    i = 0
    tie_term = 0.0
    while i < len(combined):
        j = i
        while j + 1 < len(combined) and combined[j + 1][0] == combined[i][0]:
            j += 1
        avg_rank = (i + j) / 2.0 + 1
        for k in range(i, j + 1):
            ranks[k] = avg_rank
        t_len = j - i + 1
        tie_term += t_len ** 3 - t_len
        i = j + 1
    r1 = sum(r for r, (_, g) in zip(ranks, combined) if g == 0)
    u1 = r1 - na * (na + 1) / 2.0
    mu = na * nb / 2.0
    n = na + nb
    sigma2 = (na * nb / 12.0) * ((n + 1) - tie_term / (n * (n - 1))) if n > 1 else 0.0
    if sigma2 <= 0:
        return u1, 0.0, 1.0
    z = (u1 - mu) / math.sqrt(sigma2)
    p = min(1.0, 2 * _normal_sf(abs(z)))
    return u1, z, p


def metric_values(metric_name, runs, aggregate="last"):
    """从多个 run 的 metrics_json 中取某指标的代表值。

    兼容两种落库格式：
    - 时序点：``{"name": "x", "value": 0.9}``（历史格式 / 测试构造）
    - 汇总态：``{"name": "x", "last": 0.9, "best": 0.88}``（run 结束后由 db 写回，
      线上数据的实际格式）——缺 ``value`` 时回落到 ``last``，不让统计链路在真实数据上取空。
    """
    import json
    vals = []
    for r in runs:
        try:
            data = json.loads(r.get("metrics_json") or "[]")
        except Exception:
            continue
        if not isinstance(data, list):
            continue
        series = [m for m in data if isinstance(m, dict) and m.get("name") == metric_name]
        if not series:
            continue
        if aggregate == "best":
            bests = [m.get("best") for m in series if m.get("best") is not None]
            if bests:
                vals.append(max(bests) if _higher_better(metric_name) else min(bests))
                continue
        nums = []
        for m in series:
            v = m.get("value")
            if v is None:
                v = m.get("last")
            if v is not None:
                nums.append(float(v))
        if not nums:
            continue
        if aggregate == "best":
            vals.append(max(nums) if _higher_better(metric_name) else min(nums))
        else:
            vals.append(nums[-1])
    return vals


def _higher_better(name):
    n = str(name).lower()
    return any(k in n for k in ("acc", "f1", "auc", "bleu", "rouge", "em", "score", "reward"))


def summarize_runs(metric_name, runs, aggregate="last"):
    """单组多 run 的 mean±std、95% CI、n。"""
    vals = metric_values(metric_name, runs, aggregate=aggregate)
    if not vals:
        return {"metric": metric_name, "n": 0}
    mean, std, n = _mean(vals), _std(vals), len(vals)
    ci = 1.96 * std / math.sqrt(n) if n > 1 else 0.0
    return {
        "metric": metric_name, "n": n, "mean": round(mean, 6),
        "std": round(std, 6), "ci95": round(ci, 6),
        "min": round(min(vals), 6), "max": round(max(vals), 6),
        "values": [round(v, 6) for v in vals],
        "higher_better": _higher_better(metric_name),
    }


def cohen_d(a, b):
    """F5：Cohen's d（b 相对 a），合并标准差为 0 时返回 0。"""
    if len(a) < 2 or len(b) < 2:
        return 0.0
    ma, mb = _mean(a), _mean(b)
    sa, sb = _std(a), _std(b)
    pooled = math.sqrt(((len(a) - 1) * sa * sa + (len(b) - 1) * sb * sb)
                       / float(len(a) + len(b) - 2))
    if pooled <= 1e-12:
        return 0.0
    return (mb - ma) / pooled


def compare_groups(metric_name, runs_a, runs_b, aggregate="last"):
    """两组比较：Welch t + Mann-Whitney U，返回字典。"""
    a = metric_values(metric_name, runs_a, aggregate=aggregate)
    b = metric_values(metric_name, runs_b, aggregate=aggregate)
    if len(a) < 2 or len(b) < 2:
        return {"ok": False, "reason": "样本量不足（每组至少需要 2 次运行）",
                "n_a": len(a), "n_b": len(b)}
    t, df, p_t = _welch_t(a, b)
    u, z, p_u = _mann_whitney_u(a, b)
    return {
        "ok": True, "metric": metric_name,
        "n_a": len(a), "n_b": len(b),
        "mean_a": round(_mean(a), 6), "std_a": round(_std(a), 6),
        "mean_b": round(_mean(b), 6), "std_b": round(_std(b), 6),
        "welch_t": round(t, 4), "welch_df": round(df, 2), "p_t": round(p_t, 6),
        "mannwhitney_u": round(u, 4), "p_u": round(p_u, 6),
        "cohen_d": round(cohen_d(a, b), 4),
        "significant": min(p_t, p_u) < 0.05,
        "note": "p 值为近似计算（t 用正态修正、U 用正态近似），小样本请谨慎解读；建议每组 ≥5 run。",
    }


def adjust_pvalues(pvalues, method="holm"):
    """F5 多重比较校正：none / bonferroni / holm。返回与输入同序的 p 值列表。"""
    ps = [min(1.0, max(0.0, float(p if p is not None else 1.0))) for p in pvalues]
    n = len(ps)
    if method in (None, "", "none") or n == 0:
        return ps
    if method == "bonferroni":
        return [min(1.0, p * n) for p in ps]
    # Holm：按 p 升序放大 (n-rank)，并保证结果单调不减
    order = sorted(range(n), key=lambda i: ps[i])
    out = [0.0] * n
    prev = 0.0
    for rank, idx in enumerate(order):
        val = min(1.0, ps[idx] * (n - rank))
        prev = max(prev, val)
        out[idx] = prev
    return out


def compare_many(metric_name, groups, aggregate="last", method="holm"):
    """F5 多组比较：第一个 label 为基线，其余各组与之比较并做多重校正。

    groups = {"A": [run...], "B": [run...], "C": [run...]}
    """
    labels = list(groups or {})
    if len(labels) < 2:
        return {"ok": False, "reason": "至少需要两组运行结果"}
    base = labels[0]
    comparisons = []
    for label in labels[1:]:
        r = compare_groups(metric_name, groups[base], groups[label], aggregate=aggregate)
        comparisons.append({"base": base, "group": label, **r})
    ok_rows = [r for r in comparisons if r.get("ok")]
    if method not in (None, "", "none") and ok_rows:
        adj = adjust_pvalues([r.get("p_u") for r in ok_rows], method)
        for row, p in zip(ok_rows, adj):
            row["p_adjusted"] = round(p, 6)
            row["adjust"] = method
            row["significant_adjusted"] = p < 0.05
    return {"ok": True, "metric": metric_name, "base": base,
            "method": method or "none", "n_comparisons": len(ok_rows),
            "comparisons": comparisons}


def _norm_ppf(p):
    """标准正态分位数（Acklam 近似，绝对误差 < 1.15e-9）。

    F17 想在不引 scipy 的前提下算功效，必须有个像样的分位数函数；
    这里只用系数表 + 一次牛顿修正，比查表方便也够准。
    """
    if not (0.0 < p < 1.0):
        raise ValueError("p 必须在 (0, 1) 之间")
    a = (-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02,
         1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00)
    b = (-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02,
         6.680131188771972e+01, -1.328068155288572e+01)
    c = (-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00,
         -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00)
    d = (7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00,
         3.754408661907416e+00)
    plow, phigh = 0.02425, 1 - 0.02425
    if p < plow:
        q = math.sqrt(-2 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
               ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)
    if p > phigh:
        q = math.sqrt(-2 * math.log(1 - p))
        return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
                ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)
    q = p - 0.5
    r = q * q
    return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / \
           (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1)


def min_runs_for_power(effect, sd, alpha=0.05, power=0.8):
    """F17：两独立样本均值差检验（双侧），达到目标功效所需的**每组** run 数。

    用 Cohen 的正态近似 n = 2·((z_{1-α/2}+z_power)/d)²，d = effect/sd。
    只做规划用，够保守：真实小样本 t 检验通常需要比这再多 1–2 个。
    """
    effect, sd = abs(float(effect)), abs(float(sd))
    if effect <= 0 or sd <= 0:
        return None
    d = effect / sd
    z = _norm_ppf(1 - alpha / 2.0) + _norm_ppf(power)
    return max(2, int(math.ceil(2.0 * (z / d) ** 2)))


def detectable_effect(n, sd, alpha=0.05, power=0.8):
    """F17：每组 n 个 run 时，80% 功效能检出的最小均值差（同 sd 前提）。"""
    n, sd = int(n), abs(float(sd))
    if n < 2 or sd <= 0:
        return None
    z = _norm_ppf(1 - alpha / 2.0) + _norm_ppf(power)
    d = z * math.sqrt(2.0 / n)
    return d * sd


def power_report(n, sd, effect=None, alpha=0.05, power=0.8):
    """F17：把「要几个 run」「能检出多大差异」一次算好给前端。"""
    out = {"n": int(n), "sd": float(sd), "alpha": alpha, "target_power": power}
    out["min_detectable"] = detectable_effect(n, sd, alpha, power)
    if effect is not None:
        need = min_runs_for_power(effect, sd, alpha, power)
        out["effect"] = float(effect)
        out["min_runs"] = need
        out["total_runs"] = need * 2 if need else None
    return out


def experiment_stats(eid, aggregate="last", runs=None):
    """某实验所有完成 run 的各指标汇总。

    `runs` 可显式传入（报告导出时只统计可比子集），不传则取该实验全部已完成 run。
    """
    if runs is None:
        runs = [r for r in db.list_runs(eid) if r.get("status") == "finished"]
    else:
        runs = [r for r in runs if r.get("status") == "finished"]
    names = set()
    for r in runs:
        try:
            import json
            data = json.loads(r.get("metrics_json") or "[]")
            if isinstance(data, list):
                names.update(m.get("name") for m in data if isinstance(m, dict) and m.get("name"))
        except Exception:
            continue
    return {
        "n_runs": len(runs),
        "metrics": {name: summarize_runs(name, runs, aggregate=aggregate) for name in sorted(names)},
        "warning": "样本量不足（n<5），统计结论请谨慎" if len(runs) < 5 else "",
    }
