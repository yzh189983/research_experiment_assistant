"""运行与监控路由：/api/experiments/<eid>/run、/api/runs/*、参数网格批量。

从 app.py 拆出的第二批。本模块独占运行装配逻辑（选主机 → 建 run 行 → 交给后台线程），
公共依赖一律走 web.deps，不 import app。
"""
import json
import os
import random
import re
import shlex
import threading
import time

from flask import Blueprint, Response, abort, g, jsonify, request

import config
from core import (auth, bus, crypto, db, gitlineage, kaka, ssh_runner,
                  stats as stats_mod, summarizer, workspace)
from core.analysis import comparability, hpo as hpo_mod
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
                    code_sha=None, purpose="full"):
    """建 run 行 + 锁代码快照 + 数据版本 + 审计 + 事件，一次事务写完。

    返回 (run_id, seed, sha, snapshot)。批量运行里第一个子 run 提交快照，
    后续子 run 复用同一个 sha，避免同一份代码刷出 N 个空 commit。
    """
    run_id, seed, sha, snapshot = None, None, "", []
    with db.transaction():
        run_id = db.create_run(eid, host_id, remote_dir="",
                               local_dir=workspace.exp_dir(eid),
                               batch_id=batch_id, params=params, purpose=purpose)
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
                     decision=("试跑" if purpose == "smoke" else
                               ("批量运行" if batch_id else "开始运行")), run_id=run_id)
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



def queue_window_start(window, now_ts=None):
    """G6：把「22:00–08:00」这类时间窗换算成最早可启动时间；在窗内返回 0。

    只决定何时允许开始，不杀正在跑的长任务。
    """
    from datetime import datetime, timedelta
    if isinstance(window, str):
        try:
            window = json.loads(window)
        except Exception:
            window = None
    if not isinstance(window, dict):
        return 0.0
    start_text = str(window.get("start") or "").strip()
    if not start_text:
        return 0.0
    try:
        sh, sm = [int(x) for x in start_text.split(":")[:2]]
    except (TypeError, ValueError):
        return 0.0
    now_ts = time.time() if now_ts is None else float(now_ts)
    now_dt = datetime.fromtimestamp(now_ts)
    start_dt = now_dt.replace(hour=sh, minute=sm, second=0, microsecond=0)
    end_text = str(window.get("end") or "").strip()
    if end_text:
        try:
            eh, em = [int(x) for x in end_text.split(":")[:2]]
            end_dt = now_dt.replace(hour=eh, minute=em, second=0, microsecond=0)
            if end_dt <= start_dt:
                end_dt += timedelta(days=1)
            if start_dt <= now_dt < end_dt:
                return 0.0
        except (TypeError, ValueError):
            pass
    if now_dt < start_dt:
        return start_dt.timestamp()
    # 已经开始过：有结束时间说明在窗外，等明天同一窗口；没有结束时间视为明天
    return (start_dt + timedelta(days=1)).timestamp()


def _queue_opts(payload):
    """G6：解析提交表单里的优先级 / 时间窗 / 最早期望时间。"""
    d = payload or {}
    try:
        priority = max(-1, min(1, int(d.get("priority") or 0)))
    except (TypeError, ValueError):
        priority = 0
    try:
        not_before = max(0.0, float(d.get("not_before") or 0))
    except (TypeError, ValueError):
        not_before = 0.0
    window = d.get("window")
    if window is not None and not not_before:
        not_before = queue_window_start(window)
    try:
        deadline = max(0.0, float(d.get("deadline") or 0))
    except (TypeError, ValueError):
        deadline = 0.0
    return {"priority": priority, "not_before": not_before,
            "deadline": deadline, "window": window}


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


@bp.post("/api/experiments/<int:eid>/envcheck")
def api_envcheck(eid):
    """E5：开跑前环境体检。只读，不写审计、不建 run。"""
    exp = own_exp_or_404(eid, "write")
    d = request.get_json(silent=True) or {}
    host_id, host_err = _resolve_run_host(exp, d)
    if host_err:
        return jsonify({"error": host_err}), 400
    from core.execution import envcheck
    try:
        result = envcheck.run(
            eid, host_id,
            dataset_ids=_ids_arg(d.get("dataset_ids")),
            params={"gpu_gb": d.get("gpu_gb"), "disk_gb": d.get("disk_gb"),
                    "ports": d.get("ports") or []},
            force=bool(d.get("refresh")),
            uid=g._auth_user["id"])
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 404
    except Exception as exc:
        log.warning("[envcheck] 体检异常：%s", crypto.redact(str(exc)))
        return jsonify({
            "ok": False, "cached": False, "checks": [{
                "key": "host", "label": "体检", "status": "fail",
                "detail": "体检自身异常：%s" % crypto.redact(str(exc)),
                "fix": "可稍后重试；这不是实验代码的问题"}],
            "summary": "体检自身异常，未阻塞任何操作"}), 200
    return jsonify(result)


def _active_smoke_run(eid):
    row = db.q1("""SELECT id FROM runs WHERE experiment_id=? AND purpose='smoke'
                   AND status IN ('pending','uploading','setup','running')
                   ORDER BY id DESC LIMIT 1""", (int(eid),))
    return int((row or {}).get("id") or 0)


def _start_smoke(eid, exp, host_id, d):
    """H3：开跑前试跑。代码没写 REKIT_SMOKE 契约时只做静态检查，不建 run。"""
    from core.execution import smoke as smoke_mod
    try:
        code = json.loads(exp["code_json"])
    except Exception:
        return jsonify({"error": "实验代码结构异常，请重新生成代码"}), 400
    for f in code.get("files", []):
        try:
            text = workspace.read_file(eid, f["path"])
            if text:
                f["content"] = text
        except Exception:
            pass
    if not smoke_mod.supports_smoke(code):
        result = smoke_mod.static_check(
            eid, code, host_id=host_id,
            dataset_ids=_ids_arg(d.get("dataset_ids")),
            uid=g._auth_user["id"])
        db.add_audit(eid, "run", "试跑：代码不支持 REKIT_SMOKE，仅静态检查",
                     {"mode": "static", "ok": result.get("ok"),
                      "failed_items": [i.get("key") for i in result.get("failed_items") or []]},
                     decision="仅静态检查")
        return jsonify({"ok": bool(result.get("ok")), "purpose": "smoke",
                        "run_id": 0, "static_only": True, "smoke": result,
                        "message": result.get("note")})
    running = _active_smoke_run(eid)
    if running:
        return jsonify({"error": "这个实验已有试跑在跑（run #%s），等它结束再试" % running,
                        "run_id": running}), 409
    # 试跑同样占并发槽；并发满时可排队
    active, limit = db.active_run_count(), _max_active_runs()
    if active >= limit:
        if not d.get("queue"):
            return jsonify({"error": f"当前已有 {active} 个运行在跑（上限 {limit}），"
                                     f"稍后再试，或勾选「排队运行」"}), 409
        qid = db.enqueue_run(eid, host_id, _ids_arg(d.get("dataset_ids")),
                             g._auth_user["id"], purpose="smoke", **_queue_opts(d))
        return jsonify({"ok": True, "purpose": "smoke", "queued": True,
                        "queue_id": qid, "position": db.queue_position(qid),
                        "max_active": limit})
    project_id = int(exp.get("project_id") or 0)
    estimate = db.estimate_run_budget(eid, host_id)
    smoke_amount = round(float(estimate.get("amount") or 0) * smoke_mod.SMOKE_BUDGET_RATIO, 4)
    reservation = None
    if project_id and smoke_amount > 0:
        reservation = db.budget_reserve(
            project_id, smoke_amount,
            note="试跑预扣（实验 #%s，正式预估的 1/10）" % eid)
        if not reservation.get("ok"):
            return jsonify({"ok": False, "blocked": "budget",
                            "budget": reservation, "estimate": estimate}), 402
    try:
        run_id, seed, sha, snapshot = _create_run_row(
            eid, exp, host_id, code, _ids_arg(d.get("dataset_ids")),
            purpose="smoke")
    except Exception as exc:
        if reservation and reservation.get("reservation_id"):
            db.budget_cancel_reservation(reservation["reservation_id"])
        return jsonify({"error": crypto.redact("启动试跑失败：%s" % exc)}), 500
    if reservation and reservation.get("reservation_id"):
        db.budget_bind_run(reservation["reservation_id"], run_id)
    bus.status(eid, "running", run_id)
    from core.execution import worker as executor
    delegated = executor.role() == "web"
    if delegated:
        bus.note(eid, "试跑已入队，等待执行器接手", "info", run_id)
    else:
        webdeps.bg(eid, "run", lambda _eid, _rid=run_id, _hid=host_id, _code=code,
                   _seed=seed: _job_run(_eid, _rid, _hid, _code, _seed,
                                        purpose="smoke"))
    return jsonify({"ok": True, "purpose": "smoke", "run_id": run_id,
                    "git_sha": sha, "seed": seed, "datasets": snapshot,
                    "delegated": delegated,
                    "timeout_sec": smoke_mod.SMOKE_TIMEOUT_SEC,
                    "note": "试跑只验证能启动，不验证效果"})


