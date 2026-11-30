#!/bin/bash
# scripts/dev-local-tls.sh — create a local CA + server certificate for dev
# and install them into the Traefik volume ($VOL_TRAEFIK_CONF).
# Safe to re-run: CA is created once, server cert is regenerated every run.
set -euo pipefail

cd "$(dirname "$0")/.."
[ -f .env ] || { echo "FATAL: no .env in $(pwd)"; exit 1; }
set -a; . ./.env; set +a

# Guard: never run against PROD.
if [ "${VPS_CONTAINER:-}" = "TomCloudLab" ]; then
    echo "FATAL: VPS_CONTAINER=TomCloudLab — this script is for DEV only."
    exit 1
fi
case "${COMPOSE_PROFILES:-}" in
    *prod*) echo "FATAL: COMPOSE_PROFILES contains 'prod' — refusing to run."; exit 1 ;;
esac

VOL_TRAEFIK_CONF="${VOL_TRAEFIK_CONF:?Set VOL_TRAEFIK_CONF in .env}"
VPS_CONTAINER="${VPS_CONTAINER:?Set VPS_CONTAINER in .env}"
MAIN_DOMAIN="${MAIN_DOMAIN:?Set MAIN_DOMAIN in .env}"
VPN_DOMAIN="${VPN_DOMAIN:?Set VPN_DOMAIN in .env}"
MQS_DOMAIN="${MQS_DOMAIN:?Set MQS_DOMAIN in .env}"
CODE_DOMAIN="${CODE_DOMAIN:?Set CODE_DOMAIN in .env}"

CERT_DIR="$HOME/Development/devcerts"
mkdir -p "$CERT_DIR"
chmod 700 "$CERT_DIR"

CA_CERT="$CERT_DIR/devlab-ca.pem"
CA_KEY="$CERT_DIR/devlab-ca-key.pem"

# ── Local CA: created once, reused on every re-run ──────────────────────
if [ ! -f "$CA_CERT" ] || [ ! -f "$CA_KEY" ]; then
    echo "[dev-local-tls] Creating local CA (one-time)..."
    docker run --rm --entrypoint openssl -v "$CERT_DIR:/c" dev_lab:latest \
        req -x509 -newkey rsa:4096 -nodes \
            -keyout /c/devlab-ca-key.pem \
            -out /c/devlab-ca.pem \
            -days 3650 \
            -subj "/CN=Dev_lab Local CA" \
            -addext "basicConstraints=critical,CA:TRUE" \
            -addext "keyUsage=critical,keyCertSign,cRLSign" >/dev/null 2>&1
    chmod 600 "$CA_KEY"
    echo "[dev-local-tls] CA created: $CA_CERT"
else
    echo "[dev-local-tls] CA already exists: $CA_CERT (reusing)"
fi

CA_FINGERPRINT=$(openssl x509 -in "$CA_CERT" -noout -fingerprint -sha256 2>/dev/null | cut -d= -f2)

# ── Server certificate: regenerated every run ───────────────────────────
cat > "$CERT_DIR/dev-local.ext" <<EOF
basicConstraints=CA:FALSE
keyUsage=digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=DNS:$MAIN_DOMAIN,DNS:$VPN_DOMAIN,DNS:$MQS_DOMAIN,DNS:$CODE_DOMAIN,DNS:*.$CODE_DOMAIN,DNS:localhost,IP:127.0.0.1
EOF

docker run --rm --entrypoint openssl -v "$CERT_DIR:/c" dev_lab:latest \
    req -newkey rsa:2048 -nodes \
        -keyout /c/dev-local-key.pem \
        -out /c/dev-local.csr \
        -subj "/CN=$MAIN_DOMAIN" >/dev/null 2>&1

docker run --rm --entrypoint openssl -v "$CERT_DIR:/c" dev_lab:latest \
    x509 -req -in /c/dev-local.csr \
        -CA /c/devlab-ca.pem -CAkey /c/devlab-ca-key.pem \
        -CAcreateserial -out /c/dev-local.pem \
        -days 825 \
        -extfile /c/dev-local.ext >/dev/null 2>&1

chmod 600 "$CERT_DIR/dev-local-key.pem"

# ── Copy certs into the Traefik volume ──────────────────────────────────
docker run --rm \
    -v "$CERT_DIR:/c:ro" \
    -v "$VOL_TRAEFIK_CONF:/t" \
    alpine \
    sh -c 'mkdir -p /t/certs && cp /c/dev-local.pem /c/dev-local-key.pem /t/certs/ && chmod 600 /t/certs/dev-local-key.pem'

# ── Write Traefik dynamic TLS config ────────────────────────────────────
cat > "$CERT_DIR/dev-local-tls.yml" <<EOF
tls:
  certificates:
    - certFile: /etc/traefik/certs/dev-local.pem
      keyFile: /etc/traefik/certs/dev-local-key.pem
  stores:
    default:
      defaultCertificate:
        certFile: /etc/traefik/certs/dev-local.pem
        keyFile: /etc/traefik/certs/dev-local-key.pem
EOF

docker run --rm \
    -v "$CERT_DIR:/c:ro" \
    -v "$VOL_TRAEFIK_CONF:/t" \
    alpine \
    sh -c 'cp /c/dev-local-tls.yml /t/dynamic/dev-local-tls.yml'

# ── Restart Traefik ─────────────────────────────────────────────────────
echo "[dev-local-tls] Restarting Traefik in $VPS_CONTAINER..."
docker exec "$VPS_CONTAINER" systemctl restart traefik 2>/dev/null || {
    echo "[dev-local-tls] systemctl restart failed, trying start..."
    docker exec "$VPS_CONTAINER" systemctl start traefik 2>/dev/null || true
}

echo ""
echo "========================================================================"
echo "CA fingerprint (should be identical on every re-run):"
echo "  $CA_FINGERPRINT"
echo ""
echo "NEXT STEP (run ONCE, macOS will prompt for your password):"
echo "  security add-trusted-cert -r trustRoot -k ~/Library/Keychains/login.keychain-db $CA_CERT"
echo ""
echo "Then quit and reopen your browser and open: https://$MAIN_DOMAIN/"
echo "========================================================================"
