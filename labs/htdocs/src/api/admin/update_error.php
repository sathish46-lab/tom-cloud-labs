<?php
/**
 * POST /api/admin/update_error
 *
 * Move one or more audited errors through the review queue:
 * open → acknowledged → resolved, or back to open to re-open it.
 *
 * Accepts a single `ref` or comma-separated `refs` for bulk updates.
 */
require_once __DIR__ . '/../../load.php';
require_once __DIR__ . '/../../utils/errors.php';

$admin = AuthMiddleware::requireAdmin();
AuthMiddleware::requireCsrf();

$status = trim((string)($_POST['status'] ?? ''));
if (!isset(error_statuses()[$status])) {
    api_json(['status' => 'error', 'error' => 'Invalid status.'], 400);
}

$rawRefs = trim((string)($_POST['refs'] ?? $_POST['ref'] ?? ''));
$refs    = array_filter(array_map('trim', explode(',', $rawRefs)));
if (empty($refs)) {
    api_json(['status' => 'error', 'error' => 'Missing reference(s).'], 400);
}

$actor = (string)($admin->getEmail() ?? '');
$results = [];
$totalModified = 0;
$failedRefs  = [];
foreach ($refs as $ref) {
    $modified = (int)errors_set_status($ref, $status, $actor);
    if ($modified > 0) {
        $totalModified += $modified;
        $results[] = [
            'ref'       => strtoupper($ref),
            'state'     => $status,
            'modified'  => $modified,
            'ok'        => true,
        ];
    } else {
        $failedRefs[] = strtoupper($ref);
        $results[] = [
            'ref'  => strtoupper($ref),
            'state'=> $status,
            'ok'   => false,
        ];
    }
}

api_json([
    'status'  => empty($failedRefs) ? 'success' : 'partial',
    'error'   => empty($failedRefs) ? '' : count($failedRefs) . ' reference(s) not found.',
    'updated' => $totalModified,
    'failed'  => count($failedRefs),
    'results' => $results,
], 200);
