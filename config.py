"""
全局配置 —— 所有可调参数集中在这里 / data/config.json 单一文件。

优先级：用户级配置 > data/config.json（系统默认） > config.py 默认值
UI 的「设置」页面会直接改写当前用户的配置，不需要改代码。

多用户：current_uid() 用 ContextVar 承载当前请求/线程的用户身份。
Web 请求在 before_request 里设置，后台线程在入口用 as_user(uid) 包裹。
"""
import contextvars
import json
import os
import copy
import secrets

from core import crypto

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _peek_data_root():
    """两阶段定根：config.json 自己也在 data/ 里，所以先按「环境变量 → 引导目录」
    找到它，再读里面的 data_dir。

    优先级：REKIT_DATA_DIR 环境变量 > 引导目录 data/config.json 的 data_dir > 默认 data/。
    返回 (数据根绝对路径, 来源说明)；来源只用于启动日志与 doctor 展示。
    """
    env_root = (os.environ.get("REKIT_DATA_DIR") or "").strip()
    if env_root:
        return os.path.abspath(os.path.expanduser(env_root)), "环境变量 REKIT_DATA_DIR"
    boot_root = os.path.join(BASE_DIR, "data")
    cfg_path = os.path.join(boot_root, "config.json")
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                configured = (json.load(f) or {}).get("data_dir")
        except Exception:
            configured = None
        if configured:
            return os.path.abspath(os.path.expanduser(str(configured))), "配置文件"
    return os.path.abspath(boot_root), "默认目录"


def set_data_dir(path):
    """把数据根与全部派生路径一起切到 path（测试隔离、内部工具用）。

    新增目录常量时**必须**同步这里：漏一个，测试就会写到真实 data/ 下。
    """
    global DATA_DIR, WORKSPACE_DIR, LOCAL_RUNS_DIR, DB_PATH, CONFIG_FILE
    global USERS_DIR, AVATAR_DIR, DM_UPLOAD_DIR, CERTS_DIR
    global RECORDINGS_DIR, BACKUP_DIR, SECRET_KEY_FILE
    DATA_DIR = os.path.abspath(path)
    WORKSPACE_DIR = os.path.join(DATA_DIR, "workspace")
    LOCAL_RUNS_DIR = os.path.join(DATA_DIR, "local-runs")
    DB_PATH = os.path.join(DATA_DIR, "app.db")
    CONFIG_FILE = os.path.join(DATA_DIR, "config.json")
    USERS_DIR = os.path.join(DATA_DIR, "users")
    AVATAR_DIR = os.path.join(DATA_DIR, "avatars")
    DM_UPLOAD_DIR = os.path.join(DATA_DIR, "dm_uploads")
    CERTS_DIR = os.path.join(DATA_DIR, "certs")
    RECORDINGS_DIR = os.path.join(DATA_DIR, "recordings")
    BACKUP_DIR = os.path.join(DATA_DIR, "backups")
    SECRET_KEY_FILE = os.path.join(DATA_DIR, "secret.key")
    return DATA_DIR


DATA_DIR, DATA_ROOT_SOURCE = _peek_data_root()
WORKSPACE_DIR = os.path.join(DATA_DIR, "workspace")   # 每个实验的本地代码目录
LOCAL_RUNS_DIR = os.path.join(DATA_DIR, "local-runs") # 本机执行产生的实验产物
DB_PATH = os.path.join(DATA_DIR, "app.db")
CONFIG_FILE = os.path.join(DATA_DIR, "config.json")
USERS_DIR = os.path.join(DATA_DIR, "users")           # 每用户一份配置覆盖
AVATAR_DIR = os.path.join(DATA_DIR, "avatars")        # 用户头像（实际数据，随 data/ 被忽略）
DM_UPLOAD_DIR = os.path.join(DATA_DIR, "dm_uploads")  # 私信附件
CERTS_DIR = os.path.join(DATA_DIR, "certs")           # 自签证书
RECORDINGS_DIR = os.path.join(DATA_DIR, "recordings") # 终端录像
BACKUP_DIR = os.path.join(DATA_DIR, "backups")        # 备份包与搬迁包
SECRET_KEY_FILE = os.path.join(DATA_DIR, "secret.key")


