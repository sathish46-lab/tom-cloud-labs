#!/bin/bash
# scripts/env-down.sh — stop unmanaged lab containers on $FRONTEND_NET, then compose down.
set -euo pipefail

cd "$(dirname "$0")/.."
[ -f .env ] || { echo "FATAL: no .env in $(pwd)"; exit 1; }
set -a; . ./.env; set +a

FRONTEND_NET="${FRONTEND_NET:?Set FRONTEND_NET in .env}"

echo "[env-down] Containers on $FRONTEND_NET not managed by compose:"
docker ps --filter "network=$FRONTEND_NET" --format '{{.Names}} {{.Image}} {{.Status}} {{.Labels}}' \
    | grep -v 'com.docker.compose.project=' || true

echo "[env-down] Stopping unmanaged lab containers (docker stop, never rm)..."
docker ps --filter "network=$FRONTEND_NET" --format '{{.Names}} {{.Labels}}' \
    | grep -v 'com.docker.compose.project=' \
    | awk '{print $1}' \
    | xargs -r docker stop || true

echo "[env-down] docker compose down..."
docker compose down
