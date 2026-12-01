<?php
    $fullHash = Session::get('full_instance_hash');
    $db = DatabaseConnection::getDefaultDatabase();

    $inst = $db->machine_labs->findOne(
        ['instance_hash' => $fullHash],
        ['projection' => ['lab_type' => 1, 'status' => 1, 'activity_log' => 1, 'deploy_log' => 1, 'deploy_history' => 1]]
    );
    $labData = $inst;
    $user = Session::getUser();
    $currentUsername = $user->getUsername();

    $labType = 'essentials';
    if ($fullHash === $user->getLabHash('minio')) {
        $labType = 'minio';
    } elseif ($fullHash === $user->getLabHash('n8n')) {
        $labType = 'n8n';
    } elseif ($fullHash === $user->getLabHash('docker_lab')) {
        $labType = 'docker_lab';
    } elseif ($fullHash === $user->getLabHash('gui_essentials')) {
        $labType = 'gui_essentials';
    }
    $labType = $labData['lab_type'] ?? $labType;

    if (!$labData) {
        $status = 'not_deployed';
    } else {
        $status = $labData['status'] ?? 'offline';
    }
    $isRunning = ($status === 'running');

    $uiConfigs = [
        'essentials' => ['title' => 'Essentials Lab', 'desc' => 'Ubuntu 24.10 environment for general development.', 'icon' => 'bxl-tux', 'color' => '#E95420', 'action' => 'Code', 'action_icon' => 'bx-code-alt'],
        'minio' => ['title' => 'MinIO S3 Storage', 'desc' => 'MinIO is a high-performance, S3-compatible object storage solution.', 'icon' => 'bxl-docker', 'color' => '#00a6e0', 'action' => 'Launch', 'action_icon' => 'bx-cloud'],
        'n8n' => ['title' => 'n8n Workflow Automation', 'desc' => 'n8n is an extendable workflow automation tool.', 'icon' => 'bx-git-repo-forked', 'color' => '#ea4b71', 'action' => 'Launch', 'action_icon' => 'bx-network-chart'],
        'docker_lab' => ['title' => 'Tom Docker Lab', 'desc' => 'Ubuntu 24.10 with full Docker-in-Docker capabilities.', 'icon' => 'bxl-docker', 'color' => '#2496ed', 'action' => 'Code', 'action_icon' => 'bx-code-alt'],
        'gui_essentials' => ['title' => 'GUI Essentials Lab', 'desc' => 'Ubuntu 24.10 with XFCE4 desktop, VNC GUI access, and code-server.', 'icon' => 'bx-desktop', 'color' => '#8b5cf6', 'action' => 'VNC', 'action_icon' => 'bx-desktop'],
    ];
    $cfg = $uiConfigs[$labType] ?? $uiConfigs['essentials'];

    $activityLog = [];
    if (isset($labData['activity_log'])) {
        foreach ($labData['activity_log'] as $logItem) {
            $activityLog[] = (array)$logItem;
        }
    }

    $deployHistory = [];
    if (isset($labData['deploy_history'])) {
        foreach ($labData['deploy_history'] as $dh) {
            $deployHistory[] = (array)$dh;
        }
    } elseif (isset($labData['deploy_log'])) {
        $dl = (array)$labData['deploy_log'];
        if (!empty($dl)) {
            $deployHistory[] = $dl;
        }
    }

    function timeAgo($time_ago) {
        $time_difference = time() - $time_ago;
        if ($time_difference < 1) { return 'just now'; }
        $condition = [
            12 * 30 * 24 * 60 * 60 => 'year',
            30 * 24 * 60 * 60      => 'month',
            24 * 60 * 60           => 'day',
            60 * 60                => 'hour',
            60                     => 'minute',
            1                      => 'second'
        ];
        foreach ($condition as $secs => $str) {
            $d = $time_difference / $secs;
            if ($d >= 1) {
                $t = round($d);
                return $t . ' ' . $str . ($t > 1 ? 's' : '') . ' ago';
            }
        }
        return 'just now';
    }
?>

