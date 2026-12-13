"""G1 自适应参数搜索：从笛卡尔积到「跑最少、找最优」。

只做**本应用自己创建的 run** 的参数搜索，不解析外部训练脚本：

- 参数空间既支持离散列表 ``{"batch_size": [32, 64]}``，也支持连续区间
  ``{"lr": {"type": "float", "low": 1e-4, "high": 1e-2, "log": true}}``；
- MVP 采样 = 固定种子随机采样 + 最优 trial 邻域，不承诺全局最优；
  环境里装了 ``optuna`` 时可选交给 TPE，没装静默退回内置采样；
- 剪枝复用 ``guard.check_rules``（no_improve / threshold），由调用方负责停进程。

本模块不碰数据库、不起线程，方便单测；落库与执行在 ``web/runs.py``。
"""
from __future__ import annotations

import hashlib
import json
import math
import random
import re

MAX_PARAMS = 8
MAX_DISCRETE_VALUES = 200
MAX_TRIALS = 24
DEFAULT_MAX_TRIALS = 12
MAX_PRUNE_STREAK = 3           # 连续这么多个 trial 被剪枝就停整批
GRID_POINTS = 40              # 连续参数的邻域步数 / 采样离散化粒度
_EXPLORE_RATIO = 0.6          # 随机探索占比，其余走最优邻域
_RANDOM_ATTEMPTS = 300

_NAME_RE = re.compile(r"^[A-Za-z_][\w.\-]{0,30}$")


# ---------------- 参数空间 ----------------
def _num(value, field):
    if isinstance(value, bool) or value is None:
        raise ValueError("%s 必须是数字" % field)
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ValueError("%s 必须是数字" % field)


def _normalize_spec(name, spec):
    """把单个参数声明归一化；已经是归一化结构时也接受（幂等）。"""
    if isinstance(spec, (list, tuple)):
        spec = {"values": list(spec)}
    if not isinstance(spec, dict):
        raise ValueError("参数 %s 只支持取值列表或连续区间" % name)
    declared = str(spec.get("kind") or "").strip().lower()
    if "values" in spec or declared == "discrete":
        values = spec.get("values")
        if not isinstance(values, (list, tuple)) or not values:
            raise ValueError("参数 %s 的取值列表为空" % name)
        values = [v for v in values if str(v).strip() != ""]
        if not values:
            raise ValueError("参数 %s 的取值列表为空" % name)
        if len(values) > MAX_DISCRETE_VALUES:
            raise ValueError("参数 %s 最多 %d 个取值" % (name, MAX_DISCRETE_VALUES))
        return {"kind": "discrete", "values": list(values)}
    kind = declared if declared in ("float", "int") else \
        str(spec.get("type") or "float").strip().lower()
    if kind not in ("float", "int"):
        raise ValueError("参数 %s 的类型只支持 float / int" % name)
    low = _num(spec.get("low"), "参数 %s 的 low" % name)
    high = _num(spec.get("high"), "参数 %s 的 high" % name)
    if not (math.isfinite(low) and math.isfinite(high)) or high <= low:
        raise ValueError("参数 %s 需要 high > low" % name)
    log = bool(spec.get("log"))
    if log and low <= 0:
        raise ValueError("参数 %s 用 log 采样时 low 必须 > 0" % name)
    if kind == "int" and log:
        raise ValueError("参数 %s 是整数，不支持 log 采样" % name)
    item = {"kind": kind, "low": low, "high": high, "log": log}
    if kind == "int":
        item["low"], item["high"] = int(math.ceil(low)), int(math.floor(high))
        if item["high"] < item["low"]:
            raise ValueError("参数 %s 的整数区间为空" % name)
    return item


def normalize_space(space):
    """校验并归一化参数空间；非法输入抛 ``ValueError``（路由层转 400）。

    返回 ``{name: {"kind": "discrete"|"float"|"int", ...}}``。
    """
    if not isinstance(space, dict) or not space:
        raise ValueError("参数空间不能为空，示例：{\"lr\": [0.001, 0.0001]}")
    if len(space) > MAX_PARAMS:
        raise ValueError("参数最多 %d 个" % MAX_PARAMS)
    out = {}
    for raw_name, spec in space.items():
        name = str(raw_name or "").strip()
        if not _NAME_RE.fullmatch(name):
            raise ValueError("参数名 %r 不合法（要能当环境变量）" % raw_name)
        out[name] = _normalize_spec(name, spec)
    return out


def normalize_objective(objective, metric="", direction="higher"):
    """目标指标与方向；direction 接受 higher/lower/max/min。"""
    obj = objective if isinstance(objective, dict) else {}
    metric = str(obj.get("metric") or metric or "").strip()
    raw = str(obj.get("direction") or direction or "higher").strip().lower()
    direction = "lower" if raw in ("lower", "min", "minimize", "asc", "ascending") \
        else "higher"
    return {"metric": metric, "direction": direction}


