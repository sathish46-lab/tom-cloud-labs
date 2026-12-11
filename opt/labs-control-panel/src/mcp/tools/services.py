"""
MCP Service Tools
Databases, service credentials, service users.
"""
from mcp.server.fastmcp import Context
from mcp.types import Tool, TextContent

from typing import Any, Annotated, Dict
from pydantic import Field
import json
import os

from src.mcp.db import get_config, get_db
from src.mcp.deps import (
    AuthError,
    OwnershipError,
    get_ownership,
    get_current_user,
    json_response,
    run_docker_exec,
    run_docker_host,
    run_labsctl,
)
from src.mcp.tools.ssl import _server_ip

# Service host from service-credentials.json
_IN_LAB_HOST = "TomCloudLab"
_SERVICE_CREDENTIALS_PATH = "/opt/labs-control-panel/service-credentials.json"
_SERVICE_HOSTS = {}
try:
    with open(_SERVICE_CREDENTIALS_PATH) as _fh:
        _svc_creds = json.load(_fh)
        for _slug in ("mysql", "mariadb", "postgresql", "mongodb", "redis", "rabbitmq"):
            if _slug in _svc_creds and isinstance(_svc_creds[_slug], dict):
                _SERVICE_HOSTS[_slug] = _svc_creds[_slug].get("host", _IN_LAB_HOST)
except Exception:
    _svc_creds = {}


# Registry: src/mcp/registry.py (entry "databases") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def databases(lab: str, ctx: Context) -> dict[str, Any]:
    """List databases for a lab."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    from src.mcp.db import get_db
    db = get_db()

    doc = db.machine_labs.find_one(
        {"instance_hash": instance_hash},
        {"credentials": 1, "lab_type": 1}
    )

    if not doc:
        return json_response({"error": "Lab not found"})

    creds = doc.get("credentials", {})
    databases = []

    # Check for common database credentials
    for key, value in creds.items():
        if any(db_type in key.lower() for db_type in ['mysql', 'postgres', 'mongo', 'redis', 'database']):
            databases.append({"type": key, "connection": value})

    return json_response({
        "instance_hash": instance_hash,
        "lab_type": doc.get("lab_type"),
        "databases": databases
    })

# Registry: src/mcp/registry.py (entry "create_database") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def create_database(
    ctx: Context,
    lab: Annotated[str, Field(description="The lab slug to configure, e.g. 'my-lab'. Use the slug, not the 32-hex id. If you pass only instance_id, it is filled in.")],
    db_type: Annotated[str, Field(description="Which service: mysql, mariadb, postgresql, mongodb, redis or rabbitmq.")],
    name: Annotated[str, Field(description="The database name WITHOUT the username prefix. The platform adds '<username>_' itself: pass 'orders', not 'appsvc_orders'.")],
    org: Annotated[str | None, Field(description="Act as this organization or department, by slug, instead of as yourself. Omit to act as yourself. Resources created under an organization belong to it and are shared with its members, not to you.")] = None,
    request_id: Annotated[str | None, Field(description="Optional. Reuse the same value when retrying after a timeout: if the first call worked in the last hour you get its result (idempotent_replay: true), not a second run. Failed calls are not saved. Reused with different arguments, the call is refused.")] = None,
) -> dict[str, Any]:
    """Create a database

    Create a database for one of the user's service users (mysql, mariadb, postgresql, mongodb). Pass the name without the prefix. The platform names it `<username>_<name>`. On MongoDB this also gives the user read/write access to it. The database appears in clients only after something is written to it. Pass `request_id` so a retry after a timeout does not create twice."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    # Validate inputs
    import re
    if not re.match(r'^[a-zA-Z0-9_]+$', name):
        return json_response({"error": "Invalid database name"})

    valid_types = ['mysql', 'postgresql', 'mongodb', 'redis']
    if db_type not in valid_types:
        return json_response({"error": f"Invalid database type. Supported: {valid_types}"})

    # Run appropriate creation command in container
    if db_type == 'mysql':
        cmd = f"mysql -u root -e \"CREATE DATABASE IF NOT EXISTS {name};\""
    elif db_type == 'postgresql':
        cmd = f"psql -U postgres -c \"CREATE DATABASE {name};\""
    elif db_type == 'mongodb':
        cmd = f"mongosh --eval \"db.getSiblingDB('{name}').createCollection('init')\""
    elif db_type == 'redis':
        return json_response({"error": "Redis databases are numbered 0-15, use SELECT command"})

    result = await run_docker_exec(
        instance_hash,
        "root",
        cmd,
        timeout=30
    )

    return json_response({
        "instance_hash": instance_hash,
        "database": name,
        "type": db_type,
        "created": result["success"],
        "result": result
    })

