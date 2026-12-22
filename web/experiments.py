"""实验路由：/api/experiments*（增删改查、对比、批量创建、分享、模板填充）。

从 app.py 拆出的第五批之一。实验是系统中心对象，所以这块路由最杂：
既有 CRUD，也有基于多 run 聚合的对比导出。项目侧路由在 web/projects.py。
"""
import json
import queue
import time

from flask import Blueprint, Response, g, jsonify, request

from config import current_uid
import config
from core import auth, bus, crypto, db, gitlineage, stats as stats_mod, workspace
from core.experiment_templates import BUILTIN_TEMPLATES, builtin_by_id, render_obj, render_text
from core.experiment_templates import clean_params as tpl_clean_params
from core.execution import remote_paths
from core.infra import baseline_files
from core.integration import download_check
from web.constants import STATUS_MAP as _STATUS_MAP
from web.deps import (
    _compare_ids,
    _copilot_gate,
    _csv_response,
    _expand_params,
    _fail,
    _ids_arg,
    _share_params,
    _share_public,
    bg,
    own_exp_or_404,
    own_host_or_404,
    own_host_or_404_safe,
    own_project_or_404,
)
from web.jobs import _job_code, _job_plan, _job_repair

# 页面路由与 API 共用同一份模板清单
EXPERIMENT_TEMPLATES = BUILTIN_TEMPLATES

bp = Blueprint("experiments", __name__)


def _template_payloads(tpl_row=None, builtin=None, params=None):
    """把模板统一成 (plan_json, code_json, criteria_json)：项目模板存字符串，内置模板存 dict。

    F21：给了 params 时先做 {{占位符}} 渲染，渲染结果落库（模板本身不改）。
    """
    params = params or {}

    def _render_json(raw, obj):
        if not params:
            return raw
        if obj is not None:
            try:
                return json.dumps(render_obj(obj, params), ensure_ascii=False)
            except Exception:
                pass
        return render_text(raw, params)

    if tpl_row:
        out = []
        for key in ("plan_json", "code_json", "criteria_json"):
            raw = tpl_row.get(key) or ""
            if not raw:
                out.append("")
                continue
            try:
                out.append(_render_json(raw, json.loads(raw)))
            except Exception:
                out.append(render_text(raw, params))
        return tuple(out)

    def _dumps(v):
        if not v:
            return ""
        return json.dumps(render_obj(v, params) if params else v, ensure_ascii=False)
    if builtin:
        return (_dumps(builtin.get("plan")),
                _dumps(builtin.get("code")),
                _dumps(builtin.get("criteria")))
    return ("", "", "")


@bp.post("/api/experiments")
def api_create_exp():
    d = request.get_json(force=True)
    title = (d.get("title") or "").strip() or "未命名实验"
    innovation = (d.get("innovation") or "").strip()
    try:
        pid = int(d.get("project_id") or 0)
    except (TypeError, ValueError):
        pid = 0
    tid = (d.get("template_id") or "").strip()
    # F21：模板参数（{{lr}} 之类）——渲染后落库，模板本身保持原样
    tpl_params = tpl_clean_params(d.get("template_params"))
    # 模板带出内容：项目自定义模板（id 形如 p12）与内置模板都支持方案 / 代码 / 判据
    tpl = None
    builtin = None
    if tid.startswith("p") and tid[1:].isdigit() and pid:
        tpl = db.get_project_template(int(tid[1:]), pid)
        if tpl and not innovation:
            innovation = render_text((tpl.get("innovation") or "").strip(), tpl_params)
    if not tpl:
        builtin = builtin_by_id(tid)
        if builtin and not innovation:
            innovation = render_text((builtin.get("innovation") or "").strip(), tpl_params)
    if len(innovation) < 10:
        return jsonify({"error": "创新点描述太短，至少写 10 个字"}), 400
    # 用户自己填的创新点也可以带占位符
    innovation = render_text(innovation, tpl_params)
    title = render_text(title, tpl_params)
    pid = pid or db.ensure_personal_project(g._auth_user["id"])
    if not db.role_allows(db.get_project_role(pid), "write"):
        return jsonify({"error": "当前项目角色无权创建实验"}), 403
    # 创建时就定执行位置：本机（免 SSH）还是某台服务器，运行时仍可临时改
    exec_target = "local" if str(d.get("exec_target") or "").strip() == "local" else "ssh"
    default_host_id = 0
    if exec_target == "ssh":
        try:
            default_host_id = int(d.get("default_host_id") or 0)
        except (TypeError, ValueError):
            default_host_id = 0
        if default_host_id:
            host = own_host_or_404_safe(default_host_id)
            if not host:
                return jsonify({"error": "选择的服务器不存在或不属于你"}), 400
            if db.is_local_host(host):
                exec_target, default_host_id = "local", 0
    else:
        default_host_id = 0
    # 数据/模型下载来源与代码在服务器上的父目录：创建时先定，之后可改
    dl_source = download_check.normalize_source(d.get("download_source"))
    try:
        remote_subdir = remote_paths.clean_subdir(d.get("remote_subdir"))
    except remote_paths.PathError as e:
        return jsonify({"error": str(e)}), 400
    eid = db.create_experiment(title, innovation, template_id=tid, project_id=pid,
                              exec_target=exec_target, default_host_id=default_host_id,
                              download_source=dl_source, remote_subdir=remote_subdir)
    if not eid:
        return jsonify({"error": "当前项目角色无权创建实验"}), 403
    src_plan, src_code, src_criteria = _template_payloads(tpl, builtin, tpl_params)
    if src_plan or src_code or src_criteria:
        fields = {"plan_json": src_plan, "code_json": src_code, "criteria_json": src_criteria}
        if src_code:
            fields["status"] = "coded"
        db.update_experiment(eid, **fields)
        try:
            code = json.loads(src_code or "{}")
            if isinstance(code, dict) and code.get("files"):
                workspace.write_files(eid, code)
        except Exception:
            pass
    # N1：模板里的假设从 plan_json 文本变成台账行，跑完才有东西可对照
    hypo = []
    try:
        _plan = json.loads(src_plan or "{}")
        if isinstance(_plan, dict):
            hypo = _plan.get("hypothesis") or []
    except Exception:
        hypo = []
    if hypo:
        db.import_hypotheses(eid, hypo)
    db.add_audit(eid, "experiment", "创建实验", {"title": title, "template_id": d.get("template_id") or "",
                                                "project_id": pid},
                 decision="已创建")
    db.add_event(eid, None, "实验已创建", kind="stage")
    return jsonify({"id": eid})


