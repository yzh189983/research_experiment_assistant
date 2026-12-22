"""F23 终端智能体：目标 → 步骤 → 逐步执行，每步执行前由人三态放行。

与 `core/ai/term_ask.py` 的分工：
- term_ask 负责「一条命令」的生成与危险定级，可单独用；
- 本模块负责「一个任务」的编排：规划、落库、等审批、执行、推进。

三条硬边界（改代码前先读）：
1. **永远不自动执行**。步骤先落 `awaiting`，只有 approve 才会碰服务器。
2. **不做无限循环**。最多 MAX_STEPS 步、每步 STEP_TIMEOUT 秒；重规划只做一次
   补步骤，不重跑已完成的步骤。
3. **不碰权限**。不自动 sudo，不新开 SSH 会话池，复用 ssh_runner 的缓存连接。
"""
import json
import threading
import time

import config
from core.ai import llm, term_ask
from core.execution import backend, policy, ssh_runner
from core.infra import crypto
from core.storage import db

MAX_STEPS = 8            # 单个任务的步骤上限（含重规划补的步骤）
STEP_TIMEOUT = 120       # 单条命令超时
OUT_LIMIT = 6000         # 存库的输出上限，避免把大文件内容灌进数据库
DROPPED_NOTE = "计划重排，未执行"   # 拒绝后作废的 pending 步骤标记（不计入用户「跳过」）

_PLAN_SYSTEM = """你是 Linux 服务器上的实验运维智能体。用户交代一个目标，你把它拆成 3-8 个可执行的 shell 步骤。

硬性要求：
1. 只输出 JSON，不要 markdown 代码块：{"steps":[{"command":"单行命令","intent":"这一步在做什么"}]}
2. command 必须单行、可直接用 bash 执行；多条用 && 连接，不要换行。
3. 先看后改：查询类命令放前面，修改/删除类放后面。
4. 禁止交互式命令（vim / top / less / nano / ssh 交互会话）。
5. 不要使用 sudo；需要权限就在 intent 里说明，让用户决定。
6. 删除类命令必须先确认路径存在（如 [ -d "$P/x" ] && rm -rf "$P/x"），且不要用绝对根路径。
7. 命令尽量幂等：mkdir -p、test -f、grep -q 这类写法优先。
8. 与服务器操作无关的目标：steps 返回空数组。"""


def ready():
    """能否规划任务：至少要有一个可用的 LLM。"""
    return term_ask.ready()


def _spawn(fn, *args):
    """后台线程入口：**最后一个参数必须是 uid**。

    线程里没有 Flask 请求上下文，config.current_uid() 为 None，
    llm/term_ask 会读到系统级配置（表现为「还没配置 LLM API Key」）。
    """
    uid = args[-1]

    def runner():
        with config.as_user(uid):
            fn(*args)
    threading.Thread(target=runner, daemon=True).start()


# ---------------- 对外动作 ----------------

def create_task(uid, host_id, goal, cwd="", read_only=False, context="", model=""):
    """建任务并异步规划。读只读会话直接拒绝。

    context：派任务时文件模式的现场（当前打开的文件路径等），给规划与重排当参考；
    model：用户在对话里选的模型，留空用主模型。
    """
    if read_only:
        raise PermissionError("只读会话不能使用智能体")
    goal = (goal or "").strip()
    if len(goal) < 4:
        raise ValueError("目标描述太短，至少 4 个字")
    if not ready():
        raise RuntimeError("还没有配置 LLM，智能体无法规划任务")
    task = db.create_agent_task(uid, host_id, goal, cwd, context=context, model=model)
    _spawn(_plan, task["id"], uid)
    return task


def approve(uid, sid, note=""):
    """执行。先原子抢状态，抢不到说明别人已经点过了。"""
    step = _own_step(uid, sid)
    if step["status"] != "awaiting":
        raise StateError("这一步不在待确认状态")
    if not db.claim_agent_step(sid, "awaiting", "running"):
        raise StateError("这一步已经处理过了")
    db.update_agent_step(sid, decision="approve", decision_note=(note or "")[:500])
    db.update_agent_task(step["task_id"], status="running")
    _spawn(_execute, sid, uid)
    return db.get_agent_step(sid)


def reject(uid, sid, note=""):
    """拒绝：不执行，把原因回喂模型重排后续步骤。"""
    step = _own_step(uid, sid)
    if not db.claim_agent_step(sid, "awaiting", "rejected"):
        raise StateError("这一步已经处理过了")
    db.update_agent_step(sid, decision="reject", decision_note=(note or "")[:500],
                         ended_at=time.time())
    db.update_agent_task(step["task_id"], status="planning")
    _spawn(_replan, step["task_id"], uid)
    return db.get_agent_step(sid)


def skip(uid, sid, note=""):
    """跳过：不动服务器，直接推进到下一步。"""
    step = _own_step(uid, sid)
    if not db.claim_agent_step(sid, "awaiting", "skipped"):
        raise StateError("这一步已经处理过了")
    db.update_agent_step(sid, decision="skip", decision_note=(note or "")[:500],
                         ended_at=time.time())
    advance(step["task_id"], uid)
    return db.get_agent_step(sid)


