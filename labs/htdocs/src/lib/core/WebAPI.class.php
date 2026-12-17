<?php

class WebAPI
{
    private const ABSOLUTE_LIFETIME = 30 * 86400; // hard cap: 30 days after login
    private const REVALIDATE_EVERY = 60; // re-check account in DB at most once a minute
    /** Adjust to the states your app really uses for disabled accounts. */
    private const BLOCKED_STATES = [
        "suspended",
        "banned",
        "disabled",
        "deleted",
    ];

    public function __construct()
    {
        if (System::getOS() <= 2) {
            throw new UnsupportedEnvironmentException();
        }
        if (!extension_loaded("mongodb")) {
            if (php_sapi_name() !== "cli") {
                http_response_code(500);
                header("Content-Type: application/json");
                echo json_encode([
                    "status" => "error",
                    "error" => "MongoDB extension not loaded",
                ]);
            }
            exit();
        }

        // DYNAMIC ENVIRONMENT DETECTION
        Session::$environment = is_local() ? "local" : "beta";

        DatabaseConnection::getClient();
    }

    /**
     * End the current login and give this request a clean anonymous session.
     * UserSession::logout() destroys the PHP session; without a fresh one the
     * CSRF token generated for the login form in THIS request would never be
     * saved, and the user's next sign-in POST would fail with "Invalid security token".
     */
    private static function endSession(): void
    {
        UserSession::logout();
        if (session_status() !== PHP_SESSION_ACTIVE && !headers_sent()) {
            session_id(session_create_id());
            session_start();
        }
    }

    /**
     * Is the account behind an existing PHP session still allowed in?
     * Catches: account disabled, password changed/reset after this login.
     */
    private static function accountStillValid(
        string $username,
        int $authSince,
        bool $impersonating,
    ): bool {
        $db = DatabaseConnection::getDefaultDatabase();
        $u = $db->users->findOne(
            ["username" => $username],
            ["projection" => ["state" => 1, "password_changed_at" => 1]],
        );
        if (!$u) {
            return false;
        }
        if (
            in_array((string) ($u["state"] ?? ""), self::BLOCKED_STATES, true)
        ) {
            return false;
        }
        // An admin viewing as someone else keeps their own session lifetime.
        if (
            !$impersonating &&
            (int) ($u["password_changed_at"] ?? 0) > $authSince
        ) {
            return false;
        }
        return true;
    }

    public function initSession()
    {
        if (session_status() === PHP_SESSION_NONE) {
            session_start();
        }

        // Manual idle expiration (reliable even when PHP GC is lazy)
        $lifetime = get_session_lifetime();
        if (
            isset($_SESSION["last_activity"]) &&
            time() - $_SESSION["last_activity"] > $lifetime
        ) {
            self::endSession();
            return;
        }
        $_SESSION["last_activity"] = time();

        $username = $_SESSION["username"] ?? null;

        // Cookie must look like what we issue (64 hex). Arrays / junk are ignored.
        $sessionToken = $_COOKIE["session_token"] ?? null;
        if (
            !is_string($sessionToken) ||
            !preg_match('/^[a-f0-9]{64}$/D', $sessionToken)
        ) {
            $sessionToken = null;
        }

        // ------------------------------------------------------------------
        // A) Active PHP session
        // ------------------------------------------------------------------
        if (is_string($username) && $username !== "") {
            if (!isset($_SESSION["auth_since"])) {
                $_SESSION["auth_since"] = time(); // migration grace
            }
            if (
                time() - (int) $_SESSION["auth_since"] >
                self::ABSOLUTE_LIFETIME
            ) {
                self::endSession();
                return;
            }

            // Periodic DB re-validation (disabled account / password changed).
            if (
                time() - (int) ($_SESSION["revalidated_at"] ?? 0) >=
                self::REVALIDATE_EVERY
            ) {
                $impersonating = !empty($_SESSION["impersonator"]["username"]);
                if (
                    !self::accountStillValid(
                        $username,
                        (int) $_SESSION["auth_since"],
                        $impersonating,
                    )
                ) {
                    self::endSession();
                    return;
                }
                $_SESSION["revalidated_at"] = time();
            }

            Session::$userSession = new UserSession($username);
            if (Session::getUser() !== null) {
                Session::$authStatus = \Constants::STATUS_LOGGEDIN;
            } else {
                self::endSession();
            }
            return;
        }

        // ------------------------------------------------------------------
        // B) "Remember me" token auto-login
        // ------------------------------------------------------------------
        if ($sessionToken !== null) {
            $db = DatabaseConnection::getDefaultDatabase();
            $tokenId = hash("sha256", $sessionToken);
            $cutoff = time() - self::ABSOLUTE_LIFETIME;

            $matchedUser = $db->users->findOne([
                "session_tokens" => [
                    '$elemMatch' => [
                        "token_id" => $tokenId,
                        "created_at" => ['$gte' => $cutoff],
                    ],
                ],
            ]);

            if (!$matchedUser || !isset($matchedUser["username"])) {
                self::endSession(); // invalid, expired or revoked
                return;
            }

            $matchedTokenData = null;
            foreach ($matchedUser["session_tokens"] as $tokenData) {
                if (($tokenData["token_id"] ?? "") === $tokenId) {
                    $matchedTokenData = $tokenData;
                    break;
                }
            }

            // Positive bcrypt match required (token_id alone is not a credential).
            $storedHash = $matchedTokenData["token_hash"] ?? "";
            if (!$storedHash || !password_verify($sessionToken, $storedHash)) {
                self::endSession();
                return;
            }

            // Idle check for the remember token.
            if (
                isset($matchedTokenData["last_activity"]) &&
                time() - (int) $matchedTokenData["last_activity"] > $lifetime
            ) {
                self::endSession();
                return;
            }

            // Disabled account, or password changed after this token was issued.
            if (
                in_array(
                    (string) ($matchedUser["state"] ?? ""),
                    self::BLOCKED_STATES,
                    true,
                ) ||
                (int) ($matchedUser["password_changed_at"] ?? 0) >
                    (int) ($matchedTokenData["created_at"] ?? 0)
            ) {
                self::endSession();
                return;
            }

            // The PHP session is being upgraded to "logged in": rotate its id so a
            // pre-planted session id (fixation) can never become authenticated.
            session_regenerate_id(true);

            $_SESSION["username"] = $matchedUser["username"];
            $_SESSION["auth_status"] = \Constants::STATUS_LOGGEDIN;
            // Absolute clock keeps running from the token's original login time.
            $_SESSION["auth_since"] =
                (int) ($matchedTokenData["created_at"] ?? time());
            $_SESSION["revalidated_at"] = time();
            unset($_SESSION["token_touch"]);

            $db->users->updateOne(
                [
                    "_id" => $matchedUser["_id"],
                    "session_tokens.token_id" => $tokenId,
                ],
                ['$set' => ['session_tokens.$.last_activity' => time()]],
            );

            Session::refreshAuthCookies(); // re-sync both PHPSESSID variants to the new id

            Session::$userSession = new UserSession($matchedUser["username"]);
            Session::$authStatus = \Constants::STATUS_LOGGEDIN;
            return;
        }

        // ------------------------------------------------------------------
        // C) Anonymous
        // ------------------------------------------------------------------
        Session::$authStatus = \Constants::STATUS_DEFAULT;
    }
}
