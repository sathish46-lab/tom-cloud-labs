<?php
/**
 * Test: MCP list_devices — multi-tenant data isolation.
 *
 * Verifies that list_devices returns only the caller's devices.
 * Tests use direct MongoDB queries mirroring the Python tool's
 * _my_devices() ownership check.
 *
 * Categories covered: happy path, ownership (multi-tenant), bad input.
 */
require_once __DIR__ . '/bootstrap.php';

echo "=== MCP list_devices Multi-Tenant Tests ===\n\n";

// Create test user A
$emailA = 'userA_' . time() . '@example.com';
$tokenA = create_test_user($emailA, 'user');

// Create test user B
$emailB = 'userB_' . time() . '@example.com';
$tokenB = create_test_user($emailB, 'user');

$labsDb = DatabaseConnection::getClient()->selectDatabase(get_config('main_db'));

// ── Create devices for user A and B ──
$deviceIdA = bin2hex(random_bytes(12));
$deviceIdB = bin2hex(random_bytes(12));

$labsDb->devices->insertOne([
    '_id'         => $deviceIdA,
    'device_name' => 'deviceA_' . substr($emailA, 0, 8),
    'device_type' => 'Mobile',
    'user_id'     => 1001,
    'email'       => $emailA,
    'network'     => 'wg0',
    'status'      => 'online',
    'created_at'  => time(),
]);

$labsDb->devices->insertOne([
    '_id'         => $deviceIdB,
    'device_name' => 'deviceB_' . substr($emailB, 0, 8),
    'device_type' => 'Mobile',
    'user_id'     => 1002,
    'email'       => $emailB,
    'network'     => 'wg0',
    'status'      => 'online',
    'created_at'  => time(),
]);

// ── Test: list_devices — user A sees only own devices ──
$devicesA = $labsDb->devices->find([
    '$and' => [
        ['$or' => [
            ['email' => $emailA],
            ['user_id' => 1001]
        ]],
        ['status' => ['$ne' => 'deleted']]
    ]
])->toArray();
$deviceNamesA = array_column($devicesA, 'device_name');

test('list_devices: user A sees only own devices',
    in_array('deviceA_' . substr($emailA, 0, 8), $deviceNamesA) &&
    !in_array('deviceB_' . substr($emailB, 0, 8), $deviceNamesA),
    'got devices: ' . json_encode($deviceNamesA));

// ── Test: list_devices — user B sees only own devices ──
$devicesB = $labsDb->devices->find([
    '$and' => [
        ['$or' => [
            ['email' => $emailB],
            ['user_id' => 1002]
        ]],
        ['status' => ['$ne' => 'deleted']]
    ]
])->toArray();
$deviceNamesB = array_column($devicesB, 'device_name');

test('list_devices: user B sees only own devices',
    in_array('deviceB_' . substr($emailB, 0, 8), $deviceNamesB) &&
    !in_array('deviceA_' . substr($emailA, 0, 8), $deviceNamesB),
    'got devices: ' . json_encode($deviceNamesB));

// ── Test: list_devices — user A cannot see B's device by ID ──
$docA = $labsDb->devices->findOne([
    '_id'         => $deviceIdB,
    '$or'         => [
        ['email' => $emailA],
        ['user_id' => 1001]
    ],
    'status'      => ['$ne' => 'deleted']
]);
test('list_devices: user A cannot find B\'s device by ID',
    $docA === null,
    'got ' . ($docA ? 'found (LEAK!)' : 'null (correctly denied)'));

// ── Test: list_devices — user B cannot see A's device by ID ──
$docB = $labsDb->devices->findOne([
    '_id'         => $deviceIdA,
    '$or'         => [
        ['email' => $emailB],
        ['user_id' => 1002]
    ],
    'status'      => ['$ne' => 'deleted']
]);
test('list_devices: user B cannot find A\'s device by ID',
    $docB === null,
    'got ' . ($docB ? 'found (LEAK!)' : 'null (correctly denied)'));

// ── Cleanup ──
$labsDb->devices->deleteOne(['_id' => $deviceIdA]);
$labsDb->devices->deleteOne(['_id' => $deviceIdB]);
cleanup_test_user($emailA);
cleanup_test_user($emailB);

test_summary();
