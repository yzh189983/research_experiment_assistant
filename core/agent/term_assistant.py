"""终端文件助手：问答与任务合并后的统一入口。

用户在文件模式右侧只有一个输入框：
- 只是提问 → 走卡卡问答，带上当前主机 / 目录 / 打开的文件；
- 要在服务器上做事 → 交给终端智能体先规划步骤，再逐步人工放行。

路由优先让模型判断（结合是否打开文件、当前目录），模型不可用或判断失败时
退回本地关键词规则；只读会话永远只能问答。
"""

from core.agent import kaka, term_agent
from core.ai import llm, term_ask

_ROUTER_SYSTEM = """你是网页终端「卡卡 · 文件助手」的意图判断器。用户正在浏览一台服务器上的文件，并给你发来一条消息。

判断这条消息属于哪一类：
- "task"：用户希望你在服务器 / 文件系统上动手做事，需要执行 shell 命令才能完成。例如查看磁盘 / 目录 / 进程 / GPU、统计文件、安装依赖、运行或停止程序、修改 / 创建 / 移动 / 删除文件等。
- "answer"：用户只是提问，直接回答即可，不需要执行服务器命令。例如解释代码或文件内容、总结这个文件在做什么、分析报错怎么修、询问风险、讨论概念等。

注意：
1. 只是问「这个文件 / 这段代码」是什么、有什么问题，即使需要看文件内容，也选 "answer"（文件内容已经随消息附带在问答上下文里）。
2. 只有确实需要在服务器上运行命令或改动文件时才选 "task"。
3. 如果用户明确提到服务器上的路径 / 目录 / 命令但当前没有打开该文件，需要读它才能回答，选 "task"。
4. 读不懂或拿不准时选 "answer"。

只输出 JSON，不要解释：{"mode":"answer"} 或 {"mode":"task"}。"""

# 模型判断失败时的本地兜底：有明确动作词且没有提问词 → task
_ACTION_HINTS = (
    "删除", "删掉", "清理", "清掉", "清空", "执行", "运行", "启动", "停止", "重启",
    "安装", "卸载", "下载", "上传", "创建", "新建", "移动", "复制", "重命名", "修改",
    "改成", "改一下", "列出", "列一下", "查看", "看看", "检查", "统计", "查找", "搜索",
    "kill ", "pkill ", "rm ", "ls ", "cat ", "tail ", "grep ", "find ", "du ", "df ",
    "pip install", "conda install", "nvidia-smi", "chmod ", "mkdir ", "cp ", "mv ",
)
_QUESTION_HINTS = (
    "?", "？", "吗", "什么", "怎么", "为什么", "为何", "解释", "总结", "风险",
    "报错", "异常", "是不是", "有没有", "如何", "区别", "原理", "作用", "做什么",
    "干嘛", "是指",
)


def heuristic_mode(message):
    """本地关键词路由：只在模型不可用或给出非法结果时兜底。"""
    text = str(message or "").strip().lower()
    if not text:
        return "answer"
    if any(w in text for w in _QUESTION_HINTS):
        return "answer"
    if any(w in text for w in _ACTION_HINTS):
        return "task"
    return "answer"


def classify(message, cwd="", file_path="", model=None):
    """判断一条消息该走问答（answer）还是任务（task）。"""
    if not term_agent.ready():
        return "answer"          # 没有可用模型，任务也规划不了
    cfg = term_ask.cfg()
    want = str(model or "").strip()
    if want:
        cfg["model"] = want
    lines = []
    if cwd:
        lines.append("当前目录：%s" % cwd)
    lines.append("当前打开的文件：%s" % (file_path or "（未打开文件）"))
    lines.append("用户消息：%s" % str(message or "")[:1000])
    try:
        # fast：路由只是很轻的一次判断，不重试、不串行 fallback，失败就回退规则
        data = llm.chat_json(
            [{"role": "user", "content": "\n".join(lines)}],
            system=_ROUTER_SYSTEM, cfg_override=cfg, temperature=0,
            max_tokens=64, fast=True)
    except Exception:
        return heuristic_mode(message)
    mode = ""
    if isinstance(data, dict):
        mode = str(data.get("mode") or "").strip().lower()
    if mode not in ("answer", "task"):
        return heuristic_mode(message)
    return mode


def agent_context(cwd="", file_path=""):
    """给任务规划器的最小现场：只存路径，不把文件正文塞进任务表。"""
    parts = []
    if str(cwd or "").strip():
        parts.append("当前工作目录：%s" % str(cwd).strip())
    if str(file_path or "").strip():
        parts.append("用户正在查看的文件：%s" % str(file_path).strip())
    return "\n".join(parts)


def respond(uid, host_id, message, context="", cwd="", file_path="", read_only=False,
            model=None, force=None):
    """统一入口：返回 {kind:"answer", ...} 或 {kind:"task", task:{...}}。"""
    message = str(message or "").strip()
    if not message:
        raise ValueError("消息不能为空")
    route = "answer" if force == "answer" else classify(
        message, cwd=cwd, file_path=file_path, model=model)
    if route == "task":
        if read_only:
            raise PermissionError("只读观察模式：不能派发任务")
        if not term_agent.ready():
            route = "answer"
        else:
            task = term_agent.create_task(
                uid, host_id, message, cwd=cwd, read_only=read_only,
                context=agent_context(cwd, file_path), model=model or "")
            return {"kind": "task", "task": task}
    res = kaka.chat(uid, message, scope="global", extra_context=context, model=model)
    if not isinstance(res, dict):
        raise RuntimeError("问答暂时不可用")
    if res.get("error"):
        raise ValueError(str(res["error"]))
    return {"kind": "answer", "answer": res.get("answer", ""),
            "source": res.get("source", "rule"), "model": res.get("model", ""),
            "tier": res.get("tier", "unverified"),
            "conversation_id": res.get("conversation_id")}