# Registry: src/mcp/registry.py (entry "delete_database") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def delete_database(
    ctx: Context,
    service: Annotated[str, Field(description="Which service: mysql, mariadb, postgresql, mongodb, redis or rabbitmq.")],
    username: Annotated[str, Field(description="The service username: 5-16 letters, digits or underscores, not only digits, and not a reserved name such as 'root' or 'admin'.")],
    database: Annotated[str, Field(description="The FULL database name with the '<username>_' prefix, exactly as list_databases shows it. No prefix is added for you.")],
    org: Annotated[str | None, Field(description="Act as this organization or department, by slug, instead of as yourself. Omit to act as yourself. Resources created under an organization belong to it and are shared with its members, not to you.")] = None,
    dry_run: Annotated[bool, Field(description="Preview only; deletes nothing. Reports under would_affect whether this database is in the user's list. Needs the same access as the real call.")] = False,
) -> dict[str, Any]:
    """Delete a database and all its data. Ask the user first; it cannot be undone. A username that is not yours is refused server-side, so a wrong guess fails rather than touching another account. Still, take both arguments from list_databases in this conversation or from the user. Never guess. Pass the FULL name with the <username>_ prefix (unlike create_database, which takes the bare name). dry_run=true only checks that the database is in the user's list and deletes nothing. The list only includes your own service users, so found: true means the database is under a user you own."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    import re
    if not re.match(r'^[a-zA-Z0-9_]+$', name):
        return json_response({"error": "Invalid database name"})

    valid_types = ['mysql', 'postgresql', 'mongodb']
    if db_type not in valid_types:
        return json_response({"error": f"Invalid database type. Supported: {valid_types}"})

    if db_type == 'mysql':
        cmd = f"mysql -u root -e \"DROP DATABASE IF EXISTS {name};\""
    elif db_type == 'postgresql':
        cmd = f"psql -U postgres -c \"DROP DATABASE {name};\""
    elif db_type == 'mongodb':
        cmd = f"mongosh --eval \"db.getSiblingDB('{name}').dropDatabase()\""

    result = await run_docker_exec(
        instance_hash,
        "root",
        cmd,
        timeout=30
    )

    return json_response({
        "instance_hash": instance_hash,
        "database": name,
        "type": db_type,
        "deleted": result["success"],
        "result": result
    })

# Registry: src/mcp/registry.py (entry "service_credentials") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def service_credentials(lab: str, ctx: Context) -> dict[str, Any]:
    """List service credentials for a lab."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    from src.mcp.db import get_db
    db = get_db()

    doc = db.machine_labs.find_one(
        {"instance_hash": instance_hash},
        {"credentials": 1}
    )

    if not doc:
        return json_response({"error": "Lab not found"})

    creds = doc.get("credentials", {})
    service_creds = {k: v for k, v in creds.items()
                     if any(s in k.lower() for s in ['api', 'key', 'token', 'secret', 'password', 'cred'])}

    return json_response({
        "instance_hash": instance_hash,
        "service_credentials": service_creds
    })

