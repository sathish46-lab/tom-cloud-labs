<?php
// ============================================================================
// PHP Code & JSON Formatter Tool — interactive scan + fix
// Never touches quotes (' or ") or code logic in PHP files
// Usage: php labs/workspace/format_code.php
// ============================================================================

global $root;

// --- Configuration ---
$phpCsFixer = __DIR__ . '/../../php-cs-fixer.phar';
$configFile = __DIR__ . '/../../.php-cs-fixer.dist.php';

// Directories to scan for PHP files — scan ALL of labs/htdocs recursively
$phpDirs = [
    'labs/htdocs',
];

// Directories to scan for JSON files — scan ALL of labs/htdocs recursively
$jsonDirs = [
    'labs/htdocs',
];

// --- Helpers ---
function primary($msg) { echo "\033[1;34m{$msg}\033[0m\n"; }
function success($msg) { echo "\033[0;32m{$msg}\033[0m\n"; }
function error($msg)   { echo "\033[0;31m{$msg}\033[0m\n"; }
function warn($msg)    { echo "\033[0;33m{$msg}\033[0m\n"; }

function findPhpFiles(array $dirs, string $root): array {
    $files = [];
    $skipDirs = [
        'vendor',
        'node_modules',
        '.git',
        'cache',
        'var/cache',
        '.cache',
        'tmp',
        '.tmp',
        'build',
        'dist',
    ];
    foreach ($dirs as $dir) {
        $abs = $root . '/' . $dir;
        if (!is_dir($abs)) continue;
        $iterator = new RecursiveIteratorIterator(new RecursiveDirectoryIterator($abs, RecursiveDirectoryIterator::SKIP_DOTS));
        foreach ($iterator as $file) {
            // Skip any path containing a skip directory segment
            $path = $file->getPathname();
            $relPath = str_replace($root . '/', '', $path);
            $segments = explode('/', $relPath);
            $shouldSkip = false;
            foreach ($segments as $seg) {
                if (in_array($seg, $skipDirs, true)) {
                    $shouldSkip = true;
                    break;
                }
            }
            if ($shouldSkip) continue;
            if ($file->getExtension() === 'php') {
                $files[] = $path;
            }
        }
    }
    sort($files);
    return $files;
}

function findJsonFiles(array $dirs, string $root): array {
    $files = [];
    $skipDirs = [
        'vendor',
        'node_modules',
        '.git',
        'cache',
        'var/cache',
        '.cache',
        'tmp',
        '.tmp',
        'build',
        'dist',
    ];
    foreach ($dirs as $dir) {
        $abs = $root . '/' . $dir;
        if (!is_dir($abs)) continue;
        $iterator = new RecursiveIteratorIterator(new RecursiveDirectoryIterator($abs, RecursiveDirectoryIterator::SKIP_DOTS));
        foreach ($iterator as $file) {
            $path = $file->getPathname();
            $relPath = str_replace($root . '/', '', $path);
            $segments = explode('/', $relPath);
            $shouldSkip = false;
            foreach ($segments as $seg) {
                if (in_array($seg, $skipDirs, true)) {
                    $shouldSkip = true;
                    break;
                }
            }
            if ($shouldSkip) continue;
            if ($file->getExtension() === 'json') {
                $files[] = $path;
            }
        }
    }
    // Also check root-level json files (skip vendor/.git)
    foreach (glob($root . '/*.json') as $f) {
        $basename = basename($f);
        if (!in_array($basename, $skipDirs, true)) {
            $files[] = $f;
        }
    }
    sort($files);
    return $files;
}

function runCmd(string $cmd): array {
    $out = [];
    $rc = 0;
    exec($cmd . ' 2>&1', $out, $rc);
    return ['out' => implode("\n", $out), 'rc' => $rc];
}

// Format a JSON file using PHP json_encode (pretty print)
function formatJsonFile(string $file): array {
    $content = file_get_contents($file);
    if ($content === false) {
        return ['success' => false, 'error' => 'Cannot read file', 'changed' => false];
    }

    $decoded = json_decode($content, true);
    if ($decoded === null && json_last_error() !== JSON_ERROR_NONE) {
        return ['success' => false, 'error' => 'Invalid JSON: ' . json_last_error_msg(), 'changed' => false];
    }

    $formatted = json_encode($decoded, JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE | JSON_THROW_ON_ERROR) . "\n";

    if ($formatted === $content) {
        return ['success' => true, 'changed' => false];
    }

    $written = file_put_contents($file, $formatted);
    if ($written === false) {
        return ['success' => false, 'error' => 'Cannot write file', 'changed' => false];
    }

    return ['success' => true, 'changed' => true];
}

