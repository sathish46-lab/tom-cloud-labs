<?php
// ============================================================
// PASTE THIS BLOCK INTO src/utils/common.php  (no second <?php tag
// needed if you paste below existing code).
// Required by: reset.php, signin.php, signup.php
// ============================================================

/**
 * Read a POST field as a string with a max length.
 * Returns null if missing, not a string (e.g. email[$ne]=x arrays), or too long.
 */
if (!function_exists('post_str')) {
    function post_str(string $key, int $max = 255): ?string {
        $v = $_POST[$key] ?? null;
        return (is_string($v) && strlen($v) <= $max) ? $v : null;
    }
}

/**
 * Only allow same-site relative paths. Blocks //evil.com, /\evil.com,
 * absolute URLs, control chars (header injection).
 */
if (!function_exists('safe_redirect_target')) {
    function safe_redirect_target($raw, string $default = '/home'): string {
        if (!is_string($raw) || $raw === '' || strlen($raw) > 512) return $default;
    if ($raw[0] !== '/' || str_starts_with($raw, '//')) return $default;
    if (str_contains($raw, '\\') || preg_match('/[\x00-\x1F\x7F]/', $raw)) return $default;

    // Reject URL-encoded variants that decode to an unsafe target.
    $decoded = rawurldecode($raw);
    if ($decoded === '' || $decoded[0] !== '/' || str_starts_with($decoded, '//')
        || str_contains($decoded, '\\') || preg_match('/[\x00-\x1F\x7F]/', $decoded)) {
        return $default;
    }
    return $raw;
    }
}

/**
 * One password policy for signup + reset + change-password.
 * Returns an error message, or null if the password is acceptable.
 * 72 = bcrypt's real limit (anything longer is silently ignored).
 */
if (!function_exists('validate_password_strength')) {
    function validate_password_strength(string $p): ?string {
        if (strlen($p) > 72) return 'Password must be at most 72 characters.';
        $need = [];
        if (strlen($p) < 8)                $need[] = 'at least 8 characters';
        if (!preg_match('/[A-Za-z]/', $p)) $need[] = 'at least one letter';
        if (!preg_match('/[0-9]/', $p))    $need[] = 'at least one number';
        return $need ? 'Password must contain ' . implode(', ', $need) . '.' : null;
    }
}

/**
 * Google OIDC metadata, cached for 1 hour (APCu if installed) so a slow
 * Google never slows down or breaks your login page.
 */
if (!function_exists('cached_google_metadata')) {
    function cached_google_metadata() {
        $key = 'google_oidc_metadata';
        if (function_exists('apcu_fetch')) {
            $hit = apcu_fetch($key, $ok);
            if ($ok) return $hit;
        }
        $m = http(get_config('google_oauth')['metadata_url']);
        if ($m && function_exists('apcu_store')) apcu_store($key, $m, 3600);
        return $m;
    }
}

// ------------------------------------------------------------------
// Existing helpers retained (used by many API files across the app).
// ------------------------------------------------------------------

if (!function_exists('purify_array')) {
    function purify_array($obj) {
        return json_decode(json_encode($obj), true);
    }
}

if (!function_exists('base64_urlencode')) {
    function base64_urlencode($string) {
        return rtrim(strtr(base64_encode($string), '+/', '-_'), '=');
    }
}

if (!function_exists('http')) {
    function http($url, $params = []) {
        if (!function_exists('curl_init')) {
            error_log('CRITICAL: cURL extension is not installed.');
            return (object)['error' => 'cURL missing'];
        }

        $ch = curl_init($url);
        curl_setopt($ch, CURLOPT_RETURNTRANSFER, true);
        if ($params) {
            curl_setopt($ch, CURLOPT_POST, true);
            curl_setopt($ch, CURLOPT_POSTFIELDS, http_build_query($params));
        }
        $response = curl_exec($ch);
        curl_close($ch);
        return json_decode($response);
    }
}

if (!function_exists('api_json')) {
    function api_json(array $payload, int $status = 200): void {
        http_response_code($status);
        header('Content-Type: application/json; charset=utf-8');
        echo json_encode($payload, JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE);
        exit;
    }
}

if (!function_exists('api_error')) {
    function api_error(string $message, int $status = 400, array $extra = []): void {
        api_json(array_merge(['status' => 'error', 'error' => $message], $extra), $status);
    }
}

if (!function_exists('is_https_request')) {
    /**
     * Detect whether the original browser connection was HTTPS, even when
     * terminated by a reverse proxy / load balancer (Cloudflare, etc.).
     * Mirrors the detection used for the session Secure flag in load.php.
     */
    function is_https_request(): bool {
        return (isset($_SERVER['HTTPS']) && $_SERVER['HTTPS'] === 'on')
            || (isset($_SERVER['HTTP_X_FORWARDED_PROTO']) && $_SERVER['HTTP_X_FORWARDED_PROTO'] === 'https')
            || (isset($_SERVER['REQUEST_SCHEME']) && $_SERVER['REQUEST_SCHEME'] === 'https')
            || (isset($_SERVER['HTTP_CF_CONNECTING_IP']));
    }
}