def data_root_info():
    """给 CLI / doctor / 设置页用：当前数据根与它的来源。"""
    return {"data_dir": DATA_DIR, "source": DATA_ROOT_SOURCE, "base_dir": BASE_DIR}


def to_storage_path(path):
    """本地绝对路径 → 「相对数据根」的存储形式（用 / 分隔）。

    只相对化落在数据根下的路径；远端主机路径（如 /root/rk/exp_1）不是本机文件，
    原样返回——否则 SSH 任务的 remote_dir 会被改坏。空值原样返回。
    """
    if not path:
        return path
    raw = str(path)
    norm = raw.replace("\\", "/")
    root = DATA_DIR.replace("\\", "/").rstrip("/")
    if norm == root:
        return "."
    if norm.startswith(root + "/"):
        return norm[len(root) + 1:].strip("/")
    return raw


def resolve_path(value):
    """存储形式 → 本机可用路径（to_storage_path 的逆运算）。

    三类输入都认：
      1. 相对路径（新写入的形态）        → 拼上当前数据根；
      2. 已在数据根下的绝对路径          → 原样；
      3. 旧机器留下的绝对路径            → 按已知目录标记截断后重拼（迁移后不跑 relocate 也能用）。
    认不出来的（多半是远端主机路径）原样返回，由 doctor 列为提示，绝不猜。
    """
    if not value:
        return value
    raw = str(value)
    norm = raw.replace("\\", "/")
    if not os.path.isabs(norm):
        return os.path.join(DATA_DIR, *[p for p in norm.split("/") if p])
    root = DATA_DIR.replace("\\", "/").rstrip("/")
    if norm == root or norm.startswith(root + "/"):
        return os.path.normpath(raw)
    # 旧机器留下的形如 /Users/x/项目/data/local-runs/... 的绝对路径：
    # 从 /data/ 之后截断再拼回当前根，只接受本系统确实会写的那两个子目录。
    for marker in ("/data/",):
        if marker in norm:
            tail = norm.split(marker, 1)[1]
            if tail.startswith(("local-runs/", "workspace/")):
                return os.path.join(DATA_DIR, *[p for p in tail.split("/") if p])
    return raw

