<?php
/**
 * MCP OAuth 2.1 Authorization Server Metadata
 * Discovery document per RFC 8414
 */

require_once __DIR__ . '/../../load.php';

header('Cache-Control: public, max-age=86400'); // Cache for 24 hours

// Only allow GET requests
if ($_SERVER['REQUEST_METHOD'] !== 'GET') {
    header('Allow: GET');
api_json(['error' => 'Method not allowed'], 405);
}

require_once __DIR__ . '/../../lib/core/MCPOAuth.class.php';

// Base URL must come from MCP_PUBLIC_URL, never from the request scheme
// or Host header (Traefik terminates TLS; Apache sees http).
$baseUrl = getenv('MCP_PUBLIC_URL');
if (!$baseUrl) {
    http_response_code(500);
    header('Content-Type: application/json');
    echo json_encode(['error' => 'MCP_PUBLIC_URL is not configured']);
    exit;
}

$metadata = MCPOAuth::getServerMetadata($baseUrl);

api_json($metadata, 200);
