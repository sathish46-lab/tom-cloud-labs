#!/bin/bash
set -u

# CI job containers (GitLab docker executor: image runs entrypoint + the job
# script as one shell) must NOT boot the platform — the job script itself
# boots a nested ci-test container for that. GitLab injects job variables
# into the shell only, NOT into the container env, so DEVLAB_SKIP_BOOT may be
# unset here; instead detect the executor structurally: the runner always
# passes a shell command ($@ non-empty), and sets CI=true for containers that
# receive env. Real platform containers boot with NO command — that's how
# docker run/compose/the nested ci-test container start.
if [ -n "${1:-}" ] || [ "${DEVLAB_SKIP_BOOT:-}" = "1" ] || [ "${CI:-}" = "true" ]; then
    echo "[INFO] Skip-boot detected (CI command/flag) — handing control to the shell."
    exec "$@"
fi

# Configuration settings (Defaults or from ENV)
export MAIN_DOMAIN=${MAIN_DOMAIN:-tomweb.in}
export VPN_DOMAIN=${VPN_DOMAIN:-vpn.tomweb.in}
export MQS_DOMAIN=${MQS_DOMAIN:-mq.tomweb.in}
export CODE_DOMAIN=${CODE_DOMAIN:-tomweb.shop}
export NEWS_DOMAIN=${NEWS_DOMAIN:-}
export SSL_EMAIL=${SSL_EMAIL:-admin@example.com}

echo "[INFO] Running Pre-boot Initialization in Entrypoint..."

# 1. WireGuard Configuration (Idempotent - always fixes Interface, preserves Peers)
echo "[INFO] Configuring WireGuard..."

# Enable IP forwarding (required for WireGuard routing)
sysctl -w net.ipv4.ip_forward=1 > /dev/null 2>&1

if [ ! -f /etc/wireguard/privatekey ]; then
    echo "[INFO] Generating new WireGuard keys..."
    PRIVATE_KEY=$(wg genkey)
    PUBLIC_KEY=$(echo "$PRIVATE_KEY" | wg pubkey)
    echo "$PRIVATE_KEY" > /etc/wireguard/privatekey
    echo "$PUBLIC_KEY" > /etc/wireguard/publickey
    chmod 600 /etc/wireguard/privatekey
else
    PRIVATE_KEY=$(cat /etc/wireguard/privatekey)
    PUBLIC_KEY=$(cat /etc/wireguard/publickey)
    echo "[INFO] Using existing WireGuard keys."
fi

# Extract existing [Peer] blocks from current config (if any)
EXISTING_PEERS=""
if [ -f /etc/wireguard/wg0.conf ]; then
    EXISTING_PEERS=$(awk '/^\[Peer\]/,0' /etc/wireguard/wg0.conf)
fi

# Detect Docker network name — compose env var wins, then config.json, then env.json
DOCKER_NETWORK="${FRONTEND_NET:-}"
if [ -z "$DOCKER_NETWORK" ] || [ "$DOCKER_NETWORK" = "null" ]; then
    DOCKER_NETWORK=$(jq -r '.docker_network_name // empty' /opt/labs-control-panel/config.json 2>/dev/null)
fi
if [ -z "$DOCKER_NETWORK" ] || [ "$DOCKER_NETWORK" = "null" ]; then
    DOCKER_NETWORK=$(jq -r '.docker_network_name // empty' /var/www/env.json 2>/dev/null)
fi
if [ -z "$DOCKER_NETWORK" ] || [ "$DOCKER_NETWORK" = "null" ]; then
    DOCKER_NETWORK=$(docker network ls --format '{{.Name}}' | grep -E "(dev_lab_frontend|Dev_lab)" | head -n 1)
fi
if [ -z "$DOCKER_NETWORK" ] || [ "$DOCKER_NETWORK" = "null" ]; then
    DOCKER_NETWORK="dev_lab_frontend"
fi

# Detect Docker bridge interface for forwarding rules
DOCKER_BRIDGE=$(docker network inspect "$DOCKER_NETWORK" --format '{{.Id}}' 2>/dev/null | cut -c1-12)
if [ -n "$DOCKER_BRIDGE" ]; then
    BRIDGE_IF="br-${DOCKER_BRIDGE}"
else
    BRIDGE_IF=""
fi

# Detect default-route interface for host-facing NAT/masquerade rules
DEF_IF=$(ip route show default 2>/dev/null | awk '{print $5; exit}')
if [ -z "$DEF_IF" ]; then
    DEF_IF="eth0"
fi

# Fetch tunnel prefix — compose env var (WG_TUNNEL_PREFIX) wins, then config.json, then env.json
# Fail with a clear error if unset.
TUNNEL_PREFIX="${WG_TUNNEL_PREFIX:-}"
if [ -z "$TUNNEL_PREFIX" ] || [ "$TUNNEL_PREFIX" = "null" ]; then
    TUNNEL_PREFIX=$(jq -r '.tunnel_ip // empty' /opt/labs-control-panel/config.json 2>/dev/null)
fi
if [ -z "$TUNNEL_PREFIX" ] || [ "$TUNNEL_PREFIX" = "null" ]; then
    TUNNEL_PREFIX=$(jq -r '.tunnel_ip // empty' /var/www/env.json 2>/dev/null)
fi
if [ -z "$TUNNEL_PREFIX" ] || [ "$TUNNEL_PREFIX" = "null" ]; then
    echo "FATAL: WG_TUNNEL_PREFIX not set in .env, config.json, or env.json"
    exit 1
