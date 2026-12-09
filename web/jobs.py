"""后台生成任务：方案 / 代码 / LLM 用量记账。

这些函数以前在 app.py 顶部，被「生成」路由、卡卡副驾驶、终端问答三处共用，
拆域时挪到这里做唯一实现，避免 routes 之间互相 import。
"""
import json

from core import bus, coder, db, diagnose, llm, planner, workspace
from core.ai import repair as repair_mod
from core.infra import baseline_files


def _record_llm_usage(stage, exp_id, run_id=None):
    usage = llm.last_usage()
    if not usage:
        return
    db.add_usage(stage, usage.get("model", ""), usage.get("prompt_tokens", 0),
                 usage.get("completion_tokens", 0),
                 request_id=usage.get("request_id", ""),
                 experiment_id=exp_id, run_id=run_id)


def _job_plan(exp_id, feedback=None, code_error=None):
    exp = db.get_experiment(exp_id)
    bus.note(exp_id, "正在解析创新点，生成实验方案…")
    # 有 baseline 代码时，方案要围绕「在它上面改哪里」来写
    baseline = baseline_files.summary(exp_id)
    if baseline:
        bus.note(exp_id, "已带上 baseline 代码作为改造起点")
    # 从代码生成的报错重做方案：以现有方案为底稿，只补被报错点出来的空白
    previous_plan = None
    if code_error:
        try:
            previous_plan = json.loads(exp.get("plan_json") or "{}") or None
        except ValueError:
            previous_plan = None
        bus.note(exp_id, "按上次生成代码的报错，补全方案里缺的指标 / 基线 / 实现细节")
    bus.note(exp_id, "模型正在拆解假设、数据集、指标与对照组…")
    try:
        if code_error:
            plan = planner.make_plan(exp["innovation"], feedback=feedback, baseline=baseline,
                                     previous_plan=previous_plan, code_error=code_error)
        else:
            plan = planner.make_plan(exp["innovation"], feedback=feedback, baseline=baseline)
    except llm.LLMError as e:
        if "还没配置" in str(e) or "API Key" in str(e):
            plan = planner.fallback_plan(exp["innovation"])
            bus.note(exp_id, "LLM 未配置，已用通用模板生成方案（配置后可重新生成）", "warn")
        else:
            raise
    _record_llm_usage("plan", exp_id)
    db.update_experiment(exp_id, plan_json=json.dumps(plan, ensure_ascii=False),
                         status="planned", title=exp["title"])
    try:
        from core import ai_trust
        ai_trust.record_output(exp_id, None, "plan", plan,
                               {"experiment_id": exp_id}, uid=exp.get("user_id"))
    except Exception:
        pass
    db.add_audit(exp_id, "plan", "生成方案",
                 {"before": exp.get("plan_json") or "", "after": plan.get("title") or "",
                  "feedback": feedback or "",
                  "code_error": (code_error or "")[:800]}, decision="已生成")
    if exp.get("mode") == "copilot":
        db.update_experiment(exp_id, checkpoint="code")
    bus.note(exp_id, f"方案已生成：{plan['title']}")
    db.add_event(exp_id, None, f"实验方案已生成：{plan['title']}", kind="stage")


def _job_code(exp_id, feedback=None, host_id=None):
    exp = db.get_experiment(exp_id)
    plan = json.loads(exp.get("plan_json") or "{}")
    if not plan:
        raise ValueError("请先生成实验方案")
    host = db.get_host(host_id) if host_id else None
    bus.note(exp_id, "正在编写实验代码…")
    baseline = baseline_files.summary(exp_id)
    if baseline:
        bus.note(exp_id, "在 baseline 代码基础上改造")
    source = (exp.get("download_source") or "").strip()
    if source:
        labels = {"hf": "HuggingFace", "hf-mirror": "HF 镜像", "modelscope": "魔搭 ModelScope"}
        bus.note(exp_id, "数据 / 模型按「%s」下载" % labels.get(source, source))
    try:
        code = coder.generate_code(
            plan, python_bin=(host or {}).get("python_bin", "python3"),
            gpu=bool((host or {}).get("gpu")), feedback=feedback,
            baseline=baseline, download_source=source,
            # 流式生成时把「正在写哪个 py」实时推给页面，别让用户干等
            on_progress=lambda msg: bus.note(exp_id, msg))
    except llm.LLMError as e:
        if "API Key" in str(e) or "还没配置" in str(e):
            code = coder.fallback_code(plan)
            bus.note(exp_id, "LLM 未配置，已生成占位实验代码（可手动替换）", "warn")
        elif "返回为空" in str(e) or "结构不完整" in str(e):
            # 方案太简单 / 模型偶发空返回：仍给一份可跑的占位代码，避免按钮“没反应”
            code = coder.fallback_code(plan)
            bus.note(exp_id, f"{e}；已生成占位代码，可补全方案后点「重新生成代码」", "warn")
        else:
            raise
    _record_llm_usage("code", exp_id)
    old_files = [f.get("path") for f in json.loads(exp.get("code_json") or "{}").get("files", [])]
    workspace.write_files(exp_id, code)
    db.update_experiment(exp_id, code_json=json.dumps(code, ensure_ascii=False), status="coded")
    try:
        from core import ai_trust
        ai_trust.record_output(exp_id, None, "code",
                               {"files": [f["path"] for f in code.get("files", [])],
                                "entry": code.get("entry", ""), "notes": code.get("notes", "")},
                               {"experiment_id": exp_id}, uid=exp.get("user_id"))
    except Exception:
        pass
    db.add_audit(exp_id, "code", "生成代码",
                 {"before_files": old_files,
                  "after_files": [f.get("path") for f in code.get("files", [])],
                  "feedback": feedback or ""}, decision="已生成")
    if exp.get("mode") == "copilot":
        db.update_experiment(exp_id, checkpoint="run")
    bus.note(exp_id, f"代码已生成，共 {len(code['files'])} 个文件")
    db.add_event(exp_id, None, f"代码已生成：{', '.join(f['path'] for f in code['files'])}", kind="stage")


