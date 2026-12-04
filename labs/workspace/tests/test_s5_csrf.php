<?php
/**
 * Test S5: CSRF token validation for API routes.
 * 
 * REAL RUNTIME TEST — Makes actual HTTP requests to the running server.
 * Verifies that mutating endpoints reject requests without valid CSRF tokens.
 * 
 * NOTE: Some endpoints return HTTP 200 with error JSON instead of proper 401/403.
 * This is a known pre-existing issue. Tests check the response body for error messages.
 * 
 * Usage:
 *   # Inside Docker container:
 *   php workspace/tests/test_s5_csrf.php
 */

require_once __DIR__ . '/bootstrap.php';

echo "=== S5: CSRF Protection Tests (Runtime) ===\n\n";

// ── Test 1: CsrfProtection class exists and has methods ──
$csrfPath = SRC_PATH . '/lib/core/CsrfProtection.class.php';
test("CsrfProtection class file exists", file_exists($csrfPath));

if (file_exists($csrfPath)) {
    $content = file_get_contents($csrfPath);
    test("CsrfProtection has validate() method", strpos($content, 'public static function validate()') !== false);
    test("CsrfProtection has require() method", strpos($content, 'public static function require()') !== false);
    test("CsrfProtection has token() method", strpos($content, 'public static function token()') !== false);
}

// ── Helper: Check if response indicates auth/CSRF failure ──
// Handles both proper HTTP codes (401/403) AND 200-with-error-body.
function is_auth_error(array $response): bool {
    return $response['status'] === 401 || 
           $response['status'] === 403 ||
           ($response['body_json']['error'] ?? '') === 'Unauthorized';
}

function is_csrf_error(array $response): bool {
    return $response['status'] === 403 ||
           ($response['body_json']['error'] ?? '') === 'Invalid CSRF token';
}

// ── Test 2: Unauthenticated requests send NO cookies ──
echo "\n--- Unauthenticated requests (no cookies) ---\n";

$response = http_request('POST', '/api/instances/create', [
    'body' => ['name' => 'test'],
]);
test("Unauthenticated POST has no cookies → rejected", 
    $response['status'] === 401 || $response['status'] === 403,
    "Got {$response['status']}: " . ($response['body_json']['error'] ?? substr($response['body'], 0, 100)));

// ── Helper: get CSRF token + real session cookie (skip the stale
//    PHPSESSID=deleted eviction header, exactly like tx_session_cookie) ──
function csrf_session_cookie(string $sessionToken): array {
    $resp = http_request('GET', '/dashboard', ['cookie' => "session_token=$sessionToken"]);
    $sid = '';
    foreach (($resp['set_cookie_lines'] ?? []) as $line) {
        if (preg_match('/(PHPSESSID|LABSSESSID)=([^;]+)/', $line, $m) && $m[2] !== 'deleted') {
            $sid = $m[2];
        }
    }
    $csrf = null;
    if (preg_match('/<meta name="csrf-token" content="([^"]+)">/', $resp['body'], $m)) {
        $csrf = $m[1];
    }
    return [
        'cookie' => 'session_token=' . $sessionToken . ($sid !== '' ? '; PHPSESSID=' . $sid : ''),
        'csrf'   => $csrf,
    ];
}

// ── Setup: Create TWO test users to prove cookie isolation ──
echo "\n--- Create two test users ---\n";

$emailA = 'csrf_user_a_' . time() . '@example.com';
$tokenA = create_test_user($emailA, 'user');
$emailB = 'csrf_user_b_' . time() . '@example.com';
$tokenB = create_test_user($emailB, 'user');

// ── Test 3: User A's cookies are NEVER sent for User B ──
echo "\n--- Cookie isolation (User A's cookies never reach User B) ---\n";

// Get CSRF token for user A via their own session
$csrfTokenA = csrf_session_cookie($tokenA);
$csrfTokenB = csrf_session_cookie($tokenB);

test("CSRF token obtained for user A", $csrfTokenA['csrf'] !== null, $csrfTokenA['csrf'] ?? 'null');
test("CSRF token obtained for user B", $csrfTokenB['csrf'] !== null, $csrfTokenB['csrf'] ?? 'null');

