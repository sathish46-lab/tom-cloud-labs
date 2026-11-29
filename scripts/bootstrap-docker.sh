#!/bin/bash
# scripts/bootstrap-docker.sh — idempotent pre-flight for docker compose up.
# Creates ONLY external networks (tomweb_services and $FRONTEND_NET).
# Never auto-creates data volumes; prints missing ones with create commands.
set -euo pipefail

cd "$(dirname "$0")/.."
[ -f .env ] || { echo "FATAL: no .env in $(pwd)"; exit 1; }
set -a; . ./.env; set +a

FRONTEND_NET="${FRONTEND_NET:?Set FRONTEND_NET in .env}"
FRONTEND_SUBNET="${FRONTEND_SUBNET:?Set FRONTEND_SUBNET in .env}"

echo "[bootstrap-docker] Creating external network 'tomweb_services' subnet 10.20.208.0/24 ip-range 10.20.208.128/25..."
if docker network inspect tomweb_services >/dev/null 2>&1; then
    echo "[bootstrap-docker] network 'tomweb_services' exists — skipping"
else
    docker network create --driver bridge --subnet 10.20.208.0/24 --ip-range 10.20.208.128/25 tomweb_services >/dev/null
    echo "[bootstrap-docker] created network 'tomweb_services'"
fi

echo "[bootstrap-docker] Creating external network '$FRONTEND_NET' subnet $FRONTEND_SUBNET..."
if docker network inspect "$FRONTEND_NET" >/dev/null 2>&1; then
    echo "[bootstrap-docker] network '$FRONTEND_NET' exists — skipping"
else
    docker network create --driver bridge --subnet "$FRONTEND_SUBNET" "$FRONTEND_NET" >/dev/null
    echo "[bootstrap-docker] created network '$FRONTEND_NET'"
fi

echo "[bootstrap-docker] Checking external volumes..."
MISSING=()
for vol in "${VOL_PLATFORM_MONGO:?}" "${VOL_PLATFORM_REDIS:?}" \
           "${VOL_WIREGUARD_CONF:?}" "${VOL_STORAGE:?}" "${VOL_TRAEFIK_CONF:?}" \
           "${VOL_MONGO_SERVICE:?}" "${VOL_REDIS_SERVICE:?}" \
           "${VOL_MYSQL_SERVICE:?}" "${VOL_POSTGRES_SERVICE:?}" \
           "${VOL_MARIADB_SERVICE:?}" "${VOL_RABBITMQ_SERVICE:?}"; do
    if docker volume inspect "$vol" >/dev/null 2>&1; then
        echo "[bootstrap-docker] volume '$vol' exists — skipping"
    else
        echo "[bootstrap-docker] MISSING volume '$vol'"
        MISSING+=("$vol")
    fi
done

if [ ${#MISSING[@]} -gt 0 ]; then
    echo ""
    echo "[bootstrap-docker] FATAL: create these volumes before docker compose up:"
    for vol in "${MISSING[@]}"; do
        echo "  docker volume create $vol"
    done
    exit 1
fi
echo "[bootstrap-docker] All external volumes present."
