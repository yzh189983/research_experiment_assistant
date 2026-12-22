"""Schema 版本化迁移入口（T17）。

约定
----
1. `CURRENT_VERSION` 是代码期望的库结构版本；
2. 每次结构变更：`CURRENT_VERSION += 1`，并在 `db._MIGRATIONS` 里追加
   `{新版本号: 迁移函数}`（函数签名 `fn(conn)`，可用 `conn.execute` 做 ALTER）；
3. `db.init_db()` 只执行「当前版本 +1 → CURRENT_VERSION」之间的迁移，
   执行完写入 `schema_meta.version`；
4. 已经是最新版本时，**跳过所有 PRAGMA 探测 / ALTER / 合并逻辑**，
   启动只保留幂等的 `CREATE TABLE/INDEX IF NOT EXISTS`（代价接近 0）。

版本历史
--------
- v1：初始结构，由 `db.SCHEMA` 建表（无独立迁移函数）。
- v2：GPU 登记提升到「主机 + 物理卡」并合并重复登记；各表补齐 user_id、
      profile/email/token_lookup、fork/checkpoint/criteria、runs 复现字段、
      kaka 会话与 RSI 字段、projects.monthly_budget。
- v3：F1/F4/F9/F10 —— runs.dataset_json / notified_at、experiments.guard_json /
      auto_heal、project_datasets.content_hash 与结论/模板索引。
- v4：F14 成本核算 —— hosts.gpu_price_per_hour（单卡单价，0 表示不计费）。
- v5：F13 预约到点闭环 —— projects.reservation_auto_start、
      project_gpu_reservations.command / remind_at。
- v6：F22 运行队列 —— run_queue 表（并发超限时排队，空闲后由守护线程放行）。
- v7：F18 数据版本 diff —— dataset_stats 表（每个版本的行数/缺失率/类别分布快照）。
- v8：H1–H5 好友与协作 —— friendships / dm_messages / calendar_shares 三张表，
      exp_plans.shared（日历逐条可关）、project_invites.invitee_id（定向邀请）。
- v9：R1–R3 可信协作 —— dm_messages.broadcast_id（多选转发聚合）、
      review_requests（同行复核与签署）、repro_attempts（复现回填）。
- v10：R6 结论附议 —— conclusion_endorsements（收到结论卡的人附议 / 有异议，
      同一人同一结论只一行）。
- v11：O8 每日快照 —— admin_stats_daily（累计量一天一行，供看板 KPI 卡算环比）。
- v12：E5/E6/E9 —— experiments.deleted_at/deleted_by 与 projects.deleted_at（回收站软删）、
      notifications（站内通知）、user_sessions（登录设备）、users.totp_secret/totp_enabled、
      users.token_scope/token_expires_at（token 作用域与有效期）。
- v13：全局搜索 FTS5 —— search_fts 虚表（trigram 优先，退回 unicode61）、
      实验/项目/结论三张表的增删改触发器；建不出来时 schema_meta.search_fts=0，搜索走 LIKE。
- v14：GPU 采样落库 —— gpu_samples（明细，缓冲区批量写）+ gpu_samples_daily（按天聚合归档）。
- v15：参数网格批量运行 + 产物登记 —— run_batches 表、runs.batch_id/params_json、
      artifacts 表（run 结束后扫描远端产物目录登记，下载走 SFTP 流式读取）。
- v16：本机（零服务器）执行 —— hosts.kind（ssh | local，每用户一条本机记录）、
      experiments.exec_target / default_host_id（创建实验时选的执行位置）。
- v17：执行器租约 —— run_leases（owner / fencing / 心跳 / 过期）+ runs.summary_state，
      多进程下 run 只被一个执行器持有，失控持有一律靠过期接管。
- v18：结论溯源 —— conclusions.verify_status（unverified | verified | stale）+
      conclusion_history（每次编辑留一版），回答「这条结论现在还站得住吗」。
- v19：预算账本 —— budget_ledger（reserve | settle | release | adjust），
      启动前预扣、结束时结算，SUM(amount) 即项目占用额，支持与 usage_log 对账。
- v20：命令策略 —— command_policies（allow|confirm|approve|deny）+
      command_approvals（owner 审批单，10 分钟超时视为拒绝）。
- v21：进程心跳 —— process_beats（web / worker 各自的 beat_at），
      /healthz 用它判「执行器是否还活着」，超过阈值直接 503。
- v22：审计项目归属 —— audit_log.project_id（项目级动作不再借用 experiment_id），
      支撑项目 owner 的 /api/projects/<pid>/audit。
- v23：实验台账（第十三版 N1/N5）—— experiment_hypotheses 假设表；
      run_batches.steps_json/kind（步骤流水线）；run_queue.batch_id/step_index。
- v24：从 idea 到代码的流程 —— experiments.download_source（HF / HF 镜像 / 魔搭）
      与 remote_subdir（代码在服务器上的父目录）；experiment_drafts 创建草稿表。
- v25：项目任务清单 —— project_tasks（实验 / 负责人 / 预计完成 / 实际完成）。
- v26：实验能力扩展（第十八版）—— runs.source/external_id/external_json（外部导入）、
      hosts.scheduler（Slurm）、regression_watches（回归看护）、metric_defs（指标字典）、
      eval_tasks / eval_items / eval_assignments / eval_ratings（人工评估与盲评）。
- v27：自适应参数搜索（第十九版 G1）—— run_batches.space_json/objective_json/
      pruner_json/max_trials/seed/best_trial_id/stop_reason + hpo_trials 表。
- v28：数据重叠与泄漏检查（第十九版 G2）—— dataset_files 文件级清单、
      project_datasets.manifest_at/manifest_meta_json、projects.dataset_strict。
- v29：文献卡片与引用闭环（第十九版 G3）—— refs 文献表 + experiment_refs 关联表。
- v30：实验迭代器（第十九版 G4）—— iteration_plans 迭代计划 + iteration_rounds
      逐轮建议 / 决定 / 审计。
- v31：队列优先级与时间窗（第十九版 G6）—— run_queue.priority/not_before/
      deadline/window_json，排序改按优先级。
- v32：研究想法池（第二十版 H1）—— research_ideas 想法表 + idea_refs 文献关联。
- v33：数据集同步（第二十版 H2）—— data_transfers 传输任务表（进度 / 清单 / 校验）。
- v34：开跑前试跑（第二十版 H3）—— runs.purpose/smoke_json、projects.require_smoke。
- v35：运行进度预测（第二十版 H4）—— runs.eta_json/deadline_at/eta_notified_json、
      projects.eta_alerts。
- v36：检查点登记（第二十版 H5）—— checkpoint_meta 元数据表（step / epoch / 指标 / 标签）。
- v37：多种子重复（第二十版 H6）—— run_batches.kind='replication' 的
      source_run_id / n / seed_policy + runs.replicate_of_run_id。
- v38：文件助手合并问答与任务 —— agent_tasks.context（派任务时的当前文件等现场）
      与 agent_tasks.model（对话里选的模型，重排继续沿用）。
- v39：消融批次（第二十二版 J3）—— run_batches.variants_json、runs.ablation_json。
- v40：错误分析台（第二十二版 J2）—— error_reviews / error_cases。
- v41：文献雷达（第二十二版 J1）—— ref_watches / ref_feed_items。
- v42：算力账（第二十二版 J5）—— gpu_samples.power_w / power_limit_w、
      gpu_samples_daily.energy_wh。
- v43：组会汇报编辑（第22版 J4 延伸）—— present_decks 保存每个用户对固定模版
      演示内容的个性化修改（按 user_id + kind + target_id 唯一）。
"""

