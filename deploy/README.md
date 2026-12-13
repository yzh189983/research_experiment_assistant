# 生产部署

REKIT 平时 `./rekit server start` 单进程就能用（本机 + SQLite）。放到服务器长期跑，建议把
**Web** 和 **Worker** 拆成两个进程：

```
web     gunicorn app:app                 只服务 HTTP / SSE，不碰执行状态
worker  python -m core.execution.daemon  队列 / 租约巡检 / 探活 / 结算，不监听端口
```

拆开的好处：gunicorn 开 4 个 worker 不会各自跑一份队列（虽然有租约兜底，但那是在白跑）；
web 进程重启不影响正在跑的 run；worker 挂了 `/healthz` 立刻报出来，而不是等用户发现任务不动。

两者通过 SQLite 里的 `run_leases` 协作：谁抢到租约谁负责这个 run，租约 15 秒过期、
5 秒续一次，过期后任何一方都能接管。

## 一、Docker Compose（推荐）

```bash
cp config.example.json data/config.json      # 首次：填模型地址等
docker compose -f deploy/docker-compose.yml up -d --build
docker compose -f deploy/docker-compose.yml logs -f worker
```

- 数据都在宿主机的 `./data`（数据库、证书、日志、工作区、上传的数据集），两个服务共用；
- `~/.ssh` 只读挂进容器，SSH 服务器部署靠它；
- web 容器设了 `REKIT_EXPECT_WORKER=1`：worker 心跳超过 90 秒没更新，`/healthz?verbose=1`
  返回 503，`docker ps` 直接看到 unhealthy；
- 对外只暴露 `7788`，HTTPS 自签证书由入口脚本首次启动时生成，正式环境建议在反代上换真证书。

## 二、systemd（Linux）

```bash
sudo useradd -m -d /opt/rekit rekit
sudo -u rekit git clone <repo> /opt/rekit && cd /opt/rekit
sudo -u rekit python3 -m venv .venv && sudo -u rekit .venv/bin/pip install -r requirements.txt gunicorn
sudo cp deploy/systemd/rekit-*.service deploy/systemd/rekit.target /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now rekit.target
systemctl status rekit-web rekit-worker
journalctl -u rekit-worker -f
```

`REKIT_LOG_FORMAT=json` 已经写进 unit，日志可以直接进 Loki / ELK。

## 三、launchd（macOS）

```bash
sed -i '' "s#/Users/YOU/rekit#$PWD#g" deploy/launchd/*.plist
cp deploy/launchd/*.plist ~/Library/LaunchAgents/
launchctl load -w ~/Library/LaunchAgents/com.rekit.web.plist
launchctl load -w ~/Library/LaunchAgents/com.rekit.worker.plist
```

macOS 上服务只在本地监听 `127.0.0.1:7788`；要对外访问，前面加一层 Caddy / nginx 反代
（配置见 `docs/部署与访问.md`）。

## 环境变量速查

| 变量 | 默认 | 作用 |
| --- | --- | --- |
| `REKIT_ROLE` | `all` | `web` 只服务 HTTP；`worker` 只跑执行；`all` 单进程全干 |
| `REKIT_EXPECT_WORKER` | 空 | `1` 时执行器心跳超时 → `/healthz` 503（反代报警用） |
| `REKIT_GUNICORN_WORKERS` / `_THREADS` | `4` / `8` | gunicorn 并发度（SSE 长连接占线程，别把 threads 调太小） |
| `REKIT_MAX_ACTIVE_RUNS` | `2` | worker 同时跑几个 run |
| `REKIT_MAX_PROJECT_RUNS` | `1` | 队列里同一项目同时最多几个 run；`0` 表示不做项目公平限制 |
| `REKIT_QUEUE_PATROL_SEC` | `10` | 运行队列巡检间隔（按优先级取队首、检查时间窗） |
| `REKIT_LEASE_PATROL_SEC` | `5` | 租约巡检间隔（租约 15s、续约 5s） |
| `REKIT_LOG_FORMAT` | 文本 | `json` 输出结构化日志 |
| `REKIT_LOG_LEVEL` | `INFO` | 日志级别 |

## 上线检查

1. `curl -sk 'https://127.0.0.1:7788/healthz?verbose=1'` — 看到 `db: ok`、
   `worker.beat_age_sec` 在几十秒内、`schema_version.code == db`、`disk_free_gb` 还有余量；
2. 建一个「本机」跑的实验，确认 `runs` 从 pending 变 running 再变 finished；
3. 中间 `sudo systemctl restart rekit-worker`：任务应当被接管继续，而不是永远卡在 running；
4. 备份：`data/app.db` 是唯一真相，停 worker 后 `sqlite3 data/app.db ".backup ..."` 或用
   `./rekit backup`；日志与工作区可单独归档。
