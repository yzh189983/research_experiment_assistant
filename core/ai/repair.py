"""失败后按真实报错让 AI 修代码（跑崩 → 改代码 → 重跑）。

和 `coder.generate_code` 的区别：
- 输入不是「从零写」，而是「现有代码 + 这次到底怎么崩的」；
- 只改导致失败的地方，保留实验设计（指标名、baseline/消融、数据兜底）；
- 输出的是被改动文件的完整内容，允许只返回改过的文件，再由这里合并回原代码集。

LLM 不可用或连续返回坏 JSON 时抛 `llm.LLMError`，由调用方转成诊断卡建议，
不会静默改坏代码。
"""
import json
import re

from core import llm
from core.ai import coder
from core.infra import textfix

SYSTEM = """你是资深科研工程师（ML/CV/NLP 方向），擅长根据线上报错修复实验代码。
你的目标是让同一份实验设计在下一次运行时能跑完并上报指标，而不是重写实验。
只输出 JSON，不要解释。"""

PROMPT = """下面这份实验代码在服务器上跑失败了。请根据真实报错修复它，让下一次运行能跑完。

<实验方案>
{plan}
</实验方案>

<当前代码>
{code}
</当前代码>

<这次运行>
状态：{status}
退出码：{exit_code}
失败诊断：{diagnosis}
日志尾部：
{log}
</这次运行>

{baseline_hint}

修复纪律（违反会让下一次运行继续失败）：
1. 只改导致这次失败的地方，保留实验设计：指标名、baseline/消融变体、数据缺失时的合成数据兜底都不能删。
2. 常见修法：
   - ModuleNotFoundError / ImportError：把缺失包补进 requirements.txt，或改用已安装的等价 API；
   - FileNotFoundError / 路径错误：改成代码里实际可用的路径，并保留「读不到就合成数据」的兜底；
   - CUDA OOM / 进程被 OOM：降低 batch size / 序列长度 / 模型规模，或加梯度累积、torch.cuda.empty_cache()；
   - CUDA 不可用 / 没有 GPU：自动降级到 CPU（torch.cuda.is_available() 判断），不要直接崩；
   - KeyError / IndexError / AssertionError：修正数据字段、形状或断言条件；
   - SyntaxError / TypeError：修正对应行；不要依赖未声明的变量。
3. 输出**完整文件内容**（不是 diff）；只返回被改动的文件即可，未改动的文件可以省略。
   requirements.txt 若改动，必须给出**完整**依赖清单，不要在旧内容上只追加还没写全。
4. 不要引入需要联网下载的大模型；不要改变程序入口（entry 仍是 main.py）。
5. 只输出 JSON：
{{
  "files": [{{"path": "main.py", "content": "完整代码，换行用 \\n 转义"}}],
  "notes": "2-4 句：改了什么、为什么这样能避开这次报错"
}}"""

MAX_CODE_CHARS = 60000
MAX_LOG_CHARS = 6000


def _clip(text, limit):
    text = str(text or "")
    return text if len(text) <= limit else text[:limit] + "\n…（已截断）"


def _priority_paths(code, log):
    """报错 traceback 里出现的文件优先，其次 main.py，最后其他文件。"""
    paths = []
    for m in re.finditer(r'File ["\']([^"\']+)["\'], line', str(log or "")):
        name = m.group(1).strip().lstrip("./")
        if name and name not in paths:
            paths.append(name)
    for f in (code or {}).get("files") or []:
        p = str(f.get("path") or "")
        if p and p not in paths:
            paths.append(p)
    if "main.py" in paths:
        paths.remove("main.py")
        paths.insert(0, "main.py")
    return paths


def _render_code(code, log):
    """把代码文件按总长度上限拼成文本；超限时优先保留 traceback 涉及的文件。"""
    by_path = {str(f.get("path") or ""): str(f.get("content") or "")
               for f in (code or {}).get("files") or [] if f.get("path")}
    order = _priority_paths(code, log)
    parts, used = [], 0
    for path in order:
        content = by_path.get(path)
        if content is None:
            continue
        block = "### %s\n```\n%s\n```" % (path, content.rstrip())
        if used + len(block) > MAX_CODE_CHARS and parts:
            continue
        parts.append(block)
        used += len(block)
    return "\n\n".join(parts) or "（没有可读取的代码文件）"


