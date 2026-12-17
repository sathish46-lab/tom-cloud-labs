<?php
require_once __DIR__ . '/../../../src/load.php';

header('Cache-Control: no-store');

if (($_SERVER['REQUEST_METHOD'] ?? '') !== 'POST') {
    header('Allow: POST');
    api_json(['status' => 'error', 'error' => 'Method not allowed.'], 405);
}

function twofa_clear_pending(): void {
    unset($_SESSION['2fa_pending_email'], $_SESSION['2fa_pending_at'], $_SESSION['2fa_pending_remember']);
}

// ---- 1. A pending 2FA login must exist and be fresh (OTP itself lives 60s) ----
$email     = $_SESSION['2fa_pending_email'] ?? null;
$pendingAt = (int)($_SESSION['2fa_pending_at'] ?? 0);
if (!is_string($email) || $email === '' || $pendingAt < time() - 120) {
    twofa_clear_pending();
    api_json(['status' => 'error', 'error' => 'No pending 2FA login session found. Please sign in again.'], 400);
}

// ---- 2. OTP must be exactly 6 digits (string only, never an array) ----
$raw = $_POST['otp'] ?? null;
$submittedOtp = is_string($raw) ? trim($raw) : '';
if (!preg_match('/^\d{6}$/D', $submittedOtp)) {
    api_json(['status' => 'error', 'error' => 'Invalid OTP format.'], 400);
}

try {
    $db    = DatabaseConnection::getDefaultDatabase();
    $users = $db->users;
    $now   = time();

    // ---- 3. Count the attempt ATOMICALLY *before* checking the code ----
    // Parallel guesses cannot sneak past the 5-attempt limit, and an expired /
    // exhausted / missing code simply matches nothing.
    $userDoc = $users->findOneAndUpdate(
        [
            'email'               => $email,
            'two_factor_otp'      => ['$exists' => true],
            'two_factor_expires'  => ['$gt' => $now],
            'two_factor_attempts' => ['$lt' => 5],
        ],
        ['$inc' => ['two_factor_attempts' => 1]],
        ['returnDocument' => \MongoDB\Operation\FindOneAndUpdate::RETURN_DOCUMENT_AFTER]
    );

    if (!$userDoc) {
        twofa_clear_pending();
        api_json(['status' => 'error', 'error' => 'Code expired or too many attempts. Please sign in again to get a new code.'], 401);
    }

    $attempts = (int)($userDoc['two_factor_attempts'] ?? 1);

    // ---- 4. Verify the code ----
    if (!password_verify($submittedOtp, (string)$userDoc['two_factor_otp'])) {
        if ($attempts >= 5) {
            $users->updateOne(['_id' => $userDoc['_id']], ['$unset' => [
                'two_factor_otp' => '', 'two_factor_expires' => '', 'two_factor_attempts' => '',
            ]]);
            twofa_clear_pending();
            api_json(['status' => 'error', 'error' => 'Too many incorrect attempts. Please sign in again to request a new code.'], 429);
        }
        api_json(['status' => 'error', 'error' => 'Incorrect OTP code.'], 401);
    }

    // ---- 5. Consume the OTP once (blocks replay / parallel success) ----
    $consumed = $users->updateOne(
        ['_id' => $userDoc['_id'], 'two_factor_otp' => $userDoc['two_factor_otp']],
        ['$unset' => ['two_factor_otp' => '', 'two_factor_expires' => '', 'two_factor_attempts' => '']]
    );
    if ($consumed->getModifiedCount() !== 1) {
        twofa_clear_pending();
        api_json(['status' => 'error', 'error' => 'This code was already used. Please sign in again.'], 401);
    }

    // ---- 6. Complete the login (mirrors UserSession::authenticate) ----
    $remember = !empty($_SESSION['2fa_pending_remember']);
    $username = $userDoc['username'];

    session_regenerate_id(true);
    twofa_clear_pending();
    unset($_SESSION['csrf_token']);

    $_SESSION['auth_status'] = \Constants::STATUS_LOGGEDIN;
    $_SESSION['username']    = $username;
    $_SESSION['auth_since']  = $now;
    unset($_SESSION['token_touch']);

    $sessionToken = bin2hex(random_bytes(32));
    $deviceInfo   = parse_user_agent();
    $clientIp     = get_client_ip();

    try {
        notifyNewDeviceLogin($userDoc, $deviceInfo, $clientIp);
    } catch (\Throwable $e) {
        error_log('New-device notify error: ' . $e->getMessage());
    }

    $lit = static fn($v) => is_string($v) ? ['$literal' => $v] : $v;

    $prune = ['$gte' => ['$$t.created_at', $now - 30 * 86400]];
    if (!empty($_COOKIE['session_token']) && is_string($_COOKIE['session_token'])) {
        $oldTokenId = hash('sha256', $_COOKIE['session_token']);
        $prune = ['$and' => [
            ['$gte' => ['$$t.created_at', $now - 30 * 86400]],
            ['$ne'  => ['$$t.token_id', $oldTokenId]],
        ]];
    }

    $newToken = [
        'token_hash'    => ['$literal' => password_hash($sessionToken, PASSWORD_DEFAULT)],
        'token_id'      => hash('sha256', $sessionToken),
        'ip'            => $lit($clientIp),
        'browser'       => $lit($deviceInfo['browser'] ?? ''),
        'os'            => $lit($deviceInfo['os'] ?? ''),
        'mobile'        => (bool)($deviceInfo['mobile'] ?? false),
        'created_at'    => $now,
        'last_activity' => $now,
    ];

    $users->updateOne(
        ['_id' => $userDoc['_id']],
        [[
            '$set' => array_merge(
                ['session_tokens' => ['$slice' => [
                    ['$filter' => [
                        'input' => ['$concatArrays' => [
                            ['$ifNull' => ['$session_tokens', []]],
                            [$newToken],
                        ]],
                        'as'   => 't',
                        'cond' => $prune,
                    ]],
                    -10,
                ]]],
                [
                    'last_login'            => $now,
                    'failed_login_attempts' => 0,
                    'locked_until'          => 0,
                ],
                array_map($lit, get_client_ip_fields($clientIp))
            ),
        ]]
    );

    $lifetime = get_session_lifetime();
    $domain   = get_session_domain();
    $isSecure = (isset($_SERVER['HTTPS']) && $_SERVER['HTTPS'] === 'on')
             || (isset($_SERVER['HTTP_X_FORWARDED_PROTO']) && $_SERVER['HTTP_X_FORWARDED_PROTO'] === 'https');

    // Honour "Remember me": persistent cookie only if it was ticked.
    $expires = $remember ? time() + $lifetime : 0;
    foreach (['session_token' => $sessionToken, 'username' => $username] as $name => $value) {
        setcookie($name, $value, [
            'expires'  => $expires,
            'path'     => '/',
            'domain'   => $domain,
            'secure'   => $isSecure,
            'httponly' => true,
            'samesite' => 'Lax',
        ]);
    }
    $_COOKIE['session_token'] = $sessionToken;

    Session::refreshAuthCookies();

    api_json(['status' => 'success'], 200);

} catch (\MongoDB\Driver\Exception\Exception $e) {
    error_log('2FA DB error: ' . $e->getMessage());
    api_json(['status' => 'error', 'error' => 'Service temporarily unavailable. Please try again.'], 503);
} catch (\Throwable $e) {
    error_log('2FA error: ' . get_class($e) . ': ' . $e->getMessage());
    api_json(['status' => 'error', 'error' => 'Failed to establish session.'], 500);
}