def cancel(uid, tid):
    """取消任务：待确认的步骤一并作废，正在跑的那条等它自己结束。"""
    task = db.get_agent_task(tid, uid)
    if not task:
        raise LookupError("任务不存在")
    db.update_agent_task(tid, status="cancelled", finished_at=time.time())
    for s in db.list_agent_steps(tid):
        if s["status"] in ("pending", "awaiting"):
            db.update_agent_step(s["id"], status="skipped", decision="cancel",
                                 decision_note="任务已取消")
    return db.get_agent_task(tid, uid)


def detail(uid, tid):
    task = db.get_agent_task(tid, uid)
    if not task:
        raise LookupError("任务不存在")
    steps = db.list_agent_steps(tid)
    for s in steps:
        s["reasons"] = _loads(s.get("reasons"))
    return {"task": task, "steps": steps}


# ---------------- 编排 ----------------

def _plan(task_id, uid):
    task = db.get_agent_task(task_id, uid)
    if not task:
        return
    try:
        steps = _ask_plan(task["goal"], task.get("cwd") or "", [], [],
                          context=task.get("context") or "",
                          model=task.get("model") or "")
    except Exception as e:                      # LLM 不可用 / 网络问题
        db.update_agent_task(task_id, status="failed", finished_at=time.time(),
                             summary="规划失败：" + crypto.redact(str(e))[:300])
        return
    if not steps:
        db.update_agent_task(task_id, status="failed", finished_at=time.time(),
                             summary="这个目标拆不出可在服务器上执行的步骤")
        return
    for i, s in enumerate(steps):
        db.add_agent_step(task_id, i, s["command"], s["intent"])
    db.update_agent_task(task_id, status="running", steps_total=len(steps))
    advance(task_id, uid)


def _replan(task_id, uid):
    """被拒绝后重排：只补「还没做过」的步骤，已完成的记录作为上下文。"""
    task = db.get_agent_task(task_id, uid)
    if not task or task["status"] == "cancelled":
        return
    steps = db.list_agent_steps(task_id)
    # 拒绝说明原计划的前提不成立了：后面还没跑的步骤一起作废，
    # 否则会拿「一件没发生过的事」的后续命令继续往下做。
    for s in steps:
        if s["status"] == "pending":
            db.update_agent_step(s["id"], status="skipped", ended_at=time.time(),
                                 decision_note=DROPPED_NOTE)
    steps = db.list_agent_steps(task_id)
    done = [{"command": s["command"], "status": s["status"],
             "output": (s.get("output") or "")[:600]} for s in steps
            if s["status"] in ("done", "failed")]
    rejected = [{"command": s["command"], "note": s.get("decision_note") or ""}
                for s in steps if s["status"] == "rejected"]
    # 预算只算「真跑过或真被拒」的步骤：重排留下的 skipped 不该吃掉额度
    spent = sum(1 for s in steps if s["status"] in ("done", "failed", "rejected"))
    if spent >= MAX_STEPS:
        _finish(task_id, uid, steps)
        return
    try:
        more = _ask_plan(task["goal"], task.get("cwd") or "", done, rejected,
                         context=task.get("context") or "",
                         model=task.get("model") or "")
    except Exception:
        more = []
    more = more[:max(0, MAX_STEPS - spent)]
    if not more:
        _finish(task_id, uid, steps)
        return
    task = db.get_agent_task(task_id, uid)     # 规划期间可能已被取消
    if not task or task["status"] == "cancelled":
        return
    base = (max([s["idx"] for s in steps]) + 1) if steps else 0
    for i, s in enumerate(more):
        db.add_agent_step(task_id, base + i, s["command"], s["intent"])
    db.update_agent_task(task_id, status="running", steps_total=len(steps) + len(more))
    advance(task_id, uid)


def advance(task_id, uid):
    """把下一条 pending 步骤推到 awaiting；没有 pending 就收尾。"""
    task = db.get_agent_task(task_id, uid)
    if not task or task["status"] in ("cancelled", "done", "failed"):
        return
    steps = db.list_agent_steps(task_id)
    pending = [s for s in steps if s["status"] == "pending"]
    # A7：策略拒绝的步骤直接作废，不再依赖模型自觉；继续找下一条可执行的
    while pending:
        nxt = pending[0]
        ev = policy.evaluate(nxt["command"], project_id=0, role="owner")
        if ev["action"] != "deny":
            break
        db.update_agent_step(nxt["id"], status="rejected", decision="policy_deny",
                             decision_note="命令策略拒绝：%s"
                                           % ((ev.get("rule") or {}).get("note") or "高危命令"),
                             risk="high", ended_at=time.time(),
                             reasons=json.dumps(["命中命令策略，已自动拒绝"],
                                                ensure_ascii=False))
        pending = pending[1:]

    if not pending:
        steps = db.list_agent_steps(task_id)
        _finish(task_id, uid, steps)
        return
    nxt = pending[0]
    scan = term_ask.scan_command(nxt["command"])
    ev = policy.evaluate(nxt["command"], project_id=0, role="owner")
    reasons = list(scan["reasons"])
    if ev["action"] in ("approve", "confirm"):
        reasons.append("命令策略：%s" % policy.ACTION_LABELS.get(ev["action"], ev["action"]))
    db.update_agent_step(nxt["id"], status="awaiting", risk=scan["level"],
                         reasons=json.dumps(reasons, ensure_ascii=False))
    db.update_agent_task(task_id, status="awaiting", steps_total=len(steps))


