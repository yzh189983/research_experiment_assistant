"""SQLite 数据层：用户、主机、实验、运行记录、指标、事件。

多用户隔离：hosts / experiments / runs / events 都带 user_id。
业务函数默认按 config.current_uid() 过滤；后台线程入口用 config.as_user(uid) 包裹。
显式传 uid=... 可绕过当前上下文（仅 bootstrap / 迁移等内部场景使用）。
"""
import hashlib
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager

import config
from core import crypto, db_backend
from core.storage import migrations
from config import DB_PATH, ensure_dirs

_local = threading.local()
# T1：事务嵌套深度。>0 时 ex() 不再自行 commit，由最外层 transaction() 统一提交。
_tx_local = threading.local()

# 后端无关的完整性冲突异常：SQLite 下是 sqlite3.IntegrityError，
# 外部库下由 db_backend 映射，app.py 等处统一 catch 这个即可。
IntegrityError = db_backend.IntegrityError

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT DEFAULT 'member',          -- admin | member
    api_token_hash TEXT DEFAULT '',       -- CLI/脚本用 token 的 sha256
    token_salt TEXT DEFAULT '',           -- token 派生盐
    token_lookup TEXT DEFAULT '',         -- T6：sha256(token) 纯哈希，供唯一索引定位
    created_at REAL,
    last_login REAL,
    profile_json TEXT DEFAULT '',       -- 个人主页资料（按用户隔离）
    email TEXT DEFAULT ''               -- 账号邮箱（规范化小写，用于找回密码）
);

CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id INTEGER NOT NULL DEFAULT 1,
    name TEXT NOT NULL,
    description TEXT DEFAULT '',
    kind TEXT DEFAULT 'shared',          -- personal | shared
    archived INTEGER DEFAULT 0,
    monthly_budget REAL DEFAULT 0,       -- 62 项目级月度费用阈值（0 = 不限）
    reservation_auto_start INTEGER DEFAULT 0,  -- F13 预约到点自动启动（需预约填了命令）
    created_at REAL,
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS project_members (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    role TEXT NOT NULL DEFAULT 'viewer', -- owner | editor | viewer
    created_at REAL,
    UNIQUE(project_id, user_id)
);

CREATE TABLE IF NOT EXISTS hosts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 1,
    name TEXT NOT NULL,
    host TEXT NOT NULL,
    port INTEGER DEFAULT 22,
    username TEXT NOT NULL,
    auth_type TEXT DEFAULT 'password',   -- password | key
    password TEXT DEFAULT '',
    key_path TEXT DEFAULT '',
    workdir TEXT DEFAULT '~/research-runs',
    python_bin TEXT DEFAULT 'python3',
    gpu INTEGER DEFAULT 0,               -- 是否需要采集 GPU 状态
    gpu_price_per_hour REAL DEFAULT 0,   -- F14 单卡单价（元/卡·小时），0 表示不计费
    created_at REAL
);

CREATE TABLE IF NOT EXISTS experiments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 1,
    project_id INTEGER DEFAULT 0,
    title TEXT NOT NULL,
    innovation TEXT NOT NULL,            -- 用户输入的创新点原文
    plan_json TEXT DEFAULT '',           -- LLM 产出的实验方案
    code_json TEXT DEFAULT '',           -- LLM 产出的代码文件集
    status TEXT DEFAULT 'draft',         -- draft|planned|coded|running|done|failed
    mode TEXT DEFAULT 'autonomous',      -- autonomous|copilot
    checkpoint TEXT DEFAULT '',          -- 当前等待确认的阶段
    criteria_json TEXT DEFAULT '{}',     -- 预注册判据
    criteria_locked INTEGER DEFAULT 0,
    criteria_locked_at REAL,
    criteria_history_json TEXT DEFAULT '[]',
    template_id TEXT DEFAULT '',         -- 来源实验模板
    tags TEXT DEFAULT '',                -- 逗号分隔的标签
    archived INTEGER DEFAULT 0,          -- 是否归档
    forked_from_experiment_id INTEGER,   -- 派生自哪个实验
    forked_from_run_id INTEGER,          -- 派生自哪次运行（对应 git commit）
    guard_json TEXT DEFAULT '',          -- F4 指标护栏规则
    auto_heal INTEGER DEFAULT 0,         -- F9 失败是否按诊断自动处置
    created_at REAL,
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 1,
    experiment_id INTEGER NOT NULL,
    host_id INTEGER NOT NULL,
    remote_dir TEXT DEFAULT '',
    local_dir TEXT DEFAULT '',
    pid TEXT DEFAULT '',
    status TEXT DEFAULT 'pending',       -- pending|uploading|setup|running|finished|failed|lost
    exit_code TEXT DEFAULT '',
    started_at REAL,
    finished_at REAL,
    log_tail TEXT DEFAULT '',
    metrics_json TEXT DEFAULT '',
    summary_json TEXT DEFAULT '',
    git_sha TEXT DEFAULT '',             -- run 前锁定的代码快照 commit
    env_json TEXT DEFAULT '',            -- seed / 依赖 / 硬件环境快照
    heartbeat_at REAL,                   -- 监控线程最近一次心跳，用于判定僵尸任务
    remote_url TEXT DEFAULT '',          -- GitHub 推送后的 commit 链接
    remote_sha TEXT DEFAULT '',
    diagnosis_json TEXT DEFAULT '',      -- 失败诊断
    review_json TEXT DEFAULT '',         -- AI 同行评审
    stats_json TEXT DEFAULT '',          -- 多 run 统计汇总
    dataset_json TEXT DEFAULT '',        -- F1 本次运行使用的数据版本清单
    notified_at REAL DEFAULT 0           -- F10 订阅通知已发时间（去重）
);

CREATE TABLE IF NOT EXISTS git_remotes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 1,
    provider TEXT DEFAULT 'github',
    repo_full_name TEXT NOT NULL,          -- owner/repo
    token_enc TEXT DEFAULT '',             -- crypto.encrypt 加密后的 PAT
    token_hint TEXT DEFAULT '',            -- 尾 4 位，仅用于展示
    default_branch TEXT DEFAULT 'main',
    created_at REAL,
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    value REAL,
    step REAL,
    ts REAL
);
CREATE INDEX IF NOT EXISTS idx_metrics_run ON metrics(run_id, name);

CREATE TABLE IF NOT EXISTS terminal_tickets (
    token_hash TEXT PRIMARY KEY,
    uid INTEGER NOT NULL,
    host_id INTEGER NOT NULL,
    expires_at REAL NOT NULL,
    used_at REAL,
    read_only INTEGER DEFAULT 0
);

-- 密码重置令牌：只存 sha256 摘要，限时、一次性，重启不丢（复用终端票据模式）
CREATE TABLE IF NOT EXISTS password_reset_tokens (
    token_hash TEXT PRIMARY KEY,
    uid INTEGER NOT NULL,
    expires_at REAL NOT NULL,
    used_at REAL,
    created_at REAL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 1,
    experiment_id INTEGER,
    run_id INTEGER,
    kind TEXT DEFAULT 'log',             -- log|stage|metric|gpu|error|summary
    level TEXT DEFAULT 'info',
    message TEXT DEFAULT '',
    ts REAL
);

-- SSE 事件日志：所有实时事件落库，浏览器断线后按 id 补发，重启不丢
CREATE TABLE IF NOT EXISTS stream_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 1,
    experiment_id INTEGER NOT NULL,
    run_id INTEGER,
    type TEXT NOT NULL,
    payload TEXT NOT NULL,
    ts REAL
);
CREATE INDEX IF NOT EXISTS idx_stream_exp ON stream_events(experiment_id, id);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 1,
    experiment_id INTEGER,
    run_id INTEGER,
    stage TEXT DEFAULT '',
    action TEXT DEFAULT '',
    decision TEXT DEFAULT '',
    actor TEXT DEFAULT '',
    detail_json TEXT DEFAULT '',
    ts REAL
);

CREATE TABLE IF NOT EXISTS usage_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 1,
    experiment_id INTEGER,
    run_id INTEGER,
    stage TEXT DEFAULT '',
    model TEXT DEFAULT '',
    prompt_tokens INTEGER DEFAULT 0,
    completion_tokens INTEGER DEFAULT 0,
    total_tokens INTEGER DEFAULT 0,
    cost REAL DEFAULT 0,
    request_id TEXT DEFAULT '',
    ts REAL
);

CREATE TABLE IF NOT EXISTS share_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token TEXT UNIQUE NOT NULL,
    user_id INTEGER NOT NULL DEFAULT 1,
    experiment_id INTEGER NOT NULL DEFAULT 0,
    project_id INTEGER NOT NULL DEFAULT 0,
    password_hash TEXT DEFAULT '',       -- sha256(salt + password)，空表示无密码
    salt TEXT DEFAULT '',
    expires_at REAL,
    max_views INTEGER DEFAULT 0,         -- 0 表示不限次
    views INTEGER DEFAULT 0,
    redact INTEGER DEFAULT 0,            -- 脱敏模式
    revoked INTEGER DEFAULT 0,
    created_at REAL
);
CREATE INDEX IF NOT EXISTS idx_share_token ON share_links(token);
CREATE INDEX IF NOT EXISTS idx_share_exp ON share_links(experiment_id);

CREATE TABLE IF NOT EXISTS share_comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    share_id INTEGER,
    user_id INTEGER NOT NULL DEFAULT 1,
    experiment_id INTEGER NOT NULL,
    run_id INTEGER,
    visitor TEXT DEFAULT '',
    content TEXT NOT NULL,
    ts REAL
);
CREATE INDEX IF NOT EXISTS idx_share_comments_exp ON share_comments(experiment_id);
CREATE INDEX IF NOT EXISTS idx_projects_owner ON projects(owner_id);
CREATE INDEX IF NOT EXISTS idx_project_members_user ON project_members(user_id);
CREATE INDEX IF NOT EXISTS idx_project_members_project ON project_members(project_id);

-- AI P0：可信分级、评测回归与工具沙箱审计
CREATE TABLE IF NOT EXISTS ai_outputs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 1,
    experiment_id INTEGER NOT NULL DEFAULT 0,
    run_id INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL,
    tier TEXT NOT NULL,
    summary TEXT DEFAULT '',
    content_json TEXT DEFAULT '{}',
    evidence_json TEXT DEFAULT '{}',
    created_at REAL
);
CREATE TABLE IF NOT EXISTS ai_eval_cases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 1,
    category TEXT NOT NULL,
    name TEXT NOT NULL,
    payload_json TEXT DEFAULT '{}',
    expected_json TEXT DEFAULT '{}',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS ai_eval_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 1,
    model TEXT DEFAULT '',
    prompt_version TEXT DEFAULT '',
    scores_json TEXT DEFAULT '[]',
    passed INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL DEFAULT 0,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS ai_tool_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 1,
    tool TEXT NOT NULL,
    args_json TEXT DEFAULT '{}',
    result_json TEXT DEFAULT '{}',
    status TEXT NOT NULL,
    role TEXT DEFAULT '',
    created_at REAL
);

-- 卡卡智能体：项目群聊与数据集资产
CREATE TABLE IF NOT EXISTS project_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 1,
    project_id INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'user',
    content TEXT NOT NULL,
    content_json TEXT DEFAULT '{}',
    created_at REAL
);
CREATE TABLE IF NOT EXISTS project_datasets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 1,
    project_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    version TEXT DEFAULT '',
    paper TEXT DEFAULT '',
    evidence TEXT DEFAULT '',
    url TEXT DEFAULT '',
    url_type TEXT DEFAULT '',
    license TEXT DEFAULT '',
    status TEXT DEFAULT 'candidate',
    content_hash TEXT DEFAULT '',        -- F1 数据内容指纹（与 version 一起构成数据快照）
    created_at REAL
);

-- F18 数据版本画像：每个版本存一份行数/字段缺失率/类别分布快照，用于跨版本 diff
CREATE TABLE IF NOT EXISTS dataset_stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dataset_id INTEGER NOT NULL,
    project_id INTEGER NOT NULL,
    rows INTEGER DEFAULT 0,
    fields_json TEXT DEFAULT '[]',     -- [{"name":"img","missing_rate":0.0}, ...]
    classes_json TEXT DEFAULT '{}',    -- {"cat": 120, "dog": 80, ...}（分类任务用）
    source TEXT DEFAULT 'manual',      -- manual | profile | card
    created_at REAL
);

-- F7 结论知识库：从 run 的总结沉淀成可检索的结论卡
CREATE TABLE IF NOT EXISTS conclusions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 1,
    project_id INTEGER NOT NULL DEFAULT 0,   -- 0 = 个人工作区
    title TEXT NOT NULL,
    body TEXT DEFAULT '',                    -- 结论正文
    conditions TEXT DEFAULT '',              -- 适用条件
    counterexamples TEXT DEFAULT '',         -- 反例
    tags TEXT DEFAULT '',                    -- 逗号分隔
    evidence_json TEXT DEFAULT '[]',         -- 依据的 run 列表 [{run_id, experiment_id, metric, value}]
    source_experiment_id INTEGER DEFAULT 0,
    source_run_id INTEGER DEFAULT 0,
    created_at REAL,
    updated_at REAL
);

-- F7 结论卡引用的 run（精确计数与「已被 N 条结论引用」）
CREATE TABLE IF NOT EXISTS conclusion_refs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conclusion_id INTEGER NOT NULL,
    run_id INTEGER NOT NULL,
    experiment_id INTEGER DEFAULT 0,
    created_at REAL,
    UNIQUE(conclusion_id, run_id)
);

-- F11 团队自定义实验模板（项目级）
CREATE TABLE IF NOT EXISTS project_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 1,
    project_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    innovation TEXT DEFAULT '',
    plan_json TEXT DEFAULT '',
    code_json TEXT DEFAULT '',
    criteria_json TEXT DEFAULT '',
    host_id INTEGER DEFAULT 0,
    command TEXT DEFAULT '',
    monthly_budget REAL DEFAULT 0,
    created_at REAL,
    updated_at REAL
);

-- 卡卡多轮对话：scope 形如 global / exp:<id> / project:<id>
CREATE TABLE IF NOT EXISTS kaka_conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 1,
    scope TEXT NOT NULL DEFAULT 'global',
    topic TEXT DEFAULT '',           -- 58 SuperAgent：话题标题
    keywords TEXT DEFAULT '',        -- 58 话题关键词（逗号分隔）
    last_active_at REAL,             -- 58 最近活跃时间（用于一周窗口）
    status TEXT DEFAULT 'active',    -- active / archived
    created_at REAL,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS kaka_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL DEFAULT 1,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    meta TEXT DEFAULT '{}',
    context_json TEXT DEFAULT '',    -- 57 上下文快照
    topic_hint TEXT DEFAULT '',      -- 58 消息携带的话题提示
    created_at REAL
);

-- 55 卡卡技能：用户已安装的技能（含配置）
CREATE TABLE IF NOT EXISTS kaka_skills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 1,
    skill_key TEXT NOT NULL,         -- 技能唯一键，对应市场/内置定义
    enabled INTEGER DEFAULT 1,
    config_json TEXT DEFAULT '{}',   -- 用户参数覆盖
    source TEXT DEFAULT 'builtin',   -- builtin / market:<id> / clawhub:<owner>/<slug>
    name TEXT DEFAULT '',            -- 显示名
    description TEXT DEFAULT '',     -- 技能说明
    prompt_text TEXT DEFAULT '',     -- 注入卡卡的提示词（来自 SKILL.md 正文）
    version TEXT DEFAULT '',
    source_url TEXT DEFAULT '',
    installed_at REAL,
    UNIQUE(user_id, skill_key)
);

-- 56 RSI 自进化：经验采集 + 改进提案
CREATE TABLE IF NOT EXISTS kaka_rsi_experiences (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 1,
    behavior TEXT NOT NULL,          -- 行为类型：answer/warning/summary/query
    context TEXT DEFAULT '',         -- 上下文摘要
    feedback TEXT DEFAULT '',        -- useful/corrected/ignored/none
    outcome TEXT DEFAULT '',         -- 事后标注
    message_id INTEGER DEFAULT 0,    -- 对应卡卡回答消息，用于反馈覆盖而不是重复计数
    created_at REAL
);
CREATE TABLE IF NOT EXISTS kaka_rsi_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 1,
    category TEXT NOT NULL,          -- prompt/skill_param/retrieval
    target_key TEXT DEFAULT '',      -- 目标技能或提示词键
    title TEXT NOT NULL,
    rationale TEXT DEFAULT '',       -- 依据案例说明
    old_value TEXT DEFAULT '',
    new_value TEXT DEFAULT '',
    status TEXT DEFAULT 'pending',   -- pending/approved/rejected/rolled_back
    evidence_json TEXT DEFAULT '[]',
    created_at REAL,
    decided_at REAL,
    applied_at REAL                  -- 真正落地到提示词/技能参数的时间
);

-- 59 项目级服务器 GPU 资源与排队日程
-- 60：唯一性按「主机 + 物理卡编号」判定，同一张卡只能被一个项目登记；
-- project_id 只表示当前归属项目，冲突检测与空闲判定都按物理卡跨项目计算
CREATE TABLE IF NOT EXISTS project_gpu_resources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL,
    host_id INTEGER NOT NULL DEFAULT 0,
    gpu_index INTEGER NOT NULL DEFAULT 0,
    name TEXT DEFAULT '',
    memory_mb INTEGER DEFAULT 0,
    status TEXT DEFAULT 'active',   -- active | maintenance | offline
    owner_id INTEGER NOT NULL DEFAULT 1,
    note TEXT DEFAULT '',
    created_at REAL,
    updated_at REAL,
    UNIQUE(host_id, gpu_index)
);
CREATE INDEX IF NOT EXISTS idx_gpu_res_host ON project_gpu_resources(host_id, gpu_index);
CREATE TABLE IF NOT EXISTS project_gpu_reservations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL,
    resource_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL DEFAULT 1,
    experiment_id INTEGER DEFAULT 0,
    run_id INTEGER DEFAULT 0,
    start_at REAL NOT NULL,
    end_at REAL NOT NULL,
    actual_end_at REAL,
    status TEXT DEFAULT 'queued',   -- queued | active | done | cancelled | no_show
    note TEXT DEFAULT '',
    command TEXT DEFAULT '',        -- F13 到点自动启动时要执行的命令
    remind_at REAL DEFAULT 0,       -- F13 已发过「即将开始」提醒的时间（去重）
    created_at REAL,
    updated_at REAL
);
CREATE INDEX IF NOT EXISTS idx_gpu_res_project ON project_gpu_reservations(project_id, start_at);
CREATE INDEX IF NOT EXISTS idx_gpu_res_resource ON project_gpu_reservations(resource_id, status);
CREATE INDEX IF NOT EXISTS idx_gpu_res_run ON project_gpu_reservations(run_id);

-- 63 邀请链接：链接只带 token，项目名、角色、配额在服务端解析；
-- 失效条件为撤销 / 过期 / 次数用尽，任何一条命中都不再展示项目信息
CREATE TABLE IF NOT EXISTS project_invites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL,
    token VARCHAR(64) NOT NULL,
    role TEXT NOT NULL DEFAULT 'viewer',   -- viewer | editor
    created_by INTEGER NOT NULL DEFAULT 1,
    expires_at REAL,
    max_uses INTEGER DEFAULT 0,            -- 0 表示不限次数
    used_count INTEGER DEFAULT 0,
    status TEXT DEFAULT 'active',          -- active | revoked
    created_at REAL,
    updated_at REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_project_invite_token ON project_invites(token);
CREATE INDEX IF NOT EXISTS idx_project_invite_project ON project_invites(project_id, id);

-- 63 加入申请：一个用户在同一项目同时只保留一条 pending 申请
CREATE TABLE IF NOT EXISTS project_join_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    invite_id INTEGER DEFAULT 0,
    role TEXT DEFAULT 'viewer',
    message TEXT DEFAULT '',
    status TEXT DEFAULT 'pending',         -- pending | approved | rejected
    decided_by INTEGER DEFAULT 0,
    decided_at REAL,
    created_at REAL
);
CREATE INDEX IF NOT EXISTS idx_join_req_project ON project_join_requests(project_id, status, id);
CREATE INDEX IF NOT EXISTS idx_join_req_user ON project_join_requests(user_id, project_id);

-- T-08 环境快照：把终端里一次性可见的 python / pip / conda / CUDA 信息留存下来
CREATE TABLE IF NOT EXISTS env_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 1,
    host_id INTEGER NOT NULL,
    experiment_id INTEGER,
    run_id INTEGER,
    label TEXT DEFAULT '',
    python_version TEXT DEFAULT '',
    pip_freeze TEXT DEFAULT '',
    conda_list TEXT DEFAULT '',
    cuda_info TEXT DEFAULT '',
    os_info TEXT DEFAULT '',
    created_at REAL
);

-- T-12 终端会话录制：文件落在 data/recordings，库里只存元信息
CREATE TABLE IF NOT EXISTS term_recordings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 1,
    host_id INTEGER NOT NULL,
    title TEXT DEFAULT '',
    path TEXT DEFAULT '',
    bytes INTEGER DEFAULT 0,
    frames INTEGER DEFAULT 0,
    read_only INTEGER DEFAULT 0,
    started_at REAL,
    ended_at REAL,
    created_at REAL
);

-- F23 终端智能体：一次任务 = 一条 goal，拆成若干步骤。
-- 关键设计：命令先落库为 awaiting，等用户「执行/拒绝/跳过」才动服务器。
CREATE TABLE IF NOT EXISTS agent_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    host_id INTEGER NOT NULL,
    goal TEXT DEFAULT '',
    status TEXT DEFAULT 'planning',
    cwd TEXT DEFAULT '',
    summary TEXT DEFAULT '',
    steps_total INTEGER DEFAULT 0,
    created_at REAL,
    updated_at REAL,
    finished_at REAL
);

CREATE TABLE IF NOT EXISTS agent_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    idx INTEGER DEFAULT 0,
    kind TEXT DEFAULT 'shell',
    command TEXT DEFAULT '',
    intent TEXT DEFAULT '',
    risk TEXT DEFAULT 'none',
    reasons TEXT DEFAULT '',
    status TEXT DEFAULT 'pending',
    output TEXT DEFAULT '',
    exit_code INTEGER,
    decision TEXT DEFAULT '',
    decision_note TEXT DEFAULT '',
    started_at REAL,
    ended_at REAL
);

CREATE INDEX IF NOT EXISTS idx_agent_tasks_user ON agent_tasks(user_id, host_id, id);
CREATE INDEX IF NOT EXISTS idx_agent_steps_task ON agent_steps(task_id, idx);

-- F24 实验日历：人给自己排的计划 + 完成情况记录（与机器资源的 GPU 预约是两回事）。
-- plan_date 统一存 'YYYY-MM-DD'，按月/按区间查询只比字符串，不依赖时区换算。
CREATE TABLE IF NOT EXISTS exp_plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    plan_date TEXT NOT NULL,
    title TEXT DEFAULT '',
    project_id INTEGER DEFAULT 0,
    experiment_id INTEGER DEFAULT 0,
    est_hours REAL DEFAULT 0,
    status TEXT DEFAULT 'planned',       -- planned | doing | done | skipped
    note TEXT DEFAULT '',                -- 完成结果 / 没做的原因
    created_at REAL,
    updated_at REAL
);

