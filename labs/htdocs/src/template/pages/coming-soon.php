<?php
$module = Session::get('coming_soon_module');

if (!is_array($module) || empty($module['label'])) {
    $module = [
        'label' => 'Coming Soon',
        'icon' => 'bx-time-five',
        'accent' => '#60a5fa',
        'description' => 'This page is still being built.',
        'features' => [],
    ];
}

$accent = preg_match('/^#[0-9a-fA-F]{6}$/', (string) ($module['accent'] ?? ''))
    ? $module['accent']
    : '#60a5fa';
$label = htmlspecialchars((string) $module['label'], ENT_QUOTES);
$icon = htmlspecialchars(
    (string) ($module['icon'] ?? 'bx-time-five'),
    ENT_QUOTES,
);
$description = htmlspecialchars(
    (string) ($module['description'] ?? ''),
    ENT_QUOTES,
);
$features = is_array($module['features'] ?? null) ? $module['features'] : [];
?>

<style>
.cs-card { --cs-accent: #60a5fa; border-color: color-mix(in srgb, var(--cs-accent) 24%, transparent); }
.cs-icon {
    width: 76px; height: 76px;
    display: grid; place-items: center;
    margin: 0 auto 1.25rem;
    border-radius: 22px;
    font-size: 2rem; color: var(--cs-accent);
    background: color-mix(in srgb, var(--cs-accent) 14%, transparent);
    border: 1px solid color-mix(in srgb, var(--cs-accent) 30%, transparent);
}
.cs-pill {
    display: inline-flex; align-items: center; gap: .5rem;
    padding: .35rem .85rem;
    border-radius: 999px;
    font-size: .78rem; font-weight: 600;
    color: var(--cs-accent);
    background: color-mix(in srgb, var(--cs-accent) 12%, transparent);
    border: 1px solid color-mix(in srgb, var(--cs-accent) 26%, transparent);
}
.cs-pill-dot {
    width: 7px; height: 7px;
    border-radius: 50%;
    background: var(--cs-accent);
    box-shadow: 0 0 0 4px color-mix(in srgb, var(--cs-accent) 16%, transparent);
}
.cs-list { max-width: 30rem; margin: 0 auto 1.75rem; padding: 0; list-style: none; text-align: left; }
.cs-list li { display: flex; gap: .65rem; padding: .45rem 0; color: var(--cui-secondary-color, #94a3b8); }
.cs-list i { color: var(--cs-accent); margin-top: .15rem; flex-shrink: 0; }
</style>

<div class="container-fluid px-4 py-4 py-lg-5">
    <div class="row justify-content-center">
        <div class="col-12 col-lg-8 col-xl-6">
            <div class="card cs-card blur shadow-lg h-100" style="--cs-accent: <?= htmlspecialchars(
                $accent,
                ENT_QUOTES,
            ) ?>;">
                <div class="card-body p-4 p-lg-5 text-center d-flex flex-column justify-content-center">
                    <div class="cs-icon">
                        <i class="bx <?= $icon ?>" aria-hidden="true"></i>
                    </div>

                    <span class="cs-pill align-self-center mb-3">
                        <span class="cs-pill-dot" aria-hidden="true"></span>
                        Coming soon
                    </span>

                    <h1 class="h3 fw-bold mb-2"><?= $label ?></h1>
                    <p class="text-body-secondary mx-auto mb-4" style="max-width: 32rem;"><?= $description ?></p>

                    <?php if (!empty($features)): ?>
                        <ul class="cs-list">
                            <?php foreach ($features as $feature): ?>
                                <li>
                                    <i class="bx bx-check" aria-hidden="true"></i>
                                    <span><?= htmlspecialchars(
                                        (string) $feature,
                                        ENT_QUOTES,
                                    ) ?></span>
                                </li>
                            <?php endforeach; ?>
                        </ul>
                    <?php endif; ?>

                    <div class="d-flex flex-wrap justify-content-center gap-2">
                        <a href="/home" class="glass-btn glass-btn-primary">
                            <i class="bx bx-home-alt" aria-hidden="true"></i> Back to home
                        </a>
                        <a href="/labs" class="glass-btn">
                            <i class="bx bx-cube" aria-hidden="true"></i> Browse labs
                        </a>
                    </div>
                </div>
            </div>
        </div>
    </div>
</div>