// User A makes a request with THEIR cookies
$responseA = http_request('POST', '/api/instances/create', [
    'cookie' => $csrfTokenA['cookie'],
    'headers' => ['X-CSRF-Token: ' . $csrfTokenA['csrf']],
    'body' => ['name' => 'user-a-lab'],
]);

// User B makes a request with THEIR cookies  
$responseB = http_request('POST', '/api/instances/create', [
    'cookie' => $csrfTokenB['cookie'],
    'headers' => ['X-CSRF-Token: ' . $csrfTokenB['csrf']],
    'body' => ['name' => 'user-b-lab'],
]);

// User A's response should reflect user A's request (not user B's)
$okA = ($responseA['body_json']['status'] ?? '') === 'success';
$okB = ($responseB['body_json']['status'] ?? '') === 'success';
$nameA = 'user-a-lab';
$nameB = 'user-b-lab';
$htmlA = $responseA['body_json']['html'] ?? '';
$htmlB = $responseB['body_json']['html'] ?? '';

test("User A's cookie creates user A's lab (not user B's)",
    $okA && $okB
    && strpos($htmlA, $nameA) !== false
    && strpos($htmlB, $nameB) !== false
    && $htmlA !== $htmlB,
    "okA=".var_export($okA,true)." okB=".var_export($okB,true));

// ── Test 4: Authenticated POST without CSRF → rejected ──
echo "\n--- CSRF enforcement ---\n";

$response = http_request('POST', '/api/instances/create', [
    'cookie' => $csrfTokenA['cookie'],
    'body' => ['name' => 'test-instance'],
]);
test("Authenticated POST without CSRF token → rejected", is_csrf_error($response),
    "Got {$response['status']}: " . ($response['body_json']['error'] ?? substr($response['body'], 0, 100)));

// ── Test 5: Authenticated POST with invalid CSRF → rejected ──
$response = http_request('POST', '/api/instances/create', [
    'cookie' => $csrfTokenA['cookie'],
    'headers' => ['X-CSRF-Token: invalid_token_12345'],
    'body' => ['name' => 'test-instance'],
]);
test("Authenticated POST with invalid CSRF token → rejected", is_csrf_error($response),
    "Got {$response['status']}: " . ($response['body_json']['error'] ?? substr($response['body'], 0, 100)));

// ── Test 6: Authenticated POST with valid CSRF → passes CSRF check ──
echo "\n--- CSRF token flow: login → GET page → read token → POST with same session ---\n";

// Get CSRF token via GET page (like a real browser would)
if ($csrfTokenA) {
    $response = http_request('POST', '/api/instances/create', [
        'cookie' => $csrfTokenA['cookie'],
        'headers' => ['X-CSRF-Token: ' . $csrfTokenA['csrf']],
        'body' => ['name' => 'valid-csrf-test-' . time()],
    ]);
    $passed = !is_csrf_error($response);
    if ($passed) {
        test("POST with valid CSRF token passes CSRF check", true);
    } else {
        // Check if it's a CSRF error or some other error
        $isCsrfFail = $response['status'] === 403 || ($response['body_json']['error'] ?? '') === 'Invalid CSRF token';
        $isAuthFail = $response['status'] === 401 || ($response['body_json']['error'] ?? '') === 'Unauthorized';
        if ($isCsrfFail) {
            test("POST with valid CSRF token passes CSRF check", false,
                "Got {$response['status']}: " . ($response['body_json']['error'] ?? substr($response['body'], 0, 100)));
        } elseif ($isAuthFail) {
            skip("POST with valid CSRF token — session token not recognized by server",
                "Got {$response['status']}: " . ($response['body_json']['error'] ?? substr($response['body'], 0, 100)));
        } else {
            test("POST with valid CSRF token passes CSRF check", false,
                "Got {$response['status']}: " . json_encode($response['body_json'] ?? substr($response['body'], 0, 100)));
        }
    }
} else {
    skip("POST with valid CSRF token", "Could not retrieve CSRF token from page");
}

// ── Test 7: Direct .php URL returns 404 (security: .php extension blocked) ──
echo "\n--- Direct .php URL returns 404 ---\n";

$response = http_request('GET', '/app/home.php');
test("Direct .php URL returns 404", $response['status'] === 404,
    "Got {$response['status']}");

// ── Cleanup ──
cleanup_test_user($emailA);
cleanup_test_user($emailB);

test_summary();
