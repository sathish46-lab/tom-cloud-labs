<div class="card-body p-0 flex-grow-1 overflow-auto hide-scrollbar">
    <!-- Course Header -->
    <div class="p-3 pb-0">
        <h2 class="fw-bold text-white mb-1"><?= htmlspecialchars($lesson['title']) ?></h2>
        <span class="text-secondary small"><?= htmlspecialchars($lesson['level'] ?? 'Intermediate') ?></span>
    </div>

    <!-- Modules & Chapters List -->
    <div class="modules-overview p-3 pt-3">
        <?php $mod_index = 1; foreach ($modules as $mod_name => $mod_chapters): ?>
            <?php $clean_mod_name = preg_replace('/^\d+[\.\)]\s*/', '', $mod_name); ?>
            <div id="module-<?= $mod_index ?>" class="module-section mb-4" style="scroll-margin-top: 86px;">
                <div class="d-flex align-items-center mb-2">
                    <span class="module-badge rounded-circle d-flex align-items-center justify-content-center flex-shrink-0" style="width: 32px; height: 32px; font-size: 0.85rem;"><?= $mod_index ?></span>
                    <h5 class="fw-bold text-white mb-0 flex-grow-1"><?= htmlspecialchars($clean_mod_name) ?></h5>
                </div>
                <div class="card bg-dark bg-opacity-25 border border-secondary border-opacity-10 rounded-4 overflow-hidden">
                    <div class="list-group list-group-flush">
                        <?php $chap_index = 1; foreach ($mod_chapters as $chap): ?>
                            <?php $clean_chap_title = preg_replace('/^\d+[\.\)]\s*/', '', $chap['title']); ?>
                            <?php $is_completed = (($chap['status'] ?? '') == 'completed'); ?>
                            <div class="list-group-item bg-transparent border-bottom border-secondary border-opacity-10 py-3 px-4 d-flex align-items-center justify-content-between chapter-row">
                                <div class="d-flex align-items-center gap-2 flex-grow-1" style="min-width:0;">
                                    <i class="bx <?= $is_completed ? 'bxs-check-circle text-success' : 'bx-book text-secondary' ?> fs-5 flex-shrink-0"></i>
                                    <h6 class="fw-medium text-white mb-0 fs-6"><?= $chap_index++ ?>. <?= htmlspecialchars($clean_chap_title) ?></h6>
                                </div>
                                <div class="d-flex align-items-center gap-2">
                                    <?php if ($is_completed): ?>
                                        <i class="bx bxs-check-circle text-success fs-5"></i>
                                    <?php endif; ?>
                                    <a href="/learn/lesson/<?= $lesson['_id'] ?>/chapter/<?= $chap['_id'] ?>" hx-boost="false" class="btn btn-sm btn-outline-primary rounded-pill px-3 ajax-chapter-load text-nowrap">
                                        <?= $is_completed ? 'Review &rarr;' : 'Start &rarr;' ?>
                                    </a>
                                </div>
                            </div>
                        <?php endforeach; ?>
                    </div>
                </div>
            </div>
        <?php $mod_index++; endforeach; ?>
    </div>
</div>