def _execute(sid, uid):
    """真正碰服务器的地方，只有在 approve 之后才会走到。"""
    step = db.get_agent_step(sid)
    if not step:
        return
    task = db.get_agent_task(step["task_id"], uid)
    if not task or task["status"] == "cancelled":
        db.update_agent_step(sid, status="skipped", ended_at=time.time(),
                             decision_note="任务已取消")
        return
    host = db.get_host(task["host_id"], uid=uid, include_secrets=True)
    if not host:
        db.update_agent_step(sid, status="failed", exit_code=-1,
                             output="主机不存在或无权限", ended_at=time.time())
        advance(step["task_id"], uid)
        return
    try:
        client = backend.connect(host)
        code, out, err = ssh_runner.run(client, step["command"], timeout=STEP_TIMEOUT)
        text = out or ""
        if err and err.strip():
            text += ("\n" + err)
        db.update_agent_step(sid, status="done" if code == 0 else "failed",
                             exit_code=code, output=crypto.redact(text)[-OUT_LIMIT:],
                             ended_at=time.time())
    except Exception as e:
        db.update_agent_step(sid, status="failed", exit_code=-1,
                             output="执行失败：" + crypto.redact(str(e))[:500],
                             ended_at=time.time())
    advance(step["task_id"], uid)


def _finish(task_id, uid, steps=None):
    steps = steps if steps is not None else db.list_agent_steps(task_id)
    done = len([s for s in steps if s["status"] == "done"])
    failed = len([s for s in steps if s["status"] == "failed"])
    skipped = [s for s in steps if s["status"] == "skipped"]
    rejected = len([s for s in steps if s["status"] == "rejected"])
    # 重排作废的步骤不计入「用户跳过」，否则总结会莫名多出几个「跳过」
    user_skip = len([s for s in skipped
                     if (s.get("decision_note") or "") != DROPPED_NOTE])
    dropped = len(skipped) - user_skip
    # 全被用户拒绝不是「失败」，是用户决定不做——按取消收尾，别亮红灯
    if done or user_skip:
        status = "done"
    elif rejected or dropped:
        status = "cancelled"
    else:
        status = "failed"
    parts = ["成功 %d" % done]
    for label, n in (("失败", failed), ("跳过", user_skip),
                     ("拒绝", rejected), ("重排作废", dropped)):
        if n:
            parts.append("%s %d" % (label, n))
    summary = "共 %d 步：%s" % (len(steps), "、".join(parts))
    db.update_agent_task(task_id, status=status, summary=summary,
                         steps_total=len(steps), finished_at=time.time())


# ---------------- 规划调用 ----------------

def _ask_plan(goal, cwd, done, rejected, context="", model=None):
    """让模型给出步骤列表；返回 [{'command','intent'}]，已做安全收敛。"""
    ctx = []
    if cwd:
        ctx.append("当前工作目录：%s" % cwd)
    extra = str(context or "").strip()
    if extra:
        ctx.append("用户此刻在文件模式里浏览的现场：\n" + extra[:2000])
    if done:
        ctx.append("已经执行过的步骤（不要重复）：\n" + json.dumps(done, ensure_ascii=False)[:2500])
    if rejected:
        ctx.append("这些步骤被用户拒绝，换一种做法或干脆不做：\n"
                   + json.dumps(rejected, ensure_ascii=False)[:1200])
    user = "目标：%s" % goal
    if ctx:
        user += "\n\n" + "\n\n".join(ctx)
    cfg = term_ask.cfg()
    want = str(model or "").strip()
    if want:
        cfg["model"] = want
    data = llm.chat_json([{"role": "user", "content": user}],
                         system=_PLAN_SYSTEM, cfg_override=cfg,
                         temperature=0.2, max_tokens=2000)
    raw = data.get("steps") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        cmd = str(item.get("command") or "").strip().replace("\n", " ")
        if not cmd or len(cmd) > 800:
            continue
        out.append({"command": cmd, "intent": str(item.get("intent") or "")[:200]})
        if len(out) >= MAX_STEPS:
            break
    return out


# ---------------- 小工具 ----------------

def _own_step(uid, sid):
    step = db.get_agent_step(sid)
    if not step:
        raise LookupError("步骤不存在")
    if not db.get_agent_task(step["task_id"], uid):
        raise LookupError("步骤不存在")
    return step


def _loads(value):
    try:
        got = json.loads(value or "[]")
        return got if isinstance(got, list) else []
    except Exception:
        return []


class StateError(Exception):
    """状态已变化（重复点击、被其他标签页处理过）。"""
