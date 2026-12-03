"""跨模块共享的常量与状态映射（服务端渲染与 API 共用一份）。"""

# 服务端渲染状态徽章（与 static/js/app.js 的 statusBadge 保持一致）
STATUS_MAP = {
    "draft": ("idle", "待开始"), "planned": ("idle", "方案就绪"),
    "coded": ("idle", "代码就绪"), "running": ("run", "运行中"),
    "uploading": ("run", "上传中"), "setup": ("run", "配置环境"),
    "pending": ("run", "等待中"), "done": ("ok", "已完成"),
    "finished": ("ok", "已完成"), "failed": ("err", "失败"),
    "lost": ("err", "失联"), "stopped": ("warn", "已停止"),
}
