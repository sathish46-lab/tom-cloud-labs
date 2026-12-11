<?php
/**
 * Pause Lab API
 * Freezes the container - zero CPU, memory preserved, network kept
 * Resume is instant
 *
 * Runs through labsctl, never a bare docker call: www-data has no docker
 * socket access here, and the engine owns routing (while paused, lab domains
 * point at the branded down page instead of Traefik's 502).
 */
require_once __DIR__ . '/../../../src/load.php';

$user = AuthMiddleware::requireAuth();

$labName = $_POST['lab'] ?? 'essentials';

/**
 * Container is present in the database but not actually running (exited /
 * missing / database status lies). Sits outside the normal exception flow so
 * the user gets an actionable message instead of raw engine internals.
 */
class LabNotUsableException extends Exception {}

try {
    $instanceHash = $user->getLabHash($labName);

    $db = DatabaseConnection::getDefaultDatabase();
    $col = $db->machine_labs;

    $inst = $col->findOne(['instance_hash' => $instanceHash]);
    if (!$inst) {
        throw new LabNotUsableException("Lab not found");
    }

    // The stored status can be stale (crash / manual stop outside the UI) —
    // the engine check below is the source of truth.
    if (($inst['status'] ?? 'unknown') !== 'running') {
        throw new LabNotUsableException("Lab must be running to pause");
    }

    // 1. Freeze the container via labsctl (engine owns docker + Traefik)
    $cmd = sprintf(
        'timeout 60 sudo /usr/bin/python3 /opt/labs-control-panel/labsctl.py lab pause --hash=%s --user=%s 2>&1',
        escapeshellarg($instanceHash),
        escapeshellarg($user->getUsername())
    );
    $output = [];
    $returnCode = 0;
    exec($cmd, $output, $returnCode);

    if ($returnCode === 3) {
        throw new LabNotUsableException("Lab container is not active");
    }
    if ($returnCode !== 0) {
        throw new Exception("labsctl lab pause failed (rc={$returnCode})");
    }

    // 2. Audit trail only — labsctl owns the status field
    $col->updateOne(
        ['instance_hash' => $instanceHash],
        [
            '$push' => [
                'activity_log' => [
                    '$each' => [
                        [
                            'action' => 'Paused',
                            'user' => $user->getUsername(),
                            'timestamp' => time(),
                            'type' => 'lab'
                        ]
                    ],
                    '$position' => 0,
                    '$slice' => 50
                ]
            ]
        ]
    );

    api_json([
        'status' => 'success',
        'message' => 'Lab paused successfully',
        'hash' => $instanceHash,
        'lab' => $labName
    ], 200);

} catch (LabNotUsableException $e) {
    error_log('[labs/pause] lab not usable: ' . $e->getMessage());
    api_json([
        'status' => 'error',
        'code' => 'lab_broken',
        'message' => 'Somehow the lab is broken. Redeploy it to continue learning.'
    ], 409);
} catch (Exception $e) {
    api_json([
        'status' => 'error',
        'error' => errors_from_exception($e, 'labs/pause')['error']
    ], 500);
}
