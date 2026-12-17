<?php
/**
 * Global & Action-Specific Request Rate Limiter
 *
 * Fixes vs. the old version:
 *  - Auth actions are limited per IP *and* per account (before: only per e-mail,
 *    so password-spraying / signup-mail-bombing with fresh e-mails was unlimited).
 *  - Counters are incremented under flock (before: read-then-write race let
 *    parallel bursts slip past the limit).
 *  - URL is decoded + slash-collapsed before matching (before: /%73ignin skipped the rule).
 *  - CF-Connecting-IP / X-Forwarded-For are only believed when the TCP peer is our own
 *    proxy (private/loopback). IPv6 is bucketed per /64.
 *  - Old bucket files are swept (before: every new e-mail/IP created a file forever).
 *  - Global limiter no longer keys on the posted e-mail.
 */

// ----------------------------------------------------------------------
// Helpers
// ----------------------------------------------------------------------

function rl_hash(string $s): string
{
    return substr(hash('sha256', $s), 0, 32);
}

function rl_is_private_ip(string $ip): bool
{
    return filter_var(
        $ip,
        FILTER_VALIDATE_IP,
        FILTER_FLAG_NO_PRIV_RANGE | FILTER_FLAG_NO_RES_RANGE,
    ) === false;
}

/** Real client IP. Forwarding headers are trusted only from a private/loopback peer. */
function rl_client_ip(): string
{
    $remote = (string) ($_SERVER['REMOTE_ADDR'] ?? '');
    $ip = $remote;

    if ($remote !== '' && rl_is_private_ip($remote)) {
        $cf = (string) ($_SERVER['HTTP_CF_CONNECTING_IP'] ?? '');
        if ($cf !== '' && filter_var($cf, FILTER_VALIDATE_IP)) {
            $ip = $cf;
        } elseif (!empty($_SERVER['HTTP_X_FORWARDED_FOR'])) {
            $parts = array_map(
                'trim',
                explode(',', (string) $_SERVER['HTTP_X_FORWARDED_FOR']),
            );
            $last = end($parts); // rightmost = added by our own proxy
            if ($last !== false && filter_var($last, FILTER_VALIDATE_IP)) {
                $ip = $last;
            }
        }
    }

    if ($ip === '') {
        return 'unknown';
    }
    // IPv4-mapped IPv6 (::ffff:1.2.3.4) -> plain IPv4
    if (stripos($ip, '::ffff:') === 0 && str_contains($ip, '.')) {
        $ip = substr($ip, 7);
    }
    // IPv6: one bucket per /64 (a single user owns a whole /64)
    if (str_contains($ip, ':')) {
        $bin = @inet_pton($ip);
        if ($bin !== false && strlen($bin) === 16) {
            $ip = bin2hex(substr($bin, 0, 8)) . '/64';
        }
    }
    return $ip;
}

function rl_dir(string $name): string
{
    $base =
        is_dir('/dev/shm') && is_writable('/dev/shm')
            ? '/dev/shm'
            : sys_get_temp_dir();
    return $base . '/' . $name;
}

/** Atomically increment a counter file; returns the new count (0 = storage problem, fail open). */
function rl_hit(string $dir, string $file): int
{
    if (!is_dir($dir) && !@mkdir($dir, 0700, true) && !is_dir($dir)) {
        error_log('rate limit: cannot create ' . $dir);
        return 0;
    }
    $fh = @fopen($dir . '/' . $file, 'c+');
    if (!$fh) {
        error_log('rate limit: cannot open counter file');
        return 0;
    }
    flock($fh, LOCK_EX);
    $count = (int) stream_get_contents($fh) + 1;
    ftruncate($fh, 0);
    rewind($fh);
    fwrite($fh, (string) $count);
    fflush($fh);
    flock($fh, LOCK_UN);
    fclose($fh);
    return $count;
}

/** Delete counter files older than $maxAge seconds (max 500 per sweep). */
function rl_gc(string $dir, int $maxAge = 7200): void
{
    try {
        $now = time();
        $n = 0;
        foreach (new DirectoryIterator($dir) as $f) {
            if ($f->isDot() || !$f->isFile()) {
                continue;
            }
            if ($now - $f->getMTime() > $maxAge) {
                @unlink($f->getPathname());
                if (++$n >= 500) {
                    break;
                }
            }
        }
    } catch (\Throwable $e) {
        // ignore: cleanup is best effort
    }
}

