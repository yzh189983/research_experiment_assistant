"""卡卡问命令（T-11）：自然语言 → 一条可直接执行的 shell 命令。

设计要点
- 只生成、不执行：命令由用户确认后自己插入终端，避免模型直接动手。
- 双保险：LLM 自己会给 risk，本地再跑一遍正则危险指令扫描，取更严的那个。
- 结果给「解释 + 备选」，解释里带上语义说明，避免只会照抄。
"""
import re

import config
from core.ai import llm, presets

# 高危：直接可能毁数据 / 让机器失联
_HIGH = [
    (r"\brm\s+(-[a-zA-Z]*\s+)*-?[a-zA-Z]*(rf|fr)[a-zA-Z]*\s+(/|/\*|~|~/\*|\$HOME)(\s|$)",
     "递归删除根目录/家目录"),
    (r"\bmkfs(\.\w+)?\b", "格式化文件系统"),
    (r"\bdd\b.*\bof=/dev/(sd|nvme|vd|hd|xvd)", "直接写入块设备"),
    (r">\s*/dev/(sd|nvme|vd|hd|xvd)", "覆盖块设备"),
    (r"\b(shutdown|reboot|halt|poweroff)\b", "关机/重启"),
    (r"\bchmod\s+-R\s+777\s+/\s*($|;)", "根目录权限全开"),
    (r"\bchown\s+-R\s+[^ ]+\s+/\s*($|;)", "根目录所有权覆盖"),
    (r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:", "fork 炸弹"),
    (r"\bcrontab\s+-r\b", "清空定时任务"),
    (r"\bhistory\s+-c\b", "清空命令历史"),
    (r"\bkill\s+-9\s+-1\b", "杀掉所有进程"),
    (r"\buserdel\s+-r\b", "删除用户及其文件"),
    (r"\biptables\s+-F\b", "清空防火墙规则"),
    (r"\bgit\s+push\b.*\s(--force|-f)\b", "强制推送覆盖远端历史"),
]

# 中危：可能丢工作成果或有副作用
_MEDIUM = [
    (r"\brm\s+-[a-zA-Z]*r", "递归删除（确认路径后再执行）"),
    (r"\bgit\s+(reset\s+--hard|clean\s+-[a-z]*f)", "丢弃未提交改动"),
    (r"\bdocker\s+(system|volume)\s+prune\b", "清理容器/数据卷"),
    (r"\bconda\s+env\s+remove\b", "删除 conda 环境"),
    (r"\bpip\s+uninstall\b", "卸载 Python 包"),
    (r"\btruncate\s+-s\s*0\b", "清空文件内容"),
    (r"\bfind\b.*\s-delete\b", "批量删除匹配文件"),
    (r"\bsudo\b", "需要 root 权限"),
    (r"\b(apt|yum|dnf)\s+(remove|purge|autoremove)\b", "卸载系统包"),
    (r">\s*[^|\s>]+\.(py|json|csv|log|sh)\b", "覆盖已有文件"),
]


def _one_line(cmd):
    """把命令压成单行：换行在终端里等同回车，多行一贴就可能前半句直接执行。"""
    return re.sub(r"[ \t]*\r?\n+[ \t]*", " ", str(cmd or "")).strip()


def scan_command(cmd):
    """本地危险指令扫描；返回 {level: none|medium|high, reasons: [...]}。"""
    cmd = (cmd or "").strip()
    if not cmd:
        return {"level": "none", "reasons": []}
    reasons, level = [], "none"
    for pat, why in _HIGH:
        if re.search(pat, cmd, re.I):
            reasons.append(why)
            level = "high"
    if level != "high":
        for pat, why in _MEDIUM:
            if re.search(pat, cmd, re.I):
                reasons.append(why)
                level = "medium"
    return {"level": level, "reasons": reasons}


_SYSTEM = """你是 Linux 服务器运维助手，把用户的中文需求翻译成一条可直接执行的 shell 命令。

硬性要求：
1. 只输出 JSON，不要 markdown 代码块，不要多余解释。格式：
   {"command": "单行命令", "explanation": "一句话说清它在做什么", "notes": "注意点/前提（可空）", "alternatives": ["备选命令1", "备选命令2"]}
2. command 必须是单行、可直接回车执行；需要多条时用 && 或 ; 连接，不要换行、不要用 markdown。
3. 优先用非破坏式写法（先 ls/du 看，再删）；不确定路径就先用变量或占位符并说明。
4. 与服务器/终端无关的问题：command 留空字符串，在 explanation 里说明。
5. 涉及 GPU 常用：nvidia-smi、watch -n 1 nvidia-smi、nvidia-smi --query-gpu=...；深度学习环境常用 conda/pip。
6. 不要编造不存在的路径或主机名，用当前工作目录或 <PATH> 这类占位符，并在 notes 说明要替换。"""


def cfg():
    """问命令用的模型：与「大模型」配置同一份，地址 / Key / 模型都跟随主 LLM。

    终端问命令、文件问答、侧栏卡卡共用一套配置，所以这里不再读 kaka.model，
    否则旧配置里残留的卡卡模型名会让三处表现不一致。
    """
    all_cfg = config.load_config()
    k = all_cfg.get("kaka") or {}
    base = all_cfg.get("llm") or {}
    return {
        # 卡卡 / 终端的独立开关已合并进大模型配置，这里恒为可用状态
        "enabled": True,
        "base_url": base.get("base_url") or "",
        "api_key": base.get("api_key") or "",
        "model": base.get("model") or "",
        "temperature": float(k.get("temperature") or 0.2),
        "fallback_models": [],
    }


def ready():
    """卡卡（或主 LLM）可用：配了 Key，或指向本地 / 内网免鉴权服务。"""
    c = cfg()
    if not c.get("enabled", True):
        return False
    return bool(c.get("api_key") or (c.get("model") and presets.is_local_endpoint(c.get("base_url"))))


def ask(question, host=None, context=None, model=None):
    """生成命令建议。模型未配置时抛 llm.LLMError（由接口层转成友好提示）。

    model：本轮临时指定的模型（用户在终端问答区选的），留空用主模型。
    """
    question = (question or "").strip()
    if not question:
        raise ValueError("问题不能为空")
    host = host or {}
    ctx_lines = [
        f"主机名：{host.get('name') or host.get('host') or '未知'}",
        f"登录用户：{host.get('username') or '未知'}",
        f"默认工作目录：{host.get('workdir') or '~'}",
        f"Python 解释器：{host.get('python_bin') or 'python3'}",
    ]
    if context:
        if context.get("os_info"):
            ctx_lines.append(f"系统：{str(context['os_info'])[:200]}")
        if context.get("cwd"):
            ctx_lines.append(f"当前目录：{context['cwd']}")
        if context.get("last_error"):
            ctx_lines.append(f"最近一条报错：{str(context['last_error'])[:400]}")
    messages = [{"role": "user", "content":
                 "\n".join(ctx_lines) + "\n\n用户需求：" + question}]
    c = cfg()
    if not c.get("api_key"):
        raise llm.LLMError("还没有配置模型 API Key（主模型或卡卡），请先到「设置」填写。")
    override = {k: v for k, v in c.items() if k != "enabled"}
    want = str(model or "").strip()
    if want:
        override["model"] = want
    # 推理型模型（如 deepseek-flash）会先花掉一部分 token，给足预算避免正文被截空
    data = llm.chat_json(messages, system=_SYSTEM, temperature=c["temperature"],
                         max_tokens=1600, cfg_override=override)
    if not isinstance(data, dict):
        raise llm.LLMError("模型返回格式异常，请重试")

    cmd = str(data.get("command") or "").strip()
    cmd = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", cmd).strip()
    cmd = _one_line(cmd)
    scan = scan_command(cmd)
    llm_risk = str(data.get("risk") or "").lower()
    if llm_risk in ("high", "medium") and scan["level"] == "none":
        scan = {"level": llm_risk, "reasons": ["模型标注的风险操作"]}
    alts = [_one_line(str(a)) for a in (data.get("alternatives") or []) if str(a).strip()][:3]
    return {
        "command": cmd,
        "explanation": str(data.get("explanation") or "").strip()[:600],
        "notes": str(data.get("notes") or "").strip()[:400],
        "alternatives": [{"command": a, "risk": scan_command(a)["level"]} for a in alts],
        "risk": scan,
    }
