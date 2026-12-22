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


# ==================== 第二十二版 J6：运行上限（自动止损） ====================

LIMIT_KINDS = ("runtime", "cost", "deadline")
LIMIT_LABELS = {"runtime": "超时", "cost": "超支", "deadline": "到达最晚跑完时间"}
LIMIT_MESSAGES = {
    "runtime": "达到运行上限：超时，已自动停止",
    "cost": "达到运行上限：超支，已自动停止",
    "deadline": "达到运行上限：到达最晚跑完时间，已自动停止",
}
LIMIT_EVENT_PREFIX = {
    "runtime": "达到运行上限：超时",
    "cost": "达到运行上限：超支",
    "deadline": "达到运行上限：到达最晚跑完时间",
}


def normalize_limits(limits):
    """limits 段默认空 / 0 / False = 不启用；非法值忽略，保持现有护栏不变。"""
    raw = limits if isinstance(limits, dict) else {}
    out = {"max_runtime_sec": 0, "max_cost": 0.0, "max_deadline": False}
    try:
        v = float(raw.get("max_runtime_sec") or 0)
        out["max_runtime_sec"] = int(v) if v > 0 else 0
    except (TypeError, ValueError):
        pass
    try:
        v = float(raw.get("max_cost") or 0)
        out["max_cost"] = v if v > 0 else 0.0
    except (TypeError, ValueError):
        pass
    out["max_deadline"] = bool(raw.get("max_deadline"))
    return out


def limits_enabled(limits):
    lim = normalize_limits(limits)
    return bool(lim["max_runtime_sec"] or lim["max_cost"] or lim["max_deadline"])


def limits_warnings(limits, price=None):
    """保存前 / 界面提示：max_cost 在主机单价为 0 时不生效并明确提示。"""
    lim = normalize_limits(limits)
    out = []
    if lim["max_cost"] > 0 and price is not None and float(price or 0) <= 0:
        out.append("主机单卡单价为 0，max_cost 不会生效（先给主机设置 GPU 单价，或改用运行时长上限）")
    return out


def check_limits(limits, run, now_ts=None, cost=None, price=None, fired=None):
    """评估运行上限（复用监控每 5 tick 的同一处检查）。

    run: runs 行 dict；now_ts 默认当前时间；cost 为按现有成本口径算出的
    已发生估算成本（None 时由调用方按需传入）；price 为主机单卡单价
    （0 / None 时 max_cost 不生效并返回 skip 原因）；fired 为已触发过的类集合
    （避免同一 run 每类重复杀）。返回 {"triggered": bool, ...}。
    """
    import time
    lim = normalize_limits(limits)
    fired = set(fired or [])
    now_ts = float(now_ts if now_ts is not None else time.time())
    out = {"triggered": False, "limits": lim, "skips": []}
    if not (lim["max_runtime_sec"] or lim["max_cost"] or lim["max_deadline"]):
        return out
    run = run or {}
    if str(run.get("source") or "native") == "imported":
        out["skips"].append("外部导入 run 不自动停止")
        return out
    rst = str(run.get("status") or "")
    if rst in ("finished", "failed", "stopped", "lost", "cancelled", "canceled"):
        return out

    # 1) 运行时长（从 run 启动起算；重启恢复后仍按 started_at 判断）
    if lim["max_runtime_sec"] > 0 and "runtime" not in fired:
        try:
            started = float(run.get("started_at") or 0)
        except (TypeError, ValueError):
            started = 0
        if started > 0:
            elapsed = max(0.0, now_ts - started)
            if elapsed >= lim["max_runtime_sec"]:
                return {"triggered": True, "kind": "runtime",
                        "reason": "已运行 %d 秒，达到上限 %d 秒" % (
                            int(elapsed), lim["max_runtime_sec"]),
                        "message": LIMIT_MESSAGES["runtime"],
                        "elapsed_sec": int(elapsed), "limits": lim, "skips": out["skips"]}

    # 2) 成本（按现有成本口径估算；主机单价为 0 时不启用并提示）
    if lim["max_cost"] > 0 and "cost" not in fired:
        try:
            p = float(price) if price is not None else 0.0
        except (TypeError, ValueError):
            p = 0.0
        if p <= 0:
            out["skips"].append("主机单卡单价为 0，max_cost 不生效")
        elif cost is not None:
            try:
                spent = float(cost)
            except (TypeError, ValueError):
                spent = 0.0
            if spent >= lim["max_cost"]:
                return {"triggered": True, "kind": "cost",
                        "reason": "已发生成本约 ¥%.2f（估算），达到上限 ¥%.2f" % (
                            spent, lim["max_cost"]),
                        "message": LIMIT_MESSAGES["cost"],
                        "cost": round(spent, 4), "limits": lim, "skips": out["skips"]}

    # 3) 最晚跑完时间（opt-in：只有显式 max_deadline=true 才停，否则沿用只提醒）
    if lim["max_deadline"] and "deadline" not in fired:
        try:
            deadline = float(run.get("deadline_at") or 0)
        except (TypeError, ValueError):
            deadline = 0
        if deadline > 0 and now_ts >= deadline:
            return {"triggered": True, "kind": "deadline",
                    "reason": "已到最晚跑完时间（%s）" % time.strftime(
                        "%Y-%m-%d %H:%M", time.localtime(deadline)),
                    "message": LIMIT_MESSAGES["deadline"],
                    "deadline_at": deadline, "limits": lim, "skips": out["skips"]}

    return out
