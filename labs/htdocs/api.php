<?php
/**
 * API Front Controller — single entry point for all /api/ requests.
 * Routes to namespace-specific PHP files under src/api/{namespace}/{endpoint}.php.
 *
 * URL patterns:
 *   /api/{namespace}              → api.php?request={namespace}
 *   /api/{namespace}/{endpoint}   → api.php?request={endpoint}&namespace={namespace}
 *
 * Each namespace file defines functions matching the endpoint name.
 */

require_once __DIR__ . '/src/load.php';
require_once __DIR__ . '/src/lib/core/REST.class.php';

$api = new API();
try {
    $api->processApi();
} catch (Exception $e) {
    $api->die($e);
}
