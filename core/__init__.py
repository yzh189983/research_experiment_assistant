"""core 包：业务模块按职责拆分到子包，旧导入路径保持兼容。

历史上所有模块平铺在本包下，调用方统一用 ``from core import <name>``。
现将模块物理迁移到子包，通过 PEP 562 的模块级 ``__getattr__`` 惰性重导出，
使既有上百处 ``from core import db`` 等写法零修改继续可用。

重要：必须惰性加载，不能在模块顶层 eager import。
``config`` 顶层 ``from core import crypto``，而多数 core 模块顶层 ``import config``，
若在顶层导入 ``db`` 会触发 ``config`` 尚未初始化完的循环导入错误。
"""
import importlib
import sys

# 旧模块名 -> 子包内路径（相对本包）
_MODULE_MAP = {
    # 横切基础设施
    "crypto": ".infra.crypto",
    "workspace": ".infra.workspace",
    "extract": ".infra.extract",
    "auth": ".infra.auth",
    # 数据存储
    "db": ".storage.db",
    "db_backend": ".storage.db_backend",
    "bus": ".storage.bus",
    # AI 能力
    "llm": ".ai.llm",
    "planner": ".ai.planner",
    "coder": ".ai.coder",
    "summarizer": ".ai.summarizer",
    "review": ".ai.review",
    "diagnose": ".ai.diagnose",
    "ai_eval": ".ai.ai_eval",
    "ai_tools": ".ai.ai_tools",
    "ai_trust": ".ai.ai_trust",
    "context_usage": ".ai.context_usage",
    "dataset_search": ".ai.dataset_search",
    "verify": ".ai.verify",
    "venue_rank": ".ai.venue_rank",
    # 卡卡智能体
    "kaka": ".agent.kaka",
    "kaka_advanced": ".agent.kaka_advanced",
    "kaka_hub": ".agent.kaka_hub",
    # 远程执行与监控
    "ssh_runner": ".execution.ssh_runner",
    "terminal": ".execution.terminal",
    "monitor": ".execution.monitor",
    # 外部集成
    "github": ".integration.github",
    "gitlineage": ".integration.gitlineage",
    "mail": ".integration.mail",
    "notify": ".integration.notify",
    "cloud_docs": ".integration.cloud_docs",
    "reminders": ".integration.reminders",
    # 统计与报告
    "stats": ".analysis.stats",
    "report": ".analysis.report",
}


def __getattr__(name):
    """惰性解析旧模块名，兼容 ``from core import X`` 与 ``core.X``。"""
    path = _MODULE_MAP.get(name)
    if path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(path, __name__)
    # 缓存，避免每次都走 importlib；并登记旧的子模块名以兼容 import core.X
    globals()[name] = module
    sys.modules.setdefault(f"{__name__}.{name}", module)
    return module


def __dir__():
    """让 dir(core) 也能看到所有重导出模块。"""
    return sorted(set(globals()) | set(_MODULE_MAP))