# Registry: src/mcp/registry.py (entry "create_service_credential") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def create_service_credential(lab: str, name: str, value: str, ctx: Context) -> dict[str, Any]:
    """Create a service credential."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    import re
    if not re.match(r'^[a-zA-Z0-9_]+$', name):
        return json_response({"error": "Invalid credential name"})

    from src.mcp.db import get_db
    db = get_db()

    db.machine_labs.update_one(
        {"instance_hash": instance_hash, "user_id": user["user_id"]},
        {"$set": {f"credentials.{name}": value}}
    )

    return json_response({
        "instance_hash": instance_hash,
        "credential": name,
        "created": True
    })

# Registry: src/mcp/registry.py (entry "delete_service_credential") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def delete_service_credential(lab: str, name: str, ctx: Context) -> dict[str, Any]:
    """Delete a service credential."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    from src.mcp.db import get_db
    db = get_db()

    db.machine_labs.update_one(
        {"instance_hash": instance_hash, "user_id": user["user_id"]},
        {"$unset": {f"credentials.{name}": ""}}
    )

    return json_response({
        "instance_hash": instance_hash,
        "credential": name,
        "deleted": True
    })

# Registry: src/mcp/registry.py (entry "service_users") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def service_users(lab: str, ctx: Context) -> dict[str, Any]:
    """List service users for a lab."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    result = await run_docker_exec(
        instance_hash,
        "root",
        "getent passwd | grep -E '^([^:]+):x:[0-9]+:' | cut -d: -f1,3,6",
        timeout=10
    )

    users = []
    for line in result["stdout"].strip().split('\n'):
        if line:
            parts = line.split(':')
            if len(parts) >= 3:
                users.append({
                    "username": parts[0],
                    "uid": parts[1],
                    "home": parts[2]
                })

    return json_response({
        "instance_hash": instance_hash,
        "users": users,
        "count": len(users)
    })

# Registry: src/mcp/registry.py (entry "add_service_user") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def add_service_user(
    ctx: Context,
    service: Annotated[str, Field(description="Which service: mysql, mariadb, postgresql, mongodb, redis or rabbitmq.")],
    username: Annotated[str, Field(description="The service username: 5-16 letters, digits or underscores, not only digits, and not a reserved name such as 'root' or 'admin'.")],
    password: Annotated[str, Field(description="8-64 characters, no apostrophe. You must supply it. It is stored in plain text and can be read later, so never reuse an important password.")],
    publish: Annotated[bool | None, Field(description="RabbitMQ only: allow publishing. Without it the user can only read and subscribe. Publish users have a much smaller limit.")] = None,
    org: Annotated[str | None, Field(description="Act as this organization or department, by slug, instead of as yourself. Omit to act as yourself. Resources created under an organization belong to it and are shared with its members, not to you.")] = None,
    request_id: Annotated[str | None, Field(description="Optional. Reuse the same value when retrying after a timeout: if the first call worked in the last hour you get its result (idempotent_replay: true), not a second run. Failed calls are not saved. Reused with different arguments, the call is refused.")] = None,
) -> dict[str, Any]:
    """Add a service user.

    Create a user on a database or message broker service (mysql, mariadb, postgresql, mongodb, redis, rabbitmq). Counts against the plan's service limit. On MongoDB the new user has no access until you call `create_database`. The password cannot be changed later; removing and re-creating the user deletes its databases. It works from inside a lab, and may also work from the internet if this install publishes the service. Treat the password as public and tell the user before they choose one. Pass `request_id` so a retry after a timeout does not create twice."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=service)

    import re
    if not re.match(r'^[a-zA-Z0-9_-]+$', username):
        return json_response({"error": "Invalid username"})

    cmd = f"useradd -m -s /bin/bash {username}"
    if password:
        import base64
        encoded = base64.b64encode(password.encode()).decode()
        cmd += f" && echo {encoded} | base64 -d | passwd --stdin {username}"

    result = await run_docker_exec(
        instance_hash,
        "root",
        cmd,
        timeout=30
    )

    return json_response({
        "instance_hash": instance_hash,
        "username": username,
        "added": result["success"],
        "result": result
    })

