"""模型厂商预设与接口地址工具。

所有厂商都走 OpenAI 兼容协议，所以这里只描述「地址 + 常见模型名 + 是否需要 Key」，
不引入新的调用分支。前端「厂商」下拉、地址校验、本地服务免 Key 判定都以本文件为准。
"""
import ipaddress
from urllib.parse import urlparse

# 常见厂商。base_url 均写到 /v1（或厂商等价的兼容层）这一层，
# 调用方会自行拼 /chat/completions。
PROVIDERS = [
    {
        "id": "zhipu", "name": "智谱 GLM",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "models": ["glm-4-plus", "glm-4-air", "glm-4-flash"],
        "default_model": "glm-4-plus",
        "console": "https://bigmodel.cn/",
        "needs_key": True,
    },
    {
        "id": "deepseek", "name": "DeepSeek",
        "base_url": "https://api.deepseek.com/v1",
        "models": ["deepseek-chat", "deepseek-reasoner"],
        "default_model": "deepseek-chat",
        "console": "https://platform.deepseek.com/",
        "needs_key": True,
    },
    {
        "id": "qwen", "name": "通义 Qwen",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "models": ["qwen-max", "qwen-plus", "qwen-turbo"],
        "default_model": "qwen-plus",
        "console": "https://dashscope.console.aliyun.com/",
        "needs_key": True,
    },
    {
        "id": "kimi", "name": "Kimi（Moonshot）",
        "base_url": "https://api.moonshot.cn/v1",
        "models": ["moonshot-v1-8k", "moonshot-v1-32k", "moonshot-v1-128k"],
        "default_model": "moonshot-v1-32k",
        "console": "https://platform.moonshot.cn/",
        "needs_key": True,
    },
    {
        "id": "minimax", "name": "MiniMax",
        "base_url": "https://api.minimax.chat/v1",
        "models": ["abab6.5s-chat"],
        "default_model": "abab6.5s-chat",
        "console": "https://platform.minimaxi.com/",
        "needs_key": True,
    },
    {
        "id": "openai", "name": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "models": ["gpt-4o", "gpt-4o-mini"],
        "default_model": "gpt-4o-mini",
        "console": "https://platform.openai.com/",
        "needs_key": True,
    },
    {
        "id": "ollama", "name": "Ollama（本地）",
        "base_url": "http://127.0.0.1:11434/v1",
        "models": ["qwen2.5:14b", "llama3.1:8b", "deepseek-r1:14b"],
        "default_model": "qwen2.5:14b",
        "console": "https://ollama.com/",
        "needs_key": False,
    },
    {
        "id": "vllm", "name": "vLLM（本地）",
        "base_url": "http://127.0.0.1:8000/v1",
        "models": [],
        "default_model": "",
        "console": "https://docs.vllm.ai/",
        "needs_key": False,
    },
    {
        "id": "custom", "name": "自定义",
        "base_url": "", "models": [], "default_model": "",
        "console": "", "needs_key": False,
    },
]

# 本地推理服务的默认地址（设置页「一键填入」用，含启动参数说明）
LOCAL_SERVICES = [
    {"id": "ollama", "name": "Ollama",
     "base_url": "http://127.0.0.1:11434/v1",
     "hint": "默认只监听本机；跨机器访问需 OLLAMA_HOST=0.0.0.0 并放行 11434"},
    {"id": "vllm", "name": "vLLM",
     "base_url": "http://127.0.0.1:8000/v1",
     "hint": "启动加 --host 0.0.0.0 才能被其他机器访问"},
    {"id": "lmstudio", "name": "LM Studio",
     "base_url": "http://127.0.0.1:1234/v1",
     "hint": "在 Local Server 面板开启服务，默认端口 1234"},
    {"id": "xinference", "name": "Xinference",
     "base_url": "http://127.0.0.1:9997/v1",
     "hint": "启动后默认端口 9997，需在 Launch 面板放行"},
]

_LOOPBACK = {"localhost", "127.0.0.1", "0.0.0.0", "::1"}
_TRUSTED_SUFFIX = (".local", ".internal", ".lan")


def is_local_endpoint(url):
    """判断地址是否指向本机 / 内网。这类 OpenAI 兼容服务通常不校验 API Key。"""
    raw = str(url or "").strip()
    if not raw:
        return False
    try:
        host = (urlparse(raw).hostname or "").strip("[]").lower()
    except ValueError:
        return False
    if not host:
        return False
    if host in _LOOPBACK or host.endswith(_TRUSTED_SUFFIX):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return bool(ip.is_loopback or ip.is_private)


def normalize_base_url(raw):
    """规范化接口地址，返回 (地址, 错误)。

    - 必须带 http:// 或 https://，避免调用时拼出非法 URL；
    - 误填的 /chat/completions 后缀会被去掉（调用层会自己拼）；
    - 端口必须是数字。
    """
    s = str(raw or "").strip().rstrip("/")
    if not s:
        return "", ""
    if not s.lower().startswith(("http://", "https://")):
        return None, "接口地址要以 http:// 或 https:// 开头，例如 http://127.0.0.1:11434/v1"
    for suffix in ("/chat/completions", "/completions"):
        if s.lower().endswith(suffix):
            s = s[: -len(suffix)].rstrip("/")
            break
    try:
        parsed = urlparse(s)
        parsed.port  # 端口非法时抛 ValueError
    except ValueError:
        return None, "接口地址的端口不是合法数字，例如 http://127.0.0.1:11434/v1"
    if not parsed.hostname:
        return None, "接口地址缺少主机名，例如 http://127.0.0.1:11434/v1"
    return s, ""


def guess_provider(base_url):
    """按地址反推厂商，仅用于回显历史配置。"""
    u = str(base_url or "").strip().rstrip("/").lower()
    if not u:
        return ""
    for p in PROVIDERS:
        if p["base_url"] and u == p["base_url"].rstrip("/").lower():
            return p["id"]
    if is_local_endpoint(u):
        if ":11434" in u:
            return "ollama"
        if ":8000" in u:
            return "vllm"
    return "custom"