def build_prompt(plan, code, failure):
    failure = failure or {}
    diagnosis = failure.get("diagnosis") or {}
    diag_text = json.dumps(diagnosis, ensure_ascii=False)[:1500] if diagnosis else "（无规则诊断）"
    baseline = ""
    if any((f.get("path") or "").startswith(("data/", "src/", "train")) for f in
           (code or {}).get("files") or []):
        baseline = "这是研究者已有的项目代码，修复时尽量保持原有目录与模块结构。"
    return PROMPT.format(
        plan=_clip(json.dumps(plan or {}, ensure_ascii=False, indent=2), 6000),
        code=_render_code(code, failure.get("log_tail")),
        status=failure.get("status") or "",
        exit_code=failure.get("exit_code") or "",
        diagnosis=diag_text,
        log=_clip(failure.get("log_tail") or "", MAX_LOG_CHARS),
        baseline_hint=baseline,
    )


def _parse(text):
    """先按标准 JSON 解析；被截断时捞已写完整的文件对象。"""
    try:
        data = llm.extract_json(text)
        if isinstance(data, dict) and data.get("files"):
            return data
    except llm.LLMError:
        pass
    files = coder._complete_files(text)
    if files:
        return {"files": files}
    return None


def merge_code(base, data):
    """把修复输出合并回原代码集：同名文件替换，其余保留。"""
    by_path = {}
    for f in (base or {}).get("files") or []:
        path = str(f.get("path") or "").strip().lstrip("/")
        if path:
            by_path[path] = str(f.get("content") or "")
    for f in (data or {}).get("files") or []:
        if not isinstance(f, dict):
            continue
        path = str(f.get("path") or "").strip().lstrip("/")
        content = textfix.fix_str(f.get("content") or "")
        if not path or ".." in path or not content.strip():
            continue
        by_path[path] = content if content.endswith("\n") else content + "\n"
    if "main.py" not in by_path:
        raise llm.LLMError("AI 修复结果里没有 main.py，已放弃这次修改")
    # main.py 放最前，其余按原顺序
    ordered = ["main.py"] + [p for p in by_path if p != "main.py"]
    files = [{"path": p, "content": by_path[p]} for p in ordered]
    return {
        "files": files,
        "entry": (base or {}).get("entry") or "main.py",
        "run_cmd": (base or {}).get("run_cmd") or "python main.py",
        "requirements": (base or {}).get("requirements") or "",
        "notes": textfix.fix_str(
            (data or {}).get("notes") or "AI 按失败日志修复了代码").strip()[:800],
        "repaired": True,
    }


def repair_code(plan, code, failure, on_progress=None):
    """调用 LLM 修复代码，返回合并后的代码结构；失败抛 llm.LLMError。"""
    prompt = build_prompt(plan, code, failure)
    messages = [{"role": "user", "content": prompt}]
    tracker = coder._CodeProgress(on_progress) if on_progress else None
    if tracker:
        tracker.emit("AI 正在阅读失败日志并定位要改的脚本…")
        raw = llm.chat(messages, system=SYSTEM, temperature=0.2,
                       max_tokens=coder._max_tokens(), stream=True, on_delta=tracker.feed)
        if not (raw or "").strip():
            tracker.emit("该模型不支持流式进度，改为一次性返回…")
            raw = llm.chat(messages, system=SYSTEM, temperature=0.2,
                           max_tokens=coder._max_tokens())
    else:
        raw = llm.chat(messages, system=SYSTEM, temperature=0.2,
                       max_tokens=coder._max_tokens())
    if not (raw or "").strip():
        raise llm.LLMError("AI 没有返回修复内容：先在设置里测试模型连通性后重试")
    data = _parse(raw)
    if not data:
        raise llm.LLMError("AI 返回的修复内容不是完整 JSON，已放弃这次修改（代码未改动）")
    merged = merge_code(code, data)
    if tracker:
        files = "、".join(f["path"] for f in merged["files"])
        tracker.emit("代码已修复：%s，正在准备重新运行…" % files)
    return merged