fi
TUNNEL_IP="${TUNNEL_PREFIX}1/16"

# Always regenerate the [Interface] section (self-healing)
# NOTE: No SaveConfig - peers are managed by wg set commands
cat <<EOF > /etc/wireguard/wg0.conf
[Interface]
Address = $TUNNEL_IP
PostUp = iptables -A FORWARD -i wg0 -o $DEF_IF -j ACCEPT
PostUp = iptables -t nat -I POSTROUTING -o $DEF_IF -j MASQUERADE
PostUp = iptables -I FORWARD 1 -i wg0 -d 10.20.209.0/24 -j DROP
${BRIDGE_IF:+PostUp = iptables -A FORWARD -i wg0 -o $BRIDGE_IF -j ACCEPT}
${BRIDGE_IF:+PostUp = iptables -t nat -I POSTROUTING -o $BRIDGE_IF -j MASQUERADE}
PreDown = iptables -D FORWARD -i wg0 -o $DEF_IF -j ACCEPT
PreDown = iptables -t nat -D POSTROUTING -o $DEF_IF -j MASQUERADE
PreDown = iptables -D FORWARD 1 -i wg0 -d 10.20.209.0/24 -j DROP
${BRIDGE_IF:+PreDown = iptables -D FORWARD -i wg0 -o $BRIDGE_IF -j ACCEPT}
${BRIDGE_IF:+PreDown = iptables -t nat -D POSTROUTING -o $BRIDGE_IF -j MASQUERADE}
ListenPort = 51820
PrivateKey = $PRIVATE_KEY
EOF

