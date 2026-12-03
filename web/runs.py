"""运行与监控路由：/api/experiments/<eid>/run、/api/runs/*、参数网格批量。

从 app.py 拆出的第二批。本模块独占运行装配逻辑（选主机 → 建 run 行 → 交给后台线程），
公共依赖一律走 web.deps，不 import app。
"""
import json
import os
import random
import re
import threading
import time

from flask import Blueprint, Response, abort, g, jsonify, request

import config
from core import (auth, bus, crypto, db, gitlineage, kaka, ssh_runner,
                  stats as stats_mod, summarizer, workspace)
from core.analysis import comparability
from core.execution import pipeline as pipeline_mod
from core.integration import data_drift
from web import deps as webdeps

from web.deps import (
    _MAX_BATCH,
    _copilot_gate,
    _expand_params,
    _fail,
    _fmt_size,
    _ids_arg,
    _job_run,
    _max_active_runs,
    log,
    own_exp_or_404,
    own_host_or_404,
    own_host_or_404_safe,
    own_run_or_404,
)

bp = Blueprint("runs", __name__)


def _create_run_row(eid, exp, host_id, code, ds_ids=None, params=None, batch_id=0,
                    code_sha=None):
    """建 run 行 + 锁代码快照 + 数据版本 + 审计 + 事件，一次事务写完。

    返回 (run_id, seed, sha, snapshot)。批量运行里第一个子 run 提交快照，
    后续子 run 复用同一个 sha，避免同一份代码刷出 N 个空 commit。
    """
    run_id, seed, sha, snapshot = None, None, "", []
    with db.transaction():
        run_id = db.create_run(eid, host_id, remote_dir="",
                               local_dir=workspace.exp_dir(eid),
                               batch_id=batch_id, params=params)
        seed = int(os.environ.get("REKIT_SEED")
                   or random.SystemRandom().randint(1, 2147483647))
        db.update_run(run_id, env_json=json.dumps({"seed": seed}))
        if code_sha:
            sha = code_sha
        else:
            sha = gitlineage.commit_snapshot(eid, code, run_id, message=exp["title"])
        db.update_run(run_id, git_sha=sha)
        if ds_ids:
            snapshot = db.dataset_snapshot(exp.get("project_id") or 0, ds_ids)
            db.update_run(run_id, dataset_json=json.dumps(snapshot, ensure_ascii=False))
        db.add_audit(eid, "run", "锁定代码快照",
                     {"run_id": run_id, "sha": sha, "host_id": host_id,
                      "files": [f.get("path") for f in code.get("files", [])],
                      "batch_id": batch_id or 0, "params": params or {}},
                     decision="批量运行" if batch_id else "开始运行", run_id=run_id)
        db.add_event(eid, run_id, f"代码快照已锁定：{sha[:8]}", kind="stage")
        db.update_experiment(eid, status="running")
    return run_id, seed, sha, snapshot


@bp.get("/api/batch/compare")
def api_batch_compare():
    """批量实验结果对比表：参数组合 + 各自最新指标，直观看哪组最优。"""
    raw = request.args.get("ids", "")
    ids = []
    for part in str(raw).split(","):
        part = part.strip()
        if part.isdigit():
            ids.append(int(part))
    ids = ids[:50]
    if not ids:
        return jsonify({"error": "请提供要对比的实验 id"}), 400
    rows = []
    latest_runs = []          # A2：可比性门禁要拿最新 run 比数据集 / 环境 / 判据
    for eid in ids:
        exp = own_exp_or_404(eid, "read")
        plan = json.loads(exp.get("plan_json") or "{}")
        latest = db.latest_run(eid)
        summary = None
        if latest and latest.get("summary_json"):
            try:
                summary = json.loads(latest["summary_json"])
            except Exception:
                pass
        stats = (summary or {}).get("metrics_stats") or []
        metrics = {m.get("name"): {"last": m.get("last"), "best": m.get("best"),
                                   "step": m.get("last_step")} for m in stats}
        # 多 run 统计汇总（mean±std / n），让对比不再只看单次值
        try:
            from core import stats as stats_mod
            multi = stats_mod.experiment_stats(eid).get("metrics", {})
            for name, s in multi.items():
                metrics.setdefault(name, {})
                metrics[name].update({"mean": s.get("mean"), "std": s.get("std"),
                                      "n": s.get("n"), "ci95": s.get("ci95")})
        except Exception:
            pass
        rows.append({
            "id": eid, "title": exp["title"], "status": exp["status"],
            "project_id": exp.get("project_id") or 0,
            "template_id": exp.get("template_id") or "",
            "params": plan.get("parameter_grid") or {},
            "run_id": (latest or {}).get("id"), "run_status": (latest or {}).get("status"),
            "git_sha": (latest or {}).get("git_sha") or "", "metrics": metrics,
        })
        if latest and latest.get("status") == "finished":
            latest_runs.append(latest)
    names = []
    for row in rows:
        for name in row["metrics"]:
            if name not in names:
                names.append(name)
    # A2：批量对比也要过可比性门禁。参数差异是实验设计（warn），
    # 但数据集版本 / 判据锁定 / 环境主版本不同时，横向比大小没有意义。
    comp = {"test_allowed": True, "summary": "", "factors": [],
            "blocked": [], "checked_runs": [], "levels": {"ok": 0, "warn": 0, "blocker": 0}}
    if len(latest_runs) >= 2:
        try:
            from core.analysis import comparability
            comp = comparability.compare_groups(
                {str(r.get("id")): [r] for r in latest_runs},
                grid_whitelist=db.batch_param_keys([r["id"] for r in latest_runs]))
        except Exception as e:      # 判定失败不该让对比表挂掉
            log.warning("[batch/compare] 可比性判定失败: %s", e)
    return jsonify({"rows": rows, "metric_names": names,
                    "comparability": comp,
                    "blocked": not comp.get("test_allowed", True),
                    "blocked_reason": (comp.get("summary") or "") if not comp.get("test_allowed", True) else ""})


