"""后台生成任务：方案 / 代码 / LLM 用量记账。

这些函数以前在 app.py 顶部，被「生成」路由、卡卡副驾驶、终端问答三处共用，
拆域时挪到这里做唯一实现，避免 routes 之间互相 import。
"""
import json

from core import bus, coder, db, llm, planner, workspace
from core.infra import baseline_files


def _record_llm_usage(stage, exp_id, run_id=None):
    usage = llm.last_usage()
    if not usage:
        return
    db.add_usage(stage, usage.get("model", ""), usage.get("prompt_tokens", 0),
                 usage.get("completion_tokens", 0),
                 request_id=usage.get("request_id", ""),
                 experiment_id=exp_id, run_id=run_id)


def _job_plan(exp_id, feedback=None):
    exp = db.get_experiment(exp_id)
    bus.note(exp_id, "正在解析创新点，生成实验方案…")
    # 有 baseline 代码时，方案要围绕「在它上面改哪里」来写
    baseline = baseline_files.summary(exp_id)
    if baseline:
        bus.note(exp_id, "已带上 baseline 代码作为改造起点")
    try:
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
                  "feedback": feedback or ""}, decision="已生成")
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
    try:
        code = coder.generate_code(plan, python_bin=(host or {}).get("python_bin", "python3"),
                                   gpu=bool((host or {}).get("gpu")), feedback=feedback,
                                   baseline=baseline)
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