# ---------------- 剪枝规则 ----------------
def normalize_pruner(pruner, objective=None):
    """把 ``pruner_json`` 归一化成 guard 规则列表；空 / 非法返回 ``[]``。

    两种写法都认：

    - 简写 ``{"metric": "val/acc", "steps": 20, "tol": 0.001}`` → no_improve；
    - 直接写 guard 规则 ``{"type": "threshold", "metric": "loss", "cmp": ">=",
      "value": 10, "steps": 1}``。
    """
    objective = objective or {}
    direction = str(objective.get("direction") or "higher")
    metric = str(objective.get("metric") or "")
    if not isinstance(pruner, dict) or not pruner:
        return []
    kind = str(pruner.get("type") or "").strip()
    if kind:
        if kind not in ("no_improve", "threshold", "nan"):
            return []
        rule = dict(pruner)
        if not rule.get("metric"):
            rule["metric"] = metric
        if not rule.get("metric"):
            return []
        return [rule]
    if not pruner.get("metric"):
        pruner = dict(pruner, metric=metric)
    if not pruner.get("metric"):
        return []
    try:
        steps = max(2, int(pruner.get("steps") or 20))
        tol = abs(float(pruner.get("tol") or 0))
    except (TypeError, ValueError):
        return []
    return [{"type": "no_improve", "metric": str(pruner["metric"]),
             "steps": steps, "tol": tol,
             "direction": "min" if direction == "lower" else "max"}]


# ---------------- 采样 ----------------
def derive_seed(*parts):
    """稳定种子：同样的参数空间 / 实验，重跑复现同样的采样序列。"""
    h = hashlib.sha256()
    for part in parts:
        h.update((part if isinstance(part, str) else json.dumps(
            part, ensure_ascii=False, sort_keys=True, default=str)).encode("utf-8"))
        h.update(b"\x00")
    return int(h.hexdigest()[:12], 16) or 1


def _canon_value(value):
    if isinstance(value, float):
        return "f:%.10g" % value
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _canon_params(params):
    return tuple(sorted((str(k), _canon_value(v)) for k, v in (params or {}).items()))


def _sample_float(rng, spec):
    low, high = float(spec["low"]), float(spec["high"])
    if spec.get("log"):
        return round(math.exp(rng.uniform(math.log(low), math.log(high))), 10)
    return round(rng.uniform(low, high), 10)


def _random_params(space, rng):
    out = {}
    for name, spec in space.items():
        if spec["kind"] == "discrete":
            out[name] = rng.choice(spec["values"])
        elif spec["kind"] == "int":
            out[name] = rng.randint(int(spec["low"]), int(spec["high"]))
        else:
            out[name] = _sample_float(rng, spec)
    return out


