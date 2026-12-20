#!/bin/bash
# tests/route_smoke.sh - Smoke tests for HTTP routing
# Reads routes.txt (one per line: METHOD PATH EXPECTED_STATUS_REGEX)
# Runs curl with -H "Host: dev.tomweb.in" against http://127.0.0.1:8083
# Prints PASS/FAIL per line, exits non-zero on any FAIL.

set -euo pipefail

BASE_URL="http://127.0.0.1:8083"
ROUTES_FILE="${1:-tests/routes.txt}"

if [[ ! -f "$ROUTES_FILE" ]]; then
    echo "ERROR: Routes file not found: $ROUTES_FILE"
    exit 1
fi

pass=0
fail=0

while IFS= read -r line || [[ -n "$line" ]]; do
    # Skip empty lines and comments
    [[ -z "$line" || "$line" == \#* ]] && continue

    method=$(echo "$line" | awk '{print $1}')
    path=$(echo "$line" | awk '{print $2}')
    expected_regex=$(echo "$line" | awk '{print $3}')

    code=$(curl -s -o /dev/null -w "%{http_code}" \
        -H "Host: dev.tomweb.in" \
        "${BASE_URL}${path}" 2>/dev/null || echo "000")

    if [[ "$code" =~ $expected_regex ]]; then
        printf "PASS  %-50s %s -> %s (expected %s)\n" "$method" "$path" "$code" "$expected_regex"
        pass=$((pass + 1))
    else
        printf "FAIL  %-50s %s -> %s (expected %s)\n" "$method" "$path" "$code" "$expected_regex"
        fail=$((fail + 1))
    fi
done < "$ROUTES_FILE"

echo ""
echo "RESULTS: $pass passed, $fail failed"

if [ "$fail" -gt 0 ]; then
    exit 1
fi
exit 0