// --- Main ---
$root = realpath(__DIR__ . '/../../');

if (!file_exists($phpCsFixer)) {
    error("php-cs-fixer.phar not found at: $phpCsFixer");
    exit(1);
}

if (!file_exists($configFile)) {
    error(".php-cs-fixer.dist.php not found at: $configFile");
    exit(1);
}

primary("Tom Lab Formatter — Scan & Fix (PHP + JSON)");
primary("PHP Binary: $phpCsFixer");
primary("JSON: PHP json_encode (pretty print)\n");

// ============================================================================
// PHASE 1: PHP FILES
// ============================================================================
$phpFiles = findPhpFiles($phpDirs, $root);
primary("=== PHP FILES ===");
primary("Found " . count($phpFiles) . " PHP file(s) to scan.\n");

$phpNeedsFix = [];
$phpClean = [];

foreach ($phpFiles as $file) {
    $rel = str_replace($root . '/', '', $file);
    $dry = runCmd("php $phpCsFixer fix --dry-run --diff --config=" . escapeshellarg($configFile) . " " . escapeshellarg($file));
    $needs = (bool) preg_match('/Found ([1-9][0-9]*) of [1-9][0-9]* files? that can be fixed/', $dry['out']);
    if ($needs) {
        $phpNeedsFix[] = $file;
        printf("\033[0;33mNEEDS FIX:\033[0m %s\n", $rel);
    } else {
        $phpClean[] = $file;
        printf("\033[0;32mCLEAN:   \033[0m %s\n", $rel);
    }
}

echo "\n";

// ============================================================================
// PHASE 2: JSON FILES
// ============================================================================
$jsonFiles = findJsonFiles($jsonDirs, $root);
primary("=== JSON FILES ===");
primary("Found " . count($jsonFiles) . " JSON file(s) to scan.\n");

$jsonNeedsFix = [];
$jsonClean = [];

foreach ($jsonFiles as $file) {
    $rel = str_replace($root . '/', '', $file);
    $content = file_get_contents($file);
    if ($content === false) {
        warn("CANNOT READ: $rel\n");
        continue;
    }
    $decoded = json_decode($content, true);
    $valid = ($decoded !== null || json_last_error() === JSON_ERROR_NONE);
    if (!$valid) {
        warn("INVALID JSON: $rel (" . json_last_error_msg() . ")\n");
        continue;
    }
    $formatted = json_encode($decoded, JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE | JSON_THROW_ON_ERROR) . "\n";
    if ($formatted === $content) {
        $jsonClean[] = $file;
        printf("\033[0;32mCLEAN:   \033[0m %s\n", $rel);
    } else {
        $jsonNeedsFix[] = $file;
        printf("\033[0;33mNEEDS FIX:\033[0m %s\n", $rel);
    }
}

echo "\n";

// ============================================================================
// SUMMARY
// ============================================================================
$totalNeeds = count($phpNeedsFix) + count($jsonNeedsFix);
$totalClean = count($phpClean) + count($jsonClean);

primary("========================================");
success("Scan complete: $totalNeeds need fix, $totalClean clean, " . (count($phpFiles) + count($jsonFiles)) . " total.\n");
echo "  PHP:   " . count($phpNeedsFix) . " need fix, " . count($phpClean) . " clean\n";
echo "  JSON:  " . count($jsonNeedsFix) . " need fix, " . count($jsonClean) . " clean\n";
primary("========================================");

if ($totalNeeds === 0) {
    success("All files are already clean. Nothing to fix.\n");
    exit(0);
}

// ============================================================================
// PHASE 3: Interactive selection
// ============================================================================
primary("Which files do you want to fix?\n");
echo "  [a] Fix ALL $totalNeeds files\n";
echo "  [n] Fix NONE (exit)\n";
echo "  [1-$totalNeeds] Fix specific item number\n";
echo "  [path/to/file.php or path/to/file.json] Fix specific file path\n";
echo "  [1,3,5 or path1.php,path2.json] Fix multiple (comma-separated)\n";
echo "\nYour choice: ";

$handle = fopen("php://stdin", "r");
$choice = trim(fgets($handle));
fclose($handle);

// Build master list of fixable items with index
$items = [];
$index = 0;
foreach ($phpNeedsFix as $f) { $index++; $items[$index] = ['path' => $f, 'type' => 'php']; }
foreach ($jsonNeedsFix as $f) { $index++; $items[$index] = ['path' => $f, 'type' => 'json']; }

