import os
import re
import sys
import json
import time
import socket
import secrets
import string
import base64
import shlex
import subprocess
import tempfile
from src.router import Command
from src.base import redact_secrets
from src import secret_delivery
from src.config import validate_username, validate_name
from src.ip_allocator import validate_tunnel_ip
from src.docker_ip_allocator import (
    RegistryNotSeeded, require_seeded,
    release as release_docker_ip,
)
from src.laburls import code_domain as resolve_code_domain, gui_domain as resolve_gui_domain, url as build_url
from src.container_policy import validate_docker_run
from src.tiers import resolve_tier, is_admin_or_superuser
from src.lab_owner import actor_may_manage, lookup_user_role
from bson import ObjectId


def vpn_required(lab_spec):
    """A lab needs a WireGuard tunnel only when its template ships linkuser.sh."""
    scripts = (lab_spec or {}).get("scripts") or {}
    return bool(scripts.get("linkuser"))

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))


# ── SSH public key validation (Phase 0b key safety) ──────────────────
# Strict whitelist of key types. Key content is validated here and delivered
# to the container via a 0600 temp file — never through argv or shell=True.

_SSH_KEY_TYPES = {
    "ssh-ed25519",
    "ssh-rsa",
    "ecdsa-sha2-nistp256",
    "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521",
    "sk-ssh-ed25519@openssh.com",
    "sk-ecdsa-sha2-nistp256@openssh.com",
}

_SSH_KEY_BODY_RE = re.compile(r"[A-Za-z0-9+/]+={0,2}")
_SAFE_COMMENT_RE = re.compile(r"[^A-Za-z0-9.\-_@ ]")


def _key_expired(key_doc):
    exp = key_doc.get("expires_at")
    return exp is not None and exp < time.time()


def sanitize_ssh_public_key(pub_key):
    """Return a sanitized single-line public key, or None if invalid.

    Whitelists the key type, requires a base64 body with no newlines/tabs and
    no options prefix, and strips dangerous characters from the comment so the
    key can never be used for shell injection.
    """
    if not isinstance(pub_key, str):
        return None
    if "\n" in pub_key or "\r" in pub_key or "\t" in pub_key:
        return None
    parts = pub_key.split()
    if len(parts) < 2:
        return None
    key_type, body = parts[0], parts[1]
    if key_type not in _SSH_KEY_TYPES:
        return None
    if not _SSH_KEY_BODY_RE.fullmatch(body):
        return None
    comment = _SAFE_COMMENT_RE.sub("", " ".join(parts[2:])).strip()
    return f"{key_type} {body}" + (f" {comment}" if comment else "")


