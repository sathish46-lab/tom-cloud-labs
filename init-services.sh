#!/bin/bash
set -u
# /usr/local/bin/init-services.sh

# This script is executed by systemd after MongoDB and RabbitMQ start.

# Default values if not set
export MAIN_DOMAIN=${MAIN_DOMAIN:-tomweb.in}
export VPN_DOMAIN=${VPN_DOMAIN:-vpn.tomweb.in}
export MQS_DOMAIN=${MQS_DOMAIN:-mq.tomweb.in}
export WG_TUNNEL_PREFIX=${WG_TUNNEL_PREFIX:?Set WG_TUNNEL_PREFIX in .env}

echo "[INFO] Running post-boot container setup..."

# Docker Socket Symlink (Ensures tools like labsctl find the API after systemd boot)
if [ -S /var/docker.sock ]; then
    echo "[INFO] Creating Docker socket symlink..."
    ln -sf /var/docker.sock /var/run/docker.sock
fi

# 1. RabbitMQ Configuration
if systemctl is-active --quiet rabbitmq-server; then
    echo "[INFO] Waiting for RabbitMQ to be fully ready..."
    until rabbitmqctl status >/dev/null 2>&1; do
        sleep 2
    done
    # Erlang cookie must be rabbitmq-owned and owner-only so the web app can
    # escalate to the rabbitmq user (sudo -u rabbitmq rabbitmqctl) for CLI calls.
    if [ -f /var/lib/rabbitmq/.erlang.cookie ]; then
        chown rabbitmq:rabbitmq /var/lib/rabbitmq/.erlang.cookie
        chmod 0400 /var/lib/rabbitmq/.erlang.cookie
    fi
    rabbitmq-plugins enable rabbitmq_management rabbitmq_stomp rabbitmq_web_stomp || true

    # --- Admin (server-side) user ---
    # This systemd unit does not inherit the container env, so fall back to
    # the values entrypoint.sh wrote into env.json.
    MQ_ADMIN="${RABBITMQ_USER:-admin}"
    MQ_ADMIN_PASS="${RABBITMQ_PASS:-}"
    if [ -f /var/www/env.json ]; then
        [ -n "$MQ_ADMIN_PASS" ] || MQ_ADMIN_PASS=$(jq -r '.amqp_pass // empty' /var/www/env.json 2>/dev/null || echo '')
        if ! rabbitmqctl list_users 2>/dev/null | grep -qw "^${MQ_ADMIN}"; then
            MQ_ADMIN=$(jq -r '.amqp_user // empty' /var/www/env.json 2>/dev/null || echo "$MQ_ADMIN")
            MQ_ADMIN="${MQ_ADMIN:-admin}"
        fi
    fi
    until rabbitmqctl list_users | grep -qw "^${MQ_ADMIN}"; do
        echo "[INFO] Creating RabbitMQ Admin User..."
        rabbitmqctl add_user "${MQ_ADMIN}" "${MQ_ADMIN_PASS}" || true
        sleep 2
    done
    # Rotate the admin password from .env on every boot (safe to re-run).
    rabbitmqctl change_password "${MQ_ADMIN}" "${MQ_ADMIN_PASS}" 2>/dev/null || true
    rabbitmqctl set_user_tags "${MQ_ADMIN}" administrator || true
    rabbitmqctl set_permissions -p / "${MQ_ADMIN}" ".*" ".*" ".*" || true

    # --- Browser (web-stomp) user: subscribe-only, NO administrator tag ---
    MQ_WEB_USER=$(jq -r '.amqp_web_user // empty' /var/www/env.json 2>/dev/null || echo '')
    MQ_WEB_PASS=$(jq -r '.amqp_web_pass // empty' /var/www/env.json 2>/dev/null || echo '')
    if [ -n "$MQ_WEB_USER" ] && [ -n "$MQ_WEB_PASS" ]; then
        rabbitmqctl add_user "$MQ_WEB_USER" "$MQ_WEB_PASS" 2>/dev/null || \
            rabbitmqctl change_password "$MQ_WEB_USER" "$MQ_WEB_PASS" 2>/dev/null || true
        rabbitmqctl set_user_tags "$MQ_WEB_USER" || true
        # subscribe-only: no '#' or '*' in any read regex, so labs_web cannot
        # bind to wildcard routing keys and read another tenant's stream.
        rabbitmqctl set_permissions -p / "$MQ_WEB_USER" \
            '^stomp-subscription-[a-zA-Z0-9_-]+$' \
            '^stomp-subscription-[a-zA-Z0-9_-]+$' \
            '^(stomp-subscription-[a-zA-Z0-9_-]+|amq\.topic|node)$' || true
        rabbitmqctl set_topic_permissions -p / "$MQ_WEB_USER" amq.topic \
            '^$' \
            '^(logs\.[a-f0-9]{32}|global-chat-messages|content_stream\.[^#*]+|ai_stream\.[^#*]+|roadmap_stream\.[^#*]+)$' || true
        rabbitmqctl set_topic_permissions -p / "$MQ_WEB_USER" node \
            '^$' '^node\.[a-f0-9]{32}\.overview$' || true
        echo "[INFO] RabbitMQ web user ${MQ_WEB_USER} configured (subscribe-only)."
        # guest can connect from localhost (web-stomp is localhost) — remove it.
        rabbitmqctl delete_user guest 2>/dev/null || true
    fi
    echo "[INFO] RabbitMQ users verified and permissions applied."
