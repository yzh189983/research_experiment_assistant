"""F4 指标护栏 + F9 按诊断自动处置。

纯规则实现，不依赖 LLM，也不依赖 app 上下文：
- `check_rules()` 判断一条曲线是否触发护栏（用于 monitor 的看护线程）
- `plan_heal()` 把失败诊断映射成处置动作（重排 / 重试 / AI 修代码 / 只通知）

护栏规则存在 `experiments.guard_json`：

    {"rules": [
      {"type": "no_improve", "metric": "acc", "steps": 20, "tol": 0.001, "direction": "max"},
      {"type": "threshold",  "metric": "loss", "cmp": ">=", "value": 10, "steps": 1},
      {"type": "nan",        "metric": "acc", "steps": 5}
    ]}
"""
from __future__ import annotations


def _num(x):
    """转 float，非数字 / NaN 一律返回 None（护栏要能识别 NaN 序列）。"""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if v != v else v


def _cmp(value, op, target):
    if value is None:
        return False
    if op == ">":
        return value > target
    if op == ">=":
        return value >= target
    if op == "<":
        return value < target
    if op == "<=":
        return value <= target
    if op == "==":
        return value == target
    if op == "!=":
        return value != target
    return False


def check_rules(rules, points):
    """检查护栏规则。

    points: [(step, value), ...]，按 step 升序，可以含 None（NaN）。
    返回 {"triggered": bool, "rule": {...}, "reason": "人话说明"}。
    """
    pts = [(int(s or 0), _num(v)) for s, v in (points or [])]
    if not pts:
        return {"triggered": False}

    for rule in rules or []:
        if not isinstance(rule, dict):
            continue
        kind = rule.get("type")
        metric = rule.get("metric") or ""

        if kind == "threshold":
            target = _num(rule.get("value"))
            if target is None:
                continue
            window = max(1, int(rule.get("steps") or 1))
            tail = pts[-window:]
            if len(tail) < window:
                continue
            op = rule.get("cmp") or ">="
            if all(_cmp(v, op, target) for _, v in tail):
                return {"triggered": True, "rule": rule,
                        "reason": f"{metric} {op} {target:g}（连续 {window} 个点）"}

        elif kind == "no_improve":
            steps = max(2, int(rule.get("steps") or 10))
            tol = abs(float(rule.get("tol") or 0))
            direction = rule.get("direction") or "max"
            vals = [(s, v) for s, v in pts if v is not None]
            if len(vals) < 2:
                continue
            if direction == "min":
                best_i = min(range(len(vals)), key=lambda i: vals[i][1])
            else:
                best_i = max(range(len(vals)), key=lambda i: vals[i][1])
            best_step, best_val = vals[best_i]
            span = vals[-1][0] - best_step
            if span >= steps and abs(vals[-1][1] - best_val) <= tol:
                return {"triggered": True, "rule": rule,
                        "reason": f"{metric} 已连续 {span} 步没有优于 {best_val:g}（最佳出现在 step {best_step}）"}

        elif kind == "nan":
            window = max(1, int(rule.get("steps") or 5))
            tail = pts[-window:]
            if len(tail) >= window and all(v is None for _, v in tail):
                return {"triggered": True, "rule": rule,
                        "reason": f"{metric} 连续 {window} 个点为 NaN"}

    return {"triggered": False}


# 诊断签名 → 处置动作（F9）
_HEAL_MAP = {
    "CUDA OOM": ("reallocate", "显存不足，换更大显存的卡重排"),
    "OOM killed (137)": ("reallocate", "进程被 OOM 杀掉，换内存/显存更大的机器重排"),
    "Connection refused": ("retry", "连接被拒，原地重试一次"),
    "timeout": ("retry", "超时，原地重试一次"),
    "Permission denied": ("retry", "权限/登录异常，原地重试一次"),
    "ModuleNotFoundError": ("repair", "缺少依赖，AI 补 requirements 后重跑"),
    "ImportError": ("repair", "导入失败，AI 修代码后重跑"),
    "SyntaxError": ("repair", "语法错误，AI 修代码后重跑"),
    "KeyError": ("repair", "数据字段不匹配，AI 修代码后重跑"),
    "AssertionError": ("repair", "断言失败，AI 检查输入与条件后重跑"),
    "No such file": ("repair", "数据/模型路径不可用，AI 改成可兜底的加载方式后重跑"),
    "CUDA unavailable": ("repair", "没有可用 GPU，AI 加 CPU 降级后重跑"),
}


def plan_heal(diagnosis):
    """把诊断结果映射成处置动作。

    返回 {"action": "reallocate|retry|repair|notify", "note": "..."}。
    """
    dg = diagnosis or {}
    sig = str(dg.get("signature") or "").strip()
    action, note = _HEAL_MAP.get(sig, ("notify", "未识别的失败原因，仅通知人工处理"))
    return {"action": action, "note": note, "signature": sig,
            "cause": dg.get("cause") or ""}
