<?php

/**
 * UserSession — local-password authentication + logout.
 *
 * Notes:
 *  - The constructor / getUser() / get*() / __call() are NOT dead code:
 *    Session::getUser() builds a UserSession and delegates to it. Keep them.
 *  - authenticate() sets UserSession::$lastStatus so the page can send a
 *    proper HTTP status (401 / 429 / 500 / 503) while still rendering HTML.
 */
class UserSession
{
    private $database = null;
    private $usersCollection = null;
    public $user = null;

    /** HTTP status the last authenticate() call wants the page to send. */
    public static int $lastStatus = 200;

    private const MAX_FAILED_ATTEMPTS = 5;
    private const LOCK_SECONDS = 900; // 15 min
    private const TOKEN_MAX_AGE = 30 * 86400; // 30 days
    private const MAX_TOKENS = 10;
    private const MAX_IDENTITY_LEN = 254;

    /** Same text for unknown user / wrong password / locked (no enumeration). */
    private const GENERIC_FAIL =
        "Invalid credentials. After several failed attempts the account is " .
        "temporarily locked; try again in 15 minutes or reset your password.";

    /** Adjust to the states your app really uses for disabled accounts. */
    private const BLOCKED_STATES = [
        "suspended",
        "banned",
        "disabled",
        "deleted",
    ];

    private function initDb(): void
    {
        $this->database = DatabaseConnection::getDefaultDatabase();
        $this->usersCollection = $this->database->users;
    }

    /**
     * Used by Session::getUser(). $sessionHash is unused but kept so existing
     * callers with two arguments keep working.
     */
    public function __construct($username = null, $sessionHash = null)
    {
        $this->initDb();

        if (is_string($username) && $username !== "") {
            $userDoc = self::findUserByIdentity(
                $this->usersCollection,
                $username,
            );
            if ($userDoc && isset($userDoc["email"])) {
                $this->user = new User($userDoc["email"]);
            }
        }
    }

    /** Required for Session::getUser() */
    public function getUser()
    {
        return $this->user;
    }

    public function getEmail()
    {
        return $this->user ? $this->user->getEmail() : null;
    }
    public function getUsername()
    {
        return $this->user ? $this->user->getUsername() : null;
    }
    public function getUserId()
    {
        return $this->user ? $this->user->getUserId() : null;
    }
    public function getRole()
    {
        return $this->user ? $this->user->getRole() : null;
    }
    public function getAvatar()
    {
        return $this->user ? $this->user->getAvatar() : null;
    }

    /** Delegate remaining unknown method calls to the inner User object. */
    public function __call($method, $args)
    {
        if ($this->user && method_exists($this->user, $method)) {
            return call_user_func_array([$this->user, $method], $args);
        }
        return null;
    }

    // ------------------------------------------------------------------
    // Helpers
    // ------------------------------------------------------------------

    /**
     * Look up by email (if it contains "@") or by username (case-insensitive).
     * Input is always a string, so operator arrays like ['$ne' => ...] can
     * never reach MongoDB.
     */
    private static function findUserByIdentity($collection, string $identity)
    {
        $identity = trim($identity);
        if ($identity === "" || strlen($identity) > self::MAX_IDENTITY_LEN) {
            return null;
        }
        if (str_contains($identity, "@")) {
            return $collection->findOne(["email" => strtolower($identity)]);
        }
        return $collection->findOne(
            ["username" => $identity],
            ["collation" => ["locale" => "en", "strength" => 2]],
        );
    }

    /** Wrap strings so an aggregation-pipeline update never treats "$..." as a field path. */
    private static function lit($v)
    {
        return is_string($v) ? ['$literal' => $v] : $v;
    }

    private static function fail(string $message, int $status = 401): bool
    {
        self::$lastStatus = $status;
        Session::set("login_error", $message);
        return false;
    }

    private static function isHttps(): bool
    {
        return (isset($_SERVER["HTTPS"]) && $_SERVER["HTTPS"] === "on") ||
            (isset($_SERVER["HTTP_X_FORWARDED_PROTO"]) &&
                $_SERVER["HTTP_X_FORWARDED_PROTO"] === "https");
    }

    // ------------------------------------------------------------------
    // Authenticate
    // ------------------------------------------------------------------

