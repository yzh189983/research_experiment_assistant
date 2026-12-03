"""N6 运行差异归因：同一实验里两次运行，「到底哪里变了」。

只输出客观对比（数据 > 代码 > 超参 的固定顺序），不做因果推断、不给结论，
也不判断哪次更好。可用性优先：某个维度两端都缺记录时，返回 ``changed=None``
与一句原因，而不是编一个「没变」出来。
"""
import json

from core import db
from core.integration import gitlineage

MAX_ITEMS = 20
VALUE_MAX = 80


def _load(raw, default):
    if isinstance(raw, (dict, list)):
        return raw
    try:
        val = json.loads(raw or "")
    except (TypeError, ValueError):
        return default
    return val if isinstance(val, type(default)) else default


def _short(value):
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            text = str(value)
    return text if len(text) <= VALUE_MAX else text[:VALUE_MAX] + "…"


def _datasets(run):
    out = {}
    for item in _load(run.get("dataset_json"), []):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("id") or "").strip()
        if not name:
            continue
        out[name] = {
            "version": str(item.get("version") or "v1"),
            "hash": str(item.get("hash") or ""),
            "rows": item.get("rows"),
        }
    return out


def _data_section(base_run, target_run):
    now, before = _datasets(target_run), _datasets(base_run)
    if not now and not before:
        return {"changed": None, "reason": "两次运行都没有记录数据集版本", "items": []}
    items = []
    for name in sorted(set(now) | set(before)):
        a, b = before.get(name), now.get(name)
        if b and not a:
            items.append({"name": name, "kind": "added",
                          "before": "", "after": _ds_text(b)})
        elif a and not b:
            items.append({"name": name, "kind": "removed",
                          "before": _ds_text(a), "after": ""})
        elif a != b:
            items.append({"name": name, "kind": "changed",
                          "before": _ds_text(a), "after": _ds_text(b)})
    return {"changed": bool(items), "reason": "" if items else "数据集版本没有变化",
            "items": items[:MAX_ITEMS]}


def _ds_text(ds):
    text = ds.get("version") or ""
    if ds.get("hash"):
        text += " @" + ds["hash"][:8]
    return text


def _code_section(eid, base_run, target_run):
    a, b = base_run.get("git_sha") or "", target_run.get("git_sha") or ""
    if not a or not b:
        missing = "这次运行" if not b else "对照组"
        return {"changed": None, "reason": "%s没有锁定代码快照" % missing,
                "files": [], "additions": 0, "deletions": 0, "reason_code": ""}
    if a == b:
        return {"changed": False, "reason": "两次运行用的是同一个 commit",
                "files": [], "additions": 0, "deletions": 0}
    try:
        patch = gitlineage.diff(eid, a, b) or ""
    except Exception as exc:                      # 仓库被清理/不是合法 sha
        return {"changed": None, "reason": "代码差异取不出来：%s" % exc,
                "files": [], "additions": 0, "deletions": 0}
    stats, adds, dels = {}, 0, 0
    cur = None
    for line in patch.splitlines():
        if line.startswith("+++ b/"):
            cur = line[6:].strip()
            stats.setdefault(cur, {"path": cur, "additions": 0, "deletions": 0})
        elif line.startswith("--- ") or line.startswith("+++ "):
            continue
        elif cur and line.startswith("+"):
            stats[cur]["additions"] += 1
            adds += 1
        elif cur and line.startswith("-"):
            stats[cur]["deletions"] += 1
            dels += 1
    files = sorted(stats.values(), key=lambda f: -(f["additions"] + f["deletions"]))
    return {"changed": bool(files), "reason": "" if files else "两次 commit 没有文件差异",
            "files": files[:5], "file_count": len(files),
            "additions": adds, "deletions": dels}


def _params_section(base_run, target_run):
    a = _load(base_run.get("params_json"), {})
    b = _load(target_run.get("params_json"), {})
    if not a and not b:
        return {"changed": None, "reason": "两次运行都没有记录超参", "items": []}
    items = []
    for key in sorted(set(a) | set(b)):
        if a.get(key) != b.get(key):
            items.append({"key": key, "kind": "changed",
                          "before": _short(a.get(key, "")),
                          "after": _short(b.get(key, ""))})
    return {"changed": bool(items), "reason": "" if items else "超参一个都没变",
            "items": items[:MAX_ITEMS]}


def _pick_base(runs, target_id):
    """没指定对照时，取目标之前最近的一个完成 run。"""
    target = None
    for run in runs:
        if int(run["id"]) == int(target_id):
            target = run
            break
    if target is None:
        return None
    tkey = (target.get("finished_at") or target.get("started_at") or 0, int(target["id"]))
    best = None
    for run in runs:
        if int(run["id"]) == int(target_id):
            continue
        if run.get("status") not in ("finished", "failed", "lost", "canceled"):
            continue
        rkey = (run.get("finished_at") or run.get("started_at") or 0, int(run["id"]))
        if rkey < tkey and (best is None or rkey > best[0]):
            best = (rkey, run)
    return best[1] if best else None


def build(experiment_id, target_id, base_id=None, uid=None):
    """返回两次运行的差异清单；找不到对照时 ``available=False`` 并说明原因。"""
    if uid is None:      # 内部调用回落成实验所有者，鉴权由路由负责
        row = db.q1("SELECT user_id FROM experiments WHERE id=?", (int(experiment_id),))
        uid = (row or {}).get("user_id")
    runs = db.list_runs(experiment_id, uid=uid)
    by_id = {int(r["id"]): r for r in runs}
    target = by_id.get(int(target_id))
    if target is None:
        return {"available": False, "reason": "找不到这次运行（可能已被清理）"}
    if base_id:
        base = by_id.get(int(base_id))
        if base is None:
            return {"available": False, "reason": "对照运行不在同一个实验里"}
    else:
        base = _pick_base(runs, target_id)
        if base is None:
            return {"available": False, "reason": "这个实验还没有可对照的另一次运行"}

    data = _data_section(base, target)
    code = _code_section(experiment_id, base, target)
    params = _params_section(base, target)
    available = any(sec["changed"] is not None for sec in (data, code, params))
    changed = [name for name, sec in (("数据", data), ("代码", code), ("超参", params))
               if sec["changed"]]
    same = [name for name, sec in (("数据", data), ("代码", code), ("超参", params))
            if sec["changed"] is False]
    unknown = [name for name, sec in (("数据", data), ("代码", code), ("超参", params))
               if sec["changed"] is None]
    if not available:
        summary = "两次运行都没有留下数据版本、代码快照或超参记录，无法归因"
    elif changed:
        summary = "变化顺序（数据 > 代码 > 超参）：" + " → ".join(changed)
        if same:
            summary += "；未变化：" + "、".join(same)
        if unknown:
            summary += "；无记录：" + "、".join(unknown)
    else:
        summary = "数据、代码、超参都没有变化，差异可能来自随机种子或运行环境"
    return {
        "available": available,
        "experiment_id": int(experiment_id),
        "target": {"id": int(target["id"]),
                   "sha": target.get("git_sha") or "",
                   "at": target.get("finished_at") or target.get("started_at")},
        "base": {"id": int(base["id"]),
                 "sha": base.get("git_sha") or "",
                 "at": base.get("finished_at") or base.get("started_at")},
        "sections": {"data": data, "code": code, "params": params},
        "changed": changed,
        "same": same,
        "unknown": unknown,
        "summary": summary,
        "reason": "" if available else summary,
    }
