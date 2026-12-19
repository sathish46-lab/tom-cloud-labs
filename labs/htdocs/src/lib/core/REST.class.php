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

    public function json($data) {
        if (is_array($data)) {
            return json_encode($data, JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE);
        }
        return "{}";
    }
}