    /**
     * @return true|string|false  true = logged in, "2fa_required", or false (see Session login_error)
     */
    public static function authenticate(
        string $identity,
        string $password,
        bool $remember = false,
    ): string|bool {
        self::$lastStatus = 401;
        Session::set("login_error", "");

        // If MongoDB is unreachable this throws and the global handler returns 503.
        $instance = new self();
        $users = $instance->usersCollection;

        try {
            $user = self::findUserByIdentity($users, $identity);
            $now = time();

            // Unknown user, or an account with no local password (e.g. Google-only):
            // do equivalent hashing work so response time does not reveal which.
            if (
                !$user ||
                empty($user["password"]) ||
                !is_string($user["password"])
            ) {
                password_hash($password, PASSWORD_DEFAULT);
                return self::fail(self::GENERIC_FAIL);
            }

            $userId = $user["_id"];
            $lockedUntil = (int) ($user["locked_until"] ?? 0);

            // Currently locked: same message as a normal failure, no password check.
            if ($lockedUntil > $now) {
                password_hash($password, PASSWORD_DEFAULT);
                return self::fail(self::GENERIC_FAIL);
            }

            // Lock expired: clear counters.
            if ($lockedUntil > 0) {
                $users->updateOne(
                    ["_id" => $userId],
                    [
                        '$set' => [
                            "failed_login_attempts" => 0,
                            "locked_until" => 0,
                        ],
                    ],
                );
                $user["failed_login_attempts"] = 0;
            }

            // ---- Wrong password: atomic counter, lock at threshold ----
            if (!password_verify($password, $user["password"])) {
                $after = $users->findOneAndUpdate(
                    ["_id" => $userId],
                    ['$inc' => ["failed_login_attempts" => 1]],
                    [
                        "returnDocument" =>
                            \MongoDB\Operation\FindOneAndUpdate::RETURN_DOCUMENT_AFTER,
                        "projection" => ["failed_login_attempts" => 1],
                    ],
                );
                if (
                    $after &&
                    (int) ($after["failed_login_attempts"] ?? 0) >=
                        self::MAX_FAILED_ATTEMPTS
                ) {
                    $users->updateOne(
                        ["_id" => $userId],
                        [
                            '$set' => [
                                "locked_until" => $now + self::LOCK_SECONDS,
                            ],
                        ],
                    );
                    error_log(
                        "Account locked after repeated failed logins, user_id=" .
                            ($user["user_id"] ?? "n/a"),
                    );
                }
                return self::fail(self::GENERIC_FAIL);
            }

            // ---- Password correct from here on ----

            if ((int) ($user["failed_login_attempts"] ?? 0) > 0) {
                $users->updateOne(
                    ["_id" => $userId],
                    [
                        '$set' => [
                            "failed_login_attempts" => 0,
                            "locked_until" => 0,
                        ],
                    ],
                );
            }

            // Upgrade the hash if PASSWORD_DEFAULT / cost changed since it was stored.
            if (password_needs_rehash($user["password"], PASSWORD_DEFAULT)) {
                $users->updateOne(
                    ["_id" => $userId],
                    [
                        '$set' => [
                            "password" => password_hash(
                                $password,
                                PASSWORD_DEFAULT,
                            ),
                        ],
                    ],
                );
            }

            if (
                in_array(
                    (string) ($user["state"] ?? ""),
                    self::BLOCKED_STATES,
                    true,
                )
            ) {
                return self::fail(self::GENERIC_FAIL);
            }

            if (empty($user["is_verified"])) {
                return self::fail("Please verify your email.");
            }

            // ---- 2FA intercept ----
            if (($user["two_factor_enabled"] ?? false) === true) {
                $otp = str_pad(
                    (string) random_int(0, 999999),
                    6,
                    "0",
                    STR_PAD_LEFT,
                );
                $users->updateOne(
                    ["_id" => $userId],
                    [
                        '$set' => [
                            "two_factor_otp" => password_hash(
                                $otp,
                                PASSWORD_DEFAULT,
                            ),
                            "two_factor_expires" => $now + 60,
                            "two_factor_attempts" => 0,
                        ],
                    ],
                );

                try {
                    $sent = \Auth\Mailer::send2faOtp(
                        $user["email"],
                        $user["username"] ?? "User",
                        $otp,
                        "login",
                    );
                } catch (\Throwable $e) {
                    error_log("2FA mail error: " . $e->getMessage());
                    $sent = false;
                }
                if ($sent === false) {
                    return self::fail(
                        "Could not send the verification code. Please try again.",
                        503,
                    );
                }

                $_SESSION["2fa_pending_email"] = $user["email"];
                $_SESSION["2fa_pending_at"] = $now;
                $_SESSION["2fa_pending_remember"] = $remember;
                return "2fa_required";
            }

            // ---- Standard login ----
            session_regenerate_id(true); // anti session-fixation
            unset(
                $_SESSION["csrf_token"],
                $_SESSION["2fa_pending_email"],
                $_SESSION["2fa_pending_at"],
                $_SESSION["2fa_pending_remember"],
            );

            $_SESSION["auth_status"] = \Constants::STATUS_LOGGEDIN;
            $_SESSION["username"] = $user["username"];
            $_SESSION["auth_since"] = $now;
            unset($_SESSION["token_touch"]);

            $lifetime = get_session_lifetime();
            $domain = get_session_domain();
            $isSecure = self::isHttps();

            $sessionToken = bin2hex(random_bytes(32));
            $tokenHash = password_hash($sessionToken, PASSWORD_DEFAULT);
            $deviceInfo = parse_user_agent();
            $clientIp = get_client_ip();

            // New-device alert must never block a valid login.
            try {
                notifyNewDeviceLogin($user, $deviceInfo, $clientIp);
            } catch (\Throwable $e) {
                error_log("New-device notify error: " . $e->getMessage());
            }

            // One atomic pipeline update: append new token, drop the token this
            // browser is replacing, prune > 30 days, keep newest 10.
            $prune = ['$gte' => ['$$t.created_at', $now - self::TOKEN_MAX_AGE]];
            if (
                !empty($_COOKIE["session_token"]) &&
                is_string($_COOKIE["session_token"])
            ) {
                $oldTokenId = hash("sha256", $_COOKIE["session_token"]);
                $prune = [
                    '$and' => [
                        [
                            '$gte' => [
                                '$$t.created_at',
                                $now - self::TOKEN_MAX_AGE,
                            ],
                        ],
                        ['$ne' => ['$$t.token_id', $oldTokenId]],
                    ],
                ];
            }

            $newToken = [
                "token_hash" => ['$literal' => $tokenHash],
                "token_id" => hash("sha256", $sessionToken),
                "ip" => self::lit($clientIp),
                "browser" => self::lit($deviceInfo["browser"] ?? ""),
                "os" => self::lit($deviceInfo["os"] ?? ""),
                "mobile" => (bool) ($deviceInfo["mobile"] ?? false),
                "created_at" => $now,
                "last_activity" => $now,
            ];

            $ipFields = array_map(
                [self::class, "lit"],
                get_client_ip_fields($clientIp),
            );

            $users->updateOne(
                ["_id" => $userId],
                [
                    [
                        '$set' => array_merge(
                            [
                                "session_tokens" => [
                                    '$slice' => [
                                        [
                                            '$filter' => [
                                                "input" => [
                                                    '$concatArrays' => [
                                                        [
                                                            '$ifNull' => [
                                                                '$session_tokens',
                                                                [],
                                                            ],
                                                        ],
                                                        [$newToken],
                                                    ],
                                                ],
                                                "as" => "t",
                                                "cond" => $prune,
                                            ],
                                        ],
                                        -self::MAX_TOKENS,
                                    ],
                                ],
                            ],
                            ["last_login" => $now],
                            $ipFields,
                        ),
                    ],
                ],
            );

            setcookie("session_token", $sessionToken, [
                "expires" => $remember ? time() + $lifetime : 0,
                "path" => "/",
                "domain" => $domain,
                "secure" => $isSecure,
                "httponly" => true,
                "samesite" => "Lax",
            ]);
            $_COOKIE["session_token"] = $sessionToken;

            Session::refreshAuthCookies();

            self::$lastStatus = 200;
            return true;
        } catch (\MongoDB\Driver\Exception\Exception $e) {
            error_log("Auth DB error: " . $e->getMessage());
            return self::fail(
                "Service temporarily unavailable. Please try again shortly.",
                503,
            );
        } catch (\Throwable $e) {
            error_log("Auth error: " . get_class($e) . ": " . $e->getMessage());
            return self::fail("Something went wrong. Please try again.", 500);
        }
    }