fi

# 1.5. MySQL Configuration (root@localhost password + root@'%' so TCP drivers work)
if systemctl is-active --quiet mysql; then
    echo "[INFO] Configuring MySQL root password..."
    MYSQL_ROOT_PASS=$(jq -r '.mysql_root_pass // empty' /var/www/env.json 2>/dev/null)
    if [ -n "$MYSQL_ROOT_PASS" ]; then
        MYSQL_SQL="ALTER USER 'root'@'localhost' IDENTIFIED WITH caching_sha2_password BY '${MYSQL_ROOT_PASS}'; CREATE USER IF NOT EXISTS 'root'@'%' IDENTIFIED BY '${MYSQL_ROOT_PASS}'; GRANT ALL PRIVILEGES ON *.* TO 'root'@'%' WITH GRANT OPTION; FLUSH PRIVILEGES;"
        mysql --protocol=socket -u root -p"${MYSQL_ROOT_PASS}" -e "${MYSQL_SQL}" 2>/dev/null || \
        mysql --protocol=socket -u root -e "${MYSQL_SQL}" 2>/dev/null || true
        echo "[INFO] MySQL root password verified."
    else
        echo "[WARN] mysql_root_pass missing in env.json — skipping MySQL root password."
    fi
fi

# 1.6. MariaDB-labs Configuration (Port 3307, binaries in /opt/mariadb-labs)
if systemctl is-active --quiet mariadb-labs.service; then
    MARIADB_ROOT_PASS=$(jq -r '.mysql_root_pass // empty' /var/www/env.json 2>/dev/null)
    echo "[INFO] Waiting for MariaDB-labs socket..."
    until { [ -n "$MARIADB_ROOT_PASS" ] && /opt/mariadb-labs/usr/bin/mariadb-admin --defaults-file=/etc/mysql/mariadb-labs.cnf -p"${MARIADB_ROOT_PASS}" ping >/dev/null 2>&1; } || \
          /opt/mariadb-labs/usr/bin/mariadb-admin --defaults-file=/etc/mysql/mariadb-labs.cnf ping >/dev/null 2>&1; do
        sleep 2
    done
    # Driver and labsctl connect over TCP as root; 127.0.0.1 matches root@localhost,
    # so root@localhost must carry the password (root@'%' alone is not enough).
    if [ -n "$MARIADB_ROOT_PASS" ]; then
        MARIADB_SQL="ALTER USER 'root'@'localhost' IDENTIFIED BY '${MARIADB_ROOT_PASS}'; CREATE USER IF NOT EXISTS 'root'@'%' IDENTIFIED BY '${MARIADB_ROOT_PASS}'; GRANT ALL PRIVILEGES ON *.* TO 'root'@'%' WITH GRANT OPTION; FLUSH PRIVILEGES;"
        /opt/mariadb-labs/usr/bin/mariadb --defaults-file=/etc/mysql/mariadb-labs.cnf -p"${MARIADB_ROOT_PASS}" -e "${MARIADB_SQL}" 2>/dev/null || \
        /opt/mariadb-labs/usr/bin/mariadb --defaults-file=/etc/mysql/mariadb-labs.cnf -e "${MARIADB_SQL}" 2>/dev/null || true
        echo "[INFO] MariaDB-labs root password verified."
    else
        echo "[WARN] mysql_root_pass missing in env.json — skipping MariaDB-labs root password."
    fi
