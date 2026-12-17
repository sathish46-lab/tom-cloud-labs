<?php

$finder = PhpCsFixer\Finder::create()
    ->in(__DIR__ . '/labs/htdocs/app/admin')
    ->name('*.php');

$config = new PhpCsFixer\Config();
$config->setRules([
    // Only alignment / whitespace — no quote changes, no code-style changes
    'indentation_type' => true,
    'no_whitespace_in_blank_line' => true,
    'no_trailing_whitespace' => true,
    'single_blank_line_at_eof' => true,
    'no_blank_lines_after_phpdoc' => true,
]);
$config->setFinder($finder);

return $config;
