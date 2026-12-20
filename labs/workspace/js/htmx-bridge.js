/**
 * htmx-bridge.js — Labs SPA Navigation & Lifecycle Bridge
 *
 * Ensures 100% consistent initialization across both:
 * 1. Full Page Reloads (DOMContentLoaded)
 * 2. HTMX Partial Swaps & SPA Navigation (htmx:afterSettle / htmx:afterSwap / htmx:historyRestore)
 */

(function () {
    'use strict';

    // =========================================================================
    // 0. Global CSRF Interceptor — auto-inject token into all mutating requests
    // =========================================================================
    const _origFetch = window.fetch;
    window.fetch = function (url, opts = {}) {
        const method = (opts.method || 'GET').toUpperCase();
        if (['POST', 'PUT', 'PATCH', 'DELETE'].includes(method)) {
            const token = document.querySelector('meta[name="csrf-token"]')?.content;
            if (token) {
                if (!opts.headers) opts.headers = {};
                if (opts.body instanceof FormData) {
                    opts.body.append('_csrf_token', token);
                } else if (typeof opts.body === 'string') {
                    try {
                        const json = JSON.parse(opts.body);
                        json._csrf_token = token;
                        opts.body = JSON.stringify(json);
                    } catch {
                        // not JSON, skip
                    }
                }
                if (opts.headers instanceof Headers) {
                    opts.headers.set('X-CSRF-Token', token);
                } else {
                    opts.headers['X-CSRF-Token'] = token;
                }
            }
        }
        return _origFetch.call(this, url, opts);
    };

    // =========================================================================
    // 1. Unified Page Load Hook (window.onPageLoad)
    // =========================================================================
    window._pageLoadHooks = window._pageLoadHooks || [];
    window._pageLoadInitialized = window._pageLoadInitialized || false;

    window.onPageLoad = function (callback) {
        if (typeof callback !== 'function') return;
        window._pageLoadHooks.push(callback);

        // If DOM is already ready, run immediately
        if (document.readyState === 'complete' || document.readyState === 'interactive') {
            try {
                callback();
            } catch (err) {
                console.error('[htmx-bridge] onPageLoad hook error:', err);
            }
        }
    };

    function runAllPageLoadHooks() {
        const hooks = window._pageLoadHooks || [];
        for (let i = 0; i < hooks.length; i++) {
            try {
                hooks[i]();
            } catch (err) {
                console.error('[htmx-bridge] hook execution error:', err);
            }
        }
    }

    // =========================================================================
    // 2. Core UI & Component Initialization (Tooltips, Popovers, Modals)
    // =========================================================================
    function initCoreUIComponents(container) {
        const root = container || document;

        // Clean up any stuck modal backdrops from previous pages
        document.querySelectorAll('.modal-backdrop').forEach(el => el.remove());
        document.body.classList.remove('modal-open');
        document.body.style.removeProperty('padding-right');

        // Initialize CoreUI Tooltips
        if (typeof coreui !== 'undefined' && coreui.Tooltip) {
            // Dispose stale tooltips in target region
            root.querySelectorAll('[data-coreui-toggle="tooltip"]').forEach((el) => {
                const instance = coreui.Tooltip.getInstance(el);
                if (instance) instance.dispose();
                new coreui.Tooltip(el, { container: 'body' });
            });
        }

        // Initialize CoreUI Popovers
        if (typeof coreui !== 'undefined' && coreui.Popover) {
            root.querySelectorAll('[data-coreui-toggle="popover"]').forEach((el) => {
                const instance = coreui.Popover.getInstance(el);
                if (instance) instance.dispose();
                new coreui.Popover(el);
            });
        }

        // Initialize Syntax Highlighting (Highlight.js)
        if (typeof hljs !== 'undefined' && hljs.highlightAll) {
            try {
                root.querySelectorAll('pre code').forEach((block) => {
                    hljs.highlightElement(block);
                });
            } catch (e) {}
        }
    }

    // =========================================================================
    // 3. Page & App Modules Re-Initialization (LearnAI, Viewport Locks, etc.)
    // =========================================================================
    function initAppModules(container) {
        const root = container || document;

        // LearnAI module integration
        if (root.querySelector('.learn-app-wrapper') || root.querySelector('#learn-panel-1') || document.querySelector('.learn-app-wrapper')) {
            const learnObj = window.LearnApp || window.LearnAI;
            if (learnObj && typeof learnObj.init === 'function') {
                try {
                    learnObj.init();
                } catch (err) {
                    console.error('[htmx-bridge] LearnApp/LearnAI init error:', err);
                }
            }
        }

        // Ensure dynamic app height calculations apply cleanly
        if (typeof window.updateAppHeight === 'function') {
            try { window.updateAppHeight(); } catch (e) {}
        }
    }

    // =========================================================================
    // 4. Sidebar Active Navigation Synchronizer
    // =========================================================================
    function syncSidebarActiveState(targetUrl) {
        // _nav.php owns the sidebar active state (exact / data-match / exit rules).
        if (typeof window.syncSidebarActiveState === 'function') {
            window.syncSidebarActiveState(targetUrl);
            return;
        }

        const sidebar = document.getElementById('sidebar');
        if (!sidebar) return;

        let path = targetUrl || window.location.pathname;
        // Strip query string or hash
        path = path.split('?')[0].split('#')[0];

        sidebar.querySelectorAll('.nav-link').forEach((link) => {
            const href = link.getAttribute('href');
            if (!href) return;
            if (link.dataset.adminExit) {
                link.classList.remove('active');
                return;
            }
            const linkPath = href.split('?')[0].split('#')[0];
            const extra = link.dataset.match || null;
            const hit = link.dataset.exact
                ? path === linkPath
                : (path === linkPath
                    || (linkPath !== '/' && linkPath !== '/home' && path.startsWith(linkPath + '/'))
                    || (extra && path.startsWith(extra)));

            if (hit) {
                link.classList.add('active');
            } else {
                link.classList.remove('active');
            }
        });
    }

    const portalDropdowns = new WeakMap();
    const portalRecords = new Set();

    document.addEventListener('show.coreui.dropdown', function (event) {
        const toggle = event.target;
        if (!(toggle instanceof Element)) return;
        const wrap = toggle.closest('.dropdown');
        const menu = wrap ? wrap.querySelector('.dropdown-menu') : null;
        if (!menu || !menu.closest('.table-responsive') || portalDropdowns.has(toggle)) return;
        const record = {
            toggle: toggle,
            menu: menu,
            parent: menu.parentNode,
            next: menu.nextSibling
        };
        portalDropdowns.set(toggle, record);
        portalRecords.add(record);
        menu.setAttribute('data-dropdown-portal', 'true');
        menu.style.visibility = 'hidden';
        menu.style.display = 'block';
        document.body.appendChild(menu);
        requestAnimationFrame(function () {
            if (!menu.isConnected) return;
            menu.style.visibility = '';
            menu.style.display = '';
        });
    });

    document.addEventListener('hidden.coreui.dropdown', function (event) {
        const toggle = event.target;
        if (!(toggle instanceof Element)) return;
        const record = portalDropdowns.get(toggle);
        if (!record) return;
        portalDropdowns.delete(toggle);
        portalRecords.delete(record);
        record.menu.removeAttribute('data-dropdown-portal');
        record.parent.insertBefore(record.menu, record.next);
    });

    document.addEventListener('htmx:afterSettle', function () {
        portalRecords.forEach(function (record) {
            if (record.toggle.isConnected) return;
            portalRecords.delete(record);
            if (record.menu.isConnected) record.menu.remove();
        });
    });

    // =========================================================================
    // 6. Global Master Initialization Bridge (Fires on DOMContentLoaded + HTMX Swaps)
    // =========================================================================
    function runMasterInitBridge(container, url) {
        initCoreUIComponents(container);
        initAppModules(container);
        runAllPageLoadHooks();
        if (url) {
            syncSidebarActiveState(url);
        } else {
            syncSidebarActiveState(window.location.pathname);
        }
    }

    // DOMContentLoaded handler (Full Page Reload)
    document.addEventListener('DOMContentLoaded', function () {
        runMasterInitBridge(document, window.location.pathname);
    });

    // HTMX afterSettle handler (SPA Partial Swap)
    document.addEventListener('htmx:afterSettle', function (event) {
        const target = event.detail && event.detail.target ? event.detail.target : document;
        const xhr = event.detail && event.detail.xhr;
        const finalUrl = xhr && xhr.responseURL ? new URL(xhr.responseURL).pathname : window.location.pathname;

        runMasterInitBridge(target, finalUrl);
    });

    // HTMX historyRestore handler (Browser Back / Forward button)
    document.addEventListener('htmx:historyRestore', function (event) {
        runMasterInitBridge(document, window.location.pathname);
    });

    // Expose bridge utility globally
    window.HtmxBridge = {
        init: runMasterInitBridge,
        syncSidebar: syncSidebarActiveState
    };

})();