@bp.post("/api/batch/retry-failed")
def api_batch_retry_failed():
    """断点续跑：只重跑批量中失败/失联/被停止且已有代码的实验。"""
    d = request.get_json(force=True) or {}
    ids = d.get("ids") or []
    if not isinstance(ids, list):
        return jsonify({"error": "ids 必须是数组"}), 400
    ids = [int(x) for x in ids if str(x).strip().isdigit()][:50]
    # host_id 变成可选：给了就统一用它，没给就各自沿用创建实验时选的执行位置
    forced_host = 0
    raw_host = d.get("host_id")
    if raw_host not in (None, "", 0, "0"):
        try:
            forced_host = int(raw_host)
        except (TypeError, ValueError):
            forced_host = 0
        if not forced_host or not own_host_or_404_safe(forced_host):
            return jsonify({"error": "主机不存在"}), 400

    started, skipped = [], []
    for eid in ids:
        exp = own_exp_or_404(eid, "run")
        latest = db.latest_run(eid)
        if not latest or latest["status"] not in ("failed", "lost", "stopped"):
            skipped.append({"id": eid, "reason": "无需重试"})
            continue
        if not exp.get("code_json"):
            skipped.append({"id": eid, "reason": "尚无代码，请先生成"})
            continue
        host_id, host_err = _resolve_run_host(exp, {"host_id": forced_host} if forced_host else {})
        if host_err:
            skipped.append({"id": eid, "reason": host_err})
            continue
        code = json.loads(exp["code_json"])
        for f in code.get("files", []):
            try:
                f["content"] = workspace.read_file(eid, f["path"])
            except Exception:
                pass
        seed = int(os.environ.get("REKIT_SEED") or random.SystemRandom().randint(1, 2147483647))
        run_id = db.create_run(eid, host_id, remote_dir="", local_dir=workspace.exp_dir(eid))
        db.update_run(run_id, env_json=json.dumps({"seed": seed}))
        try:
            sha = gitlineage.commit_snapshot(eid, code, run_id,
                                             message=f"retry from run #{latest['id']}")
        except Exception as e:
            db.update_run(run_id, status="failed", finished_at=db.now())
            skipped.append({"id": eid, "reason": crypto.redact(f"快照失败：{e}")})
            continue
        db.update_run(run_id, git_sha=sha)
        db.add_audit(eid, "run", "断点续跑",
                     {"from_run": latest["id"], "run_id": run_id, "sha": sha,
                      "host_id": host_id, "seed": seed}, decision="重试失败项", run_id=run_id)
        db.add_event(eid, run_id, f"从失败 run #{latest['id']} 续跑，快照 {sha[:8]}", kind="stage")
        db.update_experiment(eid, status="running")
        bus.status(eid, "running", run_id)
        webdeps.bg(eid, "run", lambda _e, _r=run_id, _h=host_id, _c=code, _s=seed:
           _job_run(_e, _r, _h, _c, _s))
        started.append({"id": eid, "run_id": run_id, "sha": sha})
    return jsonify({"ok": True, "started": started, "skipped": skipped})


@bp.get("/api/runs/<int:rid>/diagnosis")
def api_run_diagnosis(rid):
    run = db.q1("SELECT * FROM runs WHERE id=?", (rid,))
    if not run:
        abort(404)
    own_exp_or_404(run["experiment_id"], "read")
    cached = run.get("diagnosis_json")
    if cached:
        return jsonify(json.loads(cached))
    from core import diagnose
    dg = diagnose.diagnose_run(rid)
    return jsonify(dg or {})


@bp.post("/api/runs/<int:rid>/diagnosis")
def api_run_rediagnose(rid):
    run = db.q1("SELECT * FROM runs WHERE id=?", (rid,))
    if not run:
        abort(404)
    own_exp_or_404(run["experiment_id"], "write")
    from core import diagnose
    dg = diagnose.diagnose_run(rid) or {}
    db.update_run(rid, diagnosis_json=json.dumps(dg, ensure_ascii=False))
    return jsonify({"ok": True, "diagnosis": dg})


def _resolve_run_host(exp, payload):
    """决定这次运行落在哪台机器：显式指定 > 实验创建时的选择 > 上一次运行。

    返回 (host_id, error)。本机（kind='local'）随时可用，不需要额外开关。
    """
    raw = payload.get("host_id")
    if raw not in (None, "", 0, "0"):
        try:
            hid = int(raw)
        except (TypeError, ValueError):
            return None, "主机参数不合法"
        if not own_host_or_404_safe(hid):
            return None, "主机不存在"
        return hid, None

    target = str(exp.get("exec_target") or "ssh").strip().lower()
    if target == "local":
        # 跑在 operator 自己的本机目录下，权限与产物归属都跟着人走
        return db.ensure_local_host(g._auth_user["id"]), None

    hid = int(exp.get("default_host_id") or 0)
    if hid and own_host_or_404_safe(hid):
        return hid, None
    last = db.latest_run(exp["id"])
    if last and last.get("host_id") and own_host_or_404_safe(last["host_id"]):
        return last["host_id"], None
    return None, "还没有可用的运行机器：创建实验时选「本机」，或先在主机页添加一台服务器"