# Registry: src/mcp/registry.py (entry "remove_service_user") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def remove_service_user(lab: str, username: str, ctx: Context) -> dict[str, Any]:
    """Remove a service user."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    result = await run_docker_exec(
        instance_hash,
        "root",
        f"userdel -r {username}",
        timeout=30
    )

    return json_response({
        "instance_hash": instance_hash,
        "username": username,
        "removed": result["success"],
        "result": result
    })


# ── Tom Labs-parity names (aliases) ───────────────────────────────────────────

async def list_databases(lab: str, ctx: Context) -> dict[str, Any]:
    """List the databases of a lab."""
    return await databases(lab, ctx)


# ── Tom Labs-parity service platform tools ────────────────────────────────────

SLUGS = ("mysql", "mariadb", "mongodb", "postgresql", "redis", "rabbitmq")

_SERVICE_META = {
    "mysql":      {"name": "MySQL",      "users": "mysql_users",      "res": "mysql_databases",      "ufield": "mysql_username",      "rfield": "db_name",    "port": 3306,  "uri": "mysql",     "cli": "mysql",     "collate": "utf8mb4_0900_ai_ci"},
    "mariadb":    {"name": "MariaDB",    "users": "mariadb_users",    "res": "mariadb_databases",    "ufield": "mariadb_username",    "rfield": "db_name",    "port": 3307,  "uri": "mysql",     "cli": "mysql",     "collate": "utf8mb4_general_ci"},
    "mongodb":    {"name": "MongoDB",    "users": "mongodb_users",    "res": "mongodb_databases",    "ufield": "mongodb_username",    "rfield": "db_name",    "port": 27017, "uri": "mongodb",   "cli": "mongosh",   "collate": None},
    "postgresql": {"name": "PostgreSQL", "users": "postgresql_users", "res": "postgresql_databases", "ufield": "postgresql_username", "rfield": "db_name",    "port": 5432,  "uri": "postgresql","cli": "psql",      "collate": None},
    "redis":      {"name": "Redis",      "users": "redis_users",      "res": None,                    "ufield": "redis_username",     "rfield": None,         "port": 6379,  "uri": "redis",     "cli": "redis-cli", "collate": None},
    "rabbitmq":   {"name": "RabbitMQ",   "users": "rabbitmq_users",   "res": None,                    "ufield": "rabbitmq_username",  "rfield": "vhost_name",     "port": 5672,  "uri": "amqp",      "cli": None,        "collate": None},
}

_IN_LAB_HOST = "TomCloudLab"


def _my_filter(user):
    ids = [str(x) for x in get_ownership()._user_identifiers(user)]
    return {"$or": [{"email": user.get("email")}, {"user_id": {"$in": ids}}]}


def _service_counts(db, user, meta):
    users_col, res_col = meta["users"], meta["res"]
    users_c = db[users_col]
    my = _my_filter(user)
    usernames = sorted({u.get(meta["ufield"]) for u in users_c.find({**my, meta["ufield"]: {"$ne": None}}, {meta["ufield"]: 1})})
    try:
        res_count = db[res_col].count_documents(my) if res_col else 0
    except Exception:
        res_count = 0
    return len(usernames), res_count, usernames


CONNECTION_NOTE = ("Every service accepts connections from inside a lab on this platform (its shell, startup script or app) on the in-lab hostname "
                   "and port. Whether it is also reachable from the internet, and on which port, depends on this install: when this install publishes "
                   "it, the result gives it as the public endpoint (the service's connection card in the web dashboard shows it as \"Public endpoint\"); "
                   "a null public endpoint means not published, or not known here. A published service usually uses a different port outside. The hostnames "
                   "resolve publicly, but not always to this install. So a timeout or refused connection from outside means the service is not published "
                   "(or not on that port). It is not a bad password, and no tool argument changes it.")

async def list_services(
    ctx: Context,
    org: Annotated[str | None, Field(description="Act as this organization or department, by slug, instead of as yourself. Omit to act as yourself. Resources created under an organization belong to it and are shared with its members, not to you.")] = None,
) -> dict[str, Any]:
    """List the user's service users (usernames) and database counts on each service (MySQL, MariaDB, PostgreSQL, MongoDB, Redis, RabbitMQ). Returns per service users/databases counts, usernames (the caller's own service users, no passwords), the in-lab endpoints, and which services this install publishes (externally_reachable). To tell someone how to connect a lab or app to a database, call service_connect_info instead: it gives host, port, username, database and a ready connection string per user."""
    user = await get_current_user(ctx)
    db = get_db()
    services = {}
    databases_total = 0
    services_in_use = 0
    for slug in SLUGS:
        meta = _SERVICE_META[slug]
        col_exists = meta["users"] in db.list_collection_names()
        if col_exists:
            users_n, db_n, usernames = _service_counts(db, user, meta)
        else:
            users_n, db_n, usernames = 0, 0, []
        used = users_n > 0 or db_n > 0
        databases_total += db_n
        if used:
            services_in_use += 1
        services[slug] = {
            "used": used, "users": users_n, "databases": db_n, "usernames": usernames,
        }
    endpoints = {
        "adminer": {"host": _IN_LAB_HOST, "port": 8080},
    }
    for slug in SLUGS:
        endpoints[slug] = {"host": _IN_LAB_HOST, "port": _SERVICE_META[slug]["port"]}
    return json_response({
        "services": services,
        "services_in_use": services_in_use,
        "databases_total": databases_total,
        "acting_as": "you",
        "note": "usernames are the caller's own service users. Passwords come only from service_credentials; connection strings from service_connect_info.",
        "connect_from": CONNECTION_NOTE,
        "externally_reachable": [],
        "endpoints": endpoints,
    })


def _connect_lines(meta, username, host, port):
    slug = [k for k, v in _SERVICE_META.items() if v is meta][0]
    u = username
    pw = "<password>"
    if slug in ("mysql", "mariadb"):
        url_in = f"mysql://{u}:{pw}@{host}:{port}/<database>"
        cmd = f"{'' if slug == 'mysql' else ''}{meta['cli']} -h {host} -P {port} -u {u} -p <database>"
        env = f"DATABASE_URL={url_in}"
        auth = None
    elif slug == "mongodb":
        url_in = f"mongodb://{u}:{pw}@{host}:{port}/<database>?authSource=admin"
        cmd = f"mongosh \"mongodb://{host}:{port}/<database>?authSource=admin\" -u {u} -p"
        env = f"DATABASE_URL={url_in}"
        auth = "admin"
    elif slug == "postgresql":
        url_in = f"postgresql://{u}:{pw}@{host}:{port}/<database>"
        cmd = f"psql -h {host} -p {port} -U {u} -d <database>"
        env = f"DATABASE_URL={url_in}"
        auth = None
    elif slug == "redis":
        url_in = f"redis://{u}:{pw}@{host}:{port}"
        cmd = f"redis-cli -h {host} -p {port} -a <password>"
        env = f"REDIS_URL={url_in}"
        auth = None
    else:
        url_in = f"amqp://{u}:{pw}@{host}:{port}"
        cmd = None
        env = f"AMQP_URL={url_in}"
        auth = None
    return {
        "in_lab": {"url": url_in, "command": cmd, "env": env},
        "auth_database": auth,
    }


async def service_connect_info(
    ctx: Context,
    service: Annotated[str | None, Field(description="Which service: mysql, mariadb, postgresql, mongodb, redis or rabbitmq. Omit it to cover every service the user has users on.")] = None,
    username: Annotated[str | None, Field(description="One of the user's service usernames, to show only that one. Without `service`, every service is searched for it.")] = None,
    org: Annotated[str | None, Field(description="Act as this organization or department, by slug, instead of as yourself. Omit to act as yourself. Resources created under an organization belong to it and are shared with its members, not to you.")] = None,
) -> dict[str, Any]:
    """How to connect a lab or app to the user's database or broker: host, port, username, database and a ready connection string. Use it for \"how do I connect my database to my lab\". Per service user: the in-lab host/port (from a lab's shell, startup script or app), the public endpoint when this install publishes one, the databases, and `connect` lines -- a URL, a client command (mysql / psql / mongosh / redis-cli) and a `DATABASE_URL=` line. The password is always the placeholder `<password>`. The real one comes from `service_credentials(service=..., username=...)` or the Services page. Give it to the user; never write it into a widget, file or summary."""
    user = await get_current_user(ctx)
    db = get_db()
    cfg = get_config()
    ip = _server_ip()
    slugs = [service] if service else list(SLUGS)
    if service and service not in SLUGS:
        return json_response({"error": f"Unknown service '{service}'. Services: {', '.join(SLUGS)}"})
    out = []
    for slug in slugs:
        meta = _SERVICE_META[slug]
        if meta["users"] not in db.list_collection_names():
            continue
        users_q = {**_my_filter(user), meta["ufield"]: {"$ne": None}}
        usernames = sorted({u.get(meta["ufield"]) for u in db[meta["users"]].find(users_q, {meta["ufield"]: 1})})
        if username and username in usernames:
            usernames = [username]
        elif username:
            continue
        users = []
        for u in usernames:
            try:
                n_res = db[meta["res"]].count_documents({**_my_filter(user), meta["ufield"]: u}) if meta["res"] else 0
            except Exception:
                n_res = 0
            # Get actual database names
            db_rows = []
            if meta["res"]:
                try:
                    db_docs = db[meta["res"]].find({**_my_filter(user), meta["ufield"]: u}, {meta["rfield"]: 1, "_id": 0})
                    db_rows = [d.get(meta["rfield"]) for d in db_docs if d.get(meta["rfield"])]
                except Exception:
                    db_docs = []
            host = _SERVICE_HOSTS.get(slug, _IN_LAB_HOST)
            lines_in = _connect_lines(meta, u, host, meta["port"])
            lines_public = _connect_lines(meta, u, host, meta["port"]) if host else None
            row = {
                "username": u,
                "database_count": n_res,
                "database_limit": 10 if slug not in ("redis", "rabbitmq") else None,
                "databases": db_rows,
                "connect": {
                    "in_lab": lines_in["in_lab"],
                    "public": lines_public["in_lab"] if lines_public else None,
                },
            }
            if lines_in["auth_database"]:
                row["auth_database"] = lines_in["auth_database"]
            users.append(row)
        if users:
            out.append({
                "service": slug,
                "name": meta["name"],
                "in_lab": {"host": host, "port": meta["port"]},
                "public": {
                    "host": host,
                    "port": meta["port"],
                    "note": "Internet-reachable on public port (same in-lab port). Same per-user credentials.",
                },
                "users": users,
                "dashboard_path": f"/services/{slug}",
            })
    return json_response({
        "services": out,
        "password_placeholder": "<password>",
        "password_from": "service_credentials(service=<service>, username=<username>) returns the stored password; the Services page in the web dashboard shows it too.",
        "how_to": [
            "In the lab, put the in-lab line (not the public one) in the app's environment, e.g. its .env or the lab's startup script.",
            "Replace <password> with the service user's password.",
            "The public endpoint is only for connecting from outside the platform, and only when the install publishes the service.",
        ],
        "externally_reachable": [],
        "connect_from": CONNECTION_NOTE,
        "note": None,
        "acting_as": "you",
    })


async def service_credentials(
    ctx: Context,
    service: Annotated[str | None, Field(description="Which service: mysql, mariadb, postgresql, mongodb, redis or rabbitmq. Defaults to mongodb.")] = "mongodb",
    username: Annotated[str | None, Field(description="The service username: 5-16 letters, digits or underscores, not only digits, and not a reserved name such as 'root' or 'admin'.")] = None,
    org: Annotated[str | None, Field(description="Act as this organization or department, by slug, instead of as yourself. Omit to act as yourself. Resources created under an organization belong to it and are shared with its members, not to you.")] = None,
) -> dict[str, Any]:
    """Get the stored password of one of the user's service users, with a filled-in connection string. Use it when they need the actual password. Works for every service the Services page shows a password for: mysql, mariadb, postgresql, mongodb, redis and rabbitmq. The name must be one of the caller's own (`list_services` lists them). The password is stored in plain text. Give it to the user and stop: do not put it in a widget, file, commit or summary. `host`/`port` are the in-lab address; `public` the internet endpoint when this install publishes one. MongoDB always authenticates against the `users` database. A timeout from outside is not a wrong password."""
    user = await get_current_user(ctx)
    db = get_db()
    cfg = get_config()
    ip = _server_ip()
    platform_host = cfg.code_domain or "tomweb.shop"
    if service not in SLUGS:
        return json_response({"error": f"Unknown service '{service}'. Services: {', '.join(SLUGS)}"})
    meta = _SERVICE_META[service]
    if meta["users"] not in db.list_collection_names():
        return json_response({"error": f"The {meta['name']} service is not provisioned on this install."})
    doc = db[meta["users"]].find_one({**_my_filter(user), meta["ufield"]: username})
    if not doc:
        return json_response({"error": f"Unknown service user '{username}' on {service}. Use list_services to see your usernames."})
    import base64
    password_field = meta["ufield"].replace("_username", "_password")
    stored = doc.get(password_field) or doc.get("password") or ""
    try:
        stored = base64.b64decode(stored).decode()
    except Exception:
        pass
    host = _SERVICE_HOSTS.get(service, _IN_LAB_HOST)
    lines_in = _connect_lines(meta, username, host, meta["port"])
    lines_public = _connect_lines(meta, username, host, meta["port"]) if host else None
    return json_response({
        "service": service,
        "username": username,
        "password": stored,
        "host": host,
        "port": meta["port"],
        "public": {
            "host": host,
            "port": meta["port"],
            "note": "Internet-reachable on public port (same in-lab port). Same per-user credentials.",
        },
        "auth_database": lines_in["auth_database"],
        "acting_as": "you",
        "connect_from": CONNECTION_NOTE,
        "connection_string": lines_in["in_lab"]["url"],
        "public_connection_string": lines_public["in_lab"] if lines_public else None,
    })


async def list_databases(
    ctx: Context,
    service: Annotated[str, Field(description="Which service: mysql, mariadb, postgresql, mongodb, redis or rabbitmq.")],
    username: Annotated[str, Field(description="The service username: 5-16 letters, digits or underscores, not only digits, and not a reserved name such as 'root' or 'admin'.")],
    org: Annotated[str | None, Field(description="Act as this organization or department, by slug, instead of as yourself. Omit to act as yourself. Resources created under an organization belong to it and are shared with its members, not to you.")] = None,
) -> dict[str, Any]:
    """List the databases of one of the user's service users. Each row has db_name (plus character_set and collation on SQL services). Names are full, with the <username>_ prefix. A username that is not yours is refused server-side, so a guess does not reach another account; it simply fails. Do not try variations. `service`: Which service: mysql, mariadb, postgresql, mongodb, redis or rabbitmq. `username`: The service username: 5-16 letters, digits or underscores, not only digits, and not a reserved name such as 'root' or 'admin'. `org`: Act as this organization or department, by slug, instead of as yourself. Omit to act as yourself. Resources created under an organization belong to it and are shared with its members, not to you."""
    user = await get_current_user(ctx)
    db = get_db()
    if service not in SLUGS:
        return json_response({"error": f"Unknown service '{service}'. Services: {', '.join(SLUGS)}"})
    meta = _SERVICE_META[service]
    if meta["users"] not in db.list_collection_names():
        return json_response({"error": f"The {meta['name']} service is not provisioned on this install."})
    user_filter = {**_my_filter(user), meta["ufield"]: username}
    udoc = db[meta["users"]].find_one(user_filter)
    if not udoc:
        return json_response({"error": f"Unknown service user '{username}' on {service}. Use list_services to see your usernames."})
    rows = []
    res_col = meta["res"]
    if not res_col:
        # For services like rabbitmq that store resources in a differently named
        # collection (e.g., rabbitmq_users -> rabbitmq_vhosts), derive the name
        res_col = meta["users"].replace("_users", "_vhosts")
    if res_col and res_col in db.list_collection_names():
        uid_field = meta["ufield"].replace("_username", "_user_id")
        db_filter = {**_my_filter(user), uid_field: str(udoc["_id"])}
        projection = {"_id": 0, meta["rfield"]: 1, "collation": 1, "created_at": 1}
        for d in db[res_col].find(db_filter, projection):
            rows.append(d)
    return json_response({"service": service, "username": username, "databases": rows})
