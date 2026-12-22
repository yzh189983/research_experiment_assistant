"""科研实验助手 —— 从创新点到实验报告的自动化流水线。

流程：创新点 → 实验方案 → 可执行代码 → SSH 部署运行 → 实时监控 → 自动总结。

P3 拆分后这个文件只做三件事：

1. 组装 Flask app（启动参数、会话、静态缓存策略）；
2. 接线：应用级钩子（`web/hooks.py`）+ 各域蓝图（`web/*.py`）+ 终端 WebSocket；
3. 进程入口：拉起后台线程（`web/loops.py`）再起服务。

具体接口按域分散在 web/ 下——页面 pages、认证 auth、实验 experiments、项目 projects、
运行 runs、终端 terminal、服务器 hosts、报告 reports、卡卡 kaka、协作 social、
设置与账号 settings、杂项 misc；跨域共享的工具函数在 web/deps.py。
"""
import os
import sys
import threading
from datetime import timedelta

from flask import Flask
from flask_sock import Sock

import config
from core import auth, crypto, db
from core.storage import migrations
from core.infra import logging_setup
from web.deps import _boot_flags
from web.hooks import register as register_hooks
from web.loops import (_admin_stats_loop, _budget_patrol_loop, _iteration_patrol_loop,
                       _litwatch_loop, _regression_patrol_loop,
                       _reminder_loop, _reap_stale_runs, _reservation_patrol_loop,
                       _retention_loop, _run_queue_loop, _stale_conclusion_loop,
                       bootstrap)
from web.terminal import register_ws

# 兼容导出：老测试与运维脚本仍从 app 模块取这几个名字
from core import coder, planner  # noqa: F401
from web.jobs import _job_code, _job_plan  # noqa: F401

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
BOOT_CFG = config.load_global_config()
SCHEME = _boot_flags()[0]

logging_setup.setup_logging()
app = Flask(__name__)
# T8：日志统一走 root logger（带 request_id + 脱敏），避免 Flask 默认 handler 重复输出
app.logger.handlers.clear()
app.logger.propagate = True
app.config["JSON_AS_ASCII"] = False
app.config["MAX_CONTENT_LENGTH"] = 40 * 1024 * 1024      # 上传上限（J2 预测文件 32MB + multipart 余量；各路由自行限制类型 / 大小）
app.secret_key = config.get_or_create_secret_key()
app.permanent_session_lifetime = timedelta(days=BOOT_CFG["auth"]["session_days"])
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SECURE"] = SCHEME == "https"
app.config["PREFERRED_URL_SCHEME"] = SCHEME
# T30：静态资源 URL 带内容指纹（见 web/hooks.py:_asset_url），因此可以放心长缓存
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 31536000

config.ensure_dirs()
try:
    db.init_db()
except migrations.SchemaTooNew as exc:
    # M6：库比程序新就拒绝启动。此时库文件一个字节都没动（判断在建表之前），
    # 用户按提示换程序或恢复快照即可，不会出现「半新半旧」的库。
    sys.stderr.write("\n[启动终止] %s\n\n" % exc)
    raise SystemExit(1)
config.migrate_config_secrets()
db.migrate_host_secrets()
auth.migrate_local_token()
auth.ensure_admin()
auth.migrate_admin_password_file()

# 应用级钩子：HTTPS 跳转 / 用户解析 / CSRF / 错误页 / 模板全局（见 web/hooks.py）
register_hooks(app)

# ---------------- 蓝图注册 ----------------
from web.artifacts import bp as artifacts_bp  # noqa: E402
from web.auth import bp as auth_bp  # noqa: E402
from web.capabilities import bp as capabilities_bp  # noqa: E402
from web.datasync import bp as datasync_bp  # noqa: E402
from web.error_analysis import bp as error_analysis_bp  # noqa: E402
from web.experiments import bp as experiments_bp  # noqa: E402
from web.hosts import bp as hosts_bp  # noqa: E402
from web.ideas import bp as ideas_bp  # noqa: E402
from web.kaka import bp as kaka_bp  # noqa: E402
from web.iterations import bp as iterations_bp  # noqa: E402
from web.literature import bp as literature_bp  # noqa: E402
from web.misc import bp as misc_bp  # noqa: E402
from web.pages import bp as pages_bp  # noqa: E402
from web.present import bp as present_bp  # noqa: E402
from web.projects import bp as projects_bp  # noqa: E402
from web.reports import bp as reports_bp  # noqa: E402
from web.runs import bp as runs_bp  # noqa: E402
from web.settings import bp as settings_bp  # noqa: E402
from web.social import bp as social_bp  # noqa: E402
from web.terminal import bp as terminal_bp  # noqa: E402

app.register_blueprint(artifacts_bp)
app.register_blueprint(auth_bp)
app.register_blueprint(capabilities_bp)
app.register_blueprint(datasync_bp)
app.register_blueprint(error_analysis_bp)
app.register_blueprint(experiments_bp)
app.register_blueprint(hosts_bp)
app.register_blueprint(ideas_bp)
app.register_blueprint(kaka_bp)
app.register_blueprint(literature_bp)
app.register_blueprint(iterations_bp)
app.register_blueprint(misc_bp)
app.register_blueprint(pages_bp)
app.register_blueprint(present_bp)
app.register_blueprint(projects_bp)
app.register_blueprint(reports_bp)
app.register_blueprint(runs_bp)
app.register_blueprint(settings_bp)
app.register_blueprint(social_bp)
app.register_blueprint(terminal_bp)

# WebSocket：网页终端（处理器在 web/terminal.py）
sock = Sock(app)
register_ws(sock)


# ---------------- 进程入口（必须最后）----------------
if __name__ == "__main__":
    cfg = config.load_config()["server"]
    port = int(os.environ.get("PORT", cfg["port"]))
    scheme = os.environ.get("REKIT_SCHEME", cfg.get("scheme", "https")).lower()
    # A1：web 角色不碰执行状态，恢复/巡检交给执行器进程
    from core.execution import worker as executor
    if executor.role() != "web":
        bootstrap()
    executor.start_if_needed()
    threading.Thread(target=_reap_stale_runs, daemon=True, name="stale-reaper").start()
    threading.Thread(target=_budget_patrol_loop, daemon=True, name="budget-patrol").start()
    threading.Thread(target=_retention_loop, daemon=True, name="data-retention").start()
    threading.Thread(target=_reservation_patrol_loop, daemon=True,
                     name="reservation-patrol").start()
    threading.Thread(target=_run_queue_loop, daemon=True, name="run-queue").start()
    threading.Thread(target=_admin_stats_loop, daemon=True, name="admin-stats").start()
    threading.Thread(target=_stale_conclusion_loop, daemon=True,
                     name="conclusion-stale").start()
    threading.Thread(target=_reminder_loop, daemon=True, name="reminders").start()
    threading.Thread(target=_regression_patrol_loop, daemon=True,
                     name="regression-patrol").start()
    threading.Thread(target=_iteration_patrol_loop, daemon=True,
                     name="iteration-patrol").start()
    ssl_context = None
    if scheme == "https":
        cert, key = crypto.ensure_tls_cert(
            os.path.join(ROOT_DIR, cfg.get("ssl_cert", "data/certs/local-cert.pem")),
            os.path.join(ROOT_DIR, cfg.get("ssl_key", "data/certs/local-key.pem")))
        ssl_context = (cert, key)
    print(f"\n  科研实验助手已启动 → {scheme}://{cfg['host']}:{port}\n")
    app.run(host=cfg["host"], port=port, threaded=True, debug=False,
            use_reloader=False, ssl_context=ssl_context)