@bp.post("/api/experiments/batch")
def api_batch_exp():
    d = request.get_json(force=True) or {}
    tid = (d.get("template_id") or "").strip()
    template = next((t for t in EXPERIMENT_TEMPLATES if t["id"] == tid), None)
    try:
        pid = int(d.get("project_id") or 0)
    except (TypeError, ValueError):
        pid = 0
    # F11：项目自定义模板（id 形如 p12）同样可带入方案 / 代码 / 判据
    tpl_row = None
    if not template and tid.startswith("p") and tid[1:].isdigit() and pid:
        tpl_row = db.get_project_template(int(tid[1:]), pid)
    base = (d.get("innovation") or "").strip() or (
        template["innovation"] if template else ((tpl_row or {}).get("innovation") or ""))
    if len(base) < 10:
        return jsonify({"error": "创新点描述太短，至少写 10 个字"}), 400
    combos = _expand_params(d.get("params"))[:50]
    if not combos:
        return jsonify({"error": "没有可创建的参数组合"}), 400
    pid = pid or db.ensure_personal_project(g._auth_user["id"])
    if not db.role_allows(db.get_project_role(pid), "write"):
        return jsonify({"error": "当前项目角色无权创建实验"}), 403
    # 批量建出来的实验继承同一个执行位置，省得逐个再去挑主机
    b_exec_target = "local" if str(d.get("exec_target") or "").strip() == "local" else "ssh"
    b_default_host = 0
    if b_exec_target == "ssh":
        try:
            b_default_host = int(d.get("default_host_id") or 0)
        except (TypeError, ValueError):
            b_default_host = 0
        if b_default_host:
            h = own_host_or_404_safe(b_default_host)
            if not h:
                return jsonify({"error": "选择的服务器不存在或不属于你"}), 400
            if db.is_local_host(h):
                b_exec_target, b_default_host = "local", 0
    b_dl_source = download_check.normalize_source(d.get("download_source"))
    try:
        b_remote_subdir = remote_paths.clean_subdir(d.get("remote_subdir"))
    except remote_paths.PathError as e:
        return jsonify({"error": str(e)}), 400
    prefix = (d.get("title_prefix")
              or (template["name"] if template else ((tpl_row or {}).get("name") or "批量实验"))).strip()
    # F21：模板占位符先由「填参数」小表单给默认值；参数矩阵里同名的键按组覆盖
    tpl_params = tpl_clean_params(d.get("template_params"))
    ids = []
    for idx, params in enumerate(combos, 1):
        merged = dict(tpl_params)
        merged.update({str(k): v for k, v in (params or {}).items()})
        text = render_text(base, merged) + "\n本次参数：" + json.dumps(
            params, ensure_ascii=False, sort_keys=True)
        eid = db.create_experiment(
            render_text(f"{prefix} #{idx}", merged), text, template_id=tid, project_id=pid,
            exec_target=b_exec_target, default_host_id=b_default_host,
            download_source=b_dl_source, remote_subdir=b_remote_subdir)
        src_plan, src_code, src_criteria = _template_payloads(tpl_row, template, merged)
        try:
            tpl_plan = json.loads(src_plan) if src_plan else {}
        except Exception:
            tpl_plan = {}
        plan = dict(tpl_plan) if isinstance(tpl_plan, dict) else {}
        plan.update({"parameter_grid": params, "batch_index": idx, "batch_size": len(combos)})
        fields = {"plan_json": json.dumps(plan, ensure_ascii=False)}
        if src_code:
            fields["code_json"] = src_code
            fields["status"] = "coded"
        if src_criteria:
            fields["criteria_json"] = src_criteria
        db.update_experiment(eid, **fields)
        if src_code:
            try:
                code = json.loads(src_code or "{}")
                if isinstance(code, dict) and code.get("files"):
                    workspace.write_files(eid, code)
            except Exception:
                pass
        if plan.get("hypothesis"):
            db.import_hypotheses(eid, plan.get("hypothesis") or [])
        db.add_audit(eid, "experiment", "批量创建",
                     {"batch_index": idx, "params": params, "template_id": tid},
                     decision="已创建")
        db.add_event(eid, None, f"批量实验 #{idx} 已创建", kind="stage")
        ids.append(eid)
    return jsonify({"ok": True, "ids": ids, "count": len(ids)})


@bp.get("/api/experiments/<int:eid>/paper-kit/checklist")
def api_paper_kit_checklist(eid):
    """U8：素材包自查清单（只读，不打包、不渲染图，毫秒级）。"""
    own_exp_or_404(eid, "read")
    from core.analysis import paper_kit, report
    r = report.build(eid)
    return jsonify(paper_kit.checklist_items(r))


@bp.post("/api/experiments/<int:eid>/paper-kit")
def api_paper_kit(eid):
    """A3：论文素材包（分节 tex + 主表 + 图源 + 主张 + 复现 + 清单）。"""
    from io import BytesIO
    from flask import send_file
    from core.analysis import paper_kit
    own_exp_or_404(eid, "read")
    content, r = paper_kit.zip_bytes(eid)
    return send_file(BytesIO(content), mimetype="application/zip", as_attachment=True,
                     download_name="paper-kit-%s.zip" % eid)


@bp.get("/api/experiments/<int:eid>/series")
def api_exp_series(eid):
    """A4：统一序列接口（多 run / 多指标 / step|wall），点带 metric_id 便于溯源。"""
    own_exp_or_404(eid, "read")
    from core.analysis import series as series_mod
    metrics = [m.strip() for m in (request.args.get("metrics") or "").split(",")
               if m.strip()]
    runs = [int(x) for x in (request.args.get("runs") or "").split(",") if x.isdigit()]
    return jsonify(series_mod.build(eid, metrics=metrics, run_ids=runs,
                                    x=request.args.get("x", "step"),
                                    agg=request.args.get("agg", "mean")))


@bp.get("/api/experiments/<int:eid>/figure")
def api_exp_figure(eid):
    """A4：矢量图导出（matplotlib 可选）。"""
    from io import BytesIO
    from flask import send_file
    from core.analysis import figure as figure_mod, series as series_mod
    exp = own_exp_or_404(eid, "read")
    fmt = (request.args.get("format") or "svg").lower()
    metric = (request.args.get("metric") or "").strip()
    runs = [int(x) for x in (request.args.get("runs") or "").split(",") if x.isdigit()]
    data = series_mod.build(eid, metrics=[metric] if metric else [],
                            run_ids=runs, x=request.args.get("x", "step"))
    if not data["metrics"]:
        return jsonify({"error": "没有可画的指标"}), 404
    try:
        content, mime = figure_mod.render(
            data, fmt=fmt, title=exp.get("title") or "",
            log=request.args.get("log") in ("1", "true", "yes"))
    except figure_mod.MissingDependency as e:
        # 501 = 服务端「没实现这个能力」，比 503（服务暂不可用）语义更准：
        # 装不装 matplotlib 是部署选择，不是临时故障，别让客户端傻等重试。
        return jsonify({"error": str(e), "hint": "pip install matplotlib",
                        "capability": "figure", "available": False}), 501
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return send_file(BytesIO(content), mimetype=mime,
                     as_attachment=request.args.get("download") in ("1", "true"),
                     download_name="figure.%s" % fmt)


@bp.get("/api/experiments/<int:eid>/stats")
def api_exp_stats(eid):
    exp = own_exp_or_404(eid, "read")
    aggregate = request.args.get("aggregate", "last")
    from core import stats as stats_mod
    from core.analysis import comparability
    runs = [r for r in db.list_runs(eid) if r.get("status") == "finished"]
    for r in runs:
        r["criteria_locked"] = bool(exp.get("criteria_locked"))
    out = stats_mod.experiment_stats(eid, aggregate=aggregate, runs=runs)
    # A2：同一实验的多个 run 也可能不可比（改过超参/换过数据），先判定能不能合并
    out["comparability"] = comparability.compare(
        runs, grid_whitelist=db.batch_param_keys([r["id"] for r in runs]))
    return jsonify(out)


