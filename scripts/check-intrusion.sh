#!/bin/bash
# scripts/check-intrusion.sh — read-only, env-neutral intrusion sanity check.
#
# Reads VPS_CONTAINER from .env, runs every check against that container via
# docker exec. Prints findings only — never secrets (no passwords, private
# keys, or credential values). Safe to run on a live dev/prod container.
#
# Exit code: 0 = no findings, 1 = findings present (informational, not a
# definitive compromise verdict — review each flagged item manually).
set -u

cd "$(dirname "$0")/.."
[ -f .env ] || { echo "FATAL: no .env in $(pwd)"; exit 1; }
set -a; . ./.env; set +a

VPS_CONTAINER="${VPS_CONTAINER:?Set VPS_CONTAINER in .env}"

CTR="docker exec -i $VPS_CONTAINER"
FINDINGS=0

note() { echo "  [FINDING] $*"; FINDINGS=$((FINDINGS+1)); }
ok()   { echo "  [ok] $*"; }
hdr()  { echo ""; echo "== $1 =="; }

# ---------------------------------------------------------------------------
# 1. RabbitMQ users / permissions — flag any user other than admin, labs_web
# ---------------------------------------------------------------------------
hdr "RabbitMQ users (expect only admin + labs_web)"
# rabbitmqctl list_users prints a header "Listing users ..." then rows of
# "user<TAB>tags". Keep only real rows (those containing a tab).
USERS=$($CTR rabbitmqctl list_users 2>/dev/null | awk -F'\t' 'NF>=2{print $1}' | grep -v '^user$' || true)
for u in $USERS; do
    case "$u" in
        admin|labs_web) ok "user '$u' is expected" ;;
        *) note "unexpected RabbitMQ user: '$u'" ;;
    esac
done
[ -z "$USERS" ] && ok "no users listed"

hdr "RabbitMQ vhost permissions (/) — non-admin users"
# rows: user<TAB>configure<TAB>write<TAB>read ; skip the header row
PERMS=$($CTR rabbitmqctl list_permissions -p / 2>/dev/null | awk -F'\t' 'NF==4 && $1!="user"{print $1"\t"$2"\t"$3"\t"$4}' || true)
while IFS=$'\t' read -r user conf write read; do
    [ -z "$user" ] && continue
    case "$user" in
        admin) : ;; # admin is allowed full perms
        labs_web)
            # labs_web must be subscribe-only: no '*' or '#' in any regex,
            # write must not be '.*', read must not match topic wildcards.
            case "$conf$write$read" in
                *'*'*|*'#'*) note "labs_web vhost perm contains wildcard: conf=$conf write=$write read=$read" ;;
                *) ok "labs_web perms subscribe-only (conf=$conf write=$write read=$read)" ;;
            esac
            ;;
        *) note "unexpected user with vhost perms: $user (conf=$conf write=$write read=$read)" ;;
    esac
done <<< "$PERMS"

# ---------------------------------------------------------------------------
# 2. RabbitMQ topic permissions — read regexes must not allow '#' or '*'
#    as topic routing-key wildcards. A '*' or '#' inside [...] (e.g.
#    [^#*]) is a literal negated character class and is SAFE; only a bare
#    '#' or '*' (or one not inside brackets) is a topic wildcard.
# ---------------------------------------------------------------------------
hdr "RabbitMQ topic permissions (/) — read regexes must not match '#' or '*'"
TOPICS=$($CTR rabbitmqctl list_topic_permissions -p / 2>/dev/null | awk -F'\t' 'NF==4 && $1!="user"{print $1"\t"$2"\t"$3"\t"$4}' || true)
# Strip bracket expressions [...] so a literal '*' or '#' inside them is not
# mistaken for a topic wildcard.
strip_brackets() {
    awk '{
        s=$0; out=""; inb=0
        for(i=1;i<=length(s);i++){
            c=substr(s,i,1)
            if(c=="["){inb=1}
            else if(c=="]" && inb){inb=0; next}
            else if(!inb) out=out c
        }
        print out
    }'
}
while IFS=$'\t' read -r user exchange write read; do
    [ -z "$user" ] && continue
    read_nobra=$(echo "$read" | strip_brackets)
    case "$read_nobra" in
        *'*'*|*'#'*) note "user $user on exchange $exchange: topic READ regex allows wildcard after bracket-stripping: '$read' -> stripped='$read_nobra'" ;;
        *) ok "user $user on $exchange: read='$read' (no topic wildcard)" ;;
    esac
