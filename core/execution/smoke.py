"""第二十版 H3：开跑前试跑（smoke run）。

两件事，严格分开：
1. **静态兜底**：不启动任何训练代码，只编译 .py、确认入口存在、复用环境体检的
   依赖 / 路径检查。页面文案必须写「仅静态检查，未实际启动」。
2. **真正的试跑**：生成代码按 `REKIT_SMOKE=1` 契约把步数截到 1–2 步、跳过外部
   副作用、输出到 smoke/ 目录，正常结束打印 `@@SMOKE_OK`。试跑走现有 runner /
   监控 / 队列，只是 purpose='smoke'：指标不入 metrics、不进统计与报告。

这里只放「判定与解析」的纯逻辑；建 run、预扣预算在 web/runs.py，收尾写
smoke_json 在 monitor._finish，避免把执行链路复制一份。
"""
import json
import re

# 生成代码里出现这个环境变量名，才认为它支持试跑契约
SUPPORT_MARK = "REKIT_SMOKE"
# 试跑成功标记（生成代码在正常结束时打印）
OK_MARK = "@@SMOKE_OK"
SMOKE_TIMEOUT_SEC = 600          # 默认 10 分钟
SMOKE_BUDGET_RATIO = 0.1         # 按正式预估的 1/10 预扣
SMOKE_TAIL_LINES = 50


def supports_smoke(code):
    """代码里是否写了 REKIT_SMOKE 分支。

    只认代码内容，不猜；baseline / 用户自己的代码没写就走静态兜底，
    绝不显示「试跑通过」。
    """
    for f in ((code or {}).get("files") or []):
        if not isinstance(f, dict):
            continue
        path = str(f.get("path") or "")
        if not path.endswith(".py"):
            continue
        if SUPPORT_MARK in str(f.get("content") or ""):
            return True
    return False


def _syntax_items(code):
    """编译每个 .py：语法错误在本地就能发现，不用排队等执行机。"""
    items = []
    for f in ((code or {}).get("files") or []):
        if not isinstance(f, dict):
            continue
        path = str(f.get("path") or "")
        if not path.endswith(".py"):
            continue
        content = str(f.get("content") or "")
        try:
            compile(content, path, "exec")
            items.append({"key": "syntax:%s" % path, "label": "语法 %s" % path,
                          "status": "ok", "detail": "编译通过"})
        except SyntaxError as exc:
            items.append({
                "key": "syntax:%s" % path, "label": "语法 %s" % path, "status": "fail",
                "detail": "第 %s 行：%s" % (exc.lineno or "?", exc.msg or "语法错误"),
                "fix": "修正该文件后再试"})
        except Exception as exc:            # 极少见：内容不是合法文本
            items.append({"key": "syntax:%s" % path, "label": "语法 %s" % path,
                          "status": "fail", "detail": str(exc)[:200]})
    return items


def static_check(experiment_id, code, host_id=0, dataset_ids=None, uid=None):
    """不启动代码的兜底检查。返回 {mode:'static', started:False, ok, items, summary}。

    envcheck 是只读检查，异常一律降级成 warn，不把体检自身的问题算成代码问题。
    """
    items = _syntax_items(code)
    entry = str((code or {}).get("entry") or "main.py")
    paths = {str(f.get("path") or "") for f in ((code or {}).get("files") or [])
             if isinstance(f, dict)}
    if entry in paths:
        items.append({"key": "entry", "label": "入口文件", "status": "ok",
                      "detail": "%s 存在" % entry})
    else:
        items.append({"key": "entry", "label": "入口文件", "status": "fail",
                      "detail": "缺少入口文件 %s" % entry,
                      "fix": "生成代码或补一个 %s" % entry})
    if not any(str(f.get("path") or "").endswith(".py")
               for f in ((code or {}).get("files") or []) if isinstance(f, dict)):
        items.append({"key": "python_files", "label": "Python 文件", "status": "fail",
                      "detail": "没有 .py 文件"})
    # 依赖 / 数据路径：复用 E5 体检，只读；失败降级成 warn
    if host_id:
        try:
            from core.execution import envcheck
            result = envcheck.run(experiment_id, host_id,
                                  dataset_ids=dataset_ids or [],
                                  params={"gpu_gb": None, "disk_gb": None,
                                          "ports": []},
                                  force=True, uid=uid)
            for c in (result.get("checks") or []):
                if c.get("key", "").startswith(("dep", "data")):
                    items.append({
                        "key": "env:%s" % c.get("key"), "label": c.get("label") or "环境",
                        "status": "warn" if c.get("status") == "fail" else c.get("status"),
                        "detail": "（仅静态检查）" + str(c.get("detail") or ""),
                        "fix": c.get("fix") or ""})
        except Exception as exc:
            items.append({"key": "envcheck", "label": "环境体检", "status": "warn",
                          "detail": "体检未完成：%s" % str(exc)[:160],
                          "fix": "可稍后重试；这不是代码本身的问题"})
    fails = [i for i in items if i["status"] == "fail"]
    ok = not fails
    return {
        "mode": "static",
        "started": False,
        "ok": ok,
        "items": items,
        "failed_items": fails,
        "summary": ("仅静态检查，未实际启动：%s"
                    % ("发现 %d 个阻塞项" % len(fails) if fails
                       else "语法与入口检查未发现阻塞项")),
        "note": "仅静态检查，未实际启动；不能证明第一个 batch 能跑通。",
    }


