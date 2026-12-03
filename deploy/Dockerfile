# REKIT 生产镜像：一个镜像、两种角色（web / worker）。
#   docker compose -f deploy/docker-compose.yml up -d
# 说明见 deploy/README.md。
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    REKIT_ROOT=/app \
    REKIT_LOG_FORMAT=json \
    REKIT_HOST=0.0.0.0 \
    REKIT_PORT=7788

WORKDIR /app

# openssh-client：SSH 部署目标机要用；git：代码快照与谱系；curl：healthcheck
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates curl git openssh-client build-essential libsqlite3-0 \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
 && pip install --no-cache-dir gunicorn

COPY . .

RUN mkdir -p /app/data/logs \
 && useradd --create-home --shell /usr/sbin/nologin rekit \
 && chown -R rekit:rekit /app
USER rekit

EXPOSE 7788
VOLUME ["/app/data"]

# 自签证书 + 反代探活（verbose 里带执行器心跳，执行器挂了容器就变 unhealthy）
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD python -c "import ssl,urllib.request;ctx=ssl._create_unverified_context();\
urllib.request.urlopen('https://127.0.0.1:7788/healthz?verbose=1',context=ctx,timeout=4)" || exit 1

ENTRYPOINT ["/bin/sh", "/app/deploy/docker-entrypoint.sh"]