# ---------------- AI 修复：跑崩后按报错改代码（可选自动重跑） ----------------

def _latest_failed_run(exp_id):
    return db.q1("""SELECT * FROM runs WHERE experiment_id=?
                    AND status IN ('failed','lost','stopped')
                    ORDER BY id DESC LIMIT 1""", (int(exp_id),))


def _job_repair(exp_id, run_id=None, rerun=True, auto=False):
    """读这次失败的日志/诊断，让 AI 修代码；rerun=True 时修复后直接重跑。"""
    exp = db.get_experiment(exp_id)
    if not exp:
        raise ValueError("实验不存在")
    try:
        plan = json.loads(exp.get("plan_json") or "{}")
    except ValueError:
        plan = {}
    try:
        code = json.loads(exp.get("code_json") or "{}")
    except ValueError:
        code = {}
    if not code.get("files"):
        raise ValueError("还没有实验代码，无法修复")

    run = db.get_run(run_id) if run_id else _latest_failed_run(exp_id)
    if not run or int(run.get("experiment_id") or 0) != int(exp_id):
        raise ValueError("找不到这次失败的运行记录")
    if str(run.get("status") or "") not in ("failed", "lost", "stopped"):
        raise ValueError("这次运行没有失败，不需要修复")

    try:
        diagnosis = json.loads(run.get("diagnosis_json") or "{}")
    except ValueError:
        diagnosis = {}
    if not diagnosis:
        diagnosis = diagnose.diagnose(run.get("log_tail"), run.get("exit_code"),
                                      run.get("status")) or {}
    failure = {
        "log_tail": run.get("log_tail") or "",
        "exit_code": run.get("exit_code") or "",
        "status": run.get("status") or "",
        "diagnosis": diagnosis,
    }

    bus.note(exp_id, "正在根据失败日志定位问题…", run_id=run_id)
    try:
        new_code = repair_mod.repair_code(
            plan, code, failure,
            on_progress=lambda msg: bus.note(exp_id, msg, run_id=run_id))
    except llm.LLMError:
        if auto:
            db.add_event(exp_id, run_id, "AI 自动修复失败，已保留原代码", kind="error",
                         level="error")
        raise
    _record_llm_usage("repair", exp_id, run_id=run_id)

    old_paths = [f.get("path") for f in code.get("files") or []]
    workspace.write_files(exp_id, new_code)
    db.update_experiment(exp_id, code_json=json.dumps(new_code, ensure_ascii=False),
                         status="coded")
    try:
        from core import ai_trust
        ai_trust.record_output(exp_id, run_id, "repair",
                               {"files": [f["path"] for f in new_code["files"]],
                                "notes": new_code.get("notes") or ""},
                               {"experiment_id": exp_id, "run_id": run_id,
                                "source": "failed_run"}, uid=exp.get("user_id"))
    except Exception:
        pass
    db.add_audit(exp_id, "code", "AI 按失败日志修复代码",
                 {"run_id": run_id, "before_files": old_paths,
                  "after_files": [f["path"] for f in new_code["files"]],
                  "notes": new_code.get("notes") or "", "auto": bool(auto)},
                 decision="已修复", run_id=run_id)
    db.add_event(exp_id, run_id, "AI 已按失败日志修复代码", kind="stage")
    bus.note(exp_id, "代码已修复：%s" % new_code.get("notes", ""), run_id=run_id)

    if not rerun:
        return None

    host_id = int(run.get("host_id") or exp.get("default_host_id") or 0)
    if not host_id:
        bus.note(exp_id, "代码已修复，但没有可用的运行主机，请手动运行", "warn", run_id)
        return None

    from web.deps import _job_run, _max_active_runs
    active, limit = db.active_run_count(), _max_active_runs()
    if active >= limit:
        bus.note(exp_id, "代码已修复，但当前有 %s 个运行在跑（上限 %s），请稍后手动运行"
                 % (active, limit), "warn", run_id)
        return None

    # 用修复后的代码重新锁一次快照并启动 run；失败时保留修复结果，不丢代码
    from web.runs import _create_run_row
    try:
        nrid, seed, _sha, _snapshot = _create_run_row(exp_id, exp, host_id, new_code)
    except Exception as e:
        bus.note(exp_id, "代码已修复，但重新创建 run 失败：%s" % e, "error", run_id)
        raise
    db.add_event(exp_id, nrid, "AI 修复完成，开始重跑", kind="heal")
    bus.status(exp_id, "running", nrid)
    try:
        _job_run(exp_id, nrid, host_id, new_code, seed=seed)
    except Exception as e:
        db.update_run(nrid, status="failed")
        db.update_experiment(exp_id, status="failed")
        db.add_event(exp_id, nrid, "AI 修复后重跑启动失败：%s" % e, kind="error", level="error")
        raise
    bus.note(exp_id, "修复完成，已重新启动 run #%s" % nrid, run_id=nrid)
    return nrid