    // ------------------------------------------------------------------
    // Logout
    // ------------------------------------------------------------------

    public static function logout(): void
    {
        Session::$authStatus = null;

        $domain = get_session_domain();

        // Read the token BEFORE clearing anything.
        $sessionToken =
            isset($_COOKIE["session_token"]) &&
            is_string($_COOKIE["session_token"])
                ? $_COOKIE["session_token"]
                : null;

        $sessionName = session_name();
        $_SESSION = [];
        foreach (
            [
                "session_token",
                "username",
                "sessionHash",
                "sessionID",
                $sessionName,
            ]
            as $c
        ) {
            unset($_COOKIE[$c]);
        }

        // Revoke this device's token server-side (best effort; never block logout).
        if ($sessionToken) {
            try {
                $instance = new self();
                $tokenId = hash("sha256", $sessionToken);
                $instance->usersCollection->updateMany(
                    ["session_tokens.token_id" => $tokenId],
                    ['$pull' => ["session_tokens" => ["token_id" => $tokenId]]],
                );
            } catch (\Throwable $e) {
                error_log("Logout token clear error: " . $e->getMessage());
            }
        }

        if (session_status() === PHP_SESSION_ACTIVE) {
            session_destroy();
        }

        if (!headers_sent()) {
            header(
                "Cache-Control: no-store, no-cache, must-revalidate, max-age=0",
            );

            $isSecure = self::isHttps();
            // Host-only and Domain variants. Never use HTTP_HOST (client-controlled).
            $domains = array_values(array_unique([(string) $domain, ""]));

            foreach ($domains as $d) {
                $opts = [
                    "expires" => time() - 3600,
                    "path" => "/",
                    "domain" => $d,
                    "secure" => $isSecure,
                    "httponly" => true,
                    "samesite" => "Lax",
                ];
                foreach (
                    [
                        "username",
                        "session_token",
                        "sessionHash",
                        "sessionID",
                        $sessionName,
                    ]
                    as $c
                ) {
                    setcookie($c, "", $opts);
                }
            }
        }
    }
}
