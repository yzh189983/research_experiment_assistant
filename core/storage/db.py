"""SQLite 数据层：用户、主机、实验、运行记录、指标、事件。

多用户隔离：hosts / experiments / runs / events 都带 user_id。
业务函数默认按 config.current_uid() 过滤；后台线程入口用 config.as_user(uid) 包裹。
显式传 uid=... 可绕过当前上下文（仅 bootstrap / 迁移等内部场景使用）。
"""
import hashlib
import json
import logging
import math
import os
import secrets
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager

import config
from core import crypto, db_backend
from core.storage import migrations
from config import DB_PATH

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
    email TEXT DEFAULT '',              -- 账号邮箱（规范化小写，用于找回密码）
    totp_secret TEXT DEFAULT '',        -- E9：TOTP 密钥（crypto 加密落盘）
    totp_enabled INTEGER DEFAULT 0,     -- E9：是否已开启两步验证
    token_scope TEXT DEFAULT 'write',   -- E9：API token 作用域 read | write
    token_expires_at REAL DEFAULT 0     -- E9：token 到期时间（0 = 长期）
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
    deleted_at REAL DEFAULT 0,           -- E5 回收站：>0 表示已软删除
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
    kind TEXT DEFAULT 'ssh',             -- ssh | local（local = 跑在部署本应用这台机器上）
    scheduler TEXT DEFAULT 'none',       -- E6：执行调度器 none | slurm（连接仍走 SSH）
    slurm_json TEXT DEFAULT '{}',        -- E6：sbatch 模板（partition / time / gres / extra）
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
    exec_target TEXT DEFAULT 'ssh',      -- 创建时选的执行位置：ssh | local
    default_host_id INTEGER DEFAULT 0,   -- 选 ssh 时默认落在哪台主机，0 表示运行时再挑
    download_source TEXT DEFAULT '',     -- 数据/模型下载来源：''|hf|hf-mirror|modelscope
    remote_subdir TEXT DEFAULT '',       -- 代码在服务器上的父目录（空=主机 workdir）
    deleted_at REAL DEFAULT 0,           -- E5 回收站：>0 表示已软删除
    deleted_by INTEGER DEFAULT 0,        -- E5 删除人（用于回收站展示）
    created_at REAL,
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS experiment_drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    project_id INTEGER DEFAULT 0,
    title TEXT DEFAULT '',
    innovation TEXT DEFAULT '',
    template_id TEXT DEFAULT '',
    template_params_json TEXT DEFAULT '{}',
    exec_target TEXT DEFAULT 'ssh',
    default_host_id INTEGER DEFAULT 0,
    download_source TEXT DEFAULT '',
    remote_subdir TEXT DEFAULT '',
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
    notified_at REAL DEFAULT 0,          -- F10 订阅通知已发时间（去重）
    summary_state TEXT DEFAULT '',       -- A1 总结写入状态：''|running|done（跨进程幂等）
    summary_at REAL DEFAULT 0,           -- A1 进入 running 的时间，用于失主后超时接管
    source TEXT DEFAULT 'native',        -- E2：native（本应用创建）| imported（外部导入，只读）
    external_id TEXT DEFAULT '',         -- E2：外部原始 ID（去重键：source + external_id）
    external_json TEXT DEFAULT '',       -- E2：来源、原始链接、导入时间等
    tag TEXT DEFAULT ''                  -- 触发来源：排队 / 预约到点自动 / 回归 / 批量
);

-- A1：执行器租约。一个 run 同一时刻只允许一个执行器持有；
-- expires_at 到点即可被接管，fencing 单调递增用于拒绝旧持有者的写入。
CREATE TABLE IF NOT EXISTS run_leases (
    run_id INTEGER PRIMARY KEY,
    owner TEXT NOT NULL,
    fencing INTEGER NOT NULL DEFAULT 1,
    acquired_at REAL,
    heartbeat_at REAL,
    expires_at REAL
);
CREATE INDEX IF NOT EXISTS idx_run_leases_expire ON run_leases(expires_at);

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
    project_id INTEGER DEFAULT 0,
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
-- 任务清单：哪个实验、谁负责、预计 / 实际完成时间
CREATE TABLE IF NOT EXISTS project_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL,
    experiment_id INTEGER NOT NULL DEFAULT 0,
    assignee_id INTEGER NOT NULL DEFAULT 0,
    created_by INTEGER NOT NULL DEFAULT 0,
    title TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'todo',   -- todo | doing | done
    due_at REAL DEFAULT 0,                 -- 预计完成时间（epoch 秒，0 = 未定）
    completed_at REAL DEFAULT 0,           -- 实际完成时间（epoch 秒，0 = 未完成）
    created_at REAL,
    updated_at REAL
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
    updated_at REAL,
    verify_status TEXT DEFAULT 'unverified',  -- A6：unverified | verified | stale
    verified_at REAL DEFAULT 0,
    verified_by INTEGER DEFAULT 0
);

-- N1：假设台账。模板里的假设原本只是 plan_json 里的一段文字，跑完没人对照；
-- 拆成一行一条，记录方向 / 比较方式 / 阈值与人工采纳的判定。
CREATE TABLE IF NOT EXISTS experiment_hypotheses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    experiment_id INTEGER NOT NULL REFERENCES experiments(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    metric TEXT DEFAULT '',
    direction TEXT DEFAULT 'higher',      -- higher | lower
    compare_to TEXT DEFAULT 'threshold',  -- threshold | baseline（对照 run）
    threshold REAL,
    status TEXT DEFAULT 'pending',        -- pending | supported | rejected | inconclusive
    decided_by INTEGER DEFAULT 0,
    decided_at REAL DEFAULT 0,
    note TEXT DEFAULT '',
    created_at REAL
);
CREATE INDEX IF NOT EXISTS idx_hyp_exp ON experiment_hypotheses(experiment_id, status);

-- A6：结论的历史版本（每次编辑前留一份，回答「这版跟上一版差在哪」）
CREATE TABLE IF NOT EXISTS conclusion_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conclusion_id INTEGER NOT NULL,
    project_id INTEGER DEFAULT 0,
    title TEXT DEFAULT '',
    body TEXT DEFAULT '',
    conditions TEXT DEFAULT '',
    counterexamples TEXT DEFAULT '',
    tags TEXT DEFAULT '',
    evidence_json TEXT DEFAULT '[]',
    verify_status TEXT DEFAULT 'unverified',
    changed_at REAL,
    changed_by INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_conclusion_history ON conclusion_history(conclusion_id, changed_at);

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
    context TEXT DEFAULT '',           -- 派任务时的现场（当前文件等），供规划与重排参考
    model TEXT DEFAULT '',             -- 用户在这次对话里选的模型（空 = 主模型）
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
    shared INTEGER DEFAULT 1,            -- H5：是否参与日历共享（0 = 私事，不露给好友）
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
    state TEXT DEFAULT 'queued',         -- queued | blocked_budget | running | done | failed | cancelled
    run_id INTEGER DEFAULT 0,
    error TEXT DEFAULT '',
    batch_id INTEGER DEFAULT 0,          -- N5：所属批次（0=普通单次运行）
    step_index INTEGER DEFAULT 0,        -- N5：流水线步骤序号（1 起，0=非流水线）
    created_at REAL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS idx_run_queue_state ON run_queue(state, id);

-- A5 预算账本：预扣 / 结算 / 释放 / 调整，四类条目之和即项目占用额。
-- amount 正数=占用，负数=释放；预算为 0 的项目不写账。
CREATE TABLE IF NOT EXISTS budget_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL,
    entry_kind TEXT NOT NULL,            -- reserve|settle|release|adjust
    run_id INTEGER DEFAULT 0,
    batch_id INTEGER DEFAULT 0,
    amount REAL NOT NULL,
    currency TEXT DEFAULT 'cny',
    created_at REAL,
    note TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_budget_ledger_project ON budget_ledger(project_id, created_at);
CREATE INDEX IF NOT EXISTS idx_budget_ledger_run ON budget_ledger(run_id, entry_kind);

-- A7 命令策略：项目级规则覆盖在全局默认之上（只能更严，不能更松）。
CREATE TABLE IF NOT EXISTS command_policies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL DEFAULT 0,   -- 0 = 全局默认
    pattern TEXT NOT NULL,                   -- 正则，匹配规范化后的命令段
    action TEXT NOT NULL,                    -- allow|confirm|approve|deny
    role_scope TEXT DEFAULT 'member',        -- member|viewer|all
    note TEXT DEFAULT '',
    created_by INTEGER,
    created_at REAL
);
CREATE INDEX IF NOT EXISTS idx_command_policies_project ON command_policies(project_id, id);

-- A7 审批单：approve 级命令由项目 owner 决定，超时视为拒绝。
CREATE TABLE IF NOT EXISTS command_approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER DEFAULT 0,
    requested_by INTEGER NOT NULL,
    requester_role TEXT DEFAULT '',
    source TEXT DEFAULT 'terminal',          -- terminal|agent|tools
    command TEXT NOT NULL,
    matched_rule TEXT DEFAULT '',
    action TEXT DEFAULT 'approve',
    status TEXT DEFAULT 'pending',           -- pending|approved|rejected|expired
    decided_by INTEGER DEFAULT 0,
    decided_at REAL DEFAULT 0,
    note TEXT DEFAULT '',
    target_kind TEXT DEFAULT '',             -- agent_step|terminal|tool
    target_id INTEGER DEFAULT 0,
    created_at REAL,
    expires_at REAL
);
CREATE INDEX IF NOT EXISTS idx_command_approvals_status ON command_approvals(status, id);

-- O8 每日快照：累计量按天存档，供看板 KPI 卡算「较昨日」。一天一行，重复写入覆盖。
-- 只存累计量（账号 / 项目 / 实验 / 总 run / 累计 token 与花费）；区间量（今日新增、活跃人数）
-- 本来就按天算，不需要快照。
CREATE TABLE IF NOT EXISTS admin_stats_daily (
    day TEXT PRIMARY KEY,               -- YYYY-MM-DD（本地时区）
    users INTEGER, projects INTEGER, experiments INTEGER,
    runs INTEGER, runs_running INTEGER, tokens INTEGER, cost REAL,
    gpu_cost REAL, gpu_hours REAL,
    created_at REAL
);

-- H1 好友关系：requester 申请、addressee 处理；accepted 后双向可见。
-- status = pending | accepted | declined | blocked。
-- 备注名不进这张表（它是单向的「我给对方起的名字」），存在 users.profile_json.friend_alias。
CREATE TABLE IF NOT EXISTS friendships (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    requester_id INTEGER NOT NULL,
    addressee_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at REAL,
    updated_at REAL,
    UNIQUE (requester_id, addressee_id)
);
CREATE INDEX IF NOT EXISTS idx_friend_addressee ON friendships(addressee_id, status);
CREATE INDEX IF NOT EXISTS idx_friend_requester ON friendships(requester_id, status);

-- H2 一对一私信：不建会话表，用有序对 pair_key（'min:max'）把两边消息串起来。
-- kind = text | experiment_card | calendar_card | project_invite；
-- payload_json 存「发送时刻的只读快照」，卡片不随源对象变化。
CREATE TABLE IF NOT EXISTS dm_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pair_key TEXT NOT NULL,
    sender_id INTEGER NOT NULL,
    recipient_id INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'text',
    content TEXT DEFAULT '',
    payload_json TEXT DEFAULT '{}',
    read_at REAL DEFAULT 0,
    recalled INTEGER DEFAULT 0,
    broadcast_id TEXT DEFAULT '',        -- R2 一次发给多人的聚合 id，空表示单独发送
    created_at REAL
);
CREATE INDEX IF NOT EXISTS idx_dm_pair ON dm_messages(pair_key, id);
CREATE INDEX IF NOT EXISTS idx_dm_unread ON dm_messages(recipient_id, read_at);
-- idx_dm_broadcast 由 _migrate_to_v9 建：老库的 dm_messages 表已存在但没有
-- broadcast_id 列，SCHEMA 跑在迁移之前，在这里建索引会 no such column。

-- H5 日历只读分享链接：token 可直接给好友/外部，默认 14 天，可撤销。
CREATE TABLE IF NOT EXISTS calendar_shares (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token TEXT UNIQUE NOT NULL,
    user_id INTEGER NOT NULL,
    days INTEGER DEFAULT 14,
    views INTEGER DEFAULT 0,
    expires_at REAL,
    revoked INTEGER DEFAULT 0,
    created_at REAL
);
CREATE INDEX IF NOT EXISTS idx_calendar_share_user ON calendar_shares(user_id, id);

-- R1 同行复核：发起人 -> 好友，按 scope 给「有时效的只读授权」，签署后不可改。
-- status = pending | accepted | declined | done | cancelled | expired。
CREATE TABLE IF NOT EXISTS review_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    experiment_id INTEGER NOT NULL,
    run_id INTEGER DEFAULT 0,             -- 0 = 整个实验
    requester_id INTEGER NOT NULL,
    reviewer_id INTEGER NOT NULL,
    scope TEXT NOT NULL DEFAULT 'criteria',
    message TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    answers_json TEXT DEFAULT '[]',
    verdict TEXT DEFAULT '',
    note TEXT DEFAULT '',
    signature TEXT DEFAULT '',
    requested_at REAL,
    accepted_at REAL,
    done_at REAL,
    expires_at REAL,
    supersedes_id INTEGER DEFAULT 0,
    UNIQUE (experiment_id, run_id, requester_id, reviewer_id, scope)
);
CREATE INDEX IF NOT EXISTS idx_review_reviewer ON review_requests(reviewer_id, status);
CREATE INDEX IF NOT EXISTS idx_review_exp ON review_requests(experiment_id, status);

-- R3 复现回填：scope='repro' 的复核人跑完复现包后回填差异。
CREATE TABLE IF NOT EXISTS repro_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    review_request_id INTEGER NOT NULL,
    reviewer_id INTEGER NOT NULL,
    status TEXT NOT NULL,                 -- ok | diff | fail
    metric_delta_json TEXT DEFAULT '[]',
    env_note TEXT DEFAULT '',
    log_tail TEXT DEFAULT '',
    created_at REAL,
    UNIQUE (review_request_id, reviewer_id)
);
CREATE INDEX IF NOT EXISTS idx_repro_review ON repro_attempts(review_request_id, id);

-- E6 站内通知中心：铃铛未读数 / 最近 20 条，读完只记 read_at 不删行。
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    kind TEXT DEFAULT '',                -- run_done | budget | review | system ...
    title TEXT NOT NULL,
    body TEXT DEFAULT '',
    link TEXT DEFAULT '',                -- 点击跳转的相对路径
    read_at REAL DEFAULT 0,              -- 0 表示未读
    ts REAL
);
CREATE INDEX IF NOT EXISTS idx_notif_user ON notifications(user_id, id);

-- E9 登录设备：一个会话一行，可单独踢下线。
CREATE TABLE IF NOT EXISTS user_sessions (
    sid TEXT PRIMARY KEY,                -- 随机串，存进 Flask session
    user_id INTEGER NOT NULL,
    ip TEXT DEFAULT '',
    ua TEXT DEFAULT '',
    created_at REAL,
    last_seen REAL,
    revoked_at REAL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON user_sessions(user_id, last_seen);

-- ==================== 第十八版：实验能力扩展 ====================

-- E1 回归看护：关键实验定时重跑，跑完自动与基线比。
CREATE TABLE IF NOT EXISTS regression_watches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 1,
    experiment_id INTEGER NOT NULL UNIQUE,
    project_id INTEGER DEFAULT 0,
    cadence TEXT DEFAULT 'weekly',       -- daily | weekly（不做 cron 表达式）
    baseline_run_id INTEGER DEFAULT 0,
    tolerance_json TEXT DEFAULT '{}',    -- {"metric": 0.01}，空表示按判据原样比
    enabled INTEGER DEFAULT 0,           -- 默认关闭
    last_run_at REAL DEFAULT 0,
    next_run_at REAL DEFAULT 0,
    next_reason TEXT DEFAULT '',         -- 顺延 / 暂停的原因（预算 / 主机离线）
    last_status TEXT DEFAULT '',         -- pass | regressed | improved | incomparable | error
    last_result_json TEXT DEFAULT '{}',
    created_at REAL,
    updated_at REAL
);
CREATE INDEX IF NOT EXISTS idx_regression_due ON regression_watches(enabled, next_run_at);
CREATE INDEX IF NOT EXISTS idx_regression_project ON regression_watches(project_id);

-- E4 指标字典：项目级登记（experiment_id>0 时为实验级覆盖）。
CREATE TABLE IF NOT EXISTS metric_defs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL DEFAULT 0,
    experiment_id INTEGER NOT NULL DEFAULT 0,
    name TEXT NOT NULL,
    aliases_json TEXT DEFAULT '[]',
    unit TEXT DEFAULT '',
    direction TEXT DEFAULT '',           -- higher | lower | ''（未登记）
    agg TEXT DEFAULT '',                 -- last | best | mean | ''（未登记）
    decimals INTEGER DEFAULT 0,
    description TEXT DEFAULT '',
    created_at REAL,
    updated_at REAL,
    UNIQUE(project_id, experiment_id, name)
);
CREATE INDEX IF NOT EXISTS idx_metric_defs_project ON metric_defs(project_id);

-- E3 人工评估与盲评：任务 / 题目 / 分派 / 打分四张表。
CREATE TABLE IF NOT EXISTS eval_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 1,
    project_id INTEGER DEFAULT 0,
    experiment_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    rubric_json TEXT DEFAULT '[]',       -- [{"key","label","min","max","hint","type"}]
    blind INTEGER DEFAULT 1,             -- 盲化：隐藏 run / arm
    status TEXT DEFAULT 'open',          -- open | closed
    created_at REAL,
    closed_at REAL
);
CREATE INDEX IF NOT EXISTS idx_eval_tasks_exp ON eval_tasks(experiment_id, status);
CREATE TABLE IF NOT EXISTS eval_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    run_id INTEGER DEFAULT 0,
    payload TEXT DEFAULT '',             -- 待评文本（为空则从 run 摘要取）
    arm TEXT DEFAULT '',                 -- A | B | ''（单臂）
    position INTEGER DEFAULT 0,
    created_at REAL
);
CREATE INDEX IF NOT EXISTS idx_eval_items_task ON eval_items(task_id, position);
CREATE TABLE IF NOT EXISTS eval_assignments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL,
    rater_id INTEGER NOT NULL,
    status TEXT DEFAULT 'pending',       -- pending | done
    assigned_at REAL,
    submitted_at REAL,
    UNIQUE(item_id, rater_id)
);
CREATE INDEX IF NOT EXISTS idx_eval_assign_rater ON eval_assignments(rater_id, status);
CREATE INDEX IF NOT EXISTS idx_eval_assign_item ON eval_assignments(item_id);
CREATE TABLE IF NOT EXISTS eval_ratings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    assignment_id INTEGER NOT NULL UNIQUE,
    scores_json TEXT DEFAULT '{}',
    comment TEXT DEFAULT '',
    submitted_at REAL
);
CREATE INDEX IF NOT EXISTS idx_eval_ratings_sub ON eval_ratings(submitted_at);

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
    "CREATE INDEX IF NOT EXISTS idx_project_tasks_project ON project_tasks(project_id, status, due_at)",
    "CREATE INDEX IF NOT EXISTS idx_project_tasks_assignee ON project_tasks(assignee_id, status)",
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
    "CREATE INDEX IF NOT EXISTS idx_exp_plans_user_date ON exp_plans(user_id, plan_date)",
    # E2/M2：审计与日志按时间检索（管理员审计页、保留期清理都按 ts 过滤），
    # 没有这些索引时每天 prune 与翻页都是全表扫。
    "CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts)",
    "CREATE INDEX IF NOT EXISTS idx_audit_user_ts ON audit_log(user_id, ts)",
    "CREATE INDEX IF NOT EXISTS idx_usage_ts ON usage_log(ts)",
    "CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts)",
    "CREATE INDEX IF NOT EXISTS idx_runs_status_hb ON runs(status, heartbeat_at)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_runs_external "
    "ON runs(source, external_id) WHERE external_id <> ''",
    # E5/E6/E9：回收站、通知、登录设备
    "CREATE INDEX IF NOT EXISTS idx_exp_deleted ON experiments(deleted_at)",
    "CREATE INDEX IF NOT EXISTS idx_notif_user_ts ON notifications(user_id, ts)",
    "CREATE INDEX IF NOT EXISTS idx_notif_unread ON notifications(user_id, read_at)",
    "CREATE INDEX IF NOT EXISTS idx_sessions_user ON user_sessions(user_id, last_seen)"
]


def get_conn():
    if getattr(_local, "conn", None) is None:
        # db_backend.connect 在 sqlite 分支里执行与改造前完全一致的连接初始化；
        # 传入 DB_PATH（模块级变量），测试里对 db.DB_PATH 的重定向依然有效。
        conn, _backend = db_backend.connect(DB_PATH)
        _local.conn = conn
    return _local.conn


def close_thread_conn():
    """关闭当前线程的数据库连接。

    一次性线程（线程池任务、并发抢租约等）结束前应当显式调用：
    线程 die 后连接只能等 GC 才释放，残留的 WAL 句柄会让「换库文件」的
    场景（迁移回滚快照、备份恢复）报 disk I/O error。
    """
    conn = getattr(_local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
        _local.conn = None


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


def _migrate_to_v8(conn):
    """v8：H1–H5 好友与协作 —— 好友表、私信表、日历分享表 + 两个补列。

    新库由 SCHEMA 直接建出；这里只负责老库补建与补列，全部幂等。
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS friendships (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        requester_id INTEGER NOT NULL,
        addressee_id INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at REAL,
        updated_at REAL,
        UNIQUE (requester_id, addressee_id)
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_friend_addressee "
                 "ON friendships(addressee_id, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_friend_requester "
                 "ON friendships(requester_id, status)")
    conn.execute("""CREATE TABLE IF NOT EXISTS dm_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        pair_key TEXT NOT NULL,
        sender_id INTEGER NOT NULL,
        recipient_id INTEGER NOT NULL,
        kind TEXT NOT NULL DEFAULT 'text',
        content TEXT DEFAULT '',
        payload_json TEXT DEFAULT '{}',
        read_at REAL DEFAULT 0,
        recalled INTEGER DEFAULT 0,
        created_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_dm_pair ON dm_messages(pair_key, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_dm_unread "
                 "ON dm_messages(recipient_id, read_at)")
    conn.execute("""CREATE TABLE IF NOT EXISTS calendar_shares (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        token TEXT UNIQUE NOT NULL,
        user_id INTEGER NOT NULL,
        days INTEGER DEFAULT 14,
        views INTEGER DEFAULT 0,
        expires_at REAL,
        revoked INTEGER DEFAULT 0,
        created_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_calendar_share_user "
                 "ON calendar_shares(user_id, id)")
    adds = [
        ("exp_plans", "shared", "INTEGER DEFAULT 1"),
        ("project_invites", "invitee_id", "INTEGER DEFAULT 0"),
    ]
    for table, column, ddl in adds:
        if column not in _columns(conn, table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
    conn.commit()


def _migrate_to_v9(conn):
    """v9：R1/R2/R3 —— 多选转发的 broadcast_id、同行复核、复现回填。

    新库由 SCHEMA 直接建出；这里只补建表 + 给老库的 dm_messages 补列，全部幂等。
    """
    if "broadcast_id" not in _columns(conn, "dm_messages"):
        conn.execute("ALTER TABLE dm_messages ADD COLUMN broadcast_id TEXT DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_dm_broadcast ON dm_messages(broadcast_id)")
    conn.execute("""CREATE TABLE IF NOT EXISTS review_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        experiment_id INTEGER NOT NULL,
        run_id INTEGER DEFAULT 0,
        requester_id INTEGER NOT NULL,
        reviewer_id INTEGER NOT NULL,
        scope TEXT NOT NULL DEFAULT 'criteria',
        message TEXT DEFAULT '',
        status TEXT NOT NULL DEFAULT 'pending',
        answers_json TEXT DEFAULT '[]',
        verdict TEXT DEFAULT '',
        note TEXT DEFAULT '',
        signature TEXT DEFAULT '',
        requested_at REAL,
        accepted_at REAL,
        done_at REAL,
        expires_at REAL,
        supersedes_id INTEGER DEFAULT 0,
        UNIQUE (experiment_id, run_id, requester_id, reviewer_id, scope)
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_review_reviewer "
                 "ON review_requests(reviewer_id, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_review_exp "
                 "ON review_requests(experiment_id, status)")
    conn.execute("""CREATE TABLE IF NOT EXISTS repro_attempts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        review_request_id INTEGER NOT NULL,
        reviewer_id INTEGER NOT NULL,
        status TEXT NOT NULL,
        metric_delta_json TEXT DEFAULT '[]',
        env_note TEXT DEFAULT '',
        log_tail TEXT DEFAULT '',
        created_at REAL,
        UNIQUE (review_request_id, reviewer_id)
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_repro_review "
                 "ON repro_attempts(review_request_id, id)")
    conn.commit()


def _migrate_to_v10(conn):
    """v10：R6 结论附议 —— 收到结论卡的人可以附议 / 有异议。

    只存「谁对哪条结论表了什么态」，不改 conclusions 的可见性模型；
    同一人对同一条结论只保留一行（重复提交覆盖旧值，不新增行）。
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS conclusion_endorsements (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        conclusion_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        verdict TEXT NOT NULL,
        note TEXT NOT NULL,
        created_at REAL,
        UNIQUE (conclusion_id, user_id)
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_endorse_concl "
                 "ON conclusion_endorsements(conclusion_id, id)")
    conn.commit()


def _migrate_to_v11(conn):
    """v11：O8 每日快照 —— 累计量按天存档，看板 KPI 卡据此显示「较昨日」。

    只存档累计量（账号 / 项目 / 实验 / 总 run / 累计 token 与花费），
    一天一行，重复写入覆盖。区间量（今日新增、活跃人数）不需要快照。
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS admin_stats_daily (
        day TEXT PRIMARY KEY,
        users INTEGER, projects INTEGER, experiments INTEGER,
        runs INTEGER, runs_running INTEGER, tokens INTEGER, cost REAL,
        gpu_cost REAL, gpu_hours REAL,
        created_at REAL
    )""")
    conn.commit()


def _migrate_to_v12(conn):
    """v12：E5 回收站 + E6 通知中心 + E9 账号安全。

    - experiments.deleted_at / deleted_by、projects.deleted_at：软删除，
      删除后进回收站 30 天，到期由保留线程物理清理；
    - notifications：站内通知（顶栏铃铛未读数）；
    - user_sessions：登录设备（可单独踢下线）；
    - users.totp_secret / totp_enabled：两步验证；
    - users.token_scope / token_expires_at：API token 只读作用域与有效期。
    """
    adds = [
        ("experiments", "deleted_at", "REAL DEFAULT 0"),
        ("experiments", "deleted_by", "INTEGER DEFAULT 0"),
        ("projects", "deleted_at", "REAL DEFAULT 0"),
        ("users", "totp_secret", "TEXT DEFAULT ''"),
        ("users", "totp_enabled", "INTEGER DEFAULT 0"),
        ("users", "token_scope", "TEXT DEFAULT 'write'"),
        ("users", "token_expires_at", "REAL DEFAULT 0"),
    ]
    for table, column, ddl in adds:
        try:
            if column not in _columns(conn, table):
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
        except Exception:
            # 表还不存在（极老库）时跳过，SCHEMA 会在下次启动补齐
            pass
    conn.execute("""CREATE TABLE IF NOT EXISTS notifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        kind TEXT DEFAULT '',
        title TEXT NOT NULL,
        body TEXT DEFAULT '',
        link TEXT DEFAULT '',
        read_at REAL DEFAULT 0,
        ts REAL
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS user_sessions (
        sid TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        ip TEXT DEFAULT '',
        ua TEXT DEFAULT '',
        created_at REAL,
        last_seen REAL,
        revoked_at REAL DEFAULT 0
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_exp_deleted ON experiments(deleted_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_notif_user_ts ON notifications(user_id, ts)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_notif_unread ON notifications(user_id, read_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_user ON user_sessions(user_id, last_seen)")
    conn.commit()


_FTS_TRIGGERS = [
    """CREATE TRIGGER IF NOT EXISTS trg_fts_exp_ai AFTER INSERT ON experiments BEGIN
           INSERT INTO search_fts(kind, ref_id, title, body)
           VALUES('experiment', new.id, COALESCE(new.title,''), COALESCE(new.innovation,''));
       END""",
    """CREATE TRIGGER IF NOT EXISTS trg_fts_exp_au AFTER UPDATE ON experiments BEGIN
           DELETE FROM search_fts WHERE kind='experiment' AND ref_id=old.id;
           INSERT INTO search_fts(kind, ref_id, title, body)
           VALUES('experiment', new.id, COALESCE(new.title,''), COALESCE(new.innovation,''));
       END""",
    """CREATE TRIGGER IF NOT EXISTS trg_fts_exp_ad AFTER DELETE ON experiments BEGIN
           DELETE FROM search_fts WHERE kind='experiment' AND ref_id=old.id;
       END""",
    """CREATE TRIGGER IF NOT EXISTS trg_fts_prj_ai AFTER INSERT ON projects BEGIN
           INSERT INTO search_fts(kind, ref_id, title, body)
           VALUES('project', new.id, COALESCE(new.name,''), COALESCE(new.description,''));
       END""",
    """CREATE TRIGGER IF NOT EXISTS trg_fts_prj_au AFTER UPDATE ON projects BEGIN
           DELETE FROM search_fts WHERE kind='project' AND ref_id=old.id;
           INSERT INTO search_fts(kind, ref_id, title, body)
           VALUES('project', new.id, COALESCE(new.name,''), COALESCE(new.description,''));
       END""",
    """CREATE TRIGGER IF NOT EXISTS trg_fts_prj_ad AFTER DELETE ON projects BEGIN
           DELETE FROM search_fts WHERE kind='project' AND ref_id=old.id;
       END""",
    """CREATE TRIGGER IF NOT EXISTS trg_fts_con_ai AFTER INSERT ON conclusions BEGIN
           INSERT INTO search_fts(kind, ref_id, title, body)
           VALUES('conclusion', new.id, COALESCE(new.title,''), COALESCE(new.body,''));
       END""",
    """CREATE TRIGGER IF NOT EXISTS trg_fts_con_au AFTER UPDATE ON conclusions BEGIN
           DELETE FROM search_fts WHERE kind='conclusion' AND ref_id=old.id;
           INSERT INTO search_fts(kind, ref_id, title, body)
           VALUES('conclusion', new.id, COALESCE(new.title,''), COALESCE(new.body,''));
       END""",
    """CREATE TRIGGER IF NOT EXISTS trg_fts_con_ad AFTER DELETE ON conclusions BEGIN
           DELETE FROM search_fts WHERE kind='conclusion' AND ref_id=old.id;
       END""",
]


def _search_fts_rebuild(conn):
    """用主表数据全量重建 FTS 索引（迁移期与手动重建共用）。"""
    try:
        conn.execute("DELETE FROM search_fts")
        rows = []
        for r in conn.execute(
                "SELECT id, COALESCE(title,'') AS t, COALESCE(innovation,'') AS b FROM experiments"
        ).fetchall():
            rows.append(("experiment", r["id"], r["t"], r["b"]))
        for r in conn.execute(
                "SELECT id, COALESCE(name,'') AS t, COALESCE(description,'') AS b FROM projects"
        ).fetchall():
            rows.append(("project", r["id"], r["t"], r["b"]))
        for r in conn.execute(
                "SELECT id, COALESCE(title,'') AS t, COALESCE(body,'') AS b FROM conclusions"
        ).fetchall():
            rows.append(("conclusion", r["id"], r["t"], r["b"]))
        conn.executemany(
            "INSERT INTO search_fts(kind, ref_id, title, body) VALUES(?,?,?,?)", rows)
        return len(rows)
    except Exception as exc:
        logging.getLogger(__name__).warning("重建 FTS 索引失败：%s", exc)
        return 0


def _migrate_to_v13(conn):
    """v13：全局搜索 FTS5。

   中文优先用 trigram 分词（支持子串匹配），老 SQLite 不支持时退回 unicode61；
    两种都建不出来就把 schema_meta.search_fts 置 0，搜索自动走 LIKE。
    """
    table = False
    for tokenizer in ("trigram", "unicode61"):
        try:
            conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5("
                         "kind, ref_id UNINDEXED, title, body, tokenize='%s')" % tokenizer)
            table = True
            break
        except Exception:
            continue
    if not table:
        conn.execute("CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO schema_meta(key, value) VALUES('search_fts','0') "
                     "ON CONFLICT(key) DO UPDATE SET value='0'")
        conn.commit()
        return
    for sql in _FTS_TRIGGERS:
        try:
            conn.execute(sql)
        except Exception as exc:
            logging.getLogger(__name__).warning("创建 FTS 触发器失败：%s", exc)
    n = _search_fts_rebuild(conn)
    conn.execute("CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO schema_meta(key, value) VALUES('search_fts','1') "
                 "ON CONFLICT(key) DO UPDATE SET value='1'")
    conn.commit()
    logging.getLogger(__name__).info("search_fts 就绪，索引 %s 条", n)


def _migrate_to_v14(conn):
    """v14：GPU 采样落库 + 按天聚合归档。

    采样只在内存里缓冲、几十秒批量写一次；超过保留期后压成按天聚合再删原始行，
    曲线精度与库体积之间取平衡。
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS gpu_samples (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id INTEGER,
        experiment_id INTEGER,
        host_id INTEGER,
        gpu_index INTEGER,
        name TEXT DEFAULT '',
        util REAL,
        mem_used_mb INTEGER,
        mem_total_mb INTEGER,
        ts REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_gpu_samples_run ON gpu_samples(run_id, ts)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_gpu_samples_ts ON gpu_samples(ts)")
    conn.execute("""CREATE TABLE IF NOT EXISTS gpu_samples_daily (
        run_id INTEGER, day TEXT, gpu_index INTEGER,
        samples INTEGER, util_avg REAL, util_max REAL, mem_max_mb INTEGER,
        PRIMARY KEY (run_id, day, gpu_index)
    )""")
    conn.commit()


def _migrate_to_v15(conn):
    """v15：参数网格批量运行 + 产物登记。

    run_batches 记一次批量提交的矩阵；每个子 run 用 runs.batch_id 归属，
    参数快照存 runs.params_json（跑完也不必再回头查矩阵）。
    artifacts 存 run 结束后扫到的产物（模型 / 图表 / 日志），下载走远端流式读取。
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS run_batches (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL DEFAULT 1,
        experiment_id INTEGER NOT NULL,
        host_id INTEGER,
        matrix_json TEXT DEFAULT '',
        total INTEGER DEFAULT 0,
        started INTEGER DEFAULT 0,
        note TEXT DEFAULT '',
        steps_json TEXT DEFAULT '',          -- N5：步骤流水线定义（空=老式参数矩阵）
        kind TEXT DEFAULT 'matrix',          -- N5：matrix | pipeline
        created_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_run_batches_exp "
                 "ON run_batches(experiment_id, id)")
    conn.execute("""CREATE TABLE IF NOT EXISTS artifacts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL DEFAULT 1,
        experiment_id INTEGER NOT NULL,
        run_id INTEGER DEFAULT 0,
        kind TEXT DEFAULT 'other',
        name TEXT DEFAULT '',
        path TEXT DEFAULT '',
        size INTEGER DEFAULT 0,
        sha256 TEXT DEFAULT '',
        created_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_artifacts_exp ON artifacts(experiment_id, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_artifacts_run ON artifacts(run_id, id)")
    for col, ddl in (("batch_id", "INTEGER DEFAULT 0"), ("params_json", "TEXT DEFAULT ''")):
        if col not in _columns(conn, "runs"):
            conn.execute(f"ALTER TABLE runs ADD COLUMN {col} {ddl}")
    conn.commit()


def _migrate_to_v16(conn):
    """v16：本机（零服务器）执行。

    hosts.kind 区分「SSH 主机」和「本机」；每个已有用户补一条本机记录，
    这样 runs.host_id 的语义完全不变，只是多了一种执行后端。
    experiments.exec_target / default_host_id 记录创建实验时选的执行位置。
    """
    if "kind" not in _columns(conn, "hosts"):
        conn.execute("ALTER TABLE hosts ADD COLUMN kind TEXT DEFAULT 'ssh'")
    conn.execute("UPDATE hosts SET kind='ssh' WHERE kind IS NULL OR kind=''")
    for col, ddl in (("exec_target", "TEXT DEFAULT 'ssh'"),
                     ("default_host_id", "INTEGER DEFAULT 0")):
        if col not in _columns(conn, "experiments"):
            conn.execute(f"ALTER TABLE experiments ADD COLUMN {col} {ddl}")
    conn.commit()
    # 给已有用户补本机记录（迁移里不能用 _uid()，它依赖请求上下文）
    for row in conn.execute("SELECT id FROM users").fetchall():
        uid = row["id"] if hasattr(row, "keys") else row[0]
        if not conn.execute("SELECT id FROM hosts WHERE user_id=? AND kind='local'",
                            (uid,)).fetchone():
            _insert_local_host(conn, uid)


def _migrate_to_v17(conn):
    """v17：执行器租约 + 总结写入状态（A1）。

    `run_leases` 让「谁在执行这个 run」变成库里的显式事实，重启/多进程时
    靠 expires_at + 单调 fencing 决定接管，而不是靠内存里的线程表猜。
    """
    if "summary_state" not in _columns(conn, "runs"):
        conn.execute("ALTER TABLE runs ADD COLUMN summary_state TEXT DEFAULT ''")
    if "summary_at" not in _columns(conn, "runs"):
        conn.execute("ALTER TABLE runs ADD COLUMN summary_at REAL DEFAULT 0")
    conn.execute("""CREATE TABLE IF NOT EXISTS run_leases (
        run_id INTEGER PRIMARY KEY,
        owner TEXT NOT NULL,
        fencing INTEGER NOT NULL DEFAULT 1,
        acquired_at REAL,
        heartbeat_at REAL,
        expires_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_run_leases_expire "
                 "ON run_leases(expires_at)")
    conn.commit()


def _migrate_to_v18(conn):
    """v18：结论溯源 —— verify_status + 历史版本（A6）。"""
    cols = _columns(conn, "conclusions")
    if "verify_status" not in cols:
        conn.execute("ALTER TABLE conclusions ADD COLUMN verify_status TEXT DEFAULT 'unverified'")
    if "verified_at" not in cols:
        conn.execute("ALTER TABLE conclusions ADD COLUMN verified_at REAL DEFAULT 0")
    if "verified_by" not in cols:
        conn.execute("ALTER TABLE conclusions ADD COLUMN verified_by INTEGER DEFAULT 0")
    conn.execute("""CREATE TABLE IF NOT EXISTS conclusion_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        conclusion_id INTEGER NOT NULL,
        project_id INTEGER DEFAULT 0,
        title TEXT DEFAULT '',
        body TEXT DEFAULT '',
        conditions TEXT DEFAULT '',
        counterexamples TEXT DEFAULT '',
        tags TEXT DEFAULT '',
        evidence_json TEXT DEFAULT '[]',
        verify_status TEXT DEFAULT 'unverified',
        changed_at REAL,
        changed_by INTEGER DEFAULT 0
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_conclusion_history "
                 "ON conclusion_history(conclusion_id, changed_at)")
    conn.commit()


def _migrate_to_v19(conn):
    """v19：预算账本（A5）。两阶段预扣/结算，SUM(amount) 即项目占用额。"""
    conn.execute("""CREATE TABLE IF NOT EXISTS budget_ledger (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id INTEGER NOT NULL,
        entry_kind TEXT NOT NULL,
        run_id INTEGER DEFAULT 0,
        batch_id INTEGER DEFAULT 0,
        amount REAL NOT NULL,
        currency TEXT DEFAULT 'cny',
        created_at REAL,
        note TEXT DEFAULT ''
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_budget_ledger_project "
                 "ON budget_ledger(project_id, created_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_budget_ledger_run "
                 "ON budget_ledger(run_id, entry_kind)")
    conn.commit()


def _migrate_to_v20(conn):
    """v20：命令策略 + 审批单（A7）。"""
    conn.execute("""CREATE TABLE IF NOT EXISTS command_policies (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id INTEGER NOT NULL DEFAULT 0,
        pattern TEXT NOT NULL,
        action TEXT NOT NULL,
        role_scope TEXT DEFAULT 'member',
        note TEXT DEFAULT '',
        created_by INTEGER,
        created_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_command_policies_project "
                 "ON command_policies(project_id, id)")
    conn.execute("""CREATE TABLE IF NOT EXISTS command_approvals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id INTEGER DEFAULT 0,
        requested_by INTEGER NOT NULL,
        requester_role TEXT DEFAULT '',
        source TEXT DEFAULT 'terminal',
        command TEXT NOT NULL,
        matched_rule TEXT DEFAULT '',
        action TEXT DEFAULT 'approve',
        status TEXT DEFAULT 'pending',
        decided_by INTEGER DEFAULT 0,
        decided_at REAL DEFAULT 0,
        note TEXT DEFAULT '',
        target_kind TEXT DEFAULT '',
        target_id INTEGER DEFAULT 0,
        created_at REAL,
        expires_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_command_approvals_status "
                 "ON command_approvals(status, id)")
    conn.commit()


def _migrate_to_v21(conn):
    """v21：进程心跳（A8）。

    web / worker 分开部署后，「worker 还活着吗」不能靠日志猜：
    执行器每轮写一行心跳，/healthz 用它给出心跳年龄，超过阈值直接 503。
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS process_beats (
        name TEXT PRIMARY KEY,
        role TEXT DEFAULT '',
        pid INTEGER DEFAULT 0,
        beat_at REAL
    )""")
    conn.commit()


def _migrate_to_v22(conn):
    """v22：审计按项目归属（E2 项目级审计页）。

    历史上项目级动作（命令策略、预算调整、GPU 预约）把项目 id 写进了
    `audit_log.experiment_id`，和实验 id 撞号；补一列 `project_id` 把两者分开，
    并把能确定是项目动作的旧行迁过去（只认 stage，不猜 id 含义）。
    """
    if "project_id" not in _columns(conn, "audit_log"):
        conn.execute("ALTER TABLE audit_log ADD COLUMN project_id INTEGER DEFAULT 0")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_project "
                 "ON audit_log(project_id, id)")
    conn.execute("""UPDATE audit_log SET project_id=experiment_id, experiment_id=0
                    WHERE COALESCE(project_id,0)=0 AND COALESCE(experiment_id,0)<>0
                      AND stage IN ('policy','budget','gpu')""")
    conn.commit()


def _migrate_to_v23(conn):
    """v23：实验台账（第十三版 N1/N5）。

    - experiment_hypotheses：假设一行一条，配方向/比较方式/阈值与人工判定；
    - run_batches.steps_json/kind：步骤流水线（kind=matrix 时 steps_json 为空，老行为不变）；
    - run_queue.batch_id/step_index：让队列项能归属到批次与步骤，支持级联取消与 skipped。
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS experiment_hypotheses (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        experiment_id INTEGER NOT NULL REFERENCES experiments(id) ON DELETE CASCADE,
        text TEXT NOT NULL,
        metric TEXT DEFAULT '',
        direction TEXT DEFAULT 'higher',
        compare_to TEXT DEFAULT 'threshold',
        threshold REAL,
        status TEXT DEFAULT 'pending',
        decided_by INTEGER DEFAULT 0,
        decided_at REAL DEFAULT 0,
        note TEXT DEFAULT '',
        created_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_hyp_exp "
                 "ON experiment_hypotheses(experiment_id, status)")
    for table, col, ddl in (
        ("run_batches", "steps_json", "TEXT DEFAULT ''"),
        ("run_batches", "kind", "TEXT DEFAULT 'matrix'"),
        ("run_queue", "batch_id", "INTEGER DEFAULT 0"),
        ("run_queue", "step_index", "INTEGER DEFAULT 0"),
    ):
        if col not in _columns(conn, table):
            conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, ddl))
    conn.execute("CREATE INDEX IF NOT EXISTS idx_run_queue_batch "
                 "ON run_queue(batch_id, step_index)")
    # 老批次的 kind 补成 matrix，避免前端拿到空串
    conn.execute("UPDATE run_batches SET kind='matrix' WHERE COALESCE(kind,'')=''")
    conn.commit()


def _migrate_to_v24(conn):
    """v24：从 idea 到代码的流程（第十四版）。

    - experiments.download_source：数据/模型走 HuggingFace、HF 镜像还是魔搭；
    - experiments.remote_subdir：代码上传到服务器时指定的父目录；
    - experiment_drafts：创建到一半的表单可存草稿，下次接着填（一人一份）。
    """
    for table, col, ddl in (
        ("experiments", "download_source", "TEXT DEFAULT ''"),
        ("experiments", "remote_subdir", "TEXT DEFAULT ''"),
    ):
        if col not in _columns(conn, table):
            conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, ddl))
    conn.execute("""CREATE TABLE IF NOT EXISTS experiment_drafts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        project_id INTEGER DEFAULT 0,
        title TEXT DEFAULT '',
        innovation TEXT DEFAULT '',
        template_id TEXT DEFAULT '',
        template_params_json TEXT DEFAULT '{}',
        exec_target TEXT DEFAULT 'ssh',
        default_host_id INTEGER DEFAULT 0,
        download_source TEXT DEFAULT '',
        remote_subdir TEXT DEFAULT '',
        created_at REAL,
        updated_at REAL
    )""")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_exp_drafts_user "
                 "ON experiment_drafts(user_id)")
    conn.commit()


def _migrate_to_v25(conn):
    """v25：项目任务清单（第十五版）。

    project_tasks 记录「哪个实验、谁负责、预计 / 实际完成时间」，
    一个任务一行；老库补建表与索引，新库由 SCHEMA 直接建出。
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS project_tasks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id INTEGER NOT NULL,
        experiment_id INTEGER NOT NULL DEFAULT 0,
        assignee_id INTEGER NOT NULL DEFAULT 0,
        created_by INTEGER NOT NULL DEFAULT 0,
        title TEXT DEFAULT '',
        status TEXT NOT NULL DEFAULT 'todo',
        due_at REAL DEFAULT 0,
        completed_at REAL DEFAULT 0,
        created_at REAL,
        updated_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_project_tasks_project "
                 "ON project_tasks(project_id, status, due_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_project_tasks_assignee "
                 "ON project_tasks(assignee_id, status)")
    conn.commit()


def _migrate_to_v26(conn):
    """v26：第十八版实验能力扩展。

    - runs.source / external_id / external_json：外部实验导入（只读台账条目）；
    - hosts.scheduler：Slurm 执行后端（none | slurm，连接仍走 SSH）；
    - regression_watches：关键实验定时重跑与回归告警（E1）；
    - metric_defs：指标字典，统一单位 / 方向 / 别名 / 聚合口径（E4）；
    - eval_tasks / eval_items / eval_assignments / eval_ratings：人工评估与盲评（E3）。
    只加表与列，不回填历史数据；老库升级后默认行为不变（source=native、scheduler=none、
    回归看护默认关闭、指标字典为空）。
    """
    for table, col, ddl in (
        ("hosts", "scheduler", "TEXT DEFAULT 'none'"),
        ("hosts", "slurm_json", "TEXT DEFAULT '{}'"),
        ("runs", "source", "TEXT DEFAULT 'native'"),
        ("runs", "external_id", "TEXT DEFAULT ''"),
        ("runs", "external_json", "TEXT DEFAULT ''"),
        ("runs", "tag", "TEXT DEFAULT ''"),
    ):
        if col not in _columns(conn, table):
            conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, ddl))
    conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_source "
                 "ON runs(source, external_id)")
    conn.execute("""CREATE TABLE IF NOT EXISTS regression_watches (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL DEFAULT 1,
        experiment_id INTEGER NOT NULL UNIQUE,
        project_id INTEGER DEFAULT 0,
        cadence TEXT DEFAULT 'weekly',
        baseline_run_id INTEGER DEFAULT 0,
        tolerance_json TEXT DEFAULT '{}',
        enabled INTEGER DEFAULT 0,
        last_run_at REAL DEFAULT 0,
        next_run_at REAL DEFAULT 0,
        next_reason TEXT DEFAULT '',
        last_status TEXT DEFAULT '',
        last_result_json TEXT DEFAULT '{}',
        created_at REAL,
        updated_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_regression_due "
                 "ON regression_watches(enabled, next_run_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_regression_project "
                 "ON regression_watches(project_id)")
    conn.execute("""CREATE TABLE IF NOT EXISTS metric_defs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id INTEGER NOT NULL DEFAULT 0,
        experiment_id INTEGER NOT NULL DEFAULT 0,
        name TEXT NOT NULL,
        aliases_json TEXT DEFAULT '[]',
        unit TEXT DEFAULT '',
        direction TEXT DEFAULT '',
        agg TEXT DEFAULT '',
        decimals INTEGER DEFAULT 0,
        description TEXT DEFAULT '',
        created_at REAL,
        updated_at REAL,
        UNIQUE(project_id, experiment_id, name)
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_metric_defs_project "
                 "ON metric_defs(project_id)")
    conn.execute("""CREATE TABLE IF NOT EXISTS eval_tasks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL DEFAULT 1,
        project_id INTEGER DEFAULT 0,
        experiment_id INTEGER NOT NULL,
        title TEXT NOT NULL,
        rubric_json TEXT DEFAULT '[]',
        blind INTEGER DEFAULT 1,
        status TEXT DEFAULT 'open',
        created_at REAL,
        closed_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_eval_tasks_exp "
                 "ON eval_tasks(experiment_id, status)")
    conn.execute("""CREATE TABLE IF NOT EXISTS eval_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id INTEGER NOT NULL,
        run_id INTEGER DEFAULT 0,
        payload TEXT DEFAULT '',
        arm TEXT DEFAULT '',
        position INTEGER DEFAULT 0,
        created_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_eval_items_task "
                 "ON eval_items(task_id, position)")
    conn.execute("""CREATE TABLE IF NOT EXISTS eval_assignments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        item_id INTEGER NOT NULL,
        rater_id INTEGER NOT NULL,
        status TEXT DEFAULT 'pending',
        assigned_at REAL,
        submitted_at REAL,
        UNIQUE(item_id, rater_id)
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_eval_assign_rater "
                 "ON eval_assignments(rater_id, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_eval_assign_item "
                 "ON eval_assignments(item_id)")
    conn.execute("""CREATE TABLE IF NOT EXISTS eval_ratings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        assignment_id INTEGER NOT NULL UNIQUE,
        scores_json TEXT DEFAULT '{}',
        comment TEXT DEFAULT '',
        submitted_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_eval_ratings_sub "
                 "ON eval_ratings(submitted_at)")
    conn.commit()


def _migrate_to_v27(conn):
    """v27：自适应参数搜索（第十九版 G1）。

    - run_batches 增加 space_json / objective_json / pruner_json / max_trials /
      seed / best_trial_id / stop_reason，kind='hpo' 时才使用；
    - hpo_trials 一行一个 trial：参数、状态（pending/running/finished/pruned/
      failed/cancelled）、目标值、剪枝原因、对应 run 与时间。
    全部为增量列 / 新表，不回填；老批次 kind='matrix'，行为不变。
    """
    for table, col, ddl in (
        ("run_batches", "space_json", "TEXT DEFAULT ''"),
        ("run_batches", "objective_json", "TEXT DEFAULT '{}'"),
        ("run_batches", "pruner_json", "TEXT DEFAULT '{}'"),
        ("run_batches", "max_trials", "INTEGER DEFAULT 0"),
        ("run_batches", "seed", "INTEGER DEFAULT 0"),
        ("run_batches", "best_trial_id", "INTEGER DEFAULT 0"),
        ("run_batches", "stop_reason", "TEXT DEFAULT ''"),
    ):
        if col not in _columns(conn, table):
            conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, ddl))
    conn.execute("""CREATE TABLE IF NOT EXISTS hpo_trials (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        batch_id INTEGER NOT NULL,
        experiment_id INTEGER NOT NULL,
        trial_index INTEGER NOT NULL,
        params_json TEXT DEFAULT '{}',
        state TEXT DEFAULT 'pending',
        run_id INTEGER DEFAULT 0,
        objective_value REAL,
        reason TEXT DEFAULT '',
        started_at REAL DEFAULT 0,
        finished_at REAL DEFAULT 0,
        created_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_hpo_trials_batch "
                 "ON hpo_trials(batch_id, trial_index)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_hpo_trials_run "
                 "ON hpo_trials(run_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_hpo_trials_state "
                 "ON hpo_trials(batch_id, state)")
    conn.commit()


def _migrate_to_v28(conn):
    """v28：数据重叠与泄漏检查（第十九版 G2）。

    - dataset_files：按需生成的文件级清单，一行一个文件（rel_path / size /
      mtime / sha256 / sampled）。只读检查，不改数据本身；
    - project_datasets.manifest_at / manifest_meta_json：清单生成时间与来源
      （主机、文件数、是否截断），回答「这份清单是什么时候、在哪台机器扫的」；
    - projects.dataset_strict：严格模式下把跨 split 重复当阻塞项。
    """
    for table, col, ddl in (
        ("project_datasets", "manifest_at", "REAL DEFAULT 0"),
        ("project_datasets", "manifest_meta_json", "TEXT DEFAULT '{}'"),
        ("projects", "dataset_strict", "INTEGER DEFAULT 0"),
    ):
        if col not in _columns(conn, table):
            conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, ddl))
    conn.execute("""CREATE TABLE IF NOT EXISTS dataset_files (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        dataset_id INTEGER NOT NULL,
        project_id INTEGER NOT NULL DEFAULT 0,
        rel_path TEXT NOT NULL,
        size INTEGER DEFAULT 0,
        mtime REAL DEFAULT 0,
        sha256 TEXT DEFAULT '',
        sampled INTEGER DEFAULT 0,
        created_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_dataset_files_ds "
                 "ON dataset_files(dataset_id, rel_path)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_dataset_files_hash "
                 "ON dataset_files(dataset_id, sha256)")
    conn.commit()


def _migrate_to_v29(conn):
    """v29：文献卡片与引用闭环（第十九版 G3）。

    - refs：搜到 / 手工录入的论文元数据与 BibTeX，DOI 去重；
    - experiment_refs：实验与文献的关联（来源 / 相关工作 / 基线）。
    只存元数据，不抓全文、不解析 PDF。
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS refs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id INTEGER NOT NULL,
        title TEXT NOT NULL,
        authors TEXT DEFAULT '',
        year INTEGER DEFAULT 0,
        venue TEXT DEFAULT '',
        venue_tier TEXT DEFAULT '',
        doi TEXT DEFAULT '',
        url TEXT DEFAULT '',
        abstract TEXT DEFAULT '',
        bibtex TEXT DEFAULT '',
        tags TEXT DEFAULT '',
        added_by INTEGER DEFAULT 0,
        created_at REAL,
        updated_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_refs_project ON refs(project_id, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_refs_doi ON refs(project_id, doi)")
    conn.execute("""CREATE TABLE IF NOT EXISTS experiment_refs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        experiment_id INTEGER NOT NULL,
        ref_id INTEGER NOT NULL,
        relation TEXT DEFAULT 'source',
        created_at REAL,
        UNIQUE(experiment_id, ref_id)
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_experiment_refs_exp "
                 "ON experiment_refs(experiment_id)")
    conn.commit()


def _migrate_to_v30(conn):
    """v30：实验迭代器（第十九版 G4）。

    - iteration_plans：目标（指标 / 阈值 / 最大轮次 / 预算）、是否自动、状态与
      停止原因；
    - iteration_rounds：每一轮的建议（参数、证据、为什么）、决定（执行 / 跳过 /
      停止）、对应批次 / run 与花费。
    默认人工确认：只有点了执行才建批次。
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS iteration_plans (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        experiment_id INTEGER NOT NULL,
        project_id INTEGER NOT NULL DEFAULT 0,
        user_id INTEGER NOT NULL DEFAULT 0,
        metric TEXT DEFAULT '',
        direction TEXT DEFAULT 'higher',
        target REAL,
        max_rounds INTEGER DEFAULT 3,
        budget_limit REAL DEFAULT 0,
        auto INTEGER DEFAULT 0,
        status TEXT DEFAULT 'active',
        current_round INTEGER DEFAULT 0,
        stop_reason TEXT DEFAULT '',
        created_at REAL,
        updated_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_iteration_plans_exp "
                 "ON iteration_plans(experiment_id, status)")
    conn.execute("""CREATE TABLE IF NOT EXISTS iteration_rounds (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        plan_id INTEGER NOT NULL,
        round_index INTEGER NOT NULL,
        status TEXT DEFAULT 'suggested',
        suggestion_json TEXT DEFAULT '{}',
        evidence_json TEXT DEFAULT '{}',
        batch_id INTEGER DEFAULT 0,
        run_id INTEGER DEFAULT 0,
        decision TEXT DEFAULT '',
        decision_by INTEGER DEFAULT 0,
        note TEXT DEFAULT '',
        cost REAL DEFAULT 0,
        created_at REAL,
        finished_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_iteration_rounds_plan "
                 "ON iteration_rounds(plan_id, round_index)")
    conn.commit()


def _migrate_to_v31(conn):
    """v31：队列优先级与运行时间窗（第十九版 G6）。

    run_queue 增加 priority（-1 低 / 0 普通 / 1 高）、not_before（最早开始时间）、
    deadline（可选期限）与 window_json（原始时间窗，便于界面解释「等窗口」）。
    默认值 (0, 0) 时排序与旧行为等价，仍是先到先得。
    """
    for table, col, ddl in (
        ("run_queue", "priority", "INTEGER DEFAULT 0"),
        ("run_queue", "not_before", "REAL DEFAULT 0"),
        ("run_queue", "deadline", "REAL DEFAULT 0"),
        ("run_queue", "window_json", "TEXT DEFAULT ''"),
    ):
        if col not in _columns(conn, table):
            conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, ddl))
    conn.execute("CREATE INDEX IF NOT EXISTS idx_run_queue_ready "
                 "ON run_queue(state, priority, id)")
    conn.commit()


def _migrate_to_v32(conn):
    """v32：研究想法池（第二十版 H1）。

    research_ideas 是「还没决定做不做」的项目级想法；和 experiment_drafts
    （一人一份、建完即清）与 conclusions（跑完后的沉淀）都不是一回事。
    idea_refs 直接复用 G3 的 refs，不另造文献实体；relation 只记语义。
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS research_ideas (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL DEFAULT 1,
        project_id INTEGER NOT NULL,
        title TEXT NOT NULL,
        pitch TEXT DEFAULT '',
        detail TEXT DEFAULT '',
        source TEXT DEFAULT '',
        tags TEXT DEFAULT '',
        status TEXT DEFAULT 'inbox',        -- inbox | evaluating | promoted | dropped
        novelty INTEGER,                    -- 1-5，人工打分，可为空
        feasibility INTEGER,
        data_ready INTEGER,
        cost_level INTEGER,
        decision_note TEXT DEFAULT '',
        promoted_experiment_id INTEGER DEFAULT 0,
        created_at REAL,
        updated_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ideas_project "
                 "ON research_ideas(project_id, status, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ideas_user ON research_ideas(user_id)")
    conn.execute("""CREATE TABLE IF NOT EXISTS idea_refs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        idea_id INTEGER NOT NULL,
        ref_id INTEGER NOT NULL,
        relation TEXT DEFAULT 'related',    -- source | related | contrast
        created_at REAL,
        UNIQUE(idea_id, ref_id)
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_idea_refs_idea ON idea_refs(idea_id)")
    conn.commit()


def _migrate_to_v33(conn):
    """v33：数据集同步任务（第二十版 H2）。

    只记「本机 ↔ SSH 执行机」的搬运：方向、两端路径、进度、清单与结果。
    文件本身仍在磁盘上，这里只存元数据与校验结论。
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS data_transfers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL DEFAULT 1,
        project_id INTEGER NOT NULL DEFAULT 0,
        dataset_id INTEGER DEFAULT 0,
        direction TEXT DEFAULT 'push',      -- push（本机→执行机）| pull（执行机→本机）
        source_host_id INTEGER DEFAULT 0,   -- 0 = 本机
        target_host_id INTEGER DEFAULT 0,   -- 0 = 本机
        source_path TEXT DEFAULT '',
        target_path TEXT DEFAULT '',
        state TEXT DEFAULT 'queued',        -- queued|running|verifying|done|failed|cancelled
        files_total INTEGER DEFAULT 0,
        files_done INTEGER DEFAULT 0,
        bytes_total INTEGER DEFAULT 0,
        bytes_done INTEGER DEFAULT 0,
        manifest_json TEXT DEFAULT '',
        verify_json TEXT DEFAULT '',
        error TEXT DEFAULT '',
        created_at REAL,
        started_at REAL,
        finished_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_transfers_project "
                 "ON data_transfers(project_id, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_transfers_user ON data_transfers(user_id)")
    conn.commit()


def _migrate_to_v34(conn):
    """v34：开跑前试跑（第二十版 H3）。

    purpose 区分 full / smoke；smoke_json 存试跑结论、失败项与日志摘要。
    老 run 全部按 full 处理（列默认值即可），不需要回填。
    projects.require_smoke 是项目级「正式运行前必须试跑」，默认关。
    """
    for table, col, ddl in (
        ("runs", "purpose", "TEXT DEFAULT 'full'"),
        ("runs", "smoke_json", "TEXT DEFAULT ''"),
        ("projects", "require_smoke", "INTEGER DEFAULT 0"),
        ("run_queue", "purpose", "TEXT DEFAULT 'full'"),
    ):
        if col not in _columns(conn, table):
            conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, ddl))
    conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_purpose "
                 "ON runs(experiment_id, purpose, status)")
    conn.commit()


def _migrate_to_v35(conn):
    """v35：运行进度预测（第二十版 H4）。

    eta_json 存最近一次区间估计与依据；deadline_at 是「最晚跑完时间」
    （与 run_queue.deadline 的「最晚开始时间」语义不同）；
    eta_notified_json 记录每类提醒是否已发，保证同一 run 每类只提醒一次。
    projects.eta_alerts 是项目级提醒开关（默认开；关掉只停止提醒，不停止计算）。
    """
    for table, col, ddl in (
        ("runs", "eta_json", "TEXT DEFAULT ''"),
        ("runs", "deadline_at", "REAL DEFAULT 0"),
        ("runs", "eta_notified_json", "TEXT DEFAULT ''"),
        ("projects", "eta_alerts", "INTEGER DEFAULT 1"),
    ):
        if col not in _columns(conn, table):
            conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, ddl))
    conn.commit()


def _migrate_to_v36(conn):
    """v36：检查点登记（第二十版 H5）。

    只存元数据与哈希，权重文件仍留在执行机；(run_id, path) 唯一，
    重复扫描只更新，不产生重复行。
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS checkpoint_meta (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL DEFAULT 1,
        project_id INTEGER NOT NULL DEFAULT 0,
        experiment_id INTEGER NOT NULL DEFAULT 0,
        run_id INTEGER NOT NULL DEFAULT 0,
        artifact_id INTEGER DEFAULT 0,
        path TEXT DEFAULT '',
        name TEXT DEFAULT '',
        step REAL,
        epoch REAL,
        metric_name TEXT DEFAULT '',
        metric_value REAL,
        role TEXT DEFAULT '',               -- best | last | regular
        source TEXT DEFAULT 'name',         -- name | log | manual
        note TEXT DEFAULT '',
        size INTEGER DEFAULT 0,
        sha256 TEXT DEFAULT '',
        stale INTEGER DEFAULT 0,            -- 远端文件不存在 / 大小变化
        created_at REAL,
        updated_at REAL,
        UNIQUE(run_id, path)
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ckpt_exp "
                 "ON checkpoint_meta(experiment_id, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ckpt_run ON checkpoint_meta(run_id)")
    conn.commit()


def _migrate_to_v37(conn):
    """v37：多种子重复（第二十版 H6）。

    复用 run_batches.kind='replication'：source_run_id 记复制哪个 run 的配置，
    n 是重复次数（默认 3、上限 9），seed_policy 是 random / fixed_list。
    runs.replicate_of_run_id 把同一组的 run 串到源 run 上。
    """
    for col, ddl in (("source_run_id", "INTEGER DEFAULT 0"),
                     ("n", "INTEGER DEFAULT 0"),
                     ("seed_policy", "TEXT DEFAULT 'random'"),
                     ("summary_json", "TEXT DEFAULT ''")):
        if col not in _columns(conn, "run_batches"):
            conn.execute("ALTER TABLE run_batches ADD COLUMN %s %s" % (col, ddl))
    if "replicate_of_run_id" not in _columns(conn, "runs"):
        conn.execute("ALTER TABLE runs ADD COLUMN replicate_of_run_id INTEGER DEFAULT 0")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_replicate "
                 "ON runs(replicate_of_run_id)")
    conn.commit()


def _migrate_to_v38(conn):
    """v38：文件助手合并问答与任务。

    agent_tasks 补 context（派任务时的当前文件等现场，只存路径不含正文）
    与 model（对话里选的模型，重排时继续沿用），规划不再丢上下文。
    """
    for col, ddl in (("context", "TEXT DEFAULT ''"),
                     ("model", "TEXT DEFAULT ''")):
        if col not in _columns(conn, "agent_tasks"):
            conn.execute("ALTER TABLE agent_tasks ADD COLUMN %s %s" % (col, ddl))
    conn.commit()


def _migrate_to_v39(conn):
    """v39：消融批次（第二十二版 J3）。

    run_batches.variants_json 存消融配置（base / variants / seeds），
    runs.ablation_json 记这个 run 对应的变体名与相对基线角色。
    两列均可空，旧批次与旧 run 行为不变。
    """
    for table, col, ddl in (
        ("run_batches", "variants_json", "TEXT DEFAULT ''"),
        ("runs", "ablation_json", "TEXT DEFAULT ''"),
    ):
        if col not in _columns(conn, table):
            conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, ddl))
    conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_ablation ON runs(ablation_json)")
    conn.commit()


def _migrate_to_v40(conn):
    """v40：错误分析台（第二十二版 J2）。

    error_reviews 记一次预测文件分析（来源 / 列映射 / 抽样过滤 / 总数错误数），
    error_cases 存逐行样本、自由标签、备注与复核状态。全部新增表，不动原产物。
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS error_reviews (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL DEFAULT 1,
        project_id INTEGER NOT NULL DEFAULT 0,
        experiment_id INTEGER NOT NULL,
        run_id INTEGER DEFAULT 0,
        artifact_id INTEGER DEFAULT 0,
        source_name TEXT DEFAULT '',
        source_kind TEXT DEFAULT '',       -- artifact | upload
        source_path TEXT DEFAULT '',
        columns_json TEXT DEFAULT '{}',
        total INTEGER DEFAULT 0,
        wrong INTEGER DEFAULT 0,
        filter_json TEXT DEFAULT '{}',
        attach_report INTEGER DEFAULT 0,   -- 勾选后才进入实验报告「错误分析」小节
        attach_paper_kit INTEGER DEFAULT 0, -- 勾选后才进入论文素材包
        created_by INTEGER DEFAULT 0,
        created_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_error_reviews_exp "
                 "ON error_reviews(experiment_id, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_error_reviews_run "
                 "ON error_reviews(run_id)")
    conn.execute("""CREATE TABLE IF NOT EXISTS error_cases (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        review_id INTEGER NOT NULL,
        row_no INTEGER DEFAULT 0,
        sample_id TEXT DEFAULT '',
        text TEXT DEFAULT '',
        label TEXT DEFAULT '',
        prediction TEXT DEFAULT '',
        score REAL,
        is_wrong INTEGER DEFAULT 0,
        tags_json TEXT DEFAULT '[]',
        note TEXT DEFAULT '',
        status TEXT DEFAULT 'new',         -- new | reviewed | fixed | wontfix
        created_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_error_cases_review "
                 "ON error_cases(review_id, row_no)")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_error_cases_no "
                 "ON error_cases(review_id, row_no)")
    conn.commit()


def _migrate_to_v41(conn):
    """v41：文献雷达（第二十二版 J1）。

    ref_watches 保存项目级检索条件，ref_feed_items 是新命中队列；
    候选不自动收藏，人工点「收藏 / 转想法 / 忽略」才落 refs 或 ideas。
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS ref_watches (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL DEFAULT 0,
        name TEXT DEFAULT '',
        query TEXT NOT NULL,
        authors TEXT DEFAULT '',
        year_from INTEGER DEFAULT 0,
        interval TEXT DEFAULT 'weekly',    -- daily | weekly
        enabled INTEGER DEFAULT 1,
        baseline_done INTEGER DEFAULT 0,
        seen_json TEXT DEFAULT '[]',
        last_run_at REAL DEFAULT 0,
        last_success_at REAL DEFAULT 0,
        last_error TEXT DEFAULT '',
        created_at REAL,
        updated_at REAL
    )""")
    if "last_success_at" not in _columns(conn, "ref_watches"):
        conn.execute("ALTER TABLE ref_watches ADD COLUMN last_success_at REAL DEFAULT 0")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ref_watches_project "
                 "ON ref_watches(project_id, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ref_watches_enabled "
                 "ON ref_watches(enabled, last_run_at)")
    conn.execute("""CREATE TABLE IF NOT EXISTS ref_feed_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        watch_id INTEGER NOT NULL,
        project_id INTEGER NOT NULL,
        ref_key TEXT NOT NULL,
        title TEXT DEFAULT '',
        authors TEXT DEFAULT '',
        year INTEGER DEFAULT 0,
        venue TEXT DEFAULT '',
        venue_tier TEXT DEFAULT '',
        url TEXT DEFAULT '',
        doi TEXT DEFAULT '',
        arxiv_id TEXT DEFAULT '',
        abstract TEXT DEFAULT '',
        source TEXT DEFAULT '',
        status TEXT DEFAULT 'new',         -- new | saved | ignored
        created_at REAL,
        UNIQUE(watch_id, ref_key)
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ref_feed_project "
                 "ON ref_feed_items(project_id, status, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ref_feed_watch "
                 "ON ref_feed_items(watch_id, id)")
    conn.commit()


def _migrate_to_v42(conn):
    """v42：算力账（第二十二版 J5）。

    gpu_samples 增加功率与功率上限（可空，旧数据为空不算能耗），
    gpu_samples_daily 增加按天能耗汇总 energy_wh（可空，旧聚合不补造）。
    """
    for table, col, ddl in (
        ("gpu_samples", "power_w", "REAL"),
        ("gpu_samples", "power_limit_w", "REAL"),
        ("gpu_samples_daily", "energy_wh", "REAL"),
    ):
        if col not in _columns(conn, table):
            conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, ddl))
    conn.commit()


def _migrate_to_v43(conn):
    """v43：组会汇报可编辑（第22版 J4 延伸）。

    present_decks 按 user_id + kind + target_id 保存某个用户对固定模版演示的
    个性化修改（标题与可编辑内容块 JSON）。其他人的查看 / 导出不受影响。
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS present_decks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        kind TEXT NOT NULL,                -- experiment | project
        target_id INTEGER NOT NULL,
        data_json TEXT DEFAULT '{}',
        updated_at REAL,
        UNIQUE(user_id, kind, target_id)
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_present_decks_target "
                 "ON present_decks(kind, target_id, user_id)")
    conn.commit()


_MIGRATIONS = {2: _migrate_to_v2, 3: _migrate_to_v3, 4: _migrate_to_v4,
               5: _migrate_to_v5, 6: _migrate_to_v6, 7: _migrate_to_v7,
               8: _migrate_to_v8, 9: _migrate_to_v9, 10: _migrate_to_v10,
               11: _migrate_to_v11, 12: _migrate_to_v12, 13: _migrate_to_v13,
               14: _migrate_to_v14, 15: _migrate_to_v15, 16: _migrate_to_v16,
               17: _migrate_to_v17, 18: _migrate_to_v18, 19: _migrate_to_v19,
               20: _migrate_to_v20, 21: _migrate_to_v21, 22: _migrate_to_v22,
               23: _migrate_to_v23, 24: _migrate_to_v24, 25: _migrate_to_v25,
               26: _migrate_to_v26, 27: _migrate_to_v27,
               28: _migrate_to_v28, 29: _migrate_to_v29,
               30: _migrate_to_v30, 31: _migrate_to_v31,
               32: _migrate_to_v32, 33: _migrate_to_v33,
               34: _migrate_to_v34, 35: _migrate_to_v35,
               36: _migrate_to_v36, 37: _migrate_to_v37,
               38: _migrate_to_v38, 39: _migrate_to_v39,
               40: _migrate_to_v40, 41: _migrate_to_v41,
               42: _migrate_to_v42, 43: _migrate_to_v43}


def _pre_migration_snapshot(conn):
    """迁移前给库文件留一份快照；迁移中途失败时用它原地回滚。

    迁移函数内部各自 commit，SQLite 无法跨 commit 回滚，所以改成文件级快照。
    非 SQLite 文件型库直接跳过（返回空串），失败时只能靠备份恢复。
    """
    src = getattr(config, "DB_PATH", "")
    if not src or not os.path.exists(src):
        return ""
    dst = "%s.pre-v%s" % (src, migrations.version_of(conn))
    try:
        tmp = sqlite3.connect(dst)
        try:
            conn.backup(tmp)
            try:
                # 快照只用来整体回拷，不需要 WAL；转成单文件模式，
                # 否则每份快照旁边都拖着 -wal/-shm，体积与清理逻辑都变复杂
                tmp.execute("PRAGMA journal_mode=DELETE")
            except Exception:
                pass
        finally:
            tmp.close()
        _prune_old_snapshots()
        return dst
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "schema 迁移前快照失败，将继续迁移：%s", exc)
        return ""


def _prune_old_snapshots():
    """只留最近 3 份迁移前快照（坑 6：快照堆积没人清）。

    每份是整库大小，升级几次就能占掉几个 GB；清理前把文件名和体积写进日志，
    避免用户看到「快照怎么没了」。
    """
    try:
        from core.storage import maintenance
        for item in maintenance.prune_snapshots():
            logging.getLogger(__name__).info(
                "清理旧迁移快照 %s（%.1f MB，v%s）",
                item["name"], item["bytes"] / 1048576.0, item["version"])
    except Exception as exc:
        logging.getLogger(__name__).warning("清理旧迁移快照失败：%s", exc)


def _restore_snapshot(conn, path):
    """用迁移前快照覆盖当前库文件；返回是否恢复成功。"""
    src = getattr(config, "DB_PATH", "")
    if not path or not src or not os.path.exists(path):
        return False
    try:
        conn.close()
    except Exception:
        pass
    try:
        tmp_conn = getattr(_local, "conn", None)
        if tmp_conn is not None:
            _local.conn = None
    except Exception:
        pass
    try:
        # 库是 WAL 模式：不删残留的 -wal/-shm，覆盖回主文件后会与新日志冲突
        for suffix in ("-wal", "-shm"):
            leftover = src + suffix
            if os.path.exists(leftover):
                try:
                    os.remove(leftover)
                except OSError:
                    pass
        shutil.copyfile(path, src)
        return True
    except Exception as exc:
        logging.getLogger(__name__).error("恢复迁移前快照失败：%s", exc)
        return False


def restore_snapshot_file(path):
    """用快照文件覆盖当前库（M6 的 `rekit snapshot restore`）。

    覆盖前先给当前库留一份 `app.db.before-restore-<时间>`——
    用户点「恢复」往往是慌了神，这一步是唯一还能后悔的机会。
    """
    if not path or not os.path.exists(path):
        raise FileNotFoundError("快照文件不存在：%s" % path)
    with open(path, "rb") as f:
        head = f.read(16)
    if head != b"SQLite format 3\x00":
        raise ValueError("不是 SQLite 数据库文件：%s" % path)

    conn = get_conn()
    before = ""
    if os.path.exists(config.DB_PATH):
        before = "%s.before-restore-%s" % (config.DB_PATH, time.strftime("%Y%m%d-%H%M%S"))
        try:
            dst = sqlite3.connect(before)
            try:
                conn.backup(dst)
            finally:
                dst.close()
        except Exception as exc:
            logging.getLogger(__name__).warning("恢复前的当前库快照失败：%s", exc)
            before = ""
    if not _restore_snapshot(conn, path):
        raise RuntimeError("恢复快照失败：%s" % path)
    return {"db_path": config.DB_PATH, "before": before,
            "version": migrations.version_of(get_conn())}


def init_db():
    """建表 + 按版本执行迁移（T17：已是最新版本则不做任何探测）。

    迁移中途失败会回滚到迁移前的库文件快照，不会留下半迁移库。
    """
    conn = get_conn()
    # M6 版本护栏：必须放在任何写操作之前。executescript(SCHEMA) 虽然全是
    # IF NOT EXISTS，但它们会改写库文件头/页，验收要求「拒绝启动时库 sha256 不变」。
    version = migrations.version_of(conn)
    if version > migrations.CURRENT_VERSION:
        raise migrations.SchemaTooNew(version, migrations.CURRENT_VERSION)
    conn.executescript(SCHEMA)
    conn.commit()
    version = migrations.version_of(conn)
    if version < migrations.CURRENT_VERSION:
        snap = _pre_migration_snapshot(conn)
        try:
            for v in range(version + 1, migrations.CURRENT_VERSION + 1):
                fn = _MIGRATIONS.get(v)
                if fn:
                    fn(conn)
                    conn.commit()
            migrations.set_version(conn, migrations.CURRENT_VERSION)
            conn.commit()
        except Exception:
            restored = _restore_snapshot(conn, snap)
            logging.getLogger(__name__).error(
                "schema 迁移 v%s -> v%s 失败，%s", version, migrations.CURRENT_VERSION,
                "已回滚到迁移前快照" if restored else "快照不可用，请用备份恢复",
                exc_info=True)
            raise
        logging.getLogger(__name__).info(
            "schema migrated: v%s -> v%s", version, migrations.CURRENT_VERSION)
    # A1/A5/A6 的结构是幂等的：老开发库即便版本号已到位，也补上后加的表与列
    _migrate_to_v17(conn)
    _migrate_to_v18(conn)
    _migrate_to_v19(conn)
    _migrate_to_v20(conn)
    _migrate_to_v21(conn)
    _migrate_to_v24(conn)
    _migrate_to_v26(conn)
    _migrate_to_v27(conn)
    _migrate_to_v28(conn)
    _migrate_to_v29(conn)
    _migrate_to_v30(conn)
    _migrate_to_v31(conn)
    _migrate_to_v32(conn)
    _migrate_to_v33(conn)
    _migrate_to_v34(conn)
    _migrate_to_v35(conn)
    _migrate_to_v36(conn)
    _migrate_to_v37(conn)
    _migrate_to_v38(conn)
    _migrate_to_v39(conn)
    _migrate_to_v40(conn)
    _migrate_to_v41(conn)
    _migrate_to_v42(conn)
    _migrate_to_v43(conn)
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
                  (SELECT COUNT(*) FROM experiments e WHERE e.project_id=p.id
                     AND COALESCE(e.deleted_at,0)=0) AS exp_count,
                  (SELECT COUNT(*) FROM project_members pm2
                     WHERE pm2.project_id=p.id) AS member_count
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


def create_project_invite(pid, role="viewer", hours=72, max_uses=0, uid=None,
                          invitee_id=0):
    """生成邀请。invitee_id>0 表示定向邀请：只有本人能用，防转发滥用。"""
    role = str(role or "viewer").strip().lower()
    if role not in INVITE_ROLES:
        return None
    if not role_allows(get_project_role(pid, uid), "manage"):
        return None
    token = secrets.token_urlsafe(24)
    t = now()
    iid = ex("""INSERT INTO project_invites
        (project_id,token,role,created_by,expires_at,max_uses,used_count,status,
         invitee_id,created_at,updated_at)
        VALUES(?,?,?,?,?,?,0,'active',?,?,?)""",
        (int(pid), token, role, _uid(uid),
         t + float(hours or 72) * 3600, int(max_uses or 0),
         int(invitee_id or 0), t, t))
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
    invitee = int(inv.get("invitee_id") or 0)
    if invitee and invitee != u:
        return {"status": "wrong_invitee", "project_id": pid}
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
                  uid=actor, project_id=pid)
    else:
        add_audit(0, "project", "拒绝加入申请",
                  {"project_id": int(pid), "user_id": row["user_id"]}, uid=actor,
                  project_id=pid)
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
    ex("DELETE FROM project_tasks WHERE project_id=?", (pid,))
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


def admin_stats_write(day=None):
    """写一行当日累计快照（幂等覆盖），供看板 KPI 卡算「较昨日」。

    只存累计量：今日新增、活跃人数这类区间量本来就按天算，存了也没意义。
    后台线程每天 0 点调一次；没有线程时由 admin_overview() 兜底补写当天这一行。
    """
    from datetime import datetime as _dt
    day = day or _dt.now().strftime("%Y-%m-%d")
    row = q1("""SELECT (SELECT COUNT(*) FROM users) AS users,
                       (SELECT COUNT(*) FROM projects WHERE COALESCE(archived,0)=0) AS projects,
                       (SELECT COUNT(*) FROM experiments WHERE COALESCE(deleted_at,0)=0) AS experiments,
                       (SELECT COUNT(*) FROM runs) AS runs,
                       (SELECT COUNT(*) FROM runs WHERE status='running') AS runs_running,
                       (SELECT COALESCE(SUM(total_tokens),0) FROM usage_log) AS tokens,
                       (SELECT COALESCE(SUM(cost),0) FROM usage_log) AS cost""") or {}
    # 全程累计卡时 / 花费：快照之间相减才有意义，不能用区间口径
    gpu = gpu_cost_rows(days=36500)
    ts = now()
    rec = {
        "day": day,
        "users": int(row.get("users") or 0),
        "projects": int(row.get("projects") or 0),
        "experiments": int(row.get("experiments") or 0),
        "runs": int(row.get("runs") or 0),
        "runs_running": int(row.get("runs_running") or 0),
        "tokens": int(row.get("tokens") or 0),
        "cost": round(float(row.get("cost") or 0), 4),
        "gpu_cost": round(sum(x["cost"] for x in gpu), 4),
        "gpu_hours": round(sum(x["gpu_hours"] for x in gpu), 3),
        "created_at": ts,
    }
    ex("""INSERT INTO admin_stats_daily(day,users,projects,experiments,runs,runs_running,
                 tokens,cost,gpu_cost,gpu_hours,created_at)
          VALUES(?,?,?,?,?,?,?,?,?,?,?)
          ON CONFLICT(day) DO UPDATE SET users=excluded.users, projects=excluded.projects,
              experiments=excluded.experiments, runs=excluded.runs,
              runs_running=excluded.runs_running, tokens=excluded.tokens, cost=excluded.cost,
              gpu_cost=excluded.gpu_cost, gpu_hours=excluded.gpu_hours""",
       (rec["day"], rec["users"], rec["projects"], rec["experiments"], rec["runs"],
        rec["runs_running"], rec["tokens"], rec["cost"], rec["gpu_cost"], rec["gpu_hours"], ts))
    return rec


def admin_stats_compare():
    """今日与上一条快照的累计量差值。

    快照缺失（首次部署 / 昨天没开机）时 delta 为空，前端不显示环比——
    宁可不显示，也不显示「+∞」或「--」。
    """
    from datetime import datetime as _dt
    today = _dt.now().strftime("%Y-%m-%d")
    rows = [dict(r) for r in q("SELECT * FROM admin_stats_daily ORDER BY day DESC LIMIT 2")]
    out = {"today": today, "prev_day": "", "delta": {}}
    cur = rows[0] if rows and rows[0]["day"] == today else None
    prev = (rows[1] if cur and len(rows) > 1 else None) if cur else (rows[0] if rows else None)
    if not (cur and prev):
        return out
    for k in ("users", "projects", "experiments", "runs", "tokens", "gpu_cost", "gpu_hours"):
        try:
            out["delta"][k] = round(float(cur.get(k) or 0) - float(prev.get(k) or 0), 3)
        except Exception:
            continue
    out["prev_day"] = prev["day"]
    return out


def _admin_alerts(week_ago):
    """O2 卡点三件套：僵尸 run / 队列积压超 1 小时 / 近 7 天连续失败且没跑通过。

    僵尸阈值 90 秒与 monitor 的 stale_running_runs 默认值保持一致；
    `stopped` / `cancelled` 不算失败，与成功率口径一致（只有 failed 进 failed 分支）。
    """
    ts_now = now()
    stale = [dict(r) for r in q("""
        SELECT r.id, r.experiment_id, r.host_id, r.user_id, r.status,
               r.started_at, r.heartbeat_at,
               COALESCE(e.title,'?') AS exp_title,
               COALESCE(u.username,'?') AS username,
               COALESCE(h.name,'?') AS host_name
        FROM runs r
        LEFT JOIN experiments e ON e.id=r.experiment_id
        LEFT JOIN users u ON u.id=r.user_id
        LEFT JOIN hosts h ON h.id=r.host_id
        WHERE r.status IN ('running','setup','uploading')
          AND COALESCE(r.heartbeat_at, r.started_at, 0) < ?
        ORDER BY COALESCE(r.heartbeat_at, r.started_at, 0)""", (ts_now - 90,))]
    queue = [dict(r) for r in q("""
        SELECT q.id, q.experiment_id, q.user_id, q.state, q.error, q.created_at,
               COALESCE(e.title,'?') AS exp_title,
               COALESCE(u.username,'?') AS username
        FROM run_queue q
        LEFT JOIN experiments e ON e.id=q.experiment_id
        LEFT JOIN users u ON u.id=q.user_id
        WHERE q.state='queued' AND COALESCE(q.created_at,0) < ?
        ORDER BY q.created_at""", (ts_now - 3600,))]
    failing = [dict(r) for r in q("""
        SELECT r.experiment_id,
               COALESCE(e.title,'?') AS exp_title,
               COALESCE(u.username,'?') AS username,
               COUNT(*) AS failed
        FROM runs r
        LEFT JOIN experiments e ON e.id=r.experiment_id
        LEFT JOIN users u ON u.id=r.user_id
        WHERE r.status='failed' AND COALESCE(r.started_at,0)>=?
        GROUP BY r.experiment_id
        HAVING COUNT(*)>=3
           AND NOT EXISTS (SELECT 1 FROM runs x WHERE x.experiment_id=r.experiment_id
                             AND x.status='finished' AND COALESCE(x.started_at,0)>=?)
        ORDER BY failed DESC LIMIT 8""", (week_ago, week_ago))]
    return {"stale": stale, "queue": queue, "failing": failing,
            "count": len(stale) + len(queue) + len(failing)}


def _admin_retention(people, week_ago, today0):
    """O3 留存：DAU/WAU/MAU、连续活跃天数、激活用时、沉睡名单、30 天活跃矩阵。

    DAU/WAU/MAU 各用一条独立 SQL 数人，口径与 totals.active_week 完全一致；
    活跃矩阵只用来算连续天数与热力图，不参与计数——避免两套口径互相打架。
    """
    from datetime import datetime as _dt, timedelta as _td
    ts_now = now()
    month_ago = ts_now - 30 * 86400
    union = """FROM (
        SELECT user_id, COALESCE(started_at,0) AS t FROM runs
        UNION ALL SELECT user_id, COALESCE(ts,0) FROM usage_log
        UNION ALL SELECT user_id, COALESCE(ts,0) FROM audit_log) x
        WHERE t>=? AND user_id IN (SELECT id FROM users)"""
    dau = int((q1("SELECT COUNT(DISTINCT user_id) AS n " + union, (today0,)) or {}).get("n") or 0)
    wau = int((q1("SELECT COUNT(DISTINCT user_id) AS n " + union, (week_ago,)) or {}).get("n") or 0)
    mau = int((q1("SELECT COUNT(DISTINCT user_id) AS n " + union, (month_ago,)) or {}).get("n") or 0)

    by_day = {}
    for r in q("""SELECT user_id AS uid,
                         date(COALESCE(started_at,0),'unixepoch','localtime') AS d
                  FROM runs WHERE COALESCE(started_at,0)>=?
                  UNION
                  SELECT user_id, date(COALESCE(ts,0),'unixepoch','localtime')
                  FROM usage_log WHERE COALESCE(ts,0)>=?
                  UNION
                  SELECT user_id, date(COALESCE(ts,0),'unixepoch','localtime')
                  FROM audit_log WHERE COALESCE(ts,0)>=?""",
                (month_ago, month_ago, month_ago)):
        if r["uid"]:
            by_day.setdefault(int(r["uid"]), set()).add(r["d"])

    first = {int(r["uid"]): float(r["first_at"] or 0)
             for r in q("""SELECT user_id AS uid, MIN(COALESCE(started_at,0)) AS first_at
                           FROM runs GROUP BY 1""") if r["uid"]}
    today = _dt.now().date()
    activated = 0
    for uid, p in people.items():
        ds = by_day.get(uid, set())
        n, d = 0, today
        while d.strftime("%Y-%m-%d") in ds:      # 连续活跃：今天没有动作就是 0
            n += 1
            d -= _td(days=1)
        p["streak"] = n
        p["active_days"] = len(ds)
        fr = first.get(uid) or 0.0
        hours = None
        if fr > 0:
            ca = float(p.get("created_at") or 0)
            hours = max(0.0, (fr - ca) / 3600) if ca else 0.0
            if hours > 7 * 24:
                hours = None                     # 注册一周后才跑起来，不算「激活」
        p["activate_hours"] = round(hours, 1) if hours is not None else None
        if hours is not None:
            activated += 1

    total = len(people) or 1
    sleeping = sorted(
        [p for p in people.values()
         if p.get("last_active")
         and (ts_now - float(p["last_active"])) > 30 * 86400
         and (ts_now - float(p.get("created_at") or 0)) > 7 * 86400],
        key=lambda x: x["last_active"])
    heat_days = [(_dt.now().date() - _td(days=i)).strftime("%Y-%m-%d")
                 for i in range(29, -1, -1)]
    heat = [{"uid": p["id"], "username": p["username"],
             "cells": [1 if d in by_day.get(p["id"], ()) else 0 for d in heat_days]}
            for p in sorted(people.values(),
                            key=lambda x: (-x.get("active_days", 0), x["id"]))[:12]]
    return {"dau": dau, "wau": wau, "mau": mau, "activated": activated,
            "activation_rate": round(activated / total, 3),
            "sleeping": sleeping, "heat": {"days": heat_days, "rows": heat}}


def _admin_failures(since):
    """O4 失败归因：signature Top5（含后续跑通率）、finished run 时长中位数、失败最多的实验。

    「后续跑通」用窗口函数取同一实验的下一条 run，比回抄 failure_knowledge 更直接，
    也不会因为知识库按 project 过滤而漏掉「项目外」的失败。
    `json_valid` 兜住损坏的 diagnosis_json，避免一条脏数据把整个看板打成 500。
    """
    rows = [dict(r) for r in q("""
        WITH seq AS (
            SELECT r.id, r.experiment_id, r.user_id, r.status,
                   COALESCE(r.started_at,0) AS started_at,
                   CASE WHEN json_valid(r.diagnosis_json)
                        THEN json_extract(r.diagnosis_json,'$.signature') END AS sig,
                   LEAD(r.status) OVER (PARTITION BY r.experiment_id ORDER BY r.id) AS next_status
            FROM runs r)
        SELECT COALESCE(NULLIF(TRIM(sig),''),'(未分类)') AS sig,
               COUNT(*) AS n,
               COUNT(DISTINCT user_id) AS users,
               SUM(CASE WHEN next_status='finished' THEN 1 ELSE 0 END) AS fixed,
               MAX(started_at) AS last_at
        FROM seq WHERE status IN ('failed','lost')
        GROUP BY 1 ORDER BY n DESC""")]
    top = []
    for r in rows[:5]:
        n = int(r["n"] or 0)
        fixed = int(r["fixed"] or 0)
        top.append({"sig": r["sig"], "n": n, "users": int(r["users"] or 0),
                    "fixed": fixed, "rate": round(fixed / n, 3) if n else 0.0,
                    "last_at": r["last_at"] or 0})
    durs = sorted(float(r["finished_at"]) - float(r["started_at"]) for r in q("""
        SELECT started_at, finished_at FROM runs
        WHERE status='finished' AND COALESCE(finished_at,0) > COALESCE(started_at,0)
          AND COALESCE(started_at,0)>=?""", (since,)))
    return {
        "top": top,
        "total": sum(int(r["n"] or 0) for r in rows),
        "median_hours": round(durs[len(durs) // 2] / 3600, 2) if durs else 0.0,
        "by_exp": [dict(r) for r in q("""
            SELECT r.experiment_id, COALESCE(e.title,'?') AS exp_title,
                   COALESCE(u.username,'?') AS username, COUNT(*) AS failed
            FROM runs r
            LEFT JOIN experiments e ON e.id=r.experiment_id
            LEFT JOIN users u ON u.id=r.user_id
            WHERE r.status='failed' AND COALESCE(r.started_at,0)>=?
            GROUP BY r.experiment_id ORDER BY failed DESC LIMIT 3""", (since,))],
    }


def _admin_produce(since, week_ago):
    """O5 协作与产出：结论 / 附议 / 复核 / 复现 / 分享 / 留言 的累计与近 7 天新增。

    30 天折线只用「结论新增 / 复核完成 / 复现尝试」三条：分享访问只有累计
    `share_links.views`，没有逐次访问记录（审计里几乎不写），画不出时间线。
    """
    c = q1("""SELECT COUNT(*) AS n,
                     SUM(CASE WHEN COALESCE(created_at,0)>=? THEN 1 ELSE 0 END) AS week
              FROM conclusions""", (week_ago,)) or {}
    e = q1("SELECT COUNT(*) AS n FROM conclusion_endorsements") or {}
    reviews = {str(r["status"]): int(r["n"]) for r in q(
        "SELECT status, COUNT(*) AS n FROM review_requests GROUP BY 1")}
    rp = q1("""SELECT COUNT(*) AS n,
                      SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END) AS ok
               FROM repro_attempts""") or {}
    sh = q1("""SELECT COUNT(*) AS n, COALESCE(SUM(views),0) AS views,
                      SUM(CASE WHEN COALESCE(password_hash,'')='' AND expires_at IS NULL
                               THEN 1 ELSE 0 END) AS open
               FROM share_links
               WHERE COALESCE(revoked,0)=0 AND (expires_at IS NULL OR expires_at>?)""",
            (now(),)) or {}
    msgs = q1("SELECT COUNT(*) AS n FROM project_messages") or {}
    trend = [dict(r) for r in q("""
        SELECT d, SUM(c) AS conclusions, SUM(v) AS reviews, SUM(r) AS repro FROM (
            SELECT date(COALESCE(created_at,0),'unixepoch','localtime') AS d,
                   1 AS c, 0 AS v, 0 AS r
              FROM conclusions WHERE COALESCE(created_at,0)>=?
            UNION ALL
            SELECT date(COALESCE(done_at,0),'unixepoch','localtime'), 0, 1, 0
              FROM review_requests WHERE status='done' AND COALESCE(done_at,0)>=?
            UNION ALL
            SELECT date(COALESCE(created_at,0),'unixepoch','localtime'), 0, 0, 1
              FROM repro_attempts WHERE COALESCE(created_at,0)>=?)
        GROUP BY d ORDER BY d""", (since, since, since))]
    return {
        "conclusions": int(c.get("n") or 0),
        "conclusions_week": int(c.get("week") or 0),
        "endorsements": int(e.get("n") or 0),
        "reviews": reviews,
        "repro": {"n": int(rp.get("n") or 0), "ok": int(rp.get("ok") or 0)},
        "shares": {"active": int(sh.get("n") or 0), "views": int(sh.get("views") or 0),
                   "open": int(sh.get("open") or 0)},
        "messages": int(msgs.get("n") or 0),
        "trend": trend,
    }


def _admin_security(since, people):
    """O6 安全概览：审计动作 Top10、最近的改密记录、活跃分享、长期未登录。

    「活跃分享」只算未撤销、未过期；其中密码和过期时间都没有的单独标出来——
    这类链接等于「有 token 就能看」，是真正需要催的。
    """
    ts_now = now()
    actions = [dict(r) for r in q("""
        SELECT action, COUNT(*) AS n FROM audit_log
        WHERE COALESCE(ts,0)>=? GROUP BY 1 ORDER BY n DESC LIMIT 10""", (since,))]
    resets = []
    for r in q("""SELECT a.ts, a.user_id, a.detail_json,
                         COALESCE(ua.username,'?') AS actor
                  FROM audit_log a LEFT JOIN users ua ON ua.id=a.user_id
                  WHERE a.action='重置用户密码' ORDER BY a.ts DESC LIMIT 10"""):
        try:
            detail = json.loads(r["detail_json"] or "{}")
        except Exception:
            detail = {}
        resets.append({"ts": r["ts"] or 0, "actor": r["actor"],
                       "target": str(detail.get("target") or "?")})
    open_links = [dict(r) for r in q("""
        SELECT s.id, s.user_id, s.views, s.created_at,
               COALESCE(u.username,'?') AS username,
               COALESCE(e.title,'?') AS exp_title
        FROM share_links s
        LEFT JOIN users u ON u.id=s.user_id
        LEFT JOIN experiments e ON e.id=s.experiment_id
        WHERE COALESCE(s.revoked,0)=0 AND (s.expires_at IS NULL OR s.expires_at>?)
          AND COALESCE(s.password_hash,'')=''
        ORDER BY s.views DESC, s.created_at DESC LIMIT 10""", (ts_now,))]
    dormant = sorted(
        [p for p in people.values()
         if float(p.get("last_login") or 0) and (ts_now - float(p["last_login"])) > 90 * 86400],
        key=lambda x: x["last_login"])
    return {"actions": actions, "events": sum(int(a["n"] or 0) for a in actions),
            "resets": resets, "open_links": open_links, "dormant": dormant}


def _admin_ai():
    """O7 AI 用量细分：按 stage 的花费/次数、model×stage 矩阵、Agent 与 Kaka 用量。

    「主要用途」在 Python 侧按 token 取每个 model 的最大 stage，省得前端再排一遍。
    """
    by_stage = [dict(r) for r in q("""
        SELECT COALESCE(NULLIF(TRIM(stage),''),'(未标注)') AS stage,
               COUNT(*) AS calls, COALESCE(SUM(total_tokens),0) AS tokens,
               COALESCE(SUM(cost),0) AS cost
        FROM usage_log GROUP BY 1 ORDER BY tokens DESC""")]
    matrix = [dict(r) for r in q("""
        SELECT COALESCE(NULLIF(TRIM(model),''),'(未标注)') AS model,
               COALESCE(NULLIF(TRIM(stage),''),'(未标注)') AS stage,
               COUNT(*) AS calls, COALESCE(SUM(total_tokens),0) AS tokens
        FROM usage_log GROUP BY 1,2 ORDER BY tokens DESC""")]
    main = {}
    for r in matrix:
        cur = main.get(r["model"])
        if cur is None or r["tokens"] > cur["tokens"]:
            main[r["model"]] = {"stage": r["stage"], "tokens": r["tokens"]}
    ag = q1("""SELECT COUNT(*) AS n,
                      SUM(CASE WHEN status='done' THEN 1 ELSE 0 END) AS done,
                      SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed,
                      AVG(CASE WHEN status='done' THEN steps_total END) AS steps,
                      AVG(CASE WHEN COALESCE(finished_at,0)>COALESCE(created_at,0)
                               THEN finished_at-created_at END) AS secs
               FROM agent_tasks""") or {}
    kk = q1("""SELECT (SELECT COUNT(*) FROM kaka_conversations) AS convs,
                      (SELECT COUNT(*) FROM kaka_messages) AS msgs""") or {}
    return {
        "by_stage": by_stage, "matrix": matrix, "main": main,
        "agent": {"n": int(ag.get("n") or 0), "done": int(ag.get("done") or 0),
                  "failed": int(ag.get("failed") or 0),
                  "steps": round(float(ag.get("steps") or 0), 1),
                  "minutes": round(float(ag.get("secs") or 0) / 60, 1)},
        "kaka": {"convs": int(kk.get("convs") or 0), "msgs": int(kk.get("msgs") or 0)},
    }


def admin_overview(days=14):
    """运营看板：全平台使用情况（管理员专用，故意不做账号隔离）。

    返回 totals（全局计数）、users（每人的项目 / 实验 / run / 结论 / token 花费 /
    最后活跃）、trend（近 days 天每日 run 与新增用户）。
    """
    from datetime import datetime as _datetime

    days = max(7, min(90, int(days or 14)))
    ts_now = now()
    since = ts_now - days * 86400
    week_ago = ts_now - 7 * 86400
    # 今天 0 点（本地时区）："今日新增"按自然日算，避免滚动 24 小时对不上直觉
    today0 = _datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    row = q1("""
        SELECT (SELECT COUNT(*) FROM users) AS users,
               (SELECT COUNT(*) FROM users WHERE role='admin') AS admins,
               (SELECT COUNT(*) FROM projects WHERE COALESCE(archived,0)=0) AS projects,
               (SELECT COUNT(*) FROM experiments WHERE COALESCE(deleted_at,0)=0) AS experiments,
               (SELECT COUNT(*) FROM runs) AS runs,
               (SELECT COUNT(*) FROM runs WHERE status='running') AS runs_running,
               (SELECT COUNT(*) FROM runs WHERE status='finished') AS runs_finished,
               (SELECT COUNT(*) FROM runs WHERE status='failed') AS runs_failed,
               (SELECT COUNT(*) FROM runs WHERE COALESCE(started_at,0)>=?) AS runs_today,
               (SELECT COUNT(*) FROM runs WHERE COALESCE(started_at,0)>=?) AS runs_week,
               (SELECT COUNT(*) FROM experiments WHERE COALESCE(created_at,0)>=?
                  AND COALESCE(deleted_at,0)=0) AS exps_week,
               (SELECT COUNT(*) FROM conclusions) AS conclusions,
               (SELECT COUNT(*) FROM usage_log) AS llm_calls,
               (SELECT COALESCE(SUM(total_tokens),0) FROM usage_log) AS tokens,
               (SELECT COALESCE(SUM(cost),0) FROM usage_log) AS cost,
               (SELECT COUNT(*) FROM audit_log WHERE COALESCE(ts,0)>=?) AS audit_week,
               (SELECT COUNT(*) FROM dm_messages WHERE COALESCE(recalled,0)=0) AS dms
        """, (today0, week_ago, week_ago, week_ago))
    totals = dict(row) if row else {}

    act = q1("""
        SELECT COUNT(*) AS n FROM (
            SELECT user_id FROM runs WHERE COALESCE(started_at,0)>=?
            UNION SELECT user_id FROM usage_log WHERE COALESCE(ts,0)>=?
            UNION SELECT user_id FROM audit_log WHERE COALESCE(ts,0)>=?
        ) t WHERE t.user_id IN (SELECT id FROM users)""", (week_ago, week_ago, week_ago))
    totals["active_week"] = dict(act)["n"] if act else 0

    people = {}
    for r in q("SELECT id,username,role,email,created_at,last_login FROM users ORDER BY id"):
        d = dict(r)
        d.update(projects=0, shared_projects=0, experiments=0, runs=0, runs_running=0,
                 runs_finished=0, runs_failed=0, conclusions=0, tokens=0, cost=0,
                 llm_calls=0, last_active=0, hosts=0, models=[], main_model="",
                 gpu_cost=0.0, gpu_hours=0.0, llm_cost=0.0)
        people[d["id"]] = d

    for r in q("""SELECT owner_id AS uid, COUNT(*) AS n FROM projects
                  WHERE COALESCE(archived,0)=0 GROUP BY 1"""):
        if r["uid"] in people:
            people[r["uid"]]["projects"] = r["n"]
    for r in q("SELECT user_id AS uid, COUNT(*) AS n FROM project_members GROUP BY 1"):
        if r["uid"] in people:
            people[r["uid"]]["shared_projects"] = r["n"]
    for r in q("""SELECT user_id AS uid, COUNT(*) AS n FROM experiments
                  WHERE COALESCE(deleted_at,0)=0 GROUP BY 1"""):
        if r["uid"] in people:
            people[r["uid"]]["experiments"] = r["n"]
    for r in q("""SELECT user_id AS uid, COUNT(*) AS n,
                         SUM(CASE WHEN status='running' THEN 1 ELSE 0 END) AS running,
                         SUM(CASE WHEN status='finished' THEN 1 ELSE 0 END) AS finished,
                         SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed,
                         MAX(COALESCE(started_at,0)) AS last_at
                  FROM runs GROUP BY 1"""):
        d = people.get(r["uid"])
        if d:
            d["runs"] = r["n"]
            d["runs_running"] = r["running"] or 0
            d["runs_finished"] = r["finished"] or 0
            d["runs_failed"] = r["failed"] or 0
            d["last_active"] = max(d["last_active"], r["last_at"] or 0)
    for r in q("SELECT user_id AS uid, COUNT(*) AS n FROM conclusions GROUP BY 1"):
        if r["uid"] in people:
            people[r["uid"]]["conclusions"] = r["n"]
    for r in q("""SELECT user_id AS uid, COUNT(*) AS calls,
                         COALESCE(SUM(total_tokens),0) AS tokens,
                         COALESCE(SUM(cost),0) AS cost,
                         MAX(COALESCE(ts,0)) AS last_at
                  FROM usage_log GROUP BY 1"""):
        d = people.get(r["uid"])
        if d:
            d["llm_calls"] = r["calls"]
            d["tokens"] = r["tokens"]
            d["cost"] = r["cost"]
            d["last_active"] = max(d["last_active"], r["last_at"] or 0)

    # 每人用过的模型：调用次数排前的是「主要模型」
    for r in q("""SELECT user_id AS uid,
                         COALESCE(NULLIF(TRIM(model),''),'(未标注)') AS model,
                         COUNT(*) AS calls,
                         COALESCE(SUM(total_tokens),0) AS tokens
                  FROM usage_log GROUP BY 1,2 ORDER BY calls DESC"""):
        d = people.get(r["uid"])
        if not d:
            continue
        d["models"].append({"model": r["model"], "calls": r["calls"], "tokens": r["tokens"]})
        if not d["main_model"]:      # 分组按调用数降序，第一次出现的就是主要模型
            d["main_model"] = r["model"]

    # 全局模型统计（累计口径：和 KPI 的 token / 成本一致，不随区间切换变化）
    models = [dict(r) for r in q("""
        SELECT COALESCE(NULLIF(TRIM(model),''),'(未标注)') AS model,
               COUNT(*) AS calls,
               COALESCE(SUM(total_tokens),0) AS tokens,
               COALESCE(SUM(cost),0) AS cost,
               COUNT(DISTINCT user_id) AS users,
               COALESCE(MAX(ts),0) AS last_at
        FROM usage_log GROUP BY 1 ORDER BY calls DESC, tokens DESC""")]

    # 服务器：只回用量与地址，密码 / 私钥路径一律不查出来
    servers = []
    for r in q("""
        SELECT h.id, h.user_id, h.name, h.host, h.port, h.username, h.gpu,
               h.gpu_price_per_hour, h.created_at,
               (SELECT COUNT(*) FROM runs x WHERE x.host_id=h.id) AS runs,
               (SELECT COUNT(*) FROM runs x WHERE x.host_id=h.id AND x.status='running') AS running,
               (SELECT COUNT(DISTINCT x.experiment_id) FROM runs x WHERE x.host_id=h.id) AS experiments,
               (SELECT COALESCE(MAX(x.started_at),0) FROM runs x WHERE x.host_id=h.id) AS last_run,
               (SELECT x.status FROM runs x WHERE x.host_id=h.id
                  ORDER BY COALESCE(x.started_at,0) DESC LIMIT 1) AS last_status,
               (SELECT COALESCE(MAX(s.created_at),0) FROM env_snapshots s WHERE s.host_id=h.id) AS last_snapshot,
               (SELECT COALESCE(MAX(COALESCE(t.used_at, t.expires_at)),0) FROM terminal_tickets t
                  WHERE t.host_id=h.id) AS last_terminal
        FROM hosts h ORDER BY h.user_id, h.id"""):
        d = dict(r)
        owner = people.get(d["user_id"])
        d["owner"] = owner["username"] if owner else "?"
        d["gpu"] = 1 if d.get("gpu") else 0
        d["last_seen"] = max(d["last_run"] or 0, d["last_snapshot"] or 0, d["last_terminal"] or 0)
        d["never_used"] = 1 if (not d["runs"] and not d["last_snapshot"] and not d["last_terminal"]) else 0
        servers.append(d)
        if owner:
            owner["hosts"] += 1

    totals["hosts"] = len(servers)
    totals["hosts_in_use"] = sum(1 for s in servers if s["running"])
    totals["hosts_week"] = sum(1 for s in servers if s["last_seen"] >= week_ago)
    totals["hosts_never"] = sum(1 for s in servers if s["never_used"])

    # F14 成本总账：GPU 卡时 × 主机单价 + LLM 花费（区间口径，与趋势一致）
    gpu_rows = gpu_cost_rows(days=days)
    gpu_hours_total = sum(x["gpu_hours"] for x in gpu_rows)
    gpu_cost_total = sum(x["cost"] for x in gpu_rows)
    billable_hours = sum(x["gpu_hours"] for x in gpu_rows if x["billable"])
    estimated_hours = sum(x["gpu_hours"] for x in gpu_rows if x["estimated"])

    llm_row = q1("""SELECT COUNT(*) AS calls, COALESCE(SUM(total_tokens),0) AS tokens,
                           COALESCE(SUM(cost),0) AS cost
                    FROM usage_log WHERE COALESCE(ts,0)>=?""", (since,))
    llm_calls_rng = int(llm_row["calls"]) if llm_row else 0
    llm_tokens_rng = int(llm_row["tokens"] or 0) if llm_row else 0
    llm_cost_rng = float(llm_row["cost"] or 0) if llm_row else 0.0

    llm_by_user = {}
    for r in q("""SELECT user_id AS uid, COALESCE(SUM(cost),0) AS c
                  FROM usage_log WHERE COALESCE(ts,0)>=? GROUP BY 1""", (since,)):
        llm_by_user[r["uid"]] = float(r["c"] or 0)

    gpu_by_user, gpu_by_host = {}, {}
    for x in gpu_rows:
        u = gpu_by_user.setdefault(x["user_id"], {"gpu": 0.0, "gpu_hours": 0.0})
        u["gpu"] += x["cost"]
        u["gpu_hours"] += x["gpu_hours"]
        h = gpu_by_host.setdefault(x["host_id"], {
            "host_id": x["host_id"],
            "name": x["host_name"] or ("未绑定主机" if not x["host_id"] else "?"),
            "price": x["price"], "gpu": 0.0, "gpu_hours": 0.0, "runs": 0})
        h["gpu"] += x["cost"]
        h["gpu_hours"] += x["gpu_hours"]
        h["runs"] += 1

    cost_by_user = []
    for uid, d in gpu_by_user.items():
        llm = llm_by_user.get(uid, 0.0)
        p = people.get(uid) or {}
        cost_by_user.append({
            "uid": uid, "username": p.get("username") or "?",
            "gpu": round(d["gpu"], 4), "llm": round(llm, 4),
            "total": round(d["gpu"] + llm, 4),
            "gpu_hours": round(d["gpu_hours"], 3),
        })
    cost_by_user.sort(key=lambda x: -x["total"])

    unpriced = {x["host_id"] for x in gpu_rows
                if not x["billable"] and x["gpu_hours"] > 0 and x["host_id"]}
    cost = {
        "gpu": round(gpu_cost_total, 4),
        "llm": round(llm_cost_rng, 4),
        "total": round(gpu_cost_total + llm_cost_rng, 4),
        "gpu_hours": round(gpu_hours_total, 3),
        "billable_hours": round(billable_hours, 3),
        "billable_ratio": round(billable_hours / gpu_hours_total, 3) if gpu_hours_total else 0.0,
        "unpriced_hosts": len(unpriced),
        "estimated_hours": round(estimated_hours, 3),
        "llm_calls": llm_calls_rng,
        "llm_tokens": llm_tokens_rng,
        "by_user": cost_by_user,
        "by_host": sorted(gpu_by_host.values(), key=lambda x: -x["gpu_hours"]),
    }

    for s in servers:
        bh = gpu_by_host.get(s["id"])
        s["gpu_hours"] = round(bh["gpu_hours"], 3) if bh else 0.0
        s["gpu_cost"] = round(bh["gpu"], 4) if bh else 0.0

    for uid, d in gpu_by_user.items():
        p = people.get(uid)
        if p:
            p["gpu_cost"] = round(d["gpu"], 4)
            p["gpu_hours"] = round(d["gpu_hours"], 3)
    for uid, c in llm_by_user.items():
        p = people.get(uid)
        if p:
            p["llm_cost"] = round(c, 4)

    for d in people.values():
        d["last_active"] = max(d["last_active"], d.get("last_login") or 0)
    users = sorted(people.values(), key=lambda x: (-x["last_active"], x["id"]))

    trend = [dict(r) for r in q("""
        SELECT d, SUM(r) AS runs, SUM(u) AS new_users FROM (
            SELECT date(COALESCE(started_at,0),'unixepoch','localtime') AS d, 1 AS r, 0 AS u
              FROM runs WHERE COALESCE(started_at,0)>=?
            UNION ALL
            SELECT date(COALESCE(created_at,0),'unixepoch','localtime') AS d, 0 AS r, 1 AS u
              FROM users WHERE COALESCE(created_at,0)>=?
        ) GROUP BY d ORDER BY d""", (since, since))]

    # O2–O7：卡点 / 留存 / 失败归因 / 产出入 / 安全 / AI 细分
    alerts = _admin_alerts(week_ago)
    retention = _admin_retention(people, week_ago, today0)
    failures = _admin_failures(since)
    produce = _admin_produce(since, week_ago)
    security = _admin_security(since, people)
    ai = _admin_ai()

    # O10：服务器利用率按「单卡口径」——近 N 天卡时 / (N×24)。
    # 多卡机器会超过 100%，这里不裁剪：超出反而一眼能看出「多卡并行在跑」。
    for s in servers:
        s["util"] = round(s["gpu_hours"] / max(1.0, days * 24), 3)

    # O8：今天还没快照就补一行（后台线程没跑也有环比），再与上一条快照相减
    today_str = _datetime.now().strftime("%Y-%m-%d")
    try:
        if not q1("SELECT 1 FROM admin_stats_daily WHERE day=?", (today_str,)):
            admin_stats_write(today_str)
        compare = admin_stats_compare()
    except Exception:
        compare = {"today": today_str, "prev_day": "", "delta": {}}

    return {"generated_at": ts_now, "days": days, "since": since,
            "totals": totals, "users": users, "trend": trend,
            "servers": servers, "models": models, "cost": cost,
            "alerts": alerts, "retention": retention, "failures": failures,
            "produce": produce, "security": security, "ai": ai,
            "compare": compare, "today": today_str}


def add_user(username, password_hash, role="member", email=""):
    email = str(email or "").strip().lower()
    uid = ex(
        "INSERT INTO users(username,password_hash,role,email,created_at) VALUES(?,?,?,?,?)",
        (username, password_hash, role, email, now()))
    ensure_personal_project(uid)
    ensure_local_host(uid)          # 新用户默认就有「本机」可选，不必先配 SSH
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
        ex("DELETE FROM project_tasks WHERE project_id=?", (pid,))
        ex("DELETE FROM project_members WHERE project_id=?", (pid,))
    ex("DELETE FROM project_tasks WHERE assignee_id=? OR created_by=?", (uid, uid))
    ex("DELETE FROM projects WHERE owner_id=?", (uid,))
    ex("DELETE FROM project_members WHERE user_id=?", (uid,))
    ex("DELETE FROM users WHERE id=?", (uid,))
    import shutil as _sh
    _sh.rmtree(os.path.join(config.USERS_DIR, str(uid)), ignore_errors=True)
    return exp_ids


# ---------- hosts ----------
_HOST_PUBLIC_COLS = ("id", "user_id", "name", "host", "port", "username", "auth_type",
                     "workdir", "python_bin", "gpu", "gpu_price_per_hour", "kind",
                     "scheduler", "slurm_json", "created_at")

# 本机执行：hosts 里每个用户固定一条 kind='local' 的记录，跑在部署本应用这台机器上
LOCAL_HOST_NAME = "本机（这台服务器）"


def local_workdir(uid=None):
    """本机执行的运行目录：放在 data/ 下，按用户分目录，随项目一起备份、也方便清理。

    按用户隔离是安全底线：本机共享一个目录的话，谁都能在文件浏览器里
    看到别人的运行目录（代码 / 日志 / 模型文件）。
    """
    return os.path.join(config.DATA_DIR, "local-runs", "u%d" % _uid(uid))


def _local_username():
    return (os.environ.get("USER") or os.environ.get("LOGNAME")
            or os.environ.get("USERNAME") or "local")


def _has_nvidia_smi():
    try:
        return bool(shutil.which("nvidia-smi"))
    except Exception:
        return False


def _insert_local_host(conn, uid):
    """插入一条本机主机记录（迁移里也要用，所以走原生 conn）。"""
    import sys
    cur = conn.execute(
        """INSERT INTO hosts(user_id,name,host,port,username,auth_type,password,key_path,
                             workdir,python_bin,gpu,gpu_price_per_hour,kind,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (int(uid), LOCAL_HOST_NAME, "127.0.0.1", 0, _local_username(), "none", "", "",
         local_workdir(uid), sys.executable or "python3",
         1 if _has_nvidia_smi() else 0, 0.0, "local", now()))
    return cur.lastrowid


def ensure_local_host(uid=None):
    """确保当前用户有本机记录，返回其 id（幂等）。"""
    u = _uid(uid)
    row = q1("SELECT id FROM hosts WHERE user_id=? AND kind='local' ORDER BY id LIMIT 1", (u,))
    if row:
        return row["id"]
    conn = get_conn()
    hid = _insert_local_host(conn, u)
    conn.commit()
    return hid


def is_local_host(host):
    """host 可以是 id、行 dict 或 None。"""
    if host is None:
        return False
    if isinstance(host, int):
        row = q1("SELECT kind FROM hosts WHERE id=?", (host,))
        return bool(row and (row.get("kind") or "ssh") == "local")
    return (host.get("kind") or "ssh") == "local"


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
        """INSERT INTO hosts(user_id,name,host,port,username,auth_type,password,key_path,
                             workdir,python_bin,gpu,gpu_price_per_hour,scheduler,
                             slurm_json,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (_uid(uid), d["name"], d["host"], int(d.get("port") or 22), d["username"],
         d.get("auth_type", "password"), crypto.encrypt(d.get("password", "")),
         crypto.encrypt(d.get("key_path", "")),
         d.get("workdir", "~/research-runs"), d.get("python_bin", "python3"),
         int(d.get("gpu", 0)), price,
         "slurm" if str(d.get("scheduler") or "").lower() == "slurm" else "none",
         json.dumps(d.get("slurm") or d.get("slurm_json") or {}, ensure_ascii=False),
         now()))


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
    """删主机；本机记录不允许删（它不是用户配的，删了实验就没法本地跑）。"""
    row = q1("SELECT kind FROM hosts WHERE id=? AND user_id=?", (hid, _uid(uid)))
    if row and (row.get("kind") or "ssh") == "local":
        return False
    ex("DELETE FROM hosts WHERE id=? AND user_id=?", (hid, _uid(uid)))
    return True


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


def update_host(hid, d, uid=None):
    """R6：就地修改服务器配置，不用删了重建。

    - 密码 / 私钥路径留空表示「不修改」，只加密写入非空值；
    - `auth_type` 切换时清掉另一种凭据，避免旧密码或旧私钥残留；
    - 本机（kind='local'）不是用户添加的，不允许编辑。
    返回是否更新成功（主机不存在 / 不属于该用户 / 本机时为 False）。
    """
    u = _uid(uid)
    row = q1("SELECT * FROM hosts WHERE id=? AND user_id=?", (int(hid), u))
    if not row or (row.get("kind") or "ssh") == "local":
        return False
    fields = {}
    for key in ("name", "host", "username", "workdir", "python_bin"):
        if key in d:
            fields[key] = str(d.get(key) or "").strip()
    if "port" in d:
        try:
            fields["port"] = int(d.get("port") or 22)
        except (TypeError, ValueError):
            fields["port"] = int(row.get("port") or 22)
    if "auth_type" in d:
        fields["auth_type"] = d.get("auth_type") if d.get("auth_type") in ("password", "key") \
            else (row.get("auth_type") or "password")
    if "gpu" in d:
        fields["gpu"] = 1 if str(d.get("gpu")).lower() in ("1", "true", "yes") else 0
    if "gpu_price_per_hour" in d:
        try:
            price = float(d.get("gpu_price_per_hour") or 0)
        except (TypeError, ValueError):
            price = float(row.get("gpu_price_per_hour") or 0)
        fields["gpu_price_per_hour"] = max(0.0, price)
    if "scheduler" in d:
        fields["scheduler"] = "slurm" if str(d.get("scheduler") or "").lower() == "slurm" else "none"
    if "slurm" in d or "slurm_json" in d:
        raw = d.get("slurm") if "slurm" in d else d.get("slurm_json")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw or "{}")
            except Exception:
                raw = {}
        fields["slurm_json"] = json.dumps(raw if isinstance(raw, dict) else {},
                                          ensure_ascii=False)
    password = str(d.get("password") or "")
    if password:
        fields["password"] = crypto.encrypt(password)
    key_path = str(d.get("key_path") or "")
    if key_path:
        fields["key_path"] = crypto.encrypt(key_path)
    # 认证方式切换后，另一种凭据不再有意义，清掉最稳妥
    auth_type = fields.get("auth_type") or row.get("auth_type") or "password"
    if auth_type == "key":
        fields["password"] = ""
    else:
        fields["key_path"] = ""
    if not fields:
        return True
    cols = ", ".join(f"{k}=?" for k in fields)
    ex(f"UPDATE hosts SET {cols} WHERE id=? AND user_id=?",
       list(fields.values()) + [int(hid), u])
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


# R1：首页 / API 列表只取模板与接口实际用到的列，不再 SELECT e.*。
# `innovation` / `plan_json` / `code_json` 只参与搜索 WHERE，不进入列表结果。
_EXP_LIST_COLS = (
    "e.id, e.user_id, e.project_id, e.title, e.status, e.mode, e.checkpoint, "
    "e.criteria_json, e.criteria_locked, e.criteria_locked_at, e.criteria_history_json, "
    "e.template_id, e.tags, e.archived, e.forked_from_experiment_id, e.forked_from_run_id, "
    "e.guard_json, e.auto_heal, e.exec_target, e.default_host_id, e.download_source, "
    "e.remote_subdir, e.deleted_at, e.deleted_by, e.created_at, e.updated_at"
)

# F1（第二十一版）：列表卡主指标沿用 web/runs.py::_default_objective_metric 的口径——
# 先取 criteria_json 里第一个结构化判据指标，其次 plan_json.metrics 的第一个指标。
# 两处都没有就留空，不拿本次 run 的 metrics_json 第一个指标来猜。
def _experiment_primary_metric(criteria_json, plan_json=""):
    try:
        criteria = json.loads(criteria_json or "{}")
    except (TypeError, ValueError):
        criteria = {}
    if isinstance(criteria, dict):
        for key in ("success", "failure"):
            items = criteria.get(key)
            if not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, dict):
                    name = str(item.get("metric") or "").strip()
                    if name:
                        return name
    try:
        plan = json.loads(plan_json or "{}")
    except (TypeError, ValueError):
        plan = {}
    if isinstance(plan, dict):
        for item in plan.get("metrics") or []:
            name = item.get("name") if isinstance(item, dict) else item
            if name:
                return str(name).strip()
    return ""


def _metric_last_value(metrics_json, metric_name):
    """从 run.metrics_json 取指定指标的 last（兼容旧 value 格式）；取不到返回 None。"""
    if not metric_name:
        return None
    try:
        data = json.loads(metrics_json or "[]")
    except (TypeError, ValueError):
        return None
    if not isinstance(data, list):
        return None
    for item in data:
        if not isinstance(item, dict) or str(item.get("name") or "") != metric_name:
            continue
        value = item.get("last")
        if value is None:
            value = item.get("value")
        if value is None:
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return None


def _experiment_where(uid=None, search="", tags=None, status="", archived=None,
                      project_id=None, include_archived_projects=False):
    """R1：把列表筛选条件抽出来，列表 / 计数 / 首页统计共用一套口径。"""
    u = _uid(uid)
    where, args = [_accessible_exp_sql("e")], [u, u]
    # E5：回收站里的实验不出现在任何列表；项目被软删时其下实验一并隐藏
    where.append("COALESCE(e.deleted_at,0)=0")
    where.append("COALESCE(p.deleted_at,0)=0")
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
        # 「已完成」在库里同时存在 done / finished 两种历史值
        if status in ("done", "finished"):
            where.append("e.status IN ('done','finished')")
        else:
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
    return where, args


def list_experiments(uid=None, search="", tags=None, status="", archived=None,
                     project_id=None, include_archived_projects=False,
                     limit=None, offset=0):
    """列出当前用户拥有的项目实验及通过项目角色可见的协作实验。

    T2：项目角色随主查询一次 JOIN 取回，不再逐行调用 experiment_role()
    （50 个实验原来 ≈150 条 SQL）。limit=None 时不分页，供模板/聚合调用。

    F1（第二十一版）：同一条 SQL 再带出每张卡最近一次「正式」run（purpose 非 smoke）
    的 id / 时间 / 状态 / metrics_json；主指标名在 Python 里按 criteria_json >
    plan_json.metrics 的第一个指标解析（沿用 _default_objective_metric 口径），
    指标值从同一条 SQL 取回的 metrics_json 取。判据缺失时最多再补一条
    「当前页 ids -> plan_json」的批量查询，仍然不产生 N+1。
    """
    u = _uid(uid)
    where, args = _experiment_where(
        uid=u, search=search, tags=tags, status=status, archived=archived,
        project_id=project_id, include_archived_projects=include_archived_projects)
    sql = (f"""SELECT {_EXP_LIST_COLS}, p.name AS project_name,
                       (SELECT COUNT(*) FROM runs r WHERE r.experiment_id=e.id) AS run_count,
                       lr.id AS last_run_id,
                       COALESCE(lr.started_at, lr.finished_at) AS last_run_at,
                       lr.status AS last_run_status,
                       lr.metrics_json AS _last_run_metrics_json,
                       pm.role AS _pm_role, p.owner_id AS _owner_id
                FROM experiments e
                LEFT JOIN projects p ON p.id=e.project_id
                LEFT JOIN runs lr ON lr.id = (
                       SELECT r2.id FROM runs r2
                        WHERE r2.experiment_id=e.id
                          AND COALESCE(r2.purpose,'full')<>'smoke'
                        ORDER BY r2.id DESC LIMIT 1)
                LEFT JOIN project_members pm
                       ON pm.project_id=e.project_id AND pm.user_id=?
                WHERE """ + " AND ".join(where) + " ORDER BY e.id DESC")
    params = [u] + list(args)
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params.extend([max(1, int(limit)), max(0, int(offset or 0))])
    rows = q(sql, tuple(params))
    # 主指标名：判据优先；判据没写指标的，只对当前页缺口的实验补一次方案查询。
    # 不逐实验查询，也不把大字段 plan_json 带进列表结果。
    primary_names = {}
    need_plan = []
    for r in rows:
        if not r["last_run_id"]:
            continue
        name = _experiment_primary_metric(r["criteria_json"])
        primary_names[r["id"]] = name
        if not name:
            need_plan.append(r["id"])
    if need_plan:
        ph = ",".join("?" * len(need_plan))
        for pr in q(f"SELECT id, plan_json FROM experiments WHERE id IN ({ph})",
                    tuple(need_plan)):
            name = _experiment_primary_metric("", pr["plan_json"])
            if name:
                primary_names[int(pr["id"])] = name
    out = []
    for r in rows:
        d = dict(r)
        pm_role = d.pop("_pm_role", None)
        owner_id = d.pop("_owner_id", None)
        raw_metrics = d.pop("_last_run_metrics_json", None)
        if d.get("last_run_id"):
            metric_name = primary_names.get(d["id"], "")
            d["last_metric_name"] = metric_name
            d["last_metric_value"] = _metric_last_value(raw_metrics, metric_name)
        else:
            # 没有正式 run（含只有试跑 / 没有任何 run）时所有最近运行字段留空。
            d["last_metric_name"] = ""
            d["last_metric_value"] = None
        if d.get("project_id"):
            d["project_role"] = pm_role or ("owner" if owner_id == u else "")
        else:
            d["project_role"] = "owner" if d.get("user_id") == u else ""
        out.append(d)
    return out


def count_experiments(uid=None, search="", tags=None, status="", archived=None,
                      project_id=None, include_archived_projects=False):
    """R1：与 list_experiments 同条件的 COUNT(*)，用于「加载更多」的总数。"""
    where, args = _experiment_where(
        uid=uid, search=search, tags=tags, status=status, archived=archived,
        project_id=project_id, include_archived_projects=include_archived_projects)
    row = q1("""SELECT COUNT(*) AS n FROM experiments e
                LEFT JOIN projects p ON p.id=e.project_id
                WHERE """ + " AND ".join(where), tuple(args))
    return int((row or {}).get("n") or 0)


def experiment_home_summary(uid=None, search="", tags=None, status="", archived=None,
                            project_id=None, include_archived_projects=False):
    """R1：首页统计 + 项目组头计数，一条 GROUP BY 查询搞定，不再遍历全量。

    返回 {"total": n, "busy": n, "done": n, "groups": {pid: n}, "statuses": {status: n}}。
    """
    where, args = _experiment_where(
        uid=uid, search=search, tags=tags, status=status, archived=archived,
        project_id=project_id, include_archived_projects=include_archived_projects)
    rows = q("""SELECT e.project_id AS pid, e.status AS status, COUNT(*) AS n
                FROM experiments e
                LEFT JOIN projects p ON p.id=e.project_id
                WHERE """ + " AND ".join(where) + " GROUP BY e.project_id, e.status",
             tuple(args))
    busy_states = ("running", "setup", "uploading", "pending")
    done_states = ("finished", "done")
    total = busy = done = 0
    groups, statuses = {}, {}
    for r in rows:
        n = int(r["n"] or 0)
        total += n
        statuses[r["status"]] = statuses.get(r["status"], 0) + n
        if r["status"] in busy_states:
            busy += n
        if r["status"] in done_states:
            done += n
        key = r["pid"] or 0
        groups[key] = groups.get(key, 0) + n
    return {"total": total, "busy": busy, "done": done,
            "groups": groups, "statuses": statuses}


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
                 WHERE """ + _accessible_exp_sql("e2") + """
                  AND COALESCE(p2.archived,0)=0 AND COALESCE(e2.deleted_at,0)=0)"""
    args = [u, u]
    if kinds:
        sql += " AND a.action IN (%s)" % ",".join("?" * len(kinds))
        args.extend(kinds)
    sql += " ORDER BY a.id DESC LIMIT ?"
    args.append(limit)
    return [dict(r) for r in q(sql, tuple(args))]


def get_experiment(eid, uid=None, include_deleted=False):
    """取单个实验；默认排除回收站里的（E5 软删除），回收站页面显式传 include_deleted。"""
    u = _uid(uid)
    alive = "" if include_deleted else " AND COALESCE(e.deleted_at,0)=0"
    return q1("""SELECT e.* FROM experiments e WHERE e.id=? AND """
              + _accessible_exp_sql("e") + alive, (eid, u, u))


def create_experiment(title, innovation, uid=None, template_id="", project_id=0,
                      exec_target="ssh", default_host_id=0,
                      download_source="", remote_subdir=""):
    u = _uid(uid)
    pid = int(project_id or 0) or ensure_personal_project(u)
    if not role_allows(get_project_role(pid, u), "write"):
        return None
    t = now()
    target = "local" if str(exec_target or "").strip() == "local" else "ssh"
    return ex("""INSERT INTO experiments(user_id,project_id,title,innovation,status,template_id,
                                      exec_target,default_host_id,download_source,remote_subdir,
                                      created_at,updated_at)
                 VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
              (u, pid, title, innovation, "draft", template_id or "",
               target, int(default_host_id or 0), download_source or "",
               remote_subdir or "", t, t))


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


# ---------- 创建草稿：填到一半下次接着填 ----------

_DRAFT_FIELDS = ("project_id", "title", "innovation", "template_id",
                 "template_params_json", "exec_target", "default_host_id",
                 "download_source", "remote_subdir")


def save_experiment_draft(d, uid=None):
    """一人一份草稿：同一用户再次保存时覆盖旧草稿，返回草稿 id。"""
    u = _uid(uid)
    d = d or {}
    vals = {
        "project_id": int(d.get("project_id") or 0),
        "title": str(d.get("title") or "")[:300],
        "innovation": str(d.get("innovation") or "")[:20000],
        "template_id": str(d.get("template_id") or "")[:80],
        "template_params_json": json.dumps(d.get("template_params") or {},
                                           ensure_ascii=False)[:8000],
        "exec_target": "local" if str(d.get("exec_target") or "") == "local" else "ssh",
        "default_host_id": int(d.get("default_host_id") or 0),
        "download_source": str(d.get("download_source") or "")[:40],
        "remote_subdir": str(d.get("remote_subdir") or "")[:500],
    }
    t = now()
    row = q1("SELECT id FROM experiment_drafts WHERE user_id=?", (u,))
    if row:
        sets = ", ".join("%s=?" % k for k in _DRAFT_FIELDS)
        ex("UPDATE experiment_drafts SET %s, updated_at=? WHERE id=?" % sets,
           list(vals.values()) + [t, row["id"]])
        return int(row["id"])
    cols = list(vals.keys())
    return ex("INSERT INTO experiment_drafts(user_id,%s,created_at,updated_at) "
              "VALUES(?%s,?,?)" % (",".join(cols), ",?" * len(cols)),
              [u] + list(vals.values()) + [t, t])


def get_experiment_draft(uid=None):
    u = _uid(uid)
    row = q1("SELECT * FROM experiment_drafts WHERE user_id=?", (u,))
    if not row:
        return None
    try:
        row["template_params"] = json.loads(row.get("template_params_json") or "{}")
    except Exception:
        row["template_params"] = {}
    return row


def delete_experiment_draft(uid=None):
    u = _uid(uid)
    return ex_n("DELETE FROM experiment_drafts WHERE user_id=?", (u,))


# ---------- N1：假设台账 ----------

_HYP_STATUS = ("pending", "supported", "rejected", "inconclusive")


def list_hypotheses(experiment_id, status="", uid=None):
    where, args = ["experiment_id=?"], [int(experiment_id)]
    if status:
        where.append("status=?")
        args.append(str(status))
    return [dict(r) for r in q(
        "SELECT * FROM experiment_hypotheses WHERE " + " AND ".join(where)
        + " ORDER BY id", tuple(args))]


def get_hypothesis(hid, uid=None):
    """取单条假设（带实验归属，供上层做权限判断）。"""
    row = q1("""SELECT h.*, e.project_id, e.criteria_locked FROM experiment_hypotheses h
                JOIN experiments e ON e.id=h.experiment_id
                WHERE h.id=? AND COALESCE(e.deleted_at,0)=0""", (int(hid),))
    return dict(row) if row else None


def add_hypothesis(experiment_id, text, metric="", direction="higher",
                   compare_to="threshold", threshold=None, note="", uid=None):
    text = str(text or "").strip()
    if not text:
        return None
    direction = "lower" if str(direction or "").strip() == "lower" else "higher"
    compare_to = "baseline" if str(compare_to or "").strip() == "baseline" else "threshold"
    try:
        thr = None if threshold in (None, "") else float(threshold)
    except (TypeError, ValueError):
        thr = None
    return ex("""INSERT INTO experiment_hypotheses(experiment_id,text,metric,direction,
                     compare_to,threshold,status,note,created_at)
                 VALUES(?,?,?,?,?,?,?,?,?)""",
              (int(experiment_id), text, str(metric or "").strip(), direction,
               compare_to, thr, "pending", str(note or ""), now()))


def update_hypothesis(hid, uid=None, **fields):
    if not fields:
        return
    allowed = {"text", "metric", "direction", "compare_to", "threshold",
               "status", "decided_by", "decided_at", "note"}
    fields = {k: v for k, v in fields.items() if k in allowed}
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    ex(f"UPDATE experiment_hypotheses SET {cols} WHERE id=?",
       list(fields.values()) + [int(hid)])


def delete_hypothesis(hid, uid=None):
    ex("DELETE FROM experiment_hypotheses WHERE id=?", (int(hid),))


def import_hypotheses(experiment_id, items, uid=None):
    """把模板里的假设（字符串或对象数组）导成台账行；已存在同文本则跳过。"""
    existing = {str(x.get("text") or "") for x in list_hypotheses(experiment_id)}
    added = 0
    for it in (items or []):
        if isinstance(it, dict):
            text = str(it.get("text") or it.get("hypothesis") or "").strip()
            kw = {"metric": it.get("metric") or "",
                  "direction": it.get("direction") or "higher",
                  "compare_to": it.get("compare_to") or "threshold",
                  "threshold": it.get("threshold")}
        else:
            text = str(it or "").strip()
            kw = {}
        if not text or text in existing:
            continue
        if add_hypothesis(experiment_id, text, uid=uid, **kw):
            existing.add(text)
            added += 1
    return added


def experiment_hypothesis_counts(project_id=0, uid=None):
    """项目内每个实验的假设统计：总数 / 已支持。供 N2 组合矩阵用。"""
    sql = ("SELECT h.experiment_id, COUNT(*) AS total, "
           "SUM(CASE WHEN h.status='supported' THEN 1 ELSE 0 END) AS supported "
           "FROM experiment_hypotheses h JOIN experiments e ON e.id=h.experiment_id "
           "WHERE COALESCE(e.deleted_at,0)=0 ")
    args = []
    if project_id:
        sql += "AND e.project_id=? "
        args.append(int(project_id))
    sql += "GROUP BY h.experiment_id"
    return {int(r["experiment_id"]): {"total": int(r["total"] or 0),
                                      "supported": int(r["supported"] or 0)}
            for r in q(sql, tuple(args))}


def delete_experiment(eid, uid=None):
    """E5：软删除 —— 进回收站 30 天，期间可恢复；到期由 purge_expired_trash 物理删。"""
    u = _uid(uid)
    exp = get_experiment(eid, uid=u)
    if not exp or not role_allows(experiment_role(exp, u), "delete"):
        return False
    ex("UPDATE experiments SET deleted_at=?, deleted_by=?, updated_at=? WHERE id=?",
       (now(), u, now(), eid))
    return True


def _purge_local_files(eid):
    """物理删除时一并清掉本地工作区（含 baseline / 复现包缓存），避免磁盘残留。"""
    try:
        from core.infra import workspace
        workspace.cleanup(eid)
    except Exception as exc:      # 清磁盘失败不影响数据库删除
        logging.warning("清理实验 %s 本地工作区失败：%s", eid, exc)


def purge_experiment(eid):
    """物理删除（回收站到期清理 / 管理员彻底删除）；不做权限判断，调用方负责。"""
    ex("DELETE FROM metrics WHERE run_id IN (SELECT id FROM runs WHERE experiment_id=?)", (eid,))
    ex("DELETE FROM events WHERE experiment_id=?", (eid,))
    ex("DELETE FROM stream_events WHERE experiment_id=?", (eid,))
    ex("DELETE FROM audit_log WHERE experiment_id=?", (eid,))
    ex("DELETE FROM usage_log WHERE experiment_id=?", (eid,))
    ex("DELETE FROM share_comments WHERE experiment_id=?", (eid,))
    ex("DELETE FROM share_links WHERE experiment_id=?", (eid,))
    ex("DELETE FROM ai_outputs WHERE experiment_id=?", (eid,))
    for table in ("conclusion_refs", "review_requests", "run_queue",
                  "env_snapshots", "term_recordings", "project_tasks"):
        try:
            ex(f"DELETE FROM {table} WHERE experiment_id=?", (eid,))
        except Exception:
            pass          # 老库可能没有这些表，删不掉不影响主流程
    try:
        ex("DELETE FROM gpu_samples_daily WHERE run_id IN "
           "(SELECT id FROM runs WHERE experiment_id=?)", (eid,))
        ex("DELETE FROM gpu_samples WHERE experiment_id=?", (eid,))
    except Exception:
        pass          # 老库可能还没跑到 v14 迁移
    try:
        ex("DELETE FROM artifacts WHERE experiment_id=?", (eid,))
        ex("DELETE FROM run_batches WHERE experiment_id=?", (eid,))
    except Exception:
        pass          # 老库可能还没跑到 v15 迁移
    try:
        ex("DELETE FROM experiment_hypotheses WHERE experiment_id=?", (eid,))
    except Exception:
        pass          # 老库可能还没跑到 v23 迁移
    # v26：回归看护 / 人工评估 / 指标字典
    for table in ("regression_watches", "metric_defs"):
        try:
            ex("DELETE FROM %s WHERE experiment_id=?" % table, (eid,))
        except Exception:
            pass
    try:
        tids = [int(r["id"]) for r in q(
            "SELECT id FROM eval_tasks WHERE experiment_id=?", (eid,))]
        for tid in tids:
            iids = [int(r["id"]) for r in q(
                "SELECT id FROM eval_items WHERE task_id=?", (tid,))]
            if iids:
                ph = ",".join("?" * len(iids))
                ex(f"DELETE FROM eval_ratings WHERE assignment_id IN "
                   f"(SELECT id FROM eval_assignments WHERE item_id IN ({ph}))",
                   tuple(iids))
                ex(f"DELETE FROM eval_assignments WHERE item_id IN ({ph})", tuple(iids))
            ex("DELETE FROM eval_items WHERE task_id=?", (tid,))
            ex("DELETE FROM eval_tasks WHERE id=?", (tid,))
    except Exception:
        pass
    ex("DELETE FROM runs WHERE experiment_id=?", (eid,))
    ex("DELETE FROM experiments WHERE id=?", (eid,))
    _purge_local_files(eid)


def restore_experiment(eid, uid=None):
    """从回收站恢复（删除人本人或项目 owner 可恢复），返回是否成功。"""
    u = _uid(uid)
    exp = get_experiment(eid, uid=u, include_deleted=True)
    if not exp or not float(exp.get("deleted_at") or 0):
        return False
    if not role_allows(experiment_role(exp, u), "delete"):
        return False
    ex("UPDATE experiments SET deleted_at=0, deleted_by=0, updated_at=? WHERE id=?",
       (now(), eid))
    return True


def list_trash(uid=None, days=30, limit=200):
    """回收站列表：本人或项目成员可见的、近 days 天软删的实验。"""
    u = _uid(uid)
    since = now() - max(1, int(days)) * 86400
    rows = q("""SELECT e.id, e.title, e.status, e.project_id, e.deleted_at, e.deleted_by,
                       COALESCE(p.name,'') AS project_name,
                       COALESCE(du.username,'') AS deleted_by_name,
                       (SELECT COUNT(*) FROM runs r WHERE r.experiment_id=e.id) AS run_count
                FROM experiments e
                LEFT JOIN projects p ON p.id=e.project_id
                LEFT JOIN users du ON du.id=e.deleted_by
                WHERE """ + _accessible_exp_sql("e") + """
                  AND COALESCE(e.deleted_at,0)>0 AND e.deleted_at>=?
                ORDER BY e.deleted_at DESC LIMIT ?""", (u, u, since, max(1, int(limit))))
    out = []
    for r in rows:
        d = dict(r)
        d["days_left"] = max(0, int(days - (now() - float(d["deleted_at"] or 0)) / 86400))
        out.append(d)
    return out


def purge_expired_trash(days=30, uid=None):
    """物理清理回收站里超过保留期的实验，返回删除条数。"""
    since = now() - max(1, int(days)) * 86400
    rows = q("SELECT id FROM experiments WHERE COALESCE(deleted_at,0)>0 AND deleted_at<?",
             (since,))
    n = 0
    for r in rows:
        purge_experiment(int(r["id"]))
        n += 1
    return n


# ---------- runs ----------
def _parse_dataset_json(run):
    try:
        row = run if isinstance(run, dict) else dict(run or {})
        data = json.loads(row.get("dataset_json") or "[]")
        return data if isinstance(data, list) else []
    except Exception:
        return []


def dataset_drift_by_run(experiment_id):
    """逐个 run 对比「当时绑定的数据指纹」与「项目当前指纹」。

    runs.dataset_json 本身就是 run 级快照（F1），这里只补上"事后核对"这一层。
    """
    e = q1("SELECT project_id FROM experiments WHERE id=?", (experiment_id,))
    if not e or not e["project_id"]:
        return []
    current = {x["name"]: (x["version"] or "", x["content_hash"] or "") for x in q(
        "SELECT name, version, content_hash FROM project_datasets WHERE project_id=?",
        (e["project_id"],))}
    out = []
    for run in q("SELECT id, dataset_json FROM runs WHERE experiment_id=? ORDER BY id",
                 (experiment_id,)):
        changed = []
        for d in _parse_dataset_json(run):
            cur = current.get(d.get("name"))
            if cur is None:
                changed.append({"name": d.get("name"),
                                "at_run": d.get("version") or (d.get("hash") or "")[:8],
                                "now": "已从项目移除"})
            elif (d.get("hash") or "") != cur[1]:
                changed.append({"name": d.get("name"),
                                "at_run": d.get("version") or (d.get("hash") or "")[:8],
                                "now": cur[0] or cur[1][:8]})
        if changed:
            out.append({"run_id": run["id"], "changed": changed})
    return out


def dataset_fingerprint_history(project_id):
    """项目里每个数据集出现过的指纹版本（按首次使用的 run 排序）。"""
    agg = {}
    for run in q("""SELECT r.id AS run_id, r.dataset_json FROM runs r
                    JOIN experiments e ON e.id=r.experiment_id
                    WHERE e.project_id=? ORDER BY r.id""", (int(project_id),)):
        for d in _parse_dataset_json(run):
            key = (d.get("name") or "", d.get("hash") or "")
            item = agg.get(key)
            if not item:
                agg[key] = {"name": key[0], "version": d.get("version") or "v1",
                            "hash": key[1], "first_run": run["run_id"],
                            "last_run": run["run_id"], "runs": 1}
            else:
                item["last_run"] = run["run_id"]
                item["runs"] += 1
    return sorted(agg.values(), key=lambda x: (x["name"], x["first_run"]))


def create_run(experiment_id, host_id, remote_dir, local_dir, uid=None, git_sha="",
               batch_id=0, params=None, tag="", purpose="full"):
    # 目录一律存「相对数据根」的路径：换机器 / 换目录后日志、产物、续跑才不会悬空。
    # 远端主机路径不在数据根下，to_storage_path 会原样保留。
    remote_dir = config.to_storage_path(remote_dir)
    local_dir = config.to_storage_path(local_dir)
    purpose = "smoke" if str(purpose or "").lower() == "smoke" else "full"
    return ex("""INSERT INTO runs(user_id,experiment_id,host_id,remote_dir,local_dir,status,started_at,
                 git_sha,batch_id,params_json,tag,purpose) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
              (_uid(uid), experiment_id, host_id, remote_dir, local_dir, "pending", now(),
               git_sha or "", int(batch_id or 0),
               json.dumps(params or {}, ensure_ascii=False) if params else "",
               str(tag or ""), purpose))


_RUN_SLIM_COLS = (
    "id, user_id, experiment_id, host_id, status, exit_code, started_at, finished_at, "
    "metrics_json, git_sha, remote_url, remote_sha, dataset_json, params_json, "
    "remote_dir, local_dir, notified_at, summary_state, summary_at, source, tag, "
    "purpose, eta_json, deadline_at, replicate_of_run_id"
)


def list_runs(experiment_id, uid=None, slim=False, include_smoke=False):
    """实验的全部 run。

    R8：`slim=True` 供实验页首屏使用，不读 `log_tail` / `summary_json` /
    `diagnosis_json` / `review_json` / `env_json` / `stats_json` 这些大字段；
    需要完整 run 的地方继续用默认的 `SELECT *`。

    H3：试跑 run（purpose='smoke'）默认不出现——它不进台账、统计、对比、报告；
    试跑面板自己用 `include_smoke=True` 显式取。
    """
    if not get_experiment(experiment_id, uid=uid):
        return []
    cols = _RUN_SLIM_COLS if slim else "*"
    where = "experiment_id=?"
    if not include_smoke:
        where += " AND COALESCE(purpose,'full')<>'smoke'"
    return [dict(r) for r in q(
        f"SELECT {cols} FROM runs WHERE {where} ORDER BY id DESC", (experiment_id,))]


# ---------- A1：执行器租约 ----------
LEASE_TTL = 15.0              # 租约有效期：巡检周期（5s）× 3
LEASE_RENEW_SEC = 5.0         # 心跳间隔
SUMMARY_TAKEOVER_SEC = 300    # 总结写入卡住多久算失主（可被接管）


def acquire_lease(run_id, owner, ttl=LEASE_TTL):
    """抢占 run 的执行权；成功返回 fencing（单调递增），被活着的别人持有则返回 None。

    同一个 owner 重复调用是幂等的（返回原 fencing，不换号），
    这样 `_job_run` 里补一次 acquire 不会把自己的租约顶掉。
    """
    run_id, owner = int(run_id), str(owner or "")
    if not owner:
        return None
    ts = now()
    with transaction() as conn:
        row = conn.execute("SELECT * FROM run_leases WHERE run_id=?", (run_id,)).fetchone()
        row = dict(row) if row else None
        alive = bool(row) and float(row.get("expires_at") or 0) > ts
        if alive and row["owner"] != owner:
            return None
        fencing = int(row["fencing"] or 0) if row else 0
        if not alive:
            fencing += 1            # 新持有或过期接管：换一代，旧持有者的续约随即失效
        conn.execute(
            "INSERT INTO run_leases(run_id,owner,fencing,acquired_at,heartbeat_at,expires_at)"
            " VALUES(?,?,?,?,?,?)"
            " ON CONFLICT(run_id) DO UPDATE SET owner=excluded.owner,"
            " fencing=excluded.fencing, acquired_at=excluded.acquired_at,"
            " heartbeat_at=excluded.heartbeat_at, expires_at=excluded.expires_at",
            (run_id, owner, fencing, ts, ts, ts + float(ttl)))
    return fencing


def renew_lease(run_id, owner, fencing, ttl=LEASE_TTL):
    """续约；租约已被接管（fencing 变了）返回 False，调用方应立即停手。"""
    ts = now()
    return ex_n("UPDATE run_leases SET heartbeat_at=?, expires_at=?"
                " WHERE run_id=? AND owner=? AND fencing=?",
                (ts, ts + float(ttl), int(run_id), str(owner), int(fencing))) > 0


def release_lease(run_id, owner, fencing):
    return ex_n("DELETE FROM run_leases WHERE run_id=? AND owner=? AND fencing=?",
                (int(run_id), str(owner), int(fencing))) > 0


def lease_valid(run_id, owner, fencing):
    """当前时刻这条租约是否仍属于我（未过期且未被接管）。"""
    row = q1("SELECT expires_at FROM run_leases WHERE run_id=? AND owner=? AND fencing=?",
             (int(run_id), str(owner), int(fencing)))
    return bool(row) and float(row["expires_at"] or 0) > now()


def get_lease(run_id):
    row = q1("SELECT * FROM run_leases WHERE run_id=?", (int(run_id),))
    if row:
        row["alive"] = float(row.get("expires_at") or 0) > now()
    return row


def claimable_runs(limit=10):
    """可以被接管的 run：没有活租约的待执行任务，以及租约过期（原持有者失联）的活跃任务。

    活跃任务也要能被接管——这正是「重启不丢、多进程不重」的关键：
    租约过期后由任意 worker 抢到，抢到的那方负责探活、收尾或重挂监控。
    """
    ts = now()
    return [dict(r) for r in q(
        "SELECT r.* FROM runs r LEFT JOIN run_leases l ON l.run_id=r.id"
        " WHERE (l.run_id IS NULL OR l.expires_at <= ?)"
        "   AND r.status IN ('pending','uploading','setup','running')"
        " ORDER BY r.id LIMIT ?", (ts, int(limit)))]


def drop_lease(run_id, fencing=None):
    """删除租约；给了 fencing 就只在「还是这一代」时删，避免误删新持有者。"""
    if fencing is None:
        return ex_n("DELETE FROM run_leases WHERE run_id=?", (int(run_id),)) > 0
    return ex_n("DELETE FROM run_leases WHERE run_id=? AND fencing=?",
                (int(run_id), int(fencing))) > 0


def beat(name, role=""):
    """A8：写一条进程心跳（执行器每轮轮询调一次，代价是一次 UPSERT）。"""
    ex("INSERT INTO process_beats(name, role, pid, beat_at) VALUES(?,?,?,?) "
       "ON CONFLICT(name) DO UPDATE SET role=excluded.role, pid=excluded.pid, "
       "beat_at=excluded.beat_at",
       (str(name), str(role or ""), os.getpid(), now()))


def beat_age(name):
    """心跳年龄（秒）；没有记录返回 None。"""
    row = q1("SELECT beat_at FROM process_beats WHERE name=?", (str(name),))
    if not row or row.get("beat_at") is None:
        return None
    try:
        return max(0.0, now() - float(row["beat_at"]))
    except (TypeError, ValueError):
        return None


def active_runs_with_lease():
    """活跃 run + 其租约状态（巡检用）：lease_alive=False 表示可以接管。"""
    ts = now()
    rows = q("""SELECT r.id, r.experiment_id, r.host_id, r.remote_dir, r.status,
                       r.user_id, l.owner, l.fencing, l.expires_at
                FROM runs r LEFT JOIN run_leases l ON l.run_id=r.id
                WHERE r.status IN ('running','uploading','setup')
                ORDER BY r.id""")
    out = []
    for r in rows:
        d = dict(r)
        d["lease_alive"] = bool(d.get("expires_at") and float(d["expires_at"]) > ts)
        out.append(d)
    return out


def finish_run_guarded(run_id, owner, fencing, **fields):
    """A1：带 fencing 的结束态写入。

    只有租约仍是「这一代」时写入才生效；旧持有者在被接管后迟到写回会被丢弃，
    不会覆盖新 worker 的结论与总结。返回是否写入成功。
    """
    if not fields:
        return False
    cols = ", ".join(f"{k}=?" for k in fields)
    n = ex_n(
        "UPDATE runs SET %s WHERE id=? AND EXISTS ("
        "SELECT 1 FROM run_leases WHERE run_id=? AND owner=? AND fencing=?)" % cols,
        list(fields.values()) + [int(run_id), int(run_id), str(owner), int(fencing)])
    return n > 0


def begin_summary(run_id):
    """A1：总结写入的所有权 CAS。

    只有把 summary_state 从空/失主改成 running 的那一方负责写；
    另一方直接返回现有结果，避免同一 run 被两个进程各写一份总结。
    """
    ts = now()
    return ex_n("UPDATE runs SET summary_state='running', summary_at=? WHERE id=?"
                " AND (COALESCE(summary_state,'')=''"
                "      OR (summary_state='running' AND COALESCE(summary_at,0) < ?))",
                (ts, int(run_id), ts - SUMMARY_TAKEOVER_SEC)) > 0


def finish_summary(run_id, state="done"):
    return ex_n("UPDATE runs SET summary_state=? WHERE id=?", (state, int(run_id))) > 0


def latest_run(experiment_id, uid=None, include_smoke=False):
    """最近一次**正式** run；试跑不参与「上次运行」的语义（H3）。"""
    if not get_experiment(experiment_id, uid=uid):
        return None
    where = "experiment_id=?"
    if not include_smoke:
        where += " AND COALESCE(purpose,'full')<>'smoke'"
    return q1(f"SELECT * FROM runs WHERE {where} ORDER BY id DESC LIMIT 1",
              (experiment_id,))


def latest_smoke_run(experiment_id, uid=None):
    """该实验最近一次试跑 run（H3 的试跑面板用）。"""
    if not get_experiment(experiment_id, uid=uid):
        return None
    return q1("SELECT * FROM runs WHERE experiment_id=? AND purpose='smoke' "
              "ORDER BY id DESC LIMIT 1", (experiment_id,))


_RECENT_RUN_COLS = (
    "r.id, r.experiment_id, r.host_id, r.user_id, r.status, r.exit_code, "
    "r.started_at, r.finished_at"
)


def recent_runs(limit=8, uid=None, offset=0):
    """首页最近运行：带实验标题，按 id 倒序。

    R9：只取卡片需要的列，不再把 `log_tail` 等大字段读进首页。
    """
    u = _uid(uid)
    return [dict(r) for r in q(
        f"""SELECT {_RECENT_RUN_COLS}, e.title AS exp_title, p.name AS project_name
            FROM runs r
            JOIN experiments e ON e.id = r.experiment_id
            LEFT JOIN projects p ON p.id=e.project_id
            WHERE """ + _accessible_exp_sql("e") + """
              AND COALESCE(p.archived,0)=0
              AND COALESCE(r.purpose,'full')<>'smoke'
            ORDER BY r.id DESC LIMIT ? OFFSET ?""",
        (u, u, max(1, int(limit)), max(0, int(offset or 0))))]


def count_recent_runs(uid=None):
    """R9：「全部运行」页的分页总数，口径与 recent_runs 一致。"""
    u = _uid(uid)
    row = q1("""SELECT COUNT(*) AS n FROM runs r
                JOIN experiments e ON e.id = r.experiment_id
                LEFT JOIN projects p ON p.id=e.project_id
                WHERE """ + _accessible_exp_sql("e") + """
                  AND COALESCE(p.archived,0)=0
                  AND COALESCE(r.purpose,'full')<>'smoke'""", (u, u))
    return int((row or {}).get("n") or 0)


def count_recent_failed_runs(uid=None, days=7):
    """R9：近 N 天未正常完成的 run 数（failed / lost / stopped），带时间窗。

    首页横幅用它，避免「最近 8 次都成功就当作没有问题」。
    """
    u = _uid(uid)
    since = now() - float(days) * 86400
    row = q1("""SELECT COUNT(*) AS n FROM runs r
                JOIN experiments e ON e.id = r.experiment_id
                LEFT JOIN projects p ON p.id=e.project_id
                WHERE """ + _accessible_exp_sql("e") + """
                  AND COALESCE(p.archived,0)=0
                  AND COALESCE(r.purpose,'full')<>'smoke'
                  AND r.status IN ('failed','lost','stopped')
                  AND COALESCE(NULLIF(r.finished_at,0), r.started_at, 0) >= ?""",
             (u, u, since))
    return int((row or {}).get("n") or 0)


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
    # 与 create_run 保持一致：目录字段统一落成相对数据根的形式
    for _k in ("remote_dir", "local_dir"):
        if _k in fields:
            fields[_k] = config.to_storage_path(fields[_k])
    cols = ", ".join(f"{k}=?" for k in fields)
    ex(f"UPDATE runs SET {cols} WHERE id=?", list(fields.values()) + [rid])


# ---------- 参数网格批量运行 / 步骤流水线 ----------
def create_run_batch(experiment_id, host_id, matrix, total, note="", uid=None,
                     kind="matrix", steps=None, space=None, objective=None,
                     pruner=None, max_trials=0, seed=0, source_run_id=0, n=0,
                     seed_policy="random", variants=None):
    return ex("""INSERT INTO run_batches(user_id,experiment_id,host_id,matrix_json,total,
                 started,note,steps_json,kind,space_json,objective_json,pruner_json,
                 max_trials,seed,created_at,source_run_id,n,seed_policy,variants_json)
                 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (_uid(uid), int(experiment_id), host_id,
               json.dumps(matrix or {}, ensure_ascii=False), int(total), 0,
               str(note or "")[:200],
               json.dumps(steps or [], ensure_ascii=False) if steps else "",
               str(kind or "matrix"),
               json.dumps(space or {}, ensure_ascii=False) if space else "",
               json.dumps(objective or {}, ensure_ascii=False),
               json.dumps(pruner or {}, ensure_ascii=False),
               int(max_trials or 0), int(seed or 0), now(),
               int(source_run_id or 0), int(n or 0), str(seed_policy or "random"),
               json.dumps(variants or {}, ensure_ascii=False) if variants else ""))


def update_run_batch(batch_id, uid=None, **fields):
    if not fields:
        return
    _ = _uid(uid)
    cols = ", ".join(f"{k}=?" for k in fields)
    ex(f"UPDATE run_batches SET {cols} WHERE id=?", list(fields.values()) + [int(batch_id)])


def get_run_batch(batch_id, uid=None):
    row = q1("SELECT * FROM run_batches WHERE id=?", (int(batch_id),))
    if not row:
        return None
    b = dict(row)
    if not get_experiment(b["experiment_id"], uid=uid):
        return None
    try:
        b["matrix"] = json.loads(b.get("matrix_json") or "{}")
    except Exception:
        b["matrix"] = {}
    try:
        b["steps"] = json.loads(b.get("steps_json") or "[]")
    except Exception:
        b["steps"] = []
    # H6：只有复制批次才补 summary，其他批次的响应保持原样
    if str(b.get("kind") or "matrix") == "replication":
        try:
            b["summary"] = json.loads(b.get("summary_json") or "{}")
        except Exception:
            b["summary"] = {}
        b["seeds"] = ((b.get("matrix") or {}).get("seeds") or [])
    # J3：消融批次补 variants（base / variants / seeds）；其他批次响应保持原样
    if str(b.get("kind") or "matrix") == "ablation":
        try:
            b["variants"] = json.loads(b.get("variants_json") or "[]")
        except Exception:
            b["variants"] = []
        if isinstance(b.get("variants"), dict):
            b["ablation"] = b["variants"]
            b["variants"] = b["ablation"].get("variants") or []
        if not isinstance(b.get("variants"), list):
            b["variants"] = []
    # G1：只有 HPO 批次才补这些键，矩阵 / 流水线批次的响应保持原样
    if str(b.get("kind") or "matrix") == "hpo":
        for key, default in (("space_json", "{}"), ("objective_json", "{}"),
                             ("pruner_json", "{}")):
            try:
                b[key[:-5]] = json.loads(b.get(key) or default)
            except Exception:
                b[key[:-5]] = {} if default == "{}" else default
        b["total"] = int(b.get("max_trials") or b.get("total") or 0)
    return b


def list_run_batches(experiment_id, limit=20):
    out = []
    for r in q("SELECT * FROM run_batches WHERE experiment_id=? ORDER BY id DESC LIMIT ?",
               (int(experiment_id), max(1, int(limit)))):
        d = dict(r)
        try:
            d["matrix"] = json.loads(d.get("matrix_json") or "{}")
        except Exception:
            d["matrix"] = {}
        try:
            d["steps"] = json.loads(d.get("steps_json") or "[]")
        except Exception:
            d["steps"] = []
        if str(d.get("kind") or "matrix") == "ablation":
            try:
                d["variants"] = json.loads(d.get("variants_json") or "[]")
            except Exception:
                d["variants"] = []
            if isinstance(d["variants"], dict):
                d["ablation"] = d["variants"]
                d["variants"] = d["ablation"].get("variants") or []
            if not isinstance(d["variants"], list):
                d["variants"] = []
        out.append(d)
    return out


# ---------- G1：HPO trial ----------
def create_hpo_trial(batch_id, experiment_id, trial_index, params=None, state="pending"):
    return ex("""INSERT INTO hpo_trials(batch_id,experiment_id,trial_index,params_json,
                 state,run_id,created_at) VALUES(?,?,?,?,?,0,?)""",
              (int(batch_id), int(experiment_id), int(trial_index),
               json.dumps(params or {}, ensure_ascii=False) if params else "",
               str(state or "pending"), now()))


_TRIAL_FIELDS = {"params_json", "state", "run_id", "objective_value", "reason",
                 "started_at", "finished_at"}


def update_hpo_trial(trial_id, uid=None, **fields):
    data = {k: v for k, v in fields.items() if k in _TRIAL_FIELDS}
    if "params" in fields:
        data["params_json"] = json.dumps(fields["params"] or {}, ensure_ascii=False)
    if not data:
        return 0
    cols = ", ".join(f"{k}=?" for k in data)
    return ex_n(f"UPDATE hpo_trials SET {cols} WHERE id=?",
                list(data.values()) + [int(trial_id)])


def get_hpo_trial(trial_id):
    row = q1("SELECT * FROM hpo_trials WHERE id=?", (int(trial_id),))
    return _trial_row(row) if row else None


def _trial_row(row):
    d = dict(row)
    try:
        d["params"] = json.loads(d.pop("params_json") or "{}")
    except Exception:
        d["params"] = {}
    return d


def hpo_trials(batch_id):
    return [_trial_row(r) for r in q(
        "SELECT * FROM hpo_trials WHERE batch_id=? ORDER BY trial_index, id",
        (int(batch_id),))]


def cancel_pending_hpo_trials(batch_id, reason="已取消"):
    return ex_n("""UPDATE hpo_trials SET state='cancelled', reason=?, finished_at=?
                   WHERE batch_id=? AND state='pending'""",
                (str(reason or "已取消")[:300], now(), int(batch_id)))


def best_hpo_trial(batch_id, direction="higher"):
    """按目标方向取最优 trial（只看有目标值的 finished / pruned）。"""
    order = "DESC" if str(direction or "higher") != "lower" else "ASC"
    row = q1(f"""SELECT * FROM hpo_trials WHERE batch_id=? AND objective_value IS NOT NULL
                 AND state IN ('finished','pruned') ORDER BY objective_value {order},
                 trial_index ASC LIMIT 1""", (int(batch_id),))
    return _trial_row(row) if row else None


def batch_runs(batch_id):
    """批量里的子 run：参数快照 + 每个指标的最后一点（用于横向对比）。"""
    rows = [dict(r) for r in q(
        """SELECT id,status,exit_code,started_at,finished_at,params_json
           FROM runs WHERE batch_id=? ORDER BY id""", (int(batch_id),))]
    out = []
    for r in rows:
        try:
            params = json.loads(r.get("params_json") or "{}")
        except Exception:
            params = {}
        last = {}
        for m in q("""SELECT name, value FROM metrics WHERE id IN
                      (SELECT MAX(id) FROM metrics WHERE run_id=? GROUP BY name)""",
                   (r["id"],)):
            last[m["name"]] = m["value"]
        out.append({"id": r["id"], "status": r["status"], "exit_code": r["exit_code"],
                    "params": params, "metrics": last,
                    "started_at": r["started_at"], "finished_at": r["finished_at"]})
    return out


# ---------- 产物管理 ----------
_ARTIFACT_KINDS = (
    ((".pt", ".pth", ".ckpt", ".safetensors", ".onnx", ".h5", ".pkl"), "model"),
    ((".png", ".jpg", ".jpeg", ".svg", ".pdf", ".gif"), "figure"),
    ((".csv", ".tsv", ".jsonl", ".json", ".parquet", ".npy", ".npz"), "data"),
    ((".log", ".txt", ".md"), "log"),
)


def artifact_kind(name):
    low = str(name or "").lower()
    for exts, kind in _ARTIFACT_KINDS:
        if low.endswith(exts):
            return kind
    return "other"


def add_artifacts(experiment_id, run_id, items, uid=None):
    """登记一批产物（items: [{path,size,sha256,name,kind}]），按 path 去重更新。"""
    eid, rid = int(experiment_id), int(run_id or 0)
    u = _uid(uid)
    n = 0
    for it in items or []:
        path = str(it.get("path") or "").strip()
        if not path:
            continue
        name = str(it.get("name") or path.rsplit("/", 1)[-1])[:200]
        kind = it.get("kind") or artifact_kind(name)
        row = q1("SELECT id FROM artifacts WHERE experiment_id=? AND run_id=? AND path=?",
                 (eid, rid, path))
        if row:
            ex("UPDATE artifacts SET size=?, sha256=?, kind=?, name=? WHERE id=?",
               (int(it.get("size") or 0), str(it.get("sha256") or "")[:64], kind, name, row["id"]))
        else:
            ex("""INSERT INTO artifacts(user_id,experiment_id,run_id,kind,name,path,size,sha256,created_at)
                  VALUES(?,?,?,?,?,?,?,?,?)""",
               (u, eid, rid, kind, name, path, int(it.get("size") or 0),
                str(it.get("sha256") or "")[:64], now()))
        n += 1
    return n


def list_artifacts(experiment_id, run_id=None, limit=200):
    args = [int(experiment_id)]
    sql = "SELECT * FROM artifacts WHERE experiment_id=?"
    if run_id:
        sql += " AND run_id=?"
        args.append(int(run_id))
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, int(limit)))
    return [dict(r) for r in q(sql, tuple(args))]


def get_artifact(artifact_id, uid=None):
    row = q1("SELECT * FROM artifacts WHERE id=?", (int(artifact_id),))
    if not row:
        return None
    if not get_experiment(row["experiment_id"], uid=uid):
        return None
    return dict(row)


# ---------- 第二十版 H1：研究想法池 ----------
_IDEA_STATUSES = ("inbox", "evaluating", "promoted", "dropped")
_IDEA_FIELDS = ("project_id", "title", "pitch", "detail", "source", "tags", "status",
                "novelty", "feasibility", "data_ready", "cost_level", "decision_note",
                "promoted_experiment_id")


def create_idea(project_id, title, uid=None, **fields):
    d = {k: v for k, v in fields.items() if k in _IDEA_FIELDS}
    d.update({"project_id": int(project_id), "title": str(title or "").strip()[:300],
              "user_id": _uid(uid), "created_at": now(), "updated_at": now()})
    d.setdefault("status", "inbox")
    if d["status"] not in _IDEA_STATUSES:
        d["status"] = "inbox"
    cols = ", ".join(d)
    marks = ", ".join("?" * len(d))
    return ex("INSERT INTO research_ideas(%s) VALUES(%s)" % (cols, marks), list(d.values()))


def update_idea(iid, uid=None, **fields):
    d = {k: v for k, v in fields.items() if k in _IDEA_FIELDS}
    if not d:
        return 0
    d["updated_at"] = now()
    cols = ", ".join("%s=?" % k for k in d)
    return ex_n("UPDATE research_ideas SET %s WHERE id=?" % cols,
                list(d.values()) + [int(iid)])


def get_idea(iid):
    row = q1("SELECT * FROM research_ideas WHERE id=?", (int(iid),))
    return dict(row) if row else None


def list_ideas(project_id, status="", tag="", keyword="", limit=200):
    where, args = ["project_id=?"], [int(project_id)]
    if status:
        where.append("status=?")
        args.append(str(status))
    if tag:
        where.append("tags LIKE ?")
        args.append("%" + str(tag) + "%")
    keyword = str(keyword or "").strip()
    if keyword:
        like = "%" + keyword + "%"
        where.append("(title LIKE ? OR pitch LIKE ? OR detail LIKE ? OR tags LIKE ?)")
        args += [like, like, like, like]
    args.append(max(1, int(limit)))
    return [dict(r) for r in q(
        "SELECT * FROM research_ideas WHERE %s ORDER BY updated_at DESC, id DESC LIMIT ?"
        % " AND ".join(where), tuple(args))]


def count_ideas(project_id):
    row = q1("SELECT COUNT(*) AS n FROM research_ideas WHERE project_id=?",
             (int(project_id),))
    return int((row or {}).get("n") or 0)


def delete_idea(iid):
    with transaction() as conn:
        conn.execute("DELETE FROM idea_refs WHERE idea_id=?", (int(iid),))
        conn.execute("DELETE FROM research_ideas WHERE id=?", (int(iid),))
    return True


def set_idea_status(iid, status, note="", experiment_id=0):
    status = str(status or "").strip()
    if status not in _IDEA_STATUSES:
        raise ValueError("状态只能是 inbox / evaluating / promoted / dropped")
    fields = {"status": status, "decision_note": str(note or "")[:2000]}
    if experiment_id:
        fields["promoted_experiment_id"] = int(experiment_id)
    return update_idea(iid, **fields)


def link_idea_ref(iid, ref_id, relation="related"):
    relation = relation if relation in ("source", "related", "contrast") else "related"
    return ex("""INSERT OR REPLACE INTO idea_refs(idea_id,ref_id,relation,created_at)
                 VALUES(?,?,?,?)""", (int(iid), int(ref_id), relation, now()))


def unlink_idea_ref(iid, ref_id):
    return ex("DELETE FROM idea_refs WHERE idea_id=? AND ref_id=?",
              (int(iid), int(ref_id)))


def list_idea_refs(iid):
    return [dict(r) for r in q(
        """SELECT ir.relation, ir.created_at AS linked_at, r.*
           FROM idea_refs ir JOIN refs r ON r.id=ir.ref_id
           WHERE ir.idea_id=? ORDER BY r.year DESC, r.id""", (int(iid),))]


# ---------- 第二十版 H2：数据集同步任务 ----------
_TRANSFER_FIELDS = ("user_id", "project_id", "dataset_id", "direction",
                    "source_host_id", "target_host_id", "source_path", "target_path",
                    "state", "files_total", "files_done", "bytes_total", "bytes_done",
                    "manifest_json", "verify_json", "error", "started_at", "finished_at")


def create_transfer(data, uid=None):
    d = {k: data.get(k) for k in _TRANSFER_FIELDS if k in data}
    d.setdefault("user_id", _uid(uid))
    d.setdefault("state", "queued")
    d.setdefault("created_at", now())
    cols = ", ".join(d)
    marks = ", ".join("?" * len(d))
    return ex("INSERT INTO data_transfers(%s) VALUES(%s)" % (cols, marks), list(d.values()))


def update_transfer(tid, uid=None, **fields):
    data = {k: v for k, v in fields.items() if k in _TRANSFER_FIELDS}
    if not data:
        return 0
    cols = ", ".join("%s=?" % k for k in data)
    return ex_n("UPDATE data_transfers SET %s WHERE id=?" % cols,
                list(data.values()) + [int(tid)])


def get_transfer(tid, uid=None):
    row = q1("SELECT * FROM data_transfers WHERE id=?", (int(tid),))
    if not row:
        return None
    d = dict(row)
    for key in ("manifest", "verify"):
        try:
            d[key] = json.loads(d.get(key + "_json") or "{}") or {}
        except Exception:
            d[key] = {}
    if uid is not None and int(d.get("user_id") or 0) != int(uid):
        # 项目成员也能看：项目内的同步任务共享
        pid = int(d.get("project_id") or 0)
        if not pid or not get_project_role(pid, uid):
            return None
    return d


def list_transfers(project_id=None, uid=None, limit=50):
    where, args = [], []
    if project_id:
        where.append("t.project_id=?")
        args.append(int(project_id))
    if uid is not None:
        where.append("(t.user_id=? OR t.project_id IN (SELECT project_id FROM project_members WHERE user_id=?))")
        args += [int(uid), int(uid)]
    args.append(int(limit))
    sql = "SELECT t.*, u.username, d.name AS dataset_name FROM data_transfers t " \
          "LEFT JOIN users u ON u.id=t.user_id LEFT JOIN project_datasets d ON d.id=t.dataset_id"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY t.id DESC LIMIT ?"
    out = []
    for r in q(sql, tuple(args)):
        d = dict(r)
        for key in ("manifest_json", "verify_json"):
            try:
                d[key[:-5]] = json.loads(d.get(key) or "{}")
            except Exception:
                d[key[:-5]] = {}
        out.append(d)
    return out


def cancel_transfer(tid, uid=None):
    t = get_transfer(tid, uid=uid)
    if not t:
        return False
    if t.get("state") in ("done", "failed", "cancelled"):
        return False
    return bool(ex_n("UPDATE data_transfers SET state='cancelled', finished_at=? "
                     "WHERE id=? AND state NOT IN ('done','failed','cancelled')",
                     (now(), int(tid))))


# ---------- 第二十版 H5：检查点元数据 ----------
_CKPT_FIELDS = ("user_id", "project_id", "experiment_id", "run_id", "artifact_id",
                "path", "name", "step", "epoch", "metric_name", "metric_value",
                "role", "source", "note", "size", "sha256", "stale")


def upsert_checkpoint(data, uid=None):
    """按 (run_id, path) 唯一：重复扫描只更新元数据，不产生重复行。"""
    d = {k: data.get(k) for k in _CKPT_FIELDS if k in data}
    if not d.get("run_id") or not d.get("path"):
        return 0
    row = q1("SELECT id FROM checkpoint_meta WHERE run_id=? AND path=?",
             (int(d["run_id"]), str(d["path"])))
    if row:
        d["updated_at"] = now()
        cols = ", ".join("%s=?" % k for k in d)
        ex("UPDATE checkpoint_meta SET %s WHERE id=?" % cols,
           list(d.values()) + [int(row["id"])])
        return int(row["id"])
    d.setdefault("user_id", _uid(uid))
    d.setdefault("created_at", now())
    d["updated_at"] = now()
    cols = ", ".join(d)
    marks = ", ".join("?" * len(d))
    return ex("INSERT INTO checkpoint_meta(%s) VALUES(%s)" % (cols, marks),
              list(d.values()))


def list_checkpoints(run_id=None, experiment_id=None, limit=300):
    if run_id:
        rows = q("SELECT * FROM checkpoint_meta WHERE run_id=? ORDER BY id",
                 (int(run_id),))
    elif experiment_id:
        rows = q("SELECT * FROM checkpoint_meta WHERE experiment_id=? "
                 "ORDER BY id DESC LIMIT ?", (int(experiment_id), int(limit)))
    else:
        return []
    return [dict(r) for r in rows]


def get_checkpoint(cid):
    row = q1("SELECT * FROM checkpoint_meta WHERE id=?", (int(cid),))
    return dict(row) if row else None


def set_checkpoint_role(cid, role):
    role = str(role or "").strip().lower()
    if role not in ("", "best", "last", "regular"):
        raise ValueError("标签只能是 best / last / regular")
    ex("UPDATE checkpoint_meta SET role=?, updated_at=? WHERE id=?",
       (role, now(), int(cid)))
    return role


def mark_checkpoint_stale(cid, stale=1):
    ex("UPDATE checkpoint_meta SET stale=?, updated_at=? WHERE id=?",
       (1 if stale else 0, now(), int(cid)))


def update_checkpoint(cid, **fields):
    allowed = {k: v for k, v in fields.items()
               if k in ("step", "epoch", "metric_name", "metric_value", "note",
                        "role", "source", "sha256", "size", "stale")}
    if not allowed:
        return 0
    allowed["updated_at"] = now()
    cols = ", ".join("%s=?" % k for k in allowed)
    return ex_n("UPDATE checkpoint_meta SET %s WHERE id=?" % cols,
                list(allowed.values()) + [int(cid)])


def clear_run_checkpoints(run_id):
    ex("DELETE FROM checkpoint_meta WHERE run_id=?", (int(run_id),))


def clear_run_artifacts(run_id):
    ex("DELETE FROM artifacts WHERE run_id=?", (int(run_id),))


# ---------- 实验血缘图谱 ----------
def experiment_lineage(experiment_id, depth=3, uid=None):
    """以 fork 关系构图：向上找祖先、向下找后代，返回 nodes / edges。

    节点带最新 run 的 git_sha 与状态，边标「基线 / 改参数 / 修 bug」
    （从子实验的 fork_note / 标题差异里取，取不到就给默认「派生」）。
    """
    root = get_experiment(experiment_id, uid=uid)
    if not root:
        return {"nodes": [], "edges": [], "current": int(experiment_id)}
    depth = max(1, min(8, int(depth)))

    def _row(eid):
        return q1("""SELECT id,user_id,title,status,forked_from_experiment_id,
                            forked_from_run_id,created_at FROM experiments WHERE id=?""", (int(eid),))

    seen, nodes, edges = {}, [], []
    cur = _row(experiment_id)
    if not cur:
        return {"nodes": [], "edges": [], "current": int(experiment_id)}
    # 向上收集祖先（最多 depth 层，防环）
    chain = [dict(cur)]
    guard = {int(experiment_id)}
    for _ in range(depth):
        parent_id = int(chain[0].get("forked_from_experiment_id") or 0)
        if not parent_id or parent_id in guard:
            break
        p = _row(parent_id)
        if not p:
            break
        guard.add(parent_id)
        chain.insert(0, dict(p))
    # 向下收集后代（BFS，最多 depth 层）
    frontier = [experiment_id]
    down = []
    for _ in range(depth):
        if not frontier:
            break
        marks = ",".join("?" * len(frontier))
        rows = q(f"""SELECT id,user_id,title,status,forked_from_experiment_id,
                            forked_from_run_id,created_at FROM experiments
                     WHERE forked_from_experiment_id IN ({marks}) ORDER BY id""",
                 tuple(frontier))
        frontier = []
        for r in rows:
            if r["id"] in seen or r["id"] == experiment_id:
                continue
            seen[r["id"]] = True
            down.append(dict(r))
            frontier.append(r["id"])

    all_rows = {r["id"]: r for r in chain + down}
    for eid, r in all_rows.items():
        if int(eid) != int(experiment_id) and uid is not None \
                and not get_experiment(eid, uid=uid):
            continue          # 祖先/后代可能属于别人，没权限的节点不出现
        latest = latest_run(eid)
        nodes.append({
            "id": eid, "title": r["title"], "status": r["status"],
            "parent": r["forked_from_experiment_id"] or 0,
            "fork_run": r["forked_from_run_id"] or 0,
            "sha": ((latest or {}).get("git_sha") or "")[:8],
            "created_at": r["created_at"],
            "current": eid == int(experiment_id),
        })
        if r["forked_from_experiment_id"] and r["forked_from_experiment_id"] in all_rows:
            edges.append({"from": r["forked_from_experiment_id"], "to": eid,
                          "label": _fork_label(r["forked_from_run_id"])})
    return {"nodes": sorted(nodes, key=lambda n: n["id"]), "edges": edges,
            "current": int(experiment_id)}


def _fork_label(run_id):
    """派生原因：优先取 fork 时记的审计备注，否则给「派生」。"""
    if not run_id:
        return "派生"
    try:
        row = q1("""SELECT detail_json FROM audit_log
                    WHERE run_id=? AND action LIKE '%fork%' ORDER BY id DESC LIMIT 1""",
                 (int(run_id),))
    except Exception:
        row = None
    if row:
        try:
            d = json.loads(row["detail_json"] or "{}")
            note = str(d.get("note") or d.get("reason") or "").strip()
            if note:
                return note[:20]
        except Exception:
            pass
    return "派生"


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


def last_job_error(experiment_id, kind, limit=80):
    """最近一次某类后台任务的失败信息（读 stream_events 里的 job 事件）。

    用来支持「代码生成失败 → 按报错重做方案」：页面刷新后前端仍能找回失败原因。
    实验归属由路由层 own_exp_or_404 校验，这里不再按 uid 过滤。
    """
    rows = q("SELECT payload, ts FROM stream_events WHERE experiment_id=? AND type='job' "
             "ORDER BY id DESC LIMIT ?", (experiment_id, limit))
    for r in rows:
        try:
            p = json.loads(r["payload"] or "{}")
        except (ValueError, TypeError):
            continue
        if p.get("kind") == kind and p.get("state") == "error":
            return {"error": p.get("error") or "", "at": r["ts"]}
    return None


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
def add_note(experiment_id, body, run_id=None, mentions=None, uid=None):
    """时间线批注：写进审计轨迹（stage='note'），和运行记录放在同一条时间轴上。

    与分享页的访客批注（share_comments）分开：这里是本人/成员对实验的判断记录，
    会进审计与报告附录。
    """
    body = (body or "").strip()
    if not body:
        raise ValueError("批注内容不能为空")
    detail = {"body": body[:2000]}
    if run_id:
        detail["run_id"] = int(run_id)
    if mentions:
        ids = []
        for m in mentions[:20]:
            try:
                ids.append(int(m))
            except (TypeError, ValueError):
                continue
        if ids:
            detail["mentions"] = ids
    nid = add_audit(experiment_id, "note", "批注", detail=detail,
                    run_id=run_id, uid=uid)
    for m in detail.get("mentions") or []:
        try:
            add_notification(m, "批注里提到了你", kind="mention",
                             body="%s：%s" % ("实验 %s" % experiment_id, body[:80]),
                             link="/exp/%d" % int(experiment_id))
        except Exception:
            pass
    return nid


def experiment_notes(experiment_id, limit=50):
    """某实验的时间线批注（新→旧）。"""
    out = []
    for r in q("""SELECT id, run_id, actor, detail_json, ts FROM audit_log
                  WHERE experiment_id=? AND stage='note' ORDER BY id DESC LIMIT ?""",
               (int(experiment_id), max(1, int(limit)))):
        try:
            d = json.loads(r["detail_json"] or "{}")
        except Exception:
            d = {}
        out.append({"id": r["id"], "run_id": r["run_id"], "actor": r["actor"] or "",
                    "body": d.get("body") or "", "mentions": d.get("mentions") or [],
                    "ts": r["ts"]})
    return out


def add_audit(experiment_id, stage, action, detail=None, decision="", run_id=None,
              actor="", uid=None, project_id=0):
    """写一条审计；`project_id` 用于项目级动作（策略/预算/GPU），不和实验 id 混用。"""
    return ex(
        """INSERT INTO audit_log(user_id,experiment_id,project_id,run_id,
                                stage,action,decision,actor,detail_json,ts)
           VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (_uid(uid), experiment_id, int(project_id or 0), run_id, stage, action,
         decision, actor, json.dumps(detail or {}, ensure_ascii=False), now()))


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


def list_audit(user_id=0, experiment_id=0, action="", stage="", keyword="",
               from_ts=0, to_ts=0, page=1, size=50, project_id=0):
    """E2：审计检索 —— 按人 / 动作 / 阶段 / 实验 / 项目 / 时间 / 关键词过滤。

    权限已由调用方校验（管理员页 / 项目 owner）；所有条件都走参数绑定，
    SQL 片段本身是固定的。`project_id` 同时覆盖项目级动作（`audit_log.project_id`）
    与该项目下实验产生的审计。
    """
    where, args = [], []
    if int(user_id or 0):
        where.append("a.user_id=?")
        args.append(int(user_id))
    if int(experiment_id or 0):
        where.append("a.experiment_id=?")
        args.append(int(experiment_id))
    if int(project_id or 0):
        pid = int(project_id)
        where.append("(COALESCE(a.project_id,0)=? OR a.experiment_id IN"
                     " (SELECT id FROM experiments WHERE project_id=?))")
        args.extend([pid, pid])
    if action:
        where.append("a.action=?")
        args.append(action)
    if stage:
        where.append("a.stage=?")
        args.append(stage)
    if float(from_ts or 0):
        where.append("COALESCE(a.ts,0)>=?")
        args.append(float(from_ts))
    if float(to_ts or 0):
        where.append("COALESCE(a.ts,0)<?")
        args.append(float(to_ts))
    kw = (keyword or "").strip()
    if kw:
        like = "%" + kw + "%"
        where.append("(a.action LIKE ? OR a.decision LIKE ? OR a.detail_json LIKE ?"
                     " OR COALESCE(u.username,'') LIKE ? OR COALESCE(e.title,'') LIKE ?)")
        args.extend([like] * 5)

    cond = (" WHERE " + " AND ".join(where)) if where else ""
    base = ("FROM audit_log a LEFT JOIN users u ON u.id=a.user_id "
            "LEFT JOIN experiments e ON e.id=a.experiment_id")
    total = int((q1("SELECT COUNT(*) AS c " + base + cond, args) or {}).get("c") or 0)
    size = max(1, min(int(size or 50), 500))
    page = max(1, int(page or 1))
    rows = q("SELECT a.id,a.ts,a.user_id,a.experiment_id,"
             "COALESCE(a.project_id,0) AS project_id,a.run_id,a.stage,a.action,"
             "a.decision,a.actor,a.detail_json,"
             "COALESCE(u.username,'?') AS username,"
             "COALESCE(e.title,'') AS experiment_title "
             + base + cond + " ORDER BY a.id DESC LIMIT ? OFFSET ?",
             args + [size, (page - 1) * size])
    items = []
    for r in rows:
        item = dict(r)
        try:
            item["detail"] = json.loads(item.pop("detail_json", "") or "{}")
        except Exception:
            item["detail"] = {}
        items.append(item)
    return {"items": items, "total": total, "page": page, "size": size,
            "pages": max(1, (total + size - 1) // size)}


def audit_facets(project_id=0):
    """审计页筛选项：出现过的动作与阶段（限量，避免下拉框过长）。

    `project_id` 给项目级审计页用，口径与 `list_audit(project_id=...)` 一致。
    """
    where, args = "", []
    if int(project_id or 0):
        pid = int(project_id)
        where = (" WHERE COALESCE(project_id,0)=? OR experiment_id IN"
                 " (SELECT id FROM experiments WHERE project_id=?)")
        args = [pid, pid]
    actions = [r["action"] for r in
               q("SELECT DISTINCT action FROM audit_log" + where + " ORDER BY action LIMIT 300",
                 tuple(args))
               if r["action"]]
    stages = [r["stage"] for r in
              q("SELECT DISTINCT stage FROM audit_log" + where + " ORDER BY stage LIMIT 100",
                tuple(args))
              if r["stage"]]
    return {"actions": actions, "stages": stages}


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


def budget_alert_sent_today(pid, day=None, kind="budget_alert"):
    """T20：今天是否已经播报过预算提醒（跨重启有效，靠群聊消息去重）。"""
    day = day or time.strftime("%Y-%m-%d")
    start = time.mktime(time.strptime(day, "%Y-%m-%d"))
    row = q1("""SELECT id FROM project_messages
                WHERE project_id=? AND created_at>=? AND content_json LIKE ?
                LIMIT 1""", (int(pid), start, "%%%s%%" % str(kind)))
    return bool(row)


# ---------------- A5：预算账本（预扣 / 结算 / 对账） ----------------

BUDGET_ENTRY_KINDS = ("reserve", "settle", "release", "adjust")


class BudgetExceeded(RuntimeError):
    """预算不足，调用方应把 run 挂起而不是启动（A5）。"""

    def __init__(self, message, detail=None):
        super().__init__(message)
        self.detail = detail or {}


def budget_ledger_add(project_id, entry_kind, amount, run_id=0, batch_id=0, note=""):
    """写一条账本记录。amount 正=占用，负=释放。"""
    kind = str(entry_kind or "")
    if kind not in BUDGET_ENTRY_KINDS:
        raise ValueError("未知账本类型：%s" % kind)
    pid = int(project_id or 0)
    if pid <= 0:
        return 0
    return ex("""INSERT INTO budget_ledger(project_id,entry_kind,run_id,batch_id,
                                     amount,currency,created_at,note)
                 VALUES(?,?,?,?,?,'cny',?,?)""",
              (pid, kind, int(run_id or 0), int(batch_id or 0), float(amount or 0),
               now(), str(note or "")[:300]))


def budget_ledger_sum(project_id, month=None, kinds=None):
    """账本合计。kinds 为空表示全部条目；SUM(amount) 即项目占用额。"""
    where, args = ["project_id=?"], [int(project_id)]
    if month:
        bounds = _month_bounds(month)
        if bounds:
            where.append("COALESCE(created_at,0)>=? AND COALESCE(created_at,0)<?")
            args += [bounds[0], bounds[1]]
    if kinds:
        kinds = [k for k in kinds if k in BUDGET_ENTRY_KINDS]
        if kinds:
            where.append("entry_kind IN (%s)" % ",".join("?" * len(kinds)))
            args += kinds
    row = q1("SELECT COALESCE(SUM(amount),0) AS amount, COUNT(*) AS n "
             "FROM budget_ledger WHERE " + " AND ".join(where), tuple(args))
    return {"amount": round(float((row or {}).get("amount") or 0), 6),
            "entries": int((row or {}).get("n") or 0)}


def estimate_run_budget(experiment_id, host_id):
    """跑前预估：GPU 卡时按 `predict_run_cost` 的 p50，LLM 按同实验历史 run 均摊。

    只用于预扣，不追求精确；实际以结算为准。
    """
    pred = predict_run_cost(host_id, experiment_id)
    gpu = float(pred.get("cost_p50") or 0)
    row = q1("""SELECT COALESCE(AVG(c),0) AS avg_cost FROM (
                    SELECT SUM(cost) AS c FROM usage_log
                    WHERE experiment_id=? AND COALESCE(run_id,0)>0
                    GROUP BY run_id ORDER BY run_id DESC LIMIT 20)""",
             (int(experiment_id or 0),))
    llm = float((row or {}).get("avg_cost") or 0)
    return {
        "amount": round(gpu + llm, 4),
        "gpu": round(gpu, 4),
        "llm": round(llm, 4),
        "hours_p50": pred.get("hours_p50"),
        "hours_p90": pred.get("hours_p90"),
        "cards": pred.get("cards"),
        "basis": pred.get("basis") or "",
    }


def budget_reserve(project_id, amount, run_id=0, batch_id=0, note="", monthly_budget=None):
    """第一阶段：在事务里校验「已用 + 预扣 + 本次 ≤ 预算」并记 reserve。

    预算为 0 表示不限，直接短路（不写账）。返回 ok / 可用额度 / 拒绝原因。
    """
    pid = int(project_id or 0)
    amt = max(0.0, float(amount or 0))
    budget = project_monthly_budget(pid) if monthly_budget is None else float(monthly_budget)
    if pid <= 0 or budget <= 0:
        return {"ok": True, "skipped": True, "reservation_id": 0, "budget": budget,
                "amount": amt, "used": 0.0, "available": 0.0, "reason": ""}
    month = time.strftime("%Y-%m")
    with transaction():          # BEGIN IMMEDIATE：并发两个 run 不会同时通过校验
        # 账本覆盖「已结算 + 占用」；升级前的历史 run 没账，用实花兜底，避免一次性超卖
        used = max(budget_ledger_sum(pid, month=month)["amount"],
                   budget_month_actual(pid, month=month)["total"])
        available = round(budget - used, 6)
        if amt > available + 1e-9:
            return {"ok": False, "skipped": False, "reservation_id": 0,
                    "budget": budget, "amount": round(amt, 6),
                    "used": round(used, 6), "available": max(0.0, available),
                    "reason": "本月预算不足：已占用 %.2f，可用 %.2f，本次预估 %.2f"
                              % (used, max(0.0, available), amt)}
        rid = budget_ledger_add(pid, "reserve", amt, run_id=run_id,
                                batch_id=batch_id, note=note or "启动预扣")
    return {"ok": True, "skipped": False, "reservation_id": rid, "budget": budget,
            "amount": round(amt, 6), "used": round(used + amt, 6),
            "available": max(0.0, round(available - amt, 6)), "reason": ""}


def budget_bind_run(reservation_id, run_id):
    """预扣时 run 还没建：建好后把账本条目挂到 run 上，结算才能对上。"""
    if not reservation_id:
        return 0
    return ex_n("UPDATE budget_ledger SET run_id=? WHERE id=? AND COALESCE(run_id,0)=0",
                (int(run_id or 0), int(reservation_id)))


def budget_reserved_for_run(run_id):
    row = q1("SELECT COALESCE(SUM(amount),0) AS amount FROM budget_ledger "
             "WHERE run_id=? AND entry_kind IN ('reserve','adjust')", (int(run_id or 0),))
    return float((row or {}).get("amount") or 0)


def budget_cancel_reservation(reservation_id):
    """run 没建成时撤掉这条预扣（还没挂 run_id，按 id 删，避免账本留死账）。"""
    if not reservation_id:
        return 0
    return ex_n("DELETE FROM budget_ledger WHERE id=? AND entry_kind='reserve'",
                (int(reservation_id),))


def budget_release_run(run_id, note=""):
    """整笔退回某个 run 的预扣（取消 / 启动失败）。已结算或已退过则不重复。"""
    rid = int(run_id or 0)
    if rid <= 0:
        return 0.0
    if q1("SELECT id FROM budget_ledger WHERE run_id=? "
          "AND entry_kind IN ('settle','release') LIMIT 1", (rid,)):
        return 0.0
    reserved = budget_reserved_for_run(rid)
    if reserved <= 0:
        return 0.0
    row = q1("SELECT project_id FROM budget_ledger WHERE run_id=? LIMIT 1", (rid,))
    pid = int((row or {}).get("project_id") or 0)
    with transaction():
        budget_ledger_add(pid, "release", -reserved, run_id=rid,
                          note=note or "取消预扣")
    return round(reserved, 6)


def _run_actual_cost(run_id):
    """实际花费 = GPU 卡时折算 + 该 run 的 LLM token 花费。"""
    gpu = float(run_gpu_cost(run_id).get("cost") or 0)
    row = q1("SELECT COALESCE(SUM(cost),0) AS c FROM usage_log WHERE run_id=?",
             (int(run_id or 0),))
    llm = float((row or {}).get("c") or 0)
    return round(gpu + llm, 6)


def settle_run_budget(run_id, note=""):
    """第二阶段：run 结束，记 settle（实际）并 release（退回整笔预扣）。

    净额 = 实际花费；没有预扣（预算关闭时启动）或已结算过则跳过。
    """
    rid = int(run_id or 0)
    run = q1("""SELECT r.id, r.experiment_id, r.batch_id, COALESCE(e.project_id,0) AS project_id
                  FROM runs r LEFT JOIN experiments e ON e.id=r.experiment_id
                 WHERE r.id=?""", (rid,))
    if not run:
        return {"skipped": True, "reason": "run 不存在"}
    pid = int(run["project_id"] or 0)
    if pid <= 0:
        return {"skipped": True, "reason": "run 不属于任何项目"}
    if q1("SELECT id FROM budget_ledger WHERE run_id=? "
          "AND entry_kind IN ('settle','release') LIMIT 1", (rid,)):
        return {"skipped": True, "reason": "已结算"}
    reserved = budget_reserved_for_run(rid)
    if reserved <= 0:
        return {"skipped": True, "reason": "没有预扣记录"}
    actual = _run_actual_cost(rid)
    with transaction():
        budget_ledger_add(pid, "release", -reserved, run_id=rid,
                          batch_id=run["batch_id"] or 0, note="结算退回预扣")
        budget_ledger_add(pid, "settle", actual, run_id=rid,
                          batch_id=run["batch_id"] or 0, note=note or "运行结算")
    return {"skipped": False, "reserved": round(reserved, 6),
            "actual": actual, "diff": round(actual - reserved, 6)}


def settle_batch_budget(batch_id, note=""):
    """H6：复制批次整批预扣的结算（n × 单次预估一次扣，结束按实花结算）。"""
    bid = int(batch_id or 0)
    if bid <= 0:
        return {"skipped": True, "reason": "没有批次"}
    row = q1("""SELECT COALESCE(SUM(amount),0) AS reserved, MAX(project_id) AS project_id
                FROM budget_ledger WHERE batch_id=? AND entry_kind IN ('reserve','adjust')""",
             (bid,))
    reserved = float((row or {}).get("reserved") or 0)
    pid = int((row or {}).get("project_id") or 0)
    if reserved <= 0 or pid <= 0:
        return {"skipped": True, "reason": "没有预扣记录"}
    if q1("""SELECT id FROM budget_ledger WHERE batch_id=?
             AND entry_kind IN ('settle','release') LIMIT 1""", (bid,)):
        return {"skipped": True, "reason": "已结算"}
    actual = 0.0
    for r in q("SELECT id FROM runs WHERE batch_id=?", (bid,)):
        actual += _run_actual_cost(int(r["id"]))
    with transaction():
        budget_ledger_add(pid, "release", -reserved, batch_id=bid, note="批次结算退回预扣")
        budget_ledger_add(pid, "settle", round(actual, 6), batch_id=bid,
                          note=note or "复制批次结算")
    return {"skipped": False, "reserved": round(reserved, 6),
            "actual": round(actual, 6)}


def budget_month_actual(project_id, month=None):
    """对账口径：usage_log 的 LLM 花费 + gpu_samples 折算的卡时费用。"""
    month = month or time.strftime("%Y-%m")
    usage = usage_summary(project_id=project_id, month=month)
    gpu = 0.0
    for x in gpu_cost_rows(project_id=project_id):
        if time.strftime("%Y-%m", time.localtime(float(x.get("started_at") or 0))) == month:
            gpu += float(x.get("cost") or 0)
    return {"month": month, "usage_cost": round(float(usage.get("cost") or 0), 6),
            "gpu_cost": round(gpu, 6),
            "total": round(float(usage.get("cost") or 0) + gpu, 6)}


def budget_reconcile(project_id, month=None, tolerance=0.05):
    """账本 vs 实花：settle 口径与 usage_log + GPU 估算的差额，超阈目标红。"""
    pid = int(project_id or 0)
    month = month or time.strftime("%Y-%m")
    settled = budget_ledger_sum(pid, month=month, kinds=("settle",))["amount"]
    actual = budget_month_actual(pid, month=month)
    expected = actual["total"]
    diff = round(settled - expected, 6)
    base = max(abs(settled), abs(expected))
    pct = round(abs(diff) / base, 4) if base > 0 else 0.0
    return {
        "project_id": pid, "month": month,
        "ledger_sum": settled,
        "ledger_all": budget_ledger_sum(pid, month=month)["amount"],
        "reserved_open": budget_ledger_sum(pid, month=month, kinds=("reserve",))["amount"],
        "usage_cost": actual["usage_cost"], "gpu_cost": actual["gpu_cost"],
        "expected": expected, "diff": diff, "diff_pct": pct,
        "tolerance": tolerance, "ok": pct <= tolerance,
    }


def budget_ledger_entries(project_id, month=None, limit=200):
    """账本明细（页面「为什么被拦住」用），最近在前。"""
    where, args = ["project_id=?"], [int(project_id)]
    if month:
        bounds = _month_bounds(month)
        if bounds:
            where.append("COALESCE(created_at,0)>=? AND COALESCE(created_at,0)<?")
            args += [bounds[0], bounds[1]]
    args.append(max(1, int(limit)))
    return [dict(r) for r in q(
        "SELECT * FROM budget_ledger WHERE " + " AND ".join(where)
        + " ORDER BY id DESC LIMIT ?", tuple(args))]


def budget_status(project_id, month=None):
    """页面 / 预扣前展示用：预算、占用、可用、软阈值。"""
    pid = int(project_id or 0)
    month = month or time.strftime("%Y-%m")
    budget = project_monthly_budget(pid)
    used = max(budget_ledger_sum(pid, month=month)["amount"],
               budget_month_actual(pid, month=month)["total"])
    ratio = round(used / budget, 4) if budget > 0 else 0.0
    return {
        "project_id": pid, "month": month, "budget": budget,
        "used": used, "available": round(max(0.0, budget - used), 6) if budget > 0 else 0.0,
        "ratio": ratio, "enabled": budget > 0,
        "actual": budget_ledger_sum(pid, month=month, kinds=("settle",))["amount"],
        # 预扣中 = reserve - release（release 记负数），页面上与「已结算」分开展示
        "reserved": round(max(0.0, budget_ledger_sum(
            pid, month=month, kinds=("reserve", "release"))["amount"]), 6),
        "blocked": int((q1("""SELECT COUNT(*) AS n FROM run_queue q
                              JOIN experiments e ON e.id=q.experiment_id
                              WHERE q.state='blocked_budget' AND e.project_id=?""",
                           (pid,)) or {}).get("n") or 0),
    }


def block_queued_runs(project_id, reason="本月预算已用尽，暂停放行"):
    """熔断：把项目下排队中的 run 置 blocked_budget；已在跑的不动。"""
    return ex_n("""UPDATE run_queue SET state='blocked_budget', error=?
                    WHERE state='queued' AND experiment_id IN
                          (SELECT id FROM experiments WHERE project_id=?)""",
                (str(reason or "")[:300], int(project_id or 0)))


def resume_blocked_runs(project_id):
    """预算被调高后，把挂起的排队任务放回队列（不启动，等队列巡检）。"""
    return ex_n("""UPDATE run_queue SET state='queued', error=''
                    WHERE state='blocked_budget' AND experiment_id IN
                          (SELECT id FROM experiments WHERE project_id=?)""",
                (int(project_id or 0),))


# ---------------- A7：命令策略与 owner 审批 ----------------

COMMAND_ACTIONS = ("allow", "confirm", "approve", "deny")
COMMAND_SCOPES = ("member", "viewer", "all")


def list_command_policies(project_id=None, include_global=True):
    """项目策略 + 全局默认；全局默认由代码内置，这里只返回库里追加的规则。"""
    out = []
    pid = int(project_id or 0)
    if include_global:
        out += [dict(r) for r in q(
            "SELECT * FROM command_policies WHERE project_id=0 ORDER BY id")]
    if pid > 0:
        out += [dict(r) for r in q(
            "SELECT * FROM command_policies WHERE project_id=? ORDER BY id", (pid,))]
    return out


def create_command_policy(project_id, pattern, action, role_scope="member",
                          note="", uid=None):
    action = str(action or "").strip().lower()
    role_scope = str(role_scope or "member").strip().lower()
    pattern = str(pattern or "").strip()
    if action not in COMMAND_ACTIONS:
        raise ValueError("动作只能是 %s" % "/".join(COMMAND_ACTIONS))
    if role_scope not in COMMAND_SCOPES:
        raise ValueError("角色范围只能是 %s" % "/".join(COMMAND_SCOPES))
    if not pattern or len(pattern) > 500:
        raise ValueError("规则不能为空且不超过 500 字")
    import re
    try:
        re.compile(pattern)
    except re.error as e:
        raise ValueError("正则无效：%s" % e)
    return ex("""INSERT INTO command_policies(project_id,pattern,action,role_scope,
                                     note,created_by,created_at)
                 VALUES(?,?,?,?,?,?,?)""",
              (int(project_id or 0), pattern, action, role_scope,
               str(note or "")[:300], _uid(uid), now()))


def delete_command_policy(project_id, policy_id):
    return ex_n("DELETE FROM command_policies WHERE id=? AND project_id=?",
                (int(policy_id), int(project_id or 0)))


def _project_owner(pid):
    row = q1("SELECT owner_id FROM projects WHERE id=?", (int(pid or 0),))
    return int((row or {}).get("owner_id") or 0)


def create_command_approval(project_id, command, action="approve", source="terminal",
                            matched_rule="", requested_by=0, requester_role="",
                            target_kind="", target_id=0, ttl=600, notify=True):
    """生成审批单并通知项目 owner；返回整行（含 id）。"""
    pid = int(project_id or 0)
    uid = _uid(requested_by)
    t = now()
    aid = ex("""INSERT INTO command_approvals(project_id,requested_by,requester_role,
                    source,command,matched_rule,action,status,created_at,expires_at,
                    target_kind,target_id)
                VALUES(?,?,?,?,?,?,?,'pending',?,?,?,?)""",
             (pid, uid, str(requester_role or "")[:20], str(source or "terminal")[:20],
              str(command or "")[:2000], str(matched_rule or "")[:300],
              str(action or "approve")[:20], t, t + max(30, int(ttl or 600)),
              str(target_kind or "")[:20], int(target_id or 0)))
    if notify:
        owner = _project_owner(pid) if pid > 0 else 0
        if not owner and pid == 0:
            owner = uid          # 没有项目上下文时，通知自己留痕
        if owner:
            add_notification(owner, "命令审批请求",
                             kind="approval",
                             body="%s 请求执行：%s" % (requester_role or "成员",
                                                       str(command or "")[:200]),
                             link="/projects/%s?tab=approvals" % pid if pid else "/")
    return get_command_approval(aid)


def get_command_approval(aid):
    row = q1("SELECT * FROM command_approvals WHERE id=?", (int(aid or 0),))
    return dict(row) if row else None


def list_command_approvals(project_id=None, status=None, requested_by=None,
                           limit=50):
    where, args = [], []
    if project_id is not None:
        where.append("project_id=?")
        args.append(int(project_id))
    if status:
        where.append("status=?")
        args.append(str(status))
    if requested_by:
        where.append("requested_by=?")
        args.append(int(requested_by))
    sql = "SELECT * FROM command_approvals"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, min(500, int(limit or 50))))
    return [dict(r) for r in q(sql, tuple(args))]


def decide_command_approval(aid, uid, approve, note=""):
    """owner 决定审批单；只有 pending 能改，返回更新后的整行。"""
    row = get_command_approval(aid)
    if not row:
        raise LookupError("审批单不存在")
    if row["status"] != "pending":
        raise ValueError("这条审批已经处理过了")
    target = "approved" if approve else "rejected"
    n = ex_n("""UPDATE command_approvals SET status=?,decided_by=?,decided_at=?,note=?
                 WHERE id=? AND status='pending'""",
             (target, _uid(uid), now(), str(note or "")[:500], int(aid)))
    if not n:
        raise ValueError("这条审批已经处理过了")
    return get_command_approval(aid)


def expire_command_approvals(now_ts=None):
    """把超时的 pending 审批置 expired，返回受影响的单号。"""
    t = float(now_ts if now_ts is not None else now())
    rows = q("SELECT id FROM command_approvals WHERE status='pending' AND expires_at>0 "
             "AND expires_at<=?", (t,))
    ids = [int(r["id"]) for r in rows]
    if ids:
        ex_n("UPDATE command_approvals SET status='expired',decided_at=?,note='超时视为拒绝'"
             " WHERE status='pending' AND id IN (%s)" % ",".join("?" * len(ids)),
             tuple([t] + ids))
    return ids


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


# ---------------- 项目任务清单 ----------------

TASK_STATUSES = ("todo", "doing", "done")


def add_project_task(project_id, experiment_id=0, assignee_id=0, due_at=0,
                     title="", uid=None):
    t = now()
    return ex(
        """INSERT INTO project_tasks
           (project_id,experiment_id,assignee_id,created_by,title,status,
            due_at,completed_at,created_at,updated_at)
           VALUES(?,?,?,?,?,'todo',?,0,?,?)""",
        (int(project_id), int(experiment_id or 0), int(assignee_id or 0),
         _uid(uid), str(title or "")[:120], float(due_at or 0), t, t))


def list_project_tasks(project_id, uid=None):
    """项目任务清单：未完成在前，按预计完成时间排；已完成沉到最后。"""
    rows = q(
        """SELECT t.*, u.username AS assignee_name,
                  e.title AS experiment_title, e.status AS experiment_status,
                  c.username AS creator_name
           FROM project_tasks t
           LEFT JOIN users u ON u.id=t.assignee_id
           LEFT JOIN experiments e ON e.id=t.experiment_id
           LEFT JOIN users c ON c.id=t.created_by
           WHERE t.project_id=?
           ORDER BY CASE t.status WHEN 'done' THEN 1 ELSE 0 END,
                    CASE WHEN COALESCE(t.due_at,0)>0 THEN 0 ELSE 1 END,
                    t.due_at, t.id DESC""",
        (int(project_id),))
    return [dict(r) for r in rows]


def count_open_project_tasks(project_id):
    row = q1("SELECT COUNT(*) AS n FROM project_tasks WHERE project_id=? AND status!='done'",
             (int(project_id),))
    return int((row or {}).get("n") or 0)


def get_project_task(tid, project_id=None):
    if project_id is None:
        r = q1("SELECT * FROM project_tasks WHERE id=?", (int(tid),))
    else:
        r = q1("SELECT * FROM project_tasks WHERE id=? AND project_id=?",
               (int(tid), int(project_id)))
    return dict(r) if r else None


def update_project_task(tid, project_id, uid=None, **fields):
    allowed = ("experiment_id", "assignee_id", "title", "status", "due_at", "completed_at")
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return False
    updates["updated_at"] = now()
    cols = ", ".join(f"{k}=?" for k in updates)
    ex("UPDATE project_tasks SET " + cols + " WHERE id=? AND project_id=?",
       list(updates.values()) + [int(tid), int(project_id)])
    return True


def delete_project_task(tid, project_id):
    ex("DELETE FROM project_tasks WHERE id=? AND project_id=?",
       (int(tid), int(project_id)))
    return True


# ---------------- 项目群（好友页聚合视图） ----------------

def list_project_groups(uid=None):
    """当前用户所在项目 + 每个项目群的最近一条讨论。

    不引入未读计数：好友页只做「有哪些群、最近聊了什么、点进去看」，
    未读状态仍由项目页/卡卡播报承担，避免再造一套已读游标。
    """
    u = _uid(uid)
    rows = q(
        """SELECT p.id, p.name, p.kind, p.owner_id, pm.role,
                  (SELECT COUNT(*) FROM project_members m2 WHERE m2.project_id=p.id)
                      AS member_count,
                  m.content AS last_content, m.kind AS last_kind,
                  m.created_at AS last_at, m.user_id AS last_user_id,
                  lu.username AS last_username,
                  (SELECT COUNT(*) FROM project_messages m3 WHERE m3.project_id=p.id)
                      AS message_count
           FROM projects p
           JOIN project_members pm ON pm.project_id=p.id AND pm.user_id=?
           LEFT JOIN project_messages m
                  ON m.id=(SELECT MAX(m3.id) FROM project_messages m3
                            WHERE m3.project_id=p.id)
           LEFT JOIN users lu ON lu.id=m.user_id
           WHERE COALESCE(p.deleted_at,0)=0 AND COALESCE(p.archived,0)=0
           ORDER BY COALESCE(m.created_at,0) DESC, p.id DESC""", (u,))
    out = []
    for row in rows:
        d = dict(row)
        d["preview"] = str(d.pop("last_content", "") or "")[:120]
        out.append(d)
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


# ---- 第十九版 G2：数据文件清单与重叠 / 泄漏检查 ----

def replace_dataset_files(dataset_id, project_id, files, meta=None):
    """整体替换某数据版本的文件清单，并记录生成时间与来源。只读检查，不改数据。"""
    dataset_id, project_id = int(dataset_id), int(project_id or 0)
    files = list(files or [])
    t = now()
    with transaction() as conn:
        conn.execute("DELETE FROM dataset_files WHERE dataset_id=?", (dataset_id,))
        conn.executemany(
            """INSERT INTO dataset_files(dataset_id,project_id,rel_path,size,mtime,
                                         sha256,sampled,created_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            [(dataset_id, project_id, str(f.get("rel_path") or "")[:1000],
              int(f.get("size") or 0), float(f.get("mtime") or 0),
              str(f.get("sha256") or ""), 1 if f.get("sampled") else 0, t)
             for f in files])
        conn.execute("UPDATE project_datasets SET manifest_at=?, manifest_meta_json=? "
                     "WHERE id=?",
                     (t, json.dumps(meta or {}, ensure_ascii=False), dataset_id))
    return len(files)


def list_dataset_files(dataset_id):
    return [dict(r) for r in q(
        "SELECT * FROM dataset_files WHERE dataset_id=? ORDER BY rel_path",
        (int(dataset_id),))]


def dataset_manifest_info(dataset_id):
    row = q1("SELECT manifest_at, manifest_meta_json FROM project_datasets WHERE id=?",
             (int(dataset_id),))
    if not row:
        return {"dataset_id": int(dataset_id), "generated_at": 0, "meta": {}, "files": 0}
    try:
        meta = json.loads(row.get("manifest_meta_json") or "{}")
    except Exception:
        meta = {}
    n = q1("SELECT COUNT(*) AS n FROM dataset_files WHERE dataset_id=?", (int(dataset_id),))
    return {"dataset_id": int(dataset_id),
            "generated_at": float(row.get("manifest_at") or 0),
            "meta": meta or {}, "files": int((n or {}).get("n") or 0)}


def set_dataset_strict(project_id, on):
    return ex("UPDATE projects SET dataset_strict=?, updated_at=? WHERE id=?",
              (1 if on else 0, now(), int(project_id)))


def dataset_check_strict(project_id):
    row = q1("SELECT COALESCE(dataset_strict,0) AS v FROM projects WHERE id=?",
             (int(project_id or 0),))
    return bool((row or {}).get("v"))


# ---- 第十九版 G3：文献卡片与引用闭环 ----

def _ref_norm_title(title):
    return "".join(ch for ch in str(title or "").lower() if ch.isalnum())


def add_ref(project_id, data, uid=None):
    """落一篇文献；DOI 相同，或「标题归一化 + 年份」相同视为同一篇。

    返回 (ref_id, created)：created=False 时是合并到已有条目（只补空字段）。
    """
    pid = int(project_id)
    d = dict(data or {})
    title = str(d.get("title") or "").strip()[:500]
    if not title:
        return None, False
    doi = str(d.get("doi") or "").strip()
    year = int(d.get("year") or 0)
    row = None
    if doi:
        row = q1("SELECT * FROM refs WHERE project_id=? AND doi=?", (pid, doi))
    if not row:
        norm = _ref_norm_title(title)
        for cand in q("SELECT * FROM refs WHERE project_id=?", (pid,)):
            if _ref_norm_title(cand["title"]) == norm and int(cand["year"] or 0) == year:
                row = cand
                break
    if row:
        # 合并：只补空字段，不覆盖用户已经填好的内容
        updates, args = [], []
        for key, val in (("authors", d.get("authors")), ("venue", d.get("venue")),
                         ("venue_tier", d.get("venue_tier")), ("doi", doi),
                         ("url", d.get("url")), ("abstract", d.get("abstract")),
                         ("bibtex", d.get("bibtex")), ("tags", d.get("tags"))):
            if val and not str(row.get(key) or "").strip():
                updates.append("%s=?" % key)
                args.append(str(val)[:2000])
        if updates:
            updates.append("updated_at=?")
            args.append(now())
            args.append(int(row["id"]))
            ex("UPDATE refs SET %s WHERE id=?" % ",".join(updates), tuple(args))
        return int(row["id"]), False
    rid = ex("""INSERT INTO refs(project_id,title,authors,year,venue,venue_tier,doi,url,
                                 abstract,bibtex,tags,added_by,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
             (pid, title, str(d.get("authors") or "")[:1000], year,
              str(d.get("venue") or "")[:300], str(d.get("venue_tier") or "")[:60],
              doi[:300], str(d.get("url") or "")[:1000],
              str(d.get("abstract") or "")[:4000], str(d.get("bibtex") or "")[:8000],
              str(d.get("tags") or "")[:300], _uid(uid), now(), now()))
    return rid, True


def list_refs(project_id, keyword="", limit=200):
    where, args = ["project_id=?"], [int(project_id)]
    keyword = str(keyword or "").strip()
    if keyword:
        like = "%" + keyword + "%"
        where.append("(title LIKE ? OR authors LIKE ? OR venue LIKE ? OR tags LIKE ?)")
        args += [like, like, like, like]
    args.append(int(limit))
    return [dict(r) for r in q(
        "SELECT * FROM refs WHERE %s ORDER BY id DESC LIMIT ?" % " AND ".join(where),
        tuple(args))]


def get_ref(ref_id):
    row = q1("SELECT * FROM refs WHERE id=?", (int(ref_id),))
    return dict(row) if row else None


def update_ref(ref_id, project_id, fields, uid=None):
    allowed = {"title", "authors", "year", "venue", "venue_tier", "doi", "url",
               "abstract", "bibtex", "tags"}
    fields = {k: v for k, v in (fields or {}).items() if k in allowed}
    if not fields:
        return False
    updates, args = [], []
    for key, value in fields.items():
        updates.append("%s=?" % key)
        args.append(int(value) if key == "year" else str(value or "")[:8000])
    updates.append("updated_at=?")
    args += [now(), int(ref_id), int(project_id)]
    ex("UPDATE refs SET %s WHERE id=? AND project_id=?" % ",".join(updates), tuple(args))
    return True


def delete_ref(ref_id, project_id):
    with transaction() as conn:
        conn.execute("DELETE FROM experiment_refs WHERE ref_id=?", (int(ref_id),))
        conn.execute("DELETE FROM refs WHERE id=? AND project_id=?",
                     (int(ref_id), int(project_id)))
    return True


def link_experiment_ref(experiment_id, ref_id, relation="source", uid=None):
    relation = relation if relation in ("source", "related", "baseline") else "source"
    ex("""INSERT OR IGNORE INTO experiment_refs(experiment_id,ref_id,relation,created_at)
          VALUES(?,?,?,?)""", (int(experiment_id), int(ref_id), relation, now()))
    return True


def unlink_experiment_ref(experiment_id, ref_id):
    ex("DELETE FROM experiment_refs WHERE experiment_id=? AND ref_id=?",
       (int(experiment_id), int(ref_id)))
    return True


def list_experiment_refs(experiment_id):
    return [dict(r) for r in q(
        """SELECT er.relation, er.created_at AS linked_at, r.*
           FROM experiment_refs er JOIN refs r ON r.id=er.ref_id
           WHERE er.experiment_id=? ORDER BY r.year DESC, r.id""",
        (int(experiment_id),))]


# ---- 第十九版 G4：实验迭代器 ----

def create_iteration_plan(experiment_id, project_id, uid, metric, direction, target,
                          max_rounds=3, budget_limit=0, auto=False):
    t = now()
    return ex("""INSERT INTO iteration_plans(experiment_id,project_id,user_id,metric,
                   direction,target,max_rounds,budget_limit,auto,status,current_round,
                   stop_reason,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,'active',0,'',?,?)""",
              (int(experiment_id), int(project_id or 0), _uid(uid),
               str(metric or "")[:120], str(direction or "higher"),
               None if target is None else float(target), int(max_rounds or 3),
               float(budget_limit or 0), 1 if auto else 0, t, t))


def get_iteration_plan(plan_id):
    row = q1("SELECT * FROM iteration_plans WHERE id=?", (int(plan_id),))
    return dict(row) if row else None


def list_iteration_plans(experiment_id=None, status=None, limit=50):
    where, args = [], []
    if experiment_id:
        where.append("experiment_id=?")
        args.append(int(experiment_id))
    if status:
        where.append("status=?")
        args.append(str(status))
    args.append(int(limit))
    sql = "SELECT * FROM iteration_plans"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    return [dict(r) for r in q(sql, tuple(args))]


def update_iteration_plan(plan_id, **fields):
    allowed = {"status", "current_round", "stop_reason", "auto", "target",
               "max_rounds", "budget_limit", "metric", "direction"}
    fields = {k: v for k, v in fields.items() if k in allowed}
    if not fields:
        return False
    updates, args = [], []
    for key, value in fields.items():
        updates.append("%s=?" % key)
        args.append(value)
    updates.append("updated_at=?")
    args += [now(), int(plan_id)]
    ex("UPDATE iteration_plans SET %s WHERE id=?" % ",".join(updates), tuple(args))
    return True


def add_iteration_round(plan_id, round_index, status, suggestion, evidence,
                        batch_id=0, decision=""):
    return ex("""INSERT INTO iteration_rounds(plan_id,round_index,status,
                    suggestion_json,evidence_json,batch_id,decision,created_at)
                 VALUES(?,?,?,?,?,?,?,?)""",
              (int(plan_id), int(round_index), str(status or "suggested"),
               json.dumps(suggestion or {}, ensure_ascii=False),
               json.dumps(evidence or {}, ensure_ascii=False), int(batch_id or 0),
               str(decision or ""), now()))


def update_iteration_round(round_id, **fields):
    allowed = {"status", "batch_id", "run_id", "decision", "decision_by", "note",
               "cost", "suggestion_json", "evidence_json", "finished_at"}
    fields = {k: v for k, v in fields.items() if k in allowed}
    if not fields:
        return False
    updates, args = [], []
    for key, value in fields.items():
        updates.append("%s=?" % key)
        args.append(json.dumps(value, ensure_ascii=False)
                    if key in ("suggestion_json", "evidence_json") else value)
    args.append(int(round_id))
    ex("UPDATE iteration_rounds SET %s WHERE id=?" % ",".join(updates), tuple(args))
    return True


def list_iteration_rounds(plan_id):
    return [dict(r) for r in q(
        "SELECT * FROM iteration_rounds WHERE plan_id=? ORDER BY round_index, id",
        (int(plan_id),))]


def active_iteration_plans():
    return [dict(r) for r in q(
        "SELECT * FROM iteration_plans WHERE status='active' AND auto=1 ORDER BY id")]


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
    _snapshot_conclusion(cid, uid)
    return cid


# ---------- A6：结论溯源 ----------
def _snapshot_conclusion(cid, uid=0):
    """把结论当前状态存进历史（每次创建/编辑/复核后调用）。"""
    raw = q1("SELECT * FROM conclusions WHERE id=?", (int(cid),))
    if not raw:
        return
    row = dict(raw)
    ex("""INSERT INTO conclusion_history(conclusion_id,project_id,title,body,conditions,
            counterexamples,tags,evidence_json,verify_status,changed_at,changed_by)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
       (int(cid), int(row["project_id"] or 0), row["title"], row["body"] or "",
        row["conditions"] or "", row["counterexamples"] or "", row["tags"] or "",
        row["evidence_json"] or "[]", row.get("verify_status") or "unverified",
        now(), int(uid or 0)))


def conclusion_history(cid, limit=50):
    rows = [dict(r) for r in q(
        "SELECT * FROM conclusion_history WHERE conclusion_id=? ORDER BY id DESC LIMIT ?",
        (int(cid), int(limit)))]
    for r in rows:
        try:
            r["evidence"] = json.loads(r.pop("evidence_json") or "[]")
        except Exception:
            r["evidence"] = []
            r.pop("evidence_json", None)
    return rows


def verify_conclusion(cid, project_id, uid, status="verified", note=""):
    """人工复核：verified / unverified；stale 由系统在证据变动时自动标。"""
    status = (status or "").strip().lower()
    if status not in ("verified", "unverified", "stale"):
        return False
    row = q1("SELECT id FROM conclusions WHERE id=? AND project_id=?",
             (int(cid), int(project_id)))
    if not row:
        return False
    ex("UPDATE conclusions SET verify_status=?, verified_at=?, verified_by=?, updated_at=?"
       " WHERE id=?", (status, now() if status == "verified" else 0,
                       int(uid or 0) if status == "verified" else 0,
                       now(), int(cid)))
    _snapshot_conclusion(cid, uid)
    if note:
        add_audit(0, "conclusion", "复核结论 #%s" % cid,
                  {"status": status, "note": str(note)[:500]}, decision="已记录")
    return True


def invalidate_conclusions_for_run(run_id):
    """证据 run 重新跑完/结束：原来 verified 的结论降级为 stale（数据可能变了）。"""
    ids = {int(r["conclusion_id"]) for r in q(
        "SELECT DISTINCT conclusion_id FROM conclusion_refs WHERE run_id=?", (int(run_id),))}
    n = 0
    for cid in ids:
        n += ex_n("UPDATE conclusions SET verify_status='stale', verified_at=0"
                  " WHERE id=? AND verify_status='verified'", (cid,))
    return n


def refresh_stale_conclusions():
    """定时兜底：引用的 run 已被删除的 verified 结论一并降级。"""
    return ex_n("UPDATE conclusions SET verify_status='stale', verified_at=0"
                " WHERE verify_status='verified' AND EXISTS ("
                "   SELECT 1 FROM conclusion_refs f LEFT JOIN runs r ON r.id=f.run_id"
                "   WHERE f.conclusion_id=conclusions.id AND r.id IS NULL)")


def conclusion_trace(cid, point_limit=200):
    """A6：结论 → 证据 run / 指标点 / 生成时的复核状态。"""
    c = get_conclusion(cid)
    if not c:
        return None
    items = []
    for ev in (c.get("evidence") or []):
        if not isinstance(ev, dict):
            continue
        rid = int(ev.get("run_id") or 0)
        run = q1("SELECT id,experiment_id,status,git_sha,started_at,finished_at,"
                 "summary_json,metrics_json FROM runs WHERE id=?", (rid,)) if rid else None
        metric = ev.get("metric")
        points = []
        if rid and metric:
            points = [dict(r) for r in q(
                "SELECT id AS metric_id, step, value, ts FROM metrics"
                " WHERE run_id=? AND name=? ORDER BY step LIMIT ?",
                (rid, str(metric), int(point_limit)))]
        items.append({
            "run_id": rid,
            "experiment_id": (run or {}).get("experiment_id") or ev.get("experiment_id"),
            "metric": metric,
            "value": ev.get("value"),
            "clip": ev.get("clip") or ev.get("note") or "",
            "run": None if not run else {
                "id": run["id"], "status": run["status"], "git_sha": run["git_sha"],
                "started_at": run["started_at"], "finished_at": run["finished_at"],
                "metrics": _as_obj(run["metrics_json"], list),
                "summary": _as_obj(run["summary_json"], dict),
            },
            "points": points,
        })
    first = q1("SELECT verify_status, changed_at FROM conclusion_history"
               " WHERE conclusion_id=? ORDER BY id ASC LIMIT 1", (int(cid),))
    return {
        "conclusion": c,
        "status": c.get("verify_status") or "unverified",
        "generated_with": (first or {}).get("verify_status") or "unverified",
        "generated_at": c.get("created_at"),
        "evidence": items,
        "history": conclusion_history(cid, limit=20),
    }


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
    """F7：项目内结论检索（标题/正文走 FTS5，其余字段 LIKE 兜底）。"""
    sql = "SELECT * FROM conclusions WHERE project_id=?"
    args = [int(project_id or 0)]
    if search:
        like = f"%{search}%"
        # 附表：FTS 索引只覆盖标题+正文，条件/反例/标签仍用 LIKE 补召回
        ids = _fts_ids(search, "conclusion", int(limit or 100) * 4)
        if ids:
            sql += (" AND (id IN (%s) OR conditions LIKE ?"
                    " OR counterexamples LIKE ? OR tags LIKE ?)"
                    % ",".join("?" * len(ids)))
            args += ids + [like] * 3
        else:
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
        ids = _fts_ids(query, "conclusion", int(limit or 50) * 4)
        if ids:
            where.append("(c.id IN (%s) OR c.conditions LIKE ?"
                         " OR c.counterexamples LIKE ? OR c.tags LIKE ?)"
                         % ",".join("?" * len(ids)))
            args += ids + [like] * 3
        else:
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
        # A6：证据换了，原来的复核结论就失效了，必须重新复核
        updates.append("verify_status=?")
        args.append("unverified")
        updates.append("verified_at=?")
        args.append(0)
    if not updates:
        return False
    updates.append("updated_at=?")
    args += [now(), int(cid), int(project_id)]
    ex(f"UPDATE conclusions SET {','.join(updates)} WHERE id=? AND project_id=?", tuple(args))
    if "evidence" in (fields or {}):
        _sync_conclusion_refs(cid, fields["evidence"])
    _snapshot_conclusion(cid, uid)          # A6：留一版，能回答「改了什么」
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


def _normalize_guard_limits(raw):
    """J6：运行上限段。空 / 非法值一律视为未启用（0 / False），默认关闭。"""
    raw = raw if isinstance(raw, dict) else {}
    out = {"max_runtime_sec": 0, "max_cost": 0.0, "max_deadline": False}
    try:
        v = float(raw.get("max_runtime_sec") or 0)
        out["max_runtime_sec"] = max(0, int(v)) if v > 0 else 0
    except (TypeError, ValueError):
        pass
    try:
        v = float(raw.get("max_cost") or 0)
        out["max_cost"] = max(0.0, v) if v > 0 else 0.0
    except (TypeError, ValueError):
        pass
    out["max_deadline"] = bool(raw.get("max_deadline"))
    return out


def list_guard_config(eid):
    row = q1("SELECT guard_json, auto_heal FROM experiments WHERE id=?", (int(eid),))
    if not row:
        return {"rules": [], "limits": _normalize_guard_limits({}), "auto_heal": False}
    try:
        cfg = json.loads(row["guard_json"] or "{}")
    except Exception:
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    cfg.setdefault("rules", [])
    cfg["limits"] = _normalize_guard_limits(cfg.get("limits"))
    cfg["auto_heal"] = bool(row["auto_heal"])
    return cfg


def set_guard_config(eid, rules, auto_heal=None, limits=None):
    """保存护栏。J6：limits 未传时保留原 limits，旧调用方不会把运行上限清掉。"""
    payload_obj = {"rules": rules or []}
    if limits is None:
        try:
            prev = json.loads((q1("SELECT guard_json FROM experiments WHERE id=?",
                                  (int(eid),)) or {}).get("guard_json") or "{}")
        except Exception:
            prev = {}
        if isinstance(prev, dict) and prev.get("limits"):
            payload_obj["limits"] = _normalize_guard_limits(prev.get("limits"))
    else:
        payload_obj["limits"] = _normalize_guard_limits(limits)
    payload = json.dumps(payload_obj, ensure_ascii=False)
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


# ---- 定时邮件提醒（存在 users.profile_json 的 reminders 键下）----

def get_reminders(uid=None):
    prof = get_profile(_uid(uid)) or {}
    items = prof.get("reminders")
    return items if isinstance(items, list) else []


def save_reminders(uid, items):
    uid = _uid(uid)
    prof = get_profile(uid) or {}
    prof["reminders"] = list(items or [])
    save_profile(uid, prof)
    return prof["reminders"]


def mark_reminder_sent(uid, reminder_id, ts=None, disable=False):
    """只更新一条提醒的 last_sent_at（可顺带停用 once），不覆盖用户其他改动。"""
    uid = _uid(uid)
    prof = get_profile(uid) or {}
    items = prof.get("reminders") if isinstance(prof.get("reminders"), list) else []
    changed = False
    for item in items:
        if isinstance(item, dict) and str(item.get("id")) == str(reminder_id):
            item["last_sent_at"] = float(ts if ts is not None else now())
            if disable:
                item["enabled"] = False
            changed = True
            break
    if changed:
        prof["reminders"] = items
        save_profile(uid, prof)
    return changed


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


def active_project_run_count(project_id, heartbeat_sec=180):
    """G6 项目公平：某项目当前真正占着并发槽的 run 数。"""
    t = now()
    row = q1("""SELECT COUNT(*) AS n FROM runs r
                JOIN experiments e ON e.id=r.experiment_id
                WHERE e.project_id=? AND r.status IN ('pending','running')
                  AND (COALESCE(r.heartbeat_at,0) >= ? OR COALESCE(r.started_at,0) >= ?)""",
             (int(project_id or 0), t - heartbeat_sec, t - 600))
    return int((row or {}).get("n") or 0)


def enqueue_run(experiment_id, host_id, dataset_ids=None, uid=None, state="queued",
                priority=0, not_before=0, deadline=0, window=None, purpose="full"):
    """入队。state 可为 queued 或 blocked_budget（A5：预算不足直接挂起）。

    G6：priority（-1 低 / 0 普通 / 1 高）、not_before（最早开始时间）、deadline
    （可选期限）与 window_json（原始时间窗，供界面解释「等窗口」）。
    """
    if state not in ("queued", "blocked_budget"):
        state = "queued"
    try:
        prio = max(-1, min(1, int(priority or 0)))
    except (TypeError, ValueError):
        prio = 0
    try:
        nb = max(0.0, float(not_before or 0))
    except (TypeError, ValueError):
        nb = 0.0
    try:
        dl = max(0.0, float(deadline or 0))
    except (TypeError, ValueError):
        dl = 0.0
    try:
        win = json.dumps(window, ensure_ascii=False) if isinstance(window, dict) else ""
    except Exception:
        win = ""
    purpose = "smoke" if str(purpose or "").lower() == "smoke" else "full"
    return ex("""INSERT INTO run_queue(experiment_id,host_id,user_id,dataset_ids,state,
                                   created_at,priority,not_before,deadline,window_json,
                                   purpose)
                 VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
              (int(experiment_id), int(host_id), _uid(uid),
               json.dumps(list(dataset_ids or []), ensure_ascii=False), state, now(),
               prio, nb, dl, win, purpose))


def queue_position(qid):
    """G6：按「优先级降序、id 升序」排出的位置（1 起）。"""
    row = q1("SELECT id, COALESCE(priority,0) AS priority FROM run_queue WHERE id=?",
             (int(qid),))
    if not row:
        return 1
    prio = int(row.get("priority") or 0)
    n = q1("""SELECT COUNT(*) AS n FROM run_queue
              WHERE state='queued'
                AND (COALESCE(priority,0) > ?
                     OR (COALESCE(priority,0)=? AND id<?))""",
           (prio, prio, int(qid)))
    return int((n or {}).get("n") or 0) + 1


def queue_candidates(now_ts=None, limit=50):
    """G6：所有已到开始时间、尚未启动的队列项，按优先级降序、id 升序。"""
    t = now() if now_ts is None else float(now_ts)
    return [dict(r) for r in q(
        """SELECT q.*, e.title AS exp_title, COALESCE(e.project_id,0) AS project_id,
                  u.username
           FROM run_queue q
           LEFT JOIN experiments e ON e.id=q.experiment_id
           LEFT JOIN users u ON u.id=q.user_id
           WHERE q.state='queued' AND COALESCE(q.batch_id,0)=0
             AND (COALESCE(q.not_before,0)=0 OR COALESCE(q.not_before,0) <= ?)
           ORDER BY COALESCE(q.priority,0) DESC, q.id
           LIMIT ?""", (t, int(limit)))]


def queue_head(now_ts=None):
    # 流水线步骤（batch_id>0）由流水线状态机自己按依赖放行，不走通用队列
    rows = queue_candidates(now_ts=now_ts, limit=1)
    return rows[0] if rows else None


def queue_bind_batch(qid, batch_id, step_index=0):
    """把队列项挂到批次的某个步骤上（N5），级联取消靠这层归属。"""
    return ex("UPDATE run_queue SET batch_id=?, step_index=? WHERE id=?",
              (int(batch_id), int(step_index), int(qid)))


def cancel_queue_for_batch(batch_id):
    """取消批次里所有还没开始的队列项，返回条数（N5 级联取消）。"""
    return ex_n("""UPDATE run_queue SET state='cancelled', finished_at=?
                   WHERE batch_id=? AND state IN ('queued','blocked_budget')""",
                (now(), int(batch_id)))


def list_run_queue(project_id=None, uid=None, limit=50):
    where, args = ["q.state IN ('queued','running','blocked_budget')"], []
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
                 WHERE {' AND '.join(where)}
                 ORDER BY CASE q.state WHEN 'blocked_budget' THEN 0
                                      WHEN 'queued' THEN 1 ELSE 2 END, q.id
                 LIMIT ?""", tuple(args))]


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

_DONE_RUN_STATUS = ("finished", "failed", "lost", "stopped", "canceled", "cancelled")


def _run_cards(run_id):
    """一次 run 占了几张卡：以预约登记为准，没预约按 1 张算。"""
    row = q1("""SELECT COUNT(DISTINCT resource_id) AS n FROM project_gpu_reservations
                WHERE run_id=? AND resource_id>0""", (int(run_id),))
    return max(1, int(dict(row).get("n") or 0) if row else 1)


def _median(vals):
    s = sorted(vals)
    n = len(s)
    if not n:
        return 0.0
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0


def _percentile(vals, p):
    s = sorted(vals)
    if not s:
        return 0.0
    k = min(len(s) - 1, max(0, int(round((len(s) - 1) * p))))
    return s[k]


def predict_run_cost(host_id, experiment_id=None):
    """跑前成本预估：按同主机历史卡时给区间，只提示不拦截。

    优先用「本实验在该主机的历史 run」（≥3 次），否则退到该主机全部历史，
    都没有就按 1 小时保守估，并在 basis 里说明依据，避免让人误以为是模型预测。
    """
    host = q1("SELECT id, name, COALESCE(gpu_price_per_hour,0) AS price FROM hosts WHERE id=?",
              (int(host_id),))
    if not host:
        return {}
    price = float(host["price"] or 0)
    hist = q("""SELECT id, started_at, finished_at, experiment_id FROM runs
                WHERE host_id=? AND finished_at IS NOT NULL AND COALESCE(started_at,0)>0
                  AND status IN ('finished','failed')
                ORDER BY id DESC LIMIT 80""", (int(host_id),))
    pairs, same = [], []
    for r in hist:
        h = (float(r["finished_at"]) - float(r["started_at"])) / 3600.0
        if not (0 < h <= 240):      # 明显异常（挂了一周、秒退）不参与统计
            continue
        pairs.append(h)
        if experiment_id and r["experiment_id"] == int(experiment_id):
            same.append(h)
    if len(same) >= 3:
        pool, basis = same, "本实验在该主机的 %d 次运行" % len(same)
    elif pairs:
        pool, basis = pairs, "该主机近 %d 次运行" % len(pairs)
    else:
        pool, basis = [], "无同机历史，按 1 小时保守估"

    p50 = _median(pool) if pool else 1.0
    p90 = max(p50, _percentile(pool, 0.9)) if pool else 2.0
    last = q1("SELECT id FROM runs WHERE host_id=? ORDER BY id DESC LIMIT 1", (int(host_id),))
    cards = _run_cards(last["id"]) if last else 1
    return {
        "host_id": int(host_id), "host_name": host["name"] or "",
        "price": price, "cards": cards,
        "hours_p50": round(p50, 2), "hours_p90": round(p90, 2),
        "cost_p50": round(p50 * cards * price, 2),
        "cost_p90": round(p90 * cards * price, 2),
        "billable": price > 0, "basis": basis, "samples": len(pool),
    }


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
                        r.finished_at, r.heartbeat_at, r.host_id, h.name AS host_name,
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
        estimated = False
        if running:
            end = t
        elif r["finished_at"]:
            end = float(r["finished_at"])
        else:
            # lost / stopped 之类没有 finished_at：用心跳兜底（最后一个还活着的时刻），
            # 心跳也没有才退化到 started_at（0 小时），并标记 estimated 让上层单独提示
            end = float(r["heartbeat_at"] or r["started_at"])
            estimated = bool(r["heartbeat_at"])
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
            "estimated": estimated,   # 没有 finished_at，卡时按心跳推算
        })
    return out


def batch_cost(batch_id, metric=""):
    """A5：批量成本归因 —— 每组花费 + 参数组合，可选带指标时算「每提升 1 个点花多少钱」。"""
    batch = q1("SELECT experiment_id FROM run_batches WHERE id=?", (int(batch_id),))
    if not batch:
        return {}
    eid = int(batch["experiment_id"])
    gpu = {x["run_id"]: float(x["cost"] or 0)
           for x in gpu_cost_rows(experiment_id=eid)}
    llm = {int(r["run_id"]): float(r["c"] or 0) for r in q(
        """SELECT run_id, SUM(cost) AS c FROM usage_log
            WHERE run_id IN (SELECT id FROM runs WHERE batch_id=?)
            GROUP BY run_id""", (int(batch_id),))}
    values = {}
    if metric:
        for m in q("""SELECT run_id, value FROM metrics
                       WHERE name=? AND run_id IN (SELECT id FROM runs WHERE batch_id=?)
                         AND id=(SELECT MAX(id) FROM metrics m2
                                  WHERE m2.run_id=metrics.run_id AND m2.name=metrics.name)""",
                   (str(metric), int(batch_id))):
            values[int(m["run_id"])] = float(m["value"] or 0)
    items = []
    for r in q("""SELECT id, status, params_json FROM runs
                   WHERE batch_id=? ORDER BY id""", (int(batch_id),)):
        rid = int(r["id"])
        try:
            params = json.loads(r["params_json"] or "{}")
        except Exception:
            params = {}
        item = {"run_id": rid, "status": r["status"], "params": params,
                "cost": round(gpu.get(rid, 0.0) + llm.get(rid, 0.0), 4)}
        if metric:
            item["metric"] = values.get(rid)
        items.append(item)
    total = round(sum(x["cost"] for x in items), 4)
    out = {"batch_id": int(batch_id), "experiment_id": eid, "metric": metric,
           "runs": items, "total_cost": total,
           "avg_cost": round(total / len(items), 4) if items else 0.0,
           "groups": len(items)}
    scored = [x for x in items if x.get("metric") is not None]
    if len(scored) >= 2:
        best = max(scored, key=lambda x: x["metric"])
        worst = min(scored, key=lambda x: x["metric"])
        gain = round(best["metric"] - worst["metric"], 6)
        out["best"] = best
        out["worst"] = worst
        out["gain"] = gain
        # 整批花费 / 提升幅度：回答「多花 10 小时换 0.3 个点值不值」
        out["cost_per_gain"] = round(total / gain, 4) if gain > 0 else None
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

_GPU_SAMPLE_FIELDS = ("run_id", "experiment_id", "host_id", "gpu_index",
                      "name", "util", "mem_used_mb", "mem_total_mb",
                      "power_w", "power_limit_w", "ts")


def _num_or_none(v):
    """采样数值：非数字 / NaN / Inf 一律 None；NaN 不能被当成 0 写进能耗。"""
    if v is None or isinstance(v, bool):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def add_gpu_samples(rows):
    """批量写入 GPU 采样（monitor 在内存里攒一批再落库）。返回写入条数。"""
    if not rows:
        return 0
    payload = []
    for r in rows:
        util = _num_or_none(r.get("util"))
        power = _num_or_none(r.get("power_w"))
        limit = _num_or_none(r.get("power_limit_w"))
        payload.append(tuple([
            r.get("run_id"), r.get("experiment_id"), r.get("host_id"),
            r.get("gpu_index"), str(r.get("name") or ""), util,
            r.get("mem_used_mb"), r.get("mem_total_mb"), power, limit,
            r.get("ts") or now(),
        ]))
    conn = get_conn()
    conn.executemany(
        "INSERT INTO gpu_samples(run_id, experiment_id, host_id, gpu_index, name, "
        "util, mem_used_mb, mem_total_mb, power_w, power_limit_w, ts) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)", payload)
    conn.commit()
    return len(payload)


def gpu_series(run_id, limit=600):
    """某个 run 的 GPU 采样（时间升序，最多 limit 条）。"""
    rows = q("SELECT gpu_index, name, util, mem_used_mb, mem_total_mb, "
             "power_w, power_limit_w, ts "
             "FROM gpu_samples WHERE run_id=? ORDER BY ts DESC LIMIT ?",
             (int(run_id), max(1, int(limit))))
    return [dict(r) for r in reversed(rows)]


def gpu_daily(run_id):
    """某 run 归档后的按天聚合（原始采样被清理后仍能看趋势与能耗）。"""
    return [dict(r) for r in q(
        "SELECT day, gpu_index, samples, util_avg, util_max, mem_max_mb, energy_wh "
        "FROM gpu_samples_daily WHERE run_id=? ORDER BY day", (int(run_id),))]


def _trapezoid_wh(points):
    """按相邻采样点功率做梯形积分（Wh）。

    points: [(ts, power_w), ...]。power 为空的行不参与积分；跨过缺失点时
    不把前后两个有效点直接连起来，避免补造数据。
    """
    pts = sorted(((float(t), _num_or_none(p)) for t, p in (points or [])
                  if t is not None), key=lambda x: x[0])
    total = 0.0
    prev = None
    for ts, power in pts:
        if power is None:
            prev = None
            continue
        if prev is not None and ts > prev[0]:
            dt = ts - prev[0]
            if dt <= 3600:      # 单段间隔过长（掉线 / 重启）不计入，避免把空档算成满功率
                total += (prev[1] + power) / 2.0 * dt / 3600.0
        prev = (ts, power)
    return round(total, 6)


def compact_gpu_samples(keep_days=7):
    """超过保留期的采样压成按天聚合再删除原始行，返回 (聚合行数, 删除行数)。

    J5：压缩前按 run / 天 / 卡用梯形积分算 Wh 写入 gpu_samples_daily.energy_wh；
    没有功率的旧数据 energy_wh 保持 NULL（不伪造能耗）。
    """
    cutoff = now() - max(1, int(keep_days)) * 86400
    rows = q("""SELECT run_id, date(ts,'unixepoch','localtime') AS day, gpu_index,
                       COUNT(*) AS samples, AVG(util) AS util_avg,
                       MAX(util) AS util_max, MAX(mem_used_mb) AS mem_max_mb
                FROM gpu_samples WHERE ts < ?
                GROUP BY run_id, day, gpu_index""", (cutoff,))
    if not rows:
        return (0, 0)
    energy = {}
    raw = q("""SELECT run_id, date(ts,'unixepoch','localtime') AS day, gpu_index,
                      ts, power_w FROM gpu_samples WHERE ts < ?
               ORDER BY run_id, gpu_index, ts""", (cutoff,))
    buckets = {}
    for r in raw:
        key = (r["run_id"], r["day"], r["gpu_index"])
        buckets.setdefault(key, []).append((r["ts"], r["power_w"]))
    for key, pts in buckets.items():
        if any(p is not None for _, p in pts):
            energy[key] = _trapezoid_wh(pts)
    conn = get_conn()
    conn.executemany(
        """INSERT INTO gpu_samples_daily(run_id, day, gpu_index, samples,
                                         util_avg, util_max, mem_max_mb, energy_wh)
           VALUES(?,?,?,?,?,?,?,?)
           ON CONFLICT(run_id, day, gpu_index) DO UPDATE SET
             samples=excluded.samples, util_avg=excluded.util_avg,
             util_max=excluded.util_max, mem_max_mb=excluded.mem_max_mb,
             energy_wh=CASE
               WHEN excluded.energy_wh IS NULL THEN gpu_samples_daily.energy_wh
               ELSE COALESCE(gpu_samples_daily.energy_wh, 0) + excluded.energy_wh END""",
        [(r["run_id"], r["day"], r["gpu_index"], r["samples"], r["util_avg"],
          r["util_max"], r["mem_max_mb"],
          energy.get((r["run_id"], r["day"], r["gpu_index"])))
         for r in rows])
    deleted = conn.execute("DELETE FROM gpu_samples WHERE ts < ?", (cutoff,)).rowcount
    conn.commit()
    return (len(rows), int(deleted or 0))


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


def create_agent_task(uid, host_id, goal, cwd="", context="", model=""):
    ts = now()
    tid = ex("INSERT INTO agent_tasks(user_id,host_id,goal,status,cwd,context,model,"
             "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
             (_uid(uid), host_id, (goal or "")[:2000], "planning", cwd or "",
              (context or "")[:2000], (model or "")[:120], ts, ts))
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
                    est_hours=0, note="", status="planned", shared=1, uid=None):
    """新建一条计划；日期或标题非法返回 None。shared=0 表示不参与日历共享。"""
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
        (user_id,plan_date,title,project_id,experiment_id,est_hours,status,note,shared,created_at,updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (u, day, name, pid, eid, hours, st, str(note or "")[:1000],
         1 if shared else 0, t, t))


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
    if "shared" in fields:
        data["shared"] = 1 if fields["shared"] else 0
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


def list_shared_plans(owner_uid, start, end):
    """H5：某个用户「愿意共享」的计划，只返回给好友/只读链接看的三个字段。

    note（完成结果 / 没做的原因）、project_id、experiment_id 一律不返回。
    """
    rows = [dict(r) for r in q(
        """SELECT plan_date, title, status, est_hours
           FROM exp_plans
           WHERE user_id=? AND shared=1 AND plan_date>=? AND plan_date<=?
           ORDER BY plan_date, id""",
        (int(owner_uid), str(start), str(end)))]
    return rows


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


# ==================== E3 指标导出（CSV） ====================

def experiment_runs(eid):
    """实验下的 run 概况，供导出表头与「选哪个 run」下拉用。"""
    return [dict(r) for r in q(
        """SELECT id, status, started_at, finished_at, git_sha
           FROM runs WHERE experiment_id=? ORDER BY id""", (int(eid),))]


def metrics_long(eid, run_id=None, limit=None):
    """长表导出：一行一个指标点（run / metric / step / value / ts）。"""
    sql = """SELECT m.id AS id, r.id AS run_id, m.name AS metric,
                    m.value, m.step, m.ts
             FROM metrics m JOIN runs r ON r.id=m.run_id
             WHERE r.experiment_id=?"""
    args = [int(eid)]
    if run_id:
        sql += " AND r.id=?"
        args.append(int(run_id))
    sql += " ORDER BY m.run_id, m.step, m.name"
    if limit:
        sql += " LIMIT ?"
        args.append(int(limit))
    return [dict(r) for r in q(sql, tuple(args))]


def metrics_wide(eid, metrics=None, run_id=None, max_rows=20000):
    """宽表导出：每个 step 一行，指标名做列。

    多 run 时列名带 `#runid` 后缀（不同 run 的同名指标不能混在一列）。
    返回 (header, rows)；rows 是 list[list]，直接喂 csv.writer。
    """
    rows = metrics_long(eid, run_id=run_id, limit=max_rows)
    names = [str(x).strip() for x in (metrics or []) if str(x).strip()]
    multi = len({r["run_id"] for r in rows}) > 1
    cols, table = [], {}
    for r in rows:
        if names and r["metric"] not in names:
            continue
        col = f'{r["metric"]}#{r["run_id"]}' if multi else r["metric"]
        if col not in cols:
            cols.append(col)
        key = (r["run_id"], r["step"]) if multi else r["step"]
        cell = table.setdefault(key, {"run": r["run_id"], "step": r["step"]})
        cell[col] = r["value"]
    header = (["run", "step"] if multi else ["step"]) + cols
    body = [[row.get(h) for h in header]
            for row in sorted(table.values(), key=lambda d: (d["run"], d["step"]))]
    return header, body


# ==================== E8 跨实验对比 ====================

def _as_obj(raw, want=dict):
    try:
        val = json.loads(raw or ("{}" if want is dict else "[]"))
    except Exception:
        return want()
    return val if isinstance(val, want) else want()


def _dist(nums):
    """均值 / 中位数 / 样本标准差（n=1 时标准差记 0，不报错）。"""
    import math
    import statistics
    n = len(nums)
    mean = statistics.fmean(nums)
    sd = statistics.stdev(nums) if n > 1 else 0.0
    return {"n": n, "mean": mean, "median": statistics.median(nums), "std": sd,
            "min": min(nums), "max": max(nums), "last": nums[-1],
            "ci95": (1.96 * sd / math.sqrt(n)) if n > 1 else 0.0}


def batch_param_keys(run_ids):
    """A2：这些 run 所属批量网格扫描过的参数名。

    同一 `run_batches` 内、只差扫描参数的 run 属合法比较组，
    判定可比性时把这些键放进白名单，避免把合法参数扫描误杀成 blocker。
    """
    ids = [int(x) for x in (run_ids or []) if str(x).isdigit()]
    if not ids:
        return set()
    keys = set()
    ph = ",".join("?" * len(ids))
    bids = [r["batch_id"] for r in q(
        f"SELECT DISTINCT batch_id FROM runs WHERE id IN ({ph}) AND COALESCE(batch_id,0)>0",
        tuple(ids)) if r["batch_id"]]
    if not bids:
        return keys
    ph = ",".join("?" * len(bids))
    for row in q(f"SELECT matrix_json FROM run_batches WHERE id IN ({ph})", tuple(bids)):
        matrix = _as_obj(row["matrix_json"], dict)
        keys.update(str(k) for k in matrix)
    return keys


def compare_experiments(ids, uid=None, series_limit=400, max_exps=5, max_runs=50):
    """E8：跨实验对比（2–5 个实验）。

    返回 None 表示数量不合法或无权访问（两种情况对调用方都是 400/404，不泄露存在性）。
    每个实验用「已结束 run 的最后一次指标值」算分布，代表 run（最新 finished）出曲线，
    另外给一组可比性检查：数据版本 / seed / 环境 / 代码快照 / run 数。
    """
    eids = []
    for x in ids or []:
        try:
            v = int(x)
        except (TypeError, ValueError):
            continue
        if v > 0 and v not in eids:
            eids.append(v)
    if not 2 <= len(eids) <= int(max_exps):
        return None
    exps = []
    for eid in eids:
        e = get_experiment(eid, uid=uid)
        if not e:
            return None
        exps.append(dict(e))

    runs_by, per_run = {}, {}
    for e in exps:
        rs = [dict(r) for r in q(
            "SELECT * FROM runs WHERE experiment_id=? ORDER BY id DESC LIMIT ?",
            (e["id"], int(max_runs)))]
        rs.reverse()
        runs_by[e["id"]] = rs
    all_rids = [r["id"] for rs in runs_by.values() for r in rs]
    for i in range(0, len(all_rids), 500):
        chunk = all_rids[i:i + 500]
        ph = ",".join("?" * len(chunk))
        for row in q(f"SELECT run_id,name,value FROM metrics WHERE run_id IN ({ph}) "
                     f"ORDER BY id", tuple(chunk)):
            if row["value"] is None:
                continue
            per_run.setdefault(row["run_id"], {})[row["name"]] = float(row["value"])

    items, seen = [], {}      # seen: 指标名 -> 出现过的实验 id
    for e in exps:
        rs = runs_by[e["id"]]
        finished = [r for r in rs if r["status"] == "finished"]
        vals = {}
        for r in finished:
            for name, v in (per_run.get(r["id"]) or {}).items():
                vals.setdefault(name, []).append(v)
        metrics = {}
        for name, arr in vals.items():
            agg = _dist(arr)
            metrics[name] = {k: (round(v, 6) if isinstance(v, float) else v)
                             for k, v in agg.items()}
            seen.setdefault(name, []).append(e["id"])
        rep = finished[-1] if finished else (rs[-1] if rs else None)
        env = _as_obj(rep["env_json"] if rep else "", dict)
        datasets = _as_obj(rep["dataset_json"] if rep else "", list)
        series = {}
        if rep:
            for name, pts in metrics_series(rep["id"]).items():
                series[name] = [[(p["s"] if p["s"] is not None else i), p["v"]]
                                for i, p in enumerate(pts)][-int(series_limit):]
        items.append({
            "id": e["id"], "title": e.get("title") or ("实验 #%d" % e["id"]),
            "status": e.get("status") or "", "project_name": e.get("project_name") or "",
            "git_sha": (rep or {}).get("git_sha") or "",
            "run_count": len(rs), "finished_count": len(finished),
            "rep_run_id": (rep or {}).get("id"), "rep_at": (rep or {}).get("finished_at"),
            "seed": env.get("seed"), "python": env.get("python") or env.get("python_version") or "",
            "gpu": env.get("gpu") or env.get("gpu_name") or "",
            "datasets": [d for d in datasets if isinstance(d, dict)],
            "metrics": metrics, "series": series,
        })

    metric_names = sorted(seen, key=lambda n: (-len(seen[n]), n))
    missing = {n: [e["id"] for e in exps if e["id"] not in seen[n]]
               for n in metric_names if len(seen[n]) < len(exps)}

    def _same(key, label, severity, note, fmt=lambda v: "" if v is None else str(v)):
        detail = {str(it["id"]): fmt(it.get(key)) for it in items}
        filled = [v for v in detail.values() if v not in ("", "None", "-")]
        if not filled:
            # 两边都没记录：这一项没法校验，但不该当成「不一致」拦人
            return {"key": key, "label": label, "severity": "info", "ok": True,
                    "unchecked": True, "detail": detail, "note": ""}
        ok = len(set(filled)) == 1 and len(filled) == len(detail)
        return {"key": key, "label": label, "severity": severity, "ok": ok,
                "unchecked": False, "detail": detail, "note": "" if ok else note}

    checks = [
        _same("seed", "随机种子", "block", "seed 不同，只能看趋势，不能当作方差来源"),
        _same("python", "Python 版本", "block", "Python 版本不同，依赖与数值可能有差异"),
        _same("gpu", "GPU / CUDA", "block", "GPU 或 CUDA 不同，耗时不可比，数值也可能波动"),
        _same("git_sha", "代码快照", "info",
              "代码快照不同（多半是方法差异），归因时注意区分「方法」与「超参」"),
    ]
    # 数据版本：按 run 绑定的数据集清单逐名比对
    ds = dataset_version_conflicts({str(e["id"]): runs_by[e["id"]] for e in exps})
    checks.insert(0, {
        "key": "dataset", "label": "数据集版本", "severity": "block",
        "unchecked": False, "ok": ds["comparable"],
        "detail": {c["name"]: "；".join(
            "%s=%s" % (g, ",".join(v)) for g, v in sorted(c["groups"].items()))
            for c in ds["conflicts"]},
        "note": "" if ds["comparable"] else
                "数据集版本不一致：%s" % "、".join(c["name"] for c in ds["conflicts"]),
    })
    thin = [it for it in items if it["finished_count"] < 2]
    checks.append({
        "key": "runs", "label": "run 数", "severity": "warn",
        "unchecked": False, "ok": not thin,
        "detail": {str(it["id"]): "%d 个已结束 run" % it["finished_count"] for it in items},
        "note": "" if not thin else
                "有实验只有 %s 个已结束 run，均值等于单次结果，没有方差"
                % "、".join(str(it["finished_count"]) for it in thin),
    })

    warnings = [c["note"] for c in checks if c["note"]]
    if missing:
        warnings.append("有指标只在部分实验里出现：%s"
                        % "、".join("%s（缺 %s）" % (n, "、".join("#%d" % i for i in ids))
                                    for n, ids in list(missing.items())[:6]))
    # A2：同一套判定也给一份「能否做检验」的门禁结论；checks 保留给对比页现有渲染
    try:
        from core.analysis import comparability as _cmp
        comp = _cmp.compare_groups({str(e["id"]): runs_by[e["id"]] for e in exps},
                                   grid_whitelist=batch_param_keys(all_rids))
    except Exception:
        comp = {}
    return {
        "ids": eids,
        "experiments": items,
        "metric_names": metric_names,
        "missing": missing,
        "checks": checks,
        "comparable": all(c["ok"] for c in checks if c["severity"] == "block"),
        "warnings": warnings,
        "comparability": comp,
        "level": comp.get("level", ""),
        "test_allowed": comp.get("test_allowed", True),
    }


# ==================== E6 站内通知中心 ====================

def add_notification(user_id, title, kind="system", body="", link=""):
    """写一条站内通知（铃铛未读数 +1）；user_id 为 0 时静默丢弃。"""
    try:
        uid = int(user_id or 0)
    except (TypeError, ValueError):
        return 0
    if uid <= 0 or not str(title or "").strip():
        return 0
    return ex("""INSERT INTO notifications(user_id,kind,title,body,link,read_at,ts)
                 VALUES(?,?,?,?,?,0,?)""",
              (uid, str(kind or "")[:40], str(title)[:200], str(body or "")[:600],
               str(link or "")[:300], now()))


def notify_many(user_ids, title, kind="system", body="", link=""):
    """批量写入（项目成员广播），返回条数。"""
    n = 0
    for uid in {int(x) for x in (user_ids or []) if int(x or 0) > 0}:
        n += 1 if add_notification(uid, title, kind, body, link) else 0
    return n


def _notification_where(uid, unread_only=False, kind="", experiment_id=None):
    u = _uid(uid)
    where, args = ["user_id=?"], [u]
    if unread_only:
        where.append("COALESCE(read_at,0)=0")
    if kind:
        where.append("kind=?")
        args.append(str(kind)[:40])
    if experiment_id:
        # 通知本身没有 experiment_id 列，靠写入时的深链 /exp/<id> 过滤
        where.append("(link=? OR link LIKE ?)")
        args.extend(["/exp/%d" % int(experiment_id), "/exp/%d#%%" % int(experiment_id)])
    return where, args


def list_notifications(uid=None, limit=20, unread_only=False, offset=0, kind="",
                       experiment_id=None):
    where, args = _notification_where(uid, unread_only=unread_only, kind=kind,
                                      experiment_id=experiment_id)
    sql = "SELECT * FROM notifications WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
    args.extend([max(1, int(limit)), max(0, int(offset or 0))])
    return [dict(r) for r in q(sql, tuple(args))]


def count_notifications(uid=None, unread_only=False, kind="", experiment_id=None):
    where, args = _notification_where(uid, unread_only=unread_only, kind=kind,
                                      experiment_id=experiment_id)
    row = q1("SELECT COUNT(*) AS n FROM notifications WHERE " + " AND ".join(where),
             tuple(args))
    return int((row or {}).get("n") or 0)


def notification_kinds(uid=None):
    """R4：当前账号出现过的通知类型，用于「全部通知」页的类型筛选。"""
    return [r["kind"] for r in q(
        "SELECT kind, COUNT(*) AS n FROM notifications WHERE user_id=? "
        "GROUP BY kind ORDER BY n DESC", (_uid(uid),)) if r["kind"]]


def unread_notification_count(uid=None):
    u = _uid(uid)
    row = q1("""SELECT COUNT(*) AS n FROM notifications
                WHERE user_id=? AND COALESCE(read_at,0)=0""", (u,))
    return int(row["n"] or 0) if row else 0


def mark_notifications_read(uid=None, ids=None):
    u = _uid(uid)
    if ids:
        marks = ",".join("?" * len(ids))
        return ex_n(f"""UPDATE notifications SET read_at=? WHERE user_id=? AND id IN ({marks})""",
                    (now(), u, *[int(i) for i in ids]))
    return ex_n("UPDATE notifications SET read_at=? WHERE user_id=? AND COALESCE(read_at,0)=0",
                (now(), u))


def prune_notifications(days=30):
    """只保留最近 N 天，已读的优先清（避免表无限涨）。"""
    return ex_n("DELETE FROM notifications WHERE COALESCE(ts,0)<?", (now() - float(days) * 86400,))


def notify_project_members(pid, title, kind="project", body="", link="", exclude=0):
    """给项目全体成员发通知（排除操作者本人）。"""
    rows = q("SELECT user_id FROM project_members WHERE project_id=?", (int(pid),))
    return notify_many([r["user_id"] for r in rows if int(r["user_id"]) != int(exclude or 0)],
                       title, kind, body, link)


# ==================== E9 登录设备 ====================

def create_user_session(uid, ip="", ua=""):
    """新建一条登录设备记录，返回 sid（调用方存进 Flask session）。"""
    sid = secrets.token_hex(16)
    ts = now()
    ex("""INSERT INTO user_sessions(sid,user_id,ip,ua,created_at,last_seen,revoked_at)
          VALUES(?,?,?,?,?,?,0)""",
       (sid, _uid(uid), str(ip or "")[:60], str(ua or "")[:200], ts, ts))
    return sid


def session_alive(sid, uid=None):
    """会话是否仍未撤销（被踢下线后立即失效）；顺手做 60 秒节流的活跃时间更新。"""
    if not sid:
        return False
    row = q1("""SELECT user_id, revoked_at, COALESCE(last_seen,0) AS last_seen
                FROM user_sessions WHERE sid=?""", (str(sid),))
    if not row or float(row["revoked_at"] or 0):
        return False
    if uid is not None and int(row["user_id"]) != _uid(uid):
        return False
    t = now()
    if t - float(row["last_seen"] or 0) > 60:
        ex("UPDATE user_sessions SET last_seen=? WHERE sid=?", (t, str(sid)))
    return True


def touch_user_session(sid, uid=None):
    """更新最近活跃时间，返回会话是否仍然有效（未撤销）。"""
    if not sid:
        return False
    row = q1("SELECT sid,user_id,revoked_at FROM user_sessions WHERE sid=?", (str(sid),))
    if not row or float(row["revoked_at"] or 0):
        return False
    if uid is not None and int(row["user_id"]) != _uid(uid):
        return False
    ex("UPDATE user_sessions SET last_seen=? WHERE sid=?", (now(), str(sid)))
    return True


def list_user_sessions(uid=None):
    u = _uid(uid)
    return [dict(r) for r in q(
        """SELECT sid,ip,ua,created_at,last_seen,revoked_at FROM user_sessions
           WHERE user_id=? AND COALESCE(revoked_at,0)=0 ORDER BY last_seen DESC""", (u,))]


def revoke_user_session(sid, uid=None):
    u = _uid(uid)
    return ex_n("UPDATE user_sessions SET revoked_at=? WHERE sid=? AND user_id=?",
                (now(), str(sid), u))


def revoke_other_sessions(uid=None, keep_sid=""):
    u = _uid(uid)
    return ex_n("""UPDATE user_sessions SET revoked_at=?
                   WHERE user_id=? AND sid<>? AND COALESCE(revoked_at,0)=0""",
                (now(), u, str(keep_sid or "")))


def prune_user_sessions(days=90):
    return ex_n("""DELETE FROM user_sessions
                   WHERE COALESCE(last_seen,0)<? OR COALESCE(revoked_at,0)>0""",
                (now() - float(days) * 86400,))


# ==================== E9 API token 作用域 ====================

def user_security(uid=None):
    """账号安全页要的一次性快照：token 状态 + 2FA 状态。"""
    u = _uid(uid)
    row = q1("""SELECT (CASE WHEN COALESCE(api_token_hash,'')<>'' THEN 1 ELSE 0 END) AS has_token,
                       COALESCE(token_scope,'write') AS token_scope,
                       COALESCE(token_expires_at,0) AS token_expires_at,
                       COALESCE(totp_secret,'') AS totp_secret,
                       COALESCE(totp_enabled,0) AS totp_enabled
                FROM users WHERE id=?""", (u,))
    return dict(row) if row else {}


def set_token_policy(uid=None, scope="write", days=0):
    """设置当前 token 的作用域与有效期（days=0 表示长期）。"""
    u = _uid(uid)
    scope = "read" if str(scope).lower() == "read" else "write"
    exp = now() + float(days) * 86400 if int(days or 0) > 0 else 0
    return ex_n("UPDATE users SET token_scope=?, token_expires_at=? WHERE id=?", (scope, exp, u))


def save_totp_secret(uid=None, secret="", enabled=False):
    u = _uid(uid)
    return ex_n("UPDATE users SET totp_secret=?, totp_enabled=? WHERE id=?",
                (str(secret or ""), 1 if enabled else 0, u))


# ==================== E7 平台级预算 ====================

def platform_usage(month=None):
    """平台本月总花费（LLM + GPU），与 project_usage 对齐口径。"""
    month = month or time.strftime("%Y-%m")
    try:
        start = time.mktime(time.strptime(month + "-01", "%Y-%m-%d"))
    except ValueError:
        start = 0
    llm = q1("""SELECT COALESCE(SUM(cost),0) AS cost,
                       COALESCE(SUM(total_tokens),0) AS tokens
                FROM usage_log WHERE COALESCE(ts,0)>=?""", (start,))
    gpu_cost = 0.0
    for r in gpu_cost_rows():
        if float(r.get("started_at") or 0) >= start:
            gpu_cost += float(r.get("cost") or 0)
    return {"month": month,
            "llm_cost": round(float((llm or {}).get("cost") or 0), 4),
            "gpu_cost": round(gpu_cost, 4),
            "cost": round(float((llm or {}).get("cost") or 0) + gpu_cost, 4),
            "tokens": int((llm or {}).get("tokens") or 0)}


# ==================== E4 全局搜索 ====================

def _like(keyword):
    k = str(keyword or "").strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{k}%"


_FTS_FLAG = {"checked": False, "ok": False}


def fts_enabled():
    """FTS5 索引是否可用（迁移里建表失败时为 False，搜索走 LIKE）。"""
    if _FTS_FLAG["checked"]:
        return _FTS_FLAG["ok"]
    ok = False
    try:
        row = q1("SELECT value FROM schema_meta WHERE key='search_fts'")
        ok = bool(row) and str(row.get("value")) == "1"
    except Exception:
        ok = False
    _FTS_FLAG["checked"], _FTS_FLAG["ok"] = True, ok
    return ok


def rebuild_search_index():
    """手动重建 FTS 索引，返回索引条数。"""
    conn = get_conn()
    n = _search_fts_rebuild(conn)
    conn.commit()
    return n


def _fts_ids(keyword, kind, limit=200):
    """FTS 召回主键（按相关度排序）；不可用、短词或无命中都返回 None 表示走 LIKE。"""
    kw = str(keyword or "").strip()
    if not fts_enabled() or len(kw) < 3:
        return None
    expr = '"' + kw.replace('"', '""') + '"'
    try:
        rows = q("SELECT ref_id FROM search_fts WHERE search_fts MATCH ? AND kind=? "
                 "ORDER BY rank LIMIT ?", (expr, kind, max(20, int(limit))))
    except Exception as exc:
        logging.getLogger(__name__).warning("FTS 查询失败，回退 LIKE：%s", exc)
        return None
    ids = [int(r["ref_id"]) for r in rows]
    # 无命中时同样回落 LIKE：unicode61 对中文整串分词，可能漏掉子串匹配
    return ids or None


def _order_by_ids(rows, ids, n):
    """按 FTS 的相关度顺序整理结果，并截到 n 条。"""
    by_id = {r["id"]: dict(r) for r in rows}
    return [by_id[i] for i in ids if i in by_id][:n]


def search_all(uid=None, keyword="", limit=6, offset=0):
    """⌘K 全局搜索：实验 / 项目 / 结论 / run / 服务器 / 数据集 / 想法 / 文献。

    有 FTS5 时先用它召回主键（相关度排序），再回主表做权限过滤；
    索引不可用或查询短于 3 字时退回 LIKE。R5：支持 offset，供「全部结果」页翻页。
    第 21 版 F2：新增 hosts / datasets / ideas / refs 四类，均走 LIKE 与现有权限口径。
    """
    kw = str(keyword or "").strip()
    if not kw:
        return {"experiments": [], "projects": [], "conclusions": [], "runs": [],
                "hosts": [], "datasets": [], "ideas": [], "refs": []}
    q_ = _like(kw)
    u = _uid(uid)
    n = max(1, min(20, int(limit or 6)))
    off = max(0, int(offset or 0))

    exp_ids = _fts_ids(kw, "experiment", off + n)
    prj_ids = _fts_ids(kw, "project", off + n)
    con_ids = _fts_ids(kw, "conclusion", off + n)

    exps_sql = f"""SELECT e.id, e.title, e.status, COALESCE(p.name,'') AS project_name
                   FROM experiments e LEFT JOIN projects p ON p.id=e.project_id
                   WHERE {_accessible_exp_sql('e')}
                     AND COALESCE(e.deleted_at,0)=0 AND COALESCE(p.deleted_at,0)=0 AND """
    if exp_ids:
        ph = ",".join("?" * len(exp_ids))
        exps = _order_by_ids(q(exps_sql + f"e.id IN ({ph})", (u, u) + tuple(exp_ids)),
                             exp_ids, n + off)[off:]
    else:
        exps = [dict(r) for r in q(
            exps_sql + "(e.title LIKE ? ESCAPE '\\' OR COALESCE(e.innovation,'') LIKE ? ESCAPE '\\') "
            "ORDER BY e.id DESC LIMIT ? OFFSET ?", (u, u, q_, q_, n, off))]

    prj_sql = f"""SELECT p.id, p.name, COALESCE(p.description,'') AS description
                   FROM projects p JOIN project_members pm ON pm.project_id=p.id
                   WHERE pm.user_id=? AND COALESCE(p.archived,0)=0
                     AND COALESCE(p.deleted_at,0)=0 AND """
    if prj_ids:
        ph = ",".join("?" * len(prj_ids))
        projects = _order_by_ids(q(prj_sql + f"p.id IN ({ph})", (u,) + tuple(prj_ids)),
                                 prj_ids, n + off)[off:]
    else:
        projects = [dict(r) for r in q(
            prj_sql + "(p.name LIKE ? ESCAPE '\\' OR COALESCE(p.description,'') LIKE ? ESCAPE '\\') "
            "ORDER BY p.id DESC LIMIT ? OFFSET ?", (u, q_, q_, n, off))]

    con_sql = f"""SELECT c.id, c.source_experiment_id AS experiment_id,
                          c.title, COALESCE(c.body,'') AS body, e.title AS exp_title
                   FROM conclusions c JOIN experiments e ON e.id=c.source_experiment_id
                   WHERE {_accessible_exp_sql('e')} AND COALESCE(e.deleted_at,0)=0 AND """
    if con_ids:
        ph = ",".join("?" * len(con_ids))
        concls = _order_by_ids(q(con_sql + f"c.id IN ({ph})", (u, u) + tuple(con_ids)),
                               con_ids, n + off)[off:]
    else:
        concls = [dict(r) for r in q(
            con_sql + "(c.title LIKE ? ESCAPE '\\' OR COALESCE(c.body,'') LIKE ? ESCAPE '\\') "
            "ORDER BY c.id DESC LIMIT ? OFFSET ?", (u, u, q_, q_, n, off))]

    runs = []
    for r in q(f"""SELECT r.id, r.status, r.experiment_id, e.title AS exp_title
                   FROM runs r JOIN experiments e ON e.id=r.experiment_id
                   WHERE {_accessible_exp_sql('e')} AND COALESCE(e.deleted_at,0)=0
                     AND (CAST(r.id AS TEXT) LIKE ? ESCAPE '\\'
                          OR COALESCE(r.remote_dir,'') LIKE ? ESCAPE '\\')
                   ORDER BY r.id DESC LIMIT ? OFFSET ?""", (u, u, q_, q_, n, off)):
        runs.append(dict(r))

    # F2：主机只按 user_id 隔离；项目内数据沿用「项目成员或 owner」的现有口径，
    # 并且只返回未删除、未归档项目下的内容（与 list_projects 默认视图一致）。
    hosts = [dict(r) for r in q(
        "SELECT id, name, name AS title, host, port, COALESCE(kind,'ssh') AS kind "
        "FROM hosts WHERE user_id=? "
        "AND (name LIKE ? ESCAPE '\\' OR host LIKE ? ESCAPE '\\') "
        "ORDER BY id DESC LIMIT ? OFFSET ?", (u, q_, q_, n, off))]

    ds_sql = """SELECT d.id, d.project_id, d.name, d.name AS title,
                       COALESCE(d.version,'') AS version, COALESCE(d.paper,'') AS paper,
                       COALESCE(d.url,'') AS url, COALESCE(d.status,'') AS status,
                       COALESCE(p.name,'') AS project_name
                FROM project_datasets d JOIN projects p ON p.id=d.project_id
                WHERE COALESCE(p.deleted_at,0)=0 AND COALESCE(p.archived,0)=0
                  AND (p.owner_id=? OR EXISTS(SELECT 1 FROM project_members pm
                                              WHERE pm.project_id=p.id AND pm.user_id=?))
                  AND (d.name LIKE ? ESCAPE '\\' OR COALESCE(d.version,'') LIKE ? ESCAPE '\\'
                       OR COALESCE(d.paper,'') LIKE ? ESCAPE '\\'
                       OR COALESCE(d.evidence,'') LIKE ? ESCAPE '\\'
                       OR COALESCE(d.url,'') LIKE ? ESCAPE '\\')
                ORDER BY d.id DESC LIMIT ? OFFSET ?"""
    datasets = [dict(r) for r in q(ds_sql, (u, u, q_, q_, q_, q_, q_, n, off))]

    idea_sql = """SELECT i.id, i.project_id, i.title, COALESCE(i.pitch,'') AS pitch,
                         COALESCE(i.tags,'') AS tags, COALESCE(i.status,'') AS status,
                         COALESCE(p.name,'') AS project_name
                  FROM research_ideas i JOIN projects p ON p.id=i.project_id
                  WHERE COALESCE(p.deleted_at,0)=0 AND COALESCE(p.archived,0)=0
                    AND (p.owner_id=? OR EXISTS(SELECT 1 FROM project_members pm
                                                WHERE pm.project_id=p.id AND pm.user_id=?))
                    AND (i.title LIKE ? ESCAPE '\\' OR COALESCE(i.pitch,'') LIKE ? ESCAPE '\\'
                         OR COALESCE(i.detail,'') LIKE ? ESCAPE '\\'
                         OR COALESCE(i.tags,'') LIKE ? ESCAPE '\\')
                  ORDER BY COALESCE(i.updated_at,0) DESC, i.id DESC LIMIT ? OFFSET ?"""
    ideas = [dict(r) for r in q(idea_sql, (u, u, q_, q_, q_, q_, n, off))]

    ref_sql = """SELECT r.id, r.project_id, r.title, COALESCE(r.authors,'') AS authors,
                        r.year, COALESCE(r.venue,'') AS venue, COALESCE(r.tags,'') AS tags,
                        COALESCE(p.name,'') AS project_name
                 FROM refs r JOIN projects p ON p.id=r.project_id
                 WHERE COALESCE(p.deleted_at,0)=0 AND COALESCE(p.archived,0)=0
                   AND (p.owner_id=? OR EXISTS(SELECT 1 FROM project_members pm
                                               WHERE pm.project_id=p.id AND pm.user_id=?))
                   AND (r.title LIKE ? ESCAPE '\\' OR COALESCE(r.authors,'') LIKE ? ESCAPE '\\'
                        OR COALESCE(r.venue,'') LIKE ? ESCAPE '\\'
                        OR COALESCE(r.tags,'') LIKE ? ESCAPE '\\')
                 ORDER BY r.id DESC LIMIT ? OFFSET ?"""
    refs = [dict(r) for r in q(ref_sql, (u, u, q_, q_, q_, q_, n, off))]

    return {"experiments": exps, "projects": projects, "conclusions": concls, "runs": runs,
            "hosts": hosts, "datasets": datasets, "ideas": ideas, "refs": refs}


def search_counts(uid=None, keyword=""):
    """R5：按类型统计命中总数，供「查看全部 N 条」与搜索结果页分页。"""
    kw = str(keyword or "").strip()
    empty = {"experiments": 0, "projects": 0, "conclusions": 0, "runs": 0,
             "hosts": 0, "datasets": 0, "ideas": 0, "refs": 0}
    if not kw:
        return empty
    q_ = _like(kw)
    u = _uid(uid)
    exp = q1(f"""SELECT COUNT(*) AS n FROM experiments e
                 LEFT JOIN projects p ON p.id=e.project_id
                 WHERE {_accessible_exp_sql('e')}
                   AND COALESCE(e.deleted_at,0)=0 AND COALESCE(p.deleted_at,0)=0
                   AND (e.title LIKE ? ESCAPE '\\' OR COALESCE(e.innovation,'') LIKE ? ESCAPE '\\')""",
             (u, u, q_, q_))
    prj = q1("""SELECT COUNT(*) AS n FROM projects p
                JOIN project_members pm ON pm.project_id=p.id
                WHERE pm.user_id=? AND COALESCE(p.archived,0)=0
                  AND COALESCE(p.deleted_at,0)=0
                  AND (p.name LIKE ? ESCAPE '\\' OR COALESCE(p.description,'') LIKE ? ESCAPE '\\')""",
             (u, q_, q_))
    con = q1(f"""SELECT COUNT(*) AS n FROM conclusions c
                 JOIN experiments e ON e.id=c.source_experiment_id
                 WHERE {_accessible_exp_sql('e')} AND COALESCE(e.deleted_at,0)=0
                   AND (c.title LIKE ? ESCAPE '\\' OR COALESCE(c.body,'') LIKE ? ESCAPE '\\')""",
             (u, u, q_, q_))
    run = q1(f"""SELECT COUNT(*) AS n FROM runs r
                 JOIN experiments e ON e.id=r.experiment_id
                 WHERE {_accessible_exp_sql('e')} AND COALESCE(e.deleted_at,0)=0
                   AND (CAST(r.id AS TEXT) LIKE ? ESCAPE '\\'
                        OR COALESCE(r.remote_dir,'') LIKE ? ESCAPE '\\')""",
             (u, u, q_, q_))
    host = q1("""SELECT COUNT(*) AS n FROM hosts
                 WHERE user_id=?
                   AND (name LIKE ? ESCAPE '\\' OR host LIKE ? ESCAPE '\\')""",
              (u, q_, q_))
    ds = q1("""SELECT COUNT(*) AS n FROM project_datasets d
               JOIN projects p ON p.id=d.project_id
               WHERE COALESCE(p.deleted_at,0)=0 AND COALESCE(p.archived,0)=0
                 AND (p.owner_id=? OR EXISTS(SELECT 1 FROM project_members pm
                                             WHERE pm.project_id=p.id AND pm.user_id=?))
                 AND (d.name LIKE ? ESCAPE '\\' OR COALESCE(d.version,'') LIKE ? ESCAPE '\\'
                      OR COALESCE(d.paper,'') LIKE ? ESCAPE '\\'
                      OR COALESCE(d.evidence,'') LIKE ? ESCAPE '\\'
                      OR COALESCE(d.url,'') LIKE ? ESCAPE '\\')""",
             (u, u, q_, q_, q_, q_, q_))
    idea = q1("""SELECT COUNT(*) AS n FROM research_ideas i
                 JOIN projects p ON p.id=i.project_id
                 WHERE COALESCE(p.deleted_at,0)=0 AND COALESCE(p.archived,0)=0
                   AND (p.owner_id=? OR EXISTS(SELECT 1 FROM project_members pm
                                               WHERE pm.project_id=p.id AND pm.user_id=?))
                   AND (i.title LIKE ? ESCAPE '\\' OR COALESCE(i.pitch,'') LIKE ? ESCAPE '\\'
                        OR COALESCE(i.detail,'') LIKE ? ESCAPE '\\'
                        OR COALESCE(i.tags,'') LIKE ? ESCAPE '\\')""",
              (u, u, q_, q_, q_, q_))
    ref = q1("""SELECT COUNT(*) AS n FROM refs r
                JOIN projects p ON p.id=r.project_id
                WHERE COALESCE(p.deleted_at,0)=0 AND COALESCE(p.archived,0)=0
                  AND (p.owner_id=? OR EXISTS(SELECT 1 FROM project_members pm
                                              WHERE pm.project_id=p.id AND pm.user_id=?))
                  AND (r.title LIKE ? ESCAPE '\\' OR COALESCE(r.authors,'') LIKE ? ESCAPE '\\'
                       OR COALESCE(r.venue,'') LIKE ? ESCAPE '\\'
                       OR COALESCE(r.tags,'') LIKE ? ESCAPE '\\')""",
             (u, u, q_, q_, q_, q_))
    return {"experiments": int((exp or {}).get("n") or 0),
            "projects": int((prj or {}).get("n") or 0),
            "conclusions": int((con or {}).get("n") or 0),
            "runs": int((run or {}).get("n") or 0),
            "hosts": int((host or {}).get("n") or 0),
            "datasets": int((ds or {}).get("n") or 0),
            "ideas": int((idea or {}).get("n") or 0),
            "refs": int((ref or {}).get("n") or 0)}


# ==================== 第十八版：实验能力扩展 ====================
#
# 这里集中放四组数据访问：
#   E1 regression_watches（回归看护）
#   E2 runs.source / external_*（外部导入）
#   E3 eval_*（人工评估与盲评）
#   E4 metric_defs（指标字典）
# E5 环境体检不落表，E6 Slurm 复用 hosts.scheduler 与 runs.external_json。

# ---------- 项目成员 / 好友（E3 评者范围） ----------

def project_member_ids(pid):
    """项目成员 user_id 列表（含 owner）。"""
    if not int(pid or 0):
        return []
    return [int(r["user_id"]) for r in q(
        "SELECT user_id FROM project_members WHERE project_id=?", (int(pid),))]


def is_friend(uid_a, uid_b):
    """两个人是否已是好友（双向任一方向 status=accepted）。"""
    a, b = int(uid_a or 0), int(uid_b or 0)
    if not a or not b or a == b:
        return False
    row = q1("""SELECT 1 AS ok FROM friendships
                WHERE status='accepted'
                  AND ((requester_id=? AND addressee_id=?)
                       OR (requester_id=? AND addressee_id=?)) LIMIT 1""",
             (a, b, b, a))
    return bool(row)


# ---------- E4 指标字典 ----------

_METRIC_DIRECTIONS = ("", "higher", "lower")
_METRIC_AGGS = ("", "last", "best", "mean")


def _clean_metric_def(row):
    d = dict(row)
    try:
        d["aliases"] = [str(x).strip() for x in json.loads(d.get("aliases_json") or "[]")
                        if str(x).strip()]
    except Exception:
        d["aliases"] = []
    try:
        d["decimals"] = max(0, min(8, int(d.get("decimals") or 0)))
    except (TypeError, ValueError):
        d["decimals"] = 0
    d["direction"] = d.get("direction") if d.get("direction") in ("higher", "lower") else ""
    d["agg"] = d.get("agg") if d.get("agg") in ("last", "best", "mean") else ""
    return d


def list_metric_defs(project_id, experiment_id=0, uid=None):
    """项目级 + 指定实验级的覆盖项（实验级优先由解析函数处理）。"""
    _ = _uid(uid)
    rows = q("""SELECT * FROM metric_defs
                WHERE project_id=? AND experiment_id IN (0, ?)
                ORDER BY experiment_id DESC, name""",
             (int(project_id or 0), int(experiment_id or 0)))
    return [_clean_metric_def(r) for r in rows]


def get_metric_def(did, uid=None):
    _ = _uid(uid)
    row = q1("SELECT * FROM metric_defs WHERE id=?", (int(did),))
    return _clean_metric_def(row) if row else None


def save_metric_def(project_id, name, uid=None, experiment_id=0, aliases=None,
                    unit="", direction="", agg="", decimals=0, description=""):
    """登记 / 更新一条指标定义；同名同作用域覆盖。返回 id。"""
    u = _uid(uid)
    pid = int(project_id or 0)
    eid = int(experiment_id or 0)
    if pid and not role_allows(get_project_role(pid, u), "write"):
        return 0
    if eid and not role_allows(experiment_role(get_experiment(eid, uid=u), u), "write"):
        return 0
    nm = str(name or "").strip()
    if not nm:
        raise ValueError("指标名不能为空")
    aliases = [str(x).strip() for x in (aliases or []) if str(x).strip()]
    aliases = [a for a in dict.fromkeys(aliases) if a != nm][:50]
    direction = direction if direction in _METRIC_DIRECTIONS else ""
    agg = agg if agg in _METRIC_AGGS else ""
    try:
        decimals = max(0, min(8, int(decimals or 0)))
    except (TypeError, ValueError):
        decimals = 0
    t = now()
    ex("""INSERT INTO metric_defs(project_id,experiment_id,name,aliases_json,unit,direction,
                                  agg,decimals,description,created_at,updated_at)
          VALUES(?,?,?,?,?,?,?,?,?,?,?)
          ON CONFLICT(project_id, experiment_id, name) DO UPDATE SET
            aliases_json=excluded.aliases_json, unit=excluded.unit,
            direction=excluded.direction, agg=excluded.agg,
            decimals=excluded.decimals, description=excluded.description,
            updated_at=excluded.updated_at""",
       (pid, eid, nm[:120], json.dumps(aliases, ensure_ascii=False),
        str(unit or "")[:40], direction, agg, decimals,
        str(description or "")[:500], t, t))
    row = q1("SELECT id FROM metric_defs WHERE project_id=? AND experiment_id=? AND name=?",
             (pid, eid, nm[:120]))
    return int(row["id"]) if row else 0


def delete_metric_def(did, uid=None):
    u = _uid(uid)
    row = get_metric_def(did, uid=u)
    if not row:
        return False
    pid = int(row.get("project_id") or 0)
    eid = int(row.get("experiment_id") or 0)
    if eid and not role_allows(experiment_role(get_experiment(eid, uid=u), u), "write"):
        return False
    if pid and not role_allows(get_project_role(pid, u), "write"):
        return False
    ex("DELETE FROM metric_defs WHERE id=?", (int(did),))
    return True


# ---------- E1 回归看护 ----------

_REGRESSION_FIELDS = ("cadence", "baseline_run_id", "tolerance_json", "enabled",
                      "next_run_at", "next_reason", "last_run_at", "last_status",
                      "last_result_json")


def _clean_regression(row):
    if not row:
        return None
    d = dict(row)
    for src, dst, empty in (("tolerance_json", "tolerance", {}),
                            ("last_result_json", "last_result", {})):
        try:
            loaded = json.loads(d.get(src) or "{}")
        except Exception:
            loaded = empty
        d[dst] = loaded if isinstance(loaded, dict) else empty
    d["enabled"] = bool(d.get("enabled"))
    return d


def get_regression_watch(eid, uid=None):
    exp = get_experiment(eid, uid=uid)
    if not exp:
        return None
    return _clean_regression(q1("SELECT * FROM regression_watches WHERE experiment_id=?",
                                (int(eid),)))


def list_regression_watches(uid=None, enabled_only=False):
    sql = """SELECT w.*, e.title AS exp_title, e.project_id AS exp_project_id,
                    COALESCE(p.name,'') AS project_name
             FROM regression_watches w JOIN experiments e ON e.id=w.experiment_id
             LEFT JOIN projects p ON p.id=e.project_id
             WHERE COALESCE(e.deleted_at,0)=0"""
    args = []
    if enabled_only:
        sql += " AND w.enabled=1"
    sql += " ORDER BY w.id"
    return [_clean_regression(r) for r in q(sql, tuple(args))]


def due_regression_watches(now_ts=None, limit=20):
    """到点且仍启用的看护项；调用方负责逐条起跑并更新 next_run_at。"""
    ts = now() if now_ts is None else float(now_ts)
    rows = q("""SELECT w.*, e.title AS exp_title, e.user_id AS exp_user_id,
                       e.project_id AS exp_project_id, e.deleted_at
                FROM regression_watches w JOIN experiments e ON e.id=w.experiment_id
                WHERE w.enabled=1 AND COALESCE(e.deleted_at,0)=0
                  AND COALESCE(w.next_run_at,0)>0 AND w.next_run_at<=?
                ORDER BY w.next_run_at LIMIT ?""", (ts, max(1, int(limit))))
    return [_clean_regression(r) for r in rows]


def upsert_regression_watch(eid, uid=None, **fields):
    """创建 / 更新看护开关。返回最新记录。"""
    u = _uid(uid)
    exp = get_experiment(eid, uid=u)
    if not exp or not role_allows(experiment_role(exp, u), "write"):
        return None
    values = {}
    if "cadence" in fields:
        values["cadence"] = "daily" if str(fields.get("cadence")) == "daily" else "weekly"
    if "baseline_run_id" in fields:
        values["baseline_run_id"] = int(fields.get("baseline_run_id") or 0)
    if "tolerance" in fields:
        tol = fields.get("tolerance")
        values["tolerance_json"] = json.dumps(
            tol if isinstance(tol, dict) else {}, ensure_ascii=False)
    elif "tolerance_json" in fields:
        values["tolerance_json"] = str(fields.get("tolerance_json") or "{}")
    if "enabled" in fields:
        values["enabled"] = 1 if fields.get("enabled") else 0
    if "next_run_at" in fields:
        values["next_run_at"] = float(fields.get("next_run_at") or 0)
    if "next_reason" in fields:
        values["next_reason"] = str(fields.get("next_reason") or "")[:300]
    if "last_run_at" in fields:
        values["last_run_at"] = float(fields.get("last_run_at") or 0)
    if "last_status" in fields:
        values["last_status"] = str(fields.get("last_status") or "")[:40]
    if "last_result" in fields:
        values["last_result_json"] = json.dumps(fields.get("last_result") or {},
                                                ensure_ascii=False)
    elif "last_result_json" in fields:
        values["last_result_json"] = str(fields.get("last_result_json") or "{}")
    values["updated_at"] = now()
    row = q1("SELECT id FROM regression_watches WHERE experiment_id=?", (int(eid),))
    if row:
        cols = ", ".join("%s=?" % k for k in values)
        ex("UPDATE regression_watches SET %s WHERE id=?" % cols,
           list(values.values()) + [int(row["id"])])
    else:
        cols = ["user_id", "experiment_id", "project_id", "created_at"] + list(values.keys())
        args = [u, int(eid), int(exp.get("project_id") or 0), now()] + list(values.values())
        ex("INSERT INTO regression_watches(%s) VALUES(%s)"
           % (",".join(cols), ",".join("?" * len(cols))), args)
    return get_regression_watch(eid, uid=u)


def set_regression_watch_state(watch_id, uid=None, **fields):
    """巡检线程更新状态（不做权限校验：线程按 run 的 user 上下文调用）。"""
    _ = _uid(uid)
    values = {}
    for key in _REGRESSION_FIELDS:
        if key in fields:
            values[key] = fields[key]
    if "last_result" in fields:
        values["last_result_json"] = json.dumps(fields.get("last_result") or {},
                                                ensure_ascii=False)
    if not values:
        return
    values["updated_at"] = now()
    cols = ", ".join("%s=?" % k for k in values)
    ex("UPDATE regression_watches SET %s WHERE id=?" % cols,
       list(values.values()) + [int(watch_id)])


# ---------- E2 外部导入 ----------

def find_imported_run(source, external_id, uid=None):
    """同一来源 + 同一原始 ID 只允许导入一次。"""
    if not str(source or "") or not str(external_id or ""):
        return None
    u = _uid(uid)
    return q1("""SELECT r.* FROM runs r JOIN experiments e ON e.id=r.experiment_id
                 WHERE r.source='imported' AND r.external_id=? AND r.user_id=?
                   AND """ + _accessible_exp_sql("e"), (str(external_id), u, u, u))


def create_imported_run(experiment_id, source, external_id, external_json="",
                        metrics=None, params=None, dataset=None, env=None,
                        summary=None, started_at=None, finished_at=None,
                        uid=None, git_sha=""):
    """建一条只读的导入 run（host_id=0、pid=''、status=finished）。

    metrics 为 [(name, value, step)]；参数 / 数据 / 环境能带就带，
    带不上的地方在可比性里按 warn 处理（见 comparability 的 imported 分支）。
    """
    u = _uid(uid)
    exp = get_experiment(experiment_id, uid=u)
    if not exp:
        raise ValueError("实验不存在")
    t = now()
    rid = ex("""INSERT INTO runs(user_id,experiment_id,host_id,remote_dir,local_dir,pid,
                                 status,exit_code,started_at,finished_at,source,
                                 external_id,external_json,params_json,dataset_json,
                                 env_json,summary_json,git_sha)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
             (u, int(experiment_id), 0, "", "", "", "finished", "0",
              float(started_at or t), float(finished_at or t), "imported",
              str(external_id or "")[:200], str(external_json or ""),
              json.dumps(params or {}, ensure_ascii=False) if params else "",
              json.dumps(dataset or [], ensure_ascii=False) if dataset else "",
              json.dumps(env or {}, ensure_ascii=False) if env else "",
              json.dumps(summary or {}, ensure_ascii=False) if summary else "",
              str(git_sha or "")))
    for item in (metrics or []):
        try:
            name, value, step = item[0], item[1], item[2] if len(item) > 2 else None
            fv = float(value)
        except (TypeError, ValueError, IndexError):
            continue
        if not name or not math.isfinite(fv):
            continue
        try:
            fs = float(step) if step not in (None, "") else None
            if fs is not None and not math.isfinite(fs):
                fs = None
        except (TypeError, ValueError):
            fs = None
        add_metric(rid, str(name), fv, fs)
    add_audit(experiment_id, "import", "导入外部运行",
              {"run_id": rid, "source": source, "external_id": external_id},
              decision="导入", run_id=rid)
    return rid


def list_imported_runs(experiment_id, uid=None):
    exp = get_experiment(experiment_id, uid=uid)
    if not exp:
        return []
    return [dict(r) for r in q(
        "SELECT * FROM runs WHERE experiment_id=? AND source='imported' ORDER BY id DESC",
        (int(experiment_id),))]


# ---------- E3 人工评估 ----------

def _eval_access(tid, uid=None, action="read"):
    """返回 (task, experiment, ok)。任务可见性跟随实验；被邀请的评者例外。

    评者可能只是创建者的好友、并非项目成员：只要被分派了题，就能读任务、
    提交自己的评分，但不能改任务 / 看别人未提交的评分。
    """
    u = _uid(uid)
    task = q1("SELECT * FROM eval_tasks WHERE id=?", (int(tid),))
    if not task:
        return None, None, False
    exp = get_experiment(task["experiment_id"], uid=u)
    if exp and role_allows(experiment_role(exp, u), action):
        return task, exp, True
    if action == "read":
        hit = q1("""SELECT 1 AS ok FROM eval_assignments a
                    JOIN eval_items i ON i.id=a.item_id
                    WHERE i.task_id=? AND a.rater_id=? LIMIT 1""",
                 (int(tid), u))
        if hit:
            return task, exp, True
    return task, exp, False


def _clean_eval_task(row, uid=None):
    if not row:
        return None
    d = dict(row)
    try:
        d["rubric"] = json.loads(d.get("rubric_json") or "[]")
    except Exception:
        d["rubric"] = []
    d["blind"] = bool(d.get("blind"))
    d["is_creator"] = bool(uid and int(d.get("user_id") or 0) == int(uid))
    return d


def create_eval_task(experiment_id, title, rubric=None, blind=True, items=None,
                     uid=None, project_id=None):
    u = _uid(uid)
    exp = get_experiment(experiment_id, uid=u)
    if not exp or not role_allows(experiment_role(exp, u), "write"):
        return 0
    pid = int(project_id if project_id is not None else (exp.get("project_id") or 0))
    t = now()
    tid = ex("""INSERT INTO eval_tasks(user_id,project_id,experiment_id,title,rubric_json,
                                      blind,status,created_at)
                VALUES(?,?,?,?,?,?,?,?)""",
             (u, pid, int(experiment_id), str(title or "人工评估")[:200],
              json.dumps(rubric or [], ensure_ascii=False),
              1 if blind else 0, "open", t))
    for pos, item in enumerate(items or []):
        if not isinstance(item, dict):
            continue
        run_id = int(item.get("run_id") or 0)
        if run_id:
            run = get_run(run_id, uid=u)
            if not run or int(run.get("experiment_id") or 0) != int(experiment_id):
                run_id = 0          # 不允许把别的实验的 run 挂进来
        ex("""INSERT INTO eval_items(task_id,run_id,payload,arm,position,created_at)
              VALUES(?,?,?,?,?,?)""",
           (int(tid), run_id,
            str(item.get("payload") or "")[:4000],
            str(item.get("arm") or "")[:20], int(item.get("position", pos)), t))
    return int(tid)


def list_eval_tasks(experiment_id, uid=None):
    u = _uid(uid)
    exp = get_experiment(experiment_id, uid=u)
    if not exp:
        return []
    rows = q("""SELECT t.*,
                       (SELECT COUNT(*) FROM eval_items i WHERE i.task_id=t.id) AS item_count,
                       (SELECT COUNT(*) FROM eval_assignments a WHERE a.item_id IN
                          (SELECT id FROM eval_items i WHERE i.task_id=t.id)) AS assignment_count,
                       (SELECT COUNT(*) FROM eval_assignments a WHERE a.item_id IN
                          (SELECT id FROM eval_items i WHERE i.task_id=t.id)
                          AND a.status='done') AS done_count,
                       (SELECT COUNT(*) FROM eval_assignments a WHERE a.item_id IN
                          (SELECT id FROM eval_items i WHERE i.task_id=t.id)
                          AND a.rater_id=? AND a.status='pending') AS my_pending
                FROM eval_tasks t WHERE t.experiment_id=? ORDER BY t.id DESC""",
                (u, int(experiment_id)))
    return [_clean_eval_task(r, uid=u) for r in rows]


def get_eval_task(tid, uid=None, action="read"):
    u = _uid(uid)
    task, exp, ok = _eval_access(tid, uid=u, action=action)
    if not task or not ok:
        return None
    d = _clean_eval_task(task, uid=u)
    d["experiment_title"] = exp.get("title") or ""
    return d


def list_eval_items(tid):
    return [dict(r) for r in q(
        "SELECT * FROM eval_items WHERE task_id=? ORDER BY position, id", (int(tid),))]


def assign_eval_raters(tid, rater_ids, uid=None):
    """给任务分派评者；只接受项目成员或创建者好友。返回实际新增数。"""
    u = _uid(uid)
    task, exp, ok = _eval_access(tid, uid=u, action="write")
    if not task or not ok or int(task.get("user_id") or 0) != u:
        return 0, "只有任务创建者可以分派评者"
    pid = int(task.get("project_id") or 0)
    creator = int(task.get("user_id") or 0)
    item_ids = [int(r["id"]) for r in q(
        "SELECT id FROM eval_items WHERE task_id=?", (int(tid),))]
    added = 0
    rejected = []
    t = now()
    for rid in {int(x) for x in (rater_ids or []) if str(x).isdigit()}:
        if rid == creator:
            rejected.append("创建者不能评自己的题")
            continue
        allowed = rid in project_member_ids(pid) or is_friend(creator, rid)
        if not allowed:
            rejected.append("评者 #%s 不是项目成员或好友" % rid)
            continue
        for iid in item_ids:
            try:
                ex("""INSERT INTO eval_assignments(item_id,rater_id,status,assigned_at)
                      VALUES(?,?,?,?)""", (iid, rid, "pending", t))
                added += 1
            except IntegrityError:
                pass
    return added, "；".join(rejected[:3])


def list_eval_assignments(tid, uid=None):
    task = get_eval_task(tid, uid=uid)
    if not task:
        return []
    rows = q("""SELECT a.id, a.item_id, a.rater_id, a.status, a.assigned_at, a.submitted_at,
                       u.username AS rater_name, i.payload, i.run_id, i.arm, i.position,
                       r.scores_json, r.comment
                FROM eval_assignments a
                JOIN eval_items i ON i.id=a.item_id
                JOIN users u ON u.id=a.rater_id
                LEFT JOIN eval_ratings r ON r.assignment_id=a.id
                WHERE i.task_id=? ORDER BY a.rater_id, i.position, a.id""",
                (int(tid),))
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["scores"] = json.loads(d.pop("scores_json") or "{}")
        except Exception:
            d["scores"] = {}
        out.append(d)
    return out


def list_my_eval_assignments(tid, rater_id):
    rows = q("""SELECT a.id, a.status, a.submitted_at, i.id AS item_id, i.run_id,
                       i.payload, i.arm, i.position
                FROM eval_assignments a JOIN eval_items i ON i.id=a.item_id
                WHERE i.task_id=? AND a.rater_id=?
                ORDER BY i.position, a.id""", (int(tid), int(rater_id)))
    return [dict(r) for r in rows]


def submit_eval_rating(assignment_id, rater_id, scores, comment="", uid=None):
    """提交一次评分：只允许评分者本人、只能提交一次（提交后锁定）。"""
    u = _uid(uid)
    row = q1("""SELECT a.*, i.task_id FROM eval_assignments a
                JOIN eval_items i ON i.id=a.item_id WHERE a.id=?""",
             (int(assignment_id),))
    if not row:
        return False, "分派不存在"
    if int(row["rater_id"]) != int(rater_id) or int(rater_id) != int(u):
        return False, "只能提交分配给自己的题"
    if row.get("status") == "done":
        return False, "这道题已提交，不能修改"
    task, _, ok = _eval_access(row["task_id"], uid=u, action="read")
    if not task or not ok:
        return False, "无权访问该评估任务"
    if task.get("status") != "open":
        return False, "任务已关闭"
    scores = scores if isinstance(scores, dict) else {}
    clean = {}
    for key, val in scores.items():
        try:
            clean[str(key)[:60]] = float(val)
        except (TypeError, ValueError):
            continue
    if not clean:
        return False, "请至少给一项打分"
    t = now()
    with transaction():
        ex("""INSERT INTO eval_ratings(assignment_id,scores_json,comment,submitted_at)
              VALUES(?,?,?,?)""",
           (int(assignment_id), json.dumps(clean, ensure_ascii=False),
            str(comment or "")[:2000], t))
        ex("""UPDATE eval_assignments SET status='done', submitted_at=?
              WHERE id=?""", (t, int(assignment_id)))
    return True, ""


def close_eval_task(tid, uid=None, closed=True):
    u = _uid(uid)
    task, _, ok = _eval_access(tid, uid=u, action="write")
    if not task or not ok or int(task.get("user_id") or 0) != u:
        return False
    ex("UPDATE eval_tasks SET status=?, closed_at=? WHERE id=?",
       ("closed" if closed else "open", now() if closed else 0, int(tid)))
    return True


def delete_eval_task(tid, uid=None):
    u = _uid(uid)
    task, _, ok = _eval_access(tid, uid=u, action="write")
    if not task or not ok or int(task.get("user_id") or 0) != u:
        return False
    ids = [int(r["id"]) for r in q("SELECT id FROM eval_items WHERE task_id=?", (int(tid),))]
    if ids:
        ph = ",".join("?" * len(ids))
        ex(f"DELETE FROM eval_ratings WHERE assignment_id IN "
           f"(SELECT id FROM eval_assignments WHERE item_id IN ({ph}))", tuple(ids))
        ex(f"DELETE FROM eval_assignments WHERE item_id IN ({ph})", tuple(ids))
    ex("DELETE FROM eval_items WHERE task_id=?", (int(tid),))
    ex("DELETE FROM eval_tasks WHERE id=?", (int(tid),))
    return True


def eval_task_data(tid, uid=None):
    """统计用的扁平数据：题目、臂、评者、分数、备注。"""
    task = get_eval_task(tid, uid=uid)
    if not task:
        return None
    assignments = list_eval_assignments(tid, uid=uid)
    data = {"task": task, "items": list_eval_items(tid), "assignments": assignments}
    return data


# ==================== 第二十二版：错误分析台（J2） ====================

_ERROR_CASE_STATUSES = ("new", "reviewed", "fixed", "wontfix")


def _json_list(text):
    try:
        data = json.loads(text or "[]")
        return data if isinstance(data, list) else []
    except Exception:
        return []


def create_error_review(experiment_id, project_id, run_id, artifact_id, source_name,
                        source_kind, source_path, columns, total, wrong, cases,
                        filter_cfg=None, uid=None):
    """落一次错误分析：review 头 + 全部逐行样本（不改原产物）。"""
    t = now()
    created_by = _uid(uid)
    with transaction():
        rid = ex("""INSERT INTO error_reviews(user_id,project_id,experiment_id,run_id,
                     artifact_id,source_name,source_kind,source_path,columns_json,
                     total,wrong,filter_json,created_by,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                 (created_by, int(project_id or 0), int(experiment_id),
                  int(run_id or 0), int(artifact_id or 0), str(source_name or "")[:300],
                  str(source_kind or ""), str(source_path or "")[:600],
                  json.dumps(columns or {}, ensure_ascii=False),
                  int(total or 0), int(wrong or 0),
                  json.dumps(filter_cfg or {}, ensure_ascii=False),
                  created_by, t))
        rows = []
        for c in (cases or []):
            rows.append((
                rid, int(c.get("row_no") or 0), str(c.get("sample_id") or "")[:300],
                str(c.get("text") or "")[:4000], str(c.get("label") or "")[:300],
                str(c.get("prediction") or "")[:300], c.get("score"),
                1 if c.get("is_wrong") else 0,
                json.dumps(c.get("tags") or [], ensure_ascii=False),
                str(c.get("note") or "")[:1000], "new", t))
        if rows:
            get_conn().executemany(
                """INSERT INTO error_cases(review_id,row_no,sample_id,text,label,
                     prediction,score,is_wrong,tags_json,note,status,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""", rows)
    return rid


def _error_review_row(row):
    if not row:
        return None
    d = dict(row)
    try:
        d["columns"] = json.loads(d.get("columns_json") or "{}")
    except Exception:
        d["columns"] = {}
    try:
        d["filter"] = json.loads(d.get("filter_json") or "{}")
    except Exception:
        d["filter"] = {}
    return d


def list_error_reviews(experiment_id, limit=100):
    return [_error_review_row(r) for r in q(
        "SELECT * FROM error_reviews WHERE experiment_id=? ORDER BY id DESC LIMIT ?",
        (int(experiment_id), max(1, int(limit))))]


def get_error_review(rid):
    return _error_review_row(q1("SELECT * FROM error_reviews WHERE id=?", (int(rid),)))


def update_error_review(rid, uid=None, **fields):
    allowed = {"attach_report", "attach_paper_kit", "filter_json"}
    data = {k: v for k, v in fields.items() if k in allowed}
    if not data:
        return 0
    cols = ", ".join("%s=?" % k for k in data)
    return ex_n("UPDATE error_reviews SET %s WHERE id=?" % cols,
                list(data.values()) + [int(rid)])


def delete_error_review(rid):
    with transaction():
        ex("DELETE FROM error_cases WHERE review_id=?", (int(rid),))
        ex("DELETE FROM error_reviews WHERE id=?", (int(rid),))
    return True


def _error_case_row(row):
    if not row:
        return None
    d = dict(row)
    d["tags"] = _json_list(d.get("tags_json"))
    d["is_wrong"] = bool(d.get("is_wrong"))
    return d


def get_error_case(cid):
    return _error_case_row(q1("SELECT * FROM error_cases WHERE id=?", (int(cid),)))


def list_error_cases(review_id, wrong_only=False, only_new=False, status="",
                     tag="", limit=500, offset=0):
    where, args = ["review_id=?"], [int(review_id)]
    if wrong_only:
        where.append("is_wrong=1")
    if only_new or status == "unreviewed":
        where.append("COALESCE(status,'new')='new'")
    elif status:
        where.append("status=?")
        args.append(str(status)[:30])
    rows = [ _error_case_row(r) for r in q(
        "SELECT * FROM error_cases WHERE %s ORDER BY row_no, id" % " AND ".join(where),
        tuple(args))]
    if tag:
        rows = [r for r in rows if tag in (r.get("tags") or [])]
    total = len(rows)
    off = max(0, int(offset or 0))
    lim = max(1, int(limit or 500))
    return rows[off:off + lim], total


def error_review_stats(review_id):
    """统计：总数 / 错误数 / 状态计数 / 标签 × 条数（标签分布按错误样本计）。"""
    rows = [_error_case_row(r) for r in q(
        "SELECT * FROM error_cases WHERE review_id=?", (int(review_id),))]
    status = {k: 0 for k in _ERROR_CASE_STATUSES}
    tags = {}
    tags_all = {}
    wrong = 0
    for c in rows:
        st = c.get("status") or "new"
        status[st] = status.get(st, 0) + 1
        if c.get("is_wrong"):
            wrong += 1
            for t in c.get("tags") or []:
                tags[t] = tags.get(t, 0) + 1
        for t in c.get("tags") or []:
            tags_all[t] = tags_all.get(t, 0) + 1
    return {"total": len(rows), "wrong": wrong, "status": status,
            "tag_counts": [{"tag": k, "n": v} for k, v in
                           sorted(tags.items(), key=lambda kv: (-kv[1], kv[0]))],
            "all_tag_counts": [{"tag": k, "n": v} for k, v in
                               sorted(tags_all.items(), key=lambda kv: (-kv[1], kv[0]))]}


def update_error_case(cid, tags=None, note=None, status=None):
    data = {}
    case = get_error_case(cid)
    if not case:
        return 0
    if tags is not None:
        clean = []
        for t in tags:
            s = str(t or "").strip()[:40]
            if s and s not in clean:
                clean.append(s)
        data["tags_json"] = json.dumps(clean[:20], ensure_ascii=False)
    if note is not None:
        data["note"] = str(note or "")[:1000]
    if status is not None:
        if status not in _ERROR_CASE_STATUSES:
            raise ValueError("状态不合法")
        data["status"] = status
    if not data:
        return 0
    cols = ", ".join("%s=?" % k for k in data)
    return ex_n("UPDATE error_cases SET %s WHERE id=?" % cols,
                list(data.values()) + [int(cid)])


def batch_update_error_cases(review_id, case_ids, add_tags=None, remove_tags=None,
                             status=None, note=None):
    """批量打标签 / 标记复核状态。返回实际更新的条数。"""
    ids = [int(x) for x in (case_ids or []) if str(x).isdigit()]
    if not ids:
        return 0
    add_tags = [str(t or "").strip()[:40] for t in (add_tags or [])
                if str(t or "").strip()]
    remove_tags = {str(t or "").strip() for t in (remove_tags or []) if str(t or "").strip()}
    if status is not None and status not in _ERROR_CASE_STATUSES:
        raise ValueError("状态不合法")
    n = 0
    for cid in ids:
        case = get_error_case(cid)
        if not case or int(case.get("review_id") or 0) != int(review_id):
            continue
        tags = list(case.get("tags") or [])
        changed = False
        for t in add_tags:
            if t and t not in tags:
                tags.append(t); changed = True
        if remove_tags:
            kept = [t for t in tags if t not in remove_tags]
            if kept != tags:
                tags = kept; changed = True
        if changed or status is not None or note is not None:
            n += 1 if update_error_case(
                cid, tags=tags if changed else None,
                note=note if note is not None else None, status=status) else 0
    return n


def error_review_tags(experiment_id):
    """实验内已用过的标签（补全用）。"""
    counts = {}
    for r in q("""SELECT c.tags_json FROM error_cases c
                  JOIN error_reviews r ON r.id=c.review_id
                  WHERE r.experiment_id=?""", (int(experiment_id),)):
        for t in _json_list(r["tags_json"]):
            counts[str(t)] = counts.get(str(t), 0) + 1
    return [{"tag": k, "n": v} for k, v in sorted(counts.items(), key=lambda kv: -kv[1])]


def attached_error_reviews(experiment_id):
    """勾选附到报告 / 论文素材包的 review（未勾选的不出现在报告里）。"""
    return [_error_review_row(r) for r in q(
        "SELECT * FROM error_reviews WHERE experiment_id=? AND "
        "(attach_report=1 OR attach_paper_kit=1) ORDER BY id", (int(experiment_id),))]


def error_review_cases(review_id):
    return [_error_case_row(r) for r in q(
        "SELECT * FROM error_cases WHERE review_id=? ORDER BY row_no, id",
        (int(review_id),))]


# ==================== 第二十二版：文献雷达（J1） ====================

def create_ref_watch(project_id, user_id, name, query, authors="", year_from=0,
                     interval="weekly"):
    t = now()
    return ex("""INSERT INTO ref_watches(project_id,user_id,name,query,authors,
                 year_from,interval,enabled,baseline_done,seen_json,last_run_at,
                 last_error,created_at,updated_at)
                 VALUES(?,?,?,?,?,?,?,1,0,'[]',0,'',?,?)""",
              (int(project_id), int(user_id or 0), str(name or "")[:120],
               str(query or "").strip()[:300], str(authors or "")[:200],
               int(year_from or 0), "daily" if interval == "daily" else "weekly",
               t, t))


def list_ref_watches(project_id, uid=None):
    rows = [dict(r) for r in q(
        """SELECT w.*,
                  (SELECT COUNT(*) FROM ref_feed_items f
                    WHERE f.watch_id=w.id AND f.status='new') AS new_count
           FROM ref_watches w WHERE w.project_id=? ORDER BY w.id DESC""",
        (int(project_id),))]
    for r in rows:
        try:
            r["seen"] = json.loads(r.get("seen_json") or "[]")
        except Exception:
            r["seen"] = []
        r["enabled"] = bool(r.get("enabled"))
        r["interval"] = r.get("interval") or "weekly"
    return rows


def get_ref_watch(wid):
    row = q1("SELECT * FROM ref_watches WHERE id=?", (int(wid),))
    if not row:
        return None
    d = dict(row)
    try:
        d["seen"] = json.loads(d.get("seen_json") or "[]")
    except Exception:
        d["seen"] = []
    return d


def update_ref_watch(wid, **fields):
    allowed = {"name", "query", "authors", "year_from", "interval", "enabled",
               "baseline_done", "seen_json", "last_run_at", "last_success_at",
               "last_error", "updated_at"}
    data = {k: v for k, v in fields.items() if k in allowed}
    if not data:
        return 0
    data.setdefault("updated_at", now())
    cols = ", ".join("%s=?" % k for k in data)
    return ex_n("UPDATE ref_watches SET %s WHERE id=?" % cols,
                list(data.values()) + [int(wid)])


def delete_ref_watch(wid):
    with transaction():
        ex("DELETE FROM ref_feed_items WHERE watch_id=?", (int(wid),))
        ex("DELETE FROM ref_watches WHERE id=?", (int(wid),))
    return True


def add_ref_feed_items(items):
    """批量落候选；同一 watch 同一 ref_key 唯一（重复自动忽略）。返回新增条数。"""
    n = 0
    t = now()
    for it in (items or []):
        try:
            cur = ex_n("""INSERT OR IGNORE INTO ref_feed_items(watch_id,project_id,
                          ref_key,title,authors,year,venue,venue_tier,url,doi,
                          arxiv_id,abstract,source,status,created_at)
                          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (int(it.get("watch_id")), int(it.get("project_id")),
                        str(it.get("ref_key") or "")[:500],
                        str(it.get("title") or "")[:500],
                        str(it.get("authors") or "")[:1000],
                        int(it.get("year") or 0), str(it.get("venue") or "")[:300],
                        str(it.get("venue_tier") or "")[:60],
                        str(it.get("url") or "")[:1000], str(it.get("doi") or "")[:300],
                        str(it.get("arxiv_id") or "")[:120],
                        str(it.get("abstract") or "")[:4000],
                        str(it.get("source") or "")[:60],
                        str(it.get("status") or "new"), t))
            n += int(cur or 0)
        except Exception:
            continue
    return n


def list_ref_feed_items(project_id, watch_id=0, status="new", limit=200):
    where, args = ["project_id=?"], [int(project_id)]
    if watch_id:
        where.append("watch_id=?")
        args.append(int(watch_id))
    if status == "new":
        where.append("status='new'")
    elif status in ("saved", "ignored"):
        where.append("status=?")
        args.append(status)
    args.append(max(1, int(limit)))
    return [dict(r) for r in q(
        "SELECT * FROM ref_feed_items WHERE %s ORDER BY id DESC LIMIT ?"
        % " AND ".join(where), tuple(args))]


def get_ref_feed_item(iid):
    row = q1("SELECT * FROM ref_feed_items WHERE id=?", (int(iid),))
    return dict(row) if row else None


def update_ref_feed_item(iid, status):
    return ex_n("UPDATE ref_feed_items SET status=? WHERE id=?",
                (str(status or "new")[:20], int(iid)))


def ref_feed_key_exists(watch_id, ref_key):
    return bool(q1("SELECT 1 AS x FROM ref_feed_items WHERE watch_id=? AND ref_key=?",
                   (int(watch_id), str(ref_key))))


def ref_feed_keys(project_id, watch_id=0):
    """项目内已有候选键集合（跨 watch 去重，避免多个订阅重复推送同一篇）。"""
    if watch_id:
        rows = q("SELECT ref_key FROM ref_feed_items WHERE project_id=? AND watch_id=?",
                 (int(project_id), int(watch_id)))
    else:
        rows = q("SELECT ref_key FROM ref_feed_items WHERE project_id=?",
                 (int(project_id),))
    return {str(r["ref_key"]) for r in rows}


def ref_keys_for_project(project_id):
    """项目已收藏文献的键（DOI / 标题归一化 + 年份）用于候选去重。"""
    keys = set()
    for row in q("SELECT title, year, doi, url FROM refs WHERE project_id=?",
                 (int(project_id),)):
        r = dict(row)
        if r.get("doi"):
            keys.add("doi:" + str(r["doi"]).strip().lower())
        if r.get("url") and "doi.org/" in str(r["url"]).lower():
            keys.add("doi:" + str(r["url"]).split("doi.org/")[-1].strip().lower())
        if r.get("url") and "arxiv.org/" in str(r["url"]).lower():
            keys.add("arxiv:" + _arxiv_id_of(r["url"]))
        norm = "".join(ch for ch in str(r.get("title") or "").lower() if ch.isalnum())
        if norm:
            keys.add("title:%s:%s" % (norm[:120], int(r.get("year") or 0)))
    return keys


def _arxiv_id_of(url):
    text = str(url or "")
    for marker in ("/abs/", "/pdf/"):
        if marker in text:
            tail = text.split(marker, 1)[1]
            tail = tail.replace(".pdf", "")
            return tail.strip("/").split("v")[0].lower()
    return ""


# ==================== 第二十二版：算力账（J5） ====================

def gpu_samples_for_run(run_id):
    return [dict(r) for r in q(
        "SELECT gpu_index, name, util, mem_used_mb, mem_total_mb, "
        "power_w, power_limit_w, ts FROM gpu_samples WHERE run_id=? ORDER BY ts",
        (int(run_id),))]


def gpu_daily_for_run(run_id):
    return gpu_daily(run_id)
