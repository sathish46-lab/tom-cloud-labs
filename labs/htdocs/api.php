<?php
require_once __DIR__ . '/src/load.php';
require_once __DIR__ . '/src/lib/core/DatabaseConnection.class.php';
require_once __DIR__ . '/src/lib/core/API.class.php';

error_log("DEBUG api.php: REQUEST_URI=" . ($_SERVER['REQUEST_URI'] ?? 'NOT SET') . ", QUERY_STRING=" . ($_SERVER['QUERY_STRING'] ?? 'NOT SET'));

global $api;
$api = new API();

$request = strtolower(trim($_REQUEST['request'] ?? ''));
if ($request === '') {
    http_response_code(400);
    header("Content-Type: application/json");
    echo json_encode(['error' => 'missing_request']);
    exit;
}

$func = basename($request);

if (!isset($_GET['namespace'])) {
    http_response_code(404);
    header("Content-Type: application/json");
    echo json_encode(['error' => 'method_not_found']);
    exit;
}

$namespace = $_GET['namespace'];

// Validate namespace
if (!preg_match('/^[a-zA-Z0-9_.-]+$/', $namespace)) {
    http_response_code(400);
    header("Content-Type: application/json");
    echo json_encode(['error' => 'invalid_namespace']);
    exit;
}

// Validate endpoint function name
if (!preg_match('/^[a-zA-Z0-9_-]+$/', $func)) {
    http_response_code(400);
    header("Content-Type: application/json");
    echo json_encode(['error' => 'invalid_endpoint']);
    exit;
}

$dir = __DIR__ . '/src/api/' . $namespace;
$file = $dir . '/' . $func . '.php';

error_log("DEBUG api.php: dir='$dir', file='$file', file_exists=" . (file_exists($file) ? 'true' : 'false'));

if (!is_dir($dir) || !file_exists($file)) {
    http_response_code(404);
    header("Content-Type: application/json");
    echo json_encode(['error' => 'method_not_found']);
    exit;
}

include $file;

if (function_exists($func)) {
    error_log("DEBUG api.php: calling function '$func'");
    $func($api);
} else {
    http_response_code(404);
    header("Content-Type: application/json");
    echo json_encode(['error' => 'endpoint_not_callable']);
    exit;
}