import os
import re
import subprocess
import pymongo
from src.config import Config
from src.ip_allocator import parse_network_containers

SAFE_NAME_RE = re.compile(r'^[a-zA-Z0-9._-]+$')
SAFE_IP_RE = re.compile(r'^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$')

# Redaction shared by command logging and failure messages. The last pattern
# catches any bare 44-char base64 WireGuard key (public or private) and any
# value following a LAB_PRIV_KEY=/private_key= style assignment.
_SECRET_RE = re.compile(
    r'(?i)(password|passwd|pass\b|secret|token|priv_key|private_key|secret_key|access_key|vnc_pass|su_pass|code_pass)\s*[:=]\s*\S+'
)
_WG_KEY_RE = re.compile(r'(?<![A-Za-z0-9+/=])[A-Za-z0-9+/]{43}=(?![A-Za-z0-9+/=])')


def redact_secrets(text):
    """Strip credentials and WireGuard keys from text before it is logged."""
    redacted = _SECRET_RE.sub(lambda m: m.group(1) + '=<redacted>', str(text))
    return _WG_KEY_RE.sub('<redacted-wg-key>', redacted)


def build_down_traefik_config(instance_id, lab_data, tls_enabled=True):
    """Down-state Traefik config: route every lab hostname to the branded
    error page instead of dropping the route, so stopped labs still answer
    with their custom_error_page (or the platform default) instead of a
    plain Traefik 404. The shared `lab-errors` middleware lives in the main
    dynamic config file; backing onto null-service guarantees a 502, which
    lab-errors rewrites into the "lab is starting or offline" page."""
    lab_data = lab_data or {}
    if isinstance(lab_data, dict) and isinstance(lab_data.get('deploy'), dict):
        lab_data = {**lab_data['deploy'], **lab_data}
    domains = []
    if lab_data.get('code_domain'):
        domains.append(lab_data['code_domain'])
    if lab_data.get('gui_domain'):
        domains.append(lab_data['gui_domain'])
    domains.extend([d for d in lab_data.get('domains', []) if d])
    for proxy in lab_data.get('http_proxies', []):
        if proxy.get('domain'):
            domains.append(proxy['domain'])
    domains = list(dict.fromkeys(domains))
    if not domains:
        return None

    rules = " || ".join(f"Host(`{d}`)" for d in domains)
    mw = "lab-errors@file, lab-domain-%s@file" % instance_id
    out = "http:\n  middlewares:\n"
    out += "    lab-domain-%s:\n      headers:\n        customRequestHeaders:\n          X-Lab-Domain: \"%s\"\n" % (
        instance_id, domains[0])
    out += "  routers:\n"
    out += "    router-%s-down:\n      rule: \"%s\"\n      entryPoints: [web]\n      service: null-service\n      priority: 100\n      middlewares: [%s]\n" % (
        instance_id, rules, mw)
    if tls_enabled:
        out += "    router-%s-down-tls:\n      rule: \"%s\"\n      entryPoints: [websecure]\n      tls: {}\n      service: null-service\n      priority: 100\n      middlewares: [%s]\n" % (
            instance_id, rules, mw)
    return out


