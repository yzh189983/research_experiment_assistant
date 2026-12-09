"""E4 指标字典：单位 / 方向 / 别名 / 聚合口径的解析与归一。

解析顺序：实验级覆盖 > 项目级 > 内置建议。**未登记的指标保持原行为**
（不猜方向、不改名），这样字典为空时系统与升级前完全一致。

消费端通过 `meta()` / `direction()` 取口径；写入端通过
`canonicalize_for_experiment()` 把「显式登记过的别名」换成规范名，
未登记的名字原样落库。
"""
import json
import threading
import time

from core import db

_CACHE_TTL = 60.0
_cache = {}
_lock = threading.Lock()

# 只用于「登记表单的默认建议」，不参与未登记指标的解析（避免行为变化）。
BUILTIN_SUGGESTIONS = {
    "loss": {"direction": "lower", "agg": "last"},
    "acc": {"direction": "higher", "agg": "best", "unit": "%"},
    "accuracy": {"direction": "higher", "agg": "best", "unit": "%"},
    "f1": {"direction": "higher", "agg": "best"},
    "precision": {"direction": "higher", "agg": "best"},
    "recall": {"direction": "higher", "agg": "best"},
    "auc": {"direction": "higher", "agg": "best"},
    "bleu": {"direction": "higher", "agg": "best"},
    "rouge": {"direction": "higher", "agg": "best"},
    "ppl": {"direction": "lower", "agg": "last"},
    "perplexity": {"direction": "lower", "agg": "last"},
}


def _key(project_id, experiment_id):
    return (int(project_id or 0), int(experiment_id or 0))


def _load(project_id, experiment_id=0, fresh=False):
    """返回 (by_name, by_alias, rows)。项目级先铺底，实验级覆盖。"""
    key = _key(project_id, experiment_id)
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and not fresh and now - hit[0] < _CACHE_TTL:
            return hit[1], hit[2], hit[3]
    rows = db.list_metric_defs(project_id, experiment_id=experiment_id)
    by_name, by_alias = {}, {}
    # list 已按 experiment_id DESC 排序，这里反过来让项目级先、实验级最后覆盖
    for row in reversed(rows):
        scope = int(row.get("experiment_id") or 0)
        entry = dict(row)
        entry["scope"] = "experiment" if scope else "project"
        by_name[entry["name"]] = entry
        for alias in entry.get("aliases") or []:
            if alias and alias != entry["name"]:
                by_alias[alias] = entry
    with _lock:
        _cache[key] = (now, by_name, by_alias, rows)
    return by_name, by_alias, rows


def invalidate(project_id=None, experiment_id=None):
    with _lock:
        if project_id is None and experiment_id is None:
            _cache.clear()
            return
        for key in list(_cache):
            if (project_id is None or key[0] == int(project_id)) and \
               (experiment_id is None or key[1] == int(experiment_id)):
                _cache.pop(key, None)


def resolve(project_id, name, experiment_id=0):
    by_name, by_alias, _ = _load(project_id, experiment_id)
    nm = str(name or "").strip()
    return by_name.get(nm) or by_alias.get(nm)


def canonical_name(project_id, name, experiment_id=0):
    entry = resolve(project_id, name, experiment_id)
    return entry["name"] if entry else str(name or "").strip()


def meta(project_id, names, experiment_id=0):
    """{原指标名: {name, unit, direction, decimals, agg, scope, description}}。"""
    by_name, by_alias, _ = _load(project_id, experiment_id)
    out = {}
    for name in (names or []):
        nm = str(name).strip()
        entry = by_name.get(nm) or by_alias.get(nm)
        if entry:
            out[nm] = {
                "name": entry["name"], "unit": entry.get("unit") or "",
                "direction": entry.get("direction") or "",
                "decimals": int(entry.get("decimals") or 0),
                "agg": entry.get("agg") or "",
                "description": entry.get("description") or "",
                "scope": entry.get("scope") or "",
            }
    return out


def direction(project_id, name, experiment_id=0, default="higher"):
    entry = resolve(project_id, name, experiment_id)
    return (entry or {}).get("direction") or default


def direction_for_experiment(exp_id, name, default="higher"):
    exp = _experiment(exp_id)
    return direction((exp or {}).get("project_id") or 0, name,
                     experiment_id=int(exp_id or 0), default=default)


_exp_cache = {}


def _experiment(exp_id):
    eid = int(exp_id or 0)
    now = time.time()
    with _lock:
        hit = _exp_cache.get(eid)
        if hit and now - hit[0] < _CACHE_TTL:
            return hit[1]
    exp = db.get_experiment(eid) if eid else None
    with _lock:
        _exp_cache[eid] = (now, exp)
    return exp


def canonicalize_for_experiment(exp_id, name):
    """把显式登记过的别名换成规范名；未登记 / 无实验时原样返回。"""
    nm = str(name or "").strip()
    if not nm:
        return nm
    exp = _experiment(exp_id)
    if not exp:
        return nm
    return canonical_name(exp.get("project_id") or 0, nm, experiment_id=int(exp_id))


def enrich_series(eid, series_payload):
    """给 `/api/experiments/<eid>/series` 的每个指标补单位 / 方向 / 小数位。"""
    exp = _experiment(eid)
    pid = (exp or {}).get("project_id") or 0
    names = [m.get("name") for m in (series_payload or {}).get("metrics") or []]
    metas = meta(pid, names, experiment_id=int(eid or 0))
    for m in (series_payload or {}).get("metrics") or []:
        mm = metas.get(m.get("name")) or {}
        m["unit"] = mm.get("unit", "")
        m["direction"] = mm.get("direction", "")
        m["decimals"] = mm.get("decimals", 0)
        m["agg"] = mm.get("agg", "") or m.get("agg")
        m["meta_scope"] = mm.get("scope", "")
    return series_payload


def parse_aliases(raw):
    """表单里别名可能是数组、逗号串或 JSON 串。"""
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    text = str(raw).strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            val = json.loads(text)
            return [str(x).strip() for x in val if str(x).strip()]
        except Exception:
            pass
    return [x.strip() for x in text.replace("，", ",").split(",") if x.strip()]