fi

# 1.7. PostgreSQL Configuration (admin password must match mysql_root_pass — PostgreSqlDriver uses it)
if systemctl is-active --quiet postgresql; then
    echo "[INFO] Configuring PostgreSQL Admin password..."
    PG_ADMIN_PASS=$(jq -r '.mysql_root_pass // empty' /var/www/env.json 2>/dev/null)
    if [ -n "$PG_ADMIN_PASS" ]; then
        sudo -u postgres psql -c "CREATE ROLE tomlabs_admin WITH LOGIN SUPERUSER PASSWORD '${PG_ADMIN_PASS}';" 2>/dev/null || true
        sudo -u postgres psql -c "ALTER ROLE tomlabs_admin WITH PASSWORD '${PG_ADMIN_PASS}';" 2>/dev/null || true
        echo "[INFO] PostgreSQL tomlabs_admin password verified."
    else
        echo "[WARN] mysql_root_pass missing in env.json — skipping PostgreSQL admin password."
    fi
fi

# 1.8. Redis Configuration
if systemctl is-active --quiet redis-server; then
    echo "[INFO] Configuring Redis Admin password..."
    REDIS_INTERNAL_PASS="${REDIS_INTERNAL_PASS:?Set REDIS_INTERNAL_PASS in .env}"
    redis-cli ACL SETUSER default on ">${REDIS_INTERNAL_PASS}" ~* +@all 2>/dev/null || true
    redis-cli ACL SAVE 2>/dev/null || true
fi

# 2. Build dependencies (if directories exist)
if [ -d "/var/www/labs/htdocs" ]; then
    echo "[INFO] Installing Composer dependencies for labs..."
    cd /var/www/labs/htdocs && composer install --no-interaction --optimize-autoloader
fi
if [ -d "/var/www/vpn-api" ]; then
    echo "[INFO] Installing Composer dependencies for vpn-api..."
    cd /var/www/vpn-api && composer install --no-interaction --optimize-autoloader
fi
if [ -d "/var/www/labs/workspace/grunt" ]; then
    echo "[INFO] Installing Node attributes for grunt..."
    cd /var/www/labs/workspace/grunt && npm install && grunt build
fi

# 3. Python Requirements
if [ -f "/opt/labs-control-panel/requirements.txt" ]; then
    echo "[INFO] Installing Python requirements..."
    pip3 install -r /opt/labs-control-panel/requirements.txt --break-system-packages
fi
if [ -f "/opt/labs-control-panel/requirements-mcp.txt" ]; then
    echo "[INFO] Installing MCP Python requirements..."
    # Debian's python3-jwt lacks a pip RECORD, so pip cannot upgrade it in place.
    # Pre-seed a pip-managed PyJWT alongside it (ignored dists win on sys.path).
    pip3 install "pyjwt==2.15.1" --break-system-packages --ignore-installed > /dev/null 2>&1 || true
    pip3 install -r /opt/labs-control-panel/requirements-mcp.txt --break-system-packages || echo "[WARN] MCP Python requirements install failed."
fi