<?php
    $configData = [
        'ip' => $labData['internal_ip'] ?? null,
        'domains' => $labData['domains'] ?? [],
        'code_domain' => $labData['code_domain'] ?? null,
        'gui_domain' => $labData['gui_domain'] ?? null,
        'expose_web' => $labData['expose_web'] ?? [],
        'http_proxies' => $labData['http_proxies'] ?? [],
    ];
    
    // Code-server is on-demand: show its URL only while it is actually
    // running ("Not running" otherwise). Container down means the IDE is
    // down for sure, so skip the engine call completely then.
    $codeRunning = $isRunning ? \TomLabs\Labs\LabTemplateConfig::codeServerRunning($fullHash, $currentUsername) : false;
    $labConfig = \TomLabs\Labs\LabTemplateConfig::getTemplate($labType, $configData, $currentUsername, ['code_running' => $codeRunning]);
    $dm = new DomainManager();
    $domainUsageMap = $dm->getDomainUsageMap($user->getUserId());

    $current_page = 'activity';
    include __DIR__ . '/partials/lab_header.php';
?>

<div class="container-fluid py-3 px-3">
    <!-- Deploy Attempts Card -->
    <div class="card border-0 shadow-sm blur rounded-4 mb-4">
        <div class="card-header bg-transparent border-0 p-4 d-flex justify-content-between align-items-center" role="button" data-coreui-toggle="collapse" data-coreui-target="#collapseDeployAttempts" aria-expanded="false" aria-controls="collapseDeployAttempts">
            <h6 class="fw-bold mb-0">Deploy attempts <span class="small text-muted fw-normal ms-1">Outcome of each deploy</span></h6>
            <i class='bx bx-chevron-down fs-4 text-muted'></i>
        </div>
        <div id="collapseDeployAttempts" class="collapse">
            <div class="card-body p-0">
                <?php if (empty($deployHistory)): ?>
                    <div class="p-4 text-center text-muted small">No deploy attempts recorded yet.</div>
                <?php else: ?>
                    <div class="list-group list-group-flush">
                        <?php foreach (array_slice($deployHistory, 0, 20) as $dh):
                            $status = $dh['status'] ?? 'unknown';
                            $createdAt = isset($dh['created_at']) ? (int)$dh['created_at'] : time();
                            $duration = $dh['duration'] ?? null;
                            $exitCode = $dh['exit_code'] ?? null;
                            $deployUser = $dh['user'] ?? $currentUsername;
                            $action = $dh['action'] ?? 'deploy';
                            $isSuccess = ($status === 'success');
                            $runId = $dh['run_id'] ?? '';
                        ?>
                            <div class="list-group-item bg-transparent border-bottom border-opacity-10 py-3 px-4 d-flex align-items-center gap-3">
                                <span class="badge <?= $isSuccess ? 'bg-success' : 'bg-danger' ?> rounded-pill px-3 py-1"><?= $isSuccess ? 'succeeded' : 'failed' ?></span>
                                <span class="text-body small flex-grow-1">
                                    <?= timeAgo($createdAt) ?>
                                    <?php if ($duration !== null): ?>
                                        &middot; took <?= htmlspecialchars($duration) ?>
                                    <?php endif; ?>
                                    <?php if ($exitCode !== null): ?>
                                        &middot; exit <?= htmlspecialchars($exitCode) ?>
                                    <?php endif; ?>
                                    &middot; <?= htmlspecialchars($deployUser) ?>
                                </span>
                                <button type="button" class="btn btn-sm btn-outline-secondary text-muted p-1 view-deploy-log" data-coreui-toggle="popover" data-coreui-html="true" data-coreui-placement="bottom" data-coreui-trigger="focus" data-hash="<?= htmlspecialchars($fullHash) ?>" data-run-id="<?= htmlspecialchars($runId) ?>" title="View full deploy log" style="line-height:1; flex-shrink:0;">
                                    <i class='bx bx-info-circle fs-4'></i>
                                </button>
                            </div>
                        <?php endforeach; ?>
                    </div>
                <?php endif; ?>
            </div>
        </div>
    </div>

    <!-- Activity Lifecycle Card -->
    <div class="card border-0 shadow-sm blur rounded-4">
        <div class="card-header bg-transparent border-0 p-4 d-flex justify-content-between align-items-center" role="button" data-coreui-toggle="collapse" data-coreui-target="#collapseActivity" aria-expanded="false" aria-controls="collapseActivity">
            <h6 class="fw-bold mb-0 text-success">Activity <span class="small text-muted fw-normal ms-1">Recent lifecycle</span></h6>
            <i class='bx bx-chevron-down fs-4 text-muted'></i>
        </div>
        <div id="collapseActivity" class="collapse">
            <div class="card-body p-4 border-top border-success border-opacity-10 mt-2">
                <div class="row g-4">
                    <!-- Left Side: Lab Logs -->
                    <div class="col-md-6">
                        <h6 class="fw-bold mb-3 small text-muted text-uppercase">Lab Lifecycle</h6>
                        <?php
                        $labLogs = array_filter($activityLog, function($log) {
                            return isset($log['type']) && $log['type'] === 'lab';
                        });
                        if (empty($labLogs)): ?>
                            <p class="small text-muted mb-0">No recent lab activity.</p>
                        <?php else: ?>
                            <div class="list-group list-group-flush bg-transparent">
                                <?php foreach(array_slice($labLogs, 0, 10) as $log):
                                    $actionLower = strtolower($log['action']);
                                    $iconClass = 'bx-refresh text-info';
                                    if (strpos($actionLower, 'pause') !== false) $iconClass = 'bx-pause-circle text-warning';
                                    elseif (strpos($actionLower, 'resume') !== false) $iconClass = 'bx-play-circle text-success';
                                    elseif (strpos($actionLower, 'stop') !== false) $iconClass = 'bx-power-off text-danger';
                                    elseif (strpos($actionLower, 'deploy') !== false) $iconClass = 'bx-cloud-upload text-info';
                                ?>
                                    <div class="list-group-item bg-transparent border-bottom border-success border-opacity-10 py-2 px-0 d-flex gap-3 align-items-center">
                                        <i class='bx <?= $iconClass ?> fs-5'></i>
                                        <div>
                                            <div class="fw-bold text-body small"><?= htmlspecialchars($log['action']) ?></div>
                                            <div class="text-muted small opacity-75"><?= htmlspecialchars($log['user']) ?> &bull; <?= timeAgo($log['timestamp']) ?></div>
                                        </div>
                                    </div>
                                <?php endforeach; ?>
                            </div>
                        <?php endif; ?>
                    </div>

                    <!-- Right Side: Preferences Logs -->
                    <div class="col-md-6">
                        <h6 class="fw-bold mb-3 small text-muted text-uppercase">Fast Apply (Preferences)</h6>
                        <?php
                        $prefLogs = array_filter($activityLog, function($log) {
                            return isset($log['type']) && $log['type'] === 'preference';
                        });
                        if (empty($prefLogs)): ?>
                            <p class="small text-muted mb-0">No recent preference updates.</p>
                        <?php else: ?>
                <div class="list-group list-group-flush bg-transparent">
                    <?php foreach(array_slice($prefLogs, 0, 10) as $log): ?>
                        <div class="list-group-item bg-transparent border-bottom border-success border-opacity-10 py-2 px-0 d-flex gap-3 align-items-center">
                            <i class='bx bx-cog text-primary fs-5'></i>
                            <div class="overflow-hidden flex-grow-1">
                                <div class="fw-bold text-body small text-truncate"><?= htmlspecialchars($log['action']) ?></div>
                                <div class="text-muted small opacity-75 mb-1 text-truncate"><?= htmlspecialchars($log['user']) ?> &bull; <?= timeAgo($log['timestamp']) ?></div>
                                <div class="small text-secondary stat-desc-wrap">
                                    <?= ucfirst(strtolower(htmlspecialchars($log['details'] ?? 'Applied Preferences'))) ?>
                                </div>
                            </div>
                        </div>
                    <?php endforeach; ?>
                </div>
            <?php endif; ?>
        </div>
    </div>
