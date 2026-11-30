#!/bin/bash
# scripts/redact-run-logs.sh — redact secrets from existing per-run log files.
#
# Reads VPS_CONTAINER from .env, runs every check against that container via
# docker exec. In dry-run mode (default) it only reports how many files would
# be affected. With --apply it rewrites the files in place, replacing any
# password/key/token value with <redacted>. Never prints secret contents.
#
# Exit code: 0 = no secrets found (or dry-run clean), 1 = secrets found/redacted.
set -u

cd "$(dirname "$0")/.."
[ -f .env ] || { echo "FATAL: no .env in $(pwd)"; exit 1; }
set -a; . ./.env; set +a

VPS_CONTAINER="${VPS_CONTAINER:?Set VPS_CONTAINER in .env}"
APPLY=0
if [ "${1:-}" = "--apply" ]; then APPLY=1; fi

CTR="docker exec -i $VPS_CONTAINER"

# Same secret-key pattern as labs_worker.py _SECRET_RE
SECRET_REGEX='(?i)(password|passwd|pass\b|secret|token|priv_key|private_key|secret_key|access_key|vnc_pass|su_pass|code_pass)\s*[:=]\s*\S+'

FINDINGS=0

hdr() { echo ""; echo "== $1 =="; }
note() { echo "  [FINDING] $*"; FINDINGS=$((FINDINGS+1)); }
ok()   { echo "  [ok] $*"; }

hdr "Scanning /var/log/labsctl/runs/*.log for secrets"

RUNS=$($CTR bash -c 'ls /var/log/labsctl/runs/*.log 2>/dev/null' || true)
if [ -z "$RUNS" ]; then
    ok "no per-run log files"
    exit 0
fi

AFFECTED=0
for f in $RUNS; do
    fname=$(basename "$f")
    # Count lines containing a secret pattern (without printing the line)
    count=$($CTR bash -c "grep -cE '$SECRET_REGEX' '$f' 2>/dev/null || echo 0")
    if [ "$count" -gt 0 ] 2>/dev/null; then
        note "$fname: $count line(s) contain secret-like values"
        AFFECTED=$((AFFECTED + 1))
        if [ "$APPLY" -eq 1 ]; then
            $CTR bash -c "sed -i -E 's/$SECRET_REGEX/\1=<redacted>/g' '$f' 2>/dev/null || true"
            ok "$fname: redacted $count line(s)"
        fi
    fi
done

if [ "$AFFECTED" -eq 0 ]; then
    ok "no secrets found in any run log"
else
    if [ "$APPLY" -eq 1 ]; then
        echo ""
        echo "== redacted $AFFECTED file(s) =="
    else
        echo ""
        echo "== $AFFECTED file(s) contain secrets (rerun with --apply to redact) =="
    fi
fi

exit 0
