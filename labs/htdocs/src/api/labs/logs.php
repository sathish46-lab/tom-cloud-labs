<?php
/**
 * GET /api/labs/logs?hash=INSTANCE_HASH&after=SEQ[&run_id=RUN]
 *
 * Gap-fill endpoint for the live log console (STOMP has no replay):
 * when the browser (re)subscribes to logs.<hash>, it calls this once to
 * recover lines emitted while its WebSocket was disconnected. Not a
 * polling endpoint — one fetch per (re)connect only.
 *
 * Source of truth mid-run: per-run file /var/log/labsctl/runs/<run>.log.
 * A recent, matching Mongo log document is the fallback when that file is
 * unavailable. Both sources are accessed only after lab ownership is checked.
 */
require_once __DIR__ . '/../../../src/load.php';

$user = AuthMiddleware::requireAuth();

$hash     = trim($_GET['hash'] ?? '');
$runParam = trim($_GET['run_id'] ?? '');
$after    = $_GET['after'] ?? '-1';

if ($hash === '' || !preg_match('/^[a-f0-9]{32}$/i', $hash)) {
    api_json(['success' => false, 'error' => 'Invalid hash'], 400);
}
if (!is_numeric($after)) {
    api_json(['success' => false, 'error' => 'Invalid after'], 400);
}
if ($runParam !== '' && !preg_match('/^[A-Za-z0-9._-]{1,80}$/', $runParam)) {
    api_json(['success' => false, 'error' => 'Invalid run_id'], 400);
}
$after = (int)$after;

try {
    $db   = DatabaseConnection::getClient()->selectDatabase('tom_labs_db');
    $inst = $db->machine_labs->findOne(
        ['instance_hash' => $hash],
        ['projection' => [
            'user_id' => 1,
            'deploy_run_id' => 1,
            'status' => 1,
            'deploy_history' => ['$slice' => 50],
        ]]
    );

    if (!$inst) {
        api_json(['success' => false, 'error' => 'Lab not found'], 404);
    }

    // Ownership (string-compare across the storage kinds in the wild:
    // numeric user_id on legacy users/documents, ObjectId on newer ones —
    // a strict PHP comparison 403s otherwise, breaking log gap-fill).
    $ownerId = (string)($inst['user_id'] ?? '');
    if ($ownerId === '' || $ownerId !== (string)$user->getUserId()) {
        api_json(['success' => false, 'error' => 'Access denied'], 403);
    }

    $knownRunIds = [$hash];
    $currentRunId = (string)($inst['deploy_run_id'] ?? '');
    if ($currentRunId !== '') {
        $knownRunIds[] = $currentRunId;
    }
    foreach (($inst['deploy_history'] ?? []) as $historyEntry) {
        $historyRunId = (string)(((array)$historyEntry)['run_id'] ?? '');
        if ($historyRunId !== '') {
            $knownRunIds[] = $historyRunId;
        }
    }
    if ($runParam !== '' && !in_array($runParam, $knownRunIds, true)) {
        api_json(['success' => false, 'error' => 'Run not found'], 404);
    }

    $runKey = $runParam !== '' ? $runParam : (string)($inst['deploy_run_id'] ?? '');
    if ($runKey === '') {
        $runKey = $hash;
    }

    $logDoc = $db->machine_labs->findOne(
        [
            'instance_hash' => $hash,
            '$or' => [
                ['deploy_log.run_id' => $runKey],
                ['build_log.run_id' => $runKey],
                ['ensure_log.run_id' => $runKey],
            ],
        ],
        ['projection' => ['deploy_log' => 1, 'build_log' => 1, 'ensure_log' => 1]]
    );
    $dbLog = null;
    foreach (['deploy_log', 'build_log', 'ensure_log'] as $logField) {
        $candidate = (array)($logDoc[$logField] ?? []);
        if ((string)($candidate['run_id'] ?? '') === $runKey) {
            $dbLog = $candidate;
            break;
        }
    }

    $file    = '/var/log/labsctl/runs/' . $runKey . '.log';
    $missing = !is_file($file);
    $lines   = [];
    $lastSeq = -1;
    $source  = $missing ? 'none' : 'file';
    $sequenceExact = true;

    if (!$missing) {
        $raw = @file($file, FILE_IGNORE_NEW_LINES | FILE_SKIP_EMPTY_LINES);
        if ($raw === false) {
            $raw = [];
            $missing = true;
            $source = 'none';
        }
        $total = count($raw);
        if ($total > 2000) {
            $after = max($after, $total - 2000);
        }
        foreach ($raw as $i => $line) {
            $lastSeq = $i;
            if ($i > $after) {
                $lines[] = ['seq' => $i, 'log' => $line];
            }
        }
    }

    $dbLogFresh = false;
    if ($missing && $dbLog !== null) {
        $createdAt = is_numeric($dbLog['created_at'] ?? null) ? (int)$dbLog['created_at'] : 0;
        $age = time() - $createdAt;
        $dbLogFresh = $createdAt > 0 && $age >= 0 && $age < 180;

        if ($dbLogFresh) {
            $savedLogs = array_values(array_slice((array)($dbLog['logs'] ?? []), -200));
            $savedSeqs = array_values(array_slice((array)($dbLog['log_seqs'] ?? []), -200));
            $hasExactSeqs = count($savedLogs) > 0 && count($savedSeqs) === count($savedLogs);

            if ($hasExactSeqs) {
                foreach ($savedSeqs as $seq) {
                    if (!is_int($seq) || $seq < 0) {
                        $hasExactSeqs = false;
                        break;
                    }
                }
            }

            // Older DB records have no per-line sequence metadata. They are
            // safe to display only on a fresh page with no saved watermark.
            if ($hasExactSeqs || ($after < 0 && count($savedLogs) > 0)) {
                foreach ($savedLogs as $index => $logLine) {
                    if (!is_string($logLine)) {
                        continue;
                    }
                    if (!$hasExactSeqs) {
                        $sequenceExact = false;
                        $lines[] = ['seq' => null, 'log' => $logLine];
                        continue;
                    }
                    $seq = $savedSeqs[$index];
                    $lastSeq = max($lastSeq, $seq);
                    if ($seq > $after) {
                        $lines[] = ['seq' => $seq, 'log' => $logLine];
                    }
                }
                $source = 'database';
            }
        }
    }

    // Replay only while the run is active, or while its file/database snapshot
    // is fresh (covers a reconnect landing just after the run finished).
    $freshFile = !$missing && (time() - filemtime($file)) < 180;
    $active = (($inst['status'] ?? '') === 'deploying') || $freshFile || $source === 'database';

    // Return stored log lines whenever data is available (file persists 7 days,
    // DB snapshot is fresh) — not only while the run is mid-deploy. Ownership
    // is already checked above, so this is safe for historical viewing.
    $hasLines = ($source !== 'none') && count($lines) > 0;

    api_json([
        'success'  => true,
        'run_id'   => $runKey,
        'active'   => $active,
        'missing'  => $missing,
        'source'   => $source,
        'sequence_exact' => $sequenceExact,
        'after'    => $after,
        'last_seq' => $lastSeq,
        'lines'    => $hasLines ? $lines : [],
    ], 200);
} catch (Exception $e) {
    errors_report(['context' => 'labs/logs', 'message' => 'Logs API Error: ' . $e->getMessage()]);
    api_json(['success' => false, 'error' => 'Internal server error'], 500);
}
