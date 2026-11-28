"""T31：给 /api/* 的错误响应补一个稳定的错误码。

设计取舍：
- 中文 `error` 串原样保留——老前端、审计日志、`grep` 排查都还依赖它，
  改文案不该牵动调用方。
- 额外下发 `code`（如 `E_INNOVATION_TOO_SHORT`），供前端按语言翻译、
  外部集成做分支判断：改中文措辞不再影响程序语义。

新增错误时在这里登记一行即可；没登记的串不加 code，行为与之前一致。
"""

ERROR_CODES = {
    # 通用 / 鉴权
    "服务器内部错误": "E_SERVER_ERROR",
    "未登录": "E_UNAUTHENTICATED",
    "未登录或登录已失效，请先执行 rekit login": "E_SESSION_EXPIRED",
    "页面已过期，请刷新后重试": "E_CSRF_EXPIRED",
    "跨站请求已拒绝（Origin 校验失败）": "E_ORIGIN_REJECTED",
    "资源不存在或无权限访问": "E_NOT_FOUND",
    "用户名或密码错误": "E_BAD_CREDENTIALS",
    "注册已关闭，请联系管理员创建账号": "E_REGISTER_CLOSED",
    "找不到这个用户名": "E_USER_NOT_FOUND",
    # 项目与成员
    "当前项目角色无权执行此操作": "E_PROJECT_ROLE_DENIED",
    "当前项目角色无权创建实验": "E_PROJECT_ROLE_DENIED",
    "项目名称需为 1～80 字": "E_PROJECT_NAME_INVALID",
    "无法更新成员角色": "E_MEMBER_ROLE_UPDATE_FAILED",
    "项目拥有者不能被移除，或成员不存在": "E_MEMBER_REMOVE_FAILED",
    "角色只能是 owner / editor / viewer": "E_ROLE_INVALID",
    "个人工作区不能删除": "E_PERSONAL_WORKSPACE_READONLY",
    "无法删除项目": "E_PROJECT_DELETE_FAILED",
    "无法归档项目": "E_PROJECT_ARCHIVE_FAILED",
    "无法移动实验到该项目": "E_EXPERIMENT_MOVE_FAILED",
    # 实验与运行
    "创新点描述太短，至少写 10 个字": "E_INNOVATION_TOO_SHORT",
    "实验不存在": "E_EXPERIMENT_NOT_FOUND",
    "运行记录不存在": "E_RUN_NOT_FOUND",
    "没有可创建的参数组合": "E_NO_PARAM_COMBINATION",
    "请提供要对比的实验 id": "E_COMPARE_IDS_REQUIRED",
    "请指定指标名": "E_METRIC_REQUIRED",
    "ids 必须是数组": "E_IDS_NOT_ARRAY",
    "这次运行没有锁定 git 代码快照": "E_NO_CODE_SNAPSHOT",
    "快照不存在": "E_SNAPSHOT_NOT_FOUND",
    # 主机 / 资源
    "主机不存在": "E_HOST_NOT_FOUND",
    "请选择运行服务器 host_id": "E_HOST_REQUIRED",
    "录制不存在": "E_RECORDING_NOT_FOUND",
    "配置不存在": "E_CONFIG_NOT_FOUND",
    "消息不存在或无权限": "E_MESSAGE_NOT_FOUND",
    # 字段校验
    "没有可更新的字段": "E_NO_UPDATABLE_FIELDS",
    "端口需为数字": "E_PORT_INVALID",
    "时间格式无效": "E_TIME_FORMAT_INVALID",
    "月度阈值需为数字": "E_QUOTA_NOT_NUMBER",
    "月度阈值不能为负": "E_QUOTA_NEGATIVE",
    "这是一个目录": "E_IS_A_DIRECTORY",
    "mode 只能是 autonomous 或 copilot": "E_MODE_INVALID",
}


def error_code_for(message):
    """中文错误串 → 稳定错误码；未登记返回空串（不加字段）。"""
    if not message:
        return ""
    return ERROR_CODES.get(str(message).strip(), "")
