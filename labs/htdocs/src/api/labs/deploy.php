<?php
require_once __DIR__ . '/../../../src/load.php';
require_once __DIR__ . '/../../lib/core/RabbitClient.class.php';

use TomLabs\Labs\IPManager;

$user = AuthMiddleware::requireAuth();

$email = $user->getEmail();
$labName = $_POST['lab'] ?? 'essentials';
$instanceHash = $user->getLabHash($labName);

// Unique per-run ID for THIS deploy invocation (kernel CSPRNG via
// /proc/sys/kernel/random/uuid — ~0.33ms). Distinguishes concurrent runs of
// the same lab (redeploy-during-deploy) and acts as an audit key in
// deploy_log / deploy_history. Falls back to PHP CSPRNG if proc unavailable.
$runId = @file_get_contents('/proc/sys/kernel/random/uuid');
$runId = is_string($runId) ? trim($runId) : '';
if ($runId === '') {
    $runId = bin2hex(random_bytes(16));
}

try {
    $db = DatabaseConnection::getClient()->selectDatabase('tom_labs_db');
    $col = $db->machine_labs;
    
    $ipManager = new IPManager();
    
    $rabbit = new RabbitClient();
    $log_topic = "logs." . $instanceHash;
    
    // Flat structure: query by instance_hash directly
    $inst = $col->findOne(['instance_hash' => $instanceHash]);
    $existing = $inst ?: null;

    // 1. CAPTURE NEW UI FIELDS
    $user_domains = $_POST['domains'] ?? []; 
    $expose_web = (isset($_POST['expose_web']) && filter_var($_POST['expose_web'], FILTER_VALIDATE_BOOLEAN));

    if (!empty($user_domains)) {
        $expose_web = true;
    }
    $code_domain = (!empty($_POST['code_domain'])) ? $_POST['code_domain'] : ($instanceHash . ".tomweb.shop");
    $gui_domain = (!empty($_POST['gui_domain_selector'])) ? $_POST['gui_domain_selector'] : ("gui-" . $instanceHash . ".tomweb.shop");
    
    // HTTP Proxies
    $httpProxies = $existing['http_proxies'] ?? [];
    if (\TomLabs\Labs\LabFeatures::supports($labName, 'http_proxies')) {
        if (isset($_POST['deploy_proxy_port']) && is_array($_POST['deploy_proxy_port']) && isset($_POST['deploy_proxy_domain']) && is_array($_POST['deploy_proxy_domain'])) {
            $httpProxies = [];
            foreach ($_POST['deploy_proxy_port'] as $idx => $port) {
                $port = (int)$port;
                $domain = trim((string)($_POST['deploy_proxy_domain'][$idx] ?? ''));
                if ($port > 0 && $port <= 65535 && !empty($domain)) {
                    $httpProxies[] = [
                        'port' => $port,
                        'domain' => $domain
                    ];
                }
            }
        }
    }
    
    // ssh_key_selection: array of key ObjectIds (24-hex), max 20, deduped.
    // Empty / absent => null => all enabled keys (default). Anything else => 400.
    $ssh_key_selection = null;
    $rawSshKeys = $_POST['ssh_key_selection'] ?? null;
    if ($rawSshKeys !== null && $rawSshKeys !== '') {
        if (!is_array($rawSshKeys)) {
            api_json(['status' => 'error', 'error' => 'ssh_key_selection must be an array of key IDs'], 400);
        }
        $cleaned = [];
        foreach ($rawSshKeys as $v) {
            if (!is_string($v) || !preg_match('/^[a-f0-9]{24}$/', $v)) {
                api_json(['status' => 'error', 'error' => 'Invalid SSH key ID'], 400);
            }
            $cleaned[$v] = true; // dedupe
        }
        if (count($cleaned) > 20) {
            api_json(['status' => 'error', 'error' => 'Maximum 20 SSH keys'], 400);
        }
        $ssh_key_selection = count($cleaned) > 0 ? array_keys($cleaned) : null;
    }
    
    // Compute docker_ip from internal_ip (last octet)
    // Uses labs_bridge network subnet 172.30.0.0/16
    $computeDockerIp = function($ip) {
        if (!$ip) return null;
        $parts = explode('.', $ip);
        $lastOctet = (int)$parts[3];
        // Avoid gateway IP (.1) — use .2 instead for first lab
        if ($lastOctet <= 1) $lastOctet = 2;
        return '172.30.0.' . $lastOctet;
    };

    if (!$existing || empty($existing['internal_ip'])) {
        // First deploy — reserve IP
        $selectedIp = $_POST['internal_ip'] ?? null;
        if ($selectedIp && $selectedIp !== 'new') {
            $internalIp = $ipManager->reserve($email, $user->getUserId(), $selectedIp);
        } else {
            $internalIp = $ipManager->reserve($email, $user->getUserId());
        }
        $dockerIp = $computeDockerIp($internalIp);
        
        $updateResult = $col->updateOne(
            ['instance_hash' => $instanceHash, 'username' => $user->getUsername()],
            ['$set' => [
                'user_id'       => $user->getUserId(),
                'email'         => $email,
                'username'      => $user->getUsername(),
                'instance_hash' => $instanceHash,
                'lab_type'      => $labName,
                'internal_ip'   => $internalIp, 
                'docker_ip'     => $dockerIp,
                'tunnel_ip'     => $internalIp,
                'domains'       => $user_domains,
                'code_domain'   => $code_domain,
                'gui_domain'    => $gui_domain,
                'expose_web'    => $expose_web,
                'http_proxies'  => $httpProxies,
                'ssh_key_selection' => $ssh_key_selection,
                'status'        => 'deploying',
                'deploy_run_id' => $runId,
                'created_at'    => time(),
                'storage_path'  => storage_base_path() . "/" . md5($user->getEmail())
            ],
            '$push' => [
                'activity_log'  => [
                    '$each' => [
                        [
                            'action' => 'Deployed',
                            'user' => $user->getUsername(),
                            'timestamp' => time(),
                            'type' => 'lab'
                        ]
                    ],
                    '$position' => 0
                ]
            ]],
            ['upsert' => true]
        );
        
        if (!$updateResult) { 
            throw new Exception('Failed to create lab record'); 
        }
        
    } else {
        // Redeploy — check if user selected different IP
        $selectedIp = $_POST['internal_ip'] ?? null;
        if ($selectedIp && $selectedIp !== 'new' && $selectedIp !== $existing['internal_ip']) {
            $internalIp = $ipManager->reserve($email, $user->getUserId(), $selectedIp);
        } else {
            if ($selectedIp === 'new') {
                $internalIp = $ipManager->reserve($email, $user->getUserId());
            } else {
                $internalIp = $existing['internal_ip'];
            }
        }
        $dockerIp = $computeDockerIp($internalIp);

        $col->updateOne(
            ['instance_hash' => $instanceHash, 'username' => $user->getUsername()],
            ['$set' => [
                'domains'      => $user_domains, 
                'expose_web'   => $expose_web,
                'code_domain'  => $code_domain,
                'gui_domain'   => $gui_domain,
                'http_proxies' => $httpProxies,
                'ssh_key_selection' => $ssh_key_selection,
                'storage_path' => storage_base_path() . "/" . md5($user->getEmail()),
                'internal_ip'  => $internalIp,
                'docker_ip'    => $dockerIp,
                'tunnel_ip'    => $internalIp,
                'status'       => 'deploying',
                'deploy_run_id' => $runId
            ],
            '$push' => [
                'activity_log' => [
                    '$each' => [
                        [
                            'action' => 'Redeployed',
                            'user' => $user->getUsername(),
                            'timestamp' => time(),
                            'type' => 'lab'
                        ]
                    ],
                    '$position' => 0,
                    '$slice' => 50
                ]
            ]]
        );
    }

    // UPDATE DOMAIN INVENTORY STATUS
    $domainsCol = $db->domains;
    $domainsCol->updateMany(
        ['user_id' => $user->getUserId()], 
        ['$set' => ['in_use' => false]]
    );

    if (!empty($user_domains) && $expose_web) {
        $domainsCol->updateMany(
            ['domain' => ['$in' => $user_domains], 'user_id' => $user->getUserId()],
            ['$set' => ['in_use' => true]]
        );
    }

    // Trigger Python Orchestrator via QUEUE
    $work = [
        'action' => 'deploy',
        'lab' => $labName, 
        'hash' => $instanceHash, 
        'user' => $user->getUsername(),
        'vsc_domain' => $code_domain,
        'run_id' => $runId,
    ];

    $rabbit->sendToQueue('labs_jobs', $work);

    // Stamp last_usage so admins can tell used IPs from assigned-but-never-deployed ones
    $ipManager->touchUsage($internalIp, 'Deployed ' . $labName, $labName);

    api_json([
        'status' => 'success',
        'message' => 'Deployment queued',
        'hash' => $instanceHash,
        'run_id' => $runId,
    ], 200);

} catch (Exception $e) {
    errors_report(['context' => 'labs/deploy', 'message' => "Deploy API Error: " . $e->getMessage()]);
    api_json(['status' => 'error', 'error' => errors_from_exception($e, 'labs/deploy')['error']], 500);
}
