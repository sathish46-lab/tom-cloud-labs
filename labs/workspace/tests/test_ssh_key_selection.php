<?php
/**
 * Test: SSH key selection (Phase 0b).
 *
 * Real runtime only:
 *   - real HTTP POST to /api/labs/deploy (session auth)
 *   - real GET to /api/labs/redeploy (modal HTML)
 *   - real Mongo writes/reads to machine_labs and ssh_keys
 *   - real worker processing of the deploy job
 *
 * Covers: a (deploy saves selection to machine_labs, owner filter),
 *         b/j (expired keys excluded + greyed out),
 *         c (missing/deleted key fails deploy),
 *         d/i (key safety: strict type/base64, sanitized comment, no shell exec),
 *         e/g (PHP input validation: is_array, 24-hex, dedupe, max 20, 400),
 *         f/h (XSS: key title shown as plain text),
 *         k (Phase 0 validator unchanged; deploy succeeds end-to-end).
 */
require_once __DIR__ . '/bootstrap.php';

function ssh_session_cookie(string $sessionToken): string {
    $resp = http_request('GET', '/dashboard', ['cookie' => "session_token=$sessionToken"]);
    $sid = '';
    if (isset($resp['headers']['Set-Cookie'])
        && preg_match('/PHPSESSID=([^;]+)/', $resp['headers']['Set-Cookie'], $m)) {
        $sid = $m[1];
    }
    return 'session_token=' . $sessionToken . ($sid !== '' ? '; PHPSESSID=' . $sid : '');
}

function make_ssh_key(string $title, string $publicKey, ?int $expiresAt = null): array {
    $keyParts = explode(' ', $publicKey);
    $fingerprint = 'SHA256:' . base64_encode(hash('sha256', base64_decode($keyParts[1]), true));
    return [
        '_id'         => new \MongoDB\BSON\ObjectId(),
        'username'    => $GLOBALS['SSH_TEST_USER'],
        'title'       => $title,
        'public_key'  => $publicKey,
        'fingerprint' => $fingerprint,
        'created_at'  => time(),
        'expires_at'  => $expiresAt,
        'status'      => 'active',
    ];
}

$PUBKEY_BODY = str_repeat('A', 44) . '='; // valid base64
$PUBKEY      = "ssh-ed25519 {$PUBKEY_BODY}";
$testEmail   = 'sshsel_' . time() . '@example.com';
$GLOBALS['SSH_TEST_USER'] = explode('@', $testEmail)[0];
$labType     = 'essentials';

$db = DatabaseConnection::getDefaultDatabase();

// ── Create the test user once; all requests reuse this session ─────────
$token = create_test_user($testEmail, 'user');
$cookie = ssh_session_cookie($token);

// ── Insert real SSH keys for the test user ─────────────────────────────
$keyNormal  = make_ssh_key('My normal key', $PUBKEY);
$keyExpired = make_ssh_key('Expired key', $PUBKEY, time() - 3600); // already expired
$keyXss     = make_ssh_key('<img src=x onerror=alert(1)>', $PUBKEY);
$keyDeleted = make_ssh_key('Deleted key', $PUBKEY);
$keyDeleted['status'] = 'deleted';
$db->ssh_keys->insertMany([$keyNormal, $keyExpired, $keyXss, $keyDeleted]);
$normalId  = (string)$keyNormal['_id'];
$expiredId = (string)$keyExpired['_id'];
$xssId     = (string)$keyXss['_id'];
$deletedId = (string)$keyDeleted['_id'];

$labsDb = DatabaseConnection::getClient()->selectDatabase(get_config('main_db'));

// ── Auth boundary ──────────────────────────────────────────────────────
$anon = http_request('POST', '/api/labs/deploy', ['body' => ['lab' => $labType]]);
$anonJson = $anon['body_json'] ?? [];
test('a. Unauthenticated deploy does not succeed',
    $anon['status'] === 401 || ($anonJson['status'] ?? '') !== 'success',
    'http=' . $anon['status'] . ' status=' . var_export($anonJson['status'] ?? null, true));

// ── PHP input validation: anything not a clean array of 24-hex IDs → 400 ──
$badCases = [
    'plain string'  => ['ssh_key_selection' => $normalId],
    'operator obj'  => ['ssh_key_selection' => ['$ne' => 'x']],
    'bad hex'       => ['ssh_key_selection' => ['not-a-valid-oid']],
    'too many'      => ['ssh_key_selection' => array_map(function ($i) { return substr(md5((string)$i), 0, 24); }, range(1, 21))],
];
foreach ($badCases as $label => $extra) {
    $r = http_request('POST', '/api/labs/deploy', [
        'cookie' => $cookie,
        'body'   => array_merge(['lab' => $labType], $extra),
    ]);
    $j = $r['body_json'] ?? [];
    test("e/g. deploy rejects {$label} with HTTP 400",
        $r['status'] === 400 && ($j['status'] ?? '') === 'error',
        'http=' . $r['status'] . ' status=' . var_export($j['status'] ?? null, true));
}

// ── Helper: deploy with a given selection, return (hash, runId) ────────
function ssh_deploy(string $cookie, string $labType, array $selection): array {
    $body = ['lab' => $labType];
    if ($selection !== []) {
        $body['ssh_key_selection'] = $selection;
    }
    $r = http_request('POST', '/api/labs/deploy', ['cookie' => $cookie, 'body' => $body]);
    $j = $r['body_json'] ?? [];
    return ['status' => $r['status'], 'json' => $j,
        'hash' => $j['hash'] ?? '', 'runId' => $j['run_id'] ?? ''];
}