class LabCmd(Command):
    """labsctl lab — legacy machine_labs operations."""

    name = "lab"
    description = "Base template operations (system only)"
    usage = "labsctl lab <build|deploy|stop|start|pause|resume|remove|info|generate-keys|sync-user|redeploy|update> [options]"

    def __init__(self, router=None):
        super().__init__()
        self.subcommands = {
            "build":        (self._build,        "Build lab image",           "labsctl lab build <name:tag> --no-cache"),
            "deploy":       (self._deploy,       "Deploy lab",                "labsctl lab deploy --hash=HASH --user=USER"),
            "stop":         (self._stop,         "Stop lab",                  "labsctl lab stop --hash=HASH"),
            "pause":        (self._pause,        "Pause lab (freeze processes)", "labsctl lab pause --hash=HASH"),
            "resume":       (self._resume,       "Resume paused lab",
                             "labsctl lab resume --hash=HASH"),
            "unpause":      (self._resume,       "Resume paused lab",
                             "labsctl lab resume --hash=HASH"),
            "start":        (self._start,        "Start lab",                 "labsctl lab start --hash=HASH"),
            "remove":       (self._remove,       "Remove lab",                "labsctl lab remove --hash=HASH"),
            "info":         (self._info,         "Show lab info",             "labsctl lab info --hash=HASH"),
            "shell":        (self._shell,        "Enter container",           "labsctl lab shell --hash=HASH"),
            "generate-keys":(self._generate_keys,"Generate SSH host keys",    "labsctl lab generate-keys [template]"),
            "sync-user":    (self._sync_user,    "Sync SSH keys for user",    "labsctl lab sync-user --user=USER"),
            "redeploy":     (self._redeploy,     "Redeploy lab",              "labsctl lab redeploy --hash=HASH --user=USER"),
            "update":       (self._update,       "Update lab image",          "labsctl lab update --hash=HASH --user=USER"),
            "ensure-codeserver": (self._ensure_codeserver_cmd, "Start code-server on demand + idle monitor", "labsctl lab ensure-codeserver --hash=HASH --user=USER"),
            "code-status":      (self._code_status_cmd, "Check if code-server is running", "labsctl lab code-status --hash=HASH --user=USER"),
            "run-script":   (self._run_script_cmd, "Run the lab's init.sh",   "labsctl lab run-script --hash=HASH --user=USER"),
            "apply-preferences": (self._apply_preferences_cmd, "Hot-reload Traefik + run init.sh", "labsctl lab apply-preferences --hash=HASH --user=USER"),
            "rotate-secrets":   (self._rotate_secrets, "Rotate code-server/VNC passwords", "labsctl lab rotate-secrets --hash=HASH|--all [--dry-run] [--yes]"),
        }

    def _get_deploy_data(self, instance_id):
        if self.db is not None:
            doc = self.db.machine_labs.find_one({"instance_hash": instance_id})
            return doc
        return None

    def _set_deploy_field(self, instance_id, field, value):
        if self.db is not None:
            self.db.machine_labs.update_one(
                {"instance_hash": instance_id},
                {"$set": {field: value}}
            )

    def _set_deploy_fields(self, instance_id, fields):
        if self.db is not None:
            self.db.machine_labs.update_one(
                {"instance_hash": instance_id},
                {"$set": fields}
            )

    def _lookup_user_role(self, username):
        """Resolve the actor's role from the DB (fail-closed on ambiguity)."""
        return lookup_user_role(self.db, username)

    def _actor_may_manage(self, lab_data, acting_user, allow_system=False):
        """True iff acting_user owns this lab or is a DB-verified admin.

        Missing lab, missing identity, an ambiguous username and a non-owner
        non-admin all return False so callers can answer exactly like
        "lab not found". ``allow_system`` is set only by background code
        paths; see src/lab_owner.py.
        """
        return actor_may_manage(self.db, lab_data, acting_user, allow_system)

    def _check_template_restriction(self, instance_id, template_name, docker_run, username, mapping):
        """
        Returns True if restricted (and already failed with _fail_deploy), False if allowed.

        Validates the FINAL command string against the allowlist in
        src.container_policy, then checks the actor's role from the DB via
        the shared tier function. Admin and superuser may override; anything
        else is denied. Fail-closed.
        """
        restricted, reason = validate_docker_run(
            docker_run,
            network_name=self.cfg.docker_network,
            storage_path=mapping.get("storage", ""),
            mount_target=mapping.get("mount_target", ""),
            vpn_domain=mapping.get("vpn_domain", ""),
            tunnel_gw=mapping.get("tunnel_gw", ""),
            vps_docker_ip=mapping.get("vps_docker_ip", ""),
            image=mapping.get("image", ""),
        )
        if not restricted:
            return False
        user_role = self._lookup_user_role(username)
        if is_admin_or_superuser(user_role):
            return False
        self._fail_deploy(
            instance_id,
            json.dumps({
                "success": False,
                "reason": "template_restricted",
                "template": template_name,
                "decided_by": "template_policy",
                "detail": reason,
            }),
        )
        return True

    def _build_run_cmd(self, lab_spec, mapping):
        """
        Build the final docker run command string from the lab template
        spec and config, applying all placeholder substitutions and the
        --add-host override.

        Uses the template's docker_run if present, otherwise falls back to
        the global config's docker_run.

        Returns the final command string ready for validation and execution
        via _run_container.
        """
        docker_run = lab_spec.get("docker_run", self.cfg.get("docker_run", ""))
        if not isinstance(docker_run, str):
            docker_run = ""

        if "--add-host" not in docker_run:
            docker_run = docker_run.replace(
                "--cap-add=NET_ADMIN",
                f"--add-host {mapping.get('vpn_domain', '')}:{mapping.get('tunnel_gw', '')} --cap-add=NET_ADMIN"
            )

        return docker_run

    def _run_container(self, instance_id, template_name, docker_run, username, mapping):
        """
        Single choke point for all docker run execution.

        Validates the FINAL command string against the allowlist, checks the
        actor's role from the DB via the shared tier function, then executes.
        Never executes a command that hasn't passed validation.

        Called from _deploy (and any other path that runs docker run).

        Returns the docker.run_command result dict, or a refusal dict if
        restricted.
        """
        # Single choke point: validate FINAL command + actor role, then execute.
        if self._check_template_restriction(instance_id, template_name, docker_run, username, mapping):
            return {"success": False, "error": "template_restricted"}

        # Execute via DockerHelper (which formats placeholders and runs via subprocess)
        from src.DockerHelper import DockerHelper
        docker = DockerHelper()
        return docker.run_command(docker_run, mapping)

    def _fail_deploy(self, instance_id, msg):
        msg = redact_secrets(msg)
        self.log(msg, "error")
        # A failed FIRST deploy returns the IP to the pool. A failed redeploy
        # keeps the claim so retrying/starting reuses the same address.
        previous = None
        if self.db is not None:
            previous = self.db.machine_labs.find_one(
                {"instance_hash": instance_id},
                {"credentials": 1, "status": 1},
            )
        creds = (previous or {}).get("credentials")
        had_success = bool(creds) or (previous or {}).get("status") in (
            "running", "deployed", "healthy", "stopped", "paused", "need_redeploy",
        )
        self._set_deploy_field(instance_id, "status", "error")
        if self.db is not None:
            now = time.time()
            self.db.machine_labs.update_one(
                {"instance_hash": instance_id},
                {"$set": {"last_error": msg, "error_at": now, "status": "error"}}
            )
            # Decrement per-user deploy counter on failure
            try:
                lab_data = self.db.machine_labs.find_one(
                    {"instance_hash": instance_id},
                    {"username": 1, "email": 1}
                )
                if lab_data:
                    counter_user = lab_data.get("username") or lab_data.get("email")
                    if counter_user:
                        self.db.deploy_counters.update_one(
                            {"user_id": counter_user},
                            {"$inc": {"active_count": -1}}
                        )
            except Exception:
                pass
            if not had_success:
                self._release_docker_ip(instance_id)
        sys.exit(1)

    def _release_docker_ip(self, instance_id):
        """Idempotently return this lab's Docker IP to the pool."""
        docker_ip_col = self.db["docker_ip_registry"] if self.db is not None else None
        if docker_ip_col is None:
            return 0
        released = release_docker_ip(docker_ip_col, instance_id)
        if released:
            self.log("Docker IP released to pool.")
        return released

    def _cleanup_stale_docker_ips(self):
        """Release Docker IPs claimed by non-running labs."""
        docker_ip_col = self.db["docker_ip_registry"] if self.db is not None else None
        if docker_ip_col is None:
            return
        claimed = docker_ip_col.find({"status": "claimed"})
        released = 0
        for doc in claimed:
            iid = doc.get("instance_hash", "")
            if not iid:
                continue
            lab = self.db.machine_labs.find_one(
                {"instance_hash": iid},
                {"status": 1}
            )
            if not lab or lab.get("status") != "running":
                docker_ip_col.update_one(
                    {"_id": doc["_id"]},
                    {"$set": {"status": "available", "instance_hash": "", "user": "", "claimed_at": 0}}
                )
                released += 1
        if released:
            self.log(f"Released {released} stale Docker IP(s)", "info")

    def _claim_free_docker_ip(self, instance_id, username, docker_ip_col,
                              docker_network, avoid_ips=None):
        """Claim the lowest available Docker IP not held by any live container."""
        avoid_ips = {ip for ip in (avoid_ips or []) if ip}
        live_octets = {octet for _name, octet in self.docker_network_containers(docker_network)}
        used_octets = {1, 2} | live_octets
        attempts = 5
        while attempts > 0:
            attempts -= 1
            row = docker_ip_col.find_one_and_update(
                {
                    "status": "available",
                    "octet": {"$nin": sorted(used_octets)},
                    "ip": {"$nin": sorted(avoid_ips)},
                },
                {"$set": {
                    "status": "claimed",
                    "instance_hash": instance_id,
                    "user": username,
                    "claimed_at": time.time(),
                }},
                sort=[("octet", 1)],
                return_document=True,
            )
            if row is None:
                return None
            ip = row.get("ip")
            try:
                octet = int(str(ip).rsplit(".", 1)[1])
            except (ValueError, IndexError):
                octet = None
            if (not ip
                    or not str(ip).startswith(self.cfg.docker_ip)
                    or octet in used_octets
                    or ip in avoid_ips):
                docker_ip_col.update_one(
                    {"_id": row["_id"]},
                    {"$set": {"status": "retired", "instance_hash": "",
                              "user": "", "claimed_at": 0}},
                )
                continue
            return ip
        return None

    # ── Detect VPS Docker IP ────────────────────────────────────

    def _services_ip_for(self, docker_ip):
        """Deterministic IP for the lab on the services network.

        Uses the same last octet as the lab's registry IP; octets 16-20 are
        shifted +200 to avoid the fixed service containers (.16-.20).
        """
        try:
            octet = int(str(docker_ip).rsplit(".", 1)[1])
        except (ValueError, IndexError):
            octet = 0
        if 16 <= octet <= 20:
            octet += 200
        return f"10.20.208.{octet}"

    def _detect_vps_docker_ip(self, docker_network):
        orchestrator = self.cfg.orchestrator_container
        candidates = []
        if orchestrator:
            candidates.append(orchestrator)
        own = os.environ.get("HOSTNAME") or socket.gethostname()
        if own and own not in candidates:
            candidates.append(own)

        for name in candidates:
            code, ip = self.run(
                f"docker inspect {shlex.quote(name)} "
                f"--format '{{{{.NetworkSettings.Networks.{docker_network}.IPAddress}}}}' 2>/dev/null",
                capture=True
            )
            if ip and ip != "<no value>" and ip.strip():
                if name != orchestrator:
                    self.log(
                        f"WARNING: config key 'orchestrator_container' = "
                        f"'{orchestrator}' not found; using this container's own "
                        f"identity '{name}'",
                        "warn"
                    )
                return ip.strip()

        self.log(
            f"FATAL: config key 'orchestrator_container' = '{orchestrator}' "
            f"not found and own identity '{own}' unresolved; refusing to guess "
            f"a Docker IP from the configured prefix.",
            "error"
        )
        return None

    # ── Storage Quota ─────────────────────────────────────────

    def _get_user_proj_id(self, username):
        import hashlib
        return int(hashlib.md5(username.encode()).hexdigest()[:8], 16) % 100000 + 1000

    def _set_user_quota(self, username, storage_path):
        storage_base = self.cfg.get("storage_base", "/var/tomlabs/storage")
        limit_gb = self.cfg.storage_limit_gb
        limit_soft = limit_gb - 1

        code, _ = self.run("which xfs_quota 2>/dev/null", capture=True)
        if code != 0:
            self.log(f"XFS quota not available, skipping quota setup for {username}", "warn")
            return

        code, mount_info = self.run(f"mount | grep {storage_base} | head -1", capture=True)
        if "prjquota" not in mount_info and "pquota" not in mount_info:
            self.log(f"Filesystem does not support prjquota, skipping quota for {username}", "warn")
            return

        proj_id = self._get_user_proj_id(username)
        self.run(f'grep -q "^{proj_id}:" /etc/projects 2>/dev/null || echo "{proj_id}:{storage_path}" >> /etc/projects')
        self.run(f'grep -q "^{username}:" /etc/projid 2>/dev/null || echo "{username}:{proj_id}" >> /etc/projid')
        self.run(f'xfs_quota -x -c "project -s {proj_id}" {storage_base}')
        self.run(f'xfs_quota -x -c "limit -p bsoft={limit_soft}g bhard={limit_gb}g {proj_id}" {storage_base}')
        self.log(f"Quota set: {limit_gb}GB limit for {username} (project {proj_id})", "success")

    def _release_user_quota(self, username):
        storage_base = self.cfg.get("storage_base", "/var/tomlabs/storage")
        code, _ = self.run("which xfs_quota 2>/dev/null", capture=True)
        if code != 0:
            return
        proj_id = self._get_user_proj_id(username)
        self.run(f'xfs_quota -x -c "limit -p bsoft=0 bhard=0 {proj_id}" {storage_base}')
        self.log(f"Quota released for {username}", "success")

    # ── Generate SSH Host Keys ───────────────────────────────────

    def _generate_keys(self, args):
        target = args.get(1)
        templates_dir = self.cfg.templates_dir

        if not os.access(templates_dir, os.W_OK):
            local_path = os.path.join(BASE_DIR, "lab-templates")
            if os.path.isdir(local_path) and os.access(local_path, os.W_OK):
                templates_dir = local_path
            else:
                self.log(f"Templates dir not writable: {templates_dir}", "error")
                return

        if target:
            templates = [target]
        else:
            templates = [d for d in os.listdir(templates_dir)
                        if os.path.isdir(os.path.join(templates_dir, d)) and not d.startswith("__")]

        GREEN = "\033[92m"
        RED = "\033[91m"
        RESET = "\033[0m"

        print(f"\n  Generating SSH Host Keys:")
        print("  " + "-" * 50)

        for tpl in templates:
            key_dir = os.path.join(templates_dir, tpl, "Data", "ssh_host_keys")
            os.makedirs(key_dir, exist_ok=True)

            keys = [
                ("ed25519", "ssh-keygen -t ed25519 -f {path} -N \"\" -q"),
                ("rsa", "ssh-keygen -t rsa -b 4096 -f {path} -N \"\" -q"),
                ("ecdsa", "ssh-keygen -t ecdsa -f {path} -N \"\" -q"),
            ]

            for key_type, cmd in keys:
                key_path = os.path.join(key_dir, f"ssh_host_{key_type}_key")
                if os.path.exists(key_path):
                    print(f"  {tpl:<25} {key_type:<10} {RED}exists{RESET}")
                else:
                    subprocess.run(cmd.format(path=key_path), shell=True, capture_output=True)
                    os.chmod(key_path, 0o600)
                    pub_path = key_path + ".pub"
                    if os.path.exists(pub_path):
                        os.chmod(pub_path, 0o644)
                    print(f"  {tpl:<25} {key_type:<10} {GREEN}created{RESET}")

        print("  " + "-" * 50)
        print(f"  {GREEN}Done.{RESET} Keys are in lab-templates/<name>/Data/ssh_host_keys/")
        print(f"  These are git-ignored. Generate after clone.\n")

    # ── Build ───────────────────────────────────────────────────

    def _build(self, args):
        image_tag = args.get(1)
        if not image_tag:
            self.log("Usage: labsctl lab build <template:tag>", "error")
            return

        template_name = image_tag.split(":")[0]
        template_path = os.path.join(self.cfg.templates_dir, template_name)

        if not os.path.exists(template_path):
            self.log(f"Template not found: {template_path}", "error")
            return

        self.log(f"Building image {image_tag}...")
        cmd = "DOCKER_BUILDKIT=1 docker build"
        if args.has("no-cache"):
            cmd += " --no-cache"
        cmd += f" -t {image_tag} {template_path}"

        code, _ = self.run(cmd)
        if code == 0:
            self.log(f"Image {image_tag} built.", "success")
            self.run("docker image prune -f")
        else:
            self.log(f"Build failed (exit {code})", "error")

    # ── Deploy ──────────────────────────────────────────────────

    def _deploy(self, args):
        instance_id = self._require_hash(args)
        username = args.user

        if not instance_id:
            self.log("Missing --hash", "error")
            return

        lab_data = self._get_deploy_data(instance_id)

        # Refusals must be side-effect free: no status/error writes, no IP
        # release, and no global stale-IP cleanup for a lab we do not own.
        if not lab_data or not username:
            self.log(f"Lab not found: {instance_id}", "error")
            sys.exit(1)

        try:
            username = validate_username(username)
        except ValueError:
            self.log(f"Lab not found: {instance_id}", "error")
            sys.exit(1)

        # Ownership gate: only the owner or a DB-verified admin/superuser may
        # deploy. A refusal is identical to "lab not found".
        if not self._actor_may_manage(lab_data, username):
            self.log(f"Lab not found: {instance_id}", "error")
            sys.exit(1)

        # Clean up stale Docker IPs before allocating (only for an authorised call).
        self._cleanup_stale_docker_ips()

        template_name = lab_data.get("template_name") or lab_data.get("lab_type")
        if not template_name:
            self._fail_deploy(instance_id, "Missing template_name/lab_type in DB record. Cannot determine lab image.")
            return

        # Phase: INIT
        self.log(f"Deployment initiated (WireGuard Mesh Mode)...")
        self.log(f"Fetching lab metadata from database...")
        self.log(f"Starting deployment for user: {username}")
        self.log(f"Instance ID: {instance_id}")

        # ── Quota guard: atomic per-user deploy counter (findOneAndUpdate) ──
        # Count in-flight states plus running/deployed as consuming a lab slot.
        # Superuser/admin are unlimited. Uses Mongo findOneAndUpdate for atomicity
        # across concurrent deploy calls (MCP, PHP queue, labsctl CLI).
        if self.db is not None:
            from src.mcp.plan_defaults import USER_TIER_LIMITS

            lab_role = lab_data.get("role", "user") if lab_data else "user"
            user_tier = resolve_tier(lab_role, [])
            max_labs = USER_TIER_LIMITS.get("labs_running")

            if max_labs is not None and user_tier != "superuser":
                active_states = (
                    "running", "deployed", "healthy",
                    "deploying", "starting", "building",
                )
                lab_status = str(lab_data.get("status", "")).lower()
                already_counted = lab_status in active_states

                if not already_counted:
                    counter = self.db.deploy_counters.find_one_and_update(
                        {"user_id": username},
                        {"$inc": {"active_count": 1}, "$set": {"updated_at": time.time()}},
                        upsert=True,
                        return_document=True,
                    )
                    if counter["active_count"] > max_labs:
                        # Decrement back — this deploy is refused
                        self.db.deploy_counters.update_one(
                            {"user_id": username},
                            {"$inc": {"active_count": -1}}
                        )
                        self._fail_deploy(
                            instance_id,
                            f"Lab limit of {max_labs} reached "
                            f"(running/in-flight: {counter['active_count']})"
                        )
                        return

        # Load template config
        tpl_path = os.path.join(self.cfg.templates_dir, template_name, "config.json")
        if not os.path.exists(tpl_path):
            self._fail_deploy(
                instance_id,
                json.dumps({
                    "success": False,
                    "reason": "template_restricted",
                    "template": template_name,
                    "decided_by": "template_policy",
                    "detail": "template config missing",
                }),
            )
            return

        try:
            with open(tpl_path) as f:
                lab_spec = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            self._fail_deploy(
                instance_id,
                json.dumps({
                    "success": False,
                    "reason": "template_restricted",
                    "template": template_name,
                    "decided_by": "template_policy",
                    "detail": f"template config unreadable: {e}",
                }),
            )
            return

        # ── Template restriction guard ──
        # Enforced inside _run_container (the single docker-run choke point),
        # which validates the FINAL command string and checks the actor's role
        # from the DB (fail-closed). Admin/superuser may override.
        link_script = lab_spec.get("scripts", {}).get("linkuser", "/var/labsdata/scripts/linkuser.sh")

        # Validate Docker network
        docker_network = self.cfg.docker_network
        code, _ = self.run(f"docker network inspect {docker_network} > /dev/null 2>&1", capture=True)
        if code != 0:
            self._fail_deploy(instance_id, f"FATAL: Docker network {docker_network} not found.")
            return

        # IPs — IPManager-style allocation from lab_ips pool
        lab_ips_col = self.db["ip_registry"] if self.db is not None else None
        instances_db = self.instances_db()
        instances_col = instances_db.instances if instances_db is not None else None

        # Get user email for IP registry
        user_profile = self.db.users.find_one({"username": username}) if self.db is not None else None
        user_email = user_profile.get('email', username) if user_profile else username

        allocated_ip = None

        # Priority 1: Check machine_labs for existing IP (most reliable)
        existing_lab = self.db.machine_labs.find_one({"instance_hash": instance_id})
        if existing_lab and existing_lab.get("internal_ip"):
            allocated_ip = existing_lab["internal_ip"]
            self.log(f"Reusing existing lab IP from DB: {allocated_ip}")

        # Priority 2: Check ip_registry for IP allocated to this instance
        if not allocated_ip and lab_ips_col is not None:
            existing = lab_ips_col.find_one({"allocated_to": instance_id})
            if existing:
                allocated_ip = existing["ip_addr"]
                self.log(f"Reusing allocated IP: {allocated_ip}")

        # Mark the IP as reserved in ip_registry
        if allocated_ip and lab_ips_col is not None:
            lab_ips_col.update_one(
                {"ip_addr": allocated_ip},
                {"$set": {"status": "reserved", "allocated_to": instance_id, "email": user_email, "reserved_to": username}}
            )

        # No registry means no safe allocation. The old md5 fallback could hand
        # out an IP already owned by another lab, so refuse instead of guessing.
        if lab_ips_col is None:
            self._fail_deploy(instance_id, "FATAL: IP registry unavailable (database not connected); refusing to guess a tunnel IP.")
            return

        # Priority 3: Allocate new IP from pool
        if not allocated_ip:
            result = lab_ips_col.find_one_and_update(
                {"status": "available", "ip_numeric": {"$gt": 1}},
                {
                    "$set": {
                        "status": "reserved",
                        "allocated_to": instance_id,
                        "email": user_email,
                        "reserved_to": username,
                        "service_type": template_name,
                        "label": "{} Lab".format(template_name.title()),
                        "last_deploy": int(time.time())
                    }
                },
                sort=[("ip_numeric", 1)],
                return_document=True
            )
            if result:
                allocated_ip = result["ip_addr"]
                self.log(f"Allocated new IP: {allocated_ip}")
            else:
                self._fail_deploy(instance_id, "IP Pool Exhausted!")
                return

        try:
            tunnel_ip = validate_tunnel_ip(allocated_ip, self.cfg.tunnel_cidr)
        except ValueError as exc:
            self._fail_deploy(instance_id, f"FATAL: {exc}")
            return

        if instances_col is not None:
            try:
                instances_col.update_one(
                    {"instance_hash": instance_id},
                    {"$set": {"internal_ip": tunnel_ip}}
                )
            except Exception:
                pass

        # Resources
        res = lab_spec.get("resources", {})
        mem = res.get("memory", "512m")
        cpu = res.get("cpus", "0.2")
        pids = res.get("pids_limit", 100)
        mount_target = lab_spec.get("storage", {}).get("mount_target", "/var/labsstorage/home/{user}").replace("{user}", username)
        storage_path = lab_data.get("storage_path", "")

        # Phase: CLEANUP
        self.log("Checking for conflicting containers...")
        if self.docker_exists(instance_id):
            self.log("Removing existing container...")
            docker_network = self.cfg.docker_network
            self.run(f"docker network disconnect -f {docker_network} {instance_id} 2>/dev/null || true")
        else:
            self.log("No existing container found.")
        self.docker_stop(instance_id)

        # Phase: STORAGE — create Tom-style structure on first deploy, preserve on redeploy
        import hashlib
        storage_base = self.cfg.get("storage_base", "/var/tomlabs/storage")
        user_email = lab_data.get("email", "")
        user_hash = hashlib.md5(user_email.encode()).hexdigest() if user_email else username
        # Tom-style: storage/{hash}/home/{username}/ + cron/ + usr/
        user_storage = f"{storage_base}/{user_hash}"
        user_home = f"{user_storage}/home/{username}"
        if not os.path.exists(user_home):
            os.makedirs(user_home, exist_ok=True)
            # Create Tom-style root directories
            os.makedirs(f"{user_storage}/cron", exist_ok=True)
            os.makedirs(f"{user_storage}/usr", exist_ok=True)
            self.log(f"Created storage: {user_home}")
        else:
            self.log(f"Storage preserved: {user_home}")

        # Phase: NETWORK — Clear stale WireGuard peers
        self.log(f"Clearing stale VPN sessions for {tunnel_ip}...")
        wgfree_script = os.path.join(self.cfg.templates_dir, template_name, "Data/scripts/wgfree.sh")
        if os.path.exists(wgfree_script):
            self.run(f"bash {wgfree_script} {tunnel_ip}")

        # WireGuard keys
        credentials = lab_data.get("credentials", {})
        if not isinstance(credentials, dict):
            credentials = {}
        lab_pub_key = credentials.get("wg_pubkey")
        lab_priv_key = credentials.get("wg_privkey")

        if not lab_priv_key or not lab_pub_key:
            self.log("Generating fresh WireGuard keys...")
            wg_script = os.path.join(self.cfg.templates_dir, template_name, "Data/scripts/wgconfig.py")
            try:
                code, wg_out = self.run(f"python3 {wg_script} {tunnel_ip}", capture=True)
                lab_priv_key, lab_pub_key = wg_out.split("|")
            except Exception:
                self._fail_deploy(instance_id, "WireGuard key generation failed")
                return
        else:
            self.log("Reusing existing keys for stable connection...")
            self.run(f"wg show wg0 allowed-ips | grep '{tunnel_ip}/32' | awk '{{print $1}}' | xargs -I{{}} wg set wg0 peer {{}} remove 2>/dev/null || true")
            self.run(f"wg set wg0 peer {lab_pub_key} allowed-ips {tunnel_ip}/32")

            code, check = self.run(f"wg show wg0 allowed-ips | grep '{lab_pub_key}'", capture=True)
            if check:
                self.log(f"Peer re-registered: {tunnel_ip}", "success")
            else:
                self.log(f"WARNING: Peer registration may have failed for {tunnel_ip}", "warn")

        self.log("WireGuard keys generated.")

        code, server_pub_key = self.run("wg show wg0 public-key 2>/dev/null", capture=True)
        if not server_pub_key:
            self.log("WARNING: Could not get server WireGuard public key", "warn")

        # Fail loudly: a lab without both keys gets no tunnel. Never report a
        # successful deploy for a lab that silently skipped WireGuard.
        vpn_needed = vpn_required(lab_spec)
        if (vpn_needed
                and self.cfg.get("wireguard_mode", "docker") != "disabled"
                and (not lab_priv_key or not server_pub_key)):
            self._fail_deploy(
                instance_id,
                "vpn_setup_failed: WireGuard parameters missing "
                f"(private_key={'set' if lab_priv_key else 'empty'}, "
                f"server_pubkey={'set' if server_pub_key else 'empty'}); "
                "tunnel not established"
            )
            return

        # Detect VPS Docker IP for WireGuard endpoint
        vps_docker_ip = self._detect_vps_docker_ip(docker_network)
        if not vps_docker_ip:
            self._fail_deploy(
                instance_id,
                "vpn_setup_failed: cannot resolve the orchestrator's Docker IP; "
                "refusing to guess it from the docker_ip prefix",
            )
            return
        self.log(f"VPS Docker IP (WireGuard endpoint): {vps_docker_ip}")
        tunnel_cidr = self.cfg.tunnel_cidr

        # Phase: CONTAINER
        self.log(f"Provisioning {template_name}: {mem} RAM, {cpu} CPU")
        tunnel_gw = f"{self.cfg.tunnel_ip}1"
        vpn_domain = self.cfg.vpn_domain

        # -- Atomic Docker IP Allocation via MongoDB --
        # findOneAndUpdate is atomic at document level -- only ONE process wins each claim.
        docker_ip_col = self.db["docker_ip_registry"] if self.db is not None else None
        docker_ip = None

        if docker_ip_col is not None:
            try:
                require_seeded(docker_ip_col, self.db.machine_labs)
            except RegistryNotSeeded as exc:
                self._fail_deploy(instance_id, f"FATAL: {exc}")
                return
            docker_ip_col.create_index("octet", unique=True, background=True)
            # Top up the pool for the current prefix: rows retired from an old
            # prefix leave holes, and an all-stale collection must not deadlock
            # deploys. Missing octets are inserted with the live docker_ip.
            have = {r.get("octet") for r in docker_ip_col.find({}, {"octet": 1})}
            missing = [{"octet": i, "ip": self.cfg.docker_ip + str(i), "status": "available"}
                       for i in range(3, 255) if i not in have]
            if missing:
                try:
                    docker_ip_col.insert_many(missing, ordered=False)
                except Exception:
                    pass

            # The registry may hold rows from an older docker_ip prefix (e.g.
            # after the docker network was recreated with a different subnet).
            # Rewrite stale available rows IN PLACE to the current prefix, and
            # release stale claims from dead deploys, so the pool never dries.
            # Each claim is still validated against the live subnets; a claim
            # that raced or mismatched is retired and retried before failing.
            stale_ip = {"$not": {"$regex": "^" + re.escape(self.cfg.docker_ip)}}
            fix_ip = [{"$set": {"ip": {"$concat": [self.cfg.docker_ip, {"$toString": "$octet"}]}}}]
            docker_ip_col.update_many({"status": "available", "ip": stale_ip}, fix_ip)
            docker_ip_col.update_many(
                {"status": "claimed",
                 "claimed_at": {"$lt": time.time() - 3600},
                 "ip": stale_ip},
                [{"$set": {"status": "available", "instance_hash": "", "user": "",
                           "ip": {"$concat": [self.cfg.docker_ip, {"$toString": "$octet"}]}}}],
            )
            docker_ip_col.update_many({"status": "available", "ip": ""}, fix_ip)
            code, ipam_out = self.run(
                f"docker network inspect {docker_network} "
                f"-f '{{{{range .IPAM.Config}}}}{{{{.Subnet}}}} {{{{end}}}}' 2>/dev/null",
                capture=True
            )
            subnets = set((ipam_out or "").split())

            # Reserve octets actually used by live containers on the network
            # (gateway, the orchestrator itself, other engines' labs -- these
            # share the same daemon in this setup). Matches are re-released
            # when the container is gone, so this stays self-healing.
            live_octets = {octet for _name, octet in self.docker_network_containers(docker_network)}
            used_octets = {1, 2} | live_octets
            docker_ip_col.update_many(
                {"octet": {"$in": sorted(used_octets)}, "status": "available"},
                {"$set": {"status": "reserved"}},
            )
            docker_ip_col.update_many(
                {"octet": {"$nin": sorted(used_octets)}, "status": "reserved"},
                {"$set": {"status": "available"}},
            )

            def _ip_ok(ip):
                if not str(ip).startswith(self.cfg.docker_ip):
                    return False
                if not subnets:
                    return True
                import ipaddress
                addr = ipaddress.ip_address(ip)
                return any(addr in ipaddress.ip_network(s) for s in subnets)

            claimed = None
            for _attempt in range(5):
                # Sticky IP: a redeploy reuses the lab's previous docker_ip so
                # the deterministic services IP (and therefore every MySQL
                # host whitelist recorded against it) stays valid across
                # redeploys. Claims from earlier deploys of the same instance
                # are released first so they never leak pool rows.
                prev = self.db.machine_labs.find_one(
                    {"instance_hash": instance_id}, {"docker_ip": 1}
                ) if self.db is not None else None
                prev_ip = (prev or {}).get("docker_ip")
                stale_claim = {"status": "claimed", "instance_hash": instance_id}
                if prev_ip:
                    stale_claim["ip"] = {"$ne": prev_ip}
                docker_ip_col.update_many(
                    stale_claim,
                    {"$set": {"status": "available", "instance_hash": "", "user": "",
                              "claimed_at": 0}},
                )
                prev_octet = None
                if prev_ip and str(prev_ip).startswith(self.cfg.docker_ip):
                    try:
                        prev_octet = int(str(prev_ip).rsplit(".", 1)[1])
                    except (ValueError, IndexError):
                        prev_octet = None
                # Sticky reuse is only safe when no *different* live container
                # already holds that address; otherwise fall through to a fresh
                # free allocation below.
                prev_reusable = (
                    bool(prev_ip)
                    and str(prev_ip).startswith(self.cfg.docker_ip)
                    and _ip_ok(prev_ip)
                    and prev_octet not in live_octets
                )
                if prev_reusable:
                    row = docker_ip_col.find_one_and_update(
                        {"ip": prev_ip, "status": {"$in": ["available", "reserved"]}},
                        {"$set": {
                            "status": "claimed",
                            "instance_hash": instance_id,
                            "user": username,
                            "claimed_at": time.time(),
                        }},
                        return_document=True,
                    )
                    if row is None:
                        # Own claim from the previous deploy — re-affirm it.
                        row = docker_ip_col.find_one_and_update(
                            {"ip": prev_ip, "status": "claimed",
                             "instance_hash": instance_id},
                            {"$set": {"user": username, "claimed_at": time.time()}},
                            return_document=True,
                        )
                    if row is not None:
                        claimed = row
                        break
                row = docker_ip_col.find_one_and_update(
                    {"status": "available", "octet": {"$nin": sorted(used_octets)}},
                    {"$set": {
                        "status": "claimed",
                        "instance_hash": instance_id,
                        "user": username,
                        "claimed_at": time.time(),
                    }},
                    sort=[("octet", 1)],
                    return_document=True,
                )
                if row is None:
                    break
                if _ip_ok(row.get("ip")):
                    claimed = row
                    break
                self.log(f"Retiring stale Docker IP {row.get('ip')} (current prefix {self.cfg.docker_ip}, subnets: {', '.join(sorted(subnets))})...")
                docker_ip_col.update_one(
                    {"_id": row["_id"]},
                    {"$set": {"status": "retired", "instance_hash": "", "user": ""}},
                )
            # Re-assert the live-octet reservation after stale-claim releases
            # so no "available" row points at an address a live container holds.
            docker_ip_col.update_many(
                {"octet": {"$in": sorted(live_octets)}, "status": "available"},
                {"$set": {"status": "reserved"}},
            )
            if claimed:
                docker_ip = claimed["ip"]
                self._set_deploy_field(instance_id, "docker_ip", docker_ip)
            else:
                self._fail_deploy(instance_id, "Docker IP pool exhausted!")
                return
        else:
            self._fail_deploy(instance_id, "FATAL: Docker IP registry unavailable (database not connected).")
            return

        self.log(f"Assigned Docker IP (eth0): {docker_ip}", "info")

        storage_base = self.cfg.get("storage_base", "/var/tomlabs/storage")
        mapping = {
            "lab_name": instance_id,
            "memory": mem,
            "cpus": cpu,
            "pids": pids,
            "storage": user_storage,
            "storage_path": user_storage,
            "storage_host_path": f"{storage_base}/{user_hash}",
            "mount_target": mount_target,
            "user": username,
            "image": lab_data.get("image", f"{template_name}:lab"),
            "ip": docker_ip,
            "vps_docker_ip": vps_docker_ip,
            "tunnel_gw": tunnel_gw,
            "vpn_domain": vpn_domain,
            "host_name": f"{lab_spec.get('network', {}).get('hostname', 'essentials')}.{instance_id}.{self.cfg.code_domain}"[:63],
            "network_name": docker_network,
        }

        docker_cmd = self._build_run_cmd(lab_spec, mapping)

        result = self._run_container(instance_id, template_name, docker_cmd, username, mapping)

        # Safety net for the inspect -> docker run race: if Docker rejects the
        # run because the address was taken by another container, free it and
        # retry with a fresh, verified-free IP (bounded).
        retries = 3
        attempted_ips = set()
        while (not result and retries > 0
               and self.docker_ip_in_use(docker_ip, docker_network, exclude=instance_id)):
            retries -= 1
            attempted_ips.add(docker_ip)
            self.log(f"Docker IP {docker_ip} is held by another container; "
                     f"reallocating a free IP...", "info")
            docker_ip_col.update_one(
                {"ip": docker_ip, "instance_hash": instance_id},
                {"$set": {"status": "reserved", "instance_hash": "",
                          "user": "", "claimed_at": 0}},
            )
            self.docker_stop(instance_id)
            new_ip = self._claim_free_docker_ip(
                instance_id, username, docker_ip_col, docker_network, attempted_ips
            )
            if not new_ip:
                break
            docker_ip = new_ip
            self._set_deploy_field(instance_id, "docker_ip", docker_ip)
            self.log(f"Reassigned Docker IP (eth0): {docker_ip}", "info")
            mapping["ip"] = docker_ip
            docker_cmd = self._build_run_cmd(lab_spec, mapping)
            result = self._run_container(instance_id, template_name, docker_cmd, username, mapping)

        if not result:
            self._fail_deploy(instance_id, "Container failed to start")

        self.log("Waiting for container services to initialize...")
        for _ in range(10):
            if self.docker_running(instance_id):
                break
            time.sleep(0.5)

        # Ensure /home symlink and proper ownership
        self.run(
            f"docker exec {instance_id} bash -c '"
            f"rm -rf /home && ln -s /var/labsstorage/home /home && "
            f"chown -R 1000:1000 /var/labsstorage/home/{username} 2>/dev/null'"
        )

        # Phase: ROUTING
        self.log("Configuring network routing and firewall...")
        bridge = self.detect_bridge(docker_network)
        self.configure_routing(tunnel_ip, docker_ip, bridge)
        self.log("Routing and firewall configured.", "success")

        # Attach lab to the services network so *.tomweb.in service hostnames
        # (mysql/postgres/redis/adminer/mongo) resolve via Docker DNS and are
        # reachable — Docker 28+ drops cross-bridge traffic to unpublished ports.
        # The services IP is deterministic (same octet as the lab's registry
        # octet) so service-side host whitelists stay stable across redeploys.
        services_net = self.cfg.get("services_network", "tomweb_services")
        services_ip = self._services_ip_for(docker_ip)
        self.run(
            f"docker network connect --ip {services_ip} {services_net} {instance_id} 2>/dev/null "
            f"|| docker network connect {services_net} {instance_id} 2>/dev/null || true"
        )
        code, actual_services_ip = self.run(
            f'docker inspect -f \'{{{{index .NetworkSettings.Networks "{services_net}" "IPAddress"}}}}\' {instance_id}',
            capture=True,
        )
        actual_services_ip = (actual_services_ip or "").strip()
        if actual_services_ip:
            services_ip = actual_services_ip
            if self.db is not None:
                self.db["machine_labs"].update_one(
                    {"instance_hash": instance_id},
                    {"$set": {"services_ip": services_ip}},
                )
        self.log(f"Services network: {services_net} @ {services_ip}")

        # Add tunnel IP to container's eth0
        self.run(f"docker exec {instance_id} ip addr add {tunnel_ip}/32 dev eth0 2>/dev/null || true")

        # Phase: CONFIGURE — Apache MPM optimization
        self.log("Optimizing Apache for single-user environment...")
        apache_mpm = """#!/bin/bash
cat <<'EOF' > /etc/apache2/mods-available/mpm_event.conf
<IfModule mpm_event_module>
        StartServers             1
        MinSpareThreads          2
        MaxSpareThreads          5
        ThreadsPerChild          10
        MaxRequestWorkers        20
        MaxConnectionsPerChild   0
</IfModule>
EOF
service apache2 reload 2>/dev/null || true
"""
        import tempfile
        with tempfile.NamedTemporaryFile(mode='w', suffix='.sh', delete=False) as f:
            f.write(apache_mpm)
            tmp_mpm = f.name
        self.run(f"docker cp {tmp_mpm} {instance_id}:/tmp/mpm_opt.sh")
        os.unlink(tmp_mpm)
        self.run(f"docker exec {instance_id} bash /tmp/mpm_opt.sh")
        self.run(f"docker exec {instance_id} rm -f /tmp/mpm_opt.sh")

        # Phase: CONFIGURE — User environment
        self.log(f"Configuring user environment for {username}...")

        # Determine which SSH keys to deploy for this lab.
        # Single source of truth: ssh_key_selection stored on machine_labs by
        # deploy.php (never the RabbitMQ job). labsctl re-checks every key.
        ssh_key_selection = lab_data.get("ssh_key_selection")
        now = time.time()

        if isinstance(ssh_key_selection, str):
            ssh_key_selection = [ssh_key_selection]
        elif not isinstance(ssh_key_selection, list):
            ssh_key_selection = None

        if ssh_key_selection is None:
            # Default: deploy all active, non-expired, non-deleted keys owned by this user.
            user_keys = [
                k for k in (self.db.ssh_keys.find({
                    "username": username,
                    "status": {"$ne": "deleted"},
                }) if self.db is not None else [])
                if not _key_expired(k)
            ]
            self.log(f"Syncing ssh authorized_keys for {username} ({len(user_keys)} key(s))")
        else:
            # Explicit selection: every id must exist, be owned by this user,
            # not deleted, and not expired. Never fall back to all keys.
            if len(ssh_key_selection) == 0:
                user_keys = []
                self.log("Deploying with no SSH keys (user selected none)")
            else:
                selected_keys = []
                for key_id_str in ssh_key_selection:
                    if not isinstance(key_id_str, str):
                        self._fail_deploy(instance_id, f"Invalid SSH key selection: {key_id_str!r}")
                        return
                    try:
                        key_oid = ObjectId(key_id_str)
                    except Exception:
                        self._fail_deploy(instance_id, f"Invalid SSH key ID: {key_id_str}")
                        return
                    key_doc = self.db.ssh_keys.find_one(
                        {"_id": key_oid, "username": username}
                    ) if self.db is not None else None
                    if key_doc is None:
                        self._fail_deploy(
                            instance_id,
                            f"Selected SSH key not found or not owned by {username}: {key_id_str}"
                        )
                        return
                    if key_doc.get("status") == "deleted":
                        self._fail_deploy(
                            instance_id,
                            f"Key '{key_doc.get('title', key_id_str)}' was deleted – update your key selection"
                        )
                        return
                    if _key_expired(key_doc):
                        self._fail_deploy(
                            instance_id,
                            f"Key '{key_doc.get('title', key_id_str)}' has expired – update your key selection"
                        )
                        return
                    selected_keys.append(key_doc)
                user_keys = selected_keys
                fingerprints = [k.get("fingerprint", "unknown") for k in selected_keys]
                self.log(f"Deploying with {len(selected_keys)} selected SSH key(s): {', '.join(fingerprints)}")

        # Validate + sanitize each public key before writing (strict type/base64,
        # no options prefix, no newlines, comment sanitized).
        validated_keys = []
        for k in user_keys:
            pub_key = k.get('public_key')
            safe = sanitize_ssh_public_key(pub_key) if isinstance(pub_key, str) else None
            if safe is None:
                kid = k.get('_id')
                title = k.get('title', str(kid))
                self._fail_deploy(
                    instance_id,
                    f"SSH key '{title}' has an invalid public key and will not be deployed"
                )
                return
            validated_keys.append(safe)

        auth_content = ("\n".join(validated_keys) + "\n") if validated_keys else ""
        ssh_enabled = len(validated_keys) > 0

        # Staged preferences (password persistence across redeploy)
        staged_creds = lab_data.get("staged_preferences", {})
        existing_creds = lab_data.get("credentials", {})

        if staged_creds.get("code_server_pass"):
            dynamic_pass = staged_creds["code_server_pass"]
        elif existing_creds.get("password"):
            dynamic_pass = existing_creds["password"]
        else:
            dynamic_pass = ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(12))

        if staged_creds.get("su_pass"):
            su_pass = staged_creds["su_pass"]
        else:
            su_pass = existing_creds.get("su_pass", f"{username}@098")

        self.log("System password set from credentials.")

        # Execute linkuser.sh
        self.log("Configuring user environment...")

        # Copy updated scripts into container (image may have stale copies)
        host_scripts_dir = os.path.join(self.cfg.templates_dir, template_name, "Data", "scripts")
        shared_scripts_dir = os.path.join(self.cfg.templates_dir, "__common", "scripts")
        if not os.path.isdir(shared_scripts_dir):
            self._fail_deploy(instance_id, f"FATAL: shared scripts dir missing: {shared_scripts_dir}")
            return
        self.run(f"docker exec {instance_id} mkdir -p /var/labsdata/scripts")
        self.run(f"docker cp {shared_scripts_dir}/. {instance_id}:/var/labsdata/scripts/")
        if os.path.isdir(host_scripts_dir):
            self.run(f"docker cp {host_scripts_dir}/. {instance_id}:/var/labsdata/scripts/")
            self.run(f"docker exec {instance_id} find /var/labsdata/scripts -type f \\( -name '*.sh' -o -name '*.py' \\) -exec chmod +x {{}} +")

        # Read staged preferences for passwords (user may have set these in the UI)
        staged = lab_data.get("staged_preferences", {})
        vnc_pass = staged.get("vnc_pass") or lab_data.get("credentials", {}).get("vnc_pass") or dynamic_pass

        # Stage secrets inside the container's tmpfs over stdin. Only the
        # in-container path is ever placed on a command line; the private key
        # never appears in argv, shell history, or `ps`.
        secrets_content = (
            f"CODE_PASS={dynamic_pass}\n"
            f"LAB_PRIV_KEY={lab_priv_key}\n"
            f"SU_PASS={su_pass}\n"
            f"VNC_PASS={vnc_pass}\n"
        )
        code, out = 1, ""
        try:
            staged = secret_delivery.write_container_secrets(instance_id, secrets_content)
            if staged.returncode != 0:
                self._fail_deploy(
                    instance_id,
                    "vpn_setup_failed: could not stage secrets in container "
                    f"({(staged.stderr or staged.stdout or '').strip()})"
                )
                return

            # SSH public keys are delivered via a 0600 temp file below (never
            # through argv or shell=True). Pass empty so linkuser.sh only
            # creates .ssh; we install authorized_keys atomically afterward.
            link_argv = secret_delivery.linkuser_argv(
                instance_id, link_script,
                username=username, pub_keys="", docker_ip=docker_ip,
                tunnel_ip=tunnel_ip, server_pub_key=server_pub_key,
                user_email=user_email, vps_docker_ip=vps_docker_ip,
                tunnel_cidr=tunnel_cidr,
            )
            proc = secret_delivery.run_linkuser(link_argv)
            code = proc.returncode
            out = (proc.stdout or "") + (proc.stderr or "")
            if out:
                print(redact_secrets(out), end="" if out.endswith("\n") else "\n", flush=True)
        finally:
            secret_delivery.remove_container_secrets(instance_id)
        if code != 0:
            self._fail_deploy(instance_id, "linkuser.sh failed. Check output above for details.")
            return

        # Write authorized_keys into the container via a 0600 temp file — never
        # through argv or shell=True. Atomic: tmp + mv, mode 600, owned by the
        # lab user. linkuser.sh already created $USER_HOME/.ssh above.
        if validated_keys:
            ssh_dir = f"/home/{username}/.ssh"
            target = f"{ssh_dir}/authorized_keys"
            tmp_container = f"{target}.tmp.{os.getpid()}"
            fd, tmp_host = tempfile.mkstemp(prefix="labs_auth_keys_", suffix=".tmp")
            try:
                with os.fdopen(fd, 'w') as f:
                    f.write(auth_content)
                os.chmod(tmp_host, 0o600)
                r = subprocess.run(["docker", "exec", instance_id, "mkdir", "-p", ssh_dir],
                                   capture_output=True, text=True)
                if r.returncode != 0:
                    self._fail_deploy(instance_id, "Failed to prepare .ssh directory in container")
                    return
                r = subprocess.run(["docker", "cp", tmp_host, f"{instance_id}:{tmp_container}"],
                                   capture_output=True, text=True)
                if r.returncode != 0:
                    self._fail_deploy(instance_id, "Failed to copy SSH keys into container")
                    return
                # Atomic move into place, then harden permissions/ownership.
                for cmd in (
                    ["docker", "exec", instance_id, "mv", tmp_container, target],
                    ["docker", "exec", instance_id, "chmod", "600", target],
                    ["docker", "exec", instance_id, "chown", f"{username}:{username}", target],
                    ["docker", "exec", instance_id, "chmod", "700", ssh_dir],
                    ["docker", "exec", instance_id, "chown", f"{username}:{username}", ssh_dir],
                ):
                    r = subprocess.run(cmd, capture_output=True, text=True)
                    if r.returncode != 0:
                        self._fail_deploy(
                            instance_id,
                            f"Failed to install authorized_keys: {(r.stderr or r.stdout).strip()}"
                        )
                        return
                self.log("Authorized keys installed atomically (mode 600, lab user owner)")
            finally:
                try:
                    os.unlink(tmp_host)
                except OSError:
                    pass

        vnc_match = re.search(r'\[VNC_PASS_RESULT\](.+?)\[/VNC_PASS_RESULT\]', out or "")
        if vnc_match:
            dynamic_pass = vnc_match.group(1).strip()
            self.log("VNC password captured from linkuser output.")

        # Phase: POST-LINK — WireGuard routing & DNS fix inside container
        if tunnel_ip:
            tunnel_subnet = ".".join(tunnel_ip.split(".")[:2]) + ".0.0/16"
            tunnel_gw_internal = ".".join(tunnel_ip.split(".")[:3]) + ".1"
            self.log(f"Applying WireGuard routing and DNS fix for subnet {tunnel_subnet}...")

            # Write fix script to container to avoid shell escaping issues
            fix_script = f"""#!/bin/bash
# Fix AllowedIPs to use full /16 subnet
sed -i 's#AllowedIPs.*#AllowedIPs = {tunnel_subnet}#g' /etc/wireguard/wg0.conf 2>/dev/null || true
wg set wg0 peer {server_pub_key} allowed-ips {tunnel_subnet} 2>/dev/null || true
ip route add {tunnel_subnet} dev wg0 metric 10 2>/dev/null || true

# Add IPv6 localhost entries if missing
grep -q "::1" /etc/hosts || echo "::1 localhost ip6-localhost ip6-loopback" >> /etc/hosts 2>/dev/null || true

# Add VPN domain to hosts for internal access
grep -q "{vpn_domain}" /etc/hosts || echo "{tunnel_gw_internal} {vpn_domain}" >> /etc/hosts 2>/dev/null || true
"""
            import tempfile
            with tempfile.NamedTemporaryFile(mode='w', suffix='.sh', delete=False) as f:
                f.write(fix_script)
                tmp_fix = f.name
            self.run(f"docker cp {tmp_fix} {instance_id}:/tmp/wg_fix.sh")
            os.unlink(tmp_fix)
            self.run(f"docker exec {instance_id} bash /tmp/wg_fix.sh")
            self.run(f"docker exec {instance_id} rm -f /tmp/wg_fix.sh")

        # Phase: TRAEFIK
        self.log("Finalizing Traefik routing...")
        traefik_yaml = self._gen_traefik(instance_id, docker_ip, lab_spec, lab_data, args)
        self.write_traefik(instance_id, traefik_yaml)
        self.log("Traefik configuration written.", "success")

        # Phase: APACHE ROUTES (for cloudflared tunnel routing)
        lab_type = lab_data.get("lab_type", "essentials")
        user_domains = lab_data.get("domains", [])
        self.write_apache_routes(instance_id, docker_ip, lab_type, user_domains=user_domains)

        # Phase: METADATA
        self.log("Finalizing routing metadata...")
        code_domain = resolve_code_domain(self.cfg, instance_id, lab_data, getattr(args, 'vsc_domain', None))
        gui_domain = resolve_gui_domain(self.cfg, instance_id, lab_data, getattr(args, 'gui_domain', None))
        credentials.update({
            "ssh": f"ssh {username}@{tunnel_ip}",
            "ssh_proxy": f'ssh -o "ProxyCommand=ssh -W %h:%p -i ~/.ssh/id_ed25519 root@127.0.0.1 -p 2222" {username}@{docker_ip}',
            "docker_ip": docker_ip,
            "tunnel_ip": tunnel_ip,
            "port": 22,
            "password": dynamic_pass,
            "su_pass": su_pass,
            "sshKey": ssh_enabled,
            "code_server_url": build_url(self.cfg, code_domain),
            "gui_url": build_url(self.cfg, gui_domain),
            "vnc_pass": vnc_pass,
            "wg_pubkey": lab_pub_key,
            "wg_privkey": lab_priv_key,
        })

        # Credentials template expansion
        cred_template = lab_spec.get("credentials_template", {})
        if cred_template:
            fmt_args = {
                "username": username,
                "password": dynamic_pass,
                "email": user_email,
                "su_pass": su_pass,
                "vnc_pass": vnc_pass,
                "code_url_scheme": self.cfg.code_url_scheme,
            }
            for key, val in cred_template.items():
                if isinstance(val, str):
                    credentials[key] = val.format(**fmt_args)
                else:
                    credentials[key] = val

        # Save to database
        self.db.machine_labs.update_one(
            {"instance_hash": instance_id},
            {"$set": {
                "status": "running",
                "credentials": credentials
            }}
        )

        # Phase: CODE-SERVER is intentionally NOT started here.
        # Code-server is on-demand: it is launched only when the user triggers
        # `labsctl lab ensure-codeserver` (via the "Launch Code IDE" button) and is
        # stopped by the idle monitor. Starting it at deploy would defeat on-demand.

        # Phase: INIT SCRIPT — run the user's init_script on every deploy
        # (same step the legacy Lab.deploy and "Run now" execute).
        self._run_script_cmd(args)

        # Phase: DONE
        self.log("Deployment Complete. Ready for connections.", "success")
        self.log(f"Access URL: {code_domain}")
        self.log(f"VPN Access: ssh {username}@{tunnel_ip}")
        self.log("[*] reload")

    def _gen_traefik(self, instance_id, docker_ip, lab_spec, lab_data, args=None):
        """Generate Traefik YAML config."""
        # TLS on/off. Dev (tls_enabled=false) → plain-HTTP routers (no tls, reachable
        # via http://host:9080 without certs); prod (tls_enabled=true, default) → both.
        # The Cloudflare tunnel forwards public traffic as PLAIN HTTP to :80, while
        # direct /etc/hosts access uses HTTPS on :443. Traefik only matches `tls: {}`
        # routers over TLS and only plain routers over plain HTTP, so in prod we emit
        # TWO routers per rule: plain `[web]` + `-tls` twin on `[websecure]`.
        tls_enabled = bool(self.cfg.get("tls_enabled", True))

        def _router(key, rule, service, priority, middlewares=None):
            mw = f"      middlewares: [{', '.join(middlewares)}]\n" if middlewares else ""
            out = f"    {key}:\n"
            out += f'      rule: "{rule}"\n'
            out += f"      entryPoints: [web]\n"
            out += f"      service: {service}\n"
            out += f"      priority: {priority}\n"
            out += mw
            if tls_enabled:
                out += f"    {key}-tls:\n"
                out += f'      rule: "{rule}"\n'
                out += f"      entryPoints: [websecure]\n"
                out += f"      tls: {{}}\n"
                out += f"      service: {service}\n"
                out += f"      priority: {priority}\n"
                out += mw
            return out

        services_spec = lab_spec.get("services", {})
        base_domain = self.cfg.default_code_server_domain
        db_domain = lab_data.get("code_domain")
        db_gui_domain = lab_data.get("gui_domain")
        vsc_domain = getattr(args, 'vsc_domain', None) if args else None
        gui_domain_arg = getattr(args, 'gui_domain', None) if args else None
        code_domain = resolve_code_domain(self.cfg, instance_id, lab_data, vsc_domain)
        gui_domain = resolve_gui_domain(self.cfg, instance_id, lab_data, gui_domain_arg)

        # Extract base domain from code_domain for gui (e.g. "x.tomweb.shop" → "tomweb.shop")
        if db_domain and "." in db_domain:
            parts = db_domain.split(".")
            code_base = f"{parts[-2]}.{parts[-1]}"
        else:
            code_base = base_domain

        routers = ""
        services = ""

        for svc_name, svc_spec in services_spec.items():
            if svc_name == "web":
                continue
            port = svc_spec["port"]

            if svc_name == "code":
                domain = code_domain
            elif svc_name == "gui":
                domain = gui_domain
            else:
                domain = f"{svc_name}-{instance_id}.{base_domain}"

            router_key = f"router-{instance_id}-{svc_name}"
            service_key = f"service-{instance_id}-{svc_name}"

            routers += _router(router_key, f"Host(`{domain}`)", service_key, 100)

            services += f"    {service_key}:\n"
            services += f"      loadBalancer:\n"
            services += f"        servers: [{{url: \"http://{docker_ip}:{port}\"}}]\n"
            # WebSocket support for code-server and gui (KasmVNC)
            if svc_name in ("code", "gui"):
                services += f"        passHostHeader: true\n"
                if svc_name == "code":
                    services += f"        healthCheck:\n"
                    services += f"          path: /\n"
                    services += f"          interval: 10s\n"

        user_domains = lab_data.get("domains", [])
        if lab_data.get("expose_web") and user_domains and "web" in services_spec:
            web_port = services_spec["web"]["port"]
            web_svc = f"service-{instance_id}-web"
            services += f"    {web_svc}:\n"
            services += f"      loadBalancer:\n"
            services += f"        servers: [{{url: \"http://{docker_ip}:{web_port}\"}}]\n"
            for idx, domain in enumerate(user_domains):
                routers += _router(f"router-{instance_id}-custom-{idx}", f"Host(`{domain}`)", web_svc, 100)

        for idx, proxy in enumerate(lab_data.get("http_proxies", [])):
            p_port = proxy.get("port")
            p_domain = proxy.get("domain")
            if p_port and p_domain:
                routers += _router(f"router-{instance_id}-proxy-{idx}", f"Host(`{p_domain}`)",
                                   f"service-{instance_id}-proxy-{idx}", 150)
                services += f"    service-{instance_id}-proxy-{idx}:\n"
                services += f"      loadBalancer:\n"
                services += f"        servers: [{{url: \"http://{docker_ip}:{p_port}\"}}]\n"

        return "http:\n  routers:\n" + routers + "\n  services:\n" + services

    # ── Code-Server Idle Monitor ────────────────────────────────

    # ── Code-Server On-Demand ─────────────────────────────────

    def _idle_limit(self, instance_id):
        """Configurable idle timeout (seconds) for the code-server monitor."""
        limit = 0
        try:
            limit = int(os.environ.get("CODE_SERVER_IDLE_SECS", "") or 0)
        except ValueError:
            limit = 0
        if not limit:
            try:
                limit = int(self.cfg.get("code_server_idle_seconds") or 0)
            except (TypeError, ValueError):
                limit = 0
        if not limit:
            try:
                lab_data = self._get_deploy_data(instance_id)
                limit = int((lab_data or {}).get("code_server_idle_seconds", 0) or 0)
            except (TypeError, ValueError):
                limit = 0
        return limit or 600

    def _ensure_codeserver(self, instance_id, username):
        """Start code-server on demand and install an idle monitor that stops it."""
        if not self.docker_running(instance_id):
            self.log(f"Container {instance_id} not found/not running", "error")
            return False

        # Lock file to prevent concurrent starts (race condition fix)
        lock_file = "/tmp/.codeserver_starting.lock"
        
        # Check if another start is already in progress (atomic check-and-set)
        lock_check = self.run(f"docker exec {instance_id} bash -c 'if [ -f {lock_file} ]; then age=$(($(date +%s) - $(stat -c %Y {lock_file} 2>/dev/null || echo 0))); if [ $age -lt 30 ]; then exit 1; fi; fi; touch {lock_file} && exit 0'", capture=True)
        if lock_check[0] != 0:
            self.log("Code-server start already in progress (lock held), skipping.", "warn")
            return False
        
        # Check if code-server is already running
        check = f"docker exec {instance_id} pgrep -u {username} -f code-server"
        code, _ = self.run(check, capture=True)
        if code == 0:
            self.log("Code-server is already running.", "success")
            self.run(f"docker exec {instance_id} rm -f {lock_file}")
            return True
        
        # Kill any zombie code-server processes before starting fresh
        self.run(f"docker exec {instance_id} pkill -9 -u {username} -f code-server 2>/dev/null || true")
        time.sleep(1)

        idle = self._idle_limit(instance_id)
        # NOTE: code-server refreshes its own heartbeat file continuously, so
        # heartbeat staleness can never signal "idle". Instead we stop the server
        # when there has been NO browser connection to its port for IDLE_LIMIT
        # seconds — i.e. nobody has the editor open.
        monitor_script = f"""#!/bin/bash
USER=$1
IDLE_LIMIT={idle}
PORT=8080
LAST_SEEN=$(date +%s)

while true; do
    sleep 30
    if ! pgrep -u "$USER" -f code-server > /dev/null 2>&1; then
        exit 0
    fi
    CONNS=$(ss -tn state established 2>/dev/null | awk '{{print $4}}' | grep -c ":${{PORT}}$" || true)
    NOW=$(date +%s)
    if [ "${{CONNS:-0}}" -gt 0 ]; then
        LAST_SEEN=$NOW
    elif [ $((NOW - LAST_SEEN)) -ge "$IDLE_LIMIT" ]; then
        pkill -u "$USER" -f code-server
        exit 0
    fi
done
"""
        b64_script = base64.b64encode(monitor_script.encode()).decode()
        self.run(f"docker exec {instance_id} mkdir -p /var/labsdata/scripts")
        self.run(f"docker exec {instance_id} bash -c 'echo {b64_script} | base64 -d > /var/labsdata/scripts/monitor_codeserver.sh'")
        self.run(f"docker exec {instance_id} chmod +x /var/labsdata/scripts/monitor_codeserver.sh")

        # Install idle monitor (single instance)
        mcode, _ = self.run(f"docker exec {instance_id} pgrep -f monitor_codeserver", capture=True)
        if mcode != 0:
            self.run(f"docker exec -d {instance_id} bash /var/labsdata/scripts/monitor_codeserver.sh {username}")
            self.log("Idle monitor started.", "success")

        # Start code-server if it is not already running
        check = f"docker exec {instance_id} pgrep -u {username} -f code-server"
        code, _ = self.run(check, capture=True)
        if code == 0:
            count_out = self.run(f"docker exec {instance_id} pgrep -u {username} -f code-server | wc -l", capture=True)
            count = count_out[1].strip() if count_out[1] else "?"
            self.log(f"Code-server is already running ({count} procs).", "success")
            self.run(f"docker exec {instance_id} rm -f {lock_file}")
            return True

        # Kill ALL zombie code-server processes before starting fresh
        self.log("Cleaning up zombie code-server processes...", "info")
        self.run(f"docker exec {instance_id} pkill -9 -u {username} -f code-server 2>/dev/null || true")
        self.run(f"docker exec {instance_id} fuser -k 8080/tcp 2>/dev/null || true")
        time.sleep(2)

        # In-container home is /home/<username> (bind-mount of the host storage dir).
        user_home = f"/home/{username}"
        base_config = f"{user_home}/.config/code-server/config.yaml"
        instance_config = f"{user_home}/.config/code-server/config-{instance_id}.yaml"

        # Per-instance config (our restartcs-style pattern): strip the password
        # line out of the base config so a second copy sharing one /home can
        # never fight over it, then append the CURRENT password, quoted.
        lab_data = self._get_deploy_data(instance_id) or {}
        credentials = lab_data.get("credentials") or {}
        cs_password = (
            credentials.get("code_server_pass")
            or lab_data.get("password")
            or f"{username}@098"
        )
        pw_b64 = base64.b64encode(f'password: "{cs_password}"\n'.encode()).decode()
        prep_cmd = (
            f"docker exec -u {username} {instance_id} bash -c '"
            f"mkdir -p {user_home}/.config/code-server && "
            f"if [ -f {base_config} ]; then "
            f"sed \"/^password:/d\" {base_config} > {instance_config}; "
            f"else printf \"bind-addr: 0.0.0.0:8080\\nauth: password\\ncert: false\\n\" > {instance_config}; fi && "
            f"echo {pw_b64} | base64 -d >> {instance_config}'"
        )
        if self.run(prep_cmd, capture=True)[0] != 0:
            self.log("Failed to prepare per-instance code-server config.", "error")
            self.run(f"docker exec {instance_id} rm -f {lock_file}")
            return False

        # Screen session (same contract as our restartcs-style flow): `screen -X -S …
        # quit` drops a stale session first; `-d -m` detaches so the session
        # survives this docker exec, and pkill of code-server is cleanly
        # restartable inside it. --app-name brands the browser tab.
        start_cmd = (
            f"screen -X -S codeserver quit >/dev/null 2>&1; "
            f"screen -d -m -S codeserver code-server "
            f"--config {instance_config} --bind-addr 0.0.0.0:8080 "
            f"--app-name \"TomCloud Lab\" --disable-telemetry --disable-update-check"
        )
        code, _ = self.run(f"docker exec -d -u {username} {instance_id} bash -c '{start_cmd}'")
        started = False
        if code == 0:
            time.sleep(2)
            code, _ = self.run(check, capture=True)
            if code == 0:
                self.log("Code-server started successfully (screen session).", "success")
                started = True
            else:
                self.log("Code-server failed to stay running.", "error")
        else:
            self.log("Failed to start code-server.", "error")

        # Remove lock file
        self.run(f"docker exec {instance_id} rm -f {lock_file}")
        return started

    def _ensure_codeserver_cmd(self, args):
        instance_id, username = self._resolve_user_hash_args(args)
        if not instance_id or not username:
            sys.exit(1)
        self.log("Ensuring code-server is running...", "info")
        if not self._ensure_codeserver(instance_id, username):
            # Non-zero exit: labs_worker keys its success lines and the UI's
            # ready-marker wait on rc — a silent 0 would read as "launched".
            sys.exit(1)

    def _code_status(self, instance_id, username):
        """Report whether code-server is currently running for the user (JSON on stdout)."""
        if not self.docker_running(instance_id):
            print(json.dumps({"running": False, "codeserver_running": False}))
            return
        code, _ = self.run(f"docker exec {instance_id} pgrep -u {username} -f code-server", capture=True)
        is_running = code == 0
        
        # Get URL if running
        url = ""
        if is_running:
            lab_data = self._get_deploy_data(instance_id)
            if lab_data:
                url = lab_data.get("credentials", {}).get("code_server_url", "")
        
        print(json.dumps({"running": is_running, "codeserver_running": is_running, "url": url}))

    def _code_status_cmd(self, args):
        instance_id, username = self._resolve_user_hash_args(args)
        if not instance_id or not username:
            print(json.dumps({"codeserver_running": False}))
            return
        self._code_status(instance_id, username)

    def _run_script_cmd(self, args):
        instance_id, username = self._resolve_user_hash_args(args)
        if not instance_id or not username:
            return
        if not self.docker_running(instance_id):
            self.log("Lab is not running. Start it first.", "error")
            return
        lab_data = self._get_deploy_data(instance_id)
        if not lab_data:
            self.log("Lab not found in database.", "error")
            return
        script_content = lab_data.get("init_script", "#!/bin/bash\n")
        b64 = base64.b64encode(script_content.encode()).decode()
        user_home = f"/home/{username}"
        rc, _ = self.run(
            f"docker exec {instance_id} bash -c 'echo {b64} | base64 -d > {user_home}/init.sh'",
            capture=True,
        )
        if rc != 0:
            self.log("Failed to inject script into container.", "error")
            return
        self.run(f"docker exec {instance_id} chmod +x {user_home}/init.sh")
        self.run(f"docker exec {instance_id} chown {username}:{username} {user_home}/init.sh")
        rc, _ = self.run(f"docker exec -u {username} {instance_id} bash {user_home}/init.sh", capture=False)
        if rc == 0:
            self.log("Script executed successfully.", "success")
        else:
            self.log(f"Script failed with exit code {rc}.", "error")

    def _apply_preferences_cmd(self, args):
        instance_id, username = self._resolve_user_hash_args(args)
        if not instance_id or not username:
            return
        lab_data = self._get_deploy_data(instance_id)
        if not lab_data:
            self.log("Lab not found in database.", "error")
            return
        rc, out = self.run(f"docker inspect -f '{{{{.State.Running}}}}' {instance_id}", capture=True)
        if rc != 0 or out.strip() != "true":
            self.log("Lab is not running. Start it first.", "error")
            return
        rc, docker_ip = self.run(
            f"docker inspect -f '{{{{range.NetworkSettings.Networks}}}}{{{{.IPAddress}}}}{{{{end}}}}' {instance_id}",
            capture=True,
        )
        docker_ip = docker_ip.strip()
        if not docker_ip:
            self.log("Could not resolve docker IP.", "error")
            return
        template_name = lab_data.get("template_name") or lab_data.get("lab_type")
        if not template_name:
            self.log("Template config missing.", "error")
            return
        tpl_path = os.path.join(self.cfg.templates_dir, template_name, "config.json")
        if not os.path.exists(tpl_path):
            self.log(f"Template config missing: {tpl_path}", "error")
            return
        with open(tpl_path) as f:
            lab_spec = json.load(f)
        yaml_content = self._gen_traefik(instance_id, docker_ip, lab_spec, lab_data)
        self.write_traefik(instance_id, yaml_content)
        self.log("Traefik configuration reloaded.", "success")
        self._run_script_cmd(args)

    def _require_hash(self, args):
        """Validate --hash before it is interpolated into a shell command."""
        if not args.hash:
            return None
        try:
            return validate_name(args.hash, "hash")
        except ValueError as e:
            self.log(f"Invalid --hash: {e}", "error")
            return None

    def _resolve_user_hash_args(self, args):
        """Validate and return (instance_id, username) from --hash/--user, or (None, None)."""
        try:
            instance_id = validate_name(args.hash, "hash") if args.hash else None
            username = validate_username(args.user) if args.user else None
        except ValueError as e:
            self.log(f"Invalid arguments: {e}", "error")
            return None, None
        if not instance_id or not username:
            self.log("Missing --hash or --user", "error")
            return None, None
        return instance_id, username

    # ── Stop ────────────────────────────────────────────────────

    def _stop(self, args):
        instance_id = self._require_hash(args)
        if not instance_id:
            self.log("Missing --hash", "error")
            return

        lab_data = self._get_deploy_data(instance_id)
        if not self._actor_may_manage(lab_data, args.user, allow_system=True):
            self.log("Lab not found.", "error")
            sys.exit(1)

        self.log(f"Initiating graceful shutdown for: {instance_id}")

        if lab_data:
            creds = lab_data.get("credentials", {})
            if not isinstance(creds, dict):
                creds = {}
            tunnel_ip = creds.get("tunnel_ip")
            if tunnel_ip:
                self.log(f"Cleaning host route: {tunnel_ip}")
                self.remove_route(tunnel_ip)

        if self.docker_exists(instance_id):
            self.log("Stopping Docker container...")
            self.run(f"docker stop {instance_id} && docker rm -f {instance_id}")
            self._set_deploy_field(instance_id, "status", "stopped")

            self.log("Container and process-space cleared.", "success")
        else:
            self.log("No container found, skipping stop.")

        down_cfg = self.generate_down_traefik_config(instance_id, lab_data)
        if down_cfg:
            self.log("Routing lab domains to the branded error page...")
            self.write_traefik(instance_id, down_cfg)
        else:
            self.remove_traefik(instance_id)
        self.remove_apache_routes(instance_id)
        self.log(f"Lab {instance_id} is now offline. IP remains reserved.", "success")

    # ── Pause / Resume ──────────────────────────────────────────

    def _container_state(self, instance_id):
        code, out = self.run(
            f"docker inspect -f '{{{{.State.Status}}}}' {instance_id}", capture=True)
        return out.strip() if code == 0 else ""

    def _mark_unusable(self, instance_id, state):
        """The DB status lied (usually still 'running'): flip it so the UI
        shows the NEED REDEPLOY badge instead of letting the user hammer
        pause/resume/stop on a dead container."""
        self._set_deploy_field(instance_id, "status", "need_redeploy")
        self.log(
            f"[!] Lab container is not active (state: {state or 'missing'}). "
            "Marking the lab need_redeploy.", "warn")

    def _pause(self, args):
        instance_id = self._require_hash(args)
        if not instance_id:
            self.log("Missing --hash", "error")
            sys.exit(1)

        lab_data = self._get_deploy_data(instance_id)
        if not self._actor_may_manage(lab_data, args.user):
            self.log("Lab not found in database.", "error")
            sys.exit(1)

        state = self._container_state(instance_id)
        if state == "paused":
            self.log("Container is already paused.", "warn")
        elif state == "running":
            self.log("Freezing container processes...")
            if self.run(f"docker pause {instance_id} 2>&1", capture=True)[0] != 0:
                self.log("docker pause failed.", "error")
                sys.exit(1)
            self.log("Container paused.", "success")
        else:
            self._mark_unusable(instance_id, state)
            # rc=3 = lab not usable (exited/missing) — API layer maps this to a
            # clean lab_broken response instead of leaking engine internals.
            sys.exit(3)

        # A paused container never answers HTTP: Traefik would emit its own
        # 502 and Cloudflare paints its own page over it. Route every lab
        # domain to the branded error page while paused (same as stop). The
        # container keeps its IP so resume is instant.
        down_cfg = self.generate_down_traefik_config(instance_id, lab_data)
        if down_cfg:
            self.log("Routing lab domains to the branded error page...")
            self.write_traefik(instance_id, down_cfg)
        else:
            self.remove_traefik(instance_id)

        self._set_deploy_field(instance_id, "status", "paused")
        self.log(f"Lab {instance_id} is paused.", "success")

    def _resume(self, args):
        instance_id = self._require_hash(args)
        if not instance_id:
            self.log("Missing --hash", "error")
            sys.exit(1)

        lab_data = self._get_deploy_data(instance_id)
        if not self._actor_may_manage(lab_data, args.user):
            self.log("Lab not found in database.", "error")
            sys.exit(1)

        username = args.user

        # Template restriction check — non-admin cannot resume a restricted template.
        # Build the same effective command as deploy, then validate it.
        template_name = lab_data.get("template_name") or lab_data.get("lab_type")
        if template_name and self.db is not None:
            tpl_path = os.path.join(self.cfg.templates_dir, template_name, "config.json")
            if os.path.exists(tpl_path):
                with open(tpl_path) as f:
                    lab_spec = json.load(f)
                mapping = {
                    "lab_name": instance_id,
                    "vpn_domain": self.cfg.vpn_domain,
                    "tunnel_gw": f"{self.cfg.tunnel_ip}1",
                }
                docker_run = self._build_run_cmd(lab_spec, mapping)
                if self._check_template_restriction(
                    instance_id, template_name, docker_run, username, mapping
                ):
                    return

        state = self._container_state(instance_id)
        if state == "running":
            self.log("Container is already running.", "warn")
        elif state == "paused":
            self.log("Unfreezing container processes...")
            if self.run(f"docker unpause {instance_id} 2>&1", capture=True)[0] != 0:
                self.log("docker unpause failed.", "error")
                sys.exit(1)
            self.log("Container resumed.", "success")
        else:
            self._mark_unusable(instance_id, state)
            # rc=3 = lab not usable (exited/missing) — API layer maps this to a
            # clean lab_broken response instead of leaking engine internals.
            sys.exit(3)

        # Restore upstream routing — swap the down-state yml (written by
        # pause) back for the real lab config, same as lab start does.
        creds = lab_data.get("credentials", {})
        if not isinstance(creds, dict):
            creds = {}
        code, out = self.run(
            f"docker inspect -f '{{{{range.NetworkSettings.Networks}}}}{{{{.IPAddress}}}}{{{{end}}}}' {instance_id}",
            capture=True,
        )
        docker_ip = out.strip() if code == 0 else ""
        if docker_ip:
            template_name = lab_data.get("template_name") or lab_data.get("lab_type")
            tpl_path = os.path.join(self.cfg.templates_dir, template_name or "", "config.json")
            if os.path.exists(tpl_path):
                with open(tpl_path) as f:
                    lab_spec = json.load(f)
                yaml = self._gen_traefik(instance_id, docker_ip, lab_spec, lab_data)
                self.write_traefik(instance_id, yaml)
                self.log("Traefik configuration written.", "success")
            else:
                self.log(f"Missing template config for {template_name}; routing left untouched.", "warn")

        self._set_deploy_field(instance_id, "status", "running")
        self.log(f"Lab {instance_id} is resumed.", "success")

    # ── Start ───────────────────────────────────────────────────

    def _start(self, args):
        instance_id = self._require_hash(args)
        if not instance_id:
            self.log("Missing --hash", "error")
            return

        lab_data = self._get_deploy_data(instance_id)
        if not self._actor_may_manage(lab_data, args.user, allow_system=True):
            self.log("Lab not found.", "error")
            sys.exit(1)

        if not self.docker_exists(instance_id):
            self.log(f"Container not found: {instance_id}", "error")
            return

        username = lab_data.get("username") or args.user

        # Template restriction check — non-admin cannot start a restricted template.
        # Build the same effective command as deploy, then validate it.
        template_name = lab_data.get("template_name") or lab_data.get("lab_type")
        if template_name and self.db is not None:
            tpl_path = os.path.join(self.cfg.templates_dir, template_name, "config.json")
            if os.path.exists(tpl_path):
                with open(tpl_path) as f:
                    lab_spec = json.load(f)
                mapping = {
                    "lab_name": instance_id,
                    "vpn_domain": self.cfg.vpn_domain,
                    "tunnel_gw": f"{self.cfg.tunnel_ip}1",
                }
                docker_run = self._build_run_cmd(lab_spec, mapping)
                if self._check_template_restriction(
                    instance_id, template_name, docker_run, username, mapping
                ):
                    return

        self.log(f"Starting container: {instance_id}")
        self.run(f"docker start {instance_id}")
        self.log("Container started.", "success")
        if lab_data:
            creds = lab_data.get("credentials", {})
            if not isinstance(creds, dict):
                creds = {}
            tunnel_ip = creds.get("tunnel_ip")
            docker_ip = creds.get("docker_ip") or lab_data.get("docker_ip")
            lab_pub_key = creds.get("wg_pubkey")
            template_name = lab_data.get("template_name") or lab_data.get("lab_type")

            if tunnel_ip and lab_pub_key:
                self.log("Re-applying WireGuard peer...")
                self.run(f"wg show wg0 allowed-ips | grep '{tunnel_ip}/32' | awk '{{print $1}}' | xargs -I{{}} wg set wg0 peer {{}} remove 2>/dev/null || true")
                self.run(f"wg set wg0 peer {lab_pub_key} allowed-ips {tunnel_ip}/32")
                self.log("WireGuard peer registered.", "success")

            if tunnel_ip and docker_ip:
                self.log("Re-applying network routes...")
                bridge = self.detect_bridge()
                self.configure_routing(tunnel_ip, docker_ip, bridge)
                self.log("Routing configured.", "success")

            if template_name:
                tpl_path = os.path.join(self.cfg.templates_dir, template_name, "config.json")
                if os.path.exists(tpl_path):
                    with open(tpl_path) as f:
                        lab_spec = json.load(f)
                    yaml = self._gen_traefik(instance_id, docker_ip, lab_spec, lab_data)
                    self.write_traefik(instance_id, yaml)
                    self.log("Traefik configuration written.", "success")

        self._set_deploy_field(instance_id, "status", "running")
        self.log(f"Lab start sequence complete.", "success")

    # ── Remove ──────────────────────────────────────────────────

    def _remove(self, args):
        instance_id = self._require_hash(args)
        if not instance_id:
            self.log("Missing --hash", "error")
            sys.exit(1)

        lab_data = self._get_deploy_data(instance_id)
        if not self._actor_may_manage(lab_data, args.user, allow_system=True):
            self.log("Lab not found.", "error")
            sys.exit(1)
        username = lab_data.get("username")

        self._stop(args)
        self._release_docker_ip(instance_id)

        if username and self.db is not None:
            remaining = self.db.machine_labs.count_documents({
                "username": username,
                "instance_hash": {"$ne": instance_id}
            })
            if remaining == 0:
                self._release_user_quota(username)
                self.log(f"User {username} has no more labs, quota released")

    # ── Info ────────────────────────────────────────────────────

    def _info(self, args):
        instance_id = self._require_hash(args)
        if not instance_id:
            self.log("Missing --hash", "error")
            return

        data = self._get_deploy_data(instance_id)
        if not self._actor_may_manage(data, args.user, allow_system=True):
            self.log(f"Lab not found: {instance_id}", "error")
            sys.exit(1)
        import pprint
        pprint.pprint(data)

    # ── Shell ───────────────────────────────────────────────────

    def _shell(self, args):
        instance_id = self._require_hash(args)
        if not instance_id:
            self.log("Missing --hash", "error")
            return
        data = self._get_deploy_data(instance_id)
        if not self._actor_may_manage(data, args.user):
            self.log("Lab not found.", "error")
            sys.exit(1)
        os.system(f"docker exec -it {instance_id} /bin/bash")

    # ── Sync User ──────────────────────────────────────────────

    def _sync_user(self, args):
        username = args.user
        if not username:
            self.log("Missing --user", "error")
            return

        self.log(f"Syncing permissions for user: {username}...")

        if self.db is None:
            self.log("Database connection failed", "error")
            return

        user_keys = list(self.db.ssh_keys.find({"username": username, "status": {"$ne": "deleted"}}))
        if not user_keys:
            self.log(f"No active SSH keys found for {username} — clearing authorized_keys in running labs")
            auth_content = ""
        else:
            self.log(f"Syncing ssh authorized_keys for {username} ({len(user_keys)} key(s))")

        import hashlib
        user_profile = self.db.users.find_one({"username": username}) if self.db is not None else None
        user_email = user_profile.get("email", username) if user_profile else username
        user_hash = hashlib.md5(user_email.encode()).hexdigest()

        auth_content = "\n".join([k['public_key'] for k in user_keys if 'public_key' in k])

        labs = list(self.db.machine_labs.find({"username": username, "status": "running"}))
        if not labs:
            self.log(f"No running labs found for {username}", "warn")
            return

        self.log(f"Found {len(labs)} running lab(s) for {username}")

        for lab in labs:
            iid = lab.get("instance_hash")
            if not iid:
                continue

            if not self.docker_running(iid):
                continue

            self.log(f"Updating SSH keys in {iid}...")

            import tempfile
            with tempfile.NamedTemporaryFile(mode='w', suffix='.pub', delete=False) as f:
                f.write(auth_content + "\n")
                tmp_key = f.name

            self.run(f"docker exec {iid} mkdir -p /var/labsstorage/home/{user_hash}/.ssh")
            self.run(f"docker cp {tmp_key} {iid}:/var/labsstorage/home/{user_hash}/.ssh/authorized_keys")
            os.unlink(tmp_key)
            self.run(f"docker exec {iid} chmod 700 /var/labsstorage/home/{user_hash}/.ssh")
            self.run(f"docker exec {iid} chmod 600 /var/labsstorage/home/{user_hash}/.ssh/authorized_keys")
            self.run(f"docker exec {iid} chown -R {username} /var/labsstorage/home/{user_hash}/.ssh 2>/dev/null || true")

            self.log(f"SSH keys updated in {iid}", "success")

        self.log(f"Sync complete for {username}", "success")

    # ── Redeploy ──────────────────────────────────────────────

    def _redeploy(self, args):
        instance_id = self._require_hash(args)
        if not instance_id:
            self.log("Missing --hash", "error")
            return

        self.log(f"Checking for running instance with ID: {instance_id}")

        lab_data = self._get_deploy_data(instance_id)
        if not lab_data:
            self._fail_deploy(instance_id, f"Lab not found: {instance_id}")
            return

        if self.docker_exists(instance_id):
            self.log(f"An instance with name {instance_id} already exists. Removing and redeploying...")
            self._stop(args)
            time.sleep(2)
        else:
            self.log("No existing instance found. Deploying fresh...")

        self._deploy(args)

    # ── Update ────────────────────────────────────────────────

    def _update(self, args):
        instance_id = self._require_hash(args)
        if not instance_id:
            self.log("Missing --hash", "error")
            return

        self.log(f"Updating {instance_id}...")

        lab_data = self._get_deploy_data(instance_id)
        if not lab_data:
            self._fail_deploy(instance_id, f"Lab not found: {instance_id}")
            return

        template_name = lab_data.get("template_name") or lab_data.get("lab_type")
        if not template_name:
            self._fail_deploy(instance_id, "Missing template_name/lab_type in DB record.")
            return
        image = lab_data.get("image", f"{template_name}:lab")

        self.log(f"Pulling latest image: {image}...")
        code, _ = self.run(f"docker pull {image}")
        if code != 0:
            self.log(f"Failed to pull image: {image}", "warn")

        self._stop(args)
        time.sleep(2)
        self._deploy(args)

    # ── Rotate Secrets ──────────────────────────────────────────

    def _rotate_secrets(self, args):
        """Rotate code-server/VNC passwords for one or all labs."""
        instance_id = args.hash
        do_all = args.flag("all")
        dry_run = args.flag("dry-run")
        confirm = args.flag("yes")

        if not do_all and not instance_id:
            self.log("Missing --hash or --all", "error")
            return
        if not dry_run and not confirm:
            self.log("Refusing to rotate without --yes (use --dry-run to preview)", "error")
            return

        if do_all:
            labs = list(self.db.machine_labs.find(
                {},
                {'instance_hash': 1, 'username': 1, 'lab_type': 1, 'status': 1, 'credentials': 1}
            ))
        else:
            lab_data = self._get_deploy_data(instance_id)
            if not lab_data:
                self._fail_deploy(instance_id, f"Lab not found: {instance_id}")
                return
            labs = [lab_data]

        rotated = 0
        skipped = 0
        short_hash = lambda h: (h[:8] + "...") if h and len(h) > 8 else (h or "-")

        for lab in labs:
            iid = lab.get("instance_hash")
            username = lab.get("username")
            lab_type = lab.get("lab_type", "")
            status = lab.get("status", "")

            if not iid or not username:
                skipped += 1
                continue

            new_pass = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(20))

            if dry_run:
                self.log(f"[DRY-RUN] {short_hash(iid)} ({username}, {lab_type}, {status})")
                rotated += 1
                continue

            # Update MongoDB credentials
            existing_creds = lab.get("credentials", {}) or {}
            self.db.machine_labs.update_one(
                {"instance_hash": iid},
                {"$set": {
                    "credentials.password": new_pass,
                    "credentials.code_server_pass": new_pass,
                    "credentials.su_pass": existing_creds.get("su_pass", f"{username}@098"),
                    "credentials.vnc_pass": new_pass if "gui" in lab_type else existing_creds.get("vnc_pass", new_pass),
                }}
            )

            if status == "running" and self.docker_running(iid):
                user_home = f"/home/{username}"
                config_path = f"{user_home}/.config/code-server/config.yaml"
                pw_b64 = base64.b64encode(f'password: "{new_pass}"\n'.encode()).decode()

                prep_cmd = (
                    f"docker exec -u {username} {iid} bash -c '"
                    f"mkdir -p {user_home}/.config/code-server && "
                    f"echo {pw_b64} | base64 -d > {config_path} && "
                    f"chmod 600 {config_path}'"
                )
                self.run(prep_cmd, capture=True)

                self.run(f"docker exec {iid} pkill -9 -u {username} -f code-server 2>/dev/null || true", capture=True)
                time.sleep(1)
                start_cmd = (
                    f"screen -X -S codeserver quit >/dev/null 2>&1; "
                    f"screen -d -m -S codeserver code-server "
                    f"--config {config_path} --bind-addr 0.0.0.0:8080 "
                    f"--app-name \"TomCloud Lab\" --disable-telemetry --disable-update-check"
                )
                self.run(f"docker exec -d -u {username} {iid} bash -c '{start_cmd}'", capture=True)

                self.log(f"Rotated {short_hash(iid)}")
            else:
                self.log(f"Rotated {short_hash(iid)} (stopped, applies on next start)")

            rotated += 1

        self.log(f"Rotation complete: {rotated} rotated, {skipped} skipped")
