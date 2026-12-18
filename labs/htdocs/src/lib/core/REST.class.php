<?php
/**
 * REST — Base class for the API front controller.
 *
 * Provides request parsing, JSON responses, parameter validation,
 * authentication checks, and dynamic endpoint dispatch.
 *
 * URL patterns:
 *   /api/{namespace}              → api.php?request={namespace}
 *   /api/{namespace}/{endpoint}   → api.php?request={endpoint}&namespace={namespace}
 *
 * Each namespace file is loaded from:
 *   src/api/{namespace}/{endpoint}.php
 * and must define a function named after the endpoint.
 */
class REST {

    public $data = "";
    private $current_call = null;

    protected $_content_type = "application/json";
    protected $_request = array();
    private $_method = "";
    private $_code = 200;

    public function __construct() {
        $this->inputs();
    }

    public function get_referer() {
        return $_SERVER['HTTP_REFERER'] ?? '';
    }

    public function response($data, $status = 200) {
        $this->_code = (int)$status;
        $this->set_headers();
        echo $data;
        exit;
    }

    private function get_status_message($code = null) {
        $code = $code ?? $this->_code;
        $status = [
            100 => 'Continue',
            200 => 'OK',
            201 => 'Created',
            202 => 'Accepted',
            400 => 'Bad Request',
            401 => 'Unauthorized',
            403 => 'Forbidden',
            404 => 'Not Found',
            405 => 'Method Not Allowed',
            409 => 'Conflict',
            422 => 'Unprocessable Entity',
            429 => 'Too Many Requests',
            500 => 'Internal Server Error',
            503 => 'Service Unavailable',
        ];
        return $status[$code] ?? $status[500];
    }

    public function get_request_method() {
        return $_SERVER['REQUEST_METHOD'] ?? 'GET';
    }

    private function inputs() {
        $method = $this->get_request_method();
        switch ($method) {
            case 'POST':
                $this->_request = $this->cleanInputs(array_merge($_GET, $_POST));
                break;
            case 'GET':
                $this->_request = $this->cleanInputs($_GET);
                break;
            case 'DELETE':
                $this->_request = $this->cleanInputs($_GET);
                break;
            case 'PUT':
                parse_str(file_get_contents('php://input'), $put_vars);
                $this->_request = $this->cleanInputs(array_merge($_GET, $put_vars));
                break;
            default:
                $this->response('', 406);
                break;
        }
    }

    private function cleanInputs($data) {
        if (is_array($data)) {
            $clean = [];
            foreach ($data as $k => $v) {
                $clean[$k] = $this->cleanInputs($v);
            }
            return $clean;
        }
        if (!is_string($data)) {
            return $data;
        }
        $data = strip_tags($data);
        return trim($data);
    }

    private function set_headers() {
        http_response_code($this->_code);
        header("HTTP/1.1 {$this->_code} " . $this->get_status_message());
        header("Content-Type: {$this->_content_type}; charset=utf-8");
    }

    public function processApi() {
        $fp = fopen('/tmp/rest_debug.log', 'a');
        fwrite($fp, "ENTERED: REQUEST_URI=" . ($_SERVER['REQUEST_URI'] ?? 'NOT SET') . "\n");
        fclose($fp);
        $request = strtolower(trim($_REQUEST['request'] ?? ''));
        $func = basename($request);
        error_log("DEBUG processApi: request='$request', func='$func', namespace=" . (isset($_GET['namespace']) ? $_GET['namespace'] : 'NOT_SET'));

        if (!isset($_GET['namespace'])) {
            // No namespace — look for a method on this class
            if (method_exists($this, $func)) {
                $this->$func();
            } else {
                $this->response($this->json(['error' => 'method_not_found']), 404);
            }
        } else {
            $namespace = $_GET['namespace'];
            // Build path: src/api/{namespace}/{endpoint}.php
            $dir = __DIR__ . '/../../api/' . $namespace;
            $file = $dir . '/' . $func . '.php';

            if (!is_dir($dir) || !file_exists($file)) {
                $this->response($this->json(['error' => 'method_not_found']), 404);
            }

            include $file;
            error_log("DEBUG processApi: AFTER include, file=$file, function_exists(" . $func . ")=" . (function_exists($func) ? 'true' : 'false'));

            // Dynamically call the endpoint function if it exists (new-style).
            // If the file is a legacy standalone script that calls api_json()
            // directly, just let it run — it will send its own response.
            if (function_exists($func)) {
                error_log("DEBUG processApi: CALLING $func(\$this)");
                $func($this);
            } // else: standalone script already sent its own response via api_json()
        }
    }

    public function isAuthenticated() {
        return \Session::getAuthStatus() === \Constants::STATUS_LOGGEDIN;
    }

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
        return $currentUser && method_exists($currentUser, 'getEmail')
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
        $this->response($this->json($data), $response_code);
    }

    public function __call($method, $args) {
        if (is_callable($this->current_call)) {
            return call_user_func_array($this->current_call, $args);
        }
        $error = ['error' => 'method_not_callable', 'method' => $method];
        $this->response($this->json($error), 404);
    }

    /**
     * Encode array into JSON.
     */
    public function json($data) {
        if (is_array($data)) {
            return json_encode($data, JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE);
        }
        return "{}";
    }
}
