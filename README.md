> **语言 / Language**：中文 ｜ [English](README_EN.md)

# 科研实验助手

把「一个研究想法」变成「一份跑完的实验报告」的本地工具：写下创新点，自动生成方案与代码，在本机或 SSH 服务器上部署运行，全程盯日志和指标，跑完自动总结并核验结果。

```
创新点 → 实验方案 → 可执行代码 → 本机 / SSH 部署运行 → 实时监控 → 自动总结
```

## 启动

```bash
# 1. 安装依赖
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

# 2. 启动服务
.venv/bin/python app.py
# 或
./rekit server start
```

打开 `https://127.0.0.1:7788`（自签证书，浏览器点「继续访问」）。首次启动自动创建 `admin`，初始密码用 `./rekit admin-password` 查看；也可在登录页自助注册。

建议按顺序配置：

1. **设置**页选厂商（内置智谱 / DeepSeek / Qwen / Kimi / MiniMax / OpenAI / Ollama / vLLM，也可自定义任意 OpenAI 兼容地址），填 `api_key` 后点「测试连通性」。本地 / 内网免鉴权服务可留空 Key，地址只填到 `/v1` 这一层
2. **服务器**页加一台 SSH 主机，点「测试连接」（没有服务器可跳过：创建实验时「跑在哪」选「本机」，直接跑在部署本服务的这台机器上）
3. 回首页写创新点、创建实验

不配 LLM 也能跑，系统会生成占位方案和代码用于验证链路。也可以完全用命令行：`./rekit auto -i @想法.md`。

## 生产启动（Web / Worker 分离）

单进程 `./rekit server start` 够日常用。放到服务器长期跑，建议拆成两个进程：web 只服务页面，worker 只跑队列与巡检，互不拖累。

```bash
# 本机 / 单机生产：gunicorn 起 web，执行与巡检交给独立 worker
REKIT_ROLE=web    .venv/bin/python -m gunicorn -w 4 -k gthread --threads 8 -b 127.0.0.1:7788 app:app
REKIT_ROLE=worker .venv/bin/python -m core.execution.daemon

# 或者一条命令（gunicorn 没装会自动回退到单进程）
./rekit server start --prod
```

容器、systemd、launchd 三套交付物在 **[deploy/](deploy/README.md)**，含环境变量速查与上线检查表。探活用 `GET /healthz?verbose=1`：会给出迁移版本、执行器心跳年龄、队列长度、磁盘余量；执行器掉线时直接 503（设 `REKIT_EXPECT_WORKER=1`）。

## 部署与访问

默认只监听 `127.0.0.1:7788`（HTTPS + 自签证书），改 `data/config.json` 后需 `./rekit server restart` 才生效。

本地 / 内网 / 公网三种场景的具体改法、nginx 与 Caddy 反代示例、上线前检查表和常见问题，见 **[docs/部署与访问.md](docs/部署与访问.md)**。

## 配置与运维

模型接口地址（本地 / 内网 / 公网）、账号与找回密码（邮件服务、SMTP 授权码）、数据存储（SQLite / PostgreSQL / MySQL）的详细说明，见 **[docs/配置与运维.md](docs/配置与运维.md)**。

## 只读 API（脚本 / CLI 用）

- `GET /api/timeline?limit=80`：跨实验的最近动态（审计 + 事件流，JSON，需登录或带 API token）。首页「最近动态」卡片走服务端渲染，此接口只给 CLI / 外部看板 / 脚本拉取，不承载页面交互，改前端时无需同步维护。

## 核心功能

一句话：创新点进，实验报告出——生成方案与代码、SSH 部署运行、实时盯日志与指标，跑完自动总结并核验每个数字。

- **实验流水线**：文稿拖入即写创新点，可附 baseline 代码（文件 / 文件夹 / zip，保留目录结构）；方案与代码自动生成且可改，本机或 SFTP 部署后每 3 秒读日志、采 GPU、解析指标。
- **可信与规范**：Git 快照（Diff / 恢复 / Fork）、预注册判据锁定、结果核验与证据回查、AI 五档可信分级、全量审计。
- **实验资产与治理**：数据版本与指纹漂移提醒、运行产物自动归档与断点续跑、复现包导出与校验、参数网格批量运行、指标护栏与失败诊断、统计检验与功效估算、结论库、成本预估、跨实验对比与指标导出。
- **实验台账**：假设台账（建议判定 + 采纳才落审计）、项目级组合矩阵（Δ / 判据 x/y / 假设支持比 / 花费一屏纵览）、失败按签名聚类批量重排、参数敏感性给出下一轮建议组合、步骤流水线（上游失败下游跳过）、两次 run 按 数据 &gt; 代码 &gt; 超参归因、多实验同组对比固定效应合并（附 I²）、每点成本排序。
- **团队与卡卡**：项目角色隔离、好友复核与私信、管理员运营看板与审计页、卡卡三阶段智能体、项目群聊、GPU 排队。
- **网页终端与效率**：真 PTY 多会话终端 + 文件模式（预览 / 编辑 / 上传）、`rekit` 命令行、备份恢复、`⌘K` 全局搜索、中英文切换。

完整功能清单与操作步骤不在此展开，见文档：

- [项目介绍](docs/项目介绍.html)：定位、整体设计与功能地图
- [使用指南](docs/使用指南.html)：从安装配置到跑完第一个实验的逐步说明、FAQ 与命令行参考

服务启动后，登录进入工作台首页有「使用指南」按钮，直接打开同一份说明，不必回仓库找文件。

想先看效果，不需要 SSH 与 LLM：

```bash
python3 tools/demo_running.py --reset    # 造一个「运行中」实验，体验监控与卡卡盯梢
python3 tools/demo_finished.py --reset   # 造一个「已跑完待总结」实验，体验实验后总结
```