# 预检不判断的三类因子：新 run 还没跑，种子/样本量/快照都是空的，比了只会误报
_PRE_IGNORE_FACTORS = {"seed", "samples", "git_sha"}


@bp.post("/api/experiments/<int:eid>/precheck")
def api_precheck(eid):
    """U3：提交前可比性预演。只读——不建 run、不入队、不写审计。

    把「本次要提交的组」拼成 run 描述，和最近一次已结束 run 比一遍，
    只回传涉及待提交组的差异，避免把历史问题也算成新问题。
    """
    exp = own_exp_or_404(eid, "read")
    d = request.get_json(silent=True) or {}
    ds_ids = _ids_arg(d.get("dataset_ids"))
    snapshot = []
    if ds_ids:
        try:
            snapshot = db.dataset_snapshot(exp.get("project_id") or 0, ds_ids)
        except Exception:
            snapshot = []
    combos = _expand_matrix(d.get("matrix")) if d.get("matrix") else []
    if len(combos) > _MAX_BATCH:
        return jsonify({"error": "一次最多 %d 组参数" % _MAX_BATCH}), 400
    groups = combos or [{}]
    snapshot_json = json.dumps(snapshot, ensure_ascii=False) if snapshot else ""
    pending = [{
        "id": -(i + 1),
        "params_json": json.dumps(c, ensure_ascii=False) if c else "",
        "dataset_json": snapshot_json,
        "criteria_locked": bool(exp.get("criteria_locked")),
        "git_sha": "",
        # 语义是「假设这组跑完之后能不能比」，所以按 finished 描述
        "status": "finished",
        "env_json": "",
    } for i, c in enumerate(groups)]
    finished = [r for r in (db.list_runs(eid) or [])
                if str(r.get("status") or "") == "finished"]
    base = finished[0] if finished else None
    if not base:
        return jsonify({
            "ok": True, "compared": False, "level": "ok", "factors": [],
            "blockers": [], "warnings": [], "pending": len(pending),
            "base_run_id": 0, "base_datasets": [], "base_datasets_missing": [],
            "summary": "还没有已结束的运行，这次没有可比基线",
        })
    comp = comparability.compare([base] + pending, strict_params=False)
    neg = {str(p["id"]) for p in pending}
    factors = [f for f in (comp.get("factors") or [])
               if f.get("key") not in _PRE_IGNORE_FACTORS
               and any(k in neg for k in (f.get("detail") or {}))]
    blockers = [f for f in factors if f["severity"] == "blocker" and not f["ok"]]
    warns = [f for f in factors if f["severity"] == "warn" and not f["ok"]]
    level = "blocker" if blockers else ("warn" if warns else "ok")
    try:
        base_ds = json.loads(base.get("dataset_json") or "[]")
    except Exception:
        base_ds = []
    have = {int(x.get("id") or 0) for x in (snapshot or []) if isinstance(x, dict)}
    base_ids = [int(x.get("id") or 0) for x in base_ds if isinstance(x, dict)]
    return jsonify({
        "ok": True, "compared": True, "level": level,
        "factors": factors,
        "blockers": [f["key"] for f in blockers],
        "warnings": [f["key"] for f in warns],
        "pending": len(pending),
        "base_run_id": int(base.get("id") or 0),
        "base_datasets": [{"id": int(x.get("id") or 0), "name": x.get("name") or "",
                           "version": x.get("version") or "v1"}
                          for x in base_ds if isinstance(x, dict)],
        "base_datasets_missing": [i for i in base_ids if i and i not in have],
        "summary": "；".join("%s（%s）" % (f["label"], f["why"])
                            for f in (blockers or warns)[:4]),
    })