@bp.get("/api/experiments/<int:eid>/roi")
def api_exp_roi(eid):
    """N8：本实验花费 / 相对对照的提升 / 元每点（只读）。"""
    own_exp_or_404(eid, "read")
    from core.analysis import portfolio
    item = portfolio.experiment_roi(eid, uid=g._auth_user["id"])
    if item is None:
        return jsonify({"available": False, "reason": "这个实验还没有可比的 run"})
    return jsonify({"available": True, "item": item,
                    "note": "仅供参考，不构成取舍依据"})


@bp.get("/api/experiments/<int:eid>/sensitivity")
def api_exp_sensitivity(eid):
    """N4：参数敏感性（探索性相关）与下一轮建议网格；只读，不写库。"""
    own_exp_or_404(eid, "read")
    from core.analysis import metric_defs, sensitivity
    metric = str(request.args.get("metric") or "")
    direction = str(request.args.get("direction") or "")
    if not direction and metric:
        direction = metric_defs.direction_for_experiment(eid, metric, default="higher")
    return jsonify(sensitivity.build(
        eid,
        metric=metric,
        direction=direction or "higher",
        uid=g._auth_user["id"],
    ))


@bp.get("/api/experiments/<int:eid>/power")
def api_exp_power(eid):
    """F17：统计功效与最小 run 数建议。

    不传参数时用该实验已完成的 run 自动估：以主指标的 std 与「观测到的组间差」
    （首末两半 run 的均值差）当输入。也可显式传 sd / effect 覆盖。
    """
    own_exp_or_404(eid, "read")
    from core import stats as stats_mod
    runs = [r for r in db.list_runs(eid) if r.get("status") == "finished"]
    metric = str(request.args.get("metric") or "").strip()
    n = len(runs)
    # 优先用显式参数；否则从 run 里估 sd 与效应量
    sd = request.args.get("sd")
    effect = request.args.get("effect")
    if metric and (sd is None or effect is None):
        vals = stats_mod.metric_values(metric, runs, aggregate="last")
        if vals:
            n = len(vals)
            if sd is None:
                sd = stats_mod._std(vals)
            if effect is None and len(vals) >= 4:
                half = len(vals) // 2
                effect = abs(stats_mod._mean(vals[:half]) - stats_mod._mean(vals[half:]))
    try:
        sd_v = float(sd) if sd is not None else 0.0
        eff_v = float(effect) if effect is not None else None
    except (TypeError, ValueError):
        return jsonify({"error": "sd / effect 需为数字"}), 400
    if sd_v <= 0:
        return jsonify({"n": n, "metric": metric, "hint": "还没有足够的 run 方差，先多跑几次再评估功效"} )
    alpha = float(request.args.get("alpha") or 0.05)
    power = float(request.args.get("power") or 0.8)
    out = stats_mod.power_report(n, sd_v, eff_v, alpha=alpha, power=power)
    out["metric"] = metric
    return jsonify(out)


@bp.get("/api/experiments/<int:eid>/cost")
def api_exp_cost(eid):
    """F14：单个实验的 GPU 花费（报告里也写这一份）。"""
    own_exp_or_404(eid, "read")
    return jsonify(db.experiment_gpu_cost(eid))


@bp.get("/api/experiments/<int:eid>/notes")
def api_exp_notes(eid):
    own_exp_or_404(eid, "read")
    return jsonify({"notes": db.experiment_notes(eid)})


@bp.post("/api/experiments/<int:eid>/notes")
def api_add_exp_note(eid):
    """给时间线加一条批注（可绑定某个 run，可 @项目成员）。"""
    own_exp_or_404(eid, "write")
    d = request.get_json(silent=True) or {}
    body = (d.get("body") or "").strip()
    if not body:
        return jsonify({"error": "批注内容不能为空"}), 400
    try:
        rid = int(d.get("run_id") or 0) or None
    except (TypeError, ValueError):
        rid = None
    nid = db.add_note(eid, body, run_id=rid, mentions=d.get("mentions") or [],
                      uid=current_uid())
    return jsonify({"id": nid, "notes": db.experiment_notes(eid)})


@bp.get("/api/experiments/<int:eid>/data-drift")
def api_exp_data_drift(eid):
    """数据指纹漂移：每个 run 当时绑定的数据 vs 项目当前登记，另附项目内版本历史。"""
    exp = own_exp_or_404(eid, "read")
    pid = exp.get("project_id")
    return jsonify({
        "experiment_id": int(eid),
        "runs": db.dataset_drift_by_run(int(eid)),
        "history": db.dataset_fingerprint_history(int(pid)) if pid else [],
    })


@bp.get("/api/experiments")
def api_list_exp():
    q = request.args.get("q", "").strip()
    tags = [t.strip() for t in request.args.get("tags", "").split(",") if t.strip()]
    status = request.args.get("status", "").strip()
    arch = request.args.get("archived", "")
    archived = None if arch == "" else (arch.lower() in ("1", "true", "yes"))
    project_id = request.args.get("project_id", type=int)
    inc_arch_project = request.args.get("include_archived_projects", "") in ("1", "true", "yes")
    # T2：默认 50 条，最多 200；?all=1 保留旧的「全量」行为给内部调用
    if request.args.get("all") in ("1", "true", "yes"):
        limit = None
    else:
        limit = min(max(request.args.get("limit", 50, type=int), 1), 200)
    offset = max(request.args.get("offset", 0, type=int), 0)
    rows = db.list_experiments(search=q, tags=tags, status=status, archived=archived,
                               project_id=project_id,
                               include_archived_projects=inc_arch_project,
                               limit=limit, offset=offset)
    # T34：分页加载时前端要直接拼卡片，这里把徽标文案/样式一并给出，避免前端再维护一份状态表
    for r in rows:
        cls, label = _STATUS_MAP.get(r.get("status"), ("idle", r.get("status") or "未知"))
        r["status_cls"], r["status_label"] = cls, label
    # R1：?with_total=1 时多返回总数与项目组头计数；默认仍返回数组，避免旧调用方回归
    if request.args.get("with_total") in ("1", "true", "yes"):
        summary = db.experiment_home_summary(
            search=q, tags=tags, status=status, archived=archived,
            project_id=project_id, include_archived_projects=inc_arch_project)
        return jsonify({"items": rows, "total": summary["total"],
                        "groups": summary["groups"]})
    return jsonify(rows)


@bp.get("/api/experiments/<int:eid>/ai-outputs")
def api_exp_ai_outputs(eid):
    """R8：实验页「AI 可信」面板懒加载，不再把 80 条输出内联进首屏。"""
    own_exp_or_404(eid, "read")
    return jsonify(db.list_ai_outputs(experiment_id=eid, uid=g._auth_user["id"], limit=80))


