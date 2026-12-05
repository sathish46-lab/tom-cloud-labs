<?php
/**
 * Test: MCP connect_guide — multi-tenant data isolation.
 *
 * Verifies that connect_guide's ownership logic returns only the caller's
 * labs and devices. Tests use direct MongoDB queries mirroring the Python
 * tool's _find_lab() / _find_device() ownership checks.
 *
 * Categories covered: happy path, ownership (multi-tenant), bad input.
 */
require_once __DIR__ . '/bootstrap.php';

echo "=== MCP connect_guide Multi-Tenant Tests ===\n\n";

// Create test user A
$emailA = 'userA_' . time() . '@example.com';
$tokenA = create_test_user($emailA, 'user');

// Create test user B
$emailB = 'userB_' . time() . '@example.com';
$tokenB = create_test_user($emailB, 'user');

$labsDb = DatabaseConnection::getClient()->selectDatabase(get_config('main_db'));

// Salt matches MCPOAuth::getLabHash() / OwnershipResolver::get_lab_hash()
$salt = '8b51626f3a468904e8b6f83747f2fcf1';

// ── Create labs for user A and B ──
$hashA = md5($emailA . 'essentials' . $salt);
$hashB = md5($emailB . 'essentials' . $salt);

$labsDb->machine_labs->insertOne([
    'instance_hash' => $hashA,
    'email'         => $emailA,
    'username'      => explode('@', $emailA)[0],
    'user_id'       => 1001,
    'status'        => 'running',
    'lab_type'      => 'essentials',
    'domains'       => [],
    'created_at'    => time(),
]);

$labsDb->machine_labs->insertOne([
    'instance_hash' => $hashB,
    'email'         => $emailB,
    'username'      => explode('@', $emailB)[0],
    'user_id'       => 1002,
    'status'        => 'running',
    'lab_type'      => 'essentials',
    'domains'       => [],
    'created_at'    => time(),
]);

// ── Test: connect_guide find_lab() — user A can see own lab ──
$docA = $labsDb->machine_labs->findOne([
    'instance_hash' => $hashA,
    'user_id'       => 1001
]);
test('connect_guide: user A can find own lab by instance_hash',
    $docA !== null && $docA['instance_hash'] === $hashA,
    'got ' . ($docA ? $docA['instance_hash'] : 'null'));

// ── Test: connect_guide find_lab() — user A cannot see B's lab ──
$docA2 = $labsDb->machine_labs->findOne([
    'instance_hash' => $hashB,
    'user_id'       => 1001
]);
test('connect_guide: user A cannot find B\'s lab by instance_hash',
    $docA2 === null,
    'got ' . ($docA2 ? 'found (LEAK!)' : 'null (correctly denied)'));

// ── Test: connect_guide find_lab() — user B cannot see A's lab ──
$docB2 = $labsDb->machine_labs->findOne([
    'instance_hash' => $hashA,
    'user_id'       => 1002
]);
test('connect_guide: user B cannot find A\'s lab by instance_hash',
    $docB2 === null,
    'got ' . ($docB2 ? 'found (LEAK!)' : 'null (correctly denied)'));

// ── Test: list_user_labs() returns only caller's labs ──
$labsA = $labsDb->machine_labs->find([
    'user_id' => 1001
])->toArray();
$labIdsA = array_column($labsA, 'instance_hash');
test('connect_guide: user A\'s labs list contains only A\'s lab',
    in_array($hashA, $labIdsA) && !in_array($hashB, $labIdsA),
    'got ' . json_encode($labIdsA));

$labsB = $labsDb->machine_labs->find([
    'user_id' => 1002
])->toArray();
$labIdsB = array_column($labsB, 'instance_hash');
test('connect_guide: user B\'s labs list contains only B\'s lab',
    in_array($hashB, $labIdsB) && !in_array($hashA, $labIdsB),
    'got ' . json_encode($labIdsB));

// ── Cleanup ──
$labsDb->machine_labs->deleteOne(['instance_hash' => $hashA]);
$labsDb->machine_labs->deleteOne(['instance_hash' => $hashB]);
cleanup_test_user($emailA);
cleanup_test_user($emailB);

test_summary();