@bp.post("/api/experiments/<int:eid>/run")
def api_run(eid):
    exp = own_exp_or_404(eid, "run")
    blocked = _copilot_gate(exp, "run")
    if blocked:
        return jsonify({"error": blocked}), 409
    d = request.get_json(force=True)
    if not exp.get("code_json"):
        return jsonify({"error": "还没有代码，先执行「生成代码」"}), 400
    if exp.get("mode") == "copilot" and exp.get("checkpoint") == "run":
        db.update_experiment(eid, checkpoint="")
    host_id, host_err = _resolve_run_host(exp, d)
    if host_err:
        return jsonify({"error": host_err}), 400
    code = json.loads(exp["code_json"])
    # 把本地可能被手动改过的文件同步进 code 结构
    for f in code.get("files", []):
        try:
            f["content"] = workspace.read_file(eid, f["path"])
        except Exception:
            pass
    # F1：本次使用的数据版本（不传则不绑定）
    ds_ids = _ids_arg(d.get("dataset_ids"))
    # 续跑：只把断点路径传给启动命令（REKIT_PARAM_RESUME_FROM），不接管训练框架
    resume_ckpt = str(d.get("resume_ckpt") or "").strip()[:500]
    run_params = {"resume_from": resume_ckpt} if resume_ckpt else None
    # F22：全局并发闸门。带 queue=true 的请求超限时进队列；手动点运行直接提示，
    # 避免用户以为已经跑起来了。
    active, limit = db.active_run_count(), _max_active_runs()
    if active >= limit:
        if not d.get("queue"):
            return jsonify({"error": f"当前已有 {active} 个运行在跑（上限 {limit}），"
                                     f"稍后再试，或勾选「排队运行」"}), 409
        qid = db.enqueue_run(eid, host_id, ds_ids, g._auth_user["id"])
        return jsonify({"ok": True, "queued": True, "queue_id": qid,
                        "position": db.queue_position(qid), "max_active": limit})
    # A5：启动前预扣。预算为 0 的项目短路，行为与以前完全一致。
    project_id = int(exp.get("project_id") or 0)
    estimate, reservation = db.estimate_run_budget(eid, host_id), None
    if project_id:
        reservation = db.budget_reserve(project_id, estimate["amount"],
                                        note="run 启动预扣（实验 #%s）" % eid)
        if not reservation["ok"]:
            qid = db.enqueue_run(eid, host_id, ds_ids, g._auth_user["id"],
                                 state="blocked_budget")
            db.ex("UPDATE run_queue SET error=? WHERE id=?",
                  (reservation.get("reason") or "预算不足", qid))
            bus.note(eid, reservation.get("reason") or "本月预算不足，已挂起等待放行",
                     "warn", None)
            db.add_audit(eid, "run", "预算不足，未启动",
                         {"run_estimate": estimate, "budget": reservation,
                          "queue_id": qid}, decision="挂起")
            return jsonify({"ok": False, "blocked": "budget", "queue_id": qid,
                            "budget": reservation, "estimate": estimate}), 402
    prev = db.latest_run(eid)
    try:
        prev_ds = json.loads((prev or {}).get("dataset_json") or "[]")
    except Exception:
        prev_ds = []
    # T1：run 行 / 环境 / 代码快照 / 审计 / 事件 / 实验状态 一次事务写入。
    # 任一步失败整体回滚，不留「没有 git_sha 的 pending run」。
    run_id, seed, sha = None, None, ""
    snapshot = []
    try:
        run_id, seed, sha, snapshot = _create_run_row(eid, exp, host_id, code, ds_ids,
                                                      params=run_params)
    except Exception as e:
        msg = crypto.redact(f"启动运行失败：{e}")
        try:
            db.add_event(eid, None, msg, kind="error", level="error")
        except Exception:
            pass
        if reservation and reservation.get("reservation_id"):
            db.budget_cancel_reservation(reservation["reservation_id"])
        return jsonify({"error": msg}), 500
    if reservation and reservation.get("reservation_id"):
        db.budget_bind_run(reservation["reservation_id"], run_id)
    bus.status(eid, "running", run_id)
    try:
        data_drift.warn_on_start(eid, run_id)
    except Exception as e:
        log.warning("[data_drift] 检查失败：%s", crypto.redact(str(e)))
    if resume_ckpt:
        db.add_event(eid, run_id, f"续跑：从断点 {resume_ckpt} 继续", kind="stage")
    # A1：web 角色只入队，等执行器进程抢租约；all/默认角色保持进程内直接执行
    from core.execution import worker as executor
    delegated = executor.role() == "web"
    if delegated:
        bus.note(eid, "已入队，等待执行器接手", "info", run_id)
    else:
        webdeps.bg(eid, "run", lambda _eid, _rid=run_id, _hid=host_id, _code=code,
                   _seed=seed, _params=run_params:
                   _job_run(_eid, _rid, _hid, _code, _seed, _params))
    # F1：数据版本与上次不同就明确告诉前端（避免「换了数据却在对比旧结果」）
    changed = bool(prev_ds) and bool(snapshot) and prev_ds != snapshot
    return jsonify({"ok": True, "run_id": run_id, "git_sha": sha, "seed": seed,
                    "datasets": snapshot, "dataset_changed": changed,
                    "delegated": delegated,
                    "prev_datasets": prev_ds if changed else []})


_TERMINAL_RUN_STATUS = ("finished", "failed", "stopped", "lost", "cancelled", "canceled")


def _expand_matrix(matrix):
    """{"lr": ["1e-3","1e-4"], "seed": [1,2]} → 笛卡尔积。

    逐个键校验参数名（要能当环境变量）、单键最多 12 个取值，总量最多 24 组——
    复用已有的 `_expand_params`，避免两套笛卡尔积实现。
    """
    if not isinstance(matrix, dict) or not matrix:
        return []
    cleaned = {}
    for k, v in matrix.items():
        k = str(k or "").strip()
        if not re.fullmatch(r"[A-Za-z_][\w.\-]{0,30}", k):
            continue
        vals = v if isinstance(v, (list, tuple)) else [v]
        vals = [x for x in vals if str(x).strip() != ""][:12]
        if vals:
            cleaned[k] = vals
    if not cleaned:
        return []
    return _expand_params(cleaned)[:_MAX_BATCH]


