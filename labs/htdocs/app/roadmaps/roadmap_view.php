<?php
require_once __DIR__ . '/../../src/load.php';

if (Session::getAuthStatus() !== Constants::STATUS_LOGGEDIN) {
    header("Location: /signin");
    exit;
}

$slug = $_GET['slug'] ?? '';
if (empty($slug)) { header("Location: /roadmaps"); exit; }

$db = DatabaseConnection::getDefaultDatabase();
$roadmap = $db->ai_roadmaps->findOne(['slug' => $slug]);
$pageTitlePart = $roadmap ? ($roadmap['title'] ?? 'Roadmap') : 'Roadmap';
Session::$pageTitle = 'Roadmaps | ' . $pageTitlePart;
Session::set('is_roadmap', true);
Session::set('footer', true);
Session::loadMaster();
