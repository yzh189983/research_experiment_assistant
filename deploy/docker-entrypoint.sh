#!/bin/sh
# 容器入口：按 REKIT_ROLE 决定跑 web 还是 worker。
#   REKIT_ROLE=web     gunicorn app:app（只服务 HTTP / WebSocket）
#   REKIT_ROLE=worker  python -m core.execution.daemon（队列 / 巡检 / 回收）
set -eu

cd "${REKIT_ROOT:-/app}"

# gunicorn 不会自己造证书，先确保自签证书存在（只生成一次，挂载 data 后复用）
if [ "${REKIT_ROLE:-web}" = "web" ]; then
  python - <<'PY'
import os
from core import crypto
os.makedirs("data/certs", exist_ok=True)
crypto.ensure_tls_cert("data/certs/local-cert.pem", "data/certs/local-key.pem")
PY
fi

case "${REKIT_ROLE:-web}" in
  worker)
    exec python -m core.execution.daemon
    ;;
  web)
    exec python -m gunicorn \
      -w "${REKIT_GUNICORN_WORKERS:-4}" \
      -k "${REKIT_GUNICORN_WORKER_CLASS:-gthread}" \
      --threads "${REKIT_GUNICORN_THREADS:-8}" \
      --timeout 120 \
      --access-logfile - \
      --error-logfile - \
      -b "0.0.0.0:${REKIT_PORT:-7788}" \
      --certfile data/certs/local-cert.pem \
      --keyfile data/certs/local-key.pem \
      app:app
    ;;
  *)
    exec python app.py
    ;;
esac
