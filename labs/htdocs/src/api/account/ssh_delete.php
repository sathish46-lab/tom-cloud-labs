<?php
require_once __DIR__ . '/../../../src/load.php';

$user = AuthMiddleware::requireAuth();

// Accept both JSON (application/json) and FormData (multipart/form-data)
// The frontend sends FormData with field name 'key_id'; support 'id' too for compatibility.
$rawInput = file_get_contents('php://input');
$data = json_decode($rawInput, true);

if ($data === null || !is_array($data)) {
    $data = $_POST;
}

$keyId = $data['key_id'] ?? ($data['id'] ?? null);

// Validate presence and type
if (!$keyId || !is_string($keyId) || trim($keyId) === '') {
    api_json(
        ['status' => 'error', 'error' => 'Missing or invalid key ID'],
        400,
    );
}

// Validate ObjectId format by attempting construction.
// isValid() is not available in older driver versions; catch the exception instead.
try {
    $keyObjectId = new MongoDB\BSON\ObjectId($keyId);
} catch (MongoDB\Driver\Exception\InvalidArgumentException $e) {
    api_json(['status' => 'error', 'error' => 'Invalid key ID format'], 400);
}

$db = DatabaseConnection::getDefaultDatabase();

// Verify the key exists, belongs to this user, and is not already deleted.
// Query by username (not user_id) because user_id is missing on older keys.
// This prevents IDOR (deleting another user's key) and double-delete errors.
$existingKey = $db->ssh_keys->findOne(
    [
        '_id' => $keyObjectId,
        'username' => $user->getUsername(),
        'status' => ['$ne' => 'deleted'],
    ],
    ['_id' => 1, 'public_key' => 1, 'title' => 1],
);

if (!$existingKey) {
    api_json(
        [
            'status' => 'error',
            'error' => 'SSH key not found or already revoked',
        ],
        404,
    );
}

// Soft-delete: mark as deleted with audit trail. Never physically remove
// the record so audit history is preserved.
$updateResult = $db->ssh_keys->updateOne(
    ['_id' => $keyObjectId],
    [
        '$set' => [
            'status' => 'deleted',
            'deleted_at' => new MongoDB\BSON\UTCDateTime(),
            'deleted_by' => $user->getEmail(),
        ],
    ],
);

if (!$updateResult->getModifiedCount()) {
    api_json(
        [
            'status' => 'error',
            'error' => 'Failed to revoke key; no changes applied',
        ],
        500,
    );
}

// Re-sync all containers so the deleted key is removed from authorized_keys.
// escapeshellarg prevents shell injection; username is validated by AuthMiddleware.
shell_exec('sudo labsctl syncuser ' . escapeshellarg($user->getUsername()));

api_json(
    [
        'status' => 'success',
        'message' => 'SSH key revoked successfully',
        'key_id' => (string) $keyId,
    ],
    200,
);