-- F22 运行队列：全局并发到上限后，后来的 run 排队，按 id 先来先跑。
CREATE TABLE IF NOT EXISTS run_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    experiment_id INTEGER NOT NULL,
    host_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    dataset_ids TEXT DEFAULT '[]',
    state TEXT DEFAULT 'queued',         -- queued | running | done | failed | cancelled
    run_id INTEGER DEFAULT 0,
    error TEXT DEFAULT '',
    created_at REAL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS idx_run_queue_state ON run_queue(state, id);
"""

# 依赖 user_id 列的索引：必须在老库 ALTER 补列之后再建，否则迁移时会报
# "no such column: user_id"。全新建库时也能正常创建。
USER_INDEXES = [
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email ON users(email) WHERE email <> ''",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_token ON users(token_lookup) WHERE token_lookup <> ''",
    "CREATE INDEX IF NOT EXISTS idx_hosts_user ON hosts(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_exp_user ON experiments(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_runs_user ON runs(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_events_user ON events(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_runs_exp ON runs(experiment_id)",
    "CREATE INDEX IF NOT EXISTS idx_events_exp ON events(experiment_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_audit_exp ON audit_log(experiment_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_usage_exp ON usage_log(experiment_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_usage_user ON usage_log(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_stream_exp ON stream_events(experiment_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_stream_run ON stream_events(run_id)",
    "CREATE INDEX IF NOT EXISTS idx_experiments_project ON experiments(project_id)",
    "CREATE INDEX IF NOT EXISTS idx_share_project ON share_links(project_id)",
    "CREATE INDEX IF NOT EXISTS idx_ai_outputs_exp ON ai_outputs(experiment_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_ai_outputs_user ON ai_outputs(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_ai_eval_cases_user ON ai_eval_cases(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_ai_eval_runs_user ON ai_eval_runs(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_ai_tool_audit_user ON ai_tool_audit(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_project_messages_project ON project_messages(project_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_project_datasets_project ON project_datasets(project_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_kaka_conv_user_scope ON kaka_conversations(user_id, scope)",
    "CREATE INDEX IF NOT EXISTS idx_kaka_msg_conv ON kaka_messages(conversation_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_kaka_conv_recent ON kaka_conversations(user_id, last_active_at)",
    "CREATE INDEX IF NOT EXISTS idx_kaka_skills_user ON kaka_skills(user_id, skill_key)",
    "CREATE INDEX IF NOT EXISTS idx_kaka_rsi_exp_user ON kaka_rsi_experiences(user_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_kaka_rsi_exp_msg ON kaka_rsi_experiences(user_id, message_id)",
    "CREATE INDEX IF NOT EXISTS idx_kaka_rsi_prop_user ON kaka_rsi_proposals(user_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_env_snap_host ON env_snapshots(user_id, host_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_term_rec_user ON term_recordings(user_id, host_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_exp_plans_user_date ON exp_plans(user_id, plan_date)"
]


def get_conn():
    if getattr(_local, "conn", None) is None:
        # db_backend.connect 在 sqlite 分支里执行与改造前完全一致的连接初始化；
        # 传入 DB_PATH（模块级变量），测试里对 db.DB_PATH 的重定向依然有效。
        conn, _backend = db_backend.connect(DB_PATH)
        _local.conn = conn
    return _local.conn


def _columns(conn, table):
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _gpu_scope_legacy(conn):
    """59 的老库约束是 UNIQUE(project_id, host_id, gpu_index)，命中即需迁移。"""
    try:
        idxs = conn.execute("PRAGMA index_list(project_gpu_resources)").fetchall()
    except Exception:
        return False
    for idx in idxs:
        if not idx["unique"]:
            continue
        cols = [r["name"] for r in conn.execute(f"PRAGMA index_info({idx['name']})").fetchall()]
        if cols == ["project_id", "host_id", "gpu_index"]:
            return True
    return False


def _migrate_gpu_scope(conn):
    """60：GPU 登记的唯一键提升到「主机 + 物理卡」，并合并各项目重复登记的同一张卡。

    - 同一 (host_id, gpu_index) 只保留最早的一条资源记录，其余排程改指向它；
    - 合并后同一张卡上时段重叠的 queued/active 排程标记 cancelled；
    - 合并与取消都写一条 gpu_migrate 审计，不删除历史排程行。
    """
    tables = {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "project_gpu_resources" not in tables or not _gpu_scope_legacy(conn):
        return
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM project_gpu_resources ORDER BY id").fetchall()]
    conn.execute("ALTER TABLE project_gpu_resources RENAME TO _gpu_res_old")
    conn.execute("""CREATE TABLE project_gpu_resources (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id INTEGER NOT NULL,
        host_id INTEGER NOT NULL DEFAULT 0,
        gpu_index INTEGER NOT NULL DEFAULT 0,
        name TEXT DEFAULT '',
        memory_mb INTEGER DEFAULT 0,
        status TEXT DEFAULT 'active',
        owner_id INTEGER NOT NULL DEFAULT 1,
        note TEXT DEFAULT '',
        created_at REAL,
        updated_at REAL,
        UNIQUE(host_id, gpu_index)
    )""")
    keep, merged = {}, []
    for r in rows:
        key = (r["host_id"], r["gpu_index"])
        if key not in keep:
            keep[key] = r["id"]
            conn.execute(
                """INSERT INTO project_gpu_resources
                   (id,project_id,host_id,gpu_index,name,memory_mb,status,owner_id,note,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (r["id"], r["project_id"], r["host_id"], r["gpu_index"], r.get("name") or "",
                 r.get("memory_mb") or 0, r.get("status") or "active", r.get("owner_id") or 1,
                 r.get("note") or "", r.get("created_at"), r.get("updated_at")))
        else:
            conn.execute("UPDATE project_gpu_reservations SET resource_id=? WHERE resource_id=?",
                         (keep[key], r["id"]))
            merged.append({"from_resource": r["id"], "to_resource": keep[key],
                           "project_id": r["project_id"]})
    conn.execute("DROP TABLE _gpu_res_old")
    cancelled = []
    for host_id, gpu_index in keep:
        rows_ = [dict(v) for v in conn.execute(
            """SELECT v.id, v.start_at, v.end_at, v.project_id
               FROM project_gpu_reservations v
               JOIN project_gpu_resources r ON r.id = v.resource_id
               WHERE r.host_id=? AND r.gpu_index=? AND v.status IN ('queued','active')
               ORDER BY v.start_at, v.id""", (host_id, gpu_index)).fetchall()]
        kept_end = None
        for v in rows_:
            if kept_end is not None and v["start_at"] < kept_end:
                conn.execute(
                    "UPDATE project_gpu_reservations SET status='cancelled', updated_at=? WHERE id=?",
                    (now(), v["id"]))
                cancelled.append({"reservation_id": v["id"], "project_id": v["project_id"],
                                  "host_id": host_id, "gpu_index": gpu_index})
            else:
                kept_end = max(kept_end or 0, v["end_at"])
    if merged or cancelled:
        conn.execute(
            """INSERT INTO audit_log(user_id,experiment_id,run_id,stage,action,decision,actor,detail_json,ts)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (1, 0, None, "gpu_migrate", "GPU 登记合并为主机级", "",
             "系统迁移", json.dumps({"merged": merged, "cancelled": cancelled},
                                    ensure_ascii=False), now()))
    conn.commit()


def _migrate_v2_columns(conn):
    """v2：各表补列（等价于旧版 init_db 里的全程 ALTER 探测，只在升级时执行一次）。"""
    # 兼容早期没有 user_id 的库：先补列，再建依赖该列的索引
    for table in ("hosts", "experiments", "runs", "events", "audit_log", "usage_log", "stream_events"):
        if "user_id" not in _columns(conn, table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN user_id INTEGER NOT NULL DEFAULT 1")
    if "profile_json" not in _columns(conn, "users"):
        conn.execute("ALTER TABLE users ADD COLUMN profile_json TEXT DEFAULT ''")
    if "email" not in _columns(conn, "users"):
        conn.execute("ALTER TABLE users ADD COLUMN email TEXT DEFAULT ''")
    if "token_lookup" not in _columns(conn, "users"):
        conn.execute("ALTER TABLE users ADD COLUMN token_lookup TEXT DEFAULT ''")
    experiment_cols = (
        ("forked_from_experiment_id", "INTEGER"),
        ("forked_from_run_id", "INTEGER"),
        ("mode", "TEXT DEFAULT 'autonomous'"),
        ("checkpoint", "TEXT DEFAULT ''"),
        ("criteria_json", "TEXT DEFAULT '{}'"),
        ("criteria_locked", "INTEGER DEFAULT 0"),
        ("criteria_locked_at", "REAL"),
        ("criteria_history_json", "TEXT DEFAULT '[]'"),
        ("template_id", "TEXT DEFAULT ''"),
        ("tags", "TEXT DEFAULT ''"),
        ("archived", "INTEGER DEFAULT 0"),
        ("project_id", "INTEGER DEFAULT 0"),
    )
    for col, ddl in experiment_cols:
        if col not in _columns(conn, "experiments"):
            conn.execute(f"ALTER TABLE experiments ADD COLUMN {col} {ddl}")
    if "project_id" not in _columns(conn, "share_links"):
        conn.execute("ALTER TABLE share_links ADD COLUMN project_id INTEGER NOT NULL DEFAULT 0")
    for col, ddl in (("git_sha", "TEXT DEFAULT ''"), ("env_json", "TEXT DEFAULT ''"),
                     ("heartbeat_at", "REAL"), ("remote_url", "TEXT DEFAULT ''"),
                     ("remote_sha", "TEXT DEFAULT ''"), ("diagnosis_json", "TEXT DEFAULT ''"),
                     ("review_json", "TEXT DEFAULT ''"), ("stats_json", "TEXT DEFAULT ''")):
        if col not in _columns(conn, "runs"):
            conn.execute(f"ALTER TABLE runs ADD COLUMN {col} {ddl}")
    for table in ("git_remotes",):
        if "user_id" not in _columns(conn, table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN user_id INTEGER NOT NULL DEFAULT 1")
    # 58 SuperAgent / 57 上下文：老库补列
    for col, ddl in (("topic", "TEXT DEFAULT ''"), ("keywords", "TEXT DEFAULT ''"),
                     ("last_active_at", "REAL"), ("status", "TEXT DEFAULT 'active'")):
        if col not in _columns(conn, "kaka_conversations"):
            conn.execute(f"ALTER TABLE kaka_conversations ADD COLUMN {col} {ddl}")
    if "context_json" not in _columns(conn, "kaka_messages"):
        conn.execute("ALTER TABLE kaka_messages ADD COLUMN context_json TEXT DEFAULT ''")
    if "topic_hint" not in _columns(conn, "kaka_messages"):
        conn.execute("ALTER TABLE kaka_messages ADD COLUMN topic_hint TEXT DEFAULT ''")
    for col, ddl in (("name", "TEXT DEFAULT ''"), ("description", "TEXT DEFAULT ''"),
                     ("prompt_text", "TEXT DEFAULT ''"), ("version", "TEXT DEFAULT ''"),
                     ("source_url", "TEXT DEFAULT ''")):
        if col not in _columns(conn, "kaka_skills"):
            conn.execute(f"ALTER TABLE kaka_skills ADD COLUMN {col} {ddl}")
    # 56 RSI：反馈覆盖需要 message_id，闭环生效需要 applied_at
    if "message_id" not in _columns(conn, "kaka_rsi_experiences"):
        conn.execute("ALTER TABLE kaka_rsi_experiences ADD COLUMN message_id INTEGER DEFAULT 0")
    if "applied_at" not in _columns(conn, "kaka_rsi_proposals"):
        conn.execute("ALTER TABLE kaka_rsi_proposals ADD COLUMN applied_at REAL")
    conn.execute("UPDATE kaka_conversations SET last_active_at=updated_at WHERE last_active_at IS NULL")
    # 62：项目级月度费用阈值
    if "monthly_budget" not in _columns(conn, "projects"):
        conn.execute("ALTER TABLE projects ADD COLUMN monthly_budget REAL DEFAULT 0")
    conn.commit()


def _migrate_to_v2(conn):
    """v2：GPU 主机级合并 + 各表补列。"""
    _migrate_gpu_scope(conn)
    _migrate_v2_columns(conn)


def _migrate_to_v3(conn):
    """v3：功能层 F1/F4/F9/F10 补列（数据集快照、护栏、自动处置、通知去重）。

    新表（conclusions / project_templates）由 `SCHEMA` 的
    `CREATE TABLE IF NOT EXISTS` 负责建，这里只补齐已有表的列。
    """
    adds = [
        ("runs", "dataset_json", "TEXT DEFAULT ''"),
        ("runs", "notified_at", "REAL DEFAULT 0"),
        ("experiments", "guard_json", "TEXT DEFAULT ''"),
        ("experiments", "auto_heal", "INTEGER DEFAULT 0"),
        ("project_datasets", "content_hash", "TEXT DEFAULT ''"),
    ]
    for table, column, ddl in adds:
        if column not in _columns(conn, table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_conclusions_project "
                 "ON conclusions(project_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_templates_project "
                 "ON project_templates(project_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_conclusion_refs_run "
                 "ON conclusion_refs(run_id)")
    conn.commit()


def _migrate_to_v4(conn):
    """v4：F14 成本核算 —— 主机补单卡单价。

    卡数不落库：由预约（project_gpu_reservations）反推，没有预约时按 1 张算，
    这样历史 run 不会凭空多出成本。
    """
    if "gpu_price_per_hour" not in _columns(conn, "hosts"):
        conn.execute("ALTER TABLE hosts ADD COLUMN gpu_price_per_hour REAL DEFAULT 0")
    conn.commit()


def _migrate_to_v5(conn):
    """v5：F13 预约到点闭环 —— 项目自动启动开关 + 预约的命令/提醒去重字段。"""
    adds = [
        ("projects", "reservation_auto_start", "INTEGER DEFAULT 0"),
        ("project_gpu_reservations", "command", "TEXT DEFAULT ''"),
        ("project_gpu_reservations", "remind_at", "REAL DEFAULT 0"),
    ]
    for table, column, ddl in adds:
        if column not in _columns(conn, table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
    conn.commit()


# 新增结构变更时：CURRENT_VERSION +1，并在这里追加 {版本号: 函数}
def _migrate_to_v6(conn):
    """v6：F22 运行队列表（老库补建；新库由 SCHEMA 直接建出）。"""
    conn.execute("""CREATE TABLE IF NOT EXISTS run_queue (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        experiment_id INTEGER NOT NULL,
        host_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        dataset_ids TEXT DEFAULT '[]',
        state TEXT DEFAULT 'queued',
        run_id INTEGER DEFAULT 0,
        error TEXT DEFAULT '',
        created_at REAL,
        finished_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_run_queue_state ON run_queue(state, id)")
    conn.commit()


def _migrate_to_v7(conn):
    """v7：F18 数据版本画像表（老库补建；新库由 SCHEMA 直接建出）。"""
    conn.execute("""CREATE TABLE IF NOT EXISTS dataset_stats (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        dataset_id INTEGER NOT NULL,
        project_id INTEGER NOT NULL,
        rows INTEGER DEFAULT 0,
        fields_json TEXT DEFAULT '[]',
        classes_json TEXT DEFAULT '{}',
        source TEXT DEFAULT 'manual',
        created_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_dataset_stats_ds "
                 "ON dataset_stats(dataset_id, id)")
    conn.commit()


_MIGRATIONS = {2: _migrate_to_v2, 3: _migrate_to_v3, 4: _migrate_to_v4,
               5: _migrate_to_v5, 6: _migrate_to_v6, 7: _migrate_to_v7}


def init_db():
    """建表 + 按版本执行迁移（T17：已是最新版本则不做任何探测）。"""
    conn = get_conn()
    conn.executescript(SCHEMA)
    conn.commit()
    version = migrations.version_of(conn)
    if version < migrations.CURRENT_VERSION:
        for v in range(version + 1, migrations.CURRENT_VERSION + 1):
            fn = _MIGRATIONS.get(v)
            if fn:
                fn(conn)
                conn.commit()
        migrations.set_version(conn, migrations.CURRENT_VERSION)
        logging.getLogger(__name__).info(
            "schema migrated: v%s -> v%s", version, migrations.CURRENT_VERSION)
    for sql in USER_INDEXES:
        conn.execute(sql)
    conn.commit()
    _ensure_project_data(conn)


def q(sql, args=()):
    return get_conn().execute(sql, args).fetchall()


def q1(sql, args=()):
    r = get_conn().execute(sql, args).fetchone()
    return dict(r) if r else None


def in_transaction():
    return getattr(_tx_local, "depth", 0) > 0


@contextmanager
def transaction():
    """T1：多步写入的事务边界，块内异常整体回滚。

    只在最外层 commit/rollback；嵌套调用共享同一事务（内层异常会冒泡到最外层）。
    连接沿用 thread-local，因此后台线程需在自己的 transaction() 里操作。
    """
    conn = get_conn()
    depth = getattr(_tx_local, "depth", 0)
    if depth:
        _tx_local.depth = depth + 1
        try:
            yield conn
        finally:
            _tx_local.depth = depth
        return
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError:
        # 该连接已有未提交的隐式事务：直接复用，避免 "cannot start a transaction"
        pass
    _tx_local.depth = 1
    try:
        yield conn
    except Exception:
        conn.rollback()
        _tx_local.depth = 0
        raise
    else:
        conn.commit()
        _tx_local.depth = 0


def ex(sql, args=()):
    conn = get_conn()
    cur = conn.execute(sql, args)
    if not in_transaction():
        conn.commit()
    return cur.lastrowid


def ex_n(sql, args=()):
    """执行写语句并返回受影响行数（UPDATE / DELETE 用；ex() 返回的是 lastrowid）。"""
    conn = get_conn()
    cur = conn.execute(sql, args)
    if not in_transaction():
        conn.commit()
    return cur.rowcount


def now():
    return time.time()


def _j(value, default):
    """把 TEXT 字段解析为 JSON；失败返回默认值。"""
    if isinstance(value, dict if isinstance(default, dict) else list):
        return value
    try:
        return json.loads(value or "") if isinstance(default, (dict, list)) else default
    except Exception:
        return default


def _uid(explicit=None):
    """解析当前用户 id：显式参数 > 上下文 > 默认 admin(1)。

    注意：返回 1 只表示"读系统默认视图"，调用方仍应在鉴权层拦住未登录请求。
    """
    if explicit is not None:
        return int(explicit)
    u = config.current_uid()
    return int(u) if u is not None else 1


# ---------- projects / roles ----------
ROLE_RANK = {"viewer": 1, "editor": 2, "owner": 3}
ACTION_MIN_ROLE = {
    "read": "viewer", "write": "editor", "edit": "editor",
    "run": "editor", "share": "editor", "delete": "owner", "manage": "owner",
}


def role_allows(role, action):
    return ROLE_RANK.get(role or "", 0) >= ROLE_RANK.get(ACTION_MIN_ROLE.get(action, "owner"), 99)


def permissions_for_role(role):
    return {
        "role": role or "",
        "can_read": role_allows(role, "read"),
        "can_write": role_allows(role, "write"),
        "can_run": role_allows(role, "run"),
        "can_share": role_allows(role, "share"),
        "can_delete": role_allows(role, "delete"),
        "can_manage": role_allows(role, "manage"),
    }


def _insert_project(conn, owner_id, name, description="", kind="shared", archived=0):
    t = now()
    pid = conn.execute(
        "INSERT INTO projects(owner_id,name,description,kind,archived,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (owner_id, name, description or "", kind or "shared", 1 if archived else 0, t, t)).lastrowid
    conn.execute(
        "INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) VALUES(?,?,'owner',?)",
        (pid, owner_id, t))
    return pid


def ensure_personal_project(uid=None, conn=None):
    u = _uid(uid)
    own = conn is None
    conn = conn or get_conn()
    row = conn.execute(
        "SELECT id FROM projects WHERE owner_id=? AND kind='personal' ORDER BY id LIMIT 1", (u,)).fetchone()
    if row:
        return row["id"]
    user = conn.execute("SELECT username FROM users WHERE id=?", (u,)).fetchone()
    name = (user["username"] if user else "user" + str(u)) + " 的个人项目"
    pid = _insert_project(conn, u, name, "个人工作区", "personal")
    if own:
        conn.commit()
    return pid


def _ensure_project_data(conn):
    for user in conn.execute("SELECT id FROM users").fetchall():
        ensure_personal_project(user["id"], conn=conn)
    for exp in conn.execute(
            "SELECT id,user_id FROM experiments WHERE COALESCE(project_id,0)=0").fetchall():
        pid = ensure_personal_project(exp["user_id"], conn=conn)
        conn.execute("UPDATE experiments SET project_id=? WHERE id=?", (pid, exp["id"]))
    conn.commit()


def create_project(name, description="", uid=None):
    name = str(name or "").strip()
    if not name:
        return None
    conn = get_conn()
    pid = _insert_project(conn, _uid(uid), name, description, "shared")
    conn.commit()
    return pid


def get_project(pid):
    return q1("SELECT * FROM projects WHERE id=?", (pid,))


def list_projects(uid=None, include_archived=False):
    # T9：读路径不写库。个人项目在 init_db / 建号时保证存在，这里只查询。
    u = _uid(uid)
    where = ["pm.user_id=?"]
    if not include_archived:
        where.append("COALESCE(p.archived,0)=0")
    return [dict(r) for r in q(
        """SELECT p.*, pm.role,
                  (SELECT COUNT(*) FROM experiments e WHERE e.project_id=p.id) AS exp_count
           FROM projects p JOIN project_members pm ON pm.project_id=p.id
           WHERE """ + " AND ".join(where) + " ORDER BY p.id DESC", (u,))]


def get_project_role(pid, uid=None):
    if not pid:
        return ""
    u = _uid(uid)
    row = q1("SELECT role FROM project_members WHERE project_id=? AND user_id=?", (pid, u))
    if row:
        return row["role"]
    project = get_project(pid)
    return "owner" if project and project["owner_id"] == u else ""


def experiment_role(exp, uid=None):
    if not exp:
        return ""
    pid = exp.get("project_id") or 0
    if pid:
        return get_project_role(pid, uid)
    return "owner" if exp.get("user_id") == _uid(uid) else ""


def experiment_permissions(exp, uid=None):
    return permissions_for_role(experiment_role(exp, uid))


def project_permissions(pid, uid=None):
    return permissions_for_role(get_project_role(pid, uid))


def set_project_member(pid, target_uid, role, uid=None):
    role = str(role or "").strip().lower()
    if role not in ROLE_RANK:
        return False
    project = get_project(pid)
    if not project:
        return False
    if not role_allows(get_project_role(pid, uid), "manage"):
        return False
    if int(target_uid) == project["owner_id"]:
        role = "owner"
    ex("""INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at)
           VALUES(?,?,?,?)""", (pid, int(target_uid), role, now()))
    return True


def remove_project_member(pid, target_uid, uid=None):
    project = get_project(pid)
    if not project or int(target_uid) == project["owner_id"]:
        return False
    if not role_allows(get_project_role(pid, uid), "manage"):
        return False
    ex("DELETE FROM project_members WHERE project_id=? AND user_id=?", (pid, int(target_uid)))
    return True


def cancel_member_pending(pid, target_uid, reservations=True, runs=True, uid=None):
    """T19：强制移除成员时回收其未完成占用。

    - 预约：`queued` → `cancelled`（`active` 不动，在用的卡不粗暴打断）
    - run：仅取消仍为 `queued` 的（running 交由 owner 在实验页手动停，避免误杀出结果的任务）
    返回 {"reservations": n, "runs": n, "experiment_ids": [...]}，供审计与播报。
    """
    project = get_project(pid)
    if not project or not role_allows(get_project_role(pid, uid), "manage"):
        return {"reservations": 0, "runs": 0, "experiment_ids": []}
    pid, u = int(pid), int(target_uid)
    exp_ids = set()
    res_rows = q("SELECT id, experiment_id FROM project_gpu_reservations "
                 "WHERE project_id=? AND user_id=? AND status='queued'", (pid, u))
    run_rows = q("""SELECT r.id, r.experiment_id FROM runs r
                    JOIN experiments e ON e.id=r.experiment_id
                    WHERE e.project_id=? AND r.user_id=? AND r.status='queued'""",
                 (pid, u))
    for r in list(res_rows) + list(run_rows):
        if r["experiment_id"]:
            exp_ids.add(int(r["experiment_id"]))
    n_res = n_run = 0
    with transaction():
        if reservations and res_rows:
            n_res = ex_n("UPDATE project_gpu_reservations SET status='cancelled', updated_at=? "
                         "WHERE project_id=? AND user_id=? AND status='queued'",
                         (now(), pid, u))
        if runs:
            for r in run_rows:
                n_run += ex_n("UPDATE runs SET status='stopped', finished_at=? "
                              "WHERE id=? AND status='queued'", (now(), r["id"]))
                add_event(r["experiment_id"], r["id"],
                          "成员被移出项目，排队中的运行已取消", kind="stage")
    return {"reservations": int(n_res or 0), "runs": int(n_run or 0),
            "experiment_ids": sorted(exp_ids)}


def list_project_members(pid, uid=None):
    if not role_allows(get_project_role(pid, uid), "read"):
        return []
    return [dict(r) for r in q(
        """SELECT u.id, u.username, u.role AS global_role, pm.role, pm.created_at
           FROM project_members pm JOIN users u ON u.id=pm.user_id
           WHERE pm.project_id=? ORDER BY pm.id""", (pid,))]


# ---------------- 61 人员目录与项目矩阵 ----------------

def people_directory(uid=None):
    """61：全组人员目录 + 参与项目数（只统计当前用户能看到的项目）。"""
    u = _uid(uid)
    pids = [p["id"] for p in list_projects(u)]
    counts = {}
    if pids:
        marks = ",".join("?" * len(pids))
        for r in q(f"""SELECT user_id, COUNT(*) AS n FROM project_members
                       WHERE project_id IN ({marks}) GROUP BY user_id""", tuple(pids)):
            counts[r["user_id"]] = r["n"]
    out = []
    for r in q("SELECT id, username, email, role FROM users ORDER BY id"):
        out.append({"id": r["id"], "username": r["username"], "role": r["role"],
                    "email": r["email"] or "", "project_count": counts.get(r["id"], 0)})
    return out


def user_project_matrix(uid=None):
    """61：用户 × 项目矩阵，只包含当前用户可访问的项目。"""
    u = _uid(uid)
    projects = [{"id": p["id"], "name": p["name"], "role": p["role"]}
                for p in list_projects(u)]
    pids = [p["id"] for p in projects]
    cells, names = {}, {}
    if pids:
        marks = ",".join("?" * len(pids))
        for r in q(f"""SELECT pm.project_id, pm.user_id, pm.role, u.username
                       FROM project_members pm JOIN users u ON u.id=pm.user_id
                       WHERE pm.project_id IN ({marks}) ORDER BY pm.user_id""",
                   tuple(pids)):
            cells.setdefault(r["user_id"], {})[r["project_id"]] = r["role"]
            names[r["user_id"]] = r["username"]
    order = sorted(names, key=lambda k: names[k])
    return {"projects": projects,
            "users": [{"id": i, "username": names[i]} for i in order],
            "cells": {str(i): {str(pid): role for pid, role in cells[i].items()} for i in order}}


# ---------------- 63 邀请链接与加入申请 ----------------

INVITE_ROLES = ("viewer", "editor")


def _invite_alive(row):
    if not row or row.get("status") != "active":
        return False
    if row.get("expires_at") and float(row["expires_at"]) < now():
        return False
    if int(row.get("max_uses") or 0) and int(row.get("used_count") or 0) >= int(row["max_uses"]):
        return False
    return True


def create_project_invite(pid, role="viewer", hours=72, max_uses=0, uid=None):
    role = str(role or "viewer").strip().lower()
    if role not in INVITE_ROLES:
        return None
    if not role_allows(get_project_role(pid, uid), "manage"):
        return None
    token = secrets.token_urlsafe(24)
    t = now()
    iid = ex("""INSERT INTO project_invites
        (project_id,token,role,created_by,expires_at,max_uses,used_count,status,created_at,updated_at)
        VALUES(?,?,?,?,?,?,0,'active',?,?)""",
        (int(pid), token, role, _uid(uid),
         t + float(hours or 72) * 3600, int(max_uses or 0), t, t))
    return q1("SELECT * FROM project_invites WHERE id=?", (iid,))


def list_project_invites(pid, uid=None):
    if not role_allows(get_project_role(pid, uid), "manage"):
        return []
    rows = [dict(r) for r in q("""SELECT i.*, u.username AS creator_name
        FROM project_invites i LEFT JOIN users u ON u.id=i.created_by
        WHERE i.project_id=? ORDER BY i.id DESC LIMIT 50""", (int(pid),))]
    for r in rows:
        r["alive"] = _invite_alive(r)
    return rows


def revoke_project_invite(iid, pid, uid=None):
    if not role_allows(get_project_role(pid, uid), "manage"):
        return False
    ex("UPDATE project_invites SET status='revoked', updated_at=? WHERE id=? AND project_id=?",
       (now(), int(iid), int(pid)))
    return True


def get_invite_by_token(token):
    return q1("SELECT * FROM project_invites WHERE token=?", (str(token or ""),))


def invite_public_view(token):
    """63：打开链接只回项目名与角色；失效时不回任何项目信息。"""
    inv = get_invite_by_token(token)
    if not _invite_alive(inv):
        return None
    p = get_project(inv["project_id"])
    if not p or int(p.get("archived") or 0):
        return None
    return {"invite": dict(inv),
            "project": {"id": p["id"], "name": p["name"],
                        "description": p.get("description") or ""}}


def apply_project_join(token, message="", uid=None):
    """63：申请加入。已成员 / 已有 pending 时幂等返回，不写重复记录。"""
    inv = get_invite_by_token(token)
    if not _invite_alive(inv):
        return None
    u = _uid(uid)
    pid = int(inv["project_id"])
    if get_project_role(pid, u):
        return {"status": "member", "project_id": pid}
    exist = q1("""SELECT id FROM project_join_requests
                  WHERE project_id=? AND user_id=? AND status='pending'""", (pid, u))
    if exist:
        return {"status": "pending", "request_id": exist["id"], "project_id": pid}
    rid = ex("""INSERT INTO project_join_requests
        (project_id,user_id,invite_id,role,message,status,created_at)
        VALUES(?,?,?,?,?,'pending',?)""",
        (pid, u, int(inv["id"]), inv["role"], str(message or "")[:500], now()))
    return {"status": "created", "request_id": rid, "project_id": pid}


def list_join_requests(pid, uid=None):
    if not role_allows(get_project_role(pid, uid), "manage"):
        return []
    return [dict(r) for r in q("""SELECT r.*, u.username FROM project_join_requests r
        JOIN users u ON u.id=r.user_id
        WHERE r.project_id=? AND r.status='pending' ORDER BY r.id""", (int(pid),))]


def decide_join_request(rid, pid, approve, uid=None):
    if not role_allows(get_project_role(pid, uid), "manage"):
        return False
    row = q1("""SELECT * FROM project_join_requests
                WHERE id=? AND project_id=? AND status='pending'""", (int(rid), int(pid)))
    if not row:
        return False
    actor = _uid(uid)
    if approve:
        if not set_project_member(pid, row["user_id"], row["role"] or "viewer", actor):
            return False
        if row.get("invite_id"):
            ex("UPDATE project_invites SET used_count=COALESCE(used_count,0)+1, updated_at=? WHERE id=?",
               (now(), int(row["invite_id"])))
        add_audit(0, "project", "通过加入申请",
                  {"project_id": int(pid), "user_id": row["user_id"], "role": row["role"]},
                  uid=actor)
    else:
        add_audit(0, "project", "拒绝加入申请",
                  {"project_id": int(pid), "user_id": row["user_id"]}, uid=actor)
    ex("UPDATE project_join_requests SET status=?, decided_by=?, decided_at=? WHERE id=?",
       ("approved" if approve else "rejected", actor, now(), int(rid)))
    return True


def archive_project(pid, archived, uid=None):
    if not role_allows(get_project_role(pid, uid), "manage"):
        return False
    ex("UPDATE projects SET archived=?, updated_at=? WHERE id=?",
       (1 if archived else 0, now(), pid))
    return True


def update_project(pid, name, description="", uid=None):
    project = get_project(pid)
    if not project or not role_allows(get_project_role(pid, uid), "manage"):
        return False
    name = str(name or "").strip()
    if not name or len(name) > 80:
        return False
    ex("UPDATE projects SET name=?, description=?, updated_at=? WHERE id=?",
       (name, str(description or "")[:300], now(), pid))
    return True


def delete_project(pid, uid=None):
    project = get_project(pid)
    if not project or project["kind"] == "personal":
        return False
    if not role_allows(get_project_role(pid, uid), "manage"):
        return False
    # 实验不跟着删除：回到各自用户的个人工作区，避免误删科研数据。
    for exp_row in q("SELECT id, user_id FROM experiments WHERE project_id=?", (pid,)):
        personal = ensure_personal_project(exp_row["user_id"])
        ex("UPDATE experiments SET project_id=?, updated_at=? WHERE id=?",
           (personal, now(), exp_row["id"]))
    ex("DELETE FROM share_comments WHERE share_id IN (SELECT id FROM share_links WHERE project_id=?)", (pid,))
    ex("DELETE FROM share_links WHERE project_id=?", (pid,))
    ex("DELETE FROM project_messages WHERE project_id=?", (pid,))
    ex("DELETE FROM project_datasets WHERE project_id=?", (pid,))
    ex("DELETE FROM project_gpu_reservations WHERE project_id=?", (int(pid),))
    ex("DELETE FROM project_gpu_resources WHERE project_id=?", (int(pid),))
    ex("DELETE FROM kaka_conversations WHERE scope=?", (f"project:{pid}",))
    ex("DELETE FROM project_members WHERE project_id=?", (pid,))
    ex("DELETE FROM projects WHERE id=?", (pid,))
    return True


def set_experiment_project(eid, pid, uid=None):
    exp = get_experiment(eid, uid=uid)
    if not exp or not role_allows(experiment_role(exp, uid), "delete"):
        return False
    if pid and not role_allows(get_project_role(pid, uid), "write"):
        return False
    ex("UPDATE experiments SET project_id=?, updated_at=? WHERE id=?",
       (pid or 0, now(), eid))
    return True


# ---------- users ----------
def get_user(uid):
    return q1("SELECT * FROM users WHERE id=?", (uid,))


def get_user_by_name(username):
    return q1("SELECT * FROM users WHERE username=?", (username,))


def get_user_by_email(email):
    if not email:
        return None
    return q1("SELECT * FROM users WHERE email=?", (str(email).strip().lower(),))


def list_users():
    rows = q("SELECT id,username,role,created_at,last_login FROM users ORDER BY id")
    return [dict(r) for r in rows]


def count_users():
    r = q1("SELECT COUNT(*) AS n FROM users")
    return r["n"] if r else 0


def add_user(username, password_hash, role="member", email=""):
    email = str(email or "").strip().lower()
    uid = ex(
        "INSERT INTO users(username,password_hash,role,email,created_at) VALUES(?,?,?,?,?)",
        (username, password_hash, role, email, now()))
    ensure_personal_project(uid)
    return uid


def get_profile(uid):
    u = get_user(uid)
    if not u:
        return {}
    try:
        return json.loads(u.get("profile_json") or "{}") or {}
    except Exception:
        return {}


def save_profile(uid, profile):
    ex("UPDATE users SET profile_json=? WHERE id=?",
       (json.dumps(profile or {}, ensure_ascii=False), uid))


def update_user(uid, **fields):
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    ex(f"UPDATE users SET {cols} WHERE id=?", list(fields.values()) + [uid])


def delete_user(uid):
    """删除用户及其全部数据（含工作区），禁止删最后一个管理员由上层校验。"""
    import shutil
    from config import WORKSPACE_DIR
    exp_ids = [r["id"] for r in q("SELECT id FROM experiments WHERE user_id=?", (uid,))]
    for eid in exp_ids:
        shutil.rmtree(os.path.join(WORKSPACE_DIR, str(eid)), ignore_errors=True)
    for table in ("metrics",):
        ex(f"DELETE FROM {table} WHERE run_id IN (SELECT id FROM runs WHERE user_id=?)", (uid,))
    for table in ("events", "audit_log", "usage_log", "runs", "experiments", "hosts",
                  "ai_outputs", "ai_eval_cases", "ai_eval_runs", "ai_tool_audit",
                  "project_messages", "project_datasets"):
        ex(f"DELETE FROM {table} WHERE user_id=?", (uid,))
    conv_ids = [r["id"] for r in q("SELECT id FROM kaka_conversations WHERE user_id=?", (uid,))]
    for cid in conv_ids:
        ex("DELETE FROM kaka_messages WHERE conversation_id=?", (cid,))
    ex("DELETE FROM kaka_conversations WHERE user_id=?", (uid,))
    owned_projects = [r["id"] for r in q("SELECT id FROM projects WHERE owner_id=?", (uid,))]
    for pid in owned_projects:
        ex("DELETE FROM project_members WHERE project_id=?", (pid,))
    ex("DELETE FROM projects WHERE owner_id=?", (uid,))
    ex("DELETE FROM project_members WHERE user_id=?", (uid,))
    ex("DELETE FROM users WHERE id=?", (uid,))
    import shutil as _sh
    _sh.rmtree(os.path.join(config.USERS_DIR, str(uid)), ignore_errors=True)
    return exp_ids


# ---------- hosts ----------
_HOST_PUBLIC_COLS = ("id", "user_id", "name", "host", "port", "username", "auth_type",
                     "workdir", "python_bin", "gpu", "created_at")


# ---------- github remote credentials ----------
def list_git_remotes(uid=None):
    return [dict(r) for r in q(
        "SELECT * FROM git_remotes WHERE user_id=? ORDER BY id DESC", (_uid(uid),))]


def get_git_remote(rid, uid=None):
    row = q1("SELECT * FROM git_remotes WHERE id=? AND user_id=?", (rid, _uid(uid)))
    return dict(row) if row else None


def get_git_remote_by_repo(repo_full_name, uid=None):
    row = q1("SELECT * FROM git_remotes WHERE repo_full_name=? AND user_id=?",
             (repo_full_name, _uid(uid)))
    return dict(row) if row else None


def add_git_remote(repo_full_name, token_enc, token_hint, uid=None,
                   provider="github", default_branch="main"):
    return ex(
        """INSERT INTO git_remotes(user_id,provider,repo_full_name,token_enc,token_hint,
           default_branch,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)""",
        (_uid(uid), provider, repo_full_name, token_enc, token_hint,
         default_branch, now(), now()))


def update_git_remote(rid, uid=None, **fields):
    allowed = ("repo_full_name", "token_enc", "token_hint", "default_branch")
    sets, args = [], []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k}=?")
            args.append(v)
    if not sets:
        return 0
    sets.append("updated_at=?")
    args.append(now())
    args.extend((rid, _uid(uid)))
    return ex(f"UPDATE git_remotes SET {','.join(sets)} WHERE id=? AND user_id=?", tuple(args))


def delete_git_remote(rid, uid=None):
    return ex("DELETE FROM git_remotes WHERE id=? AND user_id=?", (rid, _uid(uid)))


# ---------- 分享链接与访客批注 ----------
def add_share_link(token, eid, uid=None, password_hash="", salt="",
                   expires_at=None, max_views=0, redact=0, project_id=0):
    return ex(
        """INSERT INTO share_links(token,user_id,experiment_id,project_id,password_hash,salt,
           expires_at,max_views,redact,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (token, _uid(uid), eid or 0, project_id or 0, password_hash, salt, expires_at,
         max_views, redact, now()))


def get_share_link(token):
    row = q1("SELECT * FROM share_links WHERE token=?", (token,))
    return dict(row) if row else None


def list_share_links(eid, uid=None):
    return [dict(r) for r in q(
        "SELECT * FROM share_links WHERE experiment_id=? AND user_id=? ORDER BY id DESC",
        (eid, _uid(uid)))]


def list_project_share_links(pid, uid=None):
    # 权限由 API 层按项目角色校验，owner 应能看到 editor 创建的链接。
    return [dict(r) for r in q(
        "SELECT * FROM share_links WHERE project_id=? ORDER BY id DESC", (pid,))]


def incr_share_views(sid):
    return ex("UPDATE share_links SET views=views+1 WHERE id=?", (sid,))


def set_share_password_hash(sid, password_hash):
    """T28：老 sha256 分享密码在验证成功后透明升级为 PBKDF2。"""
    return ex("UPDATE share_links SET password_hash=? WHERE id=?", (password_hash, sid))


def revoke_share_link(sid, uid=None):
    # 权限由 API 层按实验/项目角色判断；项目 owner 可撤销 editor 创建的链接。
    return ex("UPDATE share_links SET revoked=1 WHERE id=?", (sid,))


def add_share_comment(share_id, eid, content, visitor="", run_id=None, uid=None):
    return ex(
        """INSERT INTO share_comments(share_id,user_id,experiment_id,run_id,visitor,content,ts)
           VALUES(?,?,?,?,?,?,?)""",
        (share_id, _uid(uid), eid, run_id, visitor, content, now()))


def list_share_comments(eid, uid=None):
    return [dict(r) for r in q(
        """SELECT c.*, s.token AS share_token FROM share_comments c
           LEFT JOIN share_links s ON s.id=c.share_id
           WHERE c.experiment_id=? AND c.user_id=? ORDER BY c.id DESC""",
        (eid, _uid(uid)))]


def _host_public(row):
    return {k: row[k] for k in _HOST_PUBLIC_COLS} if row else None


def list_hosts(uid=None):
    rows = q("SELECT * FROM hosts WHERE user_id=? ORDER BY id DESC", (_uid(uid),))
    return [_host_public(r) for r in rows]


def get_host(hid, uid=None, include_secrets=False):
    row = q1("SELECT * FROM hosts WHERE id=? AND user_id=?", (hid, _uid(uid)))
    if not row:
        return None
    if not include_secrets:
        return _host_public(row)
    row = dict(row)
    row["password"] = crypto.decrypt(row.get("password"))
    row["key_path"] = crypto.decrypt(row.get("key_path"))
    return row


def add_host(d, uid=None):
    try:
        price = max(0.0, float(d.get("gpu_price_per_hour") or 0))
    except (TypeError, ValueError):
        price = 0.0
    return ex(
        """INSERT INTO hosts(user_id,name,host,port,username,auth_type,password,key_path,workdir,python_bin,gpu,gpu_price_per_hour,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (_uid(uid), d["name"], d["host"], int(d.get("port") or 22), d["username"],
         d.get("auth_type", "password"), crypto.encrypt(d.get("password", "")),
         crypto.encrypt(d.get("key_path", "")),
         d.get("workdir", "~/research-runs"), d.get("python_bin", "python3"),
         int(d.get("gpu", 0)), price, now()))


def migrate_host_secrets():
    """把已有明文 SSH 密码 / 私钥路径原地加密；重复调用安全。"""
    rows = q("SELECT id,password,key_path FROM hosts")
    for row in rows:
        patch = {}
        for key in ("password", "key_path"):
            value = row[key] or ""
            if value and not str(value).startswith(crypto.PREFIX):
                patch[key] = crypto.encrypt(value)
        if patch:
            cols = ", ".join(f"{k}=?" for k in patch)
            ex(f"UPDATE hosts SET {cols} WHERE id=?", list(patch.values()) + [row["id"]])


def delete_host(hid, uid=None):
    ex("DELETE FROM hosts WHERE id=? AND user_id=?", (hid, _uid(uid)))


def set_host_price(hid, price, uid=None):
    """F14：设置单卡单价（元/卡·小时）；0 表示这台机器不计费。

    负数与 NaN 一律拒绝——静默钳成 0 会让用户以为自己设成功了。
    """
    try:
        value = float(price)
    except (TypeError, ValueError):
        return False
    if value < 0 or value != value:
        return False
    ex("UPDATE hosts SET gpu_price_per_hour=? WHERE id=? AND user_id=?",
       (value, int(hid), _uid(uid)))
    return True


# ---------- terminal tickets ----------
def issue_terminal_ticket(uid, host_id, ttl_sec=60, read_only=False):
    token = secrets.token_urlsafe(24)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    expires_at = now() + max(10, int(ttl_sec or 60))
    ex("DELETE FROM terminal_tickets WHERE expires_at < ?", (now() - 3600,))
    ex("""INSERT INTO terminal_tickets(token_hash,uid,host_id,expires_at,read_only)
          VALUES(?,?,?,?,?)""",
       (token_hash, uid, host_id, expires_at, 1 if read_only else 0))
    return token, expires_at


def consume_terminal_ticket(token, uid, host_id):
    """原子消费一次性终端票据；成功返回 {'read_only': bool}，失败返回 None。"""
    if not token:
        return None
    token_hash = hashlib.sha256(str(token).encode("utf-8")).hexdigest()
    conn = get_conn()
    ts = now()
    cur = conn.execute(
        """UPDATE terminal_tickets SET used_at=?
           WHERE token_hash=? AND uid=? AND host_id=? AND used_at IS NULL AND expires_at>?""",
        (ts, token_hash, uid, host_id, ts))
    conn.commit()
    if cur.rowcount == 0:
        return None
    row = q1("SELECT read_only FROM terminal_tickets WHERE token_hash=?", (token_hash,))
    ex("DELETE FROM terminal_tickets WHERE token_hash=?", (token_hash,))
    return {"read_only": bool(row and row["read_only"])}


# ---------- password reset tokens ----------
def issue_password_reset_token(uid, ttl_sec=1800):
    """签发密码重置令牌：只返回明文 token，库里只存 sha256 摘要。"""
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    ts = now()
    expires_at = ts + max(60, int(ttl_sec or 1800))
    # 同一用户旧的有效令牌先失效，避免多个链接并存
    ex("UPDATE password_reset_tokens SET used_at=? WHERE uid=? AND used_at IS NULL AND expires_at>?",
       (ts, uid, ts))
    ex("DELETE FROM password_reset_tokens WHERE expires_at < ?", (ts - 86400,))
    ex("""INSERT INTO password_reset_tokens(token_hash,uid,expires_at,created_at)
          VALUES(?,?,?,?)""", (token_hash, uid, expires_at, ts))
    return token, expires_at


def consume_password_reset_token(token):
    """原子消费重置令牌；成功返回 uid，失败（过期/已用/无效）返回 None。"""
    if not token:
        return None
    token_hash = hashlib.sha256(str(token).encode("utf-8")).hexdigest()
    conn = get_conn()
    ts = now()
    cur = conn.execute(
        """UPDATE password_reset_tokens SET used_at=?
           WHERE token_hash=? AND used_at IS NULL AND expires_at>?""",
        (ts, token_hash, ts))
    conn.commit()
    if cur.rowcount == 0:
        return None
    row = q1("SELECT uid FROM password_reset_tokens WHERE token_hash=?", (token_hash,))
    ex("DELETE FROM password_reset_tokens WHERE token_hash=?", (token_hash,))
    return row["uid"] if row else None


# ---------- experiments ----------
def _accessible_exp_sql(alias="e"):
    return (f"({alias}.user_id=? OR EXISTS("
            f"SELECT 1 FROM project_members pm WHERE pm.project_id={alias}.project_id AND pm.user_id=?))")


def list_experiments(uid=None, search="", tags=None, status="", archived=None,
                     project_id=None, include_archived_projects=False,
                     limit=None, offset=0):
    """列出当前用户拥有的项目实验及通过项目角色可见的协作实验。

    T2：项目角色随主查询一次 JOIN 取回，不再逐行调用 experiment_role()
    （50 个实验原来 ≈150 条 SQL）。limit=None 时不分页，供模板/聚合调用。
    """
    u = _uid(uid)
    where, args = [_accessible_exp_sql("e")], [u, u]
    if not include_archived_projects:
        where.append("COALESCE(p.archived,0)=0")
    if project_id:
        where.append("e.project_id=?")
        args.append(project_id)
    if archived is None:
        pass  # 默认全部，调用方自行过滤
    else:
        where.append("COALESCE(e.archived,0)=?")
        args.append(1 if archived else 0)
    if status:
        where.append("e.status=?")
        args.append(status)
    if tags:
        for tag in tags:
            where.append("(',' || COALESCE(e.tags,'') || ',') LIKE ?")
            args.append(f"%,{tag},%")
    if search:
        kw = f"%{search.strip()}%"
        where.append("(e.title LIKE ? OR e.innovation LIKE ? OR e.plan_json LIKE ? OR COALESCE(e.tags,'') LIKE ?)")
        args.extend([kw, kw, kw, kw])
    sql = ("""SELECT e.*, p.name AS project_name,
                       (SELECT COUNT(*) FROM runs r WHERE r.experiment_id=e.id) AS run_count,
                       pm.role AS _pm_role, p.owner_id AS _owner_id
                FROM experiments e
                LEFT JOIN projects p ON p.id=e.project_id
                LEFT JOIN project_members pm
                       ON pm.project_id=e.project_id AND pm.user_id=?
                WHERE """ + " AND ".join(where) + " ORDER BY e.id DESC")
    params = [u] + list(args)
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params.extend([max(1, int(limit)), max(0, int(offset or 0))])
    rows = q(sql, tuple(params))
    out = []
    for r in rows:
        d = dict(r)
        pm_role = d.pop("_pm_role", None)
        owner_id = d.pop("_owner_id", None)
        if d.get("project_id"):
            d["project_role"] = pm_role or ("owner" if owner_id == u else "")
        else:
            d["project_role"] = "owner" if d.get("user_id") == u else ""
        d.pop("innovation", None)
        d.pop("plan_json", None)
        d.pop("code_json", None)
        out.append(d)
    return out


def global_timeline(limit=80, uid=None, kinds=None):
    """跨实验合并关键事件：run 锁定 / 完成 / 结论 / 判据变更 / 创建。"""
    u = _uid(uid)
    sql = """SELECT a.experiment_id, a.run_id, a.stage, a.action, a.decision, a.ts,
                    e.title AS exp_title, p.name AS project_name
             FROM audit_log a
             JOIN experiments e ON e.id=a.experiment_id
             LEFT JOIN projects p ON p.id=e.project_id
             WHERE a.experiment_id IN (
                 SELECT e2.id FROM experiments e2 LEFT JOIN projects p2 ON p2.id=e2.project_id
                 WHERE """ + _accessible_exp_sql("e2") + " AND COALESCE(p2.archived,0)=0)"
    args = [u, u]
    if kinds:
        sql += " AND a.action IN (%s)" % ",".join("?" * len(kinds))
        args.extend(kinds)
    sql += " ORDER BY a.id DESC LIMIT ?"
    args.append(limit)
    return [dict(r) for r in q(sql, tuple(args))]


def get_experiment(eid, uid=None):
    u = _uid(uid)
    return q1("""SELECT e.* FROM experiments e WHERE e.id=? AND """ + _accessible_exp_sql("e"),
              (eid, u, u))


def create_experiment(title, innovation, uid=None, template_id="", project_id=0):
    u = _uid(uid)
    pid = int(project_id or 0) or ensure_personal_project(u)
    if not role_allows(get_project_role(pid, u), "write"):
        return None
    t = now()
    return ex("""INSERT INTO experiments(user_id,project_id,title,innovation,status,template_id,created_at,updated_at)
                 VALUES(?,?,?,?,?,?,?,?)""",
              (u, pid, title, innovation, "draft", template_id or "", t, t))


def update_experiment(eid, uid=None, **fields):
    if not fields:
        return
    u = _uid(uid)
    exp = get_experiment(eid, uid=u)
    if not exp or not role_allows(experiment_role(exp, u), "write"):
        return
    fields["updated_at"] = now()
    cols = ", ".join(f"{k}=?" for k in fields)
    ex(f"UPDATE experiments SET {cols} WHERE id=?", list(fields.values()) + [eid])


def delete_experiment(eid, uid=None):
    u = _uid(uid)
    exp = get_experiment(eid, uid=u)
    if not exp or not role_allows(experiment_role(exp, u), "delete"):
        return
    ex("DELETE FROM metrics WHERE run_id IN (SELECT id FROM runs WHERE experiment_id=?)", (eid,))
    ex("DELETE FROM events WHERE experiment_id=?", (eid,))
    ex("DELETE FROM stream_events WHERE experiment_id=?", (eid,))
    ex("DELETE FROM audit_log WHERE experiment_id=?", (eid,))
    ex("DELETE FROM usage_log WHERE experiment_id=?", (eid,))
    ex("DELETE FROM share_comments WHERE experiment_id=?", (eid,))
    ex("DELETE FROM share_links WHERE experiment_id=?", (eid,))
    ex("DELETE FROM ai_outputs WHERE experiment_id=?", (eid,))
    ex("DELETE FROM runs WHERE experiment_id=?", (eid,))
    ex("DELETE FROM experiments WHERE id=?", (eid,))


# ---------- runs ----------
def create_run(experiment_id, host_id, remote_dir, local_dir, uid=None, git_sha=""):
    return ex("""INSERT INTO runs(user_id,experiment_id,host_id,remote_dir,local_dir,status,started_at,git_sha)
                 VALUES(?,?,?,?,?,?,?,?)""",
              (_uid(uid), experiment_id, host_id, remote_dir, local_dir, "pending", now(), git_sha or ""))


def get_run(rid, uid=None):
    run = q1("SELECT * FROM runs WHERE id=?", (rid,))
    if not run or not get_experiment(run["experiment_id"], uid=uid):
        return None
    return run


def list_runs(experiment_id, uid=None):
    if not get_experiment(experiment_id, uid=uid):
        return []
    return [dict(r) for r in q(
        "SELECT * FROM runs WHERE experiment_id=? ORDER BY id DESC", (experiment_id,))]


def latest_run(experiment_id, uid=None):
    if not get_experiment(experiment_id, uid=uid):
        return None
    return q1("SELECT * FROM runs WHERE experiment_id=? ORDER BY id DESC LIMIT 1",
              (experiment_id,))


def recent_runs(limit=8, uid=None):
    """首页最近运行：带实验标题，按 id 倒序。"""
    u = _uid(uid)
    return [dict(r) for r in q(
        """SELECT r.*, e.title AS exp_title, p.name AS project_name FROM runs r
           JOIN experiments e ON e.id = r.experiment_id
           LEFT JOIN projects p ON p.id=e.project_id
           WHERE """ + _accessible_exp_sql("e") + """
             AND COALESCE(p.archived,0)=0
           ORDER BY r.id DESC LIMIT ?""", (u, u, limit))]


def update_run(rid, uid=None, **fields):
    if not fields:
        return
    u = _uid(uid)
    run = get_run(rid, uid=u)
    if not run:
        return
    exp = get_experiment(run["experiment_id"], uid=u)
    if run.get("user_id") != u and not role_allows(experiment_role(exp, u), "write"):
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    ex(f"UPDATE runs SET {cols} WHERE id=?", list(fields.values()) + [rid])


def active_runs(uid=None):
    """uid=None 时查所有用户（仅 bootstrap 用）；显式 uid 只查该用户。"""
    if uid is None and config.current_uid() is None:
        return [dict(r) for r in q(
            "SELECT * FROM runs WHERE status IN ('pending','uploading','setup','running')")]
    return [dict(r) for r in q(
        "SELECT * FROM runs WHERE user_id=? AND status IN ('pending','uploading','setup','running')",
        (_uid(uid),))]


# ---------- metrics ----------
def add_metric(run_id, name, value, step=None):
    ex("INSERT INTO metrics(run_id,name,value,step,ts) VALUES(?,?,?,?,?)",
       (run_id, name, value, step, now()))


def metrics_series(run_id, limit=800):
    rows = q("""SELECT name,value,step,ts FROM metrics WHERE run_id=? ORDER BY id DESC LIMIT ?""",
             (run_id, limit * 8))
    series = {}
    for r in rows:
        series.setdefault(r["name"], []).append(
            {"v": r["value"], "s": r["step"], "t": r["ts"]})
    for k in series:
        series[k] = list(reversed(series[k]))[-limit:]
    return series


# ---------- events ----------
def add_event(experiment_id, run_id, message, kind="log", level="info", uid=None):
    eid = ex("INSERT INTO events(user_id,experiment_id,run_id,kind,level,message,ts) VALUES(?,?,?,?,?,?,?)",
             (_uid(uid), experiment_id, run_id, kind, level, message, now()))
    return eid


def events_after(experiment_id, last_id=0, limit=400, uid=None):
    return [dict(r) for r in q(
        "SELECT * FROM events WHERE experiment_id=? AND user_id=? AND id>? ORDER BY id ASC LIMIT ?",
        (experiment_id, _uid(uid), last_id, limit))]


def recent_events(run_id, limit=800):
    rows = q("SELECT * FROM events WHERE run_id=? ORDER BY id DESC LIMIT ?", (run_id, limit))
    return [dict(r) for r in reversed(rows)]


# ---------- stream events（SSE 事件日志，重启/断线可补发） ----------
def add_stream_event(experiment_id, event_type, payload, run_id=None, uid=None):
    """把一条实时事件落库，返回全局自增 id 供 SSE id: 字段使用。"""
    return ex(
        "INSERT INTO stream_events(user_id,experiment_id,run_id,type,payload,ts) VALUES(?,?,?,?,?,?)",
        (_uid(uid), experiment_id, run_id, event_type,
         json.dumps(payload, ensure_ascii=False), now()))


def stream_events_after(experiment_id, last_id=0, limit=500, uid=None):
    """读取游标之后落库的事件，用于 SSE 断线补发。"""
    return [dict(r) for r in q(
        "SELECT * FROM stream_events WHERE experiment_id=? AND user_id=? AND id>? "
        "ORDER BY id ASC LIMIT ?", (experiment_id, _uid(uid), last_id, limit))]


def stream_event_cursor(experiment_id, uid=None):
    r = q1("SELECT MAX(id) AS m FROM stream_events WHERE experiment_id=? AND user_id=?",
           (experiment_id, _uid(uid)))
    return (r and r["m"]) or 0


def prune_stream_events(experiment_id, keep=2000, uid=None):
    """清理实验的旧事件，只保留最近 keep 条，避免 journal 无限膨胀。"""
    ex("""DELETE FROM stream_events WHERE experiment_id=? AND user_id=? AND id <=
          (SELECT COALESCE(MAX(id),0)-? FROM stream_events WHERE experiment_id=? AND user_id=?)""",
       (experiment_id, _uid(uid), keep, experiment_id, _uid(uid)))


def touch_run(rid, uid=None):
    """监控线程每轮写一次心跳。"""
    ex("UPDATE runs SET heartbeat_at=? WHERE id=? AND user_id=?", (now(), rid, _uid(uid)))


def stale_running_runs(heartbeat_timeout=90, uid=None):
    """找出状态仍为运行中、但心跳超时的 run（含从未写过心跳的旧库记录）。"""
    cutoff = now() - heartbeat_timeout
    if uid is None and config.current_uid() is None:
        return [dict(r) for r in q(
            """SELECT * FROM runs WHERE status IN ('running','setup','uploading')
               AND (heartbeat_at IS NULL OR heartbeat_at < ?)""", (cutoff,))]
    return [dict(r) for r in q(
        """SELECT * FROM runs WHERE user_id=? AND status IN ('running','setup','uploading')
           AND (heartbeat_at IS NULL OR heartbeat_at < ?)""", (_uid(uid), cutoff))]


# ---------- audit / usage ----------
def add_audit(experiment_id, stage, action, detail=None, decision="", run_id=None,
              actor="", uid=None):
    return ex(
        """INSERT INTO audit_log(user_id,experiment_id,run_id,stage,action,decision,actor,detail_json,ts)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (_uid(uid), experiment_id, run_id, stage, action, decision, actor,
         json.dumps(detail or {}, ensure_ascii=False), now()))


def list_audits(experiment_id, limit=200, uid=None):
    rows = q("""SELECT * FROM audit_log WHERE experiment_id=? AND user_id=?
                ORDER BY id DESC LIMIT ?""", (experiment_id, _uid(uid), limit))
    out = []
    for r in rows:
        item = dict(r)
        try:
            item["detail"] = json.loads(item.get("detail_json") or "{}")
        except Exception:
            item["detail"] = {}
        out.append(item)
    return out


def add_usage(stage, model="", prompt_tokens=0, completion_tokens=0,
              cost=0.0, request_id="", experiment_id=None, run_id=None, uid=None):
    return ex(
        """INSERT INTO usage_log(user_id,experiment_id,run_id,stage,model,prompt_tokens,
                                  completion_tokens,total_tokens,cost,request_id,ts)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (_uid(uid), experiment_id, run_id, stage, model, int(prompt_tokens or 0),
         int(completion_tokens or 0), int(prompt_tokens or 0) + int(completion_tokens or 0),
         float(cost or 0), request_id or "", now()))


def _month_bounds(month):
    """把 '2026-11' 解析成 [start_ts, end_ts)，非法返回 None。"""
    try:
        y, m = [int(x) for x in str(month).split("-")[:2]]
        if not (1 <= m <= 12):
            return None
        start = time.mktime((y, m, 1, 0, 0, 0, 0, 0, -1))
        y2, m2 = (y + 1, 1) if m == 12 else (y, m + 1)
        end = time.mktime((y2, m2, 1, 0, 0, 0, 0, 0, -1))
        return start, end
    except Exception:
        return None


def _usage_filter(alias="", experiment_id=None, uid=None, project_id=None, month=None):
    p = (alias + ".") if alias else ""
    where, args = [], []
    if project_id is not None:
        where.append(f"{p}experiment_id IN (SELECT id FROM experiments WHERE project_id=?)")
        args.append(int(project_id))
    else:
        where.append(f"{p}user_id=?")
        args.append(_uid(uid))
    if experiment_id is not None:
        where.append(f"{p}experiment_id=?")
        args.append(int(experiment_id))
    if month:
        bounds = _month_bounds(month)
        if bounds:
            where.append(f"{p}ts>=? AND {p}ts<?")
            args += list(bounds)
    return (" AND ".join(where) or "1=1"), args


def usage_summary(experiment_id=None, uid=None, project_id=None, month=None):
    """用量汇总：默认按用户，传 project_id 时按项目内实验（项目 × 人）。

    除原有的 calls / *_tokens / cost 外，返回 by_stage、by_user、top_experiments。
    """
    where, args = _usage_filter("", experiment_id, uid, project_id, month)
    row = q1(f"""SELECT COUNT(*) AS calls,
                        COALESCE(SUM(prompt_tokens),0) AS prompt_tokens,
                        COALESCE(SUM(completion_tokens),0) AS completion_tokens,
                        COALESCE(SUM(total_tokens),0) AS total_tokens,
                        COALESCE(SUM(cost),0) AS cost
                 FROM usage_log WHERE {where}""", tuple(args))
    out = dict(row or {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                       "total_tokens": 0, "cost": 0})
    out["by_stage"] = [dict(r) for r in q(f"""SELECT COALESCE(NULLIF(stage,''),'other') AS stage,
            COUNT(*) AS calls, COALESCE(SUM(total_tokens),0) AS total_tokens,
            COALESCE(SUM(cost),0) AS cost FROM usage_log WHERE {where}
            GROUP BY 1 ORDER BY cost DESC""", tuple(args))]
    w2, a2 = _usage_filter("g", experiment_id, uid, project_id, month)
    out["by_user"] = [dict(r) for r in q(f"""SELECT g.user_id, u.username,
            COUNT(*) AS calls, COALESCE(SUM(g.total_tokens),0) AS total_tokens,
            COALESCE(SUM(g.cost),0) AS cost FROM usage_log g
            LEFT JOIN users u ON u.id=g.user_id WHERE {w2}
            GROUP BY g.user_id ORDER BY cost DESC""", tuple(a2))]
    out["top_experiments"] = [dict(r) for r in q(f"""SELECT g.experiment_id, e.title,
            COUNT(*) AS calls, COALESCE(SUM(g.total_tokens),0) AS total_tokens,
            COALESCE(SUM(g.cost),0) AS cost FROM usage_log g
            LEFT JOIN experiments e ON e.id=g.experiment_id
            WHERE {w2} AND g.experiment_id>0
            GROUP BY g.experiment_id ORDER BY cost DESC LIMIT 5""", tuple(a2))]
    return out


def project_monthly_budget(pid):
    row = q1("SELECT monthly_budget FROM projects WHERE id=?", (int(pid),))
    return float(row["monthly_budget"] or 0) if row else 0.0


def project_usage(pid, month=None):
    """62：项目本月用量 + 阈值，超阈值只提示不阻断。"""
    month = month or time.strftime("%Y-%m")
    data = usage_summary(project_id=pid, month=month)
    budget = project_monthly_budget(pid)
    cost = float(data.get("cost") or 0)
    data["month"] = month
    data["budget"] = budget
    data["over_budget"] = bool(budget > 0 and cost > budget)
    data["ratio"] = round(cost / budget, 3) if budget > 0 else 0
    return data


def projects_with_budget():
    """T20：设了月度预算且未归档的项目（后台巡检用）。"""
    return [dict(r) for r in q(
        "SELECT id, name, monthly_budget FROM projects "
        "WHERE COALESCE(monthly_budget,0)>0 AND COALESCE(archived,0)=0 "
        "ORDER BY id")]


def budget_alert_sent_today(pid, day=None):
    """T20：今天是否已经播报过预算提醒（跨重启有效，靠群聊消息去重）。"""
    day = day or time.strftime("%Y-%m-%d")
    start = time.mktime(time.strptime(day, "%Y-%m-%d"))
    row = q1("""SELECT id FROM project_messages
                WHERE project_id=? AND created_at>=? AND content_json LIKE '%budget_alert%'
                LIMIT 1""", (int(pid), start))
    return bool(row)


# ---------------- AI P0：可信输出 / 评测 / 工具审计 ----------------

def add_ai_output(experiment_id, run_id, kind, tier, summary="",
                  content=None, evidence=None, uid=None):
    return ex(
        """INSERT INTO ai_outputs(user_id,experiment_id,run_id,kind,tier,summary,
                                   content_json,evidence_json,created_at)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (_uid(uid), int(experiment_id or 0), int(run_id or 0), str(kind), str(tier),
         str(summary or "")[:500],
         json.dumps(content or {}, ensure_ascii=False),
         json.dumps(evidence or {}, ensure_ascii=False), now()))


def list_ai_outputs(experiment_id=None, run_id=None, uid=None, limit=100):
    args = [_uid(uid)]
    where = "user_id=?"
    if experiment_id is not None:
        where += " AND experiment_id=?"
        args.append(experiment_id)
    if run_id is not None:
        where += " AND run_id=?"
        args.append(run_id)
    args.append(int(limit or 100))
    return [dict(r) for r in q(
        f"SELECT * FROM ai_outputs WHERE {where} ORDER BY id DESC LIMIT ?", tuple(args))]


def ai_eval_case_count(uid=None):
    row = q1("SELECT COUNT(*) AS n FROM ai_eval_cases WHERE user_id=?", (_uid(uid),))
    return int((row or {}).get("n") or 0)


def seed_ai_eval_cases(cases, uid=None):
    u = _uid(uid)
    existing = {r["name"] for r in q(
        "SELECT name FROM ai_eval_cases WHERE user_id=?", (u,))}
    added = 0
    for case in cases:
        if case["name"] in existing:
            continue
        ex("""INSERT INTO ai_eval_cases(user_id,category,name,payload_json,expected_json,enabled,created_at)
              VALUES(?,?,?,?,?,1,?)""",
           (u, case["category"], case["name"],
            json.dumps(case.get("payload") or {}, ensure_ascii=False),
            json.dumps(case.get("expected") or {}, ensure_ascii=False), now()))
        added += 1
    return added


def list_ai_eval_cases(uid=None):
    rows = q("SELECT * FROM ai_eval_cases WHERE user_id=? ORDER BY category,name", (_uid(uid),))
    out = []
    for row in rows:
        r = dict(row)
        r["payload"] = json.loads(r.pop("payload_json") or "{}")
        r["expected"] = json.loads(r.pop("expected_json") or "{}")
        out.append(r)
    return out


def add_ai_eval_run(model, prompt_version, scores, passed, total, uid=None):
    return ex(
        """INSERT INTO ai_eval_runs(user_id,model,prompt_version,scores_json,passed,total,created_at)
           VALUES(?,?,?,?,?,?,?)""",
        (_uid(uid), str(model or ""), str(prompt_version or ""),
         json.dumps(scores or [], ensure_ascii=False), int(passed), int(total), now()))


def list_ai_eval_runs(uid=None, limit=10):
    rows = q("SELECT * FROM ai_eval_runs WHERE user_id=? ORDER BY id DESC LIMIT ?",
             (_uid(uid), int(limit or 10)))
    out = []
    for row in rows:
        r = dict(row)
        r["scores"] = json.loads(r.pop("scores_json") or "[]")
        out.append(r)
    return out


def add_ai_tool_audit(tool, args, result, status, role="", uid=None):
    return ex(
        """INSERT INTO ai_tool_audit(user_id,tool,args_json,result_json,status,role,created_at)
           VALUES(?,?,?,?,?,?,?)""",
        (_uid(uid), str(tool), json.dumps(args or {}, ensure_ascii=False)[:4000],
         json.dumps(result or {}, ensure_ascii=False)[:4000], str(status), str(role or ""), now()))


def list_ai_tool_audit(uid=None, limit=50):
    rows = q("SELECT * FROM ai_tool_audit WHERE user_id=? ORDER BY id DESC LIMIT ?",
             (_uid(uid), int(limit or 50)))
    out = []
    for row in rows:
        r = dict(row)
        r["args"] = json.loads(r.pop("args_json") or "{}")
        r["result"] = json.loads(r.pop("result_json") or "{}")
        out.append(r)
    return out


# ---------------- 卡卡智能体：群聊 / 数据集资产 ----------------

def add_project_message(project_id, kind, content, extra=None, uid=None):
    return ex(
        """INSERT INTO project_messages(user_id,project_id,kind,content,content_json,created_at)
           VALUES(?,?,?,?,?,?)""",
        (_uid(uid), int(project_id), str(kind), str(content or "")[:8000],
         json.dumps(extra or {}, ensure_ascii=False), now()))


def list_project_messages(project_id, uid=None, limit=100):
    rows = q(
        """SELECT m.*, u.username FROM project_messages m
           LEFT JOIN users u ON u.id=m.user_id
           WHERE m.project_id=? ORDER BY m.id DESC LIMIT ?""",
        (int(project_id), int(limit or 100)))
    out = []
    for row in rows:
        r = dict(row)
        r["extra"] = json.loads(r.pop("content_json") or "{}")
        out.append(r)
    out.reverse()
    return out


def add_project_dataset(project_id, name, uid=None, version="", paper="",
                        evidence="", url="", url_type="", license_name="",
                        status="candidate"):
    """F1：登记数据集并生成版本号 / 内容指纹（同名新增自动递增 v1、v2…）。"""
    name = str(name or "").strip()[:160]
    if not name:
        return None
    version = str(version or "").strip()[:80]
    if not version:
        row = q1("SELECT COUNT(*) AS n FROM project_datasets WHERE project_id=? AND name=?",
                 (int(project_id), name))
        version = "v%d" % (int(row["n"] or 0) + 1 if row else 1)
    content_hash = _fingerprint(name, version, url, evidence)
    return ex(
        """INSERT INTO project_datasets(user_id,project_id,name,version,paper,evidence,
                                         url,url_type,license,status,content_hash,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (_uid(uid), int(project_id), name, version,
         str(paper or "")[:300], str(evidence or "")[:1000],
         str(url or "")[:1000], str(url_type or "")[:40],
         str(license_name or "")[:80], str(status or "candidate"),
         content_hash, now()))


def list_project_datasets(project_id, uid=None):
    return [dict(r) for r in q(
        "SELECT * FROM project_datasets WHERE project_id=? ORDER BY id DESC",
        (int(project_id),))]


def update_project_dataset(dataset_id, project_id, fields, uid=None):
    allowed = {"name", "version", "paper", "evidence", "url", "url_type", "license", "status"}
    fields = {k: v for k, v in (fields or {}).items() if k in allowed}
    updates, args = [], []
    for key, value in fields.items():
        updates.append(f"{key}=?")
        args.append(str(value or "")[:1000])
    if not updates:
        return False
    # F1：内容相关字段变了就重算指纹（run 里存的是旧指纹，能据此发现「数据变了」）
    if {"name", "version", "url", "evidence"} & set(fields):
        cur = q1("SELECT * FROM project_datasets WHERE id=? AND project_id=?",
                 (int(dataset_id), int(project_id)))
        if cur:
            merged = dict(cur)
            merged.update(fields)
            updates.append("content_hash=?")
            args.append(_fingerprint(merged.get("name"), merged.get("version"),
                                     merged.get("url"), merged.get("evidence")))
    args += [int(dataset_id), int(project_id), _uid(uid)]
    ex(f"UPDATE project_datasets SET {','.join(updates)} WHERE id=? AND project_id=? AND user_id=?",
       tuple(args))
    return True


def delete_project_dataset(dataset_id, project_id, uid=None):
    ex("DELETE FROM project_datasets WHERE id=? AND project_id=? AND user_id=?",
       (int(dataset_id), int(project_id), _uid(uid)))
    return True


# ---------------- 59 项目 GPU 资源与排程 ----------------
def list_project_hosts(pid):
    """项目成员名下的服务器，供项目内登记 GPU 资源时选择。"""
    ids = [r["user_id"] for r in q("SELECT user_id FROM project_members WHERE project_id=?", (int(pid),))]
    if not ids:
        return []
    marks = ",".join("?" for _ in ids)
    return [dict(r) for r in q(
        f"SELECT id, name, host, port, username, gpu FROM hosts "
        f"WHERE user_id IN ({marks}) ORDER BY id", tuple(ids))]


def add_project_gpu_resource(pid, host_id, gpu_index, name="", memory_mb=0, note="", uid=None):
    """60：唯一键是「主机 + 物理卡」，同一张卡全组只能登记一次。

    返回 0 表示这张卡已被占用，-1 表示没有选择服务器。
    """
    if int(host_id) <= 0:
        return -1
    if q1("SELECT id FROM project_gpu_resources WHERE host_id=? AND gpu_index=?",
          (int(host_id), int(gpu_index))):
        return 0
    t = now()
    return ex("""INSERT INTO project_gpu_resources
        (project_id,host_id,gpu_index,name,memory_mb,status,owner_id,note,created_at,updated_at)
        VALUES(?,?,?,?,?,'active',?,?,?,?)""",
        (int(pid), int(host_id), int(gpu_index), str(name or "")[:120], int(memory_mb or 0),
         _uid(uid), str(note or "")[:500], t, t))


def gpu_resource_owner(host_id, gpu_index):
    """60：这张物理卡登记在哪个项目名下（未登记返回 None）。"""
    return q1("""SELECT r.id, r.project_id, r.name, r.status, p.name AS project_name
                 FROM project_gpu_resources r LEFT JOIN projects p ON p.id=r.project_id
                 WHERE r.host_id=? AND r.gpu_index=?""",
              (int(host_id), int(gpu_index)))


def list_project_gpu_resources(pid, uid=None):
    return [dict(r) for r in q("""SELECT r.*, h.name AS host_name, h.host AS host_addr,
            u.username AS owner_name, p.name AS project_name FROM project_gpu_resources r
            LEFT JOIN hosts h ON h.id=r.host_id
            LEFT JOIN users u ON u.id=r.owner_id
            LEFT JOIN projects p ON p.id=r.project_id
            WHERE r.project_id=? ORDER BY r.id""", (int(pid),))]


def update_project_gpu_resource(rid, pid, fields, uid=None):
    allowed = {"name", "memory_mb", "status", "note", "owner_id"}
    sets, args = [], []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k}=?")
            args.append(v)
    if not sets:
        return False
    sets.append("updated_at=?")
    args.append(now())
    args += [int(rid), int(pid)]
    ex(f"UPDATE project_gpu_resources SET {','.join(sets)} WHERE id=? AND project_id=?", tuple(args))
    return True


def delete_project_gpu_resource(rid, pid, uid=None):
    if q1("SELECT id FROM project_gpu_reservations WHERE resource_id=? AND status IN ('queued','active')",
          (int(rid),)):
        return False
    ex("DELETE FROM project_gpu_resources WHERE id=? AND project_id=?", (int(rid), int(pid)))
    return True


def add_project_gpu_reservation(pid, resource_id, start_at, end_at,
                                experiment_id=0, note="", uid=None, command=""):
    if not q1("SELECT id FROM project_gpu_resources WHERE id=? AND project_id=? AND status='active'",
              (int(resource_id), int(pid))):
        return None
    if float(end_at) <= float(start_at):
        return None
    t = now()
    return ex("""INSERT INTO project_gpu_reservations
        (project_id,resource_id,user_id,experiment_id,start_at,end_at,status,note,command,created_at,updated_at)
        VALUES(?,?,?,?,?,?,'queued',?,?,?,?)""",
        (int(pid), int(resource_id), _uid(uid), int(experiment_id or 0),
         float(start_at), float(end_at), str(note or "")[:500],
         str(command or "")[:500], t, t))


def list_project_gpu_reservations(pid, uid=None, limit=300):
    return [dict(r) for r in q("""SELECT v.*, r.name AS resource_name, r.gpu_index,
            h.name AS host_name, u.username AS user_name, e.title AS experiment_title
            FROM project_gpu_reservations v
            LEFT JOIN project_gpu_resources r ON r.id=v.resource_id
            LEFT JOIN hosts h ON h.id=r.host_id
            LEFT JOIN users u ON u.id=v.user_id
            LEFT JOIN experiments e ON e.id=v.experiment_id
            WHERE v.project_id=? ORDER BY v.start_at DESC LIMIT ?""", (int(pid), int(limit)))]


def find_gpu_conflicts(resource_id, start_at, end_at, exclude_id=0):
    """60：按物理卡检查排程重叠，其他项目在用的同一张卡也算冲突。"""
    res = q1("SELECT host_id, gpu_index FROM project_gpu_resources WHERE id=?", (int(resource_id),))
    if not res:
        return []
    return [dict(r) for r in q("""SELECT v.id, v.user_id, v.project_id, v.experiment_id,
            v.start_at, v.end_at, v.status, p.name AS project_name,
            u.username AS user_name, e.title AS experiment_title
            FROM project_gpu_reservations v
            JOIN project_gpu_resources r ON r.id=v.resource_id
            LEFT JOIN projects p ON p.id=v.project_id
            LEFT JOIN users u ON u.id=v.user_id
            LEFT JOIN experiments e ON e.id=v.experiment_id
            WHERE r.host_id=? AND r.gpu_index=? AND v.id!=?
              AND v.status IN ('queued','active') AND v.start_at < ? AND v.end_at > ?""",
            (res["host_id"], res["gpu_index"], int(exclude_id), float(end_at), float(start_at)))]


def update_project_gpu_reservation(sid, pid, fields, uid=None):
    allowed = {"start_at", "end_at", "experiment_id", "note", "resource_id"}
    sets, args = [], []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k}=?")
            args.append(v)
    if not sets:
        return False
    sets.append("updated_at=?")
    args.append(now())
    args += [int(sid), int(pid)]
    ex(f"UPDATE project_gpu_reservations SET {','.join(sets)} WHERE id=? AND project_id=?", tuple(args))
    return True


def cancel_project_gpu_reservation(sid, pid, uid=None):
    ex("UPDATE project_gpu_reservations SET status='cancelled', updated_at=? "
       "WHERE id=? AND project_id=? AND status='queued'", (now(), int(sid), int(pid)))


def gpu_gate_for_run(run_id, exp_id, uid=None):
    """60：run 启动前的物理卡门禁。

    返回 None 表示这次运行没有登记 GPU 需求；否则返回 dict：
    {"blocked": bool, "reason": str, "host_id", "gpu_index", "reservation_id", "conflict"}
    """
    run = q1("SELECT id, user_id FROM runs WHERE id=?", (int(run_id),))
    exp = q1("SELECT id, project_id FROM experiments WHERE id=?", (int(exp_id),))
    if not run or not exp or not exp.get("project_id"):
        return None
    row = q1("""SELECT v.*, r.host_id, r.gpu_index, r.name AS resource_name,
                       r.status AS resource_status
                FROM project_gpu_reservations v
                JOIN project_gpu_resources r ON r.id=v.resource_id
                WHERE v.project_id=? AND v.experiment_id=? AND v.user_id=?
                  AND v.status IN ('queued','active')
                ORDER BY v.start_at LIMIT 1""",
             (exp["project_id"], int(exp_id), run["user_id"]))
    if not row:
        return None
    base = {"host_id": row["host_id"], "gpu_index": row["gpu_index"],
            "reservation_id": row["id"], "resource_name": row.get("resource_name") or ""}
    if row.get("resource_status") != "active":
        return dict(base, blocked=True, reason="目标 GPU 已标记为检修或离线，先恢复资源状态再启动")
    clash = q1("""SELECT v.id, v.project_id, v.experiment_id, v.user_id, v.end_at, v.status,
                         p.name AS project_name, u.username AS user_name,
                         e.title AS experiment_title
                  FROM project_gpu_reservations v
                  JOIN project_gpu_resources r ON r.id=v.resource_id
                  LEFT JOIN projects p ON p.id=v.project_id
                  LEFT JOIN users u ON u.id=v.user_id
                  LEFT JOIN experiments e ON e.id=v.experiment_id
                  WHERE r.host_id=? AND r.gpu_index=? AND v.id!=? AND v.status='active'
                  ORDER BY v.start_at LIMIT 1""",
               (row["host_id"], row["gpu_index"], row["id"]))
    if clash:
        until = time.strftime("%m-%d %H:%M", time.localtime(clash["end_at"])) if clash.get("end_at") else "未知时间"
        reason = "GPU %d 已被项目「%s」的实验「%s」占用，预计 %s 释放" % (
            row["gpu_index"], clash.get("project_name") or "其他项目",
            clash.get("experiment_title") or "实验", until)
        return dict(base, blocked=True, reason=reason, conflict=dict(clash))
    return dict(base, blocked=False, reason="")


def bind_gpu_reservation_for_run(run_id, exp_id, uid=None):
    """run 启动时把该用户在该实验上最早的一条 queued 排程转为 active。"""
    run = q1("SELECT id, user_id FROM runs WHERE id=?", (int(run_id),))
    exp = q1("SELECT id, project_id FROM experiments WHERE id=?", (int(exp_id),))
    if not run or not exp or not exp.get("project_id"):
        return None
    row = q1("""SELECT v.* FROM project_gpu_reservations v
                JOIN project_gpu_resources r ON r.id=v.resource_id
                WHERE v.project_id=? AND v.experiment_id=? AND v.user_id=?
                  AND v.status='queued' AND r.status='active'
                ORDER BY v.start_at LIMIT 1""",
             (exp["project_id"], int(exp_id), run["user_id"]))
    if not row:
        return None
    ex("UPDATE project_gpu_reservations SET status='active', run_id=?, updated_at=? WHERE id=?",
       (int(run_id), now(), row["id"]))
    return dict(row)


def release_gpu_reservation_for_run(run_id):
    """run 结束/失败时释放排程，返回被释放的资源信息供群提醒。"""
    row = q1("SELECT id, project_id, resource_id FROM project_gpu_reservations "
             "WHERE run_id=? AND status='active'", (int(run_id),))
    if not row:
        return None
    ex("UPDATE project_gpu_reservations SET status='done', actual_end_at=?, updated_at=? WHERE id=?",
       (now(), now(), row["id"]))
    res = q1("SELECT name, gpu_index, host_id, status FROM project_gpu_resources WHERE id=?",
             (row["resource_id"],))
    label = "GPU %d" % res["gpu_index"] if res else "GPU"
    return {"project_id": row["project_id"], "resource_id": row["resource_id"],
            "name": (res["name"] if res and res["name"] else label),
            "host_id": res["host_id"] if res else 0,
            "gpu_index": res["gpu_index"] if res else 0,
            "resource_status": res["status"] if res else "active"}


def gpu_idle_candidates(pid):
    """60：全组视角的空闲——该物理卡没有任何项目的 queued / active 排程。"""
    return [dict(r) for r in q("""SELECT r.id, r.name, r.gpu_index, r.host_id
            FROM project_gpu_resources r
            WHERE r.project_id=? AND r.status='active'
              AND NOT EXISTS (SELECT 1 FROM project_gpu_reservations v
                              JOIN project_gpu_resources r2 ON r2.id=v.resource_id
                              WHERE r2.host_id=r.host_id AND r2.gpu_index=r.gpu_index
                                AND v.status IN ('queued','active'))
            ORDER BY r.id""", (int(pid),))]


def gpu_card_holders(host_id, gpu_index, exclude_project_id=0):
    """60：这张物理卡上其他项目的占用/排队者，用于空闲播报里附上队列。"""
    return [dict(r) for r in q("""SELECT v.id, v.project_id, v.experiment_id, v.user_id,
            v.start_at, v.end_at, v.status, p.name AS project_name,
            u.username AS user_name, e.title AS experiment_title
            FROM project_gpu_reservations v
            JOIN project_gpu_resources r ON r.id=v.resource_id
            LEFT JOIN projects p ON p.id=v.project_id
            LEFT JOIN users u ON u.id=v.user_id
            LEFT JOIN experiments e ON e.id=v.experiment_id
            WHERE r.host_id=? AND r.gpu_index=? AND v.project_id!=?
              AND v.status IN ('queued','active')
            ORDER BY v.start_at""",
            (int(host_id), int(gpu_index), int(exclude_project_id)))]


def get_or_create_kaka_conversation(scope, uid=None, topic="", keywords=""):
    scope = str(scope or "global")[:80]
    uid = _uid(uid)
    row = q1("SELECT id FROM kaka_conversations WHERE user_id=? AND scope=? "
             "AND COALESCE(status,'active')!='trash'", (uid, scope))
    if row:
        return row["id"]
    return ex("INSERT INTO kaka_conversations(user_id,scope,topic,keywords,last_active_at,created_at,updated_at) "
              "VALUES(?,?,?,?,?,?,?)",
              (uid, scope, str(topic or "")[:120], str(keywords or "")[:500], now(), now(), now()))


def list_kaka_messages(conversation_id, uid=None, limit=30):
    rows = q(
        "SELECT * FROM kaka_messages WHERE conversation_id=? AND user_id=? "
        "ORDER BY id DESC LIMIT ?", (int(conversation_id), _uid(uid), int(limit)))
    return [dict(r) for r in rows][::-1]


def add_kaka_message(conversation_id, role, content, meta=None, uid=None,
                     context=None, topic_hint=""):
    mid = ex("INSERT INTO kaka_messages(conversation_id,user_id,role,content,meta,context_json,topic_hint,created_at) "
             "VALUES(?,?,?,?,?,?,?,?)",
             (int(conversation_id), _uid(uid), str(role), str(content or "")[:4000],
              json.dumps(meta or {}, ensure_ascii=False),
              json.dumps(context, ensure_ascii=False) if context is not None else "",
              str(topic_hint or "")[:120], now()))
    ts = now()
    ex("UPDATE kaka_conversations SET updated_at=?, last_active_at=? WHERE id=?",
       (ts, ts, conversation_id))
    return mid


def clear_kaka_messages(conversation_id, uid=None):
    ex("DELETE FROM kaka_messages WHERE conversation_id=? AND user_id=?",
       (int(conversation_id), _uid(uid)))


# ---------- 57 上下文可视化 ----------
def get_kaka_message(message_id, uid=None):
    row = q1("SELECT * FROM kaka_messages WHERE id=? AND user_id=?",
             (int(message_id), _uid(uid)))
    if not row:
        return None
    d = dict(row)
    d["meta"] = _j(d.get("meta"), {})
    d["context"] = _j(d.get("context_json"), {})
    return d


# ---------- 58 SuperAgent：会话管理 ----------
def list_kaka_conversations(uid=None, days=7, limit=50, include_archived=False, status=None):
    """列出会话，按活跃时间倒序。
    status 为 None 时沿用旧语义（最近 N 天、按 include_archived 过滤）；
    指定 status（active / archived / trash）时精确过滤，且不受 days 限制。"""
    uid = _uid(uid)
    sql = "SELECT * FROM kaka_conversations WHERE user_id=?"
    args = [uid]
    if status:
        sql += " AND COALESCE(status,'active')=?"
        args.append(str(status))
    else:
        sql += " AND last_active_at>=?"
        args.append(now() - max(1, int(days)) * 86400)
        if not include_archived:
            sql += " AND COALESCE(status,'active')='active'"
    sql += " ORDER BY last_active_at DESC LIMIT ?"
    args.append(int(limit))
    return [dict(r) for r in q(sql, tuple(args))]


def list_scope_conversations(scope, uid=None):
    """某 scope 下未删除的会话（含归档，排除垃圾箱），用于按 scope 聚合历史。"""
    return [dict(r) for r in q(
        "SELECT id FROM kaka_conversations WHERE user_id=? AND scope=? "
        "AND COALESCE(status,'active')!='trash' ORDER BY id",
        (_uid(uid), str(scope)))]


def get_kaka_conversation(conv_id, uid=None):
    row = q1("SELECT * FROM kaka_conversations WHERE id=? AND user_id=?",
             (int(conv_id), _uid(uid)))
    return dict(row) if row else None


def update_kaka_conversation(conv_id, uid=None, **fields):
    if not fields:
        return
    allowed = ("scope", "topic", "keywords", "last_active_at", "status")
    sets, args = [], []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k}=?")
            args.append(v)
    if not sets:
        return
    args += [int(conv_id), _uid(uid)]
    ex(f"UPDATE kaka_conversations SET {','.join(sets)} WHERE id=? AND user_id=?", tuple(args))


def trash_kaka_conversation(conv_id, uid=None):
    ex("UPDATE kaka_conversations SET status='trash' WHERE id=? AND user_id=?",
       (int(conv_id), _uid(uid)))


def restore_kaka_conversation(conv_id, uid=None):
    ex("UPDATE kaka_conversations SET status='active' WHERE id=? AND user_id=?",
       (int(conv_id), _uid(uid)))


def delete_kaka_conversation(conv_id, uid=None):
    """从垃圾箱彻底删除会话及其全部消息，仅限本人会话。"""
    uid = _uid(uid)
    if not q1("SELECT id FROM kaka_conversations WHERE id=? AND user_id=?",
              (int(conv_id), uid)):
        return False
    ex("DELETE FROM kaka_messages WHERE conversation_id=? AND user_id=?", (int(conv_id), uid))
    ex("DELETE FROM kaka_conversations WHERE id=? AND user_id=?", (int(conv_id), uid))
    return True


def create_kaka_conversation(scope, uid=None, topic="", keywords=""):
    uid = _uid(uid)
    return ex(
        "INSERT INTO kaka_conversations(user_id,scope,topic,keywords,last_active_at,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (uid, str(scope or "global")[:80], str(topic or "")[:120],
         str(keywords or "")[:500], now(), now(), now()))


# ---------- 55 卡卡技能 ----------
def list_kaka_skills(uid=None):
    return [dict(r) for r in q(
        "SELECT * FROM kaka_skills WHERE user_id=? ORDER BY id", (_uid(uid),))]


def get_kaka_skill(skill_key, uid=None):
    row = q1("SELECT * FROM kaka_skills WHERE user_id=? AND skill_key=?",
             (_uid(uid), str(skill_key)))
    if not row:
        return None
    d = dict(row)
    d["config"] = _j(d.get("config_json"), {})
    return d


def upsert_kaka_skill(skill_key, enabled=True, config=None, source="builtin", uid=None,
                      name="", description="", prompt_text="", version="", source_url=""):
    uid = _uid(uid)
    row = q1("SELECT id FROM kaka_skills WHERE user_id=? AND skill_key=?", (uid, str(skill_key)))
    if row:
        ex("UPDATE kaka_skills SET enabled=?, config_json=?, source=?, name=?, description=?, "
           "prompt_text=?, version=?, source_url=? WHERE id=?",
           (1 if enabled else 0, json.dumps(config or {}, ensure_ascii=False),
            str(source), str(name), str(description), str(prompt_text),
            str(version), str(source_url), row["id"]))
        return row["id"]
    return ex("INSERT INTO kaka_skills(user_id,skill_key,enabled,config_json,source,name,"
              "description,prompt_text,version,source_url,installed_at) "
              "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
              (uid, str(skill_key), 1 if enabled else 0,
               json.dumps(config or {}, ensure_ascii=False), str(source), str(name),
               str(description), str(prompt_text), str(version), str(source_url), now()))


def delete_kaka_skill(skill_key, uid=None):
    ex("DELETE FROM kaka_skills WHERE user_id=? AND skill_key=?", (_uid(uid), str(skill_key)))


# ---------- 56 RSI 自进化 ----------
def update_kaka_message_meta(message_id, patch, uid=None):
    """合并更新消息 meta（用于反馈标记等）。"""
    row = q1("SELECT meta FROM kaka_messages WHERE id=? AND user_id=?",
             (int(message_id), _uid(uid)))
    if not row:
        return False
    meta = _j(row["meta"], {})
    meta.update(patch or {})
    ex("UPDATE kaka_messages SET meta=? WHERE id=? AND user_id=?",
       (json.dumps(meta, ensure_ascii=False), int(message_id), _uid(uid)))
    return True


def add_rsi_experience(behavior, context="", feedback="", outcome="", message_id=0, uid=None):
    return ex("INSERT INTO kaka_rsi_experiences(user_id,behavior,context,feedback,outcome,"
              "message_id,created_at) VALUES(?,?,?,?,?,?,?)",
              (_uid(uid), str(behavior), str(context)[:2000], str(feedback),
               str(outcome)[:500], int(message_id or 0), now()))


def list_rsi_experiences(uid=None, limit=200):
    return [dict(r) for r in q(
        "SELECT * FROM kaka_rsi_experiences WHERE user_id=? ORDER BY id DESC LIMIT ?",
        (_uid(uid), int(limit)))]


def get_rsi_experience_by_message(message_id, uid=None):
    """同一回答的反馈只保留最新一条：先找已有记录再决定覆盖还是新增。"""
    return q1("SELECT * FROM kaka_rsi_experiences WHERE user_id=? AND message_id=? "
              "ORDER BY id DESC LIMIT 1", (_uid(uid), int(message_id or 0)))


def update_rsi_experience_feedback(message_id, feedback, outcome=None, uid=None):
    """把反馈写回该回答已有的经验行，避免 none 与 useful 各计一次。"""
    row = get_rsi_experience_by_message(message_id, uid=uid)
    if not row:
        return False
    if outcome is None:
        ex("UPDATE kaka_rsi_experiences SET feedback=? WHERE id=?",
           (str(feedback), int(row["id"])))
    else:
        ex("UPDATE kaka_rsi_experiences SET feedback=?, outcome=? WHERE id=?",
           (str(feedback), str(outcome)[:500], int(row["id"])))
    return True


def add_rsi_proposal(category, title, target_key="", rationale="", old_value="",
                     new_value="", evidence=None, uid=None):
    return ex("INSERT INTO kaka_rsi_proposals(user_id,category,target_key,title,rationale,"
              "old_value,new_value,evidence_json,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
              (_uid(uid), str(category), str(target_key), str(title), str(rationale)[:2000],
               str(old_value)[:2000], str(new_value)[:2000],
               json.dumps(evidence or [], ensure_ascii=False), "pending", now()))


def list_rsi_proposals(uid=None, status=None, limit=100):
    sql = "SELECT * FROM kaka_rsi_proposals WHERE user_id=?"
    args = [_uid(uid)]
    if status:
        sql += " AND status=?"
        args.append(str(status))
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(int(limit))
    out = []
    for r in q(sql, tuple(args)):
        d = dict(r)
        d["evidence"] = _j(d.get("evidence_json"), [])
        out.append(d)
    return out


def get_rsi_proposal(proposal_id, uid=None):
    row = q1("SELECT * FROM kaka_rsi_proposals WHERE id=? AND user_id=?",
             (int(proposal_id or 0), _uid(uid)))
    if not row:
        return None
    d = dict(row)
    d["evidence"] = _j(d.get("evidence_json"), [])
    return d


def has_rsi_proposal(target_key, title, uid=None):
    """同名同类提案只要还在待审 / 已生效 / 已被拒绝，就不再重复生成。

    只有回滚过的提案允许重新提炼，避免每次点「生成提案」都堆出同一批重复项，
    也避免拒绝过的建议反复打扰。
    """
    return bool(q1("SELECT id FROM kaka_rsi_proposals WHERE user_id=? AND target_key=? "
                   "AND title=? AND status IN ('pending','approved','rejected')",
                   (_uid(uid), str(target_key), str(title))))


def decide_rsi_proposal(proposal_id, decision, uid=None, applied_at=None):
    """decision: approved / rejected / rolled_back。

    applied_at 只在真正落地成功时传入；传 None 表示仅状态流转。
    """
    if decision not in ("approved", "rejected", "rolled_back"):
        return False
    cur = q1("SELECT status FROM kaka_rsi_proposals WHERE id=? AND user_id=?",
             (int(proposal_id), _uid(uid)))
    if not cur:
        return False
    ex("UPDATE kaka_rsi_proposals SET status=?, decided_at=?, applied_at=? "
       "WHERE id=? AND user_id=?",
       (decision, now(), applied_at, int(proposal_id), _uid(uid)))
    return True


# ---------- 终端增强：按主机查实验 / 运行（T-05、T-06） ----------

def list_runs_by_host(host_id, uid=None, limit=30):
    """该主机上的运行记录（带实验标题与状态），按新→旧。"""
    u = _uid(uid)
    return [dict(r) for r in q(
        "SELECT r.id, r.experiment_id, r.host_id, r.remote_dir, r.status, r.exit_code,"
        "       r.started_at, r.finished_at, r.pid, e.title AS exp_title,"
        "       COALESCE(e.status,'') AS exp_status"
        "  FROM runs r JOIN experiments e ON e.id=r.experiment_id"
        " WHERE r.host_id=? AND " + _accessible_exp_sql("e") +
        " ORDER BY r.id DESC LIMIT ?", (int(host_id), u, u, int(limit)))]


def list_host_experiments(host_id, uid=None, limit=20):
    """该主机上跑过的实验去重列表 + 运行次数，按最近运行时间排序。"""
    u = _uid(uid)
    return [dict(r) for r in q(
        "SELECT e.id, e.title, COALESCE(e.status,'') AS status, COUNT(r.id) AS runs,"
        "       MAX(COALESCE(r.started_at, 0)) AS last_at"
        "  FROM runs r JOIN experiments e ON e.id=r.experiment_id"
        " WHERE r.host_id=? AND " + _accessible_exp_sql("e") +
        " GROUP BY e.id ORDER BY last_at DESC, e.id DESC LIMIT ?",
        (int(host_id), u, u, int(limit)))]


def get_run(rid, uid=None):
    u = _uid(uid)
    r = q1("SELECT r.* FROM runs r JOIN experiments e ON e.id=r.experiment_id"
           " WHERE r.id=? AND " + _accessible_exp_sql("e"), (int(rid), u, u))
    return dict(r) if r else None


# ---------- 环境快照（T-08） ----------

_ENV_FIELDS = ("label", "python_version", "pip_freeze", "conda_list", "cuda_info", "os_info")


def add_env_snapshot(host_id, uid=None, experiment_id=None, run_id=None, **kw):
    vals = {k: str(kw.get(k) or "") for k in _ENV_FIELDS}
    return ex("INSERT INTO env_snapshots(user_id,host_id,experiment_id,run_id,label,"
              "python_version,pip_freeze,conda_list,cuda_info,os_info,created_at)"
              " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
              (_uid(uid), int(host_id), experiment_id, run_id, vals["label"],
               vals["python_version"], vals["pip_freeze"], vals["conda_list"],
               vals["cuda_info"], vals["os_info"], now()))


def list_env_snapshots(host_id=None, uid=None, limit=30):
    sql = "SELECT id,host_id,experiment_id,run_id,label,python_version,cuda_info,os_info," \
          "       created_at, LENGTH(pip_freeze) AS pip_len, LENGTH(conda_list) AS conda_len" \
          "  FROM env_snapshots WHERE user_id=?"
    args = [_uid(uid)]
    if host_id:
        sql += " AND host_id=?"
        args.append(int(host_id))
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(int(limit))
    return [dict(r) for r in q(sql, tuple(args))]


def get_env_snapshot(sid, uid=None):
    r = q1("SELECT * FROM env_snapshots WHERE id=? AND user_id=?", (int(sid), _uid(uid)))
    return dict(r) if r else None


def delete_env_snapshot(sid, uid=None):
    return ex("DELETE FROM env_snapshots WHERE id=? AND user_id=?", (int(sid), _uid(uid)))


# ---------- 终端会话录制（T-12） ----------

def add_term_recording(host_id, path, title="", nbytes=0, frames=0,
                       started_at=None, ended_at=None, read_only=False, uid=None):
    return ex("INSERT INTO term_recordings(user_id,host_id,title,path,bytes,frames,read_only,"
              "started_at,ended_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
              (_uid(uid), int(host_id), str(title or "")[:200], path, int(nbytes or 0),
               int(frames or 0), 1 if read_only else 0, started_at, ended_at, now()))


def list_term_recordings(host_id=None, uid=None, limit=50):
    sql = "SELECT id,host_id,title,path,bytes,frames,read_only,started_at,ended_at,created_at" \
          "  FROM term_recordings WHERE user_id=?"
    args = [_uid(uid)]
    if host_id:
        sql += " AND host_id=?"
        args.append(int(host_id))
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(int(limit))
    return [dict(r) for r in q(sql, tuple(args))]


def get_term_recording(rid, uid=None):
    r = q1("SELECT * FROM term_recordings WHERE id=? AND user_id=?", (int(rid), _uid(uid)))
    return dict(r) if r else None


def delete_term_recording(rid, uid=None):
    return ex("DELETE FROM term_recordings WHERE id=? AND user_id=?", (int(rid), _uid(uid)))


# ---------- 功能层 F1/F6/F7/F8/F10/F11/F12 ----------

def _fingerprint(*parts):
    """短指纹：数据版本 / 依赖快照的稳定摘要（12 位十六进制）。"""
    h = hashlib.sha256()
    for p in parts:
        h.update(str(p if p is not None else "").encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()[:12]


def dataset_snapshot(project_id, ids=None):
    """F1：取 run 要绑定的数据集清单（只认本项目的数据集）。

    返回 [{id,name,version,hash,url,status}]，直接写进 runs.dataset_json。
    """
    sql = ("SELECT id, name, version, content_hash, url, status "
           "FROM project_datasets WHERE project_id=?")
    args = [int(project_id)]
    wanted = [int(i) for i in (ids or []) if str(i).strip().isdigit()]
    if wanted:
        sql += " AND id IN (%s)" % ",".join("?" * len(wanted))
        args += wanted
    rows = q(sql + " ORDER BY id", tuple(args))
    return [{"id": r["id"], "name": r["name"], "version": r["version"] or "v1",
             "hash": r["content_hash"] or "", "url": r["url"] or "",
             "status": r["status"] or ""} for r in rows]


def dataset_versions(project_id, limit=200):
    """F1：数据集 → 当前版本/指纹，供前端提示「与上次运行数据版本不同」。"""
    return {r["id"]: {"version": r["version"] or "v1", "hash": r["content_hash"] or ""}
            for r in q("SELECT id, version, content_hash FROM project_datasets "
                       "WHERE project_id=? ORDER BY id DESC LIMIT ?",
                       (int(project_id), int(limit)))}


# ---------- F18：数据版本画像与跨版本 diff ----------

def _norm_fields(fields):
    """字段画像归一化：[{"name":..,"missing_rate":0..1}]；也接受 {"col": 0.1} 或 ["col"]。"""
    out = []
    if isinstance(fields, dict):
        items = fields.items()
    elif isinstance(fields, list):
        items = [(x, 0.0) if not isinstance(x, dict) else
                 (x.get("name"), x.get("missing_rate", 0.0)) for x in fields]
    else:
        return out
    for name, miss in items:
        name = str(name or "").strip()[:120]
        if not name:
            continue
        try:
            rate = float(miss or 0)
        except (TypeError, ValueError):
            rate = 0.0
        out.append({"name": name, "missing_rate": round(min(1.0, max(0.0, rate)), 4)})
    return out[:500]


def _norm_classes(classes):
    """类别分布归一化：{"cat": 120} → {"cat": 120}；非法值跳过。"""
    out = {}
    if isinstance(classes, dict):
        for k, v in list(classes.items())[:500]:
            try:
                n = int(v)
            except (TypeError, ValueError):
                continue
            key = str(k or "").strip()[:120]
            if key:
                out[key] = n
    return out


def set_dataset_stats(dataset_id, project_id, rows=0, fields=None, classes=None,
                      source="manual", uid=None):
    """F18：登记某个数据版本的数据画像快照。

    不存原始数据，只存「行数 / 字段缺失率 / 类别分布」这类小统计量，
    跨版本 diff 和「哪些 run 不可比」都基于这份快照。
    """
    try:
        n_rows = max(0, int(rows or 0))
    except (TypeError, ValueError):
        n_rows = 0
    return ex(
        """INSERT INTO dataset_stats(dataset_id,project_id,rows,fields_json,
                                     classes_json,source,created_at)
           VALUES(?,?,?,?,?,?,?)""",
        (int(dataset_id), int(project_id), n_rows,
         json.dumps(_norm_fields(fields), ensure_ascii=False),
         json.dumps(_norm_classes(classes), ensure_ascii=False),
         str(source or "manual")[:40], now()))


def dataset_stats_latest(dataset_id):
    """取某数据集版本最新的一份画像（没有则 None）。"""
    r = q1("SELECT * FROM dataset_stats WHERE dataset_id=? ORDER BY id DESC LIMIT 1",
           (int(dataset_id),))
    if not r:
        return None
    d = dict(r)
    try:
        d["fields"] = json.loads(d.pop("fields_json") or "[]")
    except Exception:
        d["fields"] = []
    try:
        d["classes"] = json.loads(d.pop("classes_json") or "{}")
    except Exception:
        d["classes"] = {}
    d["missing_avg"] = (round(sum(f.get("missing_rate") or 0 for f in d["fields"])
                              / len(d["fields"]), 4) if d["fields"] else 0.0)
    return d


def runs_using_dataset(project_id, dataset_id, limit=500):
    """F18：反查哪些 run 绑定了这个数据集版本（按 dataset_json 里的 id 精确匹配）。"""
    out = []
    rows = q("""SELECT r.id, r.experiment_id, r.status, r.started_at,
                       COALESCE(e.title,'') AS exp_title, r.dataset_json
                FROM runs r LEFT JOIN experiments e ON e.id=r.experiment_id
                WHERE e.project_id=? AND COALESCE(r.dataset_json,'')<>''
                ORDER BY r.id DESC LIMIT ?""",
             (int(project_id), int(limit)))
    for r in rows:
        try:
            ds = json.loads(r["dataset_json"] or "[]")
        except Exception:
            continue
        if not isinstance(ds, list):
            continue
        for d in ds:
            if isinstance(d, dict) and int(d.get("id") or 0) == int(dataset_id):
                out.append({"run_id": r["id"], "experiment_id": r["experiment_id"],
                            "exp_title": r["exp_title"], "status": r["status"],
                            "started_at": r["started_at"],
                            "version": d.get("version") or "v1",
                            "hash": d.get("hash") or ""})
                break
    return out


def dataset_version_diff(a_dataset_id, b_dataset_id, project_id=None):
    """F18：两个数据版本的 diff —— 行数、字段增删/缺失率、类别分布，外加可比性判断。"""
    def _one(did):
        r = q1("SELECT * FROM project_datasets WHERE id=?", (int(did),))
        if not r:
            return None
        d = dict(r)
        d["stats"] = dataset_stats_latest(did)
        return d

    a, b = _one(a_dataset_id), _one(b_dataset_id)
    if not a or not b:
        return {"error": "数据集不存在"}
    if project_id is not None and int(a["project_id"]) != int(project_id):
        return {"error": "数据集不属于该项目"}
    out = {
        "a": {"id": a["id"], "name": a["name"], "version": a["version"] or "v1",
              "hash": a["content_hash"] or "", "rows": (a["stats"] or {}).get("rows", 0),
              "missing_avg": (a["stats"] or {}).get("missing_avg", 0.0),
              "has_stats": bool(a["stats"])},
        "b": {"id": b["id"], "name": b["name"], "version": b["version"] or "v1",
              "hash": b["content_hash"] or "", "rows": (b["stats"] or {}).get("rows", 0),
              "missing_avg": (b["stats"] or {}).get("missing_avg", 0.0),
              "has_stats": bool(b["stats"])},
        "same_name": a["name"] == b["name"],
        "hash_same": bool(a["content_hash"]) and a["content_hash"] == b["content_hash"],
    }
    sa, sb = a["stats"], b["stats"]
    warnings, notes = [], []
    if not sa or not sb:
        notes.append("至少一个版本还没有数据画像，只能比较元信息；"
                     "可在数据集页登记行数/字段/类别分布后再对比。")
    rows_a = (sa or {}).get("rows", 0) or 0
    rows_b = (sb or {}).get("rows", 0) or 0
    out["rows"] = {"a": rows_a, "b": rows_b, "delta": rows_b - rows_a,
                   "pct": (round((rows_b - rows_a) / rows_a, 4) if rows_a else 0.0)}
    if rows_a and rows_b and rows_a != rows_b:
        delta_pct = (rows_b - rows_a) / rows_a
        warnings.append("行数 %s → %s（%+.1f%%）" % (rows_a, rows_b, delta_pct * 100))
    fa = {f["name"]: f.get("missing_rate") or 0 for f in (sa or {}).get("fields") or []}
    fb = {f["name"]: f.get("missing_rate") or 0 for f in (sb or {}).get("fields") or []}
    added = sorted(set(fb) - set(fa))
    removed = sorted(set(fa) - set(fb))
    changed = []
    for name in sorted(set(fa) & set(fb)):
        delta = fb[name] - fa[name]
        if abs(delta) >= 0.02:          # 缺失率变化 ≥2pp 才提示，避免噪声
            changed.append({"name": name, "a": round(fa[name], 4),
                            "b": round(fb[name], 4), "delta": round(delta, 4)})
            warnings.append("字段 %s 缺失率 %.1f%% → %.1f%%"
                            % (name, fa[name] * 100, fb[name] * 100))
    out["fields"] = {"added": added, "removed": removed, "missing_changed": changed}
    if added:
        warnings.append("新增字段：%s" % "、".join(added[:6]))
    if removed:
        warnings.append("删除字段：%s" % "、".join(removed[:6]))

    ca = (sa or {}).get("classes") or {}
    cb = (sb or {}).get("classes") or {}
    cls_added = sorted(set(cb) - set(ca))
    cls_removed = sorted(set(ca) - set(cb))
    ta, tb = sum(ca.values()) or 0, sum(cb.values()) or 0
    tvd = 0.0
    if ta and tb:
        tvd = round(0.5 * sum(abs((ca.get(k, 0) / ta) - (cb.get(k, 0) / tb))
                              for k in set(ca) | set(cb)), 4)
    out["classes"] = {"added": cls_added, "removed": cls_removed,
                      "tvd": tvd, "total_a": ta, "total_b": tb}
    if cls_added:
        warnings.append("新增类别：%s" % "、".join(cls_added[:6]))
    if cls_removed:
        warnings.append("删除类别：%s" % "、".join(cls_removed[:6]))
    if tvd >= 0.10:
        warnings.append("类别分布漂移 %.0f%%（总变差距离）" % (tvd * 100))

    a_runs = runs_using_dataset(a["project_id"], a["id"])
    b_runs = runs_using_dataset(b["project_id"], b["id"])
    out["runs"] = {"a": a_runs[:20], "b": b_runs[:20],
                   "a_count": len(a_runs), "b_count": len(b_runs)}
    out["cross_version"] = bool(sa and sb)
    # 可比 = 两个版本都有画像、且没有触发任何实质差异（行数/字段/类别分布）
    out["comparable"] = bool(sa and sb and not warnings)
    out["warnings"] = warnings
    out["notes"] = notes
    return out


def dataset_version_conflicts(groups):
    """F18：组间数据集版本是否一致。用于统计对比页的「不可直接比较」提示。

    groups: {组名: [run dict...]}；返回 {"conflicts": [...], "comparable": bool}。
    """
    seen = {}   # 数据集名 -> {组名: {版本签名}}
    for label, runs in (groups or {}).items():
        for r in runs or []:
            row = r if isinstance(r, dict) else dict(r)
            try:
                ds = json.loads(row.get("dataset_json") or "[]")
            except Exception:
                continue
            if not isinstance(ds, list):
                continue
            for d in ds:
                if not isinstance(d, dict):
                    continue
                name = d.get("name") or ("#%s" % (d.get("id") or "?"))
                sig = "%s/%s" % (d.get("version") or "v1", d.get("hash") or "-")
                seen.setdefault(name, {}).setdefault(str(label), set()).add(sig)
    conflicts = []
    for name, per in seen.items():
        distinct = {tuple(sorted(v)) for v in per.values()}
        if len(distinct) > 1:
            conflicts.append({"name": name,
                              "groups": {g: sorted(v) for g, v in per.items()}})
    return {"conflicts": conflicts, "comparable": not conflicts}


def project_board(project_id, uid=None):
    """F6：项目看板——最近 run（带 sparkline）+ 待办队列，一次查询聚合。"""
    pid = int(project_id)
    runs = [dict(r) for r in q(
        """SELECT r.id, r.experiment_id, r.status, r.started_at, r.finished_at,
                  r.exit_code, e.title AS exp_title, h.name AS host_name
           FROM runs r JOIN experiments e ON e.id=r.experiment_id
           LEFT JOIN hosts h ON h.id=r.host_id
           WHERE e.project_id=? ORDER BY r.id DESC LIMIT 12""", (pid,))]
    if runs:
        ids = [r["id"] for r in runs]
        ph = ",".join("?" * len(ids))
        series = {}
        for m in q(f"SELECT run_id, name, value FROM metrics WHERE run_id IN ({ph}) "
                   f"ORDER BY id", tuple(ids)):
            series.setdefault(m["run_id"], []).append(float(m["value"] or 0))
        for r in runs:
            pts = series.get(r["id"]) or []
            r["spark"] = [round(v, 4) for v in pts[-12:]]
            r["elapsed"] = int((r["finished_at"] or now()) - r["started_at"]) \
                if r.get("started_at") else 0
    todo = {
        "criteria": [dict(r) for r in q(
            """SELECT id, title, status FROM experiments
               WHERE project_id=? AND COALESCE(archived,0)=0
                 AND status IN ('planned','coded') AND COALESCE(criteria_locked,0)=0
               ORDER BY id DESC LIMIT 10""", (pid,))],
        "summary": [dict(r) for r in q(
            """SELECT r.id AS run_id, r.experiment_id, e.title FROM runs r
               JOIN experiments e ON e.id=r.experiment_id
               WHERE e.project_id=? AND r.status='finished'
                 AND COALESCE(r.summary_json,'')=''
               ORDER BY r.id DESC LIMIT 10""", (pid,))],
        "diagnosis": [dict(r) for r in q(
            """SELECT r.id AS run_id, r.experiment_id, e.title FROM runs r
               JOIN experiments e ON e.id=r.experiment_id
               WHERE e.project_id=? AND r.status='failed'
                 AND COALESCE(r.diagnosis_json,'')=''
               ORDER BY r.id DESC LIMIT 10""", (pid,))],
        "join": [dict(r) for r in q(
            """SELECT j.id, j.user_id, j.role, u.username FROM project_join_requests j
               LEFT JOIN users u ON u.id=j.user_id
               WHERE j.project_id=? AND j.status='pending'
               ORDER BY j.id DESC LIMIT 10""", (pid,))],
    }
    return {"runs": runs, "todo": todo,
            "counts": {k: len(v) for k, v in todo.items()}}


def add_conclusion(project_id, title, body="", conditions="", counterexamples="",
                   tags="", evidence=None, source_experiment_id=0,
                   source_run_id=0, uid=None):
    """F7：从 run 的总结沉淀一张结论卡。"""
    title = str(title or "").strip()
    if not title:
        return None
    t = now()
    cid = ex(
        """INSERT INTO conclusions(user_id,project_id,title,body,conditions,
                                   counterexamples,tags,evidence_json,
                                   source_experiment_id,source_run_id,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (_uid(uid), int(project_id or 0), title[:200], str(body or "")[:4000],
         str(conditions or "")[:1000], str(counterexamples or "")[:1000],
         str(tags or "")[:200],
         json.dumps(evidence or [], ensure_ascii=False),
         int(source_experiment_id or 0), int(source_run_id or 0), t, t))
    _sync_conclusion_refs(cid, evidence)
    return cid


def _sync_conclusion_refs(cid, evidence):
    ex("DELETE FROM conclusion_refs WHERE conclusion_id=?", (int(cid),))
    for e in (evidence or []):
        if not isinstance(e, dict):
            continue
        rid = e.get("run_id")
        if not rid:
            continue
        ex("""INSERT OR IGNORE INTO conclusion_refs(conclusion_id,run_id,experiment_id,created_at)
              VALUES(?,?,?,?)""",
           (int(cid), int(rid), int(e.get("experiment_id") or 0), now()))


def list_conclusions(project_id, search="", limit=100, uid=None):
    """F7：项目内结论检索（标题/正文/条件/标签全文 LIKE）。"""
    sql = "SELECT * FROM conclusions WHERE project_id=?"
    args = [int(project_id or 0)]
    if search:
        like = f"%{search}%"
        sql += (" AND (title LIKE ? OR body LIKE ? OR conditions LIKE ?"
                " OR counterexamples LIKE ? OR tags LIKE ?)")
        args += [like] * 5
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(int(limit or 100))
    out = []
    for r in q(sql, tuple(args)):
        c = dict(r)
        try:
            c["evidence"] = json.loads(c.pop("evidence_json") or "[]")
        except Exception:
            c["evidence"] = []
            c.pop("evidence_json", None)
        out.append(c)
    return out


def visible_project_ids(uid):
    """F16：当前用户可见的项目（自己建的 + 加入的），跨项目检索的可见性边界。"""
    rows = q("""SELECT id FROM projects WHERE owner_id=?
                UNION SELECT project_id FROM project_members WHERE user_id=?""",
             (int(uid), int(uid)))
    return [int(r["id"]) for r in rows]


def search_conclusions(uid, query="", tag="", metric="", limit=50):
    """F16：跨用户可见项目检索结论（标题/正文/条件/反例/标签 LIKE）。

    结果带来源项目名、证据列表，并标出「依据失效」——引用的 run 已经不存在
    的结论要提示，否则用户会拿一条已经没法复核的旧结论去做决策。
    """
    pids = visible_project_ids(uid)
    # 项目结论（可见项目）+ 个人工作区结论（project_id=0 且属于自己）
    if pids:
        where = ["(c.project_id IN (%s) OR (COALESCE(c.project_id,0)=0 AND c.user_id=?))"
                 % ",".join("?" * len(pids))]
        args = list(pids) + [int(uid)]
    else:
        where = ["(COALESCE(c.project_id,0)=0 AND c.user_id=?)"]
        args = [int(uid)]
    query = (query or "").strip()[:100]
    if query:
        like = f"%{query}%"
        where.append("(c.title LIKE ? OR c.body LIKE ? OR c.conditions LIKE ?"
                     " OR c.counterexamples LIKE ? OR c.tags LIKE ?)")
        args += [like] * 5
    if tag:
        where.append("c.tags LIKE ?")
        args.append(f"%{str(tag)[:40]}%")
    if metric:
        where.append("c.evidence_json LIKE ?")
        args.append(f"%{str(metric)[:40]}%")
    args.append(int(limit or 50))
    rows = q(f"""SELECT c.*, COALESCE(p.name,'') AS project_name,
                        COALESCE(e.title,'') AS source_exp_title
                 FROM conclusions c
                 LEFT JOIN projects p ON p.id=c.project_id
                 LEFT JOIN experiments e ON e.id=c.source_experiment_id
                 WHERE {' AND '.join(where)}
                 ORDER BY c.updated_at DESC, c.id DESC LIMIT ?""", tuple(args))
    out = []
    for r in rows:
        c = dict(r)
        try:
            c["evidence"] = json.loads(c.pop("evidence_json") or "[]")
        except Exception:
            c["evidence"] = []
            c.pop("evidence_json", None)
        out.append(c)
    # 依据失效检查：一次把涉及的 run_id 全查出来，避免 N+1
    def _ref_run_id(ev):
        # 老数据里 evidence 可能是裸 run_id，这里两种形态都兼容
        raw = ev.get("run_id") if isinstance(ev, dict) else ev
        try:
            return int(raw or 0)
        except (TypeError, ValueError):
            return 0

    def _refs(c):
        evs = c.get("evidence")
        return [i for i in (_ref_run_id(x) for x in (evs if isinstance(evs, list) else []))
                if i > 0]

    ref_ids = {i for c in out for i in _refs(c)}
    alive = set()
    if ref_ids:
        alive = {int(r["id"]) for r in q(
            f"SELECT id FROM runs WHERE id IN ({','.join('?' * len(ref_ids))})",
            tuple(ref_ids))}
    for c in out:
        c["refs_missing"] = [i for i in _refs(c) if i not in alive]
        c["stale"] = bool(c["refs_missing"])
    return out


def failure_knowledge(project_id=None, uid=None, limit=80):
    """F19：按 signature 聚合历史失败，并做「下次跑好了吗」的简单归因。

    归因口径（刻意保守）：同一实验里，该失败 run 之后的第一个 run 状态是 finished，
    就算这次失败「被解决了」。比按 fix 动作精确匹配简单得多，也不会骗人。
    """
    where = ["COALESCE(r.diagnosis_json,'')<>''"]
    args = []
    if project_id:
        where.append("e.project_id=?")
        args.append(int(project_id))
    if uid and not project_id:
        # 不指定项目时，范围 = 自己建的实验 + 自己能看到的项目里的实验
        # （共享项目里别人跑的失败经验，对自己同样有参考价值）
        pids = visible_project_ids(uid)
        if pids:
            where.append("(e.user_id=? OR e.project_id IN (%s))"
                         % ",".join("?" * len(pids)))
            args.append(int(uid))
            args += pids
        else:
            where.append("e.user_id=?")
            args.append(int(uid))
    rows = q(f"""SELECT r.id, r.experiment_id, r.user_id, r.status, r.started_at,
                        r.finished_at, r.log_tail, r.diagnosis_json,
                        COALESCE(e.project_id,0) AS project_id, COALESCE(e.title,'') AS exp_title,
                        COALESCE(p.name,'') AS project_name
                 FROM runs r
                 LEFT JOIN experiments e ON e.id=r.experiment_id
                 LEFT JOIN projects p ON p.id=e.project_id
                 WHERE {' AND '.join(where)}
                 ORDER BY r.id DESC LIMIT 500""", tuple(args))
    groups = {}
    for row in rows:
        r = dict(row)   # sqlite3.Row 没有 .get，统一转 dict
        try:
            diag = json.loads(r["diagnosis_json"] or "{}")
        except Exception:
            continue
        sig = str(diag.get("signature") or "").strip()
        if not sig:
            continue
        g = groups.setdefault(sig, {
            "signature": sig, "cause": diag.get("cause") or "",
            "severity": diag.get("severity") or "medium",
            "fixes": {}, "runs": [], "fixed": 0, "recurred": 0,
        })
        # 下一次 run 是否成功（同实验内 id 更大的第一个 run）
        nxt = q1("""SELECT status FROM runs WHERE experiment_id=? AND id>?
                    ORDER BY id LIMIT 1""", (int(r["experiment_id"]), int(r["id"])))
        ok = bool(nxt and nxt["status"] == "finished")
        g["fixed" if ok else "recurred"] += 1
        for fix in diag.get("fixes") or []:
            key = str(fix)[:120]
            g["fixes"][key] = g["fixes"].get(key, 0) + 1
        hours = 0.0
        if r.get("finished_at") and r.get("started_at"):
            hours = max(0.0, (float(r["finished_at"]) - float(r["started_at"])) / 3600)
        g["runs"].append({
            "run_id": r["id"], "experiment_id": r["experiment_id"],
            "exp_title": r["exp_title"], "project_id": r["project_id"],
            "project_name": r["project_name"], "status": r["status"],
            "started_at": r["started_at"], "hours": round(hours, 3),
            "fixed_next": ok,
        })
    out = []
    for sig, g in groups.items():
        total = g["fixed"] + g["recurred"]
        fixes = sorted(g["fixes"].items(), key=lambda kv: -kv[1])
        avg_h = round(sum(x["hours"] for x in g["runs"]) / max(1, len(g["runs"])), 2)
        out.append({
            "signature": sig, "cause": g["cause"], "severity": g["severity"],
            "count": total,
            "fixed": g["fixed"],
            "success_rate": round(g["fixed"] / total, 3) if total else 0.0,
            "avg_hours": avg_h,
            "fixes": [{"text": k, "count": v} for k, v in fixes[:6]],
            "last_seen": max((x["started_at"] or 0) for x in g["runs"]),
            "runs": sorted(g["runs"], key=lambda x: -(x["started_at"] or 0))[:8],
        })
    out.sort(key=lambda x: (-x["count"], x["signature"]))
    return out[:int(limit or 80)]


def get_conclusion(cid, project_id=None, uid=None):
    if project_id is None:
        r = q1("SELECT * FROM conclusions WHERE id=?", (int(cid),))
    else:
        r = q1("SELECT * FROM conclusions WHERE id=? AND project_id=?",
               (int(cid), int(project_id)))
    if not r:
        return None
    c = dict(r)
    try:
        c["evidence"] = json.loads(c.pop("evidence_json") or "[]")
    except Exception:
        c["evidence"] = []
        c.pop("evidence_json", None)
    return c


def update_conclusion(cid, project_id, fields, uid=None):
    allowed = {"title", "body", "conditions", "counterexamples", "tags"}
    updates, args = [], []
    for key, value in (fields or {}).items():
        if key in allowed:
            updates.append(f"{key}=?")
            args.append(str(value or "")[:4000])
    if "evidence" in (fields or {}):
        updates.append("evidence_json=?")
        args.append(json.dumps(fields["evidence"] or [], ensure_ascii=False))
    if not updates:
        return False
    updates.append("updated_at=?")
    args += [now(), int(cid), int(project_id)]
    ex(f"UPDATE conclusions SET {','.join(updates)} WHERE id=? AND project_id=?", tuple(args))
    if "evidence" in (fields or {}):
        _sync_conclusion_refs(cid, fields["evidence"])
    return True


def delete_conclusion(cid, project_id, uid=None):
    ex("DELETE FROM conclusions WHERE id=? AND project_id=?", (int(cid), int(project_id)))
    ex("DELETE FROM conclusion_refs WHERE conclusion_id=?", (int(cid),))
    return True


def conclusion_ref_count(run_id):
    """F7：某个 run 被多少条结论引用。"""
    row = q1("SELECT COUNT(*) AS n FROM conclusion_refs WHERE run_id=?", (int(run_id),))
    return int(row["n"]) if row else 0


def conclusions_referencing_run(run_id, limit=20):
    return [dict(r) for r in q(
        """SELECT c.id, c.title, c.project_id FROM conclusion_refs f
           JOIN conclusions c ON c.id=f.conclusion_id
           WHERE f.run_id=? ORDER BY c.id DESC LIMIT ?""",
        (int(run_id), int(limit)))]


def project_lineage(project_id):
    """F8：项目级血缘——节点=实验，边=fork，附「上游已变更」判定。

    判定口径：下游实验 fork 时的上游 run 快照（git_sha + 数据指纹）
    与上游当前最新 run 不同 → 标记 stale，并列出引用了上游 run 的结论卡。
    """
    pid = int(project_id)
    rows = [dict(r) for r in q(
        """SELECT id, title, status, template_id, tags, created_at,
                  forked_from_experiment_id, forked_from_run_id
           FROM experiments WHERE project_id=? ORDER BY id""", (pid,))]

    def _snap(run):
        if not run:
            return {"sha": "", "data": "", "label": "无运行记录"}
        data = ""
        try:
            ds = json.loads(run.get("dataset_json") or "[]")
            data = ",".join(f"{d.get('name')}:{d.get('version')}" for d in ds if isinstance(d, dict))
        except Exception:
            data = ""
        return {"sha": (run.get("git_sha") or "")[:12], "data": data,
                "label": " ".join(x for x in [(run.get("git_sha") or "")[:7], data] if x) or "—"}

    latest = {}
    for e in rows:
        latest[e["id"]] = db_latest_run(e["id"])
    nodes = []
    for e in rows:
        parent = e.get("forked_from_experiment_id")
        fork_run = q1("SELECT * FROM runs WHERE id=?", (int(e["forked_from_run_id"] or 0),)) \
            if e.get("forked_from_run_id") else None
        up_snap = _snap(dict(fork_run) if fork_run else None)
        cur_snap = _snap(latest.get(e["id"]))
        stale = False
        concl = []
        if parent:
            # 上游「现在」与「fork 当时」不一致 → 下游依据已过期
            parent_now = _snap(latest.get(parent))
            stale = bool(parent_now["sha"] and up_snap["sha"]
                         and parent_now["sha"] != up_snap["sha"]) or \
                    bool(parent_now["data"] and up_snap["data"] != parent_now["data"])
            if fork_run:
                concl = conclusions_referencing_run(fork_run["id"], limit=10)
        nodes.append({
            "id": e["id"], "title": e["title"], "status": e["status"],
            "parent_id": parent or 0, "parent_run_id": e.get("forked_from_run_id") or 0,
            "template_id": e.get("template_id") or "", "tags": e.get("tags") or "",
            "created_at": e.get("created_at"), "here": cur_snap, "upstream": up_snap,
            "stale": stale, "stale_conclusions": concl,
        })
    edges = [{"from": n["parent_id"], "to": n["id"]} for n in nodes if n["parent_id"]]
    return {"nodes": nodes, "edges": edges,
            "stale": [n for n in nodes if n["stale"]]}


def db_latest_run(experiment_id):
    """同 latest_run，但只按实验 id 取（血缘内部用，调用方已校验项目归属）。"""
    return q1("SELECT * FROM runs WHERE experiment_id=? ORDER BY id DESC LIMIT 1",
              (int(experiment_id),))


def list_guard_config(eid):
    row = q1("SELECT guard_json, auto_heal FROM experiments WHERE id=?", (int(eid),))
    if not row:
        return {"rules": [], "auto_heal": False}
    try:
        cfg = json.loads(row["guard_json"] or "{}")
    except Exception:
        cfg = {}
    cfg.setdefault("rules", [])
    cfg["auto_heal"] = bool(row["auto_heal"])
    return cfg


def set_guard_config(eid, rules, auto_heal=None):
    payload = json.dumps({"rules": rules or []}, ensure_ascii=False)
    if auto_heal is None:
        ex("UPDATE experiments SET guard_json=?, updated_at=? WHERE id=?",
           (payload, now(), int(eid)))
    else:
        ex("UPDATE experiments SET guard_json=?, auto_heal=?, updated_at=? WHERE id=?",
           (payload, 1 if auto_heal else 0, now(), int(eid)))
    return True


# ---- F10：个人通知订阅（存在 users.profile_json 的 notify 键下）----

def get_notify_subscription(uid=None):
    prof = get_profile(_uid(uid)) or {}
    sub = prof.get("notify") if isinstance(prof.get("notify"), dict) else {}
    return {"on_finish": bool(sub.get("on_finish", True)),
            "on_fail": bool(sub.get("on_fail", True)),
            "on_guard": bool(sub.get("on_guard", True)),
            "webhook": str(sub.get("webhook") or "")[:500],
            "email": bool(sub.get("email", True))}


def save_notify_subscription(sub, uid=None):
    uid = _uid(uid)
    prof = get_profile(uid) or {}
    prof["notify"] = {
        "on_finish": bool(sub.get("on_finish", True)),
        "on_fail": bool(sub.get("on_fail", True)),
        "on_guard": bool(sub.get("on_guard", True)),
        "webhook": str(sub.get("webhook") or "")[:500],
        "email": bool(sub.get("email", True)),
    }
    save_profile(uid, prof)
    return prof["notify"]


def mark_run_notified(run_id):
    """F10：把 run 标记为「已通知」，返回 1 表示本次真的抢到了发送权（去重）。"""
    return ex_n("UPDATE runs SET notified_at=? WHERE id=? AND COALESCE(notified_at,0)=0",
                (now(), int(run_id)))


# ---- F11：项目自定义模板 ----

def add_project_template(project_id, name, innovation="", plan=None, code=None,
                         criteria=None, host_id=0, command="", monthly_budget=0,
                         uid=None):
    name = str(name or "").strip()
    if not name:
        return None
    t = now()
    return ex(
        """INSERT INTO project_templates(user_id,project_id,name,innovation,plan_json,
                                         code_json,criteria_json,host_id,command,
                                         monthly_budget,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (_uid(uid), int(project_id), name[:120], str(innovation or "")[:4000],
         json.dumps(plan or {}, ensure_ascii=False),
         json.dumps(code or {}, ensure_ascii=False),
         json.dumps(criteria or {}, ensure_ascii=False),
         int(host_id or 0), str(command or "")[:2000], float(monthly_budget or 0), t, t))


def list_project_templates(project_id, uid=None):
    return [dict(r) for r in q(
        "SELECT * FROM project_templates WHERE project_id=? ORDER BY id DESC",
        (int(project_id),))]


def get_project_template(tid, project_id=None):
    if project_id is None:
        r = q1("SELECT * FROM project_templates WHERE id=?", (int(tid),))
    else:
        r = q1("SELECT * FROM project_templates WHERE id=? AND project_id=?",
               (int(tid), int(project_id)))
    return dict(r) if r else None


def delete_project_template(tid, project_id, uid=None):
    ex("DELETE FROM project_templates WHERE id=? AND project_id=?",
       (int(tid), int(project_id)))
    return True


# ---- F12：GPU 预约 vs 实跑对账 ----

def gpu_reconcile(project_id, days=14):
    """F12：按预约窗口算实际使用率、爽约、超时占用。

    使用率 = 窗口内有 run 实际在跑的时长 / 窗口时长（按同成员、时间重叠判定）。
    """
    pid = int(project_id)
    since = now() - float(days) * 86400
    rows = q("""SELECT v.*, r.name AS resource_name, r.gpu_index, r.memory_mb,
                       h.name AS host_name, u.username
                FROM project_gpu_reservations v
                LEFT JOIN project_gpu_resources r ON r.id=v.resource_id
                LEFT JOIN hosts h ON h.id=r.host_id
                LEFT JOIN users u ON u.id=v.user_id
                WHERE v.project_id=? AND v.end_at>=? ORDER BY v.start_at""",
             (pid, since))
    t = now()
    out = []
    for v in rows:
        v = dict(v)
        start, end = float(v["start_at"] or 0), float(v["end_at"] or 0)
        window = max(1.0, end - start)
        overlaps = []
        for r in q("""SELECT id, started_at, finished_at, status FROM runs
                      WHERE user_id=? AND COALESCE(started_at,0) < ?
                        AND COALESCE(finished_at, ?) > ?
                        AND experiment_id IN (SELECT id FROM experiments WHERE project_id=?)
                      ORDER BY id""", (v["user_id"], end, t, start, pid)):
            r = dict(r)
            fin = float(r["finished_at"] or t)
            s = max(start, float(r["started_at"] or start))
            e = min(end, fin)
            if e > s:
                overlaps.append({"run_id": r["id"], "from": s, "to": e, "sec": e - s})
        used = sum(o["sec"] for o in overlaps)
        overrun = any(float(x["finished_at"] or t) > end for x in q(
            """SELECT finished_at FROM runs WHERE user_id=? AND experiment_id IN
               (SELECT id FROM experiments WHERE project_id=?)
               AND COALESCE(started_at,0) < ? AND COALESCE(finished_at, ?) > ?""",
            (v["user_id"], pid, end, t, end)))
        noshow = (end < t) and not overlaps and (v.get("status") != "cancelled")
        out.append({**v,
                    "window_sec": int(window),
                    "used_sec": int(used),
                    "utilization": round(used / window, 3),
                    "noshow": bool(noshow),
                    "overrun": bool(overrun),
                    "runs": overlaps})
    return {
        "days": days,
        "windows": out,
        "avg_utilization": round(sum(w["utilization"] for w in out) / len(out), 3) if out else 0,
        "noshow": [{"user_id": w["user_id"], "username": w.get("username") or "",
                    "reservation_id": w["id"], "start_at": w["start_at"]}
                   for w in out if w["noshow"]],
    }


def gpu_noshow_count(project_id, user_id, days=30):
    """F12：某成员近 N 天爽约次数（用于缩短下次可预约窗口）。"""
    data = gpu_reconcile(project_id, days=days)
    return sum(1 for x in data["noshow"] if int(x["user_id"] or 0) == int(user_id))


# ---- F13：预约到点闭环（提醒 → 自动启动 → 判爽约） ----

def gpu_patrol_candidates(ts=None, remind_sec=600, grace_sec=900):
    """挑出 patrol 线程要处理的预约，每项带 phase：

    - remind：距开始 ≤10 分钟且还没提醒过；
    - start：已到点、项目开了自动启动、预约带了命令且还没起跑；
    - noshow：已过 15 分钟宽限仍没有关联 run（自动启动不算，避免刚启动就被判爽约）。
    """
    t = float(ts or now())
    rows = q("""SELECT v.*, r.host_id, r.gpu_index, r.name AS resource_name,
                       p.name AS project_name, COALESCE(p.reservation_auto_start,0) AS auto_start,
                       u.username, u.email
                FROM project_gpu_reservations v
                LEFT JOIN project_gpu_resources r ON r.id=v.resource_id
                LEFT JOIN projects p ON p.id=v.project_id
                LEFT JOIN users u ON u.id=v.user_id
                WHERE v.status IN ('queued','active') AND v.end_at >= ?""", (t - 3600,))
    out = []
    for v in rows:
        v = dict(v)
        start = float(v.get("start_at") or 0)
        has_run = int(v.get("run_id") or 0) > 0
        # 已经起跑（或手动标记 active）就不再干预
        if has_run or v.get("status") == "active":
            continue
        if t >= start + grace_sec:
            v["phase"] = "noshow"
        elif t >= start and v.get("auto_start") and int(v.get("experiment_id") or 0) \
                and str(v.get("command") or "").strip():
            v["phase"] = "start"
        elif 0 < start - t <= remind_sec and not float(v.get("remind_at") or 0):
            v["phase"] = "remind"
        else:
            continue
        out.append(v)
    return out


def set_reservation_patrol_state(sid, status=None, run_id=None, remind_now=False):
    """patrol 专用：不按 uid 过滤（线程里没有请求上下文），字段白名单写死。"""
    fields, args = [], []
    if status:
        fields.append("status=?")
        args.append(str(status))
    if run_id is not None:
        fields.append("run_id=?")
        args.append(int(run_id))
    if remind_now:
        fields.append("remind_at=?")
        args.append(now())
    if not fields:
        return 0
    fields.append("updated_at=?")
    args.append(now())
    args.append(int(sid))
    return ex(f"UPDATE project_gpu_reservations SET {', '.join(fields)} WHERE id=?", tuple(args))


def set_project_auto_start(pid, on, uid=None):
    """F13：项目级「预约到点自动启动」开关。"""
    return ex("UPDATE projects SET reservation_auto_start=?, updated_at=? WHERE id=?",
              (1 if on else 0, now(), int(pid)))


def project_auto_start(pid):
    row = q1("SELECT COALESCE(reservation_auto_start,0) AS v FROM projects WHERE id=?", (int(pid),))
    return bool((row or {}).get("v"))


# ---- F22：运行队列（全局并发上限，超出的排队） ----

def active_run_count(heartbeat_sec=180):
    """F22：占着并发槽的 run 数。

    只认「真在跑」的：心跳新鲜，或刚启动 10 分钟内（还没写第一次心跳）。
    心跳超时的僵尸 run 不计 —— 否则一个挂掉的 run 会永久占住槽位，
    队列从此不动（演示数据里有这种长期 running 的记录）。
    """
    t = now()
    row = q1("""SELECT COUNT(*) AS n FROM runs
                WHERE status IN ('pending','running')
                  AND (COALESCE(heartbeat_at,0) >= ? OR COALESCE(started_at,0) >= ?)""",
             (t - heartbeat_sec, t - 600))
    return int((row or {}).get("n") or 0)


def enqueue_run(experiment_id, host_id, dataset_ids=None, uid=None):
    return ex("""INSERT INTO run_queue(experiment_id,host_id,user_id,dataset_ids,state,created_at)
                 VALUES(?,?,?,?,'queued',?)""",
              (int(experiment_id), int(host_id), _uid(uid),
               json.dumps(list(dataset_ids or []), ensure_ascii=False), now()))


def queue_position(qid):
    row = q1("SELECT COUNT(*) AS n FROM run_queue WHERE state='queued' AND id<?", (int(qid),))
    return int((row or {}).get("n") or 0) + 1


def queue_head():
    return q1("""SELECT q.*, e.title AS exp_title, COALESCE(e.project_id,0) AS project_id, u.username
                 FROM run_queue q
                 LEFT JOIN experiments e ON e.id=q.experiment_id
                 LEFT JOIN users u ON u.id=q.user_id
                 WHERE q.state='queued' ORDER BY q.id LIMIT 1""")


def list_run_queue(project_id=None, uid=None, limit=50):
    where, args = ["q.state IN ('queued','running')"], []
    if project_id:
        where.append("e.project_id=?"); args.append(int(project_id))
    if uid:
        where.append("q.user_id=?"); args.append(int(uid))
    args.append(int(limit))
    return [dict(r) for r in q(f"""SELECT q.*, e.title AS exp_title, COALESCE(e.project_id,0) AS project_id,
                     u.username, h.name AS host_name
                 FROM run_queue q
                 LEFT JOIN experiments e ON e.id=q.experiment_id
                 LEFT JOIN users u ON u.id=q.user_id
                 LEFT JOIN hosts h ON h.id=q.host_id
                 WHERE {' AND '.join(where)} ORDER BY q.id LIMIT ?""", tuple(args))]


def set_queue_state(qid, state, run_id=None, error=""):
    fields = ["state=?", "error=?"]
    args = [str(state), str(error or "")[:500]]
    if run_id is not None:
        fields.append("run_id=?")
        args.append(int(run_id))
    if state in ("running", "done", "failed", "cancelled"):
        fields.append("finished_at=?")
        args.append(now())
    args.append(int(qid))
    return ex(f"UPDATE run_queue SET {', '.join(fields)} WHERE id=?", tuple(args))


def cancel_queued_run(qid, uid=None):
    row = q1("SELECT user_id, state FROM run_queue WHERE id=?", (int(qid),))
    if not row or row["state"] != "queued":
        return False
    if uid and int(row["user_id"]) != int(uid):
        return False
    return bool(ex("UPDATE run_queue SET state='cancelled', finished_at=? WHERE id=? AND state='queued'",
                   (now(), int(qid))))


# ---- F14：GPU 成本核算 ----

_DONE_RUN_STATUS = ("finished", "failed", "lost", "canceled", "cancelled")


def _run_cards(run_id):
    """一次 run 占了几张卡：以预约登记为准，没预约按 1 张算。"""
    row = q1("""SELECT COUNT(DISTINCT resource_id) AS n FROM project_gpu_reservations
                WHERE run_id=? AND resource_id>0""", (int(run_id),))
    return max(1, int(dict(row).get("n") or 0) if row else 1)


def gpu_cost_rows(project_id=None, experiment_id=None, days=None):
    """F14：逐 run 算 GPU 花费。

    cost = 时长(h) × 卡数 × 主机单卡单价；单价为 0 的主机不计费（billable=False）。
    未结束的 run 用「现在」当结束时间并标记 running，方便看「正在烧多少钱」。
    """
    where = ["COALESCE(r.started_at,0)>0"]
    args = []
    if project_id:
        where.append("e.project_id=?"); args.append(int(project_id))
    if experiment_id:
        where.append("r.experiment_id=?"); args.append(int(experiment_id))
    if days:
        where.append("COALESCE(r.started_at,0) >= ?")
        args.append(now() - float(days) * 86400)
    rows = q(f"""SELECT r.id, r.experiment_id, r.user_id, r.status, r.started_at,
                        r.finished_at, r.host_id, h.name AS host_name,
                        COALESCE(h.gpu_price_per_hour,0) AS price,
                        e.title AS exp_title, e.project_id, u.username
                 FROM runs r
                 LEFT JOIN hosts h ON h.id=r.host_id
                 LEFT JOIN experiments e ON e.id=r.experiment_id
                 LEFT JOIN users u ON u.id=r.user_id
                 WHERE {' AND '.join(where)} ORDER BY r.id""", tuple(args))
    t = now()
    out = []
    for r in rows:
        r = dict(r)
        running = r["status"] not in _DONE_RUN_STATUS
        end = float(r["finished_at"] or (t if running else r["started_at"]))
        hours = max(0.0, (end - float(r["started_at"])) / 3600.0)
        cards = _run_cards(r["id"])
        price = float(r["price"] or 0)
        out.append({
            "run_id": r["id"], "experiment_id": r["experiment_id"],
            "exp_title": r["exp_title"] or "", "project_id": r["project_id"],
            "user_id": r["user_id"], "username": r["username"] or "",
            "host_id": r["host_id"], "host_name": r["host_name"] or "",
            "status": r["status"], "running": running,
            "started_at": r["started_at"], "hours": round(hours, 3),
            "cards": cards, "price": price,
            "gpu_hours": round(hours * cards, 3),
            "cost": round(hours * cards * price, 4) if price > 0 else 0.0,
            "billable": price > 0,
        })
    return out


def run_gpu_cost(run_id):
    """F14：单个 run 的预估花费（复现包 / 报告里写「这次大概花了多少钱」）。"""
    row = q1("SELECT experiment_id FROM runs WHERE id=?", (int(run_id),))
    if row:
        for x in gpu_cost_rows(experiment_id=int(row["experiment_id"])):
            if int(x["run_id"]) == int(run_id):
                return {k: x[k] for k in ("run_id", "hours", "gpu_hours", "cards",
                                          "price", "cost", "billable", "running")}
    return {"run_id": int(run_id), "hours": 0.0, "gpu_hours": 0.0,
            "cards": 0, "price": 0.0, "cost": 0.0, "billable": False,
            "running": False}


def experiment_gpu_cost(eid):
    """F14：单个实验的 GPU 花费（逐 run + 合计）。"""
    rows = gpu_cost_rows(experiment_id=eid)
    return {
        "experiment_id": int(eid),
        "runs": rows,
        "total": round(sum(x["cost"] for x in rows), 4),
        "gpu_hours": round(sum(x["gpu_hours"] for x in rows), 3),
        "unpriced_runs": sum(1 for x in rows if not x["billable"]),
    }


def project_gpu_cost(project_id, days=None):
    """F14：项目维度成本 —— 按实验 / 成员 / 月份聚合。"""
    rows = gpu_cost_rows(project_id=project_id, days=days)
    by_exp, by_member, by_month = {}, {}, {}
    for x in rows:
        e = by_exp.setdefault(x["experiment_id"], {
            "experiment_id": x["experiment_id"],
            "title": x["exp_title"] or f"#{x['experiment_id']}",
            "runs": 0, "hours": 0.0, "cost": 0.0})
        e["runs"] += 1
        e["hours"] = round(e["hours"] + x["hours"], 3)
        e["cost"] = round(e["cost"] + x["cost"], 4)
        m = by_member.setdefault(x["user_id"], {
            "user_id": x["user_id"], "username": x["username"] or f"#{x['user_id']}",
            "runs": 0, "cost": 0.0})
        m["runs"] += 1
        m["cost"] = round(m["cost"] + x["cost"], 4)
        key = time.strftime("%Y-%m", time.localtime(float(x["started_at"] or 0)))
        by_month[key] = round(by_month.get(key, 0.0) + x["cost"], 4)
    months = sorted(by_month.items())
    return {
        "project_id": int(project_id),
        "days": days,
        "runs": len(rows),
        "total": round(sum(x["cost"] for x in rows), 4),
        "gpu_hours": round(sum(x["gpu_hours"] for x in rows), 3),
        "unpriced_runs": sum(1 for x in rows if not x["billable"]),
        "running_hours": round(sum(x["hours"] for x in rows if x["running"]), 3),
        "by_experiment": sorted(by_exp.values(), key=lambda v: -v["cost"]),
        "by_member": sorted(by_member.values(), key=lambda v: -v["cost"]),
        "by_month": [{"month": k, "cost": v} for k, v in months],
        "this_month": by_month.get(time.strftime("%Y-%m"), 0.0),
    }


# ---------- 数据保留（T24） ----------
_RETENTION_DONE_STATUS = ("finished", "failed", "lost", "canceled", "cancelled")


def archive_metrics_before(keep_days=180, archive_dir=None, uid=None):
    """把超过保留期的指标点归档为 csv.gz 后从库里删除。

    只处理**已结束**的 run（running / setup / uploading 一条都不动），
    归档文件放 data/archive/，需要时可解压回灌。
    返回 {"rows": 行数, "runs": run 数, "files": [路径]}。
    """
    import csv
    import gzip

    cutoff = now() - float(keep_days) * 86400
    status_sql = ",".join("?" * len(_RETENTION_DONE_STATUS))
    params = [cutoff] + list(_RETENTION_DONE_STATUS)
    where_uid = ""
    if uid is not None:
        where_uid = " AND r.user_id=?"
        params.append(_uid(uid))
    rows = q("""SELECT m.id, m.run_id, m.name, m.value, m.step, m.ts
                  FROM metrics m JOIN runs r ON r.id = m.run_id
                 WHERE m.ts < ? AND r.status IN (%s)%s""" % (status_sql, where_uid),
             tuple(params))
    if not rows:
        return {"rows": 0, "runs": 0, "files": []}

    if archive_dir is None:
        archive_dir = os.path.join(config.DATA_DIR, "archive")
    os.makedirs(archive_dir, exist_ok=True)

    by_run = {}
    for r in rows:
        by_run.setdefault(int(r["run_id"]), []).append(r)
    files = []
    stamp = time.strftime("%Y%m%d")
    for rid, items in by_run.items():
        path = os.path.join(archive_dir, "metrics-run%d-%s.csv.gz" % (rid, stamp))
        n = 1
        base = path
        while os.path.exists(path):          # 同一天重复执行不覆盖旧归档
            n += 1
            path = base[:-7] + ("-%d.csv.gz" % n)
        with gzip.open(path, "wt", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["run_id", "name", "value", "step", "ts"])
            for it in items:
                w.writerow([it["run_id"], it["name"], it["value"], it["step"], it["ts"]])
        files.append(path)

    ids = [int(r["id"]) for r in rows]
    for i in range(0, len(ids), 500):        # 分块，避开 SQLite 变量上限
        chunk = ids[i:i + 500]
        ex("DELETE FROM metrics WHERE id IN (%s)" % ",".join("?" * len(chunk)), tuple(chunk))
    return {"rows": len(ids), "runs": len(by_run), "files": files}


def prune_usage_log(keep_days=365):
    """T24：清掉超期的模型用量明细（成本统计看月度，一年足够）。"""
    cutoff = time.time() - max(1, int(keep_days)) * 86400
    return ex("DELETE FROM usage_log WHERE ts < ?", (cutoff,))


def prune_events(keep_days=365):
    """T24：清掉超期的普通事件流（summary/gpu 等）——指标与 run 详情仍保留。"""
    cutoff = time.time() - max(1, int(keep_days)) * 86400
    return ex("DELETE FROM events WHERE ts < ?", (cutoff,))


def prune_audit_log(keep_days=365):
    """审计日志只留最近 keep_days 天，返回删除条数。"""
    cutoff = now() - float(keep_days) * 86400
    row = q1("SELECT COUNT(*) AS c FROM audit_log WHERE ts < ?", (cutoff,))
    n = int(row["c"] or 0) if row else 0
    if n:
        ex("DELETE FROM audit_log WHERE ts < ?", (cutoff,))
    return n



# ---------------- F23 终端智能体：任务与步骤 ----------------
# 只有这些字段允许被 update_* 改写，避免调用方顺手改 user_id / host_id。
_AGENT_TASK_FIELDS = {"status", "cwd", "summary", "steps_total", "finished_at"}
_AGENT_STEP_FIELDS = {"idx", "kind", "command", "intent", "risk", "reasons", "status",
                      "output", "exit_code", "decision", "decision_note",
                      "started_at", "ended_at"}


def create_agent_task(uid, host_id, goal, cwd=""):
    ts = now()
    tid = ex("INSERT INTO agent_tasks(user_id,host_id,goal,status,cwd,created_at,updated_at) "
             "VALUES(?,?,?,?,?,?,?)",
             (_uid(uid), host_id, (goal or "")[:2000], "planning", cwd or "", ts, ts))
    return get_agent_task(tid, uid)


def get_agent_task(tid, uid=None):
    return q1("SELECT * FROM agent_tasks WHERE id=? AND user_id=?", (tid, _uid(uid)))


def list_agent_tasks(host_id, uid=None, limit=20):
    """steps_done 只算「已定局」的步骤，供列表显示 x/y 进度。"""
    return [dict(r) for r in q(
        "SELECT t.*, (SELECT COUNT(*) FROM agent_steps s WHERE s.task_id=t.id "
        "AND s.status IN ('done','failed','skipped','rejected')) AS steps_done "
        "FROM agent_tasks t WHERE t.host_id=? AND t.user_id=? "
        "ORDER BY t.id DESC LIMIT ?",
        (host_id, _uid(uid), limit))]


def update_agent_task(tid, **fields):
    cols, vals = [], []
    for k, v in fields.items():
        if k in _AGENT_TASK_FIELDS:
            cols.append("%s=?" % k)
            vals.append(v)
    if not cols:
        return 0
    cols.append("updated_at=?")
    vals.extend([now(), tid])
    return ex_n("UPDATE agent_tasks SET %s WHERE id=?" % ",".join(cols), tuple(vals))


def add_agent_step(task_id, idx, command, intent="", risk="none", reasons="",
                   kind="shell", status="pending"):
    return ex("INSERT INTO agent_steps(task_id,idx,kind,command,intent,risk,reasons,status) "
              "VALUES(?,?,?,?,?,?,?,?)",
              (task_id, idx, kind, command or "", intent or "", risk or "none",
               reasons or "", status))


def list_agent_steps(task_id):
    return [dict(r) for r in q(
        "SELECT * FROM agent_steps WHERE task_id=? ORDER BY idx, id", (task_id,))]


def get_agent_step(sid):
    return q1("SELECT * FROM agent_steps WHERE id=?", (sid,))


def update_agent_step(sid, **fields):
    cols, vals = [], []
    for k, v in fields.items():
        if k in _AGENT_STEP_FIELDS:
            cols.append("%s=?" % k)
            vals.append(v)
    if not cols:
        return 0
    vals.append(sid)
    return ex_n("UPDATE agent_steps SET %s WHERE id=?" % ",".join(cols), tuple(vals))


def claim_agent_step(sid, expect="awaiting", target="running"):
    """把步骤从 expect 原子切到 target。

    返回 True 表示这次调用抢到了执行权——防用户双击「执行」跑两遍，
    也防两个标签页同时点。
    """
    return ex_n("UPDATE agent_steps SET status=?, started_at=? WHERE id=? AND status=?",
                (target, now(), sid, expect)) == 1


# ---------- F24 实验日历：计划与完成记录 ----------
# 计划只属于「人」，与 project_gpu_reservations（机器资源排程）无关；
# 所有读写都带 user_id，改/删是 id + user_id 双条件，越权直接表现为 0 行受影响。
PLAN_STATUSES = ("planned", "doing", "done", "skipped")
_PLAN_FIELDS = ("plan_date", "title", "project_id", "experiment_id",
                "est_hours", "status", "note")


def _norm_plan_date(value):
    """只接受 YYYY-MM-DD，非法返回空串（由调用方决定是拒绝还是忽略）。"""
    s = str(value or "").strip()
    if len(s) != 10 or s[4] != "-" or s[7] != "-":
        return ""
    try:
        time.strptime(s, "%Y-%m-%d")
    except ValueError:
        return ""
    return s


def _plan_refs_ok(project_id, experiment_id, uid):
    """关联的项目/实验必须当前用户可见，否则降级为 0（不因一个下拉越权而 500）。"""
    pid, eid = int(project_id or 0), int(experiment_id or 0)
    if pid and not q1(
            "SELECT 1 AS ok FROM projects p WHERE p.id=? AND (p.owner_id=? OR "
            "EXISTS(SELECT 1 FROM project_members m WHERE m.project_id=p.id AND m.user_id=?))",
            (pid, uid, uid)):
        pid = 0
    if eid and not get_experiment(eid, uid=uid):
        eid = 0
    return pid, eid


def create_exp_plan(plan_date, title, project_id=0, experiment_id=0,
                    est_hours=0, note="", status="planned", uid=None):
    """新建一条计划；日期或标题非法返回 None。"""
    u = _uid(uid)
    day = _norm_plan_date(plan_date)
    name = str(title or "").strip()[:120]
    if not day or not name:
        return None
    st = status if status in PLAN_STATUSES else "planned"
    pid, eid = _plan_refs_ok(project_id, experiment_id, u)
    try:
        hours = max(0.0, min(24.0, float(est_hours or 0)))
    except (TypeError, ValueError):
        hours = 0.0
    t = now()
    return ex("""INSERT INTO exp_plans
        (user_id,plan_date,title,project_id,experiment_id,est_hours,status,note,created_at,updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (u, day, name, pid, eid, hours, st, str(note or "")[:1000], t, t))


def get_exp_plan(plan_id, uid=None):
    return q1("SELECT * FROM exp_plans WHERE id=? AND user_id=?",
              (int(plan_id), _uid(uid)))


def list_exp_plans(start, end, uid=None, project_id=None, experiment_id=None):
    """按 [start, end] 闭区间取当前用户的计划，附带项目名与实验标题。"""
    u = _uid(uid)
    where = ["p.user_id=?", "p.plan_date>=?", "p.plan_date<=?"]
    args = [u, str(start), str(end)]
    if project_id:
        where.append("p.project_id=?")
        args.append(int(project_id))
    if experiment_id:
        where.append("p.experiment_id=?")
        args.append(int(experiment_id))
    return [dict(r) for r in q(
        """SELECT p.*, pr.name AS project_name, e.title AS experiment_title
           FROM exp_plans p
           LEFT JOIN projects pr ON pr.id=p.project_id
           LEFT JOIN experiments e ON e.id=p.experiment_id
           WHERE """ + " AND ".join(where) + " ORDER BY p.plan_date, p.id",
        tuple(args))]


def update_exp_plan(plan_id, fields, uid=None):
    """局部更新：只认白名单字段；非法值忽略而不是整条失败。返回是否命中。"""
    u = _uid(uid)
    cur = get_exp_plan(plan_id, uid=u)
    if not cur:
        return False
    fields = fields or {}
    data = {}
    if "plan_date" in fields:
        day = _norm_plan_date(fields["plan_date"])
        if day:
            data["plan_date"] = day
    if "title" in fields:
        name = str(fields["title"] or "").strip()[:120]
        if name:
            data["title"] = name
    if "status" in fields and fields["status"] in PLAN_STATUSES:
        data["status"] = fields["status"]
    if "note" in fields:
        data["note"] = str(fields["note"] or "")[:1000]
    if "est_hours" in fields:
        try:
            data["est_hours"] = max(0.0, min(24.0, float(fields["est_hours"] or 0)))
        except (TypeError, ValueError):
            pass
    if "project_id" in fields or "experiment_id" in fields:
        pid, eid = _plan_refs_ok(fields.get("project_id", cur["project_id"]),
                                 fields.get("experiment_id", cur["experiment_id"]), u)
        data["project_id"] = pid
        data["experiment_id"] = eid
    if not data:
        return False
    data["updated_at"] = now()
    sets = ",".join("%s=?" % k for k in data)
    return ex_n("UPDATE exp_plans SET %s WHERE id=? AND user_id=?" % sets,
                tuple(data.values()) + (int(plan_id), u)) > 0


def delete_exp_plan(plan_id, uid=None):
    return ex_n("DELETE FROM exp_plans WHERE id=? AND user_id=?",
                (int(plan_id), _uid(uid))) > 0


def exp_plan_stats(start, end, uid=None):
    """区间内的完成情况：条数分布、预计工时、完成率（前端统计的兜底口径）。"""
    rows = list_exp_plans(start, end, uid=uid)
    by = {k: 0 for k in PLAN_STATUSES}
    hours = done_hours = 0.0
    for r in rows:
        st = r.get("status") or "planned"
        by[st] = by.get(st, 0) + 1
        h = float(r.get("est_hours") or 0)
        hours += h
        if st == "done":
            done_hours += h
    total = len(rows)
    return {"total": total, "by_status": by,
            "done": by["done"], "doing": by["doing"], "skipped": by["skipped"],
            "planned": by["planned"], "est_hours": round(hours, 1),
            "done_hours": round(done_hours, 1),
            "rate": round(by["done"] * 100.0 / total, 1) if total else 0}