def _wait_run(run_id, timeout=24 * 3600):
    """等子 run 跑完（批量串行）；超时就不再等，避免后台线程挂死。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        row = db.q1("SELECT status FROM runs WHERE id=?", (int(run_id),))
        if not row:
            return "missing"
        if (row["status"] or "") in _TERMINAL_RUN_STATUS:
            return row["status"]
        time.sleep(10)
    return "timeout"


def _batch_worker(eid, bid, host_id, combos, uid, code, ds_ids, exp):
    """串行跑完一组参数：一个结束再起下一个；单个失败只记事件，不中断整批。"""
    with config.as_user(uid):
        db.update_run_batch(bid, started=1)
    parent_sha = ""
    for idx, params in enumerate(combos, 1):
        try:
            with config.as_user(uid):
                run_id, seed, sha, _ = _create_run_row(
                    eid, exp, host_id, code, ds_ids, params=params,
                    batch_id=bid, code_sha=parent_sha)
                parent_sha = sha
                db.add_event(eid, run_id,
                             "批量 %d/%d 启动：%s" % (
                                 idx, len(combos),
                                 ", ".join("%s=%s" % (k, v) for k, v in params.items())),
                             kind="stage")
                ssh_runner.deploy_and_launch(run_id, host_id, eid, code,
                                             seed=seed, params=params)
            _wait_run(run_id)
        except Exception as e:
            msg = crypto.redact("批量 %d/%d 失败：%s" % (idx, len(combos), e))
            try:
                with config.as_user(uid):
                    db.add_event(eid, None, msg, kind="error", level="error")
            except Exception:
                pass
            continue
    with config.as_user(uid):
        db.update_run_batch(bid, started=2)
    bus.note(eid, "参数网格批量运行结束（共 %d 组）" % len(combos), "info", None)


# ---------------- N5 步骤流水线 ----------------

_PIPELINE_CANCELLED = 3


def _pipeline_save(bid, steps):
    db.update_run_batch(bid, steps_json=json.dumps(steps, ensure_ascii=False))


def _pipeline_step(steps, name):
    for s in steps:
        if s.get("name") == name:
            return s
    return {}


def _pipeline_queue_id(bid, index):
    row = db.q1("""SELECT id FROM run_queue WHERE batch_id=? AND step_index=?
                   ORDER BY id LIMIT 1""", (int(bid), int(index)))
    return int(row["id"]) if row else 0


def _pipeline_cancel_rest(bid, steps):
    """取消所有还没开始的步骤；已经跑着的那步不打断，由 run 自己的取消负责。"""
    for s in steps:
        if s.get("status") == pipeline_mod.PENDING:
            s.update(status=pipeline_mod.CANCELLED, error="流水线已取消",
                     finished_at=db.now())
            qid = _pipeline_queue_id(bid, s["index"])
            if qid:
                db.set_queue_state(qid, "cancelled", error="流水线已取消")
    _pipeline_save(bid, steps)
    db.cancel_queue_for_batch(bid)


def _pipeline_worker(eid, bid, host_id, steps, uid, code, ds_ids, exp):
    """按拓扑序串行跑步骤：依赖全部 done 才启动；任一步失败，下游标 skipped。"""
    with config.as_user(uid):
        # 别把「提交后立刻取消」的状态覆盖掉
        first = db.get_run_batch(bid, uid=uid) or {}
        if int(first.get("started") or 0) == _PIPELINE_CANCELLED:
            _pipeline_cancel_rest(bid, steps)
            return
        db.update_run_batch(bid, started=1)
    _pipeline_save(bid, steps)
    for step in steps:
        with config.as_user(uid):
            batch = db.get_run_batch(bid, uid=uid) or {}
        if int(batch.get("started") or 0) == _PIPELINE_CANCELLED:
            with config.as_user(uid):
                _pipeline_cancel_rest(bid, steps)
            return

        blockers = []
        for dep in step.get("depends_on") or []:
            st = str(_pipeline_step(steps, dep).get("status") or "")
            if st != pipeline_mod.DONE:
                blockers.append("%s（%s）" % (dep, st or "未执行"))
        if blockers:
            step.update(status=pipeline_mod.SKIPPED,
                        error="因 %s 未完成，未执行" % "、".join(blockers),
                        finished_at=db.now())
            with config.as_user(uid):
                _pipeline_save(bid, steps)
                qid = _pipeline_queue_id(bid, step["index"])
                if qid:
                    db.set_queue_state(qid, "skipped", error=step["error"])
                db.add_event(eid, None,
                             "流水线步骤「%s」跳过：%s" % (step["name"], step["error"]),
                             kind="stage", level="warning")
            continue

        step.update(status=pipeline_mod.RUNNING, error="", started_at=db.now())
        with config.as_user(uid):
            _pipeline_save(bid, steps)
            qid = _pipeline_queue_id(bid, step["index"])
            if qid:
                db.set_queue_state(qid, "running")
        run_id, status, err = 0, "failed", ""
        try:
            with config.as_user(uid):
                step_code = dict(code)
                step_code["entry"] = step.get("entry") or pipeline_mod.DEFAULT_ENTRY
                run_id, seed, _sha, _ = _create_run_row(
                    eid, exp, host_id, step_code, ds_ids,
                    params={"step": step["name"]}, batch_id=bid)
                db.add_event(eid, run_id,
                             "流水线 %d/%d 启动：%s（%s）" % (
                                 step["index"] + 1, len(steps),
                                 step["name"], step_code["entry"]),
                             kind="stage")
                ssh_runner.deploy_and_launch(run_id, host_id, eid, step_code,
                                             seed=seed,
                                             params={"step": step["name"]})
            status = _wait_run(run_id)
        except Exception as e:
            status = "failed"
            err = crypto.redact(str(e))
        if status != "finished":
            row = db.get_run(run_id) or {}
            code_txt = row.get("exit_code")
            if not err:
                err = ("退出码 %s，步骤失败" % code_txt) if code_txt not in (None, "", 0) \
                    else "运行结束状态：%s" % status
        with config.as_user(uid):
            step.update(status=pipeline_mod.DONE if status == "finished"
                        else pipeline_mod.FAILED,
                        run_id=run_id, error="" if status == "finished" else err,
                        finished_at=db.now())
            _pipeline_save(bid, steps)
            if qid:
                db.set_queue_state(qid, "done" if status == "finished" else "failed",
                                   error="" if status == "finished" else err,
                                   run_id=run_id or None)
            if status != "finished":
                db.add_event(eid, run_id or None,
                             "流水线步骤「%s」失败：%s" % (step["name"], err),
                             kind="error", level="error")
        if status != "finished":
            continue      # 继续遍历，下游会因依赖未 done 而 skipped
    with config.as_user(uid):
        db.update_run_batch(bid, started=2)
    bus.note(eid, "步骤流水线结束（共 %d 步）" % len(steps), "info", None)


@bp.post("/api/experiments/<int:eid>/pipelines")
def api_pipeline_create(eid):
    """提交一条步骤流水线；校验失败一律 400，不建批次、不入队。"""
    exp = own_exp_or_404(eid, "run")
    blocked = _copilot_gate(exp, "run")
    if blocked:
        return jsonify({"error": blocked}), 409
    d = request.get_json(force=True) or {}
    try:
        steps = pipeline_mod.normalize(d.get("steps"))
    except pipeline_mod.PipelineError as e:
        return jsonify({"error": str(e)}), 400
    if not exp.get("code_json"):
        return jsonify({"error": "还没有代码，先执行「生成代码」"}), 400
    host_id, host_err = _resolve_run_host(exp, d)
    if host_err:
        return jsonify({"error": host_err}), 400
    code = json.loads(exp["code_json"])
    files = {f.get("path") for f in code.get("files", [])}
    missing = [s["entry"] for s in steps if s["entry"] not in files]
    if missing:
        return jsonify({"error": "入口文件不在代码里：%s" % "、".join(sorted(set(missing)))}), 400
    for f in code.get("files", []):
        try:
            f["content"] = workspace.read_file(eid, f["path"])
        except Exception:
            pass
    uid = g._auth_user["id"]
    ds_ids = _ids_arg(d.get("dataset_ids"))
    bid = db.create_run_batch(eid, host_id, {}, len(steps),
                              note=d.get("note") or "", uid=uid,
                              kind="pipeline", steps=steps)
    if not bid:
        return jsonify({"error": "创建流水线失败"}), 500
    for s in steps:
        qid = db.enqueue_run(eid, host_id, ds_ids, uid=uid)
        db.queue_bind_batch(qid, bid, s["index"])
    threading.Thread(target=_pipeline_worker,
                     args=(eid, bid, host_id, steps, uid, code, ds_ids, dict(exp)),
                     daemon=True).start()
    return jsonify({"ok": True, "batch_id": bid, "total": len(steps),
                    "steps": steps})


@bp.post("/api/experiments/<int:eid>/batches/<int:bid>/cancel")
def api_batch_cancel(eid, bid):
    """取消整条流水线：未开始的步骤全 cancelled，不残留 queued。"""
    own_exp_or_404(eid, "run")
    batch = db.get_run_batch(bid)
    if not batch or int(batch["experiment_id"]) != int(eid):
        return jsonify({"error": "批次不存在"}), 404
    if str(batch.get("kind") or "matrix") != "pipeline":
        return jsonify({"error": "只有流水线支持整体取消；参数矩阵请逐个取消 run"}), 400
    steps = batch.get("steps") or []
    db.update_run_batch(bid, started=_PIPELINE_CANCELLED)
    for s in steps:
        if s.get("status") == pipeline_mod.PENDING:
            s.update(status=pipeline_mod.CANCELLED, error="流水线已取消",
                     finished_at=db.now())
            qid = _pipeline_queue_id(bid, s["index"])
            if qid:
                db.set_queue_state(qid, "cancelled", error="流水线已取消")
    _pipeline_save(bid, steps)
    n = db.cancel_queue_for_batch(bid)
    db.add_audit(eid, "batch", "取消流水线",
                 {"batch_id": int(bid), "cancelled_steps": n},
                 decision="取消流水线")
    return jsonify({"ok": True, "cancelled": n,
                    "steps": steps})


@bp.post("/api/experiments/<int:eid>/batches")
def api_batch_create(eid):
    exp = own_exp_or_404(eid, "run")
    blocked = _copilot_gate(exp, "run")
    if blocked:
        return jsonify({"error": blocked}), 409
    d = request.get_json(force=True) or {}
    if not exp.get("code_json"):
        return jsonify({"error": "还没有代码，先执行「生成代码」"}), 400
    # 网格批量也跟随实验的执行位置——本地实验批量跑不用再挑主机
    host_id, host_err = _resolve_run_host(exp, d)
    if host_err:
        return jsonify({"error": host_err}), 400
    combos = _expand_matrix(d.get("matrix"))
    if not combos:
        return jsonify({"error": "参数矩阵为空，示例：{\"lr\": [\"1e-3\",\"1e-4\"]}"}), 400
    if len(combos) > _MAX_BATCH:
        return jsonify({"error": "一次最多 %d 组参数" % _MAX_BATCH}), 400
    code = json.loads(exp["code_json"])
    for f in code.get("files", []):
        try:
            f["content"] = workspace.read_file(eid, f["path"])
        except Exception:
            pass
    ds_ids = _ids_arg(d.get("dataset_ids"))
    batch_id = db.create_run_batch(eid, host_id, d.get("matrix") or {},
                                   len(combos), note=d.get("note") or "")
    if not batch_id:
        return jsonify({"error": "创建批量任务失败"}), 500
    uid = g._auth_user["id"]
    threading.Thread(target=_batch_worker,
                     args=(eid, batch_id, host_id, combos, uid, code, ds_ids, dict(exp)),
                     daemon=True).start()
    return jsonify({"ok": True, "batch_id": batch_id, "total": len(combos)})


@bp.get("/api/experiments/<int:eid>/batches")
def api_batch_list(eid):
    own_exp_or_404(eid, "read")
    return jsonify({"items": db.list_run_batches(eid)})


@bp.get("/api/experiments/<int:eid>/batches/<int:bid>")
def api_batch_detail(eid, bid):
    own_exp_or_404(eid, "read")
    batch = db.get_run_batch(bid)
    if not batch or int(batch["experiment_id"]) != int(eid):
        return jsonify({"error": "批量任务不存在"}), 404
    runs = db.batch_runs(bid)
    metric_names = []
    for r in runs:
        for name in (r.get("metrics") or {}):
            if name not in metric_names:
                metric_names.append(name)
    done = [r for r in runs if (r.get("status") or "") in _TERMINAL_RUN_STATUS]
    ok = [r for r in runs if r.get("status") == "finished"]
    out = {"batch": batch, "runs": runs, "metrics": metric_names[:12],
           "progress": {"done": len(done), "ok": len(ok),
                        "total": int(batch.get("total") or 0)}}
    steps = batch.get("steps") or []
    if steps:
        # N5：时间线按步骤分组——步骤名 + 状态 + 耗时，前端直接渲染
        out["steps"] = [dict(s, duration=pipeline_mod.duration(s)) for s in steps]
        out["step_counts"] = pipeline_mod.status_counts(steps)
    # A5：成本归因 —— 每组花费 + 参数组合；给了 metric 时还算「每提升 1 点花多少」
    metric = str(request.args.get("metric") or "").strip()
    if metric and metric not in metric_names:
        metric = ""
    out["cost"] = db.batch_cost(bid, metric=metric)
    return jsonify(out)


@bp.get("/api/runs/<int:rid>/diff")
def api_run_diff(rid):
    """查看某次运行对应的代码快照相对上一次运行的 diff。"""
    run = own_run_or_404(rid)
    if not run.get("git_sha"):
        return jsonify({"error": "这次运行没有锁定 git 代码快照"}), 400
    base_sha = ""
    base_run_id = request.args.get("base_run_id", type=int)
    if base_run_id:
        base_run = own_run_or_404(base_run_id)
        if base_run["experiment_id"] != run["experiment_id"]:
            return jsonify({"error": "对比的运行不属于同一实验"}), 400
        base_sha = base_run.get("git_sha") or ""
    else:
        for item in db.list_runs(run["experiment_id"]):
            if item["id"] < rid and item.get("git_sha"):
                base_sha = item["git_sha"]
                break
    try:
        patch = gitlineage.diff(run["experiment_id"], base_sha, run["git_sha"])
    except Exception as e:
        return jsonify({"error": crypto.redact(str(e))}), 500
    return jsonify({"base": base_sha, "target": run["git_sha"],
                    "patch": patch or "无代码变更"})


@bp.get("/api/runs/<int:rid>/attribution")
def api_run_attribution(rid):
    """N6：这次和上一次相比，数据 / 代码 / 超参分别哪里变了（只做客观对比）。"""
    run = own_run_or_404(rid)
    base_id = request.args.get("base", type=int)
    if base_id:
        base_run = own_run_or_404(base_id)
        if base_run["experiment_id"] != run["experiment_id"]:
            return jsonify({"error": "对比的运行不属于同一实验"}), 400
    from core.analysis import attribution
    out = attribution.build(run["experiment_id"], rid, base_id=base_id,
                            uid=g._auth_user["id"])
    return jsonify(out)


@bp.post("/api/runs/<int:rid>/restore")
def api_run_restore(rid):
    """把某次运行的代码快照恢复到当前实验工作区。"""
    run = own_run_or_404(rid, "write")
    if not run.get("git_sha"):
        return jsonify({"error": "这次运行没有锁定 git 代码快照"}), 400
    eid = run["experiment_id"]
    try:
        code = gitlineage.code_at(eid, run["git_sha"])
        gitlineage.restore(eid, run["git_sha"])
        workspace.write_files(eid, code)
        new_sha = gitlineage.commit_snapshot(eid, code, None,
                                             message=f"restore from run #{rid}")
        with db.transaction():
            db.update_experiment(eid, code_json=json.dumps(code, ensure_ascii=False),
                                 status="coded", updated_at=db.now())
            db.add_event(eid, rid, f"已从 run #{rid} 恢复代码快照", kind="stage")
    except Exception as e:
        return jsonify({"error": crypto.redact(str(e))}), 500
    return jsonify({"ok": True, "sha": new_sha, "files": len(code.get("files", []))})


@bp.post("/api/runs/<int:rid>/fork")
def api_run_fork(rid):
    """从某次运行的代码快照派生一个新实验，保留 git 谱系。"""
    run = own_run_or_404(rid)
    if not run.get("git_sha"):
        return jsonify({"error": "这次运行没有锁定 git 代码快照"}), 400
    eid = run["experiment_id"]
    exp = db.get_experiment(eid)
    d = request.get_json(silent=True) or {}
    title = str(d.get("title") or "").strip() or f"{exp['title']} · fork"
    new_eid = None
    try:
        # T1：新实验行、代码快照、谱系字段、事件一次事务写入
        with db.transaction():
            new_eid = db.create_experiment(title, exp["innovation"])
            gitlineage.clone_for_fork(eid, new_eid, run["git_sha"], rid)
            code = gitlineage.code_at(new_eid, run["git_sha"])
            db.update_experiment(
                new_eid, plan_json=exp.get("plan_json") or "",
                code_json=json.dumps(code, ensure_ascii=False), status="coded",
                forked_from_experiment_id=eid, forked_from_run_id=rid,
                updated_at=db.now())
            db.add_event(new_eid, None, f"从实验 #{eid} 的 run #{rid} 派生", kind="stage")
    except Exception as e:
        if new_eid:
            workspace.cleanup(new_eid)
            try:
                db.delete_experiment(new_eid)
            except Exception:
                pass
        return jsonify({"error": crypto.redact(str(e))}), 500
    return jsonify({"ok": True, "id": new_eid, "title": title})


@bp.post("/api/runs/<int:rid>/summarize")
def api_summarize(rid):
    run = own_run_or_404(rid, "write")
    try:
        s = summarizer.summarize(rid, run["experiment_id"], force=True)
        return jsonify(s)
    except Exception as e:
        return jsonify({"error": crypto.redact(str(e))}), 500


@bp.post("/api/runs/<int:rid>/stop")
def api_stop(rid):
    run = own_run_or_404(rid, "run")
    host = db.get_host(run["host_id"], include_secrets=True)
    if not host:
        abort(404)
    try:
        client = ssh_runner.connect(host)
        ssh_runner.run(client, f"cd {run['remote_dir']} && [ -f .run.pid ] && kill $(cat .run.pid) || true")
        client.close()
        db.update_run(rid, status="stopped", finished_at=db.now())
        # A5：停止也走结算（监控线程收到终态前可能已结算，这里幂等跳过）
        try:
            db.settle_run_budget(rid, note="手动停止结算")
        except Exception:
            pass
        bus.note(run["experiment_id"], "已发送停止信号", "warn", rid)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": crypto.redact(str(e))}), 500


@bp.get("/api/runs/<int:rid>/log")
def api_run_log(rid):
    """T-06：日志尾随，按字节 offset 增量读取远端 run.log。"""
    u = auth.current_user()
    run = db.get_run(rid, u["id"])
    if not run:
        return jsonify({"ok": False, "error": "运行记录不存在或无权限"}), 404
    own_host_or_404(run["host_id"])
    name = request.args.get("name") or "run.log"
    if not re.fullmatch(r"[\w.\-]{1,64}", name):
        return jsonify({"ok": False, "error": "日志文件名不合法"}), 400
    offset = max(0, request.args.get("offset", type=int) or 0)
    host = db.get_host(run["host_id"], include_secrets=True)
    try:
        text, new_offset, size, exists = ssh_runner.tail_log(
            host, run.get("remote_dir") or "", name, offset)
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)
    return jsonify({
        "ok": True, "text": text, "offset": new_offset, "size": size, "exists": exists,
        "run": {"id": run["id"], "status": run["status"], "experiment_id": run["experiment_id"],
                "remote_dir": run.get("remote_dir") or ""},
    })


@bp.get("/api/runs/<int:rid>/repro")
def api_run_repro(rid):
    run = db.q1("SELECT * FROM runs WHERE id=?", (int(rid),))
    if not run:
        return _fail("运行记录不存在", 404)
    exp = own_exp_or_404(run["experiment_id"], "read")
    from core.integration import repro
    env_text = run["env_json"] or ""
    try:
        env = json.loads(run["env_json"] or "{}")
        if isinstance(env, dict):
            env_text = "\n".join(f"{k}: {v}" for k, v in env.items())
    except Exception:
        pass
    blob = repro.build_zip(run, exp, env_text=env_text)
    limit = int((config.load_config().get("repro") or {}).get("max_bytes") or 20 * 1024 * 1024)
    if len(blob) > limit:
        return _fail("复现包过大（%s），请先清理工作区大文件" % _fmt_size(len(blob)), 413)
    db.add_audit(exp["id"], "repro", "导出复现包",
                 {"run_id": rid, "bytes": len(blob)}, decision="已导出", run_id=rid)
    return Response(blob, mimetype="application/zip", headers={
        "Content-Disposition": 'attachment; filename="%s"' % repro.bundle_name(run, exp)})


@bp.post("/api/batch/share")
def api_batch_share():
    d = request.get_json(force=True) or {}
    ids = _ids_arg(d.get("ids"))
    if not ids:
        return _fail("请提供实验 id", 400)
    metric = str(d.get("metric") or "").strip()
    direction = "min" if d.get("direction") == "min" else "max"
    if not metric:
        return _fail("请指定对比指标", 400)
    rows = []
    for eid in ids:
        exp = own_exp_or_404(eid, "read")
        s = (stats_mod.experiment_stats(eid).get("metrics") or {}).get(metric) or {}
        val = s.get("mean")
        if val is None:
            continue
        params = json.loads(exp.get("plan_json") or "{}").get("parameter_grid") or {}
        rows.append({"id": eid, "title": exp["title"], "value": float(val),
                     "n": s.get("n"), "params": params})
    if not rows:
        return _fail("所选实验还没有 %s 的可用结果" % metric, 400)
    rows.sort(key=lambda r: r["value"], reverse=(direction == "max"))
    best = rows[0]
    param_text = "，".join(f"{k}={v}" for k, v in (best["params"] or {}).items()) or "无显式参数"
    text = ("扫描完成：%d 组，按 %s 取%s最优 → 「%s」%s = %.4g（n=%s）。%s" % (
        len(rows), metric, "最大" if direction == "max" else "最小",
        best["title"], metric, best["value"], best["n"] or "?", param_text))
    try:
        kaka._broadcast_for_exp(ids[0], "batch_result", text, uid=g._auth_user["id"])
    except Exception:
        pass
    db.add_audit(ids[0], "batch", "播报扫描结果",
                 {"best": best, "metric": metric, "rows": len(rows)}, decision="已播报")
    return jsonify({"ok": True, "best": best, "text": text, "rows": rows})


@bp.get("/api/runs/<int:rid>/conclusions")
def api_run_conclusions(rid):
    run = db.q1("SELECT id, experiment_id FROM runs WHERE id=?", (int(rid),))
    if not run:
        return _fail("运行记录不存在", 404)
    own_exp_or_404(run["experiment_id"], "read")
    return jsonify({"count": db.conclusion_ref_count(rid),
                    "items": db.conclusions_referencing_run(rid)})
