#!/usr/bin/env bash
set -euo pipefail

# Manual / first-time launch of Vault City AI production containers (Nginx proxies -> 127.0.0.1:8000)
cd "$(dirname "$0")"

if ! command -v docker >/dev/null 2>&1; then
  echo "[1/3] Installing Docker Engine & Compose plugin..."
  curl -fsSL https://get.docker.com | sudo sh
  sudo usermod -aG docker "${USER}" || true
fi

if docker info >/dev/null 2>&1; then
  DOCKER="docker"
else
  DOCKER="sudo docker"
fi

mkdir -p logs

COMPOSE="$DOCKER compose -f docker-compose.prod.yml"
if [ -f ".env.prod" ]; then
  COMPOSE="$DOCKER compose --env-file .env.prod -f docker-compose.prod.yml"
else
  echo "Notice: .env.prod not found; using environment / compose defaults."
fi

echo "[2/3] Building & starting db, redis, and backend..."
$COMPOSE up -d --build --remove-orphans

echo "[3/3] Waiting for backend healthcheck (http://127.0.0.1:8000/api/v1/health)..."
for i in $(seq 1 30); do
  if curl -fsS http://127.0.0.1:8000/api/v1/health >/dev/null 2>&1; then
    echo "Healthy: http://127.0.0.1:8000/api/v1/health (ready for Nginx)"
    $COMPOSE ps
    exit 0
  fi
  sleep 2
done

echo "WARNING: Backend did not pass healthcheck within 60s. Logs:"
$COMPOSE logs --tail=50 backend
exit 1