</div>
</div>
</div>

<script>
(function(){
    var openPop = null;

    function esc(t){
        return String(t||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
    }

    function buildContent(lines){
        if (!lines || lines.length === 0){
            return '<div class="log-empty">No full logs available for this deploy.</div>';
        }
        return lines.map(function(l){ return esc(l.log||''); }).join('\n');
    }

    function closePopover(){
        if (openPop) {
            try { openPop.remove(); } catch (err) {}
            openPop = null;
        }
    }

    function buildPopover(){
        var pop = document.createElement('div');
        pop.className = 'custom-tool-popover show';
        pop.innerHTML =
            '<div class="popover-arrow"></div>' +
            '<div class="popover-body log-loading">Loading full deploy log&hellip;</div>';
        return pop;
    }

    function placePopover(btn, pop){
        var rect = btn.getBoundingClientRect();
        var scrollTop = window.pageYOffset || document.documentElement.scrollTop;
        var scrollLeft = window.pageXOffset || document.documentElement.scrollLeft;

        pop.style.maxWidth = Math.max(240, Math.min(560, window.innerWidth - 32)) + 'px';
        pop.style.position = 'fixed';
        pop.style.zIndex = '1060';
        pop.style.visibility = 'hidden';
        document.body.appendChild(pop);

        var w = pop.offsetWidth || 320;
        var h = pop.offsetHeight || 200;

        // Default: below-right of button, arrow near button center
        var left = scrollLeft + rect.left;
        var top = scrollTop + rect.bottom + 8;
        var arrowLeft = rect.width / 2;

        // Not enough room on right -> flip to below-left
        if (left + w > window.innerWidth - 8) {
            left = scrollLeft + rect.right - w;
            arrowLeft = w - rect.width / 2;
        }
        // Clamp inside viewport horizontally
        if (left < 8) left = 8;
        if (left + w > window.innerWidth - 8) left = window.innerWidth - w - 8;

        // Not enough room below -> flip above
        if (top + h > window.innerHeight + scrollTop - 8) {
            top = scrollTop + rect.top - h - 8;
        }

        pop.style.left = left + 'px';
        pop.style.top = top + 'px';
        pop.style.visibility = '';

        // Position arrow to point at the icon
        var arrow = pop.querySelector('.popover-arrow');
        if (arrow) {
            arrow.style.top = '-6px';
            arrow.style.left = Math.max(6, Math.min(w - 12, arrowLeft)) + 'px';
            arrow.style.bottom = '';
        }
    }

    function showPopover(btn){
        closePopover();
        var hash = btn.getAttribute('data-hash');
        var runId = btn.getAttribute('data-run-id');

        openPop = buildPopover();
        placePopover(btn, openPop);

        var url = '/api/labs/logs?hash=' + encodeURIComponent(hash);
        if (runId) url += '&run_id=' + encodeURIComponent(runId);

        fetch(url, {
            credentials: 'same-origin',
            headers: { 'Accept': 'application/json', 'Host': 'dev.tomweb.in' }
        }).then(function(r){ return r.json(); }).then(function(data){
            if (!openPop) return;
            var body = openPop.querySelector('.popover-body');
            if (body) body.innerHTML = buildContent(data && data.success && data.lines ? data.lines : null);
        }).catch(function(){
            if (!openPop) return;
            var body = openPop.querySelector('.popover-body');
            if (body) body.innerHTML = '<div class="log-empty">Failed to load deploy logs.</div>';
        });
    }

    document.querySelectorAll('.view-deploy-log').forEach(function(btn){
        btn.addEventListener('click', function(e){
            e.preventDefault();
            e.stopPropagation();
            showPopover(btn);
        });
    });

    document.addEventListener('click', function(e){
        if (!e.target.closest('.view-deploy-log') && !e.target.closest('.custom-tool-popover')) {
            closePopover();
        }
    });
})();
</script>
</div>