/** Decode %xx, collapse //, lowercase: what Apache actually routes on. */
function rl_normalize_path(string $uri): string
{
    $p = parse_url($uri, PHP_URL_PATH);
    if (!is_string($p)) {
        $p = $uri;
    }
    $p = rawurldecode($p);
    $p = preg_replace('#/+#', '/', $p);
    return strtolower((string) $p);
}

/** 429 response (JSON for API/AJAX/HTMX, small HTML page otherwise). Terminates. */
function rl_deny(int $resetTime): void
{
    $retryAfter = max(1, $resetTime - time());
    http_response_code(429);
    if (!headers_sent()) {
        header('Retry-After: ' . $retryAfter);
    }

    $isHtmx = !empty($_SERVER['HTTP_HX_REQUEST']);
    $isApi = strpos($_SERVER['REQUEST_URI'] ?? '', '/api/') !== false;
    $isAjax =
        !empty($_SERVER['HTTP_X_REQUESTED_WITH']) &&
        strtolower((string) $_SERVER['HTTP_X_REQUESTED_WITH']) ===
            'xmlhttprequest';

    $wait =
        $retryAfter >= 90 ? ceil($retryAfter / 60) . ' min' : $retryAfter . 's';

    if ($isHtmx || $isApi || $isAjax) {
        if (!headers_sent()) {
            header('Content-Type: application/json');
        }
        echo json_encode([
            'success' => false,
            'status' => 'error',
            'error' => 'Too many requests. Please try again in ' . $wait . '.',
            'rate_limited' => true,
            'retry_after' => $retryAfter,
        ]);
    } else {
        if (!headers_sent()) {
            header('Content-Type: text/html; charset=UTF-8');
        }
        echo '<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"><title>429 Too Many Requests</title>' .
            '<style>body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;background:#0b1e36;color:#fff;margin:0;display:flex;align-items:center;justify-content:center;min-height:100vh;text-align:center}' .
            '.card{background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.1);padding:40px;border-radius:16px;max-width:500px;box-shadow:0 20px 40px rgba(0,0,0,.4)}' .
            'h1{color:#ff6b6b;font-size:2rem;margin:0 0 15px}p{font-size:1.1rem;opacity:.8;line-height:1.6;margin:0 0 20px}' .
            '.timer{font-size:1.2rem;color:#fca311;font-weight:bold;background:rgba(252,163,17,.1);padding:10px 20px;border-radius:8px;display:inline-block}</style></head>' .
            '<body><div class="card"><h1>429 - Slow Down</h1><p>Too many requests. Please wait a moment and try again.</p>' .
            '<div class="timer">Retry in ' .
            htmlspecialchars($wait) .
            '</div></div></body></html>';
    }
    exit();
}

// ----------------------------------------------------------------------
// Identity
// ----------------------------------------------------------------------

/**
 * Per-account identity (kept for backward compatibility).
 * 1) e-mail (POST string / session / pending 2FA)  2) user id / username  3) IP
 */