@bp.post("/api/experiments/<int:eid>/project")
def api_move_experiment(eid):
    own_exp_or_404(eid, "delete")
    d = request.get_json(force=True) or {}
    pid = int(d.get("project_id") or 0)
    if not pid:
        pid = db.ensure_personal_project(g._auth_user["id"])
    own_project_or_404(pid, "write")
    if not db.set_experiment_project(eid, pid):
        return jsonify({"error": "无法移动实验到该项目"}), 400
    return jsonify({"ok": True, "project_id": pid})


@bp.post("/api/experiments/<int:eid>/tags")
def api_set_exp_tags(eid):
    own_exp_or_404(eid, "write")
    d = request.get_json(force=True) or {}
    raw = d.get("tags", "")
    if isinstance(raw, list):
        tags = [str(t).strip() for t in raw if str(t).strip()][:20]
    else:
        tags = [t.strip() for t in str(raw).split(",") if t.strip()][:20]
    db.update_experiment(eid, tags=",".join(tags))
    db.add_audit(eid, "experiment", "更新标签", {"tags": tags})
    return jsonify({"ok": True, "tags": tags})


@bp.post("/api/experiments/<int:eid>/archive")
def api_archive_exp(eid):
    own_exp_or_404(eid, "write")
    d = request.get_json(force=True) or {}
    archived = 1 if d.get("archived") else 0
    db.update_experiment(eid, archived=archived)
    db.add_audit(eid, "experiment", "归档实验" if archived else "取消归档", {})
    return jsonify({"ok": True, "archived": bool(archived)})


@bp.post("/api/experiments/<int:eid>/mode")
def api_set_mode(eid):
    exp = own_exp_or_404(eid, "write")
    d = request.get_json(force=True) or {}
    mode = d.get("mode")
    if mode not in ("autonomous", "copilot"):
        return jsonify({"error": "mode 只能是 autonomous 或 copilot"}), 400
    if mode == "copilot":
        checkpoint = exp.get("checkpoint") or (
            "run" if exp.get("code_json") else "code" if exp.get("plan_json") else "plan")
    else:
        checkpoint = ""
    db.update_experiment(eid, mode=mode, checkpoint=checkpoint)
    db.add_audit(eid, "experiment", "切换协作模式",
                 {"from": exp.get("mode"), "to": mode, "checkpoint": checkpoint},
                 decision="已切换")
    return jsonify({"ok": True, "mode": mode, "checkpoint": checkpoint})


@bp.post("/api/experiments/<int:eid>/criteria")
def api_save_criteria(eid):
    exp = own_exp_or_404(eid, "write")
    d = request.get_json(force=True) or {}
    criteria = d.get("criteria")
    if isinstance(criteria, str):
        try:
            criteria = json.loads(criteria or "{}")
        except Exception:
            return jsonify({"error": "判据 JSON 格式错误"}), 400
    if not isinstance(criteria, dict):
        return jsonify({"error": "判据必须是对象"}), 400
    reason = str(d.get("reason") or "").strip()
    old = json.loads(exp.get("criteria_json") or "{}")
    history = json.loads(exp.get("criteria_history_json") or "[]")
    changed = json.dumps(old, ensure_ascii=False, sort_keys=True) != \
        json.dumps(criteria, ensure_ascii=False, sort_keys=True)
    if exp.get("criteria_locked") and changed and not reason:
        return jsonify({"error": "判据已锁定，修改时必须说明原因"}), 400
    if changed and exp.get("criteria_locked"):
        history.append({"criteria": old, "locked_at": exp.get("criteria_locked_at"),
                        "reason": reason, "changed_at": db.now()})
    fields = {"criteria_json": json.dumps(criteria, ensure_ascii=False),
              "criteria_history_json": json.dumps(history, ensure_ascii=False)}
    if d.get("lock"):
        fields["criteria_locked"] = 1
        fields["criteria_locked_at"] = exp.get("criteria_locked_at") or db.now()
    db.update_experiment(eid, **fields)
    db.add_audit(eid, "criteria", "保存判据" if not changed else "修改已锁定判据",
                 {"before": old, "after": criteria, "reason": reason,
                  "locked": bool(d.get("lock") or exp.get("criteria_locked"))},
                 decision="已锁定" if d.get("lock") else "已保存")
    return jsonify({"ok": True, "criteria": criteria,
                    "locked": bool(fields.get("criteria_locked", exp.get("criteria_locked")))})


# ---------- N1：假设台账 ----------

@bp.get("/api/experiments/<int:eid>/hypotheses")
def api_list_hypotheses(eid):
    """假设列表 + 每条的建议判定（只读，不改库）。"""
    own_exp_or_404(eid, "read")
    from core.analysis import ledger
    return jsonify(ledger.attach(eid, uid=g._auth_user["id"]))


@bp.post("/api/experiments/<int:eid>/hypotheses")
def api_add_hypothesis(eid):
    own_exp_or_404(eid, "write")
    d = request.get_json(force=True) or {}
    text = str(d.get("text") or "").strip()
    if len(text) < 4:
        return jsonify({"error": "假设至少写 4 个字"}), 400
    hid = db.add_hypothesis(eid, text, metric=d.get("metric") or "",
                            direction=d.get("direction") or "higher",
                            compare_to=d.get("compare_to") or "threshold",
                            threshold=d.get("threshold"),
                            note=d.get("note") or "",
                            uid=g._auth_user["id"])
    db.add_audit(eid, "hypothesis", "新增假设", {"text": text[:200]}, decision="已新增")
    return jsonify({"ok": True, "id": hid})


@bp.patch("/api/hypotheses/<int:hid>")
def api_edit_hypothesis(hid):
    hyp = db.get_hypothesis(hid)
    if not hyp:
        return jsonify({"error": "假设不存在"}), 404
    exp = own_exp_or_404(hyp["experiment_id"], "write")
    d = request.get_json(force=True) or {}
    fields = {}
    if "text" in d:
        text = str(d.get("text") or "").strip()
        if len(text) < 4:
            return jsonify({"error": "假设至少写 4 个字"}), 400
        fields["text"] = text
    for key in ("metric", "note", "direction", "compare_to"):
        if key in d:
            fields[key] = str(d.get(key) or "")
    if "threshold" in d:
        try:
            fields["threshold"] = (None if d.get("threshold") in (None, "")
                                   else float(d["threshold"]))
        except (TypeError, ValueError):
            return jsonify({"error": "阈值必须是数字"}), 400
    if exp.get("criteria_locked") and any(
            k in fields for k in ("text", "metric", "direction", "compare_to", "threshold")):
        return jsonify({"error": "判据已锁定，假设文本与阈值不可修改；可先解锁再改"}), 409
    if not fields:
        return jsonify({"error": "没有要修改的字段"}), 400
    db.update_hypothesis(hid, uid=g._auth_user["id"], **fields)
    db.add_audit(hyp["experiment_id"], "hypothesis", "修改假设", fields, decision="已更新")
    return jsonify({"ok": True})