@bp.get("/api/runs/<int:rid>/smoke")
def api_run_smoke(rid):
    """H3：试跑结论（静态检查不建 run，所以这里只查真实试跑）。"""
    run = own_run_or_404(rid, "read")
    from core.execution import smoke as smoke_mod
    data = smoke_mod.load_result(dict(run))
    tail = []
    try:
        tail = json.loads(run.get("smoke_json") or "{}").get("log_tail") or []
    except Exception:
        tail = []
    return jsonify({
        "run_id": int(rid),
        "purpose": run.get("purpose") or "full",
        "status": run.get("status"),
        "exit_code": run.get("exit_code"),
        "result": data,
        "log_tail": tail if isinstance(tail, list) else [],
    })


@bp.get("/api/experiments/<int:eid>/smoke")
def api_exp_smoke(eid):
    """H3：最近一次试跑 + 是否支持试跑契约 + 项目开关。"""
    exp = own_exp_or_404(eid, "read")
    from core.execution import smoke as smoke_mod
    try:
        code = json.loads(exp.get("code_json") or "{}")
    except Exception:
        code = {}
    run = db.latest_smoke_run(eid)
    last = smoke_mod.last_passed(eid)
    return jsonify({
        "supports": smoke_mod.supports_smoke(code),
        "has_code": bool((code or {}).get("files")),
        "require_smoke": smoke_mod.requires_smoke(exp.get("project_id") or 0),
        "last_passed_at": (last or {}).get("finished_at") or 0,
        "run": ({"id": run.get("id"), "status": run.get("status"),
                 "purpose": run.get("purpose"),
                 "finished_at": run.get("finished_at"),
                 "smoke_json": run.get("smoke_json") or ""} if run else None),
        "timeout_sec": smoke_mod.SMOKE_TIMEOUT_SEC,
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
    # H3：purpose=smoke 走试跑；老客户端不带这个字段时行为完全不变
    purpose = "smoke" if str(d.get("purpose") or "").lower() == "smoke" else "full"
    if purpose == "smoke":
        return _start_smoke(eid, exp, host_id, d)
    # E5：调用方显式要求先体检时，fail 项阻塞启动（可 force 跳过并写审计）；
    # 不带 envcheck 参数的旧客户端行为完全不变。
    if d.get("envcheck") or d.get("skip_envcheck"):
        from core.execution import envcheck
        result = envcheck.run(
            eid, host_id, dataset_ids=_ids_arg(d.get("dataset_ids")),
            params={"gpu_gb": d.get("gpu_gb"), "disk_gb": d.get("disk_gb"),
                    "ports": d.get("ports") or []},
            uid=g._auth_user["id"])
        if not result.get("ok"):
            if not d.get("force"):
                return jsonify({"error": "环境体检未通过，先处理阻塞项或强制跳过",
                                "envcheck": result}), 409
            db.add_audit(eid, "run", "强制跳过未通过的环境体检",
                         {"envcheck": result}, decision="强制继续")
    # H3：项目开了「正式运行前必须试跑」时，要求最近一次试跑通过且代码没再改过
    from core.execution import smoke as smoke_mod
    if smoke_mod.requires_smoke(exp.get("project_id") or 0):
        last = smoke_mod.last_passed(eid)
        newest = workspace.newest_mtime(eid)
        if not last or float(last.get("finished_at") or 0) < newest - 1:
            db.add_audit(eid, "run", "正式运行被拦下：项目要求先试跑",
                         {"last_smoke": (last or {}).get("id") or 0,
                          "code_mtime": newest}, decision="未启动")
            return jsonify({"ok": False, "blocked": "smoke_required",
                            "error": "本项目要求正式运行前先通过试跑（最近一次试跑通过后代码又改过，"
                                     "请重新试跑）", "need_smoke": True}), 409
    code = json.loads(exp["code_json"])
    # 把本地可能被手动改过的文件同步进 code 结构（读不到就保留 code_json 里的内容）
    for f in code.get("files", []):
        try:
            text = workspace.read_file(eid, f["path"])
            if text:
                f["content"] = text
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
        qid = db.enqueue_run(eid, host_id, ds_ids, g._auth_user["id"],
                             **_queue_opts(d))
        return jsonify({"ok": True, "queued": True, "queue_id": qid,
                        "position": db.queue_position(qid), "max_active": limit,
                        "priority": _queue_opts(d)["priority"]})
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
    run_deadline = _parse_deadline(d.get("deadline_at"))
    if run_deadline > time.time():
        db.ex("UPDATE runs SET deadline_at=? WHERE id=?", (run_deadline, run_id))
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
# G1：HPO 默认 12 个 trial，最多 24 个（与矩阵批次的组数上限一致）
_HPO_DEFAULT_TRIALS = hpo_mod.DEFAULT_MAX_TRIALS
_HPO_MAX_TRIALS = hpo_mod.MAX_TRIALS


def _batch_started(bid):
    row = db.q1("SELECT started FROM run_batches WHERE id=?", (int(bid),))
    return int((row or {}).get("started") or 0)


def _batch_cancelled(bid):
    return _batch_started(bid) == _PIPELINE_CANCELLED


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


def _batch_worker(eid, bid, host_id, combos, uid, code, ds_ids, exp, not_before=0):
    """串行跑完一组参数：一个结束再起下一个；单个失败只记事件，不中断整批。"""
    with config.as_user(uid):
        # 已被取消的批次不要再改回「运行中」
        if not _batch_cancelled(bid):
            db.update_run_batch(bid, started=1)
    # G6：矩阵批次也可以按时间窗等一会儿再开始（可取消）
    while not_before and time.time() < float(not_before):
        if _batch_cancelled(bid):
            return
        time.sleep(min(30, max(1, float(not_before) - time.time())))
    parent_sha = ""
    for idx, params in enumerate(combos, 1):
        # G1：矩阵批次也支持整体取消——取消后不再起新的组合（正在跑的不打断）
        if _batch_cancelled(bid):
            break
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
        if not _batch_cancelled(bid):
            db.update_run_batch(bid, started=2)
    bus.note(eid, "参数网格批量运行结束（共 %d 组）" % len(combos), "info", None)


# ---------------- G1 自适应参数搜索（HPO） ----------------

def _read_trial_objective(run_id, metric):
    metric = str(metric or "").strip()
    if not metric:
        return None
    row = db.q1("SELECT value FROM metrics WHERE run_id=? AND name=? "
                "ORDER BY id DESC LIMIT 1", (int(run_id), metric))
    try:
        return float(row["value"])
    except (TypeError, ValueError):
        return None


def _stop_run_for_prune(run_id):
    """剪枝走与手动「停止」同一条 kill 通道：发停止信号 + 记终态 + 结算预算。"""
    run = db.get_run(run_id)
    if not run:
        return
    try:
        host = db.get_host(run["host_id"], include_secrets=True)
        if host:
            client = ssh_runner.connect(host)
            try:
                if str(host.get("scheduler") or "").lower() == "slurm":
                    from core.execution import slurm as slurm_mod
                    slurm_mod.cancel(client, slurm_mod.job_id_of(run))
                else:
                    ssh_runner.run(
                        client, "cd %s && [ -f .run.pid ] && "
                                "kill $(cat .run.pid) || true"
                                % shlex.quote(run.get("remote_dir") or ""))
            finally:
                client.close()
    except Exception as e:
        log.warning("[hpo] 剪枝停止 run=%s 失败：%s", run_id, crypto.redact(str(e)))
    try:
        db.update_run(run_id, status="stopped", finished_at=db.now())
        db.settle_run_budget(run_id, note="HPO 剪枝结算")
    except Exception as e:
        log.warning("[hpo] 剪枝结算 run=%s 失败：%s", run_id, crypto.redact(str(e)))


def _wait_trial(run_id, rules, objective, uid, poll=10, timeout=24 * 3600):
    """等一个 trial 结束；期间按剪枝规则轮询指标，命中就停进程并标 pruned。"""
    from core.analysis import guard as guard_mod
    metric = str((objective or {}).get("metric") or "")
    t0 = time.time()
    while time.time() - t0 < timeout:
        with config.as_user(uid):
            row = db.q1("SELECT status FROM runs WHERE id=?", (int(run_id),))
            if not row:
                return {"status": "missing", "objective": None}
            status = str(row["status"] or "")
            if status in _TERMINAL_RUN_STATUS:
                return {"status": status,
                        "objective": _read_trial_objective(run_id, metric)}
            for rule in rules or []:
                name = str(rule.get("metric") or "").strip()
                if not name:
                    continue
                pts = db.q("SELECT step, value FROM metrics WHERE run_id=? AND name=? "
                           "ORDER BY id", (int(run_id), name))
                if not pts:
                    continue
                res = guard_mod.check_rules(
                    [rule], [(r["step"], r["value"]) for r in pts])
                if res.get("triggered"):
                    reason = res.get("reason") or "触发剪枝规则"
                    _stop_run_for_prune(run_id)
                    return {"status": "pruned", "reason": reason,
                            "objective": _read_trial_objective(run_id, metric)}
        time.sleep(poll)
    return {"status": "timeout", "objective": _read_trial_objective(run_id, metric)}


def _finish_hpo(eid, bid, uid, reason, cancelled=False):
    """收尾：未开始的 trial 全 cancelled、写批次终态与停止原因、记审计。"""
    with config.as_user(uid):
        reason = str(reason or "")[:300]
        n = db.cancel_pending_hpo_trials(bid, reason or "批次结束")
        cur = db.get_run_batch(bid, uid=uid) or {}
        if int(cur.get("started") or 0) == _PIPELINE_CANCELLED:
            cancelled = True
            if "取消" not in reason:
                reason = cur.get("stop_reason") or "用户取消"
        best = db.best_hpo_trial(
            bid, (cur.get("objective") or {}).get("direction") or "higher")
        started = _PIPELINE_CANCELLED if cancelled else 2
        db.update_run_batch(bid, started=started, stop_reason=reason,
                            best_trial_id=int((best or {}).get("id") or 0))
        db.add_audit(eid, "batch", "HPO 批次结束",
                     {"batch_id": int(bid), "cancelled_trials": n,
                      "best_trial_id": int((best or {}).get("id") or 0),
                      "stop_reason": reason},
                     decision=reason or "搜索完成")
        bus.note(eid, "HPO 批次结束：%s" % (reason or "搜索完成"), "info", None)
    return n


def _hpo_worker(eid, bid, host_id, uid, code, ds_ids, exp):
    """自适应参数搜索：逐 trial 采样 → 起 run → 看指标剪枝 → 记录最优。"""
    with config.as_user(uid):
        # 已经取消的批次不要再被 worker 启动流程改回「运行中」
        if not _batch_cancelled(bid):
            db.update_run_batch(bid, started=1)
        batch = db.get_run_batch(bid, uid=uid) or {}
        trials = db.hpo_trials(bid)
    try:
        space = hpo_mod.normalize_space(batch.get("space") or {})
        objective = hpo_mod.normalize_objective(batch.get("objective") or {})
        rules = hpo_mod.normalize_pruner(batch.get("pruner") or {}, objective)
    except ValueError as e:
        _finish_hpo(eid, bid, uid, "参数空间无效：%s" % e, cancelled=True)
        return
    direction = objective.get("direction") or "higher"
    metric = objective.get("metric") or ""
    seed = int(batch.get("seed") or 0)
    project_id = int(exp.get("project_id") or 0)
    history, parent_sha = [], ""
    best_value, streak = None, 0
    stop_reason, cancelled = "", False

    for trial in trials:
        with config.as_user(uid):
            row = db.get_hpo_trial(trial["id"])
            cur = db.get_run_batch(bid, uid=uid) or {}
        if not row or row.get("state") != "pending":
            continue
        if int(cur.get("started") or 0) == _PIPELINE_CANCELLED:
            cancelled, stop_reason = True, "用户取消"
            break
        if streak >= hpo_mod.MAX_PRUNE_STREAK:
            stop_reason = "连续 %d 个 trial 被剪枝" % streak
            break
        params = hpo_mod.sample_next(space, history, seed=seed, direction=direction)
        if params is None:
            stop_reason = "参数空间已经采样完"
            break
        reservation = None
        if project_id:
            with config.as_user(uid):
                estimate = db.estimate_run_budget(eid, host_id)
                reservation = db.budget_reserve(
                    project_id, estimate["amount"],
                    note="HPO trial %s 启动预扣（实验 #%s）" % (trial["trial_index"], eid))
            if not reservation.get("ok"):
                stop_reason = reservation.get("reason") or "本月预算不足"
                break
        run_id = None
        try:
            with config.as_user(uid):
                run_id, run_seed, sha, _ = _create_run_row(
                    eid, exp, host_id, code, ds_ids, params=params,
                    batch_id=bid, code_sha=parent_sha)
                parent_sha = sha
                if reservation:
                    db.budget_bind_run(reservation["reservation_id"], run_id)
                db.update_hpo_trial(trial["id"], params=params, state="running",
                                    run_id=run_id, started_at=db.now())
                db.add_event(eid, run_id, "HPO trial %s/%s 启动：%s" % (
                    trial["trial_index"], len(trials),
                    ", ".join("%s=%s" % (k, v) for k, v in params.items())),
                    kind="stage")
                ssh_runner.deploy_and_launch(run_id, host_id, eid, code,
                                             seed=run_seed, params=params)
        except Exception as e:
            if run_id:
                # 已经建了 run 但部署失败：按实际花费结算并退回预扣，避免账本留死账
                try:
                    db.settle_run_budget(run_id, note="HPO trial 启动失败结算")
                except Exception:
                    pass
            elif reservation:
                db.budget_cancel_reservation(reservation["reservation_id"])
            msg = crypto.redact("HPO trial %s 启动失败：%s"
                                % (trial["trial_index"], e))
            with config.as_user(uid):
                db.update_hpo_trial(trial["id"], state="failed", reason=msg,
                                    finished_at=db.now())
                db.add_event(eid, run_id, msg, kind="error", level="error")
            continue

        res = _wait_trial(run_id, rules, objective, uid)
        status = str(res.get("status") or "")
        value = res.get("objective")
        state, reason = "failed", str(res.get("reason") or "")
        if status == "finished":
            if value is None:
                reason = "运行完成但没有目标指标「%s」" % (metric or "?")
            else:
                state = "finished"
                streak = 0
        elif status == "pruned":
            state, streak = "pruned", streak + 1
        elif status == "missing":
            state, reason = "cancelled", "run 记录已不存在"
        elif status == "timeout":
            state, reason = "failed", "等待运行结束超时"
        else:
            reason = reason or "运行状态：%s" % status
        with config.as_user(uid):
            db.update_hpo_trial(trial["id"], state=state,
                                objective_value=value, reason=reason,
                                finished_at=db.now())
            if value is not None:
                history.append({"params": params, "objective": value})
                if hpo_mod.is_better(value, best_value, direction):
                    best_value = value
                    db.update_run_batch(bid, best_trial_id=trial["id"])
        if state in ("finished", "pruned"):
            with config.as_user(uid):
                bus.note(eid, "HPO trial %s %s：%s" % (
                    trial["trial_index"],
                    "最优" if state == "finished" else "被剪枝",
                    ("%s=%s" % (metric or "目标", value)) if value is not None else reason),
                    "info", run_id)

    if not stop_reason:
        stop_reason = "搜索完成（%d 个 trial）" % len(trials)
    _finish_hpo(eid, bid, uid, stop_reason, cancelled=cancelled)


def _default_objective_metric(exp):
    """缺省目标指标：判据的主指标 > 方案里的第一个指标。"""
    try:
        crit = json.loads(exp.get("criteria_json") or "{}")
    except Exception:
        crit = {}
    for key in ("success", "failure"):
        for item in crit.get(key) or []:
            if isinstance(item, dict) and item.get("metric"):
                return str(item["metric"])
    try:
        plan = json.loads(exp.get("plan_json") or "{}")
    except Exception:
        plan = {}
    for item in plan.get("metrics") or []:
        name = item.get("name") if isinstance(item, dict) else item
        if name:
            return str(name)
    return ""


def _resolve_objective(exp, body):
    """目标指标 + 方向：显式传入 > 实验判据 > 指标字典方向 > higher。"""
    from core.analysis import metric_defs
    obj = body.get("objective") if isinstance(body.get("objective"), dict) else {}
    metric = str(obj.get("metric") or "").strip() or _default_objective_metric(exp)
    if not metric:
        return None
    raw = str(obj.get("direction") or "").strip().lower()
    if not raw:
        try:
            d = metric_defs.direction_for_experiment(exp["id"], metric, default="")
        except Exception:
            d = ""
        raw = "lower" if str(d).lower() in ("lower", "min", "minimize") else "higher"
    return hpo_mod.normalize_objective({"metric": metric, "direction": raw})


def _launch_adhoc_run(eid, exp, host_id, uid, code, ds_ids, params, note=""):
    """按一组参数立刻起一个单 run（「用最优组合再跑一次」复用现有执行链路）。"""
    project_id = int(exp.get("project_id") or 0)
    reservation = None
    if project_id:
        with config.as_user(uid):
            estimate = db.estimate_run_budget(eid, host_id)
            reservation = db.budget_reserve(
                project_id, estimate["amount"], note=note or "最优组合重跑预扣")
        if not reservation.get("ok"):
            return None, reservation.get("reason") or "本月预算不足"
    try:
        with config.as_user(uid):
            run_id, seed, _sha, _snap = _create_run_row(
                eid, exp, host_id, code, ds_ids, params=params)
            if reservation:
                db.budget_bind_run(reservation["reservation_id"], run_id)
        bus.status(eid, "running", run_id)
    except Exception as e:
        if reservation:
            db.budget_cancel_reservation(reservation["reservation_id"])
        return None, crypto.redact("启动运行失败：%s" % e)
    with config.as_user(uid):
        try:
            data_drift.warn_on_start(eid, run_id)
        except Exception as exc:
            log.warning("[data_drift] 检查失败：%s", crypto.redact(str(exc)))
    from core.execution import worker as executor
    if executor.role() == "web":
        bus.note(eid, "已入队，等待执行器接手", "info", run_id)
    else:
        webdeps.bg(eid, "run", lambda _eid, _rid=run_id, _hid=host_id,
                   _code=code, _seed=seed, _params=params:
                   _job_run(_eid, _rid, _hid, _code, _seed, _params))
    return run_id, None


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
    opts = _queue_opts(d)
    for s in steps:
        qid = db.enqueue_run(eid, host_id, ds_ids, uid=uid, **opts)
        db.queue_bind_batch(qid, bid, s["index"])
    threading.Thread(target=_pipeline_worker,
                     args=(eid, bid, host_id, steps, uid, code, ds_ids, dict(exp)),
                     daemon=True).start()
    return jsonify({"ok": True, "batch_id": bid, "total": len(steps),
                    "steps": steps})


@bp.post("/api/experiments/<int:eid>/batches/<int:bid>/cancel")
def api_batch_cancel(eid, bid):
    """取消批次：流水线取消未开始步骤；HPO / 矩阵取消未开始的 trial / 组合。

    正在跑的 run 不在这里打断——按现有「停止运行」单品逻辑处理。
    """
    own_exp_or_404(eid, "run")
    batch = db.get_run_batch(bid)
    if not batch or int(batch["experiment_id"]) != int(eid):
        return jsonify({"error": "批次不存在"}), 404
    kind = str(batch.get("kind") or "matrix")
    if kind == "hpo":
        db.update_run_batch(bid, started=_PIPELINE_CANCELLED, stop_reason="用户取消")
        n = db.cancel_pending_hpo_trials(bid, "用户取消")
        n += db.cancel_queue_for_batch(bid)
        db.add_audit(eid, "batch", "取消 HPO 批次",
                     {"batch_id": int(bid), "cancelled_trials": n},
                     decision="取消 HPO 批次")
        return jsonify({"ok": True, "kind": "hpo", "cancelled": n})
    if kind == "replication":
        made = db.q1("SELECT COUNT(*) AS n FROM runs WHERE batch_id=?", (int(bid),))
        total = int(batch.get("n") or batch.get("total") or 0)
        db.update_run_batch(bid, started=_PIPELINE_CANCELLED,
                            note="已取消（保留了已跑完的重复 run）")
        unstarted = max(0, total - int((made or {}).get("n") or 0))
        db.add_audit(eid, "batch", "取消多种子重复批次",
                     {"batch_id": int(bid), "unstarted": unstarted},
                     decision="取消重复批次")
        return jsonify({"ok": True, "kind": "replication", "cancelled": unstarted})
    if kind == "ablation":
        made = db.q1("SELECT COUNT(*) AS n FROM runs WHERE batch_id=?", (int(bid),))
        total = int(batch.get("total") or 0)
        db.update_run_batch(bid, started=_PIPELINE_CANCELLED,
                            note="已取消（保留了已跑完的消融 run）")
        n = db.cancel_queue_for_batch(bid)
        unstarted = max(0, total - int((made or {}).get("n") or 0))
        db.add_audit(eid, "batch", "取消消融批次",
                     {"batch_id": int(bid), "unstarted": unstarted},
                     decision="取消消融批次")
        return jsonify({"ok": True, "kind": "ablation", "cancelled": unstarted})
    if kind == "matrix":
        made = db.q1("SELECT COUNT(*) AS n FROM runs WHERE batch_id=?", (int(bid),))
        total = int(batch.get("total") or 0)
        db.update_run_batch(bid, started=_PIPELINE_CANCELLED)
        n = db.cancel_queue_for_batch(bid)
        unstarted = max(0, total - int((made or {}).get("n") or 0))
        db.add_audit(eid, "batch", "取消参数矩阵批次",
                     {"batch_id": int(bid), "unstarted": unstarted},
                     decision="取消参数矩阵批次")
        return jsonify({"ok": True, "kind": "matrix", "cancelled": unstarted})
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


def _create_hpo_batch(eid, exp, d, host_id):
    """创建 kind='hpo' 批次：校验参数空间 → 落批次与 pending trial → 起 worker。"""
    uid = g._auth_user["id"]
    try:
        space = hpo_mod.normalize_space(d.get("space"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    objective = _resolve_objective(exp, d)
    if not objective or not objective.get("metric"):
        return jsonify({"error": "请指定目标指标（实验判据里还没有主指标）"}), 400
    try:
        max_trials = int(d.get("max_trials") or _HPO_DEFAULT_TRIALS)
    except (TypeError, ValueError):
        max_trials = _HPO_DEFAULT_TRIALS
    if max_trials < 1 or max_trials > _HPO_MAX_TRIALS:
        return jsonify({"error": "trial 数需在 1～%d 之间" % _HPO_MAX_TRIALS}), 400
    pruner = d.get("pruner") if isinstance(d.get("pruner"), dict) else {}
    # 同一实验同时只允许一个进行中的 HPO 批次，其余走队列 / 稍后再提
    active = db.q1("SELECT id FROM run_batches WHERE experiment_id=? AND kind='hpo' "
                   "AND started IN (0,1) LIMIT 1", (int(eid),))
    if active:
        return jsonify({"error": "这个实验已有进行中的 HPO 批次（#%s），先等它结束"
                                 % active["id"]}), 409
    code = json.loads(exp["code_json"])
    for f in code.get("files", []):
        try:
            f["content"] = workspace.read_file(eid, f["path"])
        except Exception:
            pass
    ds_ids = _ids_arg(d.get("dataset_ids"))
    seed = int(d.get("seed") or 0) or hpo_mod.derive_seed(
        eid, json.dumps(space, ensure_ascii=False, sort_keys=True))
    batch_id = db.create_run_batch(
        eid, host_id, {}, max_trials, note=d.get("note") or "", uid=uid,
        kind="hpo", space=space, objective=objective, pruner=pruner,
        max_trials=max_trials, seed=seed)
    if not batch_id:
        return jsonify({"error": "创建 HPO 批次失败"}), 500
    for idx in range(1, max_trials + 1):
        db.create_hpo_trial(batch_id, eid, idx)
    db.add_audit(eid, "batch", "创建 HPO 批次",
                 {"batch_id": int(batch_id), "max_trials": max_trials,
                  "objective": objective, "space": space, "seed": seed},
                 decision="自适应参数搜索")
    threading.Thread(target=_hpo_worker,
                     args=(eid, batch_id, host_id, uid, code, ds_ids, dict(exp)),
                     daemon=True).start()
    return jsonify({"ok": True, "kind": "hpo", "batch_id": batch_id,
                    "total": max_trials, "objective": objective, "seed": seed})


def start_matrix_batch(eid, exp, host_id, matrix, combos, uid, ds_ids=None, note="",
                       not_before=0):
    """矩阵批次的统一入口（G4 迭代器复用）：快照代码 → 建批次 → 起串行 worker。"""
    code = json.loads(exp["code_json"])
    for f in code.get("files", []):
        try:
            f["content"] = workspace.read_file(eid, f["path"])
        except Exception:
            pass
    batch_id = db.create_run_batch(eid, host_id, matrix or {}, len(combos),
                                   note=note or "")
    if not batch_id:
        return None
    threading.Thread(target=_batch_worker,
                     args=(eid, batch_id, host_id, combos, uid, code,
                           list(ds_ids or []), dict(exp), not_before),
                     daemon=True).start()
    return batch_id


# ---------------- 第二十二版 J3：消融批次 ----------------

def _ablation_worker(eid, bid, host_id, uid, code, ds_ids, cfg, exp):
    """串行跑完消融变体：同 seed 组、同代码快照、同数据版本；单 run 失败不中断整批。"""
    from core.analysis import ablation as ablation_mod
    combos = ablation_mod.expand(cfg)
    try:
        with config.as_user(uid):
            db.update_run_batch(bid, started=1)
        parent_sha = ""
        for idx, spec in enumerate(combos, 1):
            if _batch_cancelled(bid):
                break
            try:
                with config.as_user(uid):
                    run_id, _seed, sha, _snap = _create_run_row(
                        eid, exp, host_id, code, ds_ids, params=spec["params"],
                        batch_id=bid, code_sha=parent_sha)
                    parent_sha = sha
                    db.update_run(
                        run_id,
                        env_json=json.dumps({"seed": int(spec["seed"]),
                                             "ablation": spec["name"]},
                                            ensure_ascii=False),
                        ablation_json=json.dumps({
                            "variant": spec["name"], "role": spec["role"],
                            "note": spec.get("note") or "", "batch_id": bid,
                            "seed": int(spec["seed"])}, ensure_ascii=False),
                        tag="消融")
                    db.add_event(
                        eid, run_id,
                        "消融 %d/%d：%s（seed=%s）" % (
                            idx, len(combos), spec["name"], spec["seed"]),
                        kind="stage")
                    ssh_runner.deploy_and_launch(
                        run_id, host_id, eid, code, seed=int(spec["seed"]),
                        params=spec["params"])
                _wait_run(run_id)
            except Exception as e:
                msg = crypto.redact("消融 %d/%d（%s）失败：%s" % (
                    idx, len(combos), spec.get("name") or "?", e))
                try:
                    with config.as_user(uid):
                        db.add_event(eid, None, msg, kind="error", level="error")
                except Exception:
                    pass
                continue
        with config.as_user(uid):
            if not _batch_cancelled(bid):
                db.update_run_batch(bid, started=2)
        bus.note(eid, "消融批次结束（共 %d 个 run）" % len(combos), "info", None)
    except Exception:
        log.exception("[ablation] 批次 %s 异常", bid)


def _create_ablation_batch(eid, exp, d, host_id):
    """创建 kind='ablation' 批次：校验 base / variants / seeds → 落批次 → 起 worker。"""
    from core.analysis import ablation as ablation_mod
    try:
        cfg = ablation_mod.normalize_config(d)
    except ValueError as exc:
        return _fail(str(exc), 400)
    combos = ablation_mod.expand(cfg)
    code = json.loads(exp["code_json"])
    for f in code.get("files", []):
        try:
            f["content"] = workspace.read_file(eid, f["path"])
        except Exception:
            pass
    ds_ids = _ids_arg(d.get("dataset_ids"))
    uid = g._auth_user["id"]
    matrix = {"base": cfg["base"], "variants": cfg["variants"],
              "seeds": cfg["seeds"], "base_name": cfg["base_name"]}
    bid = db.create_run_batch(
        eid, host_id, matrix, len(combos),
        note=d.get("note") or "消融批次（%d 个变体 × %d seed）" % (
            len(cfg["variants"]) + 1, cfg["size"]),
        uid=uid, kind="ablation", variants=cfg)
    if not bid:
        return jsonify({"error": "创建消融批次失败"}), 500
    db.add_audit(eid, "batch", "创建消融批次",
                 {"batch_id": int(bid), "base": cfg["base"],
                  "variants": [v["name"] for v in cfg["variants"]],
                  "seeds": cfg["seeds"], "total": len(combos)},
                 decision="消融实验")
    threading.Thread(target=_ablation_worker,
                     args=(eid, bid, host_id, uid, code, ds_ids, cfg, dict(exp)),
                     daemon=True, name="ablation-%s" % bid).start()
    return jsonify({"ok": True, "kind": "ablation", "batch_id": bid,
                    "total": len(combos), "seeds": cfg["seeds"],
                    "variants": [v["name"] for v in cfg["variants"]],
                    "base": cfg["base_name"]})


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
    kind = str(d.get("kind") or "matrix")
    if kind == "ablation":
        return _create_ablation_batch(eid, exp, d, host_id)
    if kind == "hpo":
        return _create_hpo_batch(eid, exp, d, host_id)
    combos = _expand_matrix(d.get("matrix"))
    if not combos:
        return jsonify({"error": "参数矩阵为空，示例：{\"lr\": [\"1e-3\",\"1e-4\"]}"}), 400
    if len(combos) > _MAX_BATCH:
        return jsonify({"error": "一次最多 %d 组参数" % _MAX_BATCH}), 400
    ds_ids = _ids_arg(d.get("dataset_ids"))
    opts = _queue_opts(d)
    batch_id = start_matrix_batch(eid, exp, host_id, d.get("matrix") or {}, combos,
                                  g._auth_user["id"], ds_ids=ds_ids,
                                  note=d.get("note") or "",
                                  not_before=opts["not_before"])
    if not batch_id:
        return jsonify({"error": "创建批量任务失败"}), 500
    return jsonify({"ok": True, "batch_id": batch_id, "total": len(combos)})


# ---------------- 第二十版 H6：多种子重复 ----------------
_REPL_CANCELLED = _PIPELINE_CANCELLED


def _stage_code(eid, bid, code):
    """把历史代码快照落到隐藏暂存目录，供 deploy 从那里上传（不改当前工作区）。"""
    base = os.path.join(workspace.exp_dir(eid), ".replicate-%s" % int(bid))
    for f in (code.get("files") or []):
        rel = str(f.get("path") or "").strip()
        content = f.get("content") or ""
        if not rel or rel.startswith("/") or ".." in rel.split("/"):
            continue
        full = os.path.join(base, rel)
        if os.path.commonpath([os.path.abspath(base), os.path.abspath(full)]) !=                 os.path.abspath(base):
            continue
        os.makedirs(os.path.dirname(full) or base, exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(content)
    return base


def _cleanup_stage(path):
    try:
        import shutil
        shutil.rmtree(path, ignore_errors=True)
    except Exception:
        pass


def _source_code(exp, source):
    """优先用源 run 的代码快照；快照不可用时退回当前工作区代码并说明。"""
    from core.integration import gitlineage
    sha = str(source.get("git_sha") or "")
    code, note = None, ""
    if sha and gitlineage.available():
        try:
            code = gitlineage.code_at(exp["id"], sha)
        except Exception as exc:
            note = "源 run 的代码快照读取失败（%s），改用当前工作区代码" % str(exc)[:120]
    if not code or not (code.get("files") or []):
        code = json.loads(exp.get("code_json") or "{}")
        if not code.get("files"):
            raise ValueError("源 run 没有可复用的代码快照")
        if not note and sha:
            note = "源 run 的代码快照为空，改用当前工作区代码"
    return code, note


def _wait_run_done(run_id, timeout=24 * 3600, poll=5):
    t0 = time.time()
    while time.time() - t0 < timeout:
        row = db.get_run(run_id)
        if not row:
            return "lost"
        st = str(row.get("status") or "")
        if st in ("finished", "failed", "lost", "stopped", "cancelled", "canceled"):
            return st
        time.sleep(poll)
    return "timeout"


def _replication_worker(eid, bid, host_id, uid, seeds, source, ds_json, exp,
                        code, stage):
    from core.analysis import replication as repl_mod
    params = {}
    try:
        params = json.loads(source.get("params_json") or "{}") or {}
    except Exception:
        params = {}
    # 续跑路径不应该被复制：重复实验是从头跑的 n 次
    params.pop("resume_from", None)
    try:
        # 整个批次都在实验归属用户的上下文里跑：部署 / 监控 / 写库都按这个用户，
        # 否则会落到默认 admin，run 的状态更新会被权限过滤掉。
        with config.as_user(uid):
            db.update_run_batch(bid, started=1)
            for idx, seed in enumerate(seeds, 1):
                batch = db.get_run_batch(bid) or {}
                if int(batch.get("started") or 0) == _REPL_CANCELLED:
                    break
                run_id = db.create_run(eid, host_id, remote_dir="",
                                       local_dir=workspace.exp_dir(eid),
                                       batch_id=bid, params=params, tag="重复验证")
                db.update_run(run_id,
                              env_json=json.dumps({"seed": seed,
                                                   "replicate_of": int(source["id"])}),
                              git_sha=source.get("git_sha") or "",
                              dataset_json=source.get("dataset_json") or "",
                              replicate_of_run_id=int(source["id"]))
                db.update_experiment(eid, status="running")
                db.add_audit(eid, "run", "多种子重复：第 %d/%d 次" % (idx, len(seeds)),
                             {"batch_id": int(bid), "run_id": run_id,
                              "source_run_id": int(source["id"]), "seed": seed},
                             decision="重复验证", run_id=run_id)
                db.add_event(eid, run_id, "重复验证 %d/%d：seed=%s" % (idx, len(seeds), seed),
                             kind="stage")
                try:
                    ssh_runner.deploy_and_launch(run_id, host_id, eid, code, seed=seed,
                                                 params=params, files_dir=stage)
                except Exception as exc:
                    db.add_event(eid, run_id,
                                 "重复验证启动失败：%s" % crypto.redact(str(exc))[:300],
                                 kind="error", level="error")
                    continue
                _wait_run_done(run_id, poll=5)
            data = repl_mod.summary(bid) or {}
            cancelled = int((db.get_run_batch(bid) or {}).get("started") or 0) == _REPL_CANCELLED
            db.update_run_batch(
                bid, started=_REPL_CANCELLED if cancelled else 2,
                summary_json=json.dumps(data, ensure_ascii=False),
                note="已取消（保留了已跑完的重复 run）" if cancelled else
                     ("重复验证完成：%d/%d 次跑完" % (data.get("finished_n") or 0,
                                                     len(seeds))))
            db.settle_batch_budget(bid)
        bus.note(eid, "重复验证结束：%d/%d 次成功" % (
            (data.get("finished_n") or 0), len(seeds)),
            "info" if not cancelled else "warn", None)
    except Exception:
        log.exception("[replication] 批次 %s 异常", bid)
    finally:
        _cleanup_stage(stage)


@bp.post("/api/runs/<int:rid>/replicate")
def api_run_replicate(rid):
    """提交多种子重复：复用源 run 的代码快照 / 数据版本 / 参数与主机。"""
    source = own_run_or_404(rid, "run")
    exp = own_exp_or_404(source["experiment_id"], "run")
    from core.analysis import replication as repl_mod
    if source.get("source") == "imported":
        return jsonify({"error": "外部导入的 run 没有代码快照，不能作为重复源"}), 400
    if str(source.get("status") or "") != "finished":
        return jsonify({"error": "只能对一个已完成的 run 做重复验证"}), 400
    d = request.get_json(silent=True) or {}
    n = repl_mod.normalize_n(d.get("n"))
    policy = "fixed_list" if str(d.get("seed_policy") or "") == "fixed_list" else "random"
    try:
        seeds = repl_mod.seeds_for(n, policy, d.get("seeds"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    active = db.q1("SELECT id FROM run_batches WHERE experiment_id=? AND kind='replication' "
                   "AND started IN (0,1) LIMIT 1", (int(exp["id"]),))
    if active:
        return jsonify({"error": "这个实验已有进行中的重复批次（#%s），先等它结束"
                                 % active["id"]}), 409
    host_id = int(d.get("host_id") or source.get("host_id") or 0)
    if not own_host_or_404_safe(host_id):
        return jsonify({"error": "执行机不存在"}), 400
    try:
        code, code_note = _source_code(exp, source)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    ds_json = source.get("dataset_json") or ""
    # 预算：提交时按 n × 单次预估一次预扣；不足直接拒绝
    project_id = int(exp.get("project_id") or 0)
    estimate = db.estimate_run_budget(exp["id"], host_id)
    unit = float(estimate.get("amount") or 0)
    total_amount = round(unit * n, 4)
    matrix = {"seeds": seeds, "replicate_of": int(rid)}
    bid = db.create_run_batch(exp["id"], host_id, matrix, n, uid=g._auth_user["id"],
                              kind="replication", note="多种子重复 x%d" % n,
                              source_run_id=int(rid), n=n, seed_policy=policy)
    if not bid:
        return jsonify({"error": "创建重复批次失败"}), 500
    reservation = None
    if project_id and total_amount > 0:
        reservation = db.budget_reserve(
            project_id, total_amount, batch_id=bid,
            note="重复验证预扣（实验 #%s，%d × 单次预估 %.2f）" % (exp["id"], n, unit))
        if not reservation.get("ok"):
            db.update_run_batch(bid, started=_REPL_CANCELLED,
                                note="预算不足，未启动（%d × 单次预估）" % n)
            return jsonify({"ok": False, "blocked": "budget",
                            "batch_id": bid, "budget": reservation,
                            "estimate": estimate, "total": total_amount}), 402
    stage = _stage_code(exp["id"], bid, code)
    db.add_audit(exp["id"], "batch", "提交多种子重复",
                 {"batch_id": int(bid), "source_run_id": int(rid), "n": n,
                  "seeds": seeds, "seed_policy": policy,
                  "total_estimate": total_amount, "code_note": code_note},
                 decision="重复验证")
    threading.Thread(target=_replication_worker,
                     args=(exp["id"], bid, host_id, g._auth_user["id"], seeds,
                           dict(source), ds_json, dict(exp), code, stage),
                     daemon=True, name="replication-%s" % bid).start()
    return jsonify({"ok": True, "batch_id": bid, "n": n, "seeds": seeds,
                    "seed_policy": policy, "source_run_id": int(rid),
                    "total_estimate": total_amount, "code_note": code_note,
                    "note": "这是 %d 倍卡时；提交后不能撤销已产生的 run" % n})


@bp.get("/api/experiments/<int:eid>/batches/<int:bid>/replication")
def api_replication_summary(eid, bid):
    """重复批次汇总；?baseline=<run_id> 时附「差值是否落在种子噪声内」。"""
    own_exp_or_404(eid, "read")
    batch = db.get_run_batch(bid)
    if not batch or int(batch.get("experiment_id") or 0) != int(eid):
        return jsonify({"error": "批次不存在"}), 404
    from core.analysis import replication as repl_mod
    data = repl_mod.summary(bid)
    if not data:
        return jsonify({"error": "批次不存在"}), 404
    baseline = request.args.get("baseline", type=int) or 0
    if not baseline:
        baseline = int(batch.get("source_run_id") or 0)
    compare = repl_mod.compare_to_baseline(bid, baseline) if baseline else None
    return jsonify({"ok": True, "batch": {
        "id": int(bid), "kind": batch.get("kind"), "n": batch.get("n"),
        "started": batch.get("started"), "source_run_id": batch.get("source_run_id"),
        "seed_policy": batch.get("seed_policy"),
        "note": batch.get("note") or ""}, "summary": data, "compare": compare})


@bp.get("/api/experiments/<int:eid>/batches/<int:bid>/ablation")
def api_ablation_summary(eid, bid):
    """J3：消融表（含失败 / 缺失变体行、Δ 与 CI、成本 / 耗时 Δ）。"""
    own_exp_or_404(eid, "read")
    batch = db.get_run_batch(bid)
    if not batch or int(batch.get("experiment_id") or 0) != int(eid):
        return jsonify({"error": "批次不存在"}), 404
    if str(batch.get("kind") or "matrix") != "ablation":
        return jsonify({"error": "只有消融批次支持消融表"}), 400
    from core.analysis import ablation as ablation_mod
    table = ablation_mod.table_for_batch(bid, metric=str(
        request.args.get("metric") or "").strip())
    if not table:
        return jsonify({"error": "批次不存在"}), 404
    return jsonify({"ok": True, "batch": {
        "id": int(bid), "kind": batch.get("kind"), "started": batch.get("started"),
        "total": batch.get("total")}, "table": table})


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
    # G1：HPO 批次额外给逐 trial 表、最优 trial 与停止原因
    if str(batch.get("kind") or "matrix") == "hpo":
        objective = batch.get("objective") or {}
        direction = str(objective.get("direction") or "higher")
        trials = db.hpo_trials(bid)
        best = hpo_mod.pick_best(trials, direction)
        out["objective"] = objective
        out["space"] = batch.get("space") or {}
        out["stop_reason"] = batch.get("stop_reason") or ""
        out["best_trial_id"] = int((best or {}).get("id") or 0) or \
            int(batch.get("best_trial_id") or 0)
        out["trials"] = [dict(t, best=int((best or {}).get("id") or 0) == int(t["id"]))
                         for t in trials]
        out["progress"] = {
            "done": len([t for t in trials
                         if t["state"] in ("finished", "pruned", "failed", "cancelled")]),
            "ok": len([t for t in trials if t["state"] == "finished"]),
            "pruned": len([t for t in trials if t["state"] == "pruned"]),
            "total": len(trials)}
    # J3：消融批次附固定列的消融表（变体 / Δ / CI / 成本耗时 Δ / 状态）
    if str(batch.get("kind") or "matrix") == "ablation":
        from core.analysis import ablation as ablation_mod
        out["ablation"] = ablation_mod.table_for_batch(
            bid, metric=str(request.args.get("metric") or "").strip())
    # A5：成本归因 —— 每组花费 + 参数组合；给了 metric 时还算「每提升 1 点花多少」
    metric = str(request.args.get("metric") or "").strip()
    if metric and metric not in metric_names:
        metric = ""
    out["cost"] = db.batch_cost(bid, metric=metric)
    if str(batch.get("kind") or "matrix") == "hpo":
        cost_by_run = {x["run_id"]: x["cost"] for x in out["cost"].get("runs") or []}
        for item in out["trials"]:
            item["cost"] = cost_by_run.get(int(item.get("run_id") or 0), 0.0)
    return jsonify(out)


@bp.post("/api/experiments/<int:eid>/batches/<int:bid>/best-rerun")
def api_hpo_best_rerun(eid, bid):
    """用 HPO 最优 trial 的参数再跑一次（单 run，走现有执行 / 预算链路）。"""
    exp = own_exp_or_404(eid, "run")
    blocked = _copilot_gate(exp, "run")
    if blocked:
        return jsonify({"error": blocked}), 409
    batch = db.get_run_batch(bid)
    if not batch or int(batch["experiment_id"]) != int(eid):
        return jsonify({"error": "批次不存在"}), 404
    if str(batch.get("kind") or "matrix") != "hpo":
        return jsonify({"error": "只有 HPO 批次支持用最优组合重跑"}), 400
    objective = batch.get("objective") or {}
    best = hpo_mod.pick_best(db.hpo_trials(bid),
                             objective.get("direction") or "higher")
    if not best or not best.get("params"):
        return jsonify({"error": "还没有可复用的最优 trial"}), 400
    d = request.get_json(force=True) or {}
    host_id, host_err = _resolve_run_host(exp, d)
    if host_err:
        return jsonify({"error": host_err}), 400
    code = json.loads(exp["code_json"])
    for f in code.get("files", []):
        try:
            f["content"] = workspace.read_file(eid, f["path"])
        except Exception:
            pass
    run_id, err = _launch_adhoc_run(
        eid, exp, host_id, g._auth_user["id"], code,
        _ids_arg(d.get("dataset_ids")), best["params"],
        note="HPO 最优 trial #%s 重跑预扣（实验 #%s）" % (best["trial_index"], eid))
    if err:
        return jsonify({"error": err}), 409 if "预算" in err else 500
    db.add_audit(eid, "batch", "HPO 最优组合重跑",
                 {"batch_id": int(bid), "trial_id": best["id"],
                  "run_id": run_id, "params": best["params"]},
                 decision="重跑最优组合")
    return jsonify({"ok": True, "run_id": run_id, "params": best["params"]})


@bp.post("/api/experiments/<int:eid>/batches/<int:bid>/conclude")
def api_hpo_conclude(eid, bid):
    """把 HPO 最优 trial 写成一张结论卡（带 run / 参数证据）。"""
    exp = own_exp_or_404(eid, "write")
    batch = db.get_run_batch(bid)
    if not batch or int(batch["experiment_id"]) != int(eid):
        return jsonify({"error": "批次不存在"}), 404
    if str(batch.get("kind") or "matrix") != "hpo":
        return jsonify({"error": "只有 HPO 批次支持写入结论库"}), 400
    project_id = int(exp.get("project_id") or 0)
    if not project_id:
        return jsonify({"error": "实验还没归属项目，无法写入项目结论库"}), 400
    objective = batch.get("objective") or {}
    best = hpo_mod.pick_best(db.hpo_trials(bid),
                             objective.get("direction") or "higher")
    if not best:
        return jsonify({"error": "还没有可沉淀的最优 trial"}), 400
    params_text = "、".join("%s=%s" % (k, v) for k, v in best["params"].items())
    direction = "最高" if (objective.get("direction") or "higher") != "lower" else "最低"
    title = "HPO：%s 的最优参数" % str(exp.get("title") or ("实验 %s" % eid))[:80]
    body = ("参数搜索（%d 个 trial）在「%s」上取得%s值 %s。\n最优组合：%s\n"
            "该结论只覆盖本次搜索的空间与预算，不承诺全局最优。"
            % (len(db.hpo_trials(bid)), objective.get("metric") or "目标指标",
               direction, best.get("objective_value"), params_text))
    evidence = []
    if best.get("run_id"):
        evidence.append({"run_id": int(best["run_id"]),
                         "label": "HPO best trial #%s" % best["trial_index"]})
    cid = db.add_conclusion(
        project_id, title, body=body, tags="hpo,参数搜索",
        evidence=evidence, source_experiment_id=eid,
        source_run_id=int(best.get("run_id") or 0), uid=g._auth_user["id"])
    if not cid:
        return jsonify({"error": "写入结论库失败"}), 500
    db.add_audit(eid, "batch", "HPO 最优组合写入结论库",
                 {"batch_id": int(bid), "trial_id": best["id"], "conclusion_id": cid},
                 decision="沉淀结论", project_id=project_id)
    return jsonify({"ok": True, "conclusion_id": cid})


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


@bp.get("/api/runs/<int:rid>/eta")
def api_run_eta(rid):
    """H4：运行进度区间预测。完成 / 试跑的 run 直接回最后记录。"""
    run = own_run_or_404(rid, "read")
    from core.analysis import eta as eta_mod
    if str(run.get("purpose") or "full") == "smoke":
        return jsonify({"ok": False, "error": "试跑不做进度预测"}, 400)
    data = eta_mod.load(dict(run))
    if str(run.get("status") or "") in ("pending", "uploading", "setup", "running"):
        data = eta_mod.refresh(rid, check=False) or data
    if not data:
        data = eta_mod.estimate(dict(run), log_lines=(run.get("log_tail") or "").split("\n"))
        eta_mod.save(rid, data)
    return jsonify({"ok": True, "eta": data, "deadline_at": float(run.get("deadline_at") or 0),
                    "alerts_enabled": eta_mod._project_alerts_on(
                        (db.get_experiment(run["experiment_id"]) or {}).get("project_id") or 0)})


def _parse_deadline(raw):
    """「最晚跑完时间」容忍时间戳与 YYYY-MM-DD HH:MM；解析不了返回 0。"""
    if raw in (None, "", 0, "0"):
        return 0.0
    try:
        return float(raw)
    except (TypeError, ValueError):
        pass
    text = str(raw).strip()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%dT%H:%M:%S"):
        try:
            return time.mktime(time.strptime(text, fmt))
        except ValueError:
            continue
    return 0.0


@bp.post("/api/runs/<int:rid>/deadline")
def api_run_deadline(rid):
    """H4：设置 / 清除「最晚跑完时间」。0 或空表示清除。"""
    run = own_run_or_404(rid, "write")
    d = request.get_json(silent=True) or {}
    raw = d.get("deadline_at")
    if raw in (None, "", 0, "0"):
        db.ex("UPDATE runs SET deadline_at=0 WHERE id=?", (int(rid),))
        return jsonify({"ok": True, "deadline_at": 0})
    ts = _parse_deadline(raw)
    if ts <= 0:
        return jsonify({"error": "时间格式无法识别，用 YYYY-MM-DD HH:MM"}), 400
    if ts <= time.time():
        return jsonify({"error": "最晚跑完时间要晚于现在"}), 400
    db.ex("UPDATE runs SET deadline_at=? WHERE id=?", (float(ts), int(rid)))
    exp = db.get_experiment(run["experiment_id"]) or {}
    db.add_audit(run["experiment_id"], "run", "设置最晚跑完时间",
                 {"run_id": int(rid), "deadline_at": float(ts),
                  "deadline": time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))},
                 decision="ETA 提醒口径")
    return jsonify({"ok": True, "deadline_at": float(ts),
                    "experiment_id": int(exp.get("id") or run["experiment_id"])})


@bp.post("/api/runs/<int:rid>/stop")
def api_stop(rid):
    run = own_run_or_404(rid, "run")
    if run.get("source") == "imported":
        return jsonify({"error": "外部导入的运行是只读记录，不能停止或续跑"}), 400
    host = db.get_host(run["host_id"], include_secrets=True)
    if not host:
        abort(404)
    try:
        client = ssh_runner.connect(host)
        if str(host.get("scheduler") or "").lower() == "slurm":
            from core.execution import slurm as slurm_mod
            ok, msg = slurm_mod.cancel(client, slurm_mod.job_id_of(run))
            if not ok:
                client.close()
                return jsonify({"error": "取消 Slurm 作业失败：%s" % msg}), 502
        else:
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
    if run.get("source") == "imported":
        return jsonify({"ok": True, "text": "", "offset": 0, "size": 0,
                        "exists": False, "note": "外部导入的运行没有远端日志，只看指标"})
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


@bp.get("/api/runs/<int:rid>/tail")
def api_run_tail(rid):
    """R8：首屏不再内联最新 run 的日志尾，打开实验页后按需取一次。"""
    u = auth.current_user()
    run = db.get_run(rid, u["id"])
    if not run:
        return _fail("运行记录不存在或无权限", 404)
    return jsonify({"id": run["id"], "status": run.get("status") or "",
                    "log_tail": run.get("log_tail") or ""})


@bp.get("/api/runs/<int:rid>/repro")
def api_run_repro(rid):
    run = db.q1("SELECT * FROM runs WHERE id=?", (int(rid),))
    if not run:
        return _fail("运行记录不存在", 404)
    exp = own_exp_or_404(run["experiment_id"], "read")
    if run.get("source") == "imported":
        return _fail("外部导入的运行没有复现材料，只有指标与元数据", 400)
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
