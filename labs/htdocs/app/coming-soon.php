<?php
// /app/coming-soon.php — placeholder route for modules that are not built yet.
// Routes via .htaccess: /events, /recent, /code, /syllabus, /clubs, /clans, /lucky, /discussion.
// UI lives in src/template/pages/coming-soon.php

require_once __DIR__ . '/../src/load.php';

$modules = [
    'events' => [
        'label' => 'Events',
        'icon' => 'bx-calendar-event',
        'accent' => '#60a5fa',
        'description' => 'Sessions, workshops, and community meetups will be announced here. The schedule is not live yet.',
        'features' => ['Upcoming sessions and RSVPs', 'Session replays in your library', 'Calendar reminders'],
    ],
    'recent' => [
        'label' => 'Recent',
        'icon' => 'bx-history',
        'accent' => '#22d3ee',
        'description' => 'A single feed of the labs, quizzes, and lessons you touched most recently. We are still building it.',
        'features' => ['One chronological activity feed', 'Filter by labs, quizzes, and lessons', 'Pick up exactly where you stopped'],
    ],
    'code' => [
        'label' => 'Code Arena',
        'icon' => 'bx-code-alt',
        'accent' => '#a78bfa',
        'description' => 'Timed coding challenges are on the way. The arena is not open yet.',
        'features' => ['Timed challenges by language', 'Scored submissions and streaks', 'Global and clan leaderboards'],
    ],
    'syllabus' => [
        'label' => 'Syllabus AI',
        'icon' => 'bx-notepad',
        'accent' => '#f472b6',
        'description' => 'Turn a syllabus into a study plan with chapters, checkpoints, and practice sets. Still in the works.',
        'features' => ['Upload a syllabus, get a plan', 'Chapter-by-chapter progress', 'AI-generated practice sets'],
    ],
    'clubs' => [
        'label' => 'Clubs',
        'icon' => 'bx-book-content',
        'accent' => '#f59e0b',
        'description' => 'Topic-based clubs with shared resources and member threads are coming. Membership opens later.',
        'features' => ['Join clubs by topic', 'Shared notes and resources', 'Club-only sessions'],
    ],
    'clans' => [
        'label' => 'Clans',
        'icon' => 'bx-flag',
        'accent' => '#ef4444',
        'description' => 'Team up in clans, compare scores, and take on group challenges. The clan system is not live yet.',
        'features' => ['Create or join a clan', 'Team leaderboards', 'Clan chat and group challenges'],
    ],
    'discussions' => [
        'label' => 'Discussions',
        'icon' => 'bx-chat',
        'accent' => '#8b5cf6',
        'description' => 'Ask questions, share answers, and follow community threads. The discussion board is not open yet.',
        'features' => ['Ask and answer questions', 'Follow threads that matter', 'Curated answers from the community'],
    ],
    'lucky' => [
        'label' => 'Feeling Lucky',
        'icon' => 'bx-shuffle',
        'accent' => '#a855f7',
        'description' => 'One click to land on a random lab, quiz, or lesson. The dice are still being loaded.',
        'features' => ['Random lab in one click', 'Surprise quiz drops', 'Daily bonus picks'],
    ],
];

$key = strtolower(trim((string)($_GET['module'] ?? '')));
$module = $modules[$key] ?? null;

if ($module === null) {
    header('Location: /home');
    exit;
}

Session::set('coming_soon_module', $module);
Session::$pageTitle = $module['label'];
Session::set('seo_description', $module['description'] . ' Coming soon on ' . Session::siteName() . '.');
Session::loadMaster();