function get_rate_limit_identity($rawEmailOnly = false)
{
    $email = null;
    $userId = null;

    if (
        isset($_POST['email']) &&
        is_string($_POST['email']) &&
        $_POST['email'] !== ''
    ) {
        $email = trim($_POST['email']);
    } elseif (!empty($_SESSION['email']) && is_string($_SESSION['email'])) {
        $email = $_SESSION['email'];
    } elseif (
        !empty($_SESSION['user_email']) &&
        is_string($_SESSION['user_email'])
    ) {
        $email = $_SESSION['user_email'];
    } elseif (
        !empty($_SESSION['2fa_pending_email']) &&
        is_string($_SESSION['2fa_pending_email'])
    ) {
        $email = $_SESSION['2fa_pending_email'];
    } elseif (class_exists('Session') && ($userObj = Session::getUser())) {
        if (
            method_exists($userObj, 'getEmail') &&
            !empty($userObj->getEmail())
        ) {
            $email = (string) $userObj->getEmail();
        }
        if (
            method_exists($userObj, 'getUserId') &&
            !empty($userObj->getUserId())
        ) {
            $userId = $userObj->getUserId();
        } elseif (
            method_exists($userObj, 'getUsername') &&
            !empty($userObj->getUsername())
        ) {
            $userId = $userObj->getUsername();
        }
    }

    if ($rawEmailOnly) {
        return $email;
    }
    if (!empty($email)) {
        return 'em_' . rl_hash(strtolower(trim($email)));
    }
    if (empty($userId)) {
        if (!empty($_SESSION['user_id'])) {
            $userId = $_SESSION['user_id'];
        } elseif (!empty($_SESSION['username'])) {
            $userId = $_SESSION['username'];
        }
    }
    if (!empty($userId)) {
        return 'usr_' . rl_hash((string) $userId);
    }
    return 'ip_' . rl_hash(rl_client_ip());
}

/** Identity for the global limiter: logged-in user, else IP (never the posted e-mail). */
function rl_global_identity(): string
{
    if (!empty($_SESSION['username']) && is_string($_SESSION['username'])) {
        return 'usr_' . rl_hash($_SESSION['username']);
    }
    return 'ip_' . rl_hash(rl_client_ip());
}

// ----------------------------------------------------------------------
// Per-action limiter
// ----------------------------------------------------------------------

/**
 * @param string $scope 'auto' = per account (e-mail/user, else IP) | 'ip' = per client IP
 * @return bool true if allowed; otherwise sends 429 and exits
 */
function rate_limit(
    $actionPrefix = 'ssl:rl:refresh',
    $limit = 3,
    $window = 600,
    $scope = 'auto',
) {
    if (
        php_sapi_name() === 'cli' ||
        empty($_SERVER['REMOTE_ADDR']) ||
        $_SERVER['REMOTE_ADDR'] === 'CLI'
    ) {
        return true;
    }
    $limit = (int) $limit;
    $window = max(1, (int) $window);

    if ($scope === 'ip') {
        $suffix = 'ip_' . rl_hash(rl_client_ip());
    } else {
        $rawEmail = get_rate_limit_identity(true);
        $suffix = !empty($rawEmail)
            ? rl_hash(strtolower(trim((string) $rawEmail)))
            : (string) get_rate_limit_identity(false);
    }

    $actionKey = rl_hash($actionPrefix . ':' . $suffix);
    $currentWindow = (int) floor(time() / $window);
    $dir = rl_dir('ratelimit_actions');

    if (mt_rand(1, 200) === 1) {
        rl_gc($dir);
    }

    $count = rl_hit($dir, $actionKey . '_' . $currentWindow . '.count');
    $resetTime = ($currentWindow + 1) * $window;

    if (!headers_sent()) {
        header('X-Action-RateLimit-Limit: ' . $limit);
        header('X-Action-RateLimit-Remaining: ' . max(0, $limit - $count));
        header('X-Action-RateLimit-Reset: ' . $resetTime);
    }

    if ($count > $limit) {
        rl_deny($resetTime);
    }
    return true;
}

/** Backward compatibility alias. */
function check_action_rate_limit(
    $actionPrefix = 'ssl:rl:refresh',
    $limit = 3,
    $window = 600,
) {
    return rate_limit($actionPrefix, $limit, $window);
}

// ----------------------------------------------------------------------
// Global limiter + routing table
// ----------------------------------------------------------------------