DEFAULTS = {
    "llm": {
        # 任何 OpenAI 兼容接口都能用：智谱 / DeepSeek / Qwen / OpenAI / 本地 Ollama
        "provider": "",                 # 厂商预设 id（仅用于回显，不改变调用路径）
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "api_key": "",
        "model": "glm-4-plus",
        "enabled_models": [],       # 该地址下勾选「可用」的模型（设置页拉取 /models 后勾选）
        "temperature": 0.35,
        "timeout": 240,
        "fallback_models": [],      # 主模型失败时的备用模型列表
        "max_retries": 3,           # 429 / 5xx / 超时 的指数退避重试次数
        "retry_base_sec": 1.0,      # 退避基数（1s, 2s, 4s…）
        "stream": False,            # 是否流式输出（前端逐字显示时开启）
        "circuit_break_after": 5,   # 连续失败 N 次熔断，避免烧 token
        # 生成代码的单次输出上限：带思考链的推理模型（如 deepseek-v4 / reasoner 系列）
        # 会把 token 大量花在 reasoning_content 上，8000 常常写不出一个字符的正式内容
        "code_max_tokens": 32000,
    },
    "kaka": {
        # 卡卡智能体专用模型；留空的字段自动跟随主 LLM，方便单独换模型而不改全局
        "enabled": True,            # 关掉则只用内置规则回答，不调用大模型
        "model": "",                # 卡卡模型名，例如 glm-4-flash / deepseek-chat
        "base_url": "",             # 卡卡接口地址，留空跟随 llm.base_url
        "api_key": "",              # 卡卡专用 Key，留空跟随 llm.api_key
        "temperature": 0.2,
        "max_tokens": 1200,
        "context_window": 128000,   # 上下文窗口上限，用于卡卡用量条；0 表示按模型名推断
    },
    "dataset_search": {
        # 卡卡数据集收集的外部检索；失败会自动退回内置目录，不影响主流程
        "enabled": True,
        "sources": ["openalex", "arxiv", "huggingface"],  # 可加 "zenodo"
        "timeout": 8,               # 单个来源超时秒数
        "max_papers": 5,
        "max_links": 4,
        "prefer_top_venues": True,  # 优先 CCF-A / 中科院一区论文
        "year_from": 0,             # 论文起始年份；0 = 不限
        "year_to": 0,               # 论文结束年份；0 = 不限
    },
    "monitor": {
        "interval_sec": 3,          # 轮询间隔
        "max_metrics_points": 800,  # 单条曲线最多保留点数
        "stall_warn_sec": 600,      # 日志多久没增长就提示可能卡住
    },
    "server": {
        "host": "127.0.0.1",
        "port": 7788,
        "scheme": "https",              # 默认启用本地 HTTPS/WSS，保护 session 与终端
        "force_https": True,            # 强制 HTTP 请求跳转到 HTTPS
        "ssl_cert": "data/certs/local-cert.pem",
        "ssl_key": "data/certs/local-key.pem",
    },
    "security": {
        "allowed_origins": [],          # 额外允许的 WebSocket Origin
        "trust_proxy": False,           # 是否信任 X-Forwarded-Proto
        "redact_logs": True,
    },
    "terminal": {
        "ticket_ttl_sec": 60,           # 一次性终端票据有效期
        "idle_timeout_sec": 900,        # 15 分钟无消息自动断开
        "max_seconds": 14400,           # 4 小时硬上限
        "ping_interval_sec": 15,
        # T18：以下阈值外提，改配置即可生效（提示文案里的数字也跟着变）
        "max_file_bytes": 2097152,      # 终端内编辑 / 写入单个文件的上限（2MB）
        "preview_bytes": 5242880,       # 终端内文件预览上限（5MB）
        "log_tail_chars": 400000,       # 运行日志回传时保留的尾部字符数
    },
    "codegen": {
        # 生成代码时必须遵守的指标上报协议，监控端靠它解析曲线
        "metric_protocol": "@@METRIC name=<指标名> value=<数值> [step=<步数>]",
    },
    "repro": {
        # F2：复现包上限（超过则提示先清理工作区大文件）
        "max_bytes": 20971520,          # 20MB
    },
    "auth": {
        "enabled": True,            # 登录鉴权总开关；关掉即回到单用户免登录模式
        "session_days": 14,
        "allow_registration": True, # 是否允许访客在登录页自助注册成员账号
        "password_reset_ttl_sec": 1800,  # 密码重置链接有效期（默认 30 分钟）
    },
    "mail": {
        # SMTP 邮件：用于「忘记密码」发送重置链接。默认关闭，开启后由用户在设置页填写。
        # 账号密码一律不写进源码（源码会进版本库），由 data/config.json 加密保存。
        # 163 邮箱需在网页端开启 SMTP 并使用「授权码」登录（非网页登录密码）。
        "enabled": False,
        "host": "",
        "port": 465,                # 163 推荐 465 + SSL/TLS
        "username": "",
        "password": "",             # 由 data/config.json 提供（加密落盘）
        "from_addr": "",
        "use_ssl": True,            # True=SSL/TLS(465)，False=STARTTLS
        "timeout": 10,
    },
    "notify": {
        "enabled": False,           # 通知总开关
        "webhook_url": "",          # Webhook 地址（企业微信/钉钉/自定义）
        "events": ["finished", "failed", "criteria_failed", "regression"],  # 触发事件
        "quiet_hours": "",          # 免打扰时段，如 "22:00-08:00"
    },
    "cloud_docs": {
        # 实验报告一键发布到在线文档（飞书 / 腾讯文档 / 企业微信 / 钉钉）。
        # 凭据按用户隔离；secret 字段由本文件统一加密后写 data/users/<uid>/config.json。
        "feishu": {"enabled": False, "app_id": "", "app_secret": "",
                   "folder_token": "", "api_base": "https://open.feishu.cn/open-apis"},
        "tencent": {"enabled": False, "client_id": "", "client_secret": "",
                    "access_token": "", "refresh_token": "", "open_id": "",
                    "folder_id": "", "api_base": "https://docs.qq.com"},
        "wecom": {"enabled": False, "corp_id": "", "corp_secret": "", "doc_type": 3,
                  "api_base": "https://qyapi.weixin.qq.com"},
        "dingtalk": {"enabled": False, "app_key": "", "app_secret": "",
                     "workspace_id": "", "operator_id": "", "doc_type": "doc",
                     "data_type": "markdown", "api_base": "https://api.dingtalk.com"},
    },
    "reminders": {
        # 定时邮件提醒：按用户设置的频率，把实验进展摘要发到邮箱。
        "enabled": True,            # 后台巡检总开关
        "poll_seconds": 30,         # 巡检间隔（秒）
        "grace_minutes": 180,       # 到点后多少分钟内仍补发（错过就不打扰）
        "max_items": 10,            # 每个用户最多保存几条提醒
    },
    "storage": {
        # 数据后端：sqlite（默认，data/app.db）| postgresql | mysql
        # 留空 / sqlite 时完全沿用原来的本地 SQLite 文件存储，零行为变化。
        # 配了 postgresql/mysql 才需要对应驱动（psycopg2-binary / PyMySQL）。
        "backend": "sqlite",
        "host": "127.0.0.1",
        "port": 0,                  # 0 = 各后端默认端口（5432 / 3306）
        "database": "rekit",
        "user": "",
        "password": "",             # 明文填写即可，落盘会自动加密
        "sslmode": "disable",       # PostgreSQL 的 sslmode；MySQL 忽略
    },
    "limits": {
        # E7：平台级月度费用阈值（LLM + GPU 合计）。0 = 不告警。
        # 超限后给所有管理员发站内通知，同一自然月只提醒一次。
        "monthly_cost": 0,
        "notify_admins": True,
    },
    "energy": {
        # J5：电力排放因子（kgCO2e/kWh）。默认留空：留空只显示 kWh，不替用户猜；
        # 填了才换算碳排，因子来源与取值由用户负责。
        "emission_factor": None,
    },
    "trash": {
        # E5：回收站保留天数，到期由后台线程物理清理。
        "keep_days": 30,
    },
}