_ERROR_PATTERNS = (
    (re.compile(r"^(?:\w+\.)*(\w*Error|\w*Exception):\s*(.+)$"), "错误"),
    (re.compile(r"FileNotFoundError|No such file or directory", re.I), "路径"),
    (re.compile(r"ModuleNotFoundError|ImportError", re.I), "依赖"),
    (re.compile(r"RuntimeError: (?:CUDA|out of memory)|out of memory", re.I), "显存"),
    (re.compile(r"Traceback \(most recent call last\)"), "traceback"),
)


def analyze_log(lines):
    """从日志行里找试跑结论：成功标记 / traceback 摘要 / 最后错误行。

    返回 {ok, marker, error_line, error_kind, traceback_tail, tail}。
    """
    lines = [str(x).rstrip("\r") for x in (lines or []) if str(x).strip()]
    tail = lines[-SMOKE_TAIL_LINES:]
    marker = any(OK_MARK in ln for ln in lines)
    error_line, error_kind = "", ""
    for ln in reversed(lines):
        for pat, kind in _ERROR_PATTERNS:
            if pat.search(ln):
                if not error_line:
                    error_line, error_kind = ln.strip()[:800], kind
                break
        if error_line:
            break
    tb, joined = [], "\n".join(lines)
    idx = joined.rfind("Traceback (most recent call last)")
    if idx >= 0:
        tb = joined[idx:].splitlines()[-12:]
    return {
        "ok": bool(marker),
        "marker": OK_MARK if marker else "",
        "error_line": error_line,
        "error_kind": error_kind,
        "traceback_tail": tb,
        "tail": tail,
    }


def result_from_log(lines, exit_code=None, duration=None, timed_out=False):
    """把日志解析成写进 runs.smoke_json 的结论。"""
    parsed = analyze_log(lines)
    ok = bool(parsed["ok"]) and str(exit_code or "0") in ("0", "", "None")
    reasons = []
    if timed_out:
        reasons.append("试跑超时（超过 10 分钟），已按停止逻辑收尾")
    if not parsed["ok"]:
        reasons.append("没有看到 %s 成功标记" % OK_MARK)
    if exit_code not in (None, "", "0"):
        reasons.append("进程退出码 %s" % exit_code)
    if parsed["error_line"]:
        reasons.append(parsed["error_line"])
    metrics = {}
    metric_re = re.compile(r"@@METRIC\s+(.+)$")
    for ln in (lines or []):
        m = metric_re.search(str(ln))
        if not m:
            continue
        body = m.group(1).strip()
        try:
            if body.startswith("{"):
                d = json.loads(body)
            else:
                d = dict(re.findall(r"(\w+)\s*=\s*\"?([^\s\"]+)\"?", body))
            name = d.get("name")
            if name:
                metrics[str(name)] = float(d.get("value"))
        except Exception:
            continue
    return {
        "ok": ok,
        "mode": "run",
        "started": True,
        "timed_out": bool(timed_out),
        "exit_code": str(exit_code or ""),
        "duration_sec": int(duration or 0),
        "reason": "；".join(reasons)[:600],
        "error_kind": parsed["error_kind"],
        "error_line": parsed["error_line"],
        "traceback_tail": parsed["traceback_tail"],
        "log_tail": parsed["tail"],
        "metrics": metrics,
        "checked_at": None,
        "note": "试跑只验证能启动、第一个 batch 能过，不验证效果。",
    }


def load_result(run):
    """读 smoke_json；没有就返回 None（老 run / 未收尾）。"""
    try:
        data = json.loads((run or {}).get("smoke_json") or "{}")
    except Exception:
        return None
    return data or None


def requires_smoke(project_id):
    """项目级「正式运行前必须试跑」开关，默认关。"""
    if not project_id:
        return False
    from core import db
    row = db.q1("SELECT COALESCE(require_smoke,0) AS v FROM projects WHERE id=?",
                (int(project_id),))
    return bool((row or {}).get("v"))


def last_passed(experiment_id):
    """最近一次通过的试跑（正式运行前置条件用）。"""
    from core import db
    row = db.q1("""SELECT * FROM runs WHERE experiment_id=? AND purpose='smoke'
                   AND status='finished' ORDER BY id DESC LIMIT 1""",
                (int(experiment_id),))
    if not row:
        return None
    data = load_result(dict(row))
    if data and data.get("ok"):
        return dict(row)
    return None
