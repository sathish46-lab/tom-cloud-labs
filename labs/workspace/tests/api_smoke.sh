#!/usr/bin/env bash
# api_smoke.sh — smoke test every API endpoint + key page routes
# Usage: BASE_URL=http://localhost:80 ./tests/api_smoke.sh
#        BASE_URL=http://localhost:80 TEST_USER=testuser TEST_PASS=pass ./tests/api_smoke.sh

set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:80}"
TEST_USER="${TEST_USER:-}"
TEST_PASS="${TEST_PASS:-}"
COOKIE_JAR="$(mktemp)"
trap 'rm -f "$COOKIE_JAR"' EXIT

pass=0
fail=0
results=()

log() {
  printf "%-60s | %-6s | %s\n" "$1" "$2" "$3"
}

try() {
  local label="$1" method="$2" url="$3" data="${4:-}" expected="${5:-}"
  local code body
  code=$(curl -s -o /tmp/api_smoke_body -w "%{http_code}" \
    -b "$COOKIE_JAR" -c "$COOKIE_JAR" \
    -X "$method" \
    -H "Host: dev.tomweb.in" \
    ${data:+-d "$data"} \
    "${BASE_URL}${url}" 2>/dev/null || echo "000")
  body=$(head -c 80 /tmp/api_smoke_body 2>/dev/null | tr -d '\n' | sed 's/"/\\"/g')

  if [ "$code" = "000" ]; then
    results+=("FAIL|${label}|${method}|${url}|000|connection refused")
    fail=$((fail + 1))
    log "${label}" "000" "connection refused"
    return
  fi

  # Check if body looks like JSON
  local is_json=0
  if echo "$body" | grep -q '^{' 2>/dev/null; then
    is_json=1
  fi

  # PASS criteria:
  # - JSON response (or intended non-JSON format)
  # - Not an error message we know is bad
  # - Not HTML error page
  local status="PASS"
  if echo "$body" | grep -qiE 'method_not_found|method_not_callable|endpoint_not_callable|Undefined|Fatal error|Warning:'; then
    status="FAIL"
  elif echo "$body" | grep -qi '<!DOCTYPE\|<html\|<head>\|<body>'; then
    status="FAIL"   # HTML error page instead of JSON
  elif [ "$code" = "401" ] || [ "$code" = "403" ]; then
    status="PASS"   # auth required — routed OK
  elif [ "$code" = "404" ] && [ "$is_json" = "1" ]; then
    status="PASS"   # JSON 404 is fine (endpoint genuinely not found)
  elif [ "$code" = "400" ] || [ "$code" = "422" ]; then
    status="PASS"   # client error but valid JSON response
  elif [ "$code" = "200" ] || [ "$code" = "201" ]; then
    status="PASS"
  elif [ "$code" = "302" ] || [ "$code" = "301" ]; then
    status="PASS"   # redirect
  else
    status="FAIL"
  fi

  results+=("${status}|${label}|${method}|${url}|${code}|${body}")
  if [ "$status" = "PASS" ]; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1))
  fi
  log "${label}" "${code}" "${body}"
}

echo "=============================================="
echo "API Smoke Test"
echo "BASE_URL: ${BASE_URL}"
echo "=============================================="
echo ""

# --------------------------------------------------
# First, discover every /api/ns/endpoint URL from JS
# --------------------------------------------------
echo "[*] Discovering API URLs from JS..."
MISS=0
OK=0
while IFS= read -r u; do
  [ -z "$u" ] && continue
  ns=$(echo "$u" | cut -d/ -f3)
  ep=$(echo "$u" | cut -d/ -f4 | tr 'A-Z' 'a-z' | sed 's/\.php$//')
  f="labs/htdocs/src/api/${ns}/${ep}.php"
  if [ -f "$f" ]; then
    OK=$((OK + 1))
  else
    MISS=$((MISS + 1))
    echo "MISS: ${u} (expected file: $f)"
  fi
done < <(grep -rhoE "/api/[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+" ../workspace/js app 2>/dev/null | sed 's/\.php$//' | sort -u)

echo ""
echo "Files OK: ${OK}, Files MISSING: ${MISS}"
echo ""

# --------------------------------------------------
# Live endpoint tests
# --------------------------------------------------
echo "[*] Live endpoint tests..."
echo ""

# Public API endpoints (no auth needed)
try "GET /api/system/health_check" GET "/api/system/health_check"
try "GET /api/auth/resend_verification" GET "/api/auth/resend_verification?email=test@example.com"
try "GET /api/vpn/stats" GET "/api/vpn/stats"
try "GET /api/news/categories" GET "/api/news/categories"

# Auth-required API endpoints (expect 401/403 if no session)
try "GET /api/account/settings" GET "/api/account/settings"
try "POST /api/auth/verify_login_2fa" POST "/api/auth/verify_login_2fa" "otp=123456"

# Page routes (should be 200 or 302, not 404)
echo ""
echo "[*] Page route tests..."
try "GET /signin" GET "/signin"
try "GET /signup" GET "/signup"
try "GET /home" GET "/home"
try "GET /dashboard" GET "/dashboard"
try "GET /labs/dashboard/<hash>" GET "/labs/dashboard/00000000000000000000000000000000"

# Blocked paths (should be 403/404)
echo ""
echo "[*] Blocked path tests (expect 403/404)..."
try "GET /src/x" GET "/src/x"
try "GET /.env" GET "/.env"
try "GET /env.json" GET "/env.json"
try "GET /foo.php" GET "/foo.php"

echo ""
echo "=============================================="
echo "RESULTS: ${pass} passed, ${fail} failed"
echo "=============================================="

exit $fail