$toFix = [];

if (strtolower($choice) === 'a') {
    foreach ($items as $item) { $toFix[] = $item; }
    success("Selected: ALL " . count($toFix) . " files\n");
} elseif (strtolower($choice) === 'n' || $choice === '') {
    success("No files selected. Exiting.\n");
    exit(0);
} else {
    $parts = array_map('trim', explode(',', $choice));
    foreach ($parts as $p) {
        if ($p === '') continue;

        // Check if it's a number
        $num = (int)$p;
        if (strval($num) === $p && $num >= 1 && $num <= count($items)) {
            $toFix[] = $items[$num];
            continue;
        }

        // Check if it's a file path
        $candidate = null;
        if (file_exists($p)) {
            $candidate = realpath($p);
        } elseif (file_exists($root . '/' . $p)) {
            $candidate = realpath($root . '/' . $p);
        }

        if ($candidate !== null) {
            $found = false;
            foreach ($items as $item) {
                if ($item['path'] === $candidate) {
                    $toFix[] = $item;
                    $found = true;
                    break;
                }
            }
            if (!$found) {
                error("File is already clean (no fixes needed): $p\n");
            }
        } else {
            error("Invalid selection: $p (skipped)\n");
        }
    }
    $toFix = array_values(array_unique($toFix, SORT_REGULAR));
    success("Selected: " . count($toFix) . " file(s)\n");
}

// ============================================================================
// PHASE 4: Apply fixes
// ============================================================================
if (count($toFix) > 0) {
    primary("\nAPPLYING FIXES...\n");
    $fixed = 0;
    foreach ($toFix as $item) {
        $file = $item['path'];
        $type = $item['type'];
        $rel = str_replace($root . '/', '', $file);

        if ($type === 'php') {
            $fix = runCmd("php $phpCsFixer fix --config=" . escapeshellarg($configFile) . " " . escapeshellarg($file));
            if (strpos($fix['out'], 'Fixed ') !== false || strpos($fix['out'], 'fixed ') !== false) {
                success("FIXED (PHP): $rel");
                $fixed++;
            } else {
                echo "CLEAN:  $rel\n";
            }
        } elseif ($type === 'json') {
            $result = formatJsonFile($file);
            if ($result['success'] && $result['changed']) {
                success("FIXED (JSON): $rel");
                $fixed++;
            } elseif ($result['success']) {
                echo "CLEAN:  $rel\n";
            } else {
                error("ERROR: $rel — " . $result['error']);
            }
        }
    }
    echo "\n";
    success("Fixed $fixed of " . count($toFix) . " selected file(s).\n");
}

// ============================================================================
// PHASE 5: Syntax check PHP files
// ============================================================================
$phpToFix = array_filter($toFix, fn($i) => $i['type'] === 'php');
if (count($phpToFix) > 0) {
    primary("\nRunning syntax check on fixed PHP files...\n");
    $syntaxErrors = 0;
    foreach ($phpToFix as $item) {
        $rel = str_replace($root . '/', '', $item['path']);
        $lint = runCmd("php -l " . escapeshellarg($item['path']));
        if ($lint['rc'] !== 0) {
            error("SYNTAX ERROR: $rel");
            echo $lint['out'] . "\n";
            $syntaxErrors++;
        }
    }
    if ($syntaxErrors === 0) {
        success("All fixed PHP files pass syntax check.\n");
    } else {
        error("$syntaxErrors file(s) have syntax errors — review before committing.\n");
        exit(1);
    }
}

// Validate JSON files
$jsonToFix = array_filter($toFix, fn($i) => $i['type'] === 'json');
if (count($jsonToFix) > 0) {
    primary("\nValidating fixed JSON files...\n");
    $jsonErrors = 0;
    foreach ($jsonToFix as $item) {
        $rel = str_replace($root . '/', '', $item['path']);
        $content = file_get_contents($item['path']);
        $decoded = json_decode($content, true);
        if ($decoded === null && json_last_error() !== JSON_ERROR_NONE) {
            error("INVALID JSON: $rel — " . json_last_error_msg());
            $jsonErrors++;
        }
    }
    if ($jsonErrors === 0) {
        success("All fixed JSON files are valid.\n");
    } else {
        error("$jsonErrors JSON file(s) are now invalid — review before committing.\n");
        exit(1);
    }
}

success("Done!\n");