# 云文档各平台的敏感字段（设置页回显时掩码、落盘时加密）。
# 与 core/integration/cloud_docs.py 的凭据字段一一对应；新增平台时同步两处即可。
CLOUD_DOC_SECRET_FIELDS = {
    "feishu": ("app_secret",),
    "tencent": ("access_token", "refresh_token", "client_secret"),
    "wecom": ("corp_secret",),
    "dingtalk": ("app_secret",),
}


# ---------------- 当前用户上下文 ----------------
_uid_var = contextvars.ContextVar("rekit_uid", default=None)


def current_uid():
    return _uid_var.get()


def set_current_uid(uid):
    return _uid_var.set(uid)


def reset_current_uid(token):
    _uid_var.reset(token)


class as_user:
    """with config.as_user(uid): 在该作用域内把当前用户设为 uid。

    用于后台线程入口（Flask 请求上下文不存在，也不会自动带 ContextVar）。
    """

    def __init__(self, uid):
        self.uid = uid
        self._token = None

    def __enter__(self):
        self._token = set_current_uid(self.uid)
        return self

    def __exit__(self, *exc):
        reset_current_uid(self._token)
        return False


def get_or_create_secret_key():
    """Flask session 签名密钥：首次生成后固定下来，重启不失效。"""
    ensure_dirs()
    if os.path.exists(SECRET_KEY_FILE):
        try:
            with open(SECRET_KEY_FILE, "r", encoding="utf-8") as f:
                key = f.read().strip()
            if key:
                return key
        except Exception:
            pass
    key = secrets.token_hex(32)
    with open(SECRET_KEY_FILE, "w", encoding="utf-8") as f:
        f.write(key)
    try:
        os.chmod(SECRET_KEY_FILE, 0o600)
    except Exception:
        pass
    return key


