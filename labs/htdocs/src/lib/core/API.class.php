<?php

error_reporting(E_ALL ^ E_DEPRECATED);
require_once __DIR__ . '/REST.class.php';

class API extends REST {

    public $data = "";
    private $current_call = null;

    public function __construct() {
        parent::__construct();
    }

    /**
     * Public method for access API.
     * Dynamically calls the method based on the query string.
     *
     * URL patterns:
     *   /api/{namespace}              → api.php?request={namespace}
     *   /api/{namespace}/{endpoint}   → api.php?request={endpoint}&namespace={namespace}
     *
     * Each namespace file is loaded from:
     *   src/api/{namespace}/{endpoint}.php
     * and must define a function named after the endpoint.
     */
    public function processApi() {
        $request = strtolower(trim($_GET['request'] ?? ''));
        if ($request === '') {
            $this->response($this->json(['error' => 'missing_request']), 400);
        }

        $func = preg_replace('/\.php$/i', '', basename($request));

        // No namespace — no public endpoints allowed at top level
        if (!isset($_GET['namespace'])) {
            $this->response($this->json(['error' => 'method_not_found']), 404);
            return;
        }

        $namespace = $_GET['namespace'];

        // Validate namespace: only alphanumeric, underscore, hyphen (no dots)
        if (!preg_match('/^[a-zA-Z0-9_-]+$/', $namespace)) {
            $this->response($this->json(['error' => 'invalid_namespace']), 400);
        }

        // Validate endpoint name: alphanumeric, underscore, hyphen
        if (!preg_match('/^[a-zA-Z0-9_-]+$/', $func)) {
            $this->response($this->json(['error' => 'invalid_endpoint']), 400);
        }

        // Reject debug_ prefixed endpoints
        if (str_starts_with($func, 'debug_')) {
            $this->response($this->json(['error' => 'method_not_found']), 404);
        }

        // Build path relative to this class file:
        // src/lib/core/API.class.php → src/api/{namespace}/{endpoint}.php
        $dir = __DIR__ . '/../../api/' . $namespace;
        $file = $dir . '/' . $func . '.php';

        // Path traversal protection: resolve real paths and ensure
        // the resolved file is under src/api/
        $realDir = @realpath($dir);
        $realFile = @realpath($file);
        $expectedDir = realpath(__DIR__ . '/../../api');

        if ($realDir === false || $realFile === false || strpos($realFile, $expectedDir . DIRECTORY_SEPARATOR) !== 0) {
            $this->response($this->json(['error' => 'method_not_found']), 404);
        }

        if (!is_file($file)) {
            $this->response($this->json(['error' => 'method_not_found']), 404);
        }

        include $file;

        if (function_exists($func)) {
            // Map hyphenated endpoint names to function names (e.g. release-ip → release_ip)
            $callable = str_replace('-', '_', $func);
            if (function_exists($callable)) {
                $callable($this);
            } else {
                $this->response($this->json(['error' => 'endpoint_not_callable']), 404);
            }
        } // else: standalone script already sent its own response via api_json()
    }

    public function isAuthenticated() {
        return \Session::getAuthStatus() === \Constants::STATUS_LOGGEDIN;
    }

    /**
     * Checks if all supplied parameters exist in the request.
     *
     * @param array $params List of parameter names to check
     * @return bool
     */
    public function paramsExists(array $params = []) {
        foreach ($params as $param) {
            if (!array_key_exists($param, $this->_request)) {
                return false;
            }
        }
        return true;
    }

    public function isAuthenticatedFor($user) {
        $currentUser = \Session::getUser();
        return $currentUser !== null
            && method_exists($currentUser, 'getEmail')
            && $currentUser->getEmail() === $user->getEmail();
    }

    public function getUsername() {
        $user = \Session::getUser();
        return $user && method_exists($user, 'getUsername') ? $user->getUsername() : null;
    }

    public function die($e) {
        $data = [
            'error' => $e->getMessage(),
            'type' => 'death',
        ];
        $response_code = 400;
        $msg = $e->getMessage();
        if ($msg === 'Expired token' || $msg === 'Unauthorized') {
            $response_code = 403;
        }
        if ($msg === 'Not found') {
            $response_code = 404;
        }
        $data = $this->json($data);
        $this->response($data, $response_code);
    }

    public function __call($method, $args) {
        if (is_callable($this->current_call)) {
            return call_user_func_array($this->current_call, $args);
        }
        $error = ['error' => 'method_not_callable', 'method' => $method];
        $this->response($this->json($error), 404);
    }

    /************* API SPACE END *************/

    /**
     * Encode array into JSON.
     */
    public function json($data) {
        if (is_array($data)) {
            return json_encode($data, JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE);
        }
        return '{}';
    }
}

function startsWith($string, $startString) {
    $len = strlen($startString);
    return (substr($string, 0, $len) === $startString);
}
