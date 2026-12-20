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

if ($_SERVER['REQUEST_METHOD'] !== 'POST') {
    api_json(['status' => 'error', 'error' => 'Method not allowed'], 405);
}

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

if ((string)($snap['status'] ?? '') !== 'deleted') {
    api_json(['status' => 'error', 'error' => 'Snapshot is not in deleted state'], 409);
}

$email = (string)($snap['email'] ?? '');
if ($email !== '' && $email === (string)($admin->getEmail() ?? '')) {
    api_json(['status' => 'error', 'error' => 'Cannot permanently delete your own snapshot'], 409);
}

if (!hash_equals('PERMANENT DELETE ' . $email, $confirm)) {
    api_json(['status' => 'error', 'error' => 'Type exactly: PERMANENT DELETE ' . $email], 400);
}

// Remove the archived home folder if it still exists under .deleted/
$files = $snap['snapshot']['files'] ?? [];
$files = is_array($files) ? $files : (array)$files;
$backupPath = $files['backup_path'] ?? '';
$backupBase = user_delete_home_backup_root();
$isOk = false;
if ($backupPath !== '') {
    $real = realpath($backupPath);
    $isOk = $real !== false
        && is_dir($real)
        && str_starts_with($real, $backupBase . DIRECTORY_SEPARATOR);
    if ($isOk) {
        $it = new RecursiveDirectoryIterator($real, RecursiveDirectoryIterator::SKIP_DOTS);
        $rit = new RecursiveIteratorIterator($it, RecursiveIteratorIterator::CHILD_FIRST, RecursiveIteratorIterator::CATCH_GET_CHILD);
        foreach ($rit as $path) {
            $path->isDir() ? @rmdir($path->getPathname()) : @unlink($path->getPathname());
        }
        @rmdir($real);
    } else {
        error_log('permanent_delete_user home cleanup rejected path: ' . $backupPath);
        try {
            AuditLog::log('permanent_delete_user', 'user', $email, [
                'snapshot_id' => $snapshotId,
                'home_removed' => false,
                'home_rejected' => true,
                'home_path' => $backupPath,
            ], (string)($admin->getUserId() ?? ''));
        } catch (Throwable $e) {
            error_log('permanent_delete_user audit: ' . $e->getMessage());
        }
        api_json(['status' => 'error', 'error' => 'Backup path failed safety check'], 409);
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
        'home_removed' => $backupPath !== '' && $isOk,
    ], (string)($admin->getUserId() ?? ''));
} catch (Throwable $e) {
    error_log('permanent_delete_user audit: ' . $e->getMessage());
}

api_json(['status' => 'success', 'message' => 'Account permanently deleted — cannot be restored.'], 200);