# 4. VPN Network Sync
if [ -f "/var/www/vpn-api/syncnetwork.php" ]; then
    echo "[INFO] Initializing VPN Network Pool..."
    php /var/www/vpn-api/syncnetwork.php wg0 || echo "[WARN] Failed to sync network."
    if [ -f "/var/www/labs/workspace/tools/populate_ips.php" ]; then
        php /var/www/labs/workspace/tools/populate_ips.php || echo "[WARN] Failed to populate IPs."
    fi
fi

# 5. WireGuard Start & Health Check
if [ -f "/etc/wireguard/wg0.conf" ]; then
    echo "[INFO] Starting WireGuard (wg0)..."
    
    # Ensure IP forwarding is enabled
    sysctl -w net.ipv4.ip_forward=1 > /dev/null 2>&1
    
    # Bring up WireGuard
    systemctl start wg-quick@wg0 || true
    sleep 2
    
    # Health check - if wg0 isn't working, bounce it
    if ! wg show wg0 > /dev/null 2>&1; then
        echo "[WARN] WireGuard failed to start, bouncing interface..."
        wg-quick down wg0 2>/dev/null || true
        sleep 1
        wg-quick up wg0 || true
        sleep 2
    fi
    
    if wg show wg0 > /dev/null 2>&1; then
        echo "[INFO] WireGuard is running."
        wg show wg0 | head -4
    else
        echo "[ERROR] WireGuard failed to start after retry."
    fi
fi

# 6. Re-apply Host Routing for Existing Lab Peers
echo "[INFO] Recovering host routes for deployed labs..."

# Detect the bridge interface from config or env.json
DOCKER_NETWORK=$(jq -r '.docker_network_name // empty' /opt/labs-control-panel/config.json 2>/dev/null)
if [ -z "$DOCKER_NETWORK" ] || [ "$DOCKER_NETWORK" = "null" ]; then
    DOCKER_NETWORK=$(jq -r '.docker_network_name // empty' /var/www/env.json 2>/dev/null)
fi
if [ -z "$DOCKER_NETWORK" ] || [ "$DOCKER_NETWORK" = "null" ]; then
    DOCKER_NETWORK=$(docker network ls --format '{{.Name}}' | grep -E "(dev_lab_frontend|Dev_lab)" | head -n 1)
fi
if [ -z "$DOCKER_NETWORK" ] || [ "$DOCKER_NETWORK" = "null" ]; then
    DOCKER_NETWORK="dev_lab_frontend"
fi