# Re-append preserved [Peer] entries (skip any orphan peers with no AllowedIPs)
if [ -n "$EXISTING_PEERS" ]; then
    echo "" >> /etc/wireguard/wg0.conf
    echo "$EXISTING_PEERS" | awk '
        /^\[Peer\]/ { peer_block="[Peer]"; has_allowed=0; next }
        peer_block != "" && /^AllowedIPs/ { has_allowed=1; peer_block=peer_block"\n"$0; next }
        peer_block != "" && /^PublicKey/ { peer_block=peer_block"\n"$0; next }
        peer_block != "" && /^PersistentKeepalive/ { peer_block=peer_block"\n"$0; next }
        peer_block != "" && /^Endpoint/ { peer_block=peer_block"\n"$0; next }
        peer_block != "" && /^\[/ { if (has_allowed) print peer_block"\n"; peer_block="[Peer]"; has_allowed=0; next }
        peer_block != "" && /^$/ { if (has_allowed) print peer_block"\n"; peer_block=""; has_allowed=0; next }
        END { if (peer_block != "" && has_allowed) print peer_block }
    ' >> /etc/wireguard/wg0.conf
fi

sed -i '/^$/{ N; /^\n$/d }' /etc/wireguard/wg0.conf
chmod 600 /etc/wireguard/wg0.conf
echo "[INFO] WireGuard config regenerated (peers preserved)."

# Overlap guard: skip WireGuard if tunnel subnet overlaps another interface/route (except wg0/lo)
TUNNEL_SUBNET="${TUNNEL_PREFIX}0/16"
OVERLAP_DETECTED=""
# Check interface addresses
for iface in $(ip -br addr 2>/dev/null | awk '{print $1}' | grep -v '^lo$' | grep -v '^wg0$'); do
    if ip addr show "$iface" 2>/dev/null | grep -qE "inet ${TUNNEL_PREFIX}[0-9]"; then
        OVERLAP_DETECTED="$iface (address ${TUNNEL_PREFIX}...)"
        break
    fi
done
# Check routes (exclude wg0's own connected route)
if [ -z "$OVERLAP_DETECTED" ]; then
    OVERLAP_ROUTE=$(ip route show 2>/dev/null | grep -E "${TUNNEL_PREFIX}[0-9]+\.[0-9]+" | grep -v "dev wg0" | head -n 1)
    if [ -n "$OVERLAP_ROUTE" ]; then
        OVERLAP_DETECTED="route: $OVERLAP_ROUTE"
    fi
fi

if [ -n "$OVERLAP_DETECTED" ]; then
    echo "[FATAL] Tunnel subnet $TUNNEL_SUBNET overlaps $OVERLAP_DETECTED — skipping WireGuard startup."
    echo "[FATAL] Web app will still start without WireGuard."
else
    # Bring up the WireGuard interface
    if command -v wg-quick > /dev/null 2>&1; then
        wg-quick up wg0 || echo "[ERROR] wg-quick up wg0 failed (may already be up or missing NET_ADMIN)"
        echo "[INFO] WireGuard interface activated."
    else
        echo "[WARN] wg-quick not found — WireGuard interface not activated."
    fi
fi

# Fix Docker socket permissions so www-data can run docker stop/start
# Compose mounts /var/run/docker.sock at /var/docker.sock inside the container,
# but the socket is owned by root:docker with mode 660 — www-data needs access.
if [ -S /var/docker.sock ]; then
    chmod 666 /var/docker.sock 2>/dev/null || true
    echo "[INFO] Docker socket permissions fixed for www-data."
fi

# WireGuard Endpoint Resolution
WG_MODE="${WIREGUARD_MODE:-docker}"
WG_PORT="${WG_PUBLIC_PORT:-51820}"

if [ -n "$WG_ENDPOINT_HOST" ]; then
    # Explicit endpoint host from .env (e.g. 127.0.0.1 for dev, vpn.tomweb.in for prod)
    WG_ENDPOINT="${WG_ENDPOINT_HOST}:${WG_PORT}"
    echo "[INFO] WireGuard Endpoint: ${WG_ENDPOINT} (from WG_ENDPOINT_HOST)"
elif [ "$WG_MODE" = "vps" ]; then
    # VPS mode: prefer VPS_PUBLIC_IP env var, fallback to auto-detect
    if [ -n "${VPS_PUBLIC_IP:-}" ]; then
        WG_ENDPOINT="${VPS_PUBLIC_IP}:${WG_PORT}"
        echo "[INFO] WireGuard Mode: VPS (using VPS_PUBLIC_IP=${VPS_PUBLIC_IP})"
    else
        DETECTED_IP=$(curl -s --max-time 5 ifconfig.me 2>/dev/null || echo "")
        if [ -n "$DETECTED_IP" ]; then
            WG_ENDPOINT="${DETECTED_IP}:${WG_PORT}"
            echo "[INFO] WireGuard Mode: VPS (auto-detected IP=${DETECTED_IP})"
        else
            WG_ENDPOINT="${VPN_DOMAIN}:${WG_PORT}"
            echo "[WARN] WireGuard Mode: VPS — IP detection failed, falling back to VPN_DOMAIN (${VPN_DOMAIN})"
        fi
    fi
else
    # Docker mode: use DDNS domain (Cloudflare)
    WG_ENDPOINT="${VPN_DOMAIN}:${WG_PORT}"
    echo "[INFO] WireGuard Mode: Docker/DDNS (Endpoint: ${WG_ENDPOINT})"
fi

export WG_ENDPOINT
export WG_PORT

# 2. Generate Apache Configuration Files
echo "[INFO] Generating Apache Configuration..."

# Apache is the Traefik BACKEND only: never bind :80/:443 (Traefik owns those).
# Public site vhosts listen on 8083; Traefik proxies 80/443 → 127.0.0.1:8083.
cat <<EOF > /etc/apache2/ports.conf
Listen 8083
Listen 8080
Listen 8081
Listen 8082
Listen 8086
EOF

echo "[INFO] Generating Apache VirtualHosts..."

# X-Forwarded-Proto policy (per-environment via .env).
# true  → local/prod act-as-HTTPS: Apache always tells PHP the request was
#         HTTPS (Secure cookies, HSTS, wss://). Use https:// host entry.
# false → preserve Traefik's real X-Forwarded-Proto (pure HTTP mode).
FORCE_XFP_HTTPS="${FORCE_XFP_HTTPS:-true}"
if [ "$FORCE_XFP_HTTPS" = "true" ]; then
    XFP_HTTPS_HEADER='    RequestHeader set X-Forwarded-Proto "https"'
    echo "[INFO] FORCE_XFP_HTTPS=true — app treats every request as HTTPS"
else
    XFP_HTTPS_HEADER=""
    echo "[INFO] FORCE_XFP_HTTPS=false — preserving Traefik X-Forwarded-Proto (HTTP mode)"
fi
cat <<EOF > /etc/apache2/sites-available/error-service.conf
# Static branded error pages — deliberately decoupled from the labs app
# (no PHP bootstrap, no database): the page must render precisely when the
# app itself is the thing that failed.
<VirtualHost *:8086>
    ServerAdmin $SSL_EMAIL
    DocumentRoot "/var/www/labs/htdocs/error-pages"

    ErrorLog \${APACHE_LOG_DIR}/error_service.log
    CustomLog \${APACHE_LOG_DIR}/error_service_access.log combined

    <Directory "/var/www/labs/htdocs/error-pages">
            Options -Indexes +FollowSymLinks
            AllowOverride None
            Require all granted
            DirectoryIndex index.html
    </Directory>
</VirtualHost>
EOF

cat <<EOF > /etc/apache2/sites-available/labs.conf
<VirtualHost *:8083>
    ServerAdmin $SSL_EMAIL
    DocumentRoot "/var/www/labs/htdocs"
    ServerName $MAIN_DOMAIN

    ErrorLog \${APACHE_LOG_DIR}/error.log
    CustomLog \${APACHE_LOG_DIR}/access.log combined

    # MCP: all /mcp paths are handled by Apache/PHP via .htaccess.
    # The .htaccess routes OAuth/UI paths to PHP and proxies the MCP
    # protocol traffic (POST / SSE GET) to the Python MCP server on 8099.
    ProxyRequests Off
    ProxyPreserveHost Off
    ProxyPass /mcp !

    # WebSocket STOMP proxy for global chat (RabbitMQ web-stomp on 15674)
    # Traefik :80/:443 -> this vhost :8083 -> in-container RabbitMQ 15674
    # Same-origin /ws keeps wss://host/ws valid (no separate mq host / TLS cert).
    ProxyPass /ws ws://127.0.0.1:15674/ws
    ProxyPassReverse /ws ws://127.0.0.1:15674/ws

    # Overview stats WebSocket (stats-daemon node on 8085, same container)
    ProxyPass /stats-ws ws://127.0.0.1:8085/
    ProxyPassReverse /stats-ws ws://127.0.0.1:8085/

    # Traefik terminates TLS (or forces XFP); Apache tells PHP the original
    # scheme so Secure cookies / HSTS / wss:// connect-src are correct.
    # (Conditional — see FORCE_XFP_HTTPS above.)
${XFP_HTTPS_HEADER}

    # OAuth protected-resource metadata — still served by Python MCP server
    ProxyPass /.well-known/oauth-protected-resource http://127.0.0.1:8099/.well-known/oauth-protected-resource
    ProxyPassReverse /.well-known/oauth-protected-resource http://127.0.0.1:8099/.well-known/oauth-protected-resource

    <Directory "/var/www/labs">
            Options -Indexes +FollowSymLinks -ExecCGI +Includes
            AllowOverride All
            Require all granted
    </Directory>
</VirtualHost>
EOF

cat <<EOF > /etc/apache2/sites-available/mqs.conf
<VirtualHost *:8083>
    ServerName $MQS_DOMAIN

    ProxyRequests Off
    ProxyPreserveHost On

    # 1. Handle the Native WebSocket for Overview Stats
    ProxyPass /stats-ws ws://127.0.0.1:8085/
    ProxyPassReverse /stats-ws ws://127.0.0.1:8085/

    # 1.5 Handle the STOMP WebSocket for Deployment Logs
    ProxyPass /ws ws://127.0.0.1:15674/ws
    ProxyPassReverse /ws ws://127.0.0.1:15674/ws

    # 2. Handle standard RabbitMQ Management traffic
    ProxyPass / http://127.0.0.1:15672/
    ProxyPassReverse / http://127.0.0.1:15672/

    Header set Sec-WebSocket-Protocol "v10.stomp, v11.stomp, v12.stomp"
</VirtualHost>
EOF

cat <<EOF > /etc/apache2/sites-available/wg-api.conf
<VirtualHost *:8082>
    ServerAdmin $SSL_EMAIL
    DocumentRoot "/var/www/vpn-api"
    ServerName $VPN_DOMAIN

    ErrorLog \${APACHE_LOG_DIR}/vpn_error.log
    CustomLog \${APACHE_LOG_DIR}/vpn_access.log combined

    <Directory "/var/www/vpn-api">
            Options Indexes FollowSymLinks ExecCGI Includes
            AllowOverride All
            Require all granted
    </Directory>
</VirtualHost>
EOF

cat <<EOF > /etc/apache2/sites-available/code.conf
RewriteMap code_map "txt:/etc/apache2/code_server_map.txt"
ProxyTimeout 600
ProxyBadHeader Ignore

<VirtualHost *:8083>
    ServerName $CODE_DOMAIN
    ServerAlias *.$CODE_DOMAIN
    
    RewriteEngine On

    RewriteCond %{HTTP_HOST} ^([a-z0-9]+)\.$CODE_DOMAIN$ [NC]
    RewriteRule ^ - [E=HASH:%1]
    RewriteCond \${code_map:%{ENV:HASH}} ^(.+)$
    RewriteRule ^ - [E=TARGET_IP:%1]

    RewriteCond %{ENV:TARGET_IP} .
    RewriteCond %{HTTP:Upgrade} websocket [NC]
    RewriteCond %{HTTP:Connection} upgrade [NC]
    RewriteRule ^/(.*)$ ws://%{ENV:TARGET_IP}:8080/\$1 [P,L]

    RewriteCond %{ENV:TARGET_IP} .
    RewriteRule ^/(.*)$ http://%{ENV:TARGET_IP}:8080/\$1 [P,L]

    ProxyPreserveHost On
    ProxyRequests Off
${XFP_HTTPS_HEADER}

    RewriteCond %{ENV:TARGET_IP} ^$
    RewriteRule ^ - [L,R=404]
</VirtualHost>
EOF

# 3. Generate Traefik Dynamic config
echo "[INFO] Generating Traefik Configuration..."

# Generate static Traefik config with certResolver
cat <<EOF > /etc/traefik/traefik.yml
entryPoints:
  web:
    address: ":80"
  websecure:
    address: ":443"

certificatesResolvers:
  myresolver:
    acme:
      email: $SSL_EMAIL
      storage: /etc/traefik/acme.json
      httpChallenge:
        entryPoint: web

providers:
  file:
    directory: "/etc/traefik/dynamic"
    watch: true
EOF

mkdir -p /etc/traefik/dynamic

# When acting as HTTPS, redirect plain-HTTP entry → HTTPS (Secure cookies need it).
if [ "$FORCE_XFP_HTTPS" = "true" ]; then
    XFP_REDIRECT_MIDDLEWARE='
    redirect-https:
      redirectScheme:
        scheme: https
        permanent: false'
    LABS_HTTP_MIDDLEWARES='
      middlewares:
        - redirect-https'
else
    XFP_REDIRECT_MIDDLEWARE=""
    LABS_HTTP_MIDDLEWARES=""
fi

cat <<EOF > /etc/traefik/dynamic/dynamic_conf.yml
http:
  middlewares:
    code-headers:
      headers:
        customRequestHeaders:
          X-Forwarded-Proto: "https"
    compress-responses:
      compress: {}
    vpn-headers:
      headers:
        customRequestHeaders:
          X-Forwarded-Proto: "https"
        accessControlAllowMethods: ["GET", "POST", "OPTIONS"]
        accessControlAllowOriginList: ["*"]
    custom-errors:
      errors:
        status: ["502", "503", "504"]
        query: "/{status}.html"
        service: error-service
    lab-errors:
      errors:
        status: ["404", "500", "502", "503", "504"]
        service: error-service
        query: "/{status}.html"${XFP_REDIRECT_MIDDLEWARE}

  services:
    error-service:
      loadBalancer:
        servers:
          - url: "http://127.0.0.1:8086"
    null-service:
      loadBalancer:
        servers:
          - url: "http://127.0.0.1:65535"
    apache-service:
      loadBalancer:
        servers:
          - url: "http://127.0.0.1:8083"
    mqs-service:
      loadBalancer:
        servers:
          - url: "http://127.0.0.1:8083"
    vpn-api-service:
      loadBalancer:
        servers:
          - url: "http://127.0.0.1:8082"
    code-server-service:
      loadBalancer:
        servers:
          - url: "http://127.0.0.1:8083"

  routers:
    labs-router:
      rule: "Host(\`$MAIN_DOMAIN\`)"
      service: apache-service
      entryPoints:
        - websecure
      tls:
        certResolver: myresolver

    labs-http-router:
      rule: "Host(\`$MAIN_DOMAIN\`)"
      service: apache-service
      entryPoints:
        - web${LABS_HTTP_MIDDLEWARES}

    lab-catchall:
      rule: "HostRegexp(\`{any:.+}\`)"
      priority: 1
      service: apache-service
      entryPoints:
        - web
      middlewares:
        - lab-errors

    lab-catchall-tls:
      rule: "HostRegexp(\`{any:.+}\`)"
      priority: 1
      service: apache-service
      entryPoints:
        - websecure
      tls: {}
      middlewares:
        - lab-errors

    vpns-router:
      rule: "Host(\`$VPN_DOMAIN\`)"
      service: vpn-api-service
      middlewares:
        - vpn-headers
      entryPoints:
        - websecure
      tls:
        certResolver: myresolver

    mqs-router:
      rule: "Host(\`$MQS_DOMAIN\`)"
      service: mqs-service
      entryPoints:
        - websecure
      tls:
        certResolver: myresolver

    mqs-ws-router:
      rule: "Host(\`$MQS_DOMAIN\`) && (PathPrefix(\`/ws\`) || PathPrefix(\`/stats-ws\`))"
      service: mqs-service
      entryPoints:
        - web

    code-server-router:
      rule: "HostRegexp(\`{subdomain:.+}.$CODE_DOMAIN\`)"
      service: code-server-service
      middlewares:
        - code-headers
      entryPoints:
        - websecure
      tls:
        certResolver: myresolver

EOF

# Optional Traefik routers for work/news — written as separate provider files
# (and removed when the domains are unset).
# 3b. Mail transport (msmtp) — CONTACT_ADMIN_EMAIL is the one required env;
# SMTP_HOST/SMTP_PORT/SMTP_USER/SMTP_PASS/SMTP_FROM optional (all safe with
# set -u thanks to the ${VAR:-} forms).
if [ -n "${SMTP_HOST:-}" ]; then
    mkdir -p /var/log/labs
    cat <<EOF > /etc/msmtprc
defaults
auth           \${SMTP_AUTH:-on}
tls            \${SMTP_TLS:-on}
tls_trust_file /etc/ssl/certs/ca-certificates.crt
logfile        /var/log/labs/msmtp.log
account        default
host           ${SMTP_HOST:-}
port           \${SMTP_PORT:-587}
from           \${SMTP_FROM:-${CONTACT_ADMIN_EMAIL:-contact@tomweb.in}}
user           ${SMTP_USER:-}
password       \${SMTP_PASS:-}
EOF
    chmod 600 /etc/msmtprc
    echo "[INFO] msmtp transport configured for ${SMTP_HOST:-no host configured}"
fi

# 4. Configure env.json
echo "[INFO] Configuring env.json..."
if [ ! -f "/var/www/env.json" ]; then
    echo "[INFO] /var/www/env.json not found! Generating default configuration..."
    cat <<EOF > /var/www/env.json
{
    "database": {
        "host": "127.0.0.1",
        "user": "root",
        "password": "",
        "dbname": "labs"
    },
    "app_cache": "/var/cache/labs",
    "domains": {
        "main": "labs.tomweb.fun",
        "vpns": "vpns.tomweb.fun",
        "mqs": "mqs.tomweb.fun"
    },
    "rabbitmq": {
        "host": "127.0.0.1",
        "port": 5672,
        "user": "${RABBITMQ_USER:-admin}",
        "password": "${RABBITMQ_PASS}"
    },
    "amqp_host": "127.0.0.1",
    "amqp_port": 5672,
    "amqp_user": "${RABBITMQ_USER:-admin}",
    "amqp_pass": "${RABBITMQ_PASS}",
    "amqp_web_user": "${MQ_WEB_USER:-labs_web}",
    "amqp_web_pass": "${MQ_WEB_PASS:-}"
}
EOF
    chown www-data:www-data /var/www/env.json
fi

if [ -f "/var/www/env.json" ]; then
    sed -i "s/labs.tomweb.fun/$MAIN_DOMAIN/g" /var/www/env.json
    sed -i "s/vpns.tomweb.fun/$VPN_DOMAIN/g" /var/www/env.json
    sed -i "s/mqs.tomweb.fun/$MQS_DOMAIN/g" /var/www/env.json

    # Browser-facing web-stomp credentials (B1): subscribe-only user, kept
    # separate from the server-side admin creds in amqp_user/amqp_pass.
    if [ -n "${MQ_WEB_USER:-}" ] && [ -n "${MQ_WEB_PASS:-}" ]; then
        jq --arg u "$MQ_WEB_USER" --arg p "$MQ_WEB_PASS" \
           '.amqp_web_user = $u | .amqp_web_pass = $p' /var/www/env.json > /var/www/env.json.tmp && \
        mv /var/www/env.json.tmp /var/www/env.json
        chown www-data:www-data /var/www/env.json
    fi

    # Dynamically inject WireGuard Public Key if it exists
    if [ -f /etc/wireguard/publickey ]; then
        WG_PUBKEY=$(cat /etc/wireguard/publickey)
        echo "[INFO] Injecting WireGuard Public Key into env.json..."
        # Use jq to update/add the key
        jq --arg key "$WG_PUBKEY" '.wireguard_public_key = $key' /var/www/env.json > /var/www/env.json.tmp && \
        mv /var/www/env.json.tmp /var/www/env.json
        chown www-data:www-data /var/www/env.json
    fi

    # Dynamically inject WireGuard Endpoint & Mode into env.json
    if [ -n "$WG_ENDPOINT" ]; then
        echo "[INFO] Injecting WireGuard Endpoint ($WG_ENDPOINT) into env.json..."
        jq --arg ep "$WG_ENDPOINT" --arg mode "$WG_MODE" --arg port "$WG_PORT" \
           '.wireguard_endpoint = $ep | .wireguard_mode = $mode | .wireguard_endpoint_port = ($port | tonumber)' \
           /var/www/env.json > /var/www/env.json.tmp && \
        mv /var/www/env.json.tmp /var/www/env.json
        chown www-data:www-data /var/www/env.json
    fi

    # Inject WireGuard tunnel prefix into env.json
    if [ -n "$TUNNEL_PREFIX" ]; then
        echo "[INFO] Injecting tunnel_ip ($TUNNEL_PREFIX) into env.json..."
        jq --arg tp "$TUNNEL_PREFIX" '.tunnel_ip = $tp' /var/www/env.json > /var/www/env.json.tmp && \
        mv /var/www/env.json.tmp /var/www/env.json
        chown www-data:www-data /var/www/env.json
    fi

    # Inject Docker IP prefix into env.json
    if [ -n "${DOCKER_IP_PREFIX:-}" ]; then
        echo "[INFO] Injecting docker_ip ($DOCKER_IP_PREFIX) into env.json..."
        jq --arg dip "$DOCKER_IP_PREFIX" '.docker_ip = $dip' /var/www/env.json > /var/www/env.json.tmp && \
        mv /var/www/env.json.tmp /var/www/env.json
        chown www-data:www-data /var/www/env.json
    fi

    # Inject Docker network name into env.json
    if [ -n "$DOCKER_NETWORK" ]; then
        echo "[INFO] Injecting docker_network_name ($DOCKER_NETWORK) into env.json..."
        jq --arg dn "$DOCKER_NETWORK" '.docker_network_name = $dn' /var/www/env.json > /var/www/env.json.tmp && \
        mv /var/www/env.json.tmp /var/www/env.json
        chown www-data:www-data /var/www/env.json
    fi

    # Inject Redis internal password into env.json (redis_admin_pass + redis_pass)
    if [ -n "${REDIS_INTERNAL_PASS:-}" ]; then
        echo "[INFO] Injecting Redis internal password into env.json..."
        jq --arg rp "$REDIS_INTERNAL_PASS" '.redis_admin_pass = $rp | .redis_pass = $rp' /var/www/env.json > /var/www/env.json.tmp && \
        mv /var/www/env.json.tmp /var/www/env.json
        chown www-data:www-data /var/www/env.json
    fi
fi

# Same per-env keys into config.json (labsctl/config.py reads config.json)
if [ -f "/opt/labs-control-panel/config.json" ]; then
    echo "[INFO] Injecting per-env keys into config.json..."
    TMP_CFG=$(mktemp)
    jq --arg dip "${DOCKER_IP_PREFIX:?Set DOCKER_IP_PREFIX in .env}" \
       --arg tp "${TUNNEL_PREFIX:?Set WG_TUNNEL_PREFIX in .env}" \
       --arg dn "$DOCKER_NETWORK" \
       '.docker_ip = $dip | .tunnel_ip = $tp | .docker_network_name = $dn' \
       /opt/labs-control-panel/config.json > "$TMP_CFG" && \
    mv "$TMP_CFG" /opt/labs-control-panel/config.json
fi

# Inject DATABASE_FILE into env.json database_file (only if set)
if [ -n "${DATABASE_FILE:-}" ]; then
    echo "[INFO] Injecting DATABASE_FILE into env.json..."
    jq --arg uri "$DATABASE_FILE" '.database_file = $uri' /var/www/env.json > /var/www/env.json.tmp && \
    mv /var/www/env.json.tmp /var/www/env.json && \
    chown www-data:www-data /var/www/env.json
fi

# Inject database name keys into env.json (only if the env var is set;
# never overwrite an existing value with an empty one).
inject_db_key() {
    local env_var="$1"
    local json_key="$2"
    local val="${!env_var}"
    if [ -n "$val" ]; then
        echo "[INFO] Injecting $env_var into env.json $json_key..."
        jq --arg v "$val" ".$json_key = \$v" /var/www/env.json > /var/www/env.json.tmp && \
        mv /var/www/env.json.tmp /var/www/env.json && \
        chown www-data:www-data /var/www/env.json
    elif [ -f /var/www/env.json ] && ! jq -e ".$json_key" /var/www/env.json >/dev/null 2>&1; then
        echo "[WARN] $env_var is not set and $json_key is missing from env.json."
    fi
}

inject_db_key MAIN_DB main_db
inject_db_key INSTANCES_DB instances_db
inject_db_key VPN_DB vpn_db
inject_db_key STATS_DB stats_db
inject_db_key PASSIVE_DB passive_db

# Inject Redis config into env.json (only if set)
if [ -n "${REDIS_PASS:-}" ]; then
    echo "[INFO] Injecting Redis config into env.json..."
    jq --arg host "${REDIS_HOST:-prodredis.tomweb.in}" \
       --arg port "${REDIS_PORT:-6379}" \
       --arg pass "${REDIS_PASS}" \
       '.redis_host = $host | .redis_port = ($port | tonumber) | .redis_pass = $pass' \
       /var/www/env.json > /var/www/env.json.tmp && \
    mv /var/www/env.json.tmp /var/www/env.json && \
    chown www-data:www-data /var/www/env.json
fi

# 5. Enable Apache Sites
echo "[INFO] Enabling Apache Sites..."
a2enmod rewrite proxy proxy_http proxy_wstunnel headers ssl
a2dissite 000-default.conf

SITES="labs.conf mqs.conf wg-api.conf code.conf error-service.conf"
a2ensite $SITES

# 6. Setup Directory Permissions & Log Rotation
echo "[INFO] Setting Directory Permissions..."
mkdir -p /var/log/labs && chown -R www-data:www-data /var/log/labs
mkdir -p /var/cache/labs && chown -R www-data:www-data /var/cache/labs
touch /var/log/labs_deploy.log && chown www-data:www-data /var/log/labs_deploy.log && chmod 664 /var/log/labs_deploy.log
# Fix ownership of the colocated MongoDB data dir when bind-mounted from the host
# (dumped/migrated WiredTiger files may carry a foreign uid; mongod runs as user 'mongodb')
mkdir -p /var/lib/mongodb && chown -R mongodb:mongodb /var/lib/mongodb 2>/dev/null || true

# 7. Setup Labs Control Panel Links & Workers
if [ -f "/opt/labs-control-panel/labsctl.py" ]; then
    echo "[INFO] Linking Labs Control Panel..."
    chmod +x /opt/labs-control-panel/labsctl.py
    rm -f /usr/local/bin/labsctl
    ln -s /opt/labs-control-panel/labsctl.py /usr/local/bin/labsctl
fi

if [ -d "/opt/labs-control-panel/systemd/" ]; then
    echo "[INFO] Loading systemd units from Control Panel..."
    for service_file in /opt/labs-control-panel/systemd/*.service; do
        service_name=$(basename "$service_file")
        ln -sf "$service_file" "/etc/systemd/system/$service_name"
    done
    
    if [ -f "/opt/labs-control-panel/systemd/labs-worker@.service" ]; then
        ln -sf "/opt/labs-control-panel/systemd/labs-worker@.service" "/etc/systemd/system/labs-worker@.service"
        systemctl enable labs-worker@1 || true
    fi

    for service_file in /opt/labs-control-panel/systemd/*.service; do
        service_name=$(basename "$service_file")
        if [[ "$service_name" != *"@.service" ]]; then
            unit_name=$(basename "$service_file" .service)
            systemctl enable "$unit_name" || true
        fi
    done

    # Enable MCP Server service specifically
    if [ -f "/opt/labs-control-panel/systemd/labs-mcp.service" ]; then
        echo "[INFO] Enabling MCP Server service..."
        systemctl enable labs-mcp.service || true
    fi
fi
# 8. Setup AI Worker Service
echo "[INFO] Setting up AI Worker systemd service..."
cat <<EOF > /etc/systemd/system/ai-worker.service
[Unit]
Description=LearnAI Worker - AI Chat Processing
After=rabbitmq-server.service network.target
Wants=rabbitmq-server.service

[Service]
Type=simple
WorkingDirectory=/var/www/labs/worker
ExecStart=/usr/bin/python3 -u /var/www/labs/worker/ai_worker.py
Restart=always
RestartSec=5
StandardOutput=append:/var/www/labs/worker/ai_worker.log
StandardError=append:/var/www/labs/worker/ai_worker.log

[Install]
WantedBy=multi-user.target
EOF
systemctl enable ai-worker.service || true

# 9. Setup Native Stats Worker Service
echo "[INFO] Setting up Native Stats Worker systemd service..."
cat <<EOF > /etc/systemd/system/stats-worker.service
[Unit]
Description=Tom Labs Native Stats WebSocket Worker
After=network.target

[Service]
Type=simple
WorkingDirectory=/var/www/labs/worker
ExecStartPre=/usr/bin/npm install
ExecStart=/usr/bin/node /var/www/labs/worker/stats-daemon.js
Restart=always
RestartSec=3
StandardOutput=append:/var/log/stats-worker.log
StandardError=append:/var/log/stats-worker.log

[Install]
WantedBy=multi-user.target
EOF
systemctl enable stats-worker.service || true

# 10. Ensure RabbitMQ admin user exists
echo "[INFO] Ensuring RabbitMQ admin user exists..."
# Idempotent: enable management + web-stomp plugins (offline = rabbit not running yet).
# Needed because /etc/rabbitmq is not a persistent volume.
rabbitmq-plugins enable --offline rabbitmq_management rabbitmq_web_stomp >/dev/null 2>&1 || true
cat <<'SCRIPT' > /usr/local/bin/rabbitmq-create-user.sh
#!/bin/bash
until rabbitmqctl await_online_nodes 1 2>/dev/null; do sleep 1; done
ENVJSON=/var/www/env.json
MQ_USER=$(python3 -c "import json; print(json.load(open('$ENVJSON'))['amqp_user'])" 2>/dev/null || echo 'admin')
MQ_PASS=$(python3 -c "import json; print(json.load(open('$ENVJSON'))['amqp_pass'])" 2>/dev/null || echo '')
# add_user creates if new; change_password rotates on every boot so a new
# .env value takes effect on restart with nothing else to edit. Both are
# safe to re-run (add_user is a no-op for an existing user, change_password
# updates it).
rabbitmqctl add_user "$MQ_USER" "$MQ_PASS" 2>/dev/null || true
rabbitmqctl change_password "$MQ_USER" "$MQ_PASS" 2>/dev/null || true
rabbitmqctl set_user_tags "$MQ_USER" administrator 2>/dev/null
rabbitmqctl set_permissions -p / "$MQ_USER" ".*" ".*" ".*" 2>/dev/null || true

# Browser-facing web-stomp user: subscribe-only, NO administrator tag.
WEB_USER=$(python3 -c "import json; print(json.load(open('$ENVJSON')).get('amqp_web_user',''))" 2>/dev/null || echo '')
WEB_PASS=$(python3 -c "import json; print(json.load(open('$ENVJSON')).get('amqp_web_pass',''))" 2>/dev/null || echo '')
if [ -n "$WEB_USER" ] && [ -n "$WEB_PASS" ]; then
    rabbitmqctl add_user "$WEB_USER" "$WEB_PASS" 2>/dev/null || rabbitmqctl change_password "$WEB_USER" "$WEB_PASS" 2>/dev/null || true
    rabbitmqctl set_user_tags "$WEB_USER" 2>/dev/null || true
    # subscribe-only: no '#' or '*' in any read regex, so labs_web cannot bind
    # to wildcard routing keys and read another tenant's stream.
    rabbitmqctl set_permissions -p / "$WEB_USER" \
        '^stomp-subscription-[a-zA-Z0-9_-]+$' \
        '^stomp-subscription-[a-zA-Z0-9_-]+$' \
        '^(stomp-subscription-[a-zA-Z0-9_-]+|amq\.topic|node)$' 2>/dev/null || true
    rabbitmqctl set_topic_permissions -p / "$WEB_USER" amq.topic '^$' \
        '^(logs\.[a-f0-9]{32}|global-chat-messages|content_stream\.[^#*]+|ai_stream\.[^#*]+|roadmap_stream\.[^#*]+)$' 2>/dev/null || true
    rabbitmqctl set_topic_permissions -p / "$WEB_USER" node '^$' '^node\.[a-f0-9]{32}\.overview$' 2>/dev/null || true
fi

# guest can only connect from localhost; web-stomp is localhost, so it is a
# usable bypass. Remove it now that the browser has its own least-privilege user.
rabbitmqctl delete_user guest 2>/dev/null || true
SCRIPT
chmod +x /usr/local/bin/rabbitmq-create-user.sh

cat <<EOF > /etc/systemd/system/rabbitmq-init.service
[Unit]
Description=Create RabbitMQ admin user
After=rabbitmq-server.service
Requires=rabbitmq-server.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/rabbitmq-create-user.sh
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF
systemctl enable rabbitmq-init.service || true

# 11. Enable MySQL + ensure root@'%' admin exists for services drivers
# (Dockerfile intentionally disables mysql.service to save RAM; services
#  pages need a real mysqld, and drivers connect over TCP as root using
#  mysql_root_pass from env.json)
echo "[INFO] Enabling MySQL for services..."
systemctl enable mysql.service 2>/dev/null || true

cat <<'SCRIPT' > /usr/local/bin/mysql-bootstrap-admin.sh
#!/bin/bash
# Wait for mysqld, then ensure root@'%' matches mysql_root_pass in env.json
until mysqladmin ping --silent 2>/dev/null; do sleep 1; done
MYSQL_ROOT_PASS=$(python3 -c "import json; print(json.load(open('/var/www/env.json')).get('mysql_root_pass',''))" 2>/dev/null || echo '')
if [ -n "$MYSQL_ROOT_PASS" ]; then
  mysql -uroot <<SQL
CREATE USER IF NOT EXISTS 'root'@'%' IDENTIFIED BY '${MYSQL_ROOT_PASS}';
ALTER USER 'root'@'%' IDENTIFIED BY '${MYSQL_ROOT_PASS}';
GRANT ALL PRIVILEGES ON *.* TO 'root'@'%' WITH GRANT OPTION;
FLUSH PRIVILEGES;
SQL
fi
SCRIPT
chmod +x /usr/local/bin/mysql-bootstrap-admin.sh

cat <<EOF > /etc/systemd/system/mysql-bootstrap.service
[Unit]
Description=Ensure MySQL root@% admin for services drivers
After=mysql.service
Requires=mysql.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/mysql-bootstrap-admin.sh
TimeoutStartSec=infinity
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF
systemctl enable mysql-bootstrap.service || true

# Best-effort live reload when re-running this script on an already running
# system (boot: services are down, both no-ops).
systemctl is-active --quiet apache2 && systemctl reload apache2 || true
systemctl is-active --quiet traefik && systemctl restart traefik || true

echo "[INFO] Handing over control to systemd!"
# Ensure MCP_PUBLIC_URL is inherited by all systemd services (Apache, etc.)
export MCP_PUBLIC_URL
# Make MCP_PUBLIC_URL available to PHP under Apache (apachectl sources envvars)
echo "export MCP_PUBLIC_URL=${MCP_PUBLIC_URL}" >> /etc/apache2/envvars
exec /lib/systemd/systemd
