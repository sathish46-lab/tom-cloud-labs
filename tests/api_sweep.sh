#!/bin/bash
# tests/api_sweep.sh - Sweep all API endpoints to check for regressions
#
# Usage:
#   TEST_USER_EMAIL=user@example.com TEST_USER_PASSWORD=secret \
#       bash tests/api_sweep.sh
#
# Reads API endpoints from src/api/*/*.php, skips destructive endpoints
# (delete|remove|trash|destroy|logout|restore|permanent|disable|revoke|reset|
# add|create|upload|send|fork|deploy|save|update|write|rename|clear|release|reserve),
# sends GET only to remaining endpoints with session cookies,
# flags responses containing: method_not_found, method_not_callable,
# endpoint_not_callable, invalid_endpoint, "Fatal error", "Warning:", or HTML.
# 401/403 on an authenticated call counts as FAIL.
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8083}"
TEST_USER_EMAIL="${TEST_USER_EMAIL:-}"
TEST_USER_PASSWORD="${TEST_USER_PASSWORD:-}"
COOKIE_JAR="$(mktemp)"
trap 'rm -f "$COOKIE_JAR"' EXIT

pass=0
fail=0
skipped=0

log() {
  printf "%-60s | %-6s | %s\n" "$1" "$2" "$3"
}

# --- Login helper -----------------------------------------------------------
login() {
  if [[ -z "$TEST_USER_EMAIL" || -z "$TEST_USER_PASSWORD" ]]; then
    echo "ERROR: TEST_USER_EMAIL and TEST_USER_PASSWORD env vars required"
    exit 1
  fi

  local resp
  resp=$(curl -s -c "$COOKIE_JAR" -b "$COOKIE_JAR" \
    -H "Host: dev.tomweb.in" \
    -d "email=$TEST_USER_EMAIL&password=$TEST_USER_PASSWORD" \
    "${BASE_URL}/api/auth/signin?namespace=auth" 2>/dev/null || true)

  local code
  code=$(echo "$resp" | head -1 | awk '{print $2}')
  if [ "$code" != "200" ]; then
    echo "ERROR: Could not log in as $TEST_USER_EMAIL (HTTP $code)"
    echo "  Body: $resp"
    return 1
  fi
  return 0
}

# --- Try endpoint -----------------------------------------------------------
try() {
  local label="$1" method="$2" url="$3" data="${4:-}"
  local code body
  code=$(curl -s -o /tmp/asm_body -w "%{http_code}" \
    -b "$COOKIE_JAR" -c "$COOKIE_JAR" \
    -X "$method" \
    -H "Host: dev.tomweb.in" \
    ${data:+-d "$data"} \
    "${BASE_URL}${url}" 2>/dev/null || echo "000")
  body=$(head -c 80 /tmp/asm_body 2>/dev/null | tr -d '\n' | sed 's/\"/\\\\\"/g')

  local status="PASS"
  if [ "$code" = "000" ]; then
    status="FAIL"
  elif echo "$body" | grep -qiE 'method_not_found|method_not_callable|endpoint_not_callable|Undefined|Fatal error|Warning:'; then
    status="FAIL"
  elif echo "$body" | grep -qi '<!DOCTYPE\|<html>\|<head>\|<body>'; then
    status="FAIL"
  elif [ "$code" = "401" ] || [ "$code" = "403" ]; then
    status="FAIL"
  elif [ "$code" = "404" ] && echo "$body" | grep -q '^{'; then
    status="PASS"
  elif [ "$code" = "400" ] || [ "$code" = "422" ]; then
    status="PASS"
  elif [ "$code" = "200" ] || [ "$code" = "201" ]; then status="PASS"
  elif [ "$code" = "302" ] || [ "$code" = "301" ]; then status="PASS"
  else status="FAIL"
  fi

  if [ "$status" = "PASS" ]; then pass=$((pass+1)); else fail=$((fail+1)); fi
  printf "%-55s | %-6s | %s\n" "$label" "$code" "$body"
}

echo "=============================================="
echo "API Sweep Test"
echo "BASE_URL: ${BASE_URL}"
echo "=============================================="
echo ""

# --- Login first ------------------------------------------------------------
if ! login; then
  echo "ERROR: Could not log in as $TEST_USER_EMAIL"
  exit 1
fi
echo "Logged in as $TEST_USER_EMAIL"
echo ""

# --- Build endpoint list from filesystem ------------------------------------
echo "Scanning filesystem for API endpoints..."
while IFS= read -r -d '' f; do
  rel="${f#labs/htdocs/src/api/}"
  ns=$(echo "$rel" | cut -d/ -f1)
  ep=$(echo "$rel" | cut -d/ -f2 | sed 's/\.php$//')

  # Skip destructive endpoints
  if echo "$ep" | grep -qiE 'delete|remove|trash|destroy|logout|restore|permanent|disable|revoke|reset|add|create|upload|send|fork|deploy|save|update|write|rename|clear|release|reserve'; then
    echo "SKIP: $ns/$ep (destructive endpoint)"
    skipped=$((skipped+1))
    continue
  fi

  try "GET /api/$ns/$ep" GET "/api/$ns/$ep"
done < <(find labs/htdocs/src/api -name '*.php' -type f -print0 | sort -z)

echo ""
echo "=============================================="
echo "RESULTS: $pass passed, $fail failed, $skipped skipped"
echo "=============================================="

exit $fail