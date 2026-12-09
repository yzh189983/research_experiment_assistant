"""数据搬迁（M1–M4）：把「一个数据根」打包、校验、落地。

对外只暴露 pack 模块里的几个函数，避免调用方直接依赖内部实现。
"""
from core.migrate import pack  # noqa: F401