class Base:
    """Shared foundation: DB, Docker, logging, shell execution."""

    def __init__(self):
        self.cfg = Config()
        self.db = None
        self.mongo_client = None
        self._connect_db()

    # ── Database ────────────────────────────────────────────────

    def _connect_db(self):
        uri = self.cfg.mongo_uri
        if uri:
            try:
                self.mongo_client = pymongo.MongoClient(uri, serverSelectionTimeoutMS=2000)
                self.mongo_client.admin.command('ping')
                self.db = self.mongo_client[self.cfg.main_db]
                return
            except Exception as e:
                self.log(f"Env connection failed: {e}", "warn")

        mongo_user = os.environ.get('MONGO_USER', '')
        mongo_pass = os.environ.get('MONGO_PASS', '')
        mongo_host = os.environ.get('MONGO_HOST', 'localhost')
        mongo_port = os.environ.get('MONGO_PORT', '27018')

        if mongo_user and mongo_pass:
            fallback_uri = f"mongodb://{mongo_user}:{mongo_pass}@{mongo_host}:{mongo_port}/?authSource=admin"
            try:
                self.mongo_client = pymongo.MongoClient(fallback_uri, serverSelectionTimeoutMS=2000)
                self.mongo_client.admin.command('ping')
                self.db = self.mongo_client[self.cfg.main_db]
                return
            except Exception:
                pass
        self.log("Database connection failed — set MONGO_USER/MONGO_PASS env vars", "error")

    def col(self, name):
        """Get a collection from the main DB."""
        return self.db[name] if self.db is not None else None

    def instances_db(self):
        """Get the instances database."""
        if self.mongo_client:
            return self.mongo_client['tom_labs_instances_db']
        return None

    # ── Logging ─────────────────────────────────────────────────

    def log(self, msg, level="info"):
        msg = redact_secrets(msg)
        prefixes = {"info": "[*]", "success": "[✓]", "error": "[!]", "warn": "[!]"}
        prefix = prefixes.get(level, "[*]")
        if msg.startswith("[") and msg[1:2] in "*✓!":
            full = msg
        else:
            full = f"{prefix} {msg}"
        print(full, flush=True)

    # ── Shell ───────────────────────────────────────────────────

    def run(self, cmd, capture=False):
        try:
            if capture:
                r = subprocess.run(cmd, shell=True, capture_output=True, text=True)
                return r.returncode, r.stdout.strip()
            else:
                p = subprocess.Popen(cmd, shell=True, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True)
                for line in p.stdout:
                    print(line, end="", flush=True)
                p.wait()
                return p.returncode, ""
        except Exception as e:
            self.log(f"Command error: {e}", "error")
            return -1, ""

    # ── Docker helpers ──────────────────────────────────────────

    def docker_exists(self, name):
        if not name or not SAFE_NAME_RE.match(str(name)):
            return False
        code, out = self.run(f"docker ps -a --format '{{{{.Names}}}}' -f name=^{name}$", capture=True)
        return out == name

    def docker_running(self, name):
        if not name or not SAFE_NAME_RE.match(str(name)):
            return False
        code, out = self.run(f"docker ps --format '{{{{.Names}}}}' -f name=^{name}$", capture=True)
        return out == name

    def docker_image_exists(self, tag):
        if not tag or not SAFE_NAME_RE.match(str(tag).split(':')[0]):
            return False
        code, _ = self.run(f"docker image inspect {tag} >/dev/null 2>&1", capture=True)
        return code == 0

    def docker_stop(self, name):
        if not name or not SAFE_NAME_RE.match(str(name)):
            return
        self.run(f"docker stop {name} 2>/dev/null || true")
        self.run(f"docker rm -f {name} 2>/dev/null || true")

    def docker_inspect_ip(self, container, network=None):
        if not container or not SAFE_NAME_RE.match(str(container)):
            return None
        fmt = "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}"
        if network:
            fmt = f"{{{{.NetworkSettings.Networks.{network}.IPAddress}}}}"
        code, out = self.run(f"docker inspect {container} --format '{fmt}' 2>/dev/null", capture=True)
        return out if out and out != "<no value>" else None

    def docker_network_containers(self, network=None):
        """Return [(name, last_octet)] for live endpoints on ``network``."""
        network = network or self.cfg.docker_network
        if not network or not SAFE_NAME_RE.match(str(network)):
            return []
        code, out = self.run(
            f"docker network inspect {network} "
            f"-f '{{{{range .Containers}}}}{{{{.Name}}}} {{{{.IPv4Address}}}} {{{{end}}}}' 2>/dev/null",
            capture=True,
        )
        return parse_network_containers(out)

    def docker_ip_in_use(self, ip, network=None, exclude=None):
        """True if a different live container already holds ``ip``.

        ``exclude`` is the container that is allowed to own the address (the
        instance being redeployed). This is the authoritative collision check:
        it reflects Docker's real state, not the registry DB.
        """
        if not ip or not SAFE_IP_RE.match(str(ip)):
            return False
        try:
            octet = int(str(ip).rsplit(".", 1)[1])
        except (ValueError, IndexError):
            return False
        for name, live_octet in self.docker_network_containers(network):
            if live_octet == octet and name != (exclude or ""):
                return True
        return False

    # ── Network helpers ─────────────────────────────────────────

    def detect_bridge(self, network=None):
        network = network or self.cfg.docker_network
        if not network or not SAFE_NAME_RE.match(str(network)):
            return "eth0"
        code, bridge = self.run(
            f"docker network inspect {network} "
            f"-f '{{{{index .Options \"com.docker.network.bridge.name\"}}}}' 2>/dev/null",
            capture=True
        )
        if not bridge or bridge == "<no value>":
            code, br_id = self.run(
                f"docker network inspect {network} -f '{{{{.Id}}}}' 2>/dev/null | cut -c1-12",
                capture=True
            )
            bridge = f"br-{br_id}" if br_id else None

        if not bridge or bridge == "br-":
            bridge = "eth0"
        else:
            code, _ = self.run(f"ip link show {bridge} > /dev/null 2>&1", capture=True)
            if code != 0:
                # Bridge name doesn't exist inside this container (e.g. Docker Desktop)
                # Find the interface by matching the network's subnet
                fmt_cmd = "docker network inspect " + network + ' -f "'
                fmt_cmd += "{{range .IPAM.Config}}{{.Subnet}}{{end}}"
                fmt_cmd += '" 2>/dev/null'
                code, gw = self.run(fmt_cmd, capture=True)
                if gw:
                    subnet = gw.split('/')[0]
                    subnet_prefix = '.'.join(subnet.split('.')[:3])
                    code2, ifname = self.run(
                        f"ip -4 addr show | grep -B1 '{subnet_prefix}' | grep -oE 'eth[0-9]+' | head -1",
                        capture=True
                    )
                    if code2 == 0 and ifname:
                        bridge = ifname
                    else:
                        bridge = "eth0"
                else:
                    bridge = "eth0"
        return bridge

    def configure_routing(self, tunnel_ip, docker_ip, bridge=None):
        bridge = bridge or self.detect_bridge()
        if not tunnel_ip or not SAFE_IP_RE.match(str(tunnel_ip)):
            return
        if not docker_ip or not SAFE_IP_RE.match(str(docker_ip)):
            return
        self.run("sysctl -w net.ipv4.ip_forward=1")
        # IP route: forward tunnel traffic to container's Docker IP
        self.run(f"ip route del {tunnel_ip}/32 2>/dev/null || true")
        self.run(f"ip route add {tunnel_ip}/32 via {docker_ip} dev {bridge} 2>/dev/null || true")
        # iptables: allow forwarding between WireGuard and Docker bridge
        self.run("iptables -A FORWARD -i wg0 -o wg0 -j ACCEPT 2>/dev/null || true")
        self.run(f"iptables -A FORWARD -i wg0 -o {bridge} -j ACCEPT 2>/dev/null || true")
        self.run(f"iptables -A FORWARD -i {bridge} -o wg0 -j ACCEPT 2>/dev/null || true")
        # NAT: masquerade tunnel traffic going to internet (not to containers)
        tunnel_prefix = self.cfg.tunnel_ip
        self.run(
            f"iptables -t nat -C POSTROUTING -s {tunnel_prefix}0/16 -o eth0 -j MASQUERADE 2>/dev/null || "
            f"iptables -t nat -A POSTROUTING -s {tunnel_prefix}0/16 -o eth0 -j MASQUERADE 2>/dev/null || true"
        )

    def remove_route(self, tunnel_ip):
        if not tunnel_ip or not SAFE_IP_RE.match(str(tunnel_ip)):
            return
        self.run(f"ip route del {tunnel_ip}/32 2>/dev/null || true")

    def wg_add_peer(self, pubkey, tunnel_ip):
        if not pubkey or not SAFE_NAME_RE.match(str(pubkey)):
            return
        if not tunnel_ip or not SAFE_IP_RE.match(str(tunnel_ip)):
            return
        self.run(f"wg set wg0 peer {pubkey} allowed-ips {tunnel_ip}/32")

    def wg_remove_peer(self, pubkey):
        if not pubkey or not SAFE_NAME_RE.match(str(pubkey)):
            return
        self.run(f"wg set wg0 peer {pubkey} remove 2>/dev/null || true")

    def wg_list_peers(self):
        code, out = self.run("wg show wg0 allowed-ips", capture=True)
        return out

    # ── Traefik helpers ─────────────────────────────────────────

    def _reload_traefik(self):
        """Pick up new/changed router files.

        /etc/traefik (including dynamic) is a host bind-mount, so
        Traefik's file-provider inotify watch never fires for files written
        from inside this container — a restart is the only reliable way to
        load changes. Best-effort: on failure routing keeps whatever set was
        loaded before, so never fail the caller.
        """
        code, out = self.run("systemctl restart traefik 2>/dev/null", capture=True)
        if code != 0:
            self.log(f"Traefik reload failed (routing may be stale): {out or 'systemctl unavailable'}", "warn")

    def write_traefik(self, instance_id, yaml_content):
        path = os.path.join(self.cfg.traefik_conf_dir, f"{instance_id}.yml")
        try:
            previous = None
            if os.path.exists(path):
                try:
                    with open(path, "r") as f:
                        previous = f.read()
                except Exception:
                    previous = None
            if previous == yaml_content:
                self.log(f"Traefik config unchanged: {path}")
                return
            # Atomic: a concurrent reload must never read a half-written file.
            tmp_path = f"{path}.tmp.{os.getpid()}"
            with open(tmp_path, "w") as f:
                f.write(yaml_content)
            os.replace(tmp_path, path)
            self.log(f"Traefik config written: {path}", "success")
            self._reload_traefik()
        except Exception as e:
            self.log(f"Traefik write failed: {e}", "error")

    def remove_traefik(self, instance_id):
        path = os.path.join(self.cfg.traefik_conf_dir, f"{instance_id}.yml")
        if os.path.exists(path):
            try:
                os.remove(path)
                self.log(f"Traefik config removed: {instance_id}", "success")
                self._reload_traefik()
            except Exception as e:
                self.log(f"Traefik remove failed: {e}", "warn")

    def generate_down_traefik_config(self, instance_id, lab_data):
        return build_down_traefik_config(
            instance_id, lab_data, bool(self.cfg.get("tls_enabled", True)))

    # ── Apache code.conf dynamic routes ──────────────────────────
    CODE_CONF = "/etc/apache2/sites-available/code.conf"
    CODE_ROUTE_START = "# === BEGIN LAB ROUTES ==="
    CODE_ROUTE_END = "# === END LAB ROUTES ==="

    def write_apache_routes(self, instance_id, docker_ip, lab_type="essentials", user_domains=None):
        """Write Apache rewrite rules for a lab into code.conf."""
        try:
            if not os.path.exists(self.CODE_CONF):
                return
            with open(self.CODE_CONF, "r") as f:
                content = f.read()

            entry = f"    RewriteCond %{{HTTP_HOST}} ^{instance_id}\\.tomweb\\.shop$ [NC]\n"
            entry += f"    RewriteCond %{{HTTP:Upgrade}} =websocket [NC]\n"
            entry += f"    RewriteRule ^/(.*)$ ws://{docker_ip}:8080/$1 [P,L]\n"
            entry += f"    RewriteCond %{{HTTP_HOST}} ^{instance_id}\\.tomweb\\.shop$ [NC]\n"
            entry += f"    RewriteRule ^/(.*)$ http://{docker_ip}:8080/$1 [P,L]\n"

            if lab_type == "gui_essentials":
                entry += f"    RewriteCond %{{HTTP_HOST}} ^gui-{instance_id}\\.tomweb\\.shop$ [NC]\n"
                entry += f"    RewriteCond %{{HTTP:Upgrade}} =websocket [NC]\n"
                entry += f"    RewriteRule ^/(.*)$ wss://{docker_ip}:8444/$1 [P,L]\n"
                entry += f"    RewriteCond %{{HTTP_HOST}} ^gui-{instance_id}\\.tomweb\\.shop$ [NC]\n"
                entry += f"    RewriteRule ^/(.*)$ https://{docker_ip}:8444/$1 [P,L]\n"

            if user_domains:
                for domain in user_domains:
                    escaped_domain = domain.replace(".", "\\.")
                    entry += f"    RewriteCond %{{HTTP_HOST}} ^{escaped_domain}$ [NC]\n"
                    entry += f"    RewriteCond %{{HTTP:Upgrade}} =websocket [NC]\n"
                    entry += f"    RewriteRule ^/(.*)$ ws://{docker_ip}:80/$1 [P,L]\n"
                    entry += f"    RewriteCond %{{HTTP_HOST}} ^{escaped_domain}$ [NC]\n"
                    entry += f"    RewriteRule ^/(.*)$ http://{docker_ip}:80/$1 [P,L]\n"

            if self.CODE_ROUTE_START in content:
                lines = content.split("\n")
                new_lines = []
                skip_until_end = False
                for line in lines:
                    if line.strip() == self.CODE_ROUTE_START:
                        new_lines.append(line)
                        new_lines.append(entry.rstrip())
                        skip_until_end = True
                        continue
                    if skip_until_end and line.strip() == self.CODE_ROUTE_END:
                        new_lines.append(line)
                        skip_until_end = False
                        continue
                    if not skip_until_end:
                        new_lines.append(line)
                content = "\n".join(new_lines)
            else:
                content = content.replace(
                    "</VirtualHost>",
                    f"{self.CODE_ROUTE_START}\n{entry.rstrip()}\n{self.CODE_ROUTE_END}\n\n</VirtualHost>"
                )

            with open(self.CODE_CONF, "w") as f:
                f.write(content)

            self.run("service apache2 reload")
            self.log(f"Apache routes added: {instance_id} → {docker_ip}", "success")
        except Exception as e:
            self.log(f"Apache route write failed: {e}", "error")

    def remove_apache_routes(self, instance_id):
        """Remove Apache rewrite rules for a lab from code.conf."""
        try:
            if not os.path.exists(self.CODE_CONF):
                return
            with open(self.CODE_CONF, "r") as f:
                content = f.read()

            lines = content.split("\n")
            new_lines = []
            skip = False
            for line in lines:
                if line.strip() == self.CODE_ROUTE_START:
                    skip = True
                    continue
                if skip and line.strip() == self.CODE_ROUTE_END:
                    skip = False
                    continue
                if skip and instance_id in line:
                    continue
                if not skip:
                    new_lines.append(line)

            with open(self.CODE_CONF, "w") as f:
                f.write("\n".join(new_lines))

            self.run("service apache2 reload")
            self.log(f"Apache routes removed: {instance_id}", "success")
        except Exception as e:
            self.log(f"Apache route remove failed: {e}", "error")