@bp.post("/api/hypotheses/<int:hid>/decide")
def api_decide_hypothesis(hid):
    """采纳 / 改判：这是唯一会写 status 的入口，并写审计。"""
    hyp = db.get_hypothesis(hid)
    if not hyp:
        return jsonify({"error": "假设不存在"}), 404
    own_exp_or_404(hyp["experiment_id"], "write")
    d = request.get_json(force=True) or {}
    from core.analysis import ledger
    row, err = ledger.decide(hid, str(d.get("status") or ""),
                             uid=g._auth_user["id"], note=str(d.get("note") or ""))
    if err:
        return jsonify({"error": err}), 400
    return jsonify({"ok": True, "hypothesis": row})


@bp.delete("/api/hypotheses/<int:hid>")
def api_delete_hypothesis(hid):
    hyp = db.get_hypothesis(hid)
    if not hyp:
        return jsonify({"error": "假设不存在"}), 404
    exp = own_exp_or_404(hyp["experiment_id"], "write")
    if exp.get("criteria_locked"):
        return jsonify({"error": "判据已锁定，不能删除假设"}), 409
    db.delete_hypothesis(hid, uid=g._auth_user["id"])
    db.add_audit(hyp["experiment_id"], "hypothesis", "删除假设",
                 {"text": str(hyp.get("text") or "")[:200]}, decision="已删除")
    return jsonify({"ok": True})


@bp.post("/api/experiments/<int:eid>/innovation")
def api_save_innovation(eid):
    """换一份文稿：把新抽取的创新点写回实验并记录审计。"""
    own_exp_or_404(eid, "write")
    d = request.get_json(force=True) or {}
    text = str(d.get("innovation") or "").strip()
    if len(text) < 10:
        return jsonify({"error": "创新点描述太短，至少写 10 个字"}), 400
    exp = db.get_experiment(eid)
    db.update_experiment(eid, innovation=text, title=str(d.get("title") or exp["title"]).strip())
    db.add_audit(eid, "experiment", "更换创新点文稿",
                 {"before": exp.get("innovation", "")[:240], "after": text[:240]},
                 decision="已更新")
    db.add_event(eid, None, "已更换创新点文稿，可重新生成方案", kind="stage")
    return jsonify({"ok": True, "innovation": text})


@bp.post("/api/experiments/<int:eid>/review")
def api_run_review(eid):
    own_exp_or_404(eid, "write")
    from core import review
    latest = db.latest_run(eid)
    if not latest:
        return jsonify({"error": "还没有实验结果可审阅"}), 400
    summary = json.loads(latest.get("summary_json") or "{}")
    if not summary:
        return jsonify({"error": "请先生成实验结论"}), 400
    result = review.review_summary(eid, latest["id"], summary)
    if result.get("error"):
        return jsonify(result), 200
    return jsonify({"ok": True, "review": result})


@bp.get("/api/experiments/<int:eid>/audits")
def api_audits(eid):
    own_exp_or_404(eid, "read")
    return jsonify(db.list_audits(eid, 200))


@bp.get("/api/experiments/<int:eid>/usage")
def api_exp_usage(eid):
    own_exp_or_404(eid, "read")
    return jsonify(db.usage_summary(eid))


@bp.get("/api/experiments/<int:eid>")
def api_get_exp(eid):
    exp = own_exp_or_404(eid, "read")
    out = dict(exp)
    out["plan"] = json.loads(exp.get("plan_json") or "null")
    out["code"] = json.loads(exp.get("code_json") or "null")
    out["runs"] = db.list_runs(eid)
    latest = db.latest_run(eid)
    out["latest_run"] = latest
    out["summary"] = json.loads(latest["summary_json"]) if (latest and latest.get("summary_json")) else None
    out["files"] = workspace.list_files(eid)
    out["criteria"] = json.loads(exp.get("criteria_json") or "{}")
    out["criteria_history"] = json.loads(exp.get("criteria_history_json") or "[]")
    out["audits"] = db.list_audits(eid, 100)
    out["ai_outputs"] = db.list_ai_outputs(experiment_id=eid, uid=g._auth_user["id"], limit=80)
    out["usage"] = db.usage_summary(eid)
    out["placement"] = remote_paths.placement(exp, latest)
    # 最近事件，供命令行判断任务是否失败
    evs = db.events_after(eid, 0, 500)[-25:]
    out["events"] = [{"kind": e["kind"], "level": e["level"],
                      "message": e["message"], "ts": e["ts"]} for e in evs]
    return jsonify(out)


@bp.delete("/api/experiments/<int:eid>")
def api_del_exp(eid):
    own_exp_or_404(eid, "delete")
    workspace.cleanup(eid)
    db.delete_experiment(eid)
    return jsonify({"ok": True})


@bp.get("/api/experiments/<int:eid>/baseline")
def api_baseline_list(eid):
    """看这个实验已经带了哪些 baseline 代码文件。"""
    own_exp_or_404(eid, "read")
    files = baseline_files.list_baseline(eid)
    return jsonify({"files": files, "count": len(files),
                    "bytes": sum(f["size"] for f in files)})


@bp.post("/api/experiments/<int:eid>/baseline")
def api_baseline_upload(eid):
    """上传 baseline 代码（多文件 / 整个文件夹 / zip），生成方案时以它为改造起点。"""
    own_exp_or_404(eid, "write")
    # 文件夹上传时字段名是 file:<相对路径>，普通多选是 files / file
    items = baseline_files.collect_uploads(request.files)
    if not items:
        return jsonify({"error": "没有收到代码文件"}), 400
    try:
        res = baseline_files.save_upload(eid, items)
    except ValueError as e:
        return jsonify({"error": crypto.redact(str(e))}), 400
    db.add_audit(eid, "experiment", "上传 baseline 代码",
                 {"count": res["count"], "files": res["files"][:50]}, decision="已上传")
    db.add_event(eid, None, f"已上传 baseline 代码 {res['count']} 个文件", kind="stage")
    return jsonify(res)


@bp.delete("/api/experiments/<int:eid>/baseline")
def api_baseline_clear(eid):
    own_exp_or_404(eid, "write")
    baseline_files.clear(eid)
    db.add_audit(eid, "experiment", "清空 baseline 代码", {}, decision="已清空")
    return jsonify({"ok": True})


@bp.post("/api/experiments/<int:eid>/plan")
def api_plan(eid):
    own_exp_or_404(eid, "write")
    d = request.get_json(force=True) if request.data else {}
    # code_error：上一次生成代码失败的原因。带上它就让方案针对缺失项补全，
    # 而不是重新猜一个题目（前端「按报错补全方案」按钮走这条）。
    code_error = str(d.get("code_error") or "").strip()[:1500]
    bg(eid, "plan", _job_plan, d.get("feedback"), code_error or None)
    return jsonify({"ok": True, "job": "plan"})


@bp.get("/api/experiments/<int:eid>/last-error")
def api_last_error(eid):
    """最近一次后台任务失败信息，页面刷新后用来恢复「按报错重做」入口。"""
    own_exp_or_404(eid, "read")
    kind = (request.args.get("kind") or "code").strip()
    row = db.last_job_error(eid, kind) or {}
    return jsonify({"ok": True, "kind": kind,
                    "error": row.get("error", ""), "at": row.get("at")})