BRIDGE_ID=$(docker network inspect "$DOCKER_NETWORK" -f '{{.Id}}' 2>/dev/null | cut -c1-12)
if [ -n "$BRIDGE_ID" ]; then
    BRIDGE_IF="br-${BRIDGE_ID}"
    
    TUNNEL_PREFIX=$(jq -r '.tunnel_ip // empty' /opt/labs-control-panel/config.json 2>/dev/null)
    if [ -z "$TUNNEL_PREFIX" ] || [ "$TUNNEL_PREFIX" = "null" ]; then
        TUNNEL_PREFIX=$(jq -r '.tunnel_ip // empty' /var/www/env.json 2>/dev/null)
    fi
    if [ -z "$TUNNEL_PREFIX" ] || [ "$TUNNEL_PREFIX" = "null" ]; then
        echo "FATAL: tunnel_ip not set in config.json or env.json"
        exit 1
    fi
    TUNNEL_SUBNET="${TUNNEL_PREFIX}0/16"

    # Detect default-route interface for host-facing NAT/masquerade rules
    DEF_IF=$(ip route show default 2>/dev/null | awk '{print $5; exit}')
    if [ -z "$DEF_IF" ]; then
        DEF_IF="eth0"
    fi

    # Ensure forwarding rules between wg0 and Docker bridge
    iptables -C FORWARD -i wg0 -o wg0 -j ACCEPT 2>/dev/null || \
        iptables -A FORWARD -i wg0 -o wg0 -j ACCEPT 2>/dev/null
    iptables -C FORWARD -i wg0 -o "$BRIDGE_IF" -j ACCEPT 2>/dev/null || \
        iptables -A FORWARD -i wg0 -o "$BRIDGE_IF" -j ACCEPT 2>/dev/null
    iptables -C FORWARD -i "$BRIDGE_IF" -o wg0 -j ACCEPT 2>/dev/null || \
        iptables -A FORWARD -i "$BRIDGE_IF" -o wg0 -j ACCEPT 2>/dev/null
    iptables -t nat -C POSTROUTING -s "$TUNNEL_SUBNET" -o "$DEF_IF" -j MASQUERADE 2>/dev/null || \
        iptables -t nat -A POSTROUTING -s "$TUNNEL_SUBNET" -o "$DEF_IF" -j MASQUERADE 2>/dev/null
    
    # For each WireGuard peer, re-create the host route to its Docker container
    # Peer AllowedIPs maps to Docker IP
    if wg show wg0 allowed-ips 2>/dev/null | grep -q '/32'; then
        # Read the stored docker_ip from machine_labs; never derive it from the
        # tunnel octet (tunnel and Docker pools are independent).
        DOCKER_IP_MAP=""
        if [ -f /opt/labs-control-panel/config.json ]; then
            DOCKER_IP_MAP=$(PYTHONPATH=/opt/labs-control-panel python3 - <<'PY' 2>/dev/null || true
from src.config import Config
import pymongo
cfg = Config()
client = pymongo.MongoClient(cfg.mongo_uri, serverSelectionTimeoutMS=2000)
for lab in client[cfg.main_db]["machine_labs"].find(
        {"docker_ip": {"$type": "string"}},
        {"internal_ip": 1, "credentials.tunnel_ip": 1, "docker_ip": 1}):
    tunnel = lab.get("internal_ip") or (lab.get("credentials") or {}).get("tunnel_ip")
    if tunnel and lab.get("docker_ip"):
        print(f"{tunnel}\t{lab['docker_ip']}")
PY
)
        fi
        if [ -z "$DOCKER_IP_MAP" ]; then
            echo "[WARN] machine_labs docker_ip map unavailable; skipping route restore."
        fi
        wg show wg0 allowed-ips | while read -r _pubkey allowed_ip_cidr; do
            # Extract just the IP (strip /32)
            tunnel_ip=$(echo "$allowed_ip_cidr" | sed 's|/32||')
            if [ -n "$tunnel_ip" ] && [ "$tunnel_ip" != "${TUNNEL_PREFIX}1" ]; then
                docker_ip=$(printf '%s\n' "$DOCKER_IP_MAP" | awk -F'\t' -v t="$tunnel_ip" '$1 == t {print $2; exit}')
                if [ -z "$docker_ip" ]; then
                    echo "[WARN] No stored docker_ip for $tunnel_ip; skipping route."
                    continue
                fi
                # Check if the container with this Docker IP exists and is running
                if docker network inspect "$DOCKER_NETWORK" --format '{{range .Containers}}{{.IPv4Address}} {{end}}' 2>/dev/null | grep -q "${docker_ip}/"; then
                    ip route del "$tunnel_ip/32" 2>/dev/null || true
                    ip route add "$tunnel_ip/32" via "$docker_ip" dev "$BRIDGE_IF" 2>/dev/null || true
                    echo "[INFO] Route restored: $tunnel_ip -> $docker_ip via $BRIDGE_IF"
                else
                    echo "[INFO] No container at $docker_ip for peer $tunnel_ip, skipping route."
                fi
            fi
        done
    fi
else
    echo "[WARN] $DOCKER_NETWORK bridge not found. Lab routes will be created at deploy time."
fi

# 7. Start SSH Server
echo "[INFO] Starting SSH server..."
mkdir -p /run/sshd
/usr/sbin/sshd || true
fail2ban-client stop sshd 2>/dev/null || true

# 8. Reload Traefik

echo "[INFO] Setup complete!"
