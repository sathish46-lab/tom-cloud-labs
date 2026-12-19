<?php
/**
 * POST /api/admin/permanent_delete_user
 *
 * Permanently removes a deleted user's snapshot record — the snapshot document
 * itself (and optionally the archived home folder) — so the account can never
 * be restored again. Admin-only; requires CSRF.
 */
require_once __DIR__ . '/../../load.php';
require_once __DIR__ . '/../../utils/user_delete.php';

$admin = AuthMiddleware::requireAdmin();
AuthMiddleware::requireCsrf();

$snapshotId = trim($_POST['id'] ?? '');
$confirm    = trim($_POST['confirm'] ?? '');

if (!preg_match('/^[a-f0-9]{24}$/', $snapshotId)) {
    api_json(['status' => 'error', 'error' => 'Invalid snapshot id'], 400);
}

$db = DatabaseConnection::getDefaultDatabase();
$snap = $db->deleted_users->findOne(['_id' => new MongoDB\BSON\ObjectId($snapshotId)]);
if (!$snap) {
    api_json(['status' => 'error', 'error' => 'Snapshot not found'], 400);
}

$email = (string)($snap['email'] ?? '');
if (!hash_equals('PERMANENT DELETE ' . $email, $confirm)) {
    api_json(['status' => 'error', 'error' => 'Type exactly: PERMANENT DELETE ' . $email], 400);
}

// Remove the archived home folder if it still exists under .deleted/
$files = $snap['snapshot']['files'] ?? [];
$files = is_array($files) ? $files : (array)$files;
$backupPath = $files['backup_path'] ?? '';
if ($backupPath !== '' && is_dir($backupPath)) {
    try {
        @shell_exec('rm -rf ' . escapeshellarg($backupPath) . ' 2>/dev/null');
    } catch (Throwable $e) {
        error_log('permanent_delete_user home cleanup: ' . $e->getMessage());
    }
}

try {
    $res = $db->deleted_users->deleteOne(['_id' => new MongoDB\BSON\ObjectId($snapshotId)]);
    if ($res->getDeletedCount() === 0) {
        api_json(['status' => 'error', 'error' => 'Snapshot could not be removed'], 400);
    }
} catch (Throwable $e) {
    error_log('permanent_delete_user delete: ' . $e->getMessage());
    api_json(['status' => 'error', 'error' => 'Failed to remove snapshot: ' . $e->getMessage()], 400);
}

try {
    AuditLog::log('permanent_delete_user', 'user', $email, [
        'snapshot_id' => $snapshotId,
        'home_removed' => $backupPath !== '',
    ], (string)($admin->getUserId() ?? ''));
} catch (Throwable $e) {
    error_log('permanent_delete_user audit: ' . $e->getMessage());
}

api_json(['status' => 'success', 'message' => 'Account permanently deleted — cannot be restored.'], 200);