@bp.post("/api/experiments/<int:eid>/code")
def api_code(eid):
    exp = own_exp_or_404(eid, "write")
    blocked = _copilot_gate(exp, "code")
    if blocked:
        return jsonify({"error": blocked}), 409
    d = request.get_json(force=True) if request.data else {}
    host_id = d.get("host_id")
    if not host_id:
        last = db.latest_run(eid)
        host_id = last["host_id"] if last else None
    if exp.get("mode") == "copilot" and exp.get("checkpoint") == "code":
        db.update_experiment(eid, checkpoint="")
    bg(eid, "code", _job_code, d.get("feedback"), host_id)
    return jsonify({"ok": True, "job": "code"})


@bp.get("/api/experiments/<int:eid>/files")
def api_files(eid):
    own_exp_or_404(eid, "read")
    return jsonify(workspace.list_files(eid))


@bp.get("/api/experiments/<int:eid>/file")
def api_read_file(eid):
    own_exp_or_404(eid, "read")
    p = request.args.get("path", "")
    return jsonify({"path": p, "content": workspace.read_file(eid, p)})


@bp.post("/api/experiments/<int:eid>/file")
def api_save_file(eid):
    own_exp_or_404(eid, "write")
    d = request.get_json(force=True)
    path = d["path"]
    before = workspace.read_file(eid, path)
    after = str(d.get("content") or "")
    workspace.save_file(eid, path, after)
    db.add_audit(eid, "code", "修改代码文件",
                 {"path": path, "before": before[:300], "after": after[:300],
                  "bytes_before": len(before), "bytes_after": len(after)},
                 decision="已保存")
    return jsonify({"ok": True})


@bp.post("/api/experiments/<int:eid>/placement")
def api_exp_placement(eid):
    """改「代码放服务器哪个目录」与「数据/模型走哪个下载源」。

    只影响后续运行：已经跑过的 run 保留原 remote_dir，不会把历史代码搬走。
    """
    exp = own_exp_or_404(eid, "write")
    d = request.get_json(force=True) or {}
    fields, changed = {}, {}
    if "remote_subdir" in d:
        try:
            fields["remote_subdir"] = remote_paths.clean_subdir(d.get("remote_subdir"))
        except remote_paths.PathError as e:
            return jsonify({"error": str(e)}), 400
        changed["remote_subdir"] = fields["remote_subdir"]
    if "download_source" in d:
        fields["download_source"] = download_check.normalize_source(d.get("download_source"))
        changed["download_source"] = fields["download_source"]
    if not fields:
        return jsonify({"error": "没有可更新的内容"}), 400
    db.update_experiment(eid, **fields)
    db.add_audit(eid, "experiment", "更新运行位置与下载源", changed, decision="已保存")
    db.add_event(eid, None, "运行位置 / 下载源已更新", kind="stage")
    latest = db.latest_run(eid)
    return jsonify({"ok": True, "placement": remote_paths.placement(
        db.get_experiment(eid) or exp, latest)})


@bp.post("/api/experiments/<int:eid>/repair")
def api_exp_repair(eid):
    """按某次失败运行的真实报错，让 AI 修代码；默认修完直接重跑。"""
    own_exp_or_404(eid, "write")
    d = request.get_json(silent=True) or {}
    try:
        rid = int(d.get("run_id") or 0)
    except (TypeError, ValueError):
        rid = 0
    if not rid:
        row = db.q1("""SELECT id FROM runs WHERE experiment_id=?
                       AND status IN ('failed','lost','stopped')
                       ORDER BY id DESC LIMIT 1""", (eid,))
        rid = int(row["id"]) if row else 0
    if not rid:
        return jsonify({"error": "还没有失败的运行，不需要修复"}), 400
    run = db.get_run(rid)
    if not run or int(run.get("experiment_id") or 0) != eid:
        return jsonify({"error": "运行记录不存在"}), 404
    if str(run.get("status") or "") not in ("failed", "lost", "stopped"):
        return jsonify({"error": "这次运行没有失败，不需要修复"}), 400
    bg(eid, "repair", _job_repair, rid, bool(d.get("rerun", True)))
    return jsonify({"ok": True, "job": "repair", "run_id": rid})


@bp.get("/api/experiment-drafts")
def api_draft_get():
    """读当前用户创建到一半的草稿（一人一份）。"""
    draft = db.get_experiment_draft()
    return jsonify({"draft": draft})


@bp.post("/api/experiment-drafts")
def api_draft_save():
    d = request.get_json(force=True) or {}
    if len(str(d.get("innovation") or "").strip()) < 1 and not str(d.get("title") or "").strip():
        return jsonify({"error": "草稿还是空的，至少写一句想法或标题"}), 400
    did = db.save_experiment_draft(d)
    return jsonify({"ok": True, "id": did,
                    "draft": db.get_experiment_draft()})


@bp.delete("/api/experiment-drafts")
def api_draft_delete():
    db.delete_experiment_draft()
    return jsonify({"ok": True})


@bp.get("/api/experiments/<int:eid>/runs")
def api_runs(eid):
    own_exp_or_404(eid, "read")
    return jsonify(db.list_runs(eid))


def _pending_stream_rows(eid, last_id, uid=None, limit=200):
    """按 seq 取游标之后的落库事件（跨进程补发用）。

    单进程时内存队列已经覆盖，这里通常返回空；web/worker 分离后
    worker 发布的事件只能从 stream_events 读到。
    """
    try:
        rows = db.stream_events_after(eid, last_id, limit=limit, uid=uid)
    except Exception:
        return []
    out = []
    for row in rows:
        try:
            json.loads(row["payload"])
        except Exception:
            continue
        out.append(row)
    return out


