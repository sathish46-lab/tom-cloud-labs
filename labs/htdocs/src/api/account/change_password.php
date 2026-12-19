<?php
require_once __DIR__ . '/../../load.php';
require_once __DIR__ . '/../../lib/core/AuditLog.class.php';

$user = AuthMiddleware::requireAuth();
AuthMiddleware::requireCsrf();

$db = DatabaseConnection::getDefaultDatabase();

$data = json_decode(file_get_contents('php://input'), true);
$currentPassword = $data['current_password'] ?? '';
$newPassword = $data['new_password'] ?? '';

if (empty($currentPassword) || empty($newPassword)) {
api_json(['status' => 'error', 'error' => 'Current and new password are required.'], 400);
}

if (($pwError = validate_password_strength($newPassword)) !== null) {
    api_json(['status' => 'error', 'error' => $pwError], 400);
}

try {
    // Find user document
    $userRecord = $db->users->findOne(['email' => $user->getEmail()]);

    if (!$userRecord) {
api_json(['status' => 'error', 'error' => 'User not found.'], 400);
    }

    // Verify current password
    $currentHash = $userRecord['password'] ?? '';
    if (!password_verify($currentPassword, $currentHash)) {
api_json(['status' => 'error', 'error' => 'Current password is incorrect.'], 400);
    }

    // Hash new password
    $newHash = password_hash($newPassword, PASSWORD_DEFAULT);

    // Update password and invalidate ALL other sessions (keep only current token)
    $sessionToken = $_COOKIE['session_token'] ?? null;
    $currentTokenHash = null;
    $currentTokenId = null;

    if ($sessionToken) {
        $tokens = $userRecord['session_tokens'] ?? [];
        foreach ($tokens as $tokenData) {
            $storedHash = $tokenData['token_hash'] ?? '';
            if (password_verify($sessionToken, $storedHash)) {
                $currentTokenHash = $storedHash;
                $currentTokenId   = $tokenData['token_id'] ?? hash('sha256', $sessionToken);
                break;
            }
        }
    }

    $updateOps = [
        '$set' => [
            'password' => $newHash,
            'password_changed_at' => time(),
        ]
    ];

    if ($currentTokenHash) {
        // Keep only the current session, remove all others
        $updateOps['$set']['session_tokens'] = [
            [
                'token_hash' => $currentTokenHash,
                'token_id'   => $currentTokenId,
                'ip' => get_client_ip(),
                'browser' => $_SERVER['HTTP_USER_AGENT'] ?? '',
                'created_at' => time(),
                'last_activity' => time(),
            ]
        ];
    } else {
        // Can't identify current token, clear all sessions (user must re-login everywhere)
        $updateOps['$set']['session_tokens'] = [];
    }

    $db->users->updateOne(
        ['_id' => $userRecord['_id']],
        $updateOps
    );

    AuditLog::log('change_password', 'user', (string)$userRecord['_id'], [
        'sessions_invalidated' => $currentTokenHash ? 'other_sessions' : 'all_sessions',
    ]);

    api_json(['status' => 'success', 'message' => 'Password changed successfully.'], 400);

} catch (Exception $e) {
    errors_report(['context' => 'account/change_password', 'message' => "Password change error: " . $e->getMessage()]);
    api_json(['status' => 'error', 'error' => 'Failed to change password.'], 400);
}
