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
foreach ($refs as $ref) {
    $ok = errors_set_status($ref, $status, $actor);
    $results[] = [
        'ref'  => strtoupper($ref),
        'state'=> $status,
        'ok'   => $ok,
    ];
}

$updated = array_filter($results, fn($r) => $r['ok'] === true);
$failed  = array_filter($results, fn($r) => $r['ok'] === false);

api_json([
    'status'  => empty($failed) ? 'success' : 'partial',
    'error'   => empty($failed) ? '' : count($failed) . ' reference(s) not found.',
    'updated' => count($updated),
    'failed'  => count($failed),
    'results' => $results,
], 200);