def _deep_merge(base, patch):
    out = copy.deepcopy(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def ensure_dirs():
    for d in (DATA_DIR, WORKSPACE_DIR, USERS_DIR, AVATAR_DIR):
        # 先判断存在再建：目录通常都在，避免无谓调用 os.makedirs
        # （某些沙箱/打包环境下 makedirs 即使 exist_ok 也会被拦截报错）
        if not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
    _sync_data_root_pointer()


def _read_json(path):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def _sync_data_root_pointer():
    """切根后把 data_dir 回写进新根的 config.json。

    不回写的后果：下次启动仍只认引导目录（代码旁的 data/config.json）里的 data_dir，
    用户一旦把旧 data/ 删掉，根就回落到默认目录——现象是「第一次好的，重启后数据不见了」。
    只回写、不删除任何键；值已一致时直接返回，避免无谓写盘。
    """
    if DATA_ROOT_SOURCE != "配置文件":
        return
    if not os.path.isdir(DATA_DIR):
        return
    path = os.path.join(DATA_DIR, "config.json")
    current = _read_json(path)
    if current.get("data_dir") == DATA_DIR:
        return
    current["data_dir"] = DATA_DIR
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(current, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def user_config_path(uid):
    return os.path.join(USERS_DIR, str(uid), "config.json")


def _decode_secrets(cfg):
    for section in ("llm", "kaka"):
        key = (cfg.get(section) or {}).get("api_key")
        if key and str(key).startswith(crypto.PREFIX):
            cfg[section]["api_key"] = crypto.decrypt(key)
    storage = cfg.get("storage") or {}
    password = storage.get("password")
    if password and str(password).startswith(crypto.PREFIX):
        storage["password"] = crypto.decrypt(password)
    mail = cfg.get("mail") or {}
    mail_pwd = mail.get("password")
    if mail_pwd and str(mail_pwd).startswith(crypto.PREFIX):
        mail["password"] = crypto.decrypt(mail_pwd)
    cloud = cfg.get("cloud_docs") or {}
    for provider, fields in CLOUD_DOC_SECRET_FIELDS.items():
        item = cloud.get(provider)
        if not isinstance(item, dict):
            continue
        for field in fields:
            value = item.get(field)
            if value and str(value).startswith(crypto.PREFIX):
                item[field] = crypto.decrypt(value)
    return cfg


def _encode_secrets(patch):
    out = copy.deepcopy(patch or {})
    for section in ("llm", "kaka"):
        if not isinstance(out.get(section), dict) or "api_key" not in out[section]:
            continue
        key = out[section]["api_key"]
        if key and not str(key).startswith(crypto.PREFIX) and "*" not in str(key):
            out[section]["api_key"] = crypto.encrypt(str(key))
    storage = out.get("storage")
    if isinstance(storage, dict) and storage.get("password"):
        pwd = storage["password"]
        if not str(pwd).startswith(crypto.PREFIX) and "*" not in str(pwd):
            storage["password"] = crypto.encrypt(str(pwd))
    mail = out.get("mail")
    if isinstance(mail, dict) and mail.get("password"):
        pwd = mail["password"]
        if not str(pwd).startswith(crypto.PREFIX) and "*" not in str(pwd):
            mail["password"] = crypto.encrypt(str(pwd))
    cloud = out.get("cloud_docs")
    if isinstance(cloud, dict):
        for provider, fields in CLOUD_DOC_SECRET_FIELDS.items():
            item = cloud.get(provider)
            if not isinstance(item, dict):
                continue
            for field in fields:
                value = item.get(field)
                if value and not str(value).startswith(crypto.PREFIX) and "*" not in str(value):
                    item[field] = crypto.encrypt(str(value))
    return out


def load_global_config():
    """系统级配置（不含用户覆盖），所有用户的默认值。"""
    ensure_dirs()
    return _decode_secrets(_deep_merge(DEFAULTS, _read_json(CONFIG_FILE)))


def load_config(uid=None):
    """加载配置：系统默认 + 当前用户覆盖。

    uid=None 时取当前上下文用户；没有上下文则只读系统级配置。
    """
    cfg = load_global_config()
    if uid is None:
        uid = current_uid()
    if uid is not None:
        cfg = _deep_merge(cfg, _read_json(user_config_path(uid)))
    return _decode_secrets(cfg)


def save_config(patch):
    """写系统级配置（只在初始化/迁移时用；UI 的改动请走 save_user_config）。"""
    ensure_dirs()
    merged = _deep_merge(_read_json(CONFIG_FILE), _encode_secrets(patch))
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(merged, f, ensure_ascii=False, indent=2)
    return load_global_config()


def save_user_config(uid, patch):
    """把用户改动写入 data/users/<uid>/config.json，只存差异部分。"""
    ensure_dirs()
    path = user_config_path(uid)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    merged = _deep_merge(_read_json(path), _encode_secrets(patch))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(merged, f, ensure_ascii=False, indent=2)
    return load_config(uid)


def migrate_config_secrets():
    """把已有明文 API Key 原地加密；重复调用安全。"""
    ensure_dirs()
    paths = [CONFIG_FILE]
    if os.path.isdir(USERS_DIR):
        for root, _, files in os.walk(USERS_DIR):
            if "config.json" in files:
                paths.append(os.path.join(root, "config.json"))
    for path in paths:
        raw = _read_json(path)
        changed = False
        for section in ("llm", "kaka"):
            key = (raw.get(section) or {}).get("api_key")
            if not key or str(key).startswith(crypto.PREFIX) or set(str(key)) == {"*"}:
                continue
            raw[section]["api_key"] = crypto.encrypt(key)
            changed = True
        storage = raw.get("storage") or {}
        if storage.get("password") and not str(storage["password"]).startswith(crypto.PREFIX):
            storage["password"] = crypto.encrypt(str(storage["password"]))
            raw["storage"] = storage
            changed = True
        mail = raw.get("mail") or {}
        if mail.get("password") and not str(mail["password"]).startswith(crypto.PREFIX):
            mail["password"] = crypto.encrypt(str(mail["password"]))
            raw["mail"] = mail
            changed = True
        cloud = raw.get("cloud_docs") or {}
        for provider, fields in CLOUD_DOC_SECRET_FIELDS.items():
            item = cloud.get(provider)
            if not isinstance(item, dict):
                continue
            for field in fields:
                value = item.get(field)
                if not value or str(value).startswith(crypto.PREFIX) or set(str(value)) == {"*"}:
                    continue
                item[field] = crypto.encrypt(str(value))
                cloud[provider] = item
                changed = True
        if cloud:
            raw["cloud_docs"] = cloud
        if changed:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(raw, f, ensure_ascii=False, indent=2)


def mask_secret(s):
    if not s:
        return ""
    if len(s) <= 8:
        return "*" * len(s)
    return s[:4] + "*" * (len(s) - 8) + s[-4:]