@bp.get("/api/experiments/<int:eid>/stream")
def api_stream(eid):
    own_exp_or_404(eid, "read")
    # 浏览器重连会自动带 Last-Event-ID；从事件日志补发，重启也不丢。
    # 前端自管重连（T33）时无法设置请求头，因此也接受 ?last_id= 查询参数。
    last_id = request.headers.get("Last-Event-ID", "").strip() \
        or (request.args.get("last_id") or "").strip()
    last_id = int(last_id) if last_id.isdigit() else 0
    # 生成器在请求上下文弹出之后才被消费，这里先把 uid 抓下来，
    # 否则跨进程补发会按「无用户」查库而查不到任何事件。
    uid = config.current_uid()

    def gen():
        nonlocal last_id
        q = bus.subscribe(eid)
        try:
            yield "retry: 3000\n\n"
            last_ping = time.time()
            # 1) 先补发游标之后的落库事件；没有游标时从最新开始（避免灌满历史）
            if last_id:
                rows = db.stream_events_after(eid, last_id, uid=uid)
                # U10：先告诉前端「这次重连补了多少条」，否则补齐是静默的
                if rows:
                    yield "event: replay\n" + "data: " + json.dumps(
                        {"count": len(rows)}, ensure_ascii=False) + "\n\n"
                for row in rows:
                    try:
                        payload = json.loads(row["payload"])
                    except Exception:
                        continue
                    payload["_id"] = row["id"]
                    last_id = max(last_id, row["id"])
                    yield f"id: {row['id']}\n" + "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"
            else:
                last_id = db.stream_event_cursor(eid, uid=uid)

            while True:
                try:
                    item = q.get(timeout=1.0)
                    eid_val = item.get("_id") or 0
                    # 去重：落库补发过的事件不要再发一次
                    if eid_val and eid_val <= last_id:
                        continue
                    if eid_val:
                        last_id = eid_val
                    yield (f"id: {eid_val}\n" if eid_val else "") + \
                          "data: " + json.dumps(item, ensure_ascii=False) + "\n\n"
                except queue.Empty:
                    # A1：事件由 worker 进程发布时不在本进程内存队列里，
                    # 这里按 seq 轮询落库事件补齐——web / worker 分离后日志也不断档。
                    for row in _pending_stream_rows(eid, last_id, uid=uid):
                        payload = row["payload"]
                        last_id = max(last_id, row["id"])
                        yield f"id: {row['id']}\n" + "data: " + payload + "\n\n"
                    # 5 秒一次心跳：注释行不会触达前端 onmessage，
                    # 但能让服务端在下一次写入时尽快发现客户端已断开（T33 后台暂停后回收）
                    if time.time() - last_ping > 5:
                        yield ": ping\n\n"
                        last_ping = time.time()
        except GeneratorExit:
            pass
        finally:
            bus.unsubscribe(eid, q)
            try:
                db.prune_stream_events(eid, keep=2000, uid=uid)
            except Exception:
                pass
    return Response(gen(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                             "Connection": "keep-alive"})


@bp.get("/api/terminal/<int:hid>/experiments")
def api_terminal_experiments(hid):
    """T-05：该主机上跑过的实验与运行记录，供终端并行看实验用。"""
    own_host_or_404(hid)
    u = auth.current_user()
    limit = min(50, max(1, request.args.get("limit", type=int) or 15))
    return jsonify({
        "ok": True,
        "experiments": db.list_host_experiments(hid, u["id"], limit=limit),
        "runs": db.list_runs_by_host(hid, u["id"], limit=limit),
    })


@bp.post("/api/experiments/<int:eid>/push")
def api_experiment_push(eid):
    own_exp_or_404(eid, "write")
    d = request.get_json(force=True) or {}
    rid = d.get("config_id")
    repo = str(d.get("repo_full_name") or "").strip()
    branch = str(d.get("default_branch") or "main").strip() or "main"
    token = str(d.get("token") or "").strip()

    row = db.get_git_remote(rid) if rid else None
    if not row and repo:
        row = db.get_git_remote_by_repo(repo)
    if not row:
        return jsonify({"error": "请先在设置页配置 GitHub 仓库"}), 400

    repo = row["repo_full_name"]
    branch = branch or row["default_branch"] or "main"
    if token:
        plain = token
    else:
        plain = crypto.decrypt(row["token_enc"])
    if not plain:
        return jsonify({"error": "Token 解密失败，请重新配置"}), 400

    runs = db.list_runs(eid)
    run = next((r for r in runs if str(r.get("id")) == str(d.get("run_id"))), None) if d.get("run_id") else None
    run = run or next((r for r in runs if r.get("git_sha")), None)
    if not run or not run.get("git_sha"):
        return jsonify({"error": "该实验还没有代码快照，请先运行一次实验"}), 400

    warnings = gitlineage.scan_workspace(eid)
    if warnings and not d.get("ack_sensitive"):
        return jsonify({"error": "代码中疑似包含敏感信息，请确认后再推送",
                        "warnings": warnings, "need_ack": True}), 200

    try:
        gitlineage.validate_branch(branch)
        sha = gitlineage.push_snapshot(eid, repo, plain, branch)
    except (RuntimeError, ValueError) as e:
        db.add_audit(eid, "git", "push_failed",
                     {"repo": repo, "branch": branch, "error": str(e)})
        return jsonify({"error": str(e)}), 500

    url = gitlineage.remote_commit_url(repo, sha)
    db.update_run(run["id"], remote_url=url, remote_sha=sha)
    db.add_audit(eid, "git", "push",
                 {"repo": repo, "branch": branch, "sha": sha, "url": url},
                 decision="已推送到 GitHub", run_id=run["id"])
    bus.note(eid, f"代码快照已推送到 GitHub：{repo}", "info", run["id"])
    return jsonify({"ok": True, "sha": sha, "url": url, "repo": repo,
                    "warnings": warnings})


@bp.get("/api/experiments/<int:eid>/shares")
def api_list_shares(eid):
    own_exp_or_404(eid, "share")
    return jsonify([_share_public(s) for s in db.list_share_links(eid)])


@bp.post("/api/experiments/<int:eid>/shares")
def api_create_share(eid):
    own_exp_or_404(eid, "share")
    d = request.get_json(force=True) or {}
    try:
        p = _share_params(d)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    token = auth.make_share_token()
    db.add_share_link(token, eid, password_hash=p["password_hash"], salt=p["salt"],
                      expires_at=p["expires_at"], max_views=p["max_views"],
                      redact=p["redact"])
    db.add_audit(eid, "share", "创建分享链接",
                 {"ttl_hours": p["ttl_hours"], "password": p["password"],
                  "max_views": p["max_views"], "redact": bool(p["redact"])})
    return jsonify({"ok": True, "share": _share_public(db.get_share_link(token))})


@bp.get("/api/experiments/<int:eid>/guard")
def api_guard_get(eid):
    own_exp_or_404(eid, "read")
    return jsonify(db.list_guard_config(eid))


