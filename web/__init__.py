"""Web 层：Flask Blueprint 与共享视图工具。

拆分策略：按领域一个模块一个 Blueprint（页面 pages、认证 auth、实验 experiments、
项目 projects、运行 runs、终端 terminal、服务器 hosts、报告 reports、卡卡 kaka、
协作 social、设置 settings、杂项 misc）。前端全部用固定 URL 调用 API，不依赖 Flask
endpoint 名；页面模板里的 `url_for` 已改成带蓝图前缀的写法。

共享工具在 `web/deps.py`，应用级钩子（鉴权 / CSRF / 错误页 / 模板全局）在 `web/hooks.py`，
后台线程在 `web/loops.py`，`app.py` 只负责组装与注册。
"""