CURRENT_VERSION = 43


class SchemaTooNew(RuntimeError):
    """库结构版本高于当前程序：多半是升级后又回退了程序（坑 7）。

    这是**唯一**必须拒绝启动的情况：高版本库里可能有当前代码不认识的列，
    冒然执行 `CREATE TABLE IF NOT EXISTS` 之外的逻辑会把库写成半新半旧。
    消息里直接给恢复路径，不让人去翻文档。
    """

    def __init__(self, db_version, code_version):
        self.db_version = int(db_version)
        self.code_version = int(code_version)
        super().__init__(self._describe())

    def _describe(self):
        snaps, backups = [], []
        try:
            # 延迟导入：maintenance 依赖本模块，顶层互相 import 会成环
            from core.storage import maintenance
            snaps = maintenance.list_snapshots()
            backups = maintenance.list_backups()
        except Exception:
            pass
        lines = ["库结构 v%d 高于当前程序 v%d（可能升级后又回退了版本）。"
                 % (self.db_version, self.code_version),
                 "请用 v%d 的程序启动，或从升级前快照恢复：" % self.db_version]
        if snaps:
            lines.append("  最近的迁移前快照：%s" % snaps[0]["path"])
            lines.append("  恢复：rekit snapshot restore %s" % snaps[0]["name"])
        elif backups:
            lines.append("  最近的备份包：%s" % backups[0]["path"])
            lines.append("  恢复：rekit unpack %s --into <空目录>" % backups[0]["name"])
        else:
            lines.append("  没有可用的快照或备份：请换回能识别 v%d 的程序版本" % self.db_version)
        return "\n".join(lines)


def version_of(conn):
    """读取 schema_meta.version；老库或新库都返回 0。"""
    try:
        row = conn.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()
    except Exception:
        return 0
    if not row:
        return 0
    try:
        value = row["value"] if hasattr(row, "keys") else row[0]
        return int(value)
    except Exception:
        return 0


def set_version(conn, version):
    conn.execute("CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute(
        "INSERT INTO schema_meta(key, value) VALUES('version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(int(version)),))
    conn.commit()