@bp.post("/api/experiments/<int:eid>/guard")
def api_guard_set(eid):
    own_exp_or_404(eid, "write")
    d = request.get_json(force=True) or {}
    if "rules" in d:
        raw = d.get("rules")
        if not isinstance(raw, list):
            return _fail("rules 必须是数组", 400)
    else:
        # 只保存「运行上限」时保留既有指标规则，不必重传 rules
        raw = (db.list_guard_config(eid) or {}).get("rules") or []
    rules = []
    for r in raw[:10]:
        if not isinstance(r, dict):
            continue
        kind = r.get("type")
        metric = str(r.get("metric") or "").strip()[:60]
        if kind not in ("no_improve", "threshold", "nan") or not metric:
            continue
        row = {"type": kind, "metric": metric}
        if kind == "threshold":
            try:
                row["value"] = float(r.get("value"))
            except (TypeError, ValueError):
                continue
            row["cmp"] = r.get("cmp") if r.get("cmp") in (
                ">", ">=", "<", "<=", "==", "!=") else ">="
            try:
                row["steps"] = max(1, min(50, int(r.get("steps") or 1)))
            except (TypeError, ValueError):
                row["steps"] = 1
        else:
            try:
                row["steps"] = max(2, min(200, int(r.get("steps") or (
                    10 if kind == "no_improve" else 5))))
            except (TypeError, ValueError):
                row["steps"] = 10 if kind == "no_improve" else 5
            if kind == "no_improve":
                row["direction"] = "min" if r.get("direction") == "min" else "max"
                try:
                    row["tol"] = abs(float(r.get("tol") or 0))
                except (TypeError, ValueError):
                    row["tol"] = 0
        rules.append(row)
    auto = d.get("auto_heal")
    # J6：运行上限段（默认空 = 不启用；现有指标护栏行为不变）
    raw_limits = d.get("limits") if "limits" in d else None
    limits = None
    warnings = []
    if raw_limits is not None:
        if not isinstance(raw_limits, dict):
            return _fail("limits 必须是对象（max_runtime_sec / max_cost / max_deadline）", 400)
        from core.analysis import guard as guard_mod
        try:
            runtime = float(raw_limits.get("max_runtime_sec") or 0)
            cost = float(raw_limits.get("max_cost") or 0)
        except (TypeError, ValueError):
            return _fail("运行上限的时长与成本必须是数字", 400)
        if runtime < 0 or cost < 0:
            return _fail("运行上限不能为负数", 400)
        if runtime > 30 * 86400 or cost > 1e9:
            return _fail("运行上限过大：时长最多 30 天、成本最多 1e9", 400)
        limits = {"max_runtime_sec": int(runtime) if runtime > 0 else 0,
                  "max_cost": cost if cost > 0 else 0.0,
                  "max_deadline": bool(raw_limits.get("max_deadline"))}
        if limits["max_cost"] > 0:
            # 主机单价为 0 时 max_cost 不启用：保存前明确提示
            price = None
            try:
                lr = db.latest_run(eid)
                hid = int((lr or {}).get("host_id") or exp_extra_host(eid) or 0)
                host = db.get_host(hid) if hid else None
                if host is not None:
                    price = float(host.get("gpu_price_per_hour") or 0)
            except Exception:
                price = None
            warnings = guard_mod.limits_warnings(limits, price=price)
    db.set_guard_config(eid, rules, None if auto is None else bool(auto),
                        limits=limits)
    db.add_audit(eid, "guard", "更新指标护栏",
                 {"rules": rules, "limits": limits,
                  "auto_heal": None if auto is None else bool(auto)},
                 decision="已保存")
    out = {"ok": True, "guard": db.list_guard_config(eid), "warnings": warnings}
    if warnings:
        out["warning"] = warnings[0]
    return jsonify(out)


def exp_extra_host(eid):
    """运行上限提示用：实验默认执行主机（没有最近 run 时兜底）。"""
    exp = db.get_experiment(eid) or {}
    return int(exp.get("default_host_id") or 0)


@bp.post("/api/experiments/<int:eid>/stats")
def api_exp_stats_save(eid):
    own_exp_or_404(eid, "read")
    d = request.get_json(force=True) or {}
    metric = str(d.get("metric") or "").strip()
    groups = d.get("groups")
    if not metric or not isinstance(groups, dict) or len(groups) < 2:
        return _fail("需要指标名与至少两组 run", 400)
    runs = {r["id"]: r for r in db.list_runs(eid)}
    resolved = {}
    for label, ids in list(groups.items())[:8]:
        picked = [runs[i] for i in _ids_arg(ids, limit=200) if i in runs]
        if picked:
            resolved[str(label)[:40]] = picked
    if len(resolved) < 2:
        return _fail("有效分组不足两组", 400)
    res = stats_mod.compare_many(metric, resolved,
                                 aggregate=d.get("aggregate", "last"),
                                 method=d.get("method") or "holm")
    # F18：组间数据集版本不一致时，指标对比不可直接采信
    res["data_versions"] = db.dataset_version_conflicts(resolved)
    # A2：门禁——存在 blocker 时保留均值，但不给 p 值（不静默给假数）
    from core.analysis import comparability
    flat = [r for rs in resolved.values() for r in rs]
    comp = comparability.compare_groups(
        resolved, grid_whitelist=db.batch_param_keys([r["id"] for r in flat]))
    res["comparability"] = comp
    if not comp["test_allowed"]:
        for row in res.get("comparisons") or []:
            for key in ("p_t", "p_u", "p_adjusted"):
                if key in row:
                    row[key] = None
            for key in ("significant", "significant_adjusted"):
                if key in row:
                    row[key] = False
            row["blocked"] = True
        res["blocked"] = True
        res["blocked_reason"] = comp["summary"] or "存在不可比因素，已拒绝给出 p 值"
    res["captured_at"] = db.now()
    # U4：叠加图「就地比较」只要速看，dry_run 时不写 run.stats_json、不写审计
    if d.get("dry_run"):
        res["dry_run"] = True
        return jsonify(res)
    latest = db.latest_run(eid)
    if latest:
        db.update_run(latest["id"], uid=g._auth_user["id"],
                      stats_json=json.dumps(res, ensure_ascii=False))
        db.add_audit(eid, "stats", "统计对比写入报告",
                     {"metric": metric, "method": res.get("method"),
                      "groups": list(resolved)}, decision="已写入")
        db.add_event(eid, latest["id"], "统计对比已写入报告", kind="stage")
    return jsonify(res)


def _compare_csv(cmp):
    """页面表格的同一份数据：一行一个实验，每个指标拆成 均值 / 标准差 / run 数。"""
    header = ["实验", "实验ID", "状态", "项目", "已结束 run", "seed", "Python", "GPU",
              "数据集", "代码快照"]
    for n in cmp["metric_names"]:
        header += ["%s 均值" % n, "%s 标准差" % n, "%s run 数" % n]
    rows = []
    for it in cmp["experiments"]:
        ds = "；".join("%s=%s" % (d.get("name") or d.get("id") or "?", d.get("version") or "-")
                       for d in it["datasets"]) or ""
        row = [it["title"], it["id"], it["status"], it["project_name"],
               it["finished_count"], it["seed"], it["python"], it["gpu"],
               ds, (it["git_sha"] or "")[:8]]
        for n in cmp["metric_names"]:
            m = it["metrics"].get(n) or {}
            row += [m.get("mean", ""), m.get("std", ""), m.get("n", "")]
        rows.append(row)
    return header, rows


@bp.get("/api/experiments/compare")
def api_exp_compare():
    ids = _compare_ids(request.args.get("ids"))
    cmp = db.compare_experiments(ids, uid=g._auth_user["id"])
    if not cmp:
        return jsonify({"error": "请选择 2–5 个有权限的实验"}), 400
    # J3：跨实验对比页同时带消融表（有消融批次时才出现）
    try:
        from core.analysis import ablation as ablation_mod
        cmp["ablations"] = {str(x["id"]): ablation_mod.report_section(int(x["id"]), limit=3)
                            for x in (cmp.get("experiments") or [])}
    except Exception:
        cmp["ablations"] = {}
    return jsonify(cmp)


@bp.get("/api/experiments/compare.csv")
def api_exp_compare_csv():
    ids = _compare_ids(request.args.get("ids"))
    cmp = db.compare_experiments(ids, uid=g._auth_user["id"])
    if not cmp:
        return jsonify({"error": "请选择 2–5 个有权限的实验"}), 400
    header, rows = _compare_csv(cmp)
    return _csv_response(header, rows,
                         "compare-%s.csv" % "-".join(str(i) for i in cmp["ids"]))