done <<< "$TOPICS"

# ---------------------------------------------------------------------------
# 2. Worker journal + runs: shell-metachar user values; labs_jobs_dlq count
# ---------------------------------------------------------------------------
hdr "Worker journal for shell-metachar user values"
META_CHARS=';|&$() <>'
JOURNAL=$($CTR journalctl -u labs-worker@1 --no-pager 2>/dev/null || true)
if [ -n "$JOURNAL" ]; then
    METACH_FOUND=0
    while IFS= read -r line; do
        for m in \; \` \& \$ \( \) " "; do
            # look for a "user=" field containing a metachar
            if echo "$line" | grep -qE "user=[^ ]*[$m]"; then
                note "journal line has user value with shell metachar: $(echo "$line" | cut -c1-160)"
                METACH_FOUND=1
                break 2
            fi
        done
    done <<< "$JOURNAL"
    [ "$METACH_FOUND" -eq 0 ] && ok "no shell-metachar user values in labs-worker journal"
else
    ok "labs-worker journal not available (not systemd or no journal)"
fi

hdr "Per-run log files for shell-metachar user values"
RUNS=$($CTR bash -c 'ls /var/log/labsctl/runs/*.log 2>/dev/null' || true)
if [ -n "$RUNS" ]; then
    METACH_FOUND=0
    for f in $RUNS; do
        while IFS= read -r line; do
            for m in \; \` \& \$ \( \) " "; do
                if echo "$line" | grep -qE "user=[^ ]*[$m]"; then
                    note "run file $(basename "$f"): user value with shell metachar: $(echo "$line" | cut -c1-160)"
                    METACH_FOUND=1
                    break 2
                fi
            done
        done < <($CTR bash -c "cat '$f'" 2>/dev/null || true)
    done
    [ "$METACH_FOUND" -eq 0 ] && ok "no shell-metachar user values in per-run logs"
else
    ok "no per-run log files in /var/log/labsctl/runs"
fi

hdr "labs_jobs_dlq message count"
DLQ=$($CTR rabbitmqctl list_queues name messages 2>/dev/null | awk '$1=="labs_jobs_dlq"{print $2}' || true)
if [ -z "$DLQ" ]; then
    ok "labs_jobs_dlq queue not present (0 messages)"
else
    if [ "$DLQ" -gt 0 ] 2>/dev/null; then
        note "labs_jobs_dlq has $DLQ message(s) — rejected jobs awaiting inspection"
    else
        ok "labs_jobs_dlq has 0 messages"
    fi
fi

# ---------------------------------------------------------------------------
# 3. SSH authorized_keys, root crontab, /etc/cron.d, /etc/sudoers.d
# ---------------------------------------------------------------------------
hdr "/root/.ssh/authorized_keys (line count + fingerprints, no keys printed)"
AUTH_KEYS=$($CTR bash -c 'wc -l < /root/.ssh/authorized_keys 2>/dev/null || echo 0' || echo 0)
if [ "$AUTH_KEYS" -gt 0 ] 2>/dev/null; then
    note "/root/.ssh/authorized_keys has $AUTH_KEYS line(s) — review each key"
    $CTR bash -c 'awk "{print NR": "$0}" /root/.ssh/authorized_keys 2>/dev/null | cut -c1-120' | while IFS= read -r ln; do
        echo "    $ln"
    done
    # Fingerprints (public key only, never private)
    $CTR bash -c 'awk "{print $2}" /root/.ssh/authorized_keys 2>/dev/null | while read b64; do [ -n "$b64" ] && echo "$b64" | base64 -d 2>/dev/null | ssh-keygen -lf - 2>/dev/null || true; done' | while IFS= read -r fp; do echo "    fingerprint: $fp"; done
else
    ok "/root/.ssh/authorized_keys is empty or absent"
fi

hdr "root crontab"
ROOT_CRON=$($CTR bash -c 'crontab -l 2>/dev/null' || true)
if [ -n "$ROOT_CRON" ]; then
    note "root crontab is non-empty — review each entry"
    echo "$ROOT_CRON" | while IFS= read -r ln; do echo "    $ln"; done
else
    ok "root crontab empty"
fi

hdr "/etc/cron.d"
CROND=$($CTR bash -c 'ls -1 /etc/cron.d 2>/dev/null' || true)
if [ -n "$CROND" ]; then
    note "/etc/cron.d contains entries — review each"
    echo "$CROND" | while IFS= read -r f; do echo "    $f"; done
else
    ok "/etc/cron.d empty"
fi

hdr "/etc/sudoers.d (with mtimes)"
SUDOD=$($CTR bash -c 'ls -1 --time-style=+%Y-%m-%d /etc/sudoers.d 2>/dev/null' || true)
if [ -n "$SUDOD" ]; then
    note "/etc/sudoers.d contains entries — review each"
    echo "$SUDOD" | while IFS= read -r ln; do echo "    $ln"; done
else
    ok "/etc/sudoers.d empty"
fi

# ---------------------------------------------------------------------------
# 4. Files changed in last 30 days in /usr/local/bin and /etc/systemd/system
# ---------------------------------------------------------------------------
hdr "Files changed in last 30 days — /usr/local/bin"
NEWBIN=$($CTR bash -c 'find /usr/local/bin -type f -mtime -30 2>/dev/null' || true)
if [ -n "$NEWBIN" ]; then
    note "recently changed files in /usr/local/bin"
    echo "$NEWBIN" | while IFS= read -r f; do echo "    $f"; done
else
    ok "no recent changes in /usr/local/bin"
fi

hdr "Files changed in last 30 days — /etc/systemd/system"
NEWSYS=$($CTR bash -c 'find /etc/systemd/system -type f -mtime -30 2>/dev/null' || true)
if [ -n "$NEWSYS" ]; then
    note "recently changed files in /etc/systemd/system"
    echo "$NEWSYS" | while IFS= read -r f; do echo "    $f"; done
else
    ok "no recent changes in /etc/systemd/system"
fi

# ---------------------------------------------------------------------------
# 5. docker ps -a: image, created, privileged, host mounts; flag risky ones
# ---------------------------------------------------------------------------
hdr "docker ps -a (privileged containers or '/' host mounts)"
CONTAINERS=$($CTR bash -c 'docker ps -a --format "{{.ID}}|{{.Image}}|{{.CreatedAt}}|{{.Privileged}}|{{.Mounts}}" 2>/dev/null' || true)
if [ -n "$CONTAINERS" ]; then
    echo "$CONTAINERS" | while IFS='|' read -r cid image created priv mounts; do
        [ -z "$cid" ] && continue
        risky=""
        case "$priv" in
            true) risky="$risky PRIVILEGED" ;;
        esac
        case "$mounts" in
            *"/:") risky="$risky ROOT_MOUNT" ;;
        esac
        if [ -n "$risky" ]; then
            note "container $cid ($image, created $created): $risky"
            echo "    mounts: $mounts"
        else
            ok "container $cid ($image): no privilege/root-mount flags"
        fi
    done
else
    ok "no containers listed"
fi

echo ""
echo "== check-intrusion.sh complete: $FINDINGS finding(s) =="
[ "$FINDINGS" -eq 0 ] && exit 0 || exit 1
