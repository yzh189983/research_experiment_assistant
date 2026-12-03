"""N5：步骤流水线的定义校验与拓扑排序。

这里只管「步骤长什么样、按什么顺序跑」，不碰数据库和运行器——
调度状态机在 `web/runs.py`，本机与 SSH 复用同一套。

约定：
- 步骤最多 5 步，名字唯一，entry 缺省 main.py；
- `depends_on` 必须指向已声明的步骤，不能指向自己；
- 有环直接拒绝（提交时 400，不入库）。
"""

MAX_STEPS = 5
DEFAULT_ENTRY = "main.py"

# 步骤状态：pending → running → done / failed；依赖未完成 → skipped；取消 → cancelled
PENDING = "pending"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
SKIPPED = "skipped"
CANCELLED = "cancelled"


class PipelineError(ValueError):
    """步骤定义不合法（调用方给 400，不写库）。"""


def normalize(raw):
    """校验并归一化步骤定义，返回按拓扑序排好的步骤列表。"""
    if not isinstance(raw, list) or not raw:
        raise PipelineError("流水线至少要有 1 步")
    if len(raw) > MAX_STEPS:
        raise PipelineError("一次最多 %d 步（现在 %d 步）" % (MAX_STEPS, len(raw)))

    steps, names = [], set()
    for i, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise PipelineError("第 %d 步格式不对，应为 {name, entry, depends_on}" % i)
        name = str(item.get("name") or "").strip()
        if not name:
            raise PipelineError("第 %d 步缺 name" % i)
        if len(name) > 40:
            raise PipelineError("步骤名「%s」太长（最多 40 字）" % name[:40])
        if name in names:
            raise PipelineError("步骤名重复：%s" % name)
        names.add(name)
        entry = str(item.get("entry") or "").strip() or DEFAULT_ENTRY
        deps = item.get("depends_on") or []
        if isinstance(deps, str):
            deps = [deps]
        if not isinstance(deps, (list, tuple)):
            raise PipelineError("步骤「%s」的 depends_on 应为列表" % name)
        cleaned = []
        for d in deps:
            d = str(d or "").strip()
            if d and d not in cleaned:
                cleaned.append(d)
        steps.append({"name": name, "entry": entry, "depends_on": cleaned})

    for s in steps:
        for d in s["depends_on"]:
            if d not in names:
                raise PipelineError("步骤「%s」依赖的「%s」不存在" % (s["name"], d))
            if d == s["name"]:
                raise PipelineError("步骤「%s」不能依赖自己" % s["name"])

    order = topo_order([s["name"] for s in steps],
                       {s["name"]: s["depends_on"] for s in steps})
    by_name = {s["name"]: s for s in steps}
    out = []
    for idx, name in enumerate(order):
        s = by_name[name]
        out.append({
            "index": idx,
            "name": s["name"],
            "entry": s["entry"],
            "depends_on": s["depends_on"],
            "status": PENDING,
            "run_id": 0,
            "error": "",
            "started_at": 0,
            "finished_at": 0,
        })
    return out


def topo_order(names, deps_by_name):
    """稳定拓扑排序：同一层按声明顺序；有环抛 PipelineError。"""
    done, out = set(), []
    pending = list(names)
    while pending:
        progressed = False
        for name in list(pending):
            if all(d in done for d in deps_by_name.get(name) or []):
                out.append(name)
                done.add(name)
                pending.remove(name)
                progressed = True
        if not progressed:
            raise PipelineError("步骤依赖成环：%s" % "、".join(pending))
    return out


def status_counts(steps):
    """给接口/前端用的一行状态汇总。"""
    counts = {PENDING: 0, RUNNING: 0, DONE: 0, FAILED: 0, SKIPPED: 0, CANCELLED: 0}
    for s in steps or []:
        st = str((s or {}).get("status") or PENDING)
        counts[st] = counts.get(st, 0) + 1
    return counts


def is_finished(steps):
    """全部步骤都到了终态（done/failed/skipped/cancelled）就算结束。"""
    return all(str((s or {}).get("status") or "") in
               (DONE, FAILED, SKIPPED, CANCELLED) for s in steps or [])


def duration(step):
    """单步耗时（秒）；没开始或没结束返回 None。"""
    start = float((step or {}).get("started_at") or 0)
    end = float((step or {}).get("finished_at") or 0)
    if not start or not end or end < start:
        return None
    return round(end - start, 1)