def _nudge_value(spec, current, rng):
    """在某个参数上挪一步；返回 None 表示挪不动（单取值）。"""
    if spec["kind"] == "discrete":
        values = spec["values"]
        if len(values) < 2:
            return None
        canon = _canon_value(current)
        idx = next((i for i, v in enumerate(values) if _canon_value(v) == canon), None)
        if idx is None:
            return None
        choices = [j for j in (idx - 1, idx + 1) if 0 <= j < len(values)]
        return values[rng.choice(choices)] if choices else None
    low, high = spec["low"], spec["high"]
    try:
        cur = float(current)
    except (TypeError, ValueError):
        return None
    if spec["kind"] == "int":
        lo, hi = int(low), int(high)
        step = max(1, (hi - lo + 1) // GRID_POINTS)
        if hi <= lo:
            return None
        new = min(hi, max(lo, int(round(cur)) + rng.choice((-step, step))))
        return new if new != int(round(cur)) else None
    if spec.get("log"):
        factor = (high / low) ** (1.0 / max(1, GRID_POINTS - 1))
        factor = factor if rng.random() < 0.5 else 1.0 / factor
        new = min(high, max(low, cur * factor))
    else:
        step = (high - low) / max(1, GRID_POINTS - 1)
        new = min(high, max(low, cur + rng.choice((-step, step))))
    if abs(new - cur) <= 1e-12:
        return None
    return round(new, 10)


def _neighbor(space, best_params, rng):
    names = [n for n in space if n in (best_params or {})]
    if not names:
        return None
    order = list(names)
    rng.shuffle(order)
    for name in order:
        moved = _nudge_value(space[name], best_params[name], rng)
        if moved is None:
            continue
        out = dict(best_params)
        out[name] = moved
        return out
    return None


def _space_total(space):
    """全部离散时返回组合总数，含连续参数时返回 None（空间无限）。"""
    total = 1
    for spec in space.values():
        if spec["kind"] != "discrete":
            return None
        total *= max(1, len(spec["values"]))
    return total


def sample_next(space, history=(), seed=0, direction="higher"):
    """采样下一组参数；``None`` 表示离散空间已经采样完。

    history: ``[{"params": {...}, "objective": 0.92}, ...]``。
    同一 seed + 同一 history 得到同一组参数，便于复现。
    """
    space = normalize_space(space)
    rng = random.Random(int(seed or 0) & 0xFFFFFFFF)
    seen = {_canon_params(h.get("params")) for h in (history or [])
            if isinstance(h, dict)}
    total = _space_total(space)
    if total is not None and len(seen) >= total:
        return None

    scored = [h for h in (history or [])
              if isinstance(h, dict) and h.get("objective") is not None
              and isinstance(h.get("params"), dict)]
    best = None
    if scored:
        key = lambda h: float(h["objective"])
        best = (max if str(direction) != "lower" else min)(scored, key=key)

    def accept(params):
        return params is not None and _canon_params(params) not in seen

    # 先试最优邻域（有历史时），再退回随机；两者都做去重。
    if best is not None:
        for _ in range(max(1, _RANDOM_ATTEMPTS // 4)):
            if rng.random() <= _EXPLORE_RATIO:
                break
            cand = _neighbor(space, best["params"], rng)
            if accept(cand):
                return cand
    for _ in range(_RANDOM_ATTEMPTS):
        cand = _random_params(space, rng)
        if accept(cand):
            return cand
    return None


def pick_best(trials, direction="higher"):
    """从 trial 列表里取目标值最优的一条（无目标值返回 None）。"""
    scored = [t for t in (trials or [])
              if isinstance(t, dict) and _as_float(t.get("objective_value")) is not None]
    if not scored:
        return None
    key = lambda t: _as_float(t["objective_value"])
    return (max if str(direction) != "lower" else min)(scored, key=key)


def is_better(value, best, direction="higher"):
    """value 是否严格优于 best（best 为 None 时恒为 True）。"""
    value, best = _as_float(value), _as_float(best)
    if value is None:
        return False
    if best is None:
        return True
    return value > best if str(direction) != "lower" else value < best


def _as_float(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# ---------------- 可选 optuna 增强 ----------------
def optuna_available():
    try:
        import optuna  # noqa: F401
        return True
    except Exception:
        return False


def _ask_optuna(study, space, optuna_mod):
    """按参数空间声明 ask 一个 trial，并把 trial.params 解码成参数组合。"""
    dist = optuna_mod.distributions
    fixed = {}
    for name, spec in space.items():
        if spec["kind"] == "discrete":
            fixed[name] = dist.CategoricalDistribution(
                list(range(len(spec["values"]))))
        elif spec["kind"] == "int":
            fixed[name] = dist.IntDistribution(int(spec["low"]), int(spec["high"]))
        else:
            fixed[name] = dist.FloatDistribution(float(spec["low"]),
                                                 float(spec["high"]),
                                                 log=bool(spec.get("log")))
    trial = study.ask(fixed_distributions=fixed)
    params = {}
    for name, spec in space.items():
        value = trial.params[name]
        params[name] = spec["values"][int(value)] if spec["kind"] == "discrete" else value
    return params


def suggest_optuna(space, history=(), seed=0, direction="higher"):
    """装了 optuna 就用 TPE 采样；任何异常都返回 None，让调用方退回内置采样。"""
    try:
        import optuna
        optuna.logging.set_verbosity(optuna.logging.WARNING)
        space = normalize_space(space)
        study = optuna.create_study(
            direction="minimize" if str(direction) == "lower" else "maximize",
            sampler=optuna.samplers.TPESampler(seed=int(seed or 0) & 0xFFFFFFFF))
        for item in history or []:
            if not isinstance(item, dict) or item.get("objective") is None:
                continue
            params = item.get("params") or {}
            fixed = {}
            for name, spec in space.items():
                if name not in params:
                    fixed = {}
                    break
                if spec["kind"] == "discrete":
                    values = [str(v) for v in spec["values"]]
                    try:
                        idx = values.index(str(params[name]))
                    except ValueError:
                        fixed = {}
                        break
                    fixed[name] = optuna.distributions.CategoricalDistribution([idx])
                elif spec["kind"] == "int":
                    fixed[name] = optuna.distributions.IntDistribution(
                        int(params[name]), int(params[name]))
                else:
                    fixed[name] = optuna.distributions.FloatDistribution(
                        float(params[name]), float(params[name]))
            if not fixed:
                continue
            trial = study.ask(fixed_distributions=fixed)
            study.tell(trial, float(item["objective"]))
        return _ask_optuna(study, space, optuna)
    except Exception:
        return None
