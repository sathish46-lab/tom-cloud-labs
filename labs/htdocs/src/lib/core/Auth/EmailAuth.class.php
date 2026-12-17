<?php
namespace Auth;

use DatabaseConnection;

class EmailAuth {
    private $usersCollection = null;

    private const TOKEN_TTL        = 3600;  // reset link valid for 1 hour
    private const REQUEST_COOLDOWN = 60;    // min seconds between reset mails per account

    public function __construct() {
        try {
            $db = DatabaseConnection::getDefaultDatabase();
            $this->usersCollection = $db->users;
        } catch (\Throwable $e) {
            error_log('EmailAuth DB Error: ' . $e->getMessage());
        }
    }

    /**
     * Generate a reset token for the given email or username and mail it.
     * Returns the plaintext token (as before) or false. Callers must always
     * show the same generic message regardless of the result (no enumeration).
     *
     * The DB stores only sha256(token): a DB leak does not expose usable links.
     */
    public function requestReset($emailOrUsername) {
        if (!$this->usersCollection || !is_string($emailOrUsername)) {
            return false;
        }
        $id = trim($emailOrUsername);
        if ($id === '' || strlen($id) > 254) {
            return false;
        }

        try {
            $user = str_contains($id, '@')
                ? $this->usersCollection->findOne(['email' => strtolower($id)])
                : $this->usersCollection->findOne(
                    ['username' => $id],
                    ['collation' => ['locale' => 'en', 'strength' => 2]]
                );

            if (!$user || empty($user['email'])) {
                return false;
            }

            $now = time();

            // Anti mail-bombing: at most one reset mail per account per minute.
            if ((int)($user['reset_requested_at'] ?? 0) > $now - self::REQUEST_COOLDOWN) {
                return false;
            }

            $token = bin2hex(random_bytes(32));
            $this->usersCollection->updateOne(
                ['_id' => $user['_id']],
                ['$set' => [
                    'reset_token'        => hash('sha256', $token),
                    'reset_expires'      => $now + self::TOKEN_TTL,
                    'reset_requested_at' => $now,
                ]]
            );

            Mailer::sendPasswordReset($user['email'], $user['username'] ?? $user['email'], $token);

            return $token;
        } catch (\Throwable $e) {
            error_log('requestReset Error: ' . get_class($e) . ': ' . $e->getMessage());
        }

        return false;
    }

    /**
     * Reset the password using the emailed token.
     * - Token is consumed atomically (one use only, no race).
     * - All remembered-device tokens are revoked and the lockout is cleared.
     * Returns true on success, false for an invalid/expired token.
     * Throws \RuntimeException if the database is unavailable (reset.php maps it to 503).
     */
    public function resetPassword($token, $newPassword) {
        if (!is_string($token) || !preg_match('/^[a-f0-9]{64}$/D', $token)
            || !is_string($newPassword) || $newPassword === '') {
            return false;
        }
        if (!$this->usersCollection) {
            throw new \RuntimeException('Database unavailable');
        }

        try {
            $now = time();

            // findOneAndUpdate = find + consume in a single atomic operation.
            $user = $this->usersCollection->findOneAndUpdate(
                [
                    'reset_token'   => hash('sha256', $token),
                    'reset_expires' => ['$gt' => $now],
                ],
                [
                    '$set' => [
                        'password'              => password_hash($newPassword, PASSWORD_DEFAULT),
                        'password_changed_at'   => $now,
                        'session_tokens'        => [],   // sign out every remembered device
                        'failed_login_attempts' => 0,
                        'locked_until'          => 0,
                    ],
                    '$unset' => [
                        'reset_token'         => '',
                        'reset_expires'       => '',
                        'two_factor_otp'      => '',
                        'two_factor_expires'  => '',
                        'two_factor_attempts' => '',
                    ],
                ]
            );

            return $user !== null;
        } catch (\MongoDB\Driver\Exception\Exception $e) {
            error_log('resetPassword DB Error: ' . $e->getMessage());
            throw new \RuntimeException('Database error', 0, $e);
        }
    }
}