function check_global_rate_limit()
{
    if (
        php_sapi_name() === 'cli' ||
        empty($_SERVER['REMOTE_ADDR']) ||
        $_SERVER['REMOTE_ADDR'] === 'CLI'
    ) {
        return;
    }

    $method = $_SERVER['REQUEST_METHOD'] ?? 'GET';

    // Match on the normalised request path AND the script Apache routed to,
    // so URL encoding / double slashes cannot dodge a rule.
    $candidates = array_values(
        array_unique(
            array_filter([
                rl_normalize_path($_SERVER['REQUEST_URI'] ?? ''),
                rl_normalize_path($_SERVER['SCRIPT_NAME'] ?? ''),
            ]),
        ),
    );

    // limit    = per account (e-mail / user), ip_limit = per client IP. Same window.
    $actionRules = [
        [
            'pattern' => '#^/(src/)?api/ssl/(troubleshoot|refresh)#',
            'key' => 'ssl:rl:refresh',
            'limit' => 5,
            'window' => 300,
        ],
        [
            'pattern' => '#^/(auth/)?signin#',
            'methods' => ['POST'],
            'key' => 'auth:rl:signin',
            'limit' => 10,
            'ip_limit' => 30,
            'window' => 900,
        ],
        [
            'pattern' => '#^/(auth/)?signup#',
            'methods' => ['POST'],
            'key' => 'auth:rl:signup',
            'limit' => 3,
            'ip_limit' => 10,
            'window' => 3600,
        ],
        [
            'pattern' => '#^/(auth/)?forgot#',
            'methods' => ['POST'],
            'key' => 'auth:rl:forgot',
            'limit' => 5,
            'ip_limit' => 10,
            'window' => 3600,
        ],
        [
            'pattern' => '#^/(auth/)?reset#',
            'methods' => ['POST'],
            'key' => 'auth:rl:reset',
            'limit' => 10,
            'ip_limit' => 20,
            'window' => 3600,
        ],
        [
            'pattern' => '#^/(auth/)?finish-signup#',
            'methods' => ['POST'],
            'key' => 'auth:rl:finish_signup',
            'limit' => 10,
            'ip_limit' => 20,
            'window' => 3600,
        ],
        [
            'pattern' => '#^/(src/)?api/auth/verify_login_2fa#',
            'methods' => ['POST'],
            'key' => 'auth:rl:2fa',
            'limit' => 10,
            'ip_limit' => 30,
            'window' => 900,
        ],
        [
            'pattern' => '#^/(src/)?api/auth/resend_verification#',
            'methods' => ['POST'],
            'key' => 'auth:rl:resend_verification',
            'limit' => 5,
            'ip_limit' => 10,
            'window' => 3600,
        ],
        [
            'pattern' => '#^/(src/)?api/account/change_password#',
            'methods' => ['POST'],
            'key' => 'account:rl:change_password',
            'limit' => 5,
            'window' => 3600,
        ],
        [
            'pattern' => '#^/(src/)?api/admin/delete_user#',
            'methods' => ['POST'],
            'key' => 'admin:rl:delete_user',
            'limit' => 10,
            'window' => 300,
        ],
    ];

    foreach ($actionRules as $rule) {
        if (
            !empty($rule['methods']) &&
            !in_array($method, $rule['methods'], true)
        ) {
            continue;
        }
        $hit = false;
        foreach ($candidates as $c) {
            if (preg_match($rule['pattern'], $c)) {
                $hit = true;
                break;
            }
        }
        if (!$hit) {
            continue;
        }

        if (!empty($rule['ip_limit'])) {
            rate_limit(
                $rule['key'] . ':ip',
                $rule['ip_limit'],
                $rule['window'],
                'ip',
            );
        }
        rate_limit($rule['key'], $rule['limit'], $rule['window']);
        break;
    }

    // Default global limiter (per user, else per IP)
    $limit = (int) (get_config('rate_limit_max') ?: 600);
    $window = max(1, (int) (get_config('rate_limit_window') ?: 60));

    $clientId = rl_global_identity();
    $currentWindow = (int) floor(time() / $window);
    $dir = rl_dir('ratelimit');

    if (mt_rand(1, 200) === 1) {
        rl_gc($dir);
    }

    $count = rl_hit($dir, $clientId . '_' . $currentWindow . '.count');
    $resetTime = ($currentWindow + 1) * $window;

    if (!headers_sent()) {
        header('X-RateLimit-Limit: ' . $limit);
        header('X-RateLimit-Remaining: ' . max(0, $limit - $count));
        header('X-RateLimit-Reset: ' . $resetTime);
    }

    if ($count > $limit) {
        rl_deny($resetTime);
    }
}

// Automatically enforce global rate limit on file inclusion
check_global_rate_limit();