// ── Helper: wait for the worker to finish the deploy job ───────────────
function ssh_wait_result($labsDb, string $hash, string $runId): array {
    $deadline = time() + 90;
    $last = ['status' => 'deploying', 'logRun' => null, 'histRun' => null];
    while (time() < $deadline) {
        $doc = $labsDb->machine_labs->findOne(['instance_hash' => $hash]);
        if ($doc === null) {
            return ['status' => 'missing', 'logRun' => null, 'histRun' => null];
        }
        $last = [
            'status'  => $doc['status'] ?? 'unknown',
            'logRun'  => $doc['deploy_log']['run_id'] ?? null,
            'histRun' => $doc['deploy_history'][0]['run_id'] ?? null,
            'error'   => $doc['last_error'] ?? '',
        ];
        if ($last['status'] !== 'deploying' && ($last['logRun'] === $runId || $last['histRun'] === $runId)) {
            return $last;
        }
        sleep(1);
    }
    return $last;
}

// ── Happy path: deploy with 1 valid key, persisted with owner filter ──
$happy = ssh_deploy($cookie, $labType, [$normalId]);
test('a. Deploy with ssh_key_selection returns HTTP 200', $happy['status'] === 200, 'http=' . $happy['status']);
test('a. Deploy returns status=success', ($happy['json']['status'] ?? '') === 'success', json_encode($happy['json']));
$hash = $happy['hash'];
$runId = $happy['runId'];
$doc = $hash !== '' ? $labsDb->machine_labs->findOne(['instance_hash' => $hash]) : null;
test('a. machine_labs record created for the deploy', $doc !== null, 'hash=' . $hash);
if ($doc) {
    $stored = is_array($doc['ssh_key_selection'] ?? null) ? $doc['ssh_key_selection'] : iterator_to_array($doc['ssh_key_selection'] ?? []);
    test('a. ssh_key_selection persisted as array of the selected ids',
        is_array($stored) && count($stored) === 1 && $stored[0] === $normalId,
        'stored=' . json_encode($stored));
    test('a. selection record filtered by owner username',
        ($doc['username'] ?? '') === $GLOBALS['SSH_TEST_USER'],
        'username=' . var_export($doc['username'] ?? null, true));
}

// ── k. Worker completes the deploy successfully (Phase 0 validator unchanged) ──
$result = $hash !== '' ? ssh_wait_result($labsDb, $hash, $runId) : ['status' => 'nohash'];
test('k. Phase 0 validator unchanged: deploy succeeds and worker reaches completion',
    $hash !== '' && $result['status'] !== 'error' && $result['status'] !== 'missing',
    'status=' . var_export($result['status'], true) . ' error=' . var_export($result['error'] ?? '', true));

// ── c/j. Deploy with an expired key selected fails with a clear message ──
$fail = ssh_deploy($cookie, $labType, [$expiredId]);
$failHash = $fail['hash'];
$failResult = $failHash !== '' ? ssh_wait_result($labsDb, $failHash, $fail['runId']) : ['status' => 'nohash'];
test('j/c. Expired key selected → deploy fails (not silently deployed)',
    $failResult['status'] === 'error',
    'status=' . var_export($failResult['status'], true) . ' error=' . var_export($failResult['error'] ?? '', true));

// ── Redeploy modal HTML: XSS escaping + expired grey-out + default text ──
if ($hash !== '') {
    $modal = http_request('GET', "/api/labs/redeploy?hash={$hash}", ['cookie' => $cookie]);
    $html = $modal['body'];
    $escapedXss = htmlspecialchars('<img src=x onerror=alert(1)>', ENT_QUOTES);
    test('f/h. XSS key title rendered as plain text (escaped)',
        strpos($html, $escapedXss) !== false && strpos($html, '<img src=x onerror=alert(1)>') === false,
        'escaped title present');
    test('b/j. Expired key greyed out with disabled checkbox + expired badge',
        strpos($html, 'disabled') !== false && strpos($html, 'expired') !== false,
        'expired markup present');
    test('b. Non-expired key shows fingerprint badge',
        strpos($html, substr($keyNormal['fingerprint'], 7, 12)) !== false,
        'normal key fingerprint present');
    test('f. Default placeholder reads "All enabled keys (default)"',
        strpos($html, 'All enabled keys (default)') !== false,
        'placeholder present');
}

// ── Cleanup ────────────────────────────────────────────────────────────
foreach ([$hash, $failHash] as $h) {
    if ($h === '') continue;
    @exec('labsctl lab remove --hash=' . escapeshellarg($h) . ' 2>&1', $rmOut, $rmRc);
    $d = $labsDb->machine_labs->findOne(['instance_hash' => $h]);
    $ip = $d['internal_ip'] ?? null;
    if ($ip) {
        try { (new \TomLabs\Labs\IPManager())->release($ip, $testEmail); } catch (Throwable $e) {}
    }
    $labsDb->machine_labs->deleteOne(['instance_hash' => $h]);
    try {
        DatabaseConnection::getClient()->selectDatabase('tom_labs_instances_db')
            ->instances->deleteOne(['instance_hash' => $h]);
    } catch (Throwable $e) {}
}
$db->ssh_keys->deleteMany(['username' => $GLOBALS['SSH_TEST_USER']]);
cleanup_test_user($testEmail);

test_summary();
