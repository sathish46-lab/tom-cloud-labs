#!/bin/bash
# scripts/env-up.sh — ensure external networks exist, create missing volumes,
# then docker compose up -d, then list stopped lab containers on $FRONTEND_NET.
set -euo pipefail

cd "$(dirname "$0")/.."
[ -f .env ] || { echo "FATAL: no .env in $(pwd)"; exit 1; }
set -a; . ./.env; set +a

echo "[env-up] Ensuring external networks exist..."
./scripts/bootstrap-docker.sh

echo "[env-up] docker compose up -d..."
docker compose up -d

echo "[env-up] Stopped lab containers on $FRONTEND_NET (not auto-started):"
docker ps -a --filter "network=$FRONTEND_NET" --filter "status=exited" --format '{{.Names}} {{.Image}} {{.Labels}}' \
    | grep -v 'com.docker.compose.project=' || true
