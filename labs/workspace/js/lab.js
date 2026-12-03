/**
 * Wrapped with IIFE Error Boundary
 */
try {
  (function() {
    "use strict";


/**
 * ============================================================================
 * TOM LABS - LAB DASHBOARD CONTROLLER
 * ============================================================================
 * Handles all lab-specific operations: deployment, monitoring, UI updates
 *
 * Dependencies:
 * - mq-client.js (OverviewSocket, LogSocket, ActivityTracker)
 * - chart.js
 * - coreui.js
 *
 * ============================================================================
 */

const Dashboard = {
  /* ========================================================================
   * STATE MANAGEMENT
   * ====================================================================== */
  isProcessing: false,
  statsInterval: null,
  charts: {},
  historyLimit: 20,
  isFirstLoad: true,  // Per-run log sequence tracking (WS drop → reconnect gap recovery)
  logSeq: {},
  logGap: { fetching: false, pending: [] },

  /**
   * Per-run "gap state" — the highest log seq this browser has RENDERED for
   * this lab's run, persisted in sessionStorage so it survives reloads (but
   * dies with the tab, unlike localStorage — closes tabs get a fresh view).
   * Gap-fill fetches only the lines after this mark: exactly the lines
   * missed while the socket was down, never a replay of the whole run.
   */
  gapStateKey: () => "tomlab.gapfill." + (window.SESSION_HASH || ""),

  gapStateLoad: function () {
    try {
      const raw = sessionStorage.getItem(this.gapStateKey());
      if (!raw) return null;
      const st = JSON.parse(raw);
      return st && typeof st.seq === "number" ? st : null;
    } catch (_) { return null; }
  },

  gapStateSave: function (run, seq) {
    if (typeof seq !== "number") return;
    try {
      const prev = this.gapStateLoad();
      if (prev && prev.seq > seq && prev.run === run) return;
      sessionStorage.setItem(this.gapStateKey(), JSON.stringify({ run: String(run || ""), seq: seq }));
    } catch (_) { /* sessionStorage full/blocked — degrade to replay-all */ }
  },

  /* ========================================================================
   * INITIALIZATION
   * ====================================================================== */

  /**
   * Main initialization - called on page load
   */
  init: function () {
    console.log("[Dashboard] Initializing...");

    // 1. Initialize Charts
    this.initCharts();

    // 2. Initial Terminal Setup
    this.resetTerminal();
    this.appendCommand("");

    // 3. Start Services
    this.initSockets();
    this.startStatsPolling();

    // 4. Initialize Optimization Tracker
    if (typeof ActivityTracker !== "undefined") {
      ActivityTracker.init();
    }

    console.log("[Dashboard] Initialization complete.");
  },

  /* ========================================================================
   * SOCKET MANAGEMENT
   * ====================================================================== */

  /**
   * Toggle button loading state
   * @param {HTMLElement} btn 
   * @param {boolean} show 
   */
  escapeHtml: function (str) {
    const map = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
    return String(str).replace(/[&<>"']/g, c => map[c]);
  },

  toggleLoading: function (btn, show) {
    if (!btn) return;

    if (show) {
      const type = btn.getAttribute('data-coreui-spinner-type') || 'border';
      const spinner = `<span class="spinner-${type} spinner-${type}-sm me-2" role="status" aria-hidden="true"></span>`;

      if (!btn.dataset.originalContent) {
        btn.dataset.originalContent = btn.innerHTML;
      }

      btn.classList.add('disabled');
      // Fix: Only show Spinner + Text (Hide original Icon)
      btn.innerHTML = spinner + btn.textContent.trim();
    } else {
      if (btn.dataset.originalContent) {
        btn.innerHTML = btn.dataset.originalContent;
      }
      btn.classList.remove('disabled');
    }
  },

  /**
   * Initialize Socket Connections (Overview and Instance Logs)
   */
  initSockets: function () {
    // console.log("[Dashboard] Initializing sockets...");

    // 1. Connect to Global Sidebar Stats (Overview)
    try {
      if (!OverviewSocket.isConnected && document.getElementById("sidebar-stats-container") && !document.getElementById("session-expired-overlay")) {
        OverviewSocket.connect("/stats-ws", (data) =>
          this.updateSidebar(data),
        );
      }
    } catch (e) {
      console.error("[Dashboard] OverviewSocket connection failed:", e);
    }

    // 2. Connect to Instance Logs (Only if session exists and not expired)
    try {
      const dot = document.getElementById("mq-status-dot");
      if (window.SESSION_HASH && !document.getElementById("session-expired-overlay")) {
        if (!LogSocket.isConnected) {
          // Fresh connect — pass dot reference
          const ui = dot ? { dot: dot } : null;
          LogSocket.connect(
            `logs.${window.SESSION_HASH}`,
            (data) => this.appendLog(data),
            ui,
            () => Dashboard.gapFillLogs(),
          );
        } else if (dot) {
          // Already connected — just update the dot color to green
          dot.style.color = "#a6e3a1";
        }
      }
    } catch (e) {
      console.error("[Dashboard] LogSocket connection failed:", e);
    }
  },

  /* ========================================================================
   * CHART MANAGEMENT
   * ====================================================================== */

  /**
   * Initialize all monitoring charts
   */
  initCharts: function () {
    // Destroy any existing charts first (prevents "Canvas is already in use" on HTMX swap)
    if (this.charts) {
      Object.keys(this.charts).forEach(id => {
        if (this.charts[id]) {
          this.charts[id].destroy();
          delete this.charts[id];
        }
      });
    }

    const create = (id, color, type = "line", extraOptions = {}) => {
      const ctx = document.getElementById(id);
      if (!ctx) return;

      const isBar = type === "bar";
      let datasets;
      if (extraOptions.datasets) {
        datasets = extraOptions.datasets;
      } else {
        datasets = [{
          data: [],
          backgroundColor: isBar ? color : "transparent",
          borderColor: isBar ? "transparent" : color,
          borderWidth: isBar ? 1 : 2,
          pointRadius: 0,
          tension: 0.4,
          barThickness: extraOptions.barThickness || 'flex',
        }];
      }

      // Sample-site plugin defaults: bars hide tooltips, lines show
      // tooltip with a per-card value formatter (hover shows the time title).
      const plugins = {
        legend: { display: false },
        tooltip: isBar
          ? { enabled: false }
          : (extraOptions.tooltipFmt
              ? { callbacks: { label: (item) => extraOptions.tooltipFmt(item.raw) } }
              : {}),
      };

      this.charts[id] = new Chart(ctx, {
        type: type,
        data: {
          labels: [],
          datasets: datasets,
        },
        options: {
          maintainAspectRatio: false,
          animation: { duration: 1000, easing: 'easeOutQuart' },
          plugins: plugins,
          scales: {
            x: { display: false },
            y: {
              display: false,
              suggestedMin: 0
            }
          },
          ...extraOptions.options
        },
      });
      this.charts[id].limit = extraOptions.limit || this.historyLimit;
    };

    // Follow the app theme's CoreUI variables (fallbacks = sample palette)
    const C = this.cuiColor;
    const primary = C('--cui-primary') || '#8b91f9';
    const warning = C('--cui-warning') || '#f2b90d';
    const success = C('--cui-success') || '#55b16e';
    const infoC   = C('--cui-info') || '#50c7f6';
    const danger  = C('--cui-danger') || '#d87466';

    // Initialize all charts (sample-site card parity:
    // Net IO card = chart7 (Download primary / Upload info),
    // Block IO card = chart8 (Read warning / Write success))
    create("chart-net-io", primary, "line", {
      limit: 15,
      datasets: [
        { label: 'Download', borderColor: primary, backgroundColor: "transparent", data: [], borderWidth: 2, pointRadius: 0, tension: 0.4 },
        { label: 'Upload', borderColor: infoC, backgroundColor: "transparent", data: [], borderWidth: 2, pointRadius: 0, tension: 0.4 },
      ],
      tooltipFmt: (raw) => this.humanFileSize(raw),
    });

    // Block IO: Read (Warning) & Write (Success)
    create("chart-block-io", warning, "line", {
      limit: 15,
      datasets: [
        { label: 'Read', borderColor: warning, backgroundColor: "transparent", data: [], borderWidth: 2, pointRadius: 0, tension: 0.4 },
        { label: 'Write', borderColor: success, backgroundColor: "transparent", data: [], borderWidth: 2, pointRadius: 0, tension: 0.4 },
      ],
      tooltipFmt: (raw) => this.humanFileSize(raw),
    });

    // Averages: densest bar for 1m (6 pts @10s like sample), thinner for 5m/15m
    create("chart-avg-1", primary, "bar", { barThickness: 15, limit: 6 });
    create("chart-avg-5", warning, "bar", { barThickness: 4, limit: 15 });
    create("chart-avg-15", success, "bar", { barThickness: 4, limit: 15 });

    // History lines (sample: chart4 cpu=info, chart5 pids=success, chart6 mem=danger)
    create("chart-peak-cpu", infoC, "line", {
      limit: 15,
      tooltipFmt: (raw) => (Number(raw) || 0).toFixed(2) + "%",
    });
    create("chart-max-pid", success, "line", { limit: 15 });
    create("chart-high-mem", danger, "line", {
      limit: 15,
      tooltipFmt: (raw) => this.humanFileSize((Number(raw) || 0) * 1048576),
    });
  },

  /**
   * Push new data point to a chart
   * @param {string} id - Chart ID
   * @param {number} value - Data value
   */
  pushChartData: function (id, value) {
    const chart = this.charts[id];
    if (!chart) return;

    const limit = chart.limit || this.historyLimit;

    // Handle multi-dataset vs single dataset
    if (Array.isArray(value)) {
      value.forEach((v, i) => {
        if (chart.data.datasets[i]) {
          const d = chart.data.datasets[i].data;
          d.push(v);
          if (d.length > limit) d.shift();
        }
      });
    } else {
      const d = chart.data.datasets[0].data;
      d.push(value);
      if (d.length > limit) d.shift();
    }

    chart.update();
  },

  /* ========================================================================
   * UI UPDATES - SIDEBAR
   * ====================================================================== */

  /**
   * Update sidebar stats from MQ data
   * @param {object} data - System stats from MQ
   */
  updateSidebar: function (data) {
    // Remove loading state on first update
    const container = document.getElementById("sidebar-stats-container");
    if (container && container.classList.contains("loading-state")) {
      container.classList.remove("loading-state");
      container.querySelectorAll(".progress-bar").forEach((el) => {
        el.classList.remove("placeholder-shimmer");
        el.style.width = "0%";
      });
    }

    // Update CPU bars
    if (data.cpu) {
      data.cpu.forEach((val, i) => {
        const bar = document.querySelector(`.cpu-${i}`);
        if (bar) bar.style.width = val + "%";
      });

      const avg = (
        data.cpu.reduce((a, b) => a + b, 0) / data.cpu.length
      ).toFixed(2);
      document.getElementById("sidebar-cpu-val").innerText = avg + "%";
    }

    // Update Load Average
    if (data.loadavg) {
      document.getElementById("sidebar-load-val").innerText =
        `Load Avg: ${data.loadavg[0].toFixed(2)}, ${data.loadavg[1].toFixed(2)}, ${data.loadavg[2].toFixed(2)}`;
    }

    // Update Memory
    if (data.mem) {
      const used = (data.mem.used / 1073741824).toFixed(2);
      const total = (data.mem.total / 1073741824).toFixed(2);
      const avail = (data.mem.available / 1073741824).toFixed(2);
      const perc = (data.mem.used / data.mem.total) * 100;

      document.getElementById("sidebar-mem-bar").style.width = perc + "%";
      document.getElementById("sidebar-mem-details").innerText =
        `${used} GiB / ${total} GiB Avail: ${avail} GiB`;
    }

    // Update Swap
    if (data.swap) {
      const sUsed = (data.swap.used / 1048576).toFixed(2);
      const sTotal = (data.swap.total / 1073741824).toFixed(2);
      const sFree = (data.swap.free / 1073741824).toFixed(2);

      document.getElementById("sidebar-swap-bar").style.width =
        data.swap.percent + "%";
      document.getElementById("sidebar-swap-details").innerText =
        `${sUsed} MiB / ${sTotal} GiB Free: ${sFree} GiB`;
    }
  },

  /* ========================================================================
   * UI UPDATES - INSTANCE STATS
   * ====================================================================== */

  /**
   * Start polling instance stats from API
   */
  startStatsPolling: function () {
    // 1. Only poll on Dashboard page (check URL path)
    if (!window.SESSION_HASH || !window.location.pathname.includes('/labs/dashboard/')) {
      return;
    }

    const start = () => {
      if (this.statsInterval) clearInterval(this.statsInterval);

      const poll = () => {
        if (document.hidden) return;

        // HTTP is only a fallback: skip while live WS frames keep flowing
        // (last stream frame within ~3 intervals). Prevents duplicate
        // updates and steady 403 noise for non-owner views.
        if (this.lastStreamFrameAt && Date.now() - this.lastStreamFrameAt < 35000) return;

        fetch(`/api/labs/stats?hash=${window.SESSION_HASH}`)
          .then((res) => res.json())
          .then((data) => {
            if (data.status === "paused") {
              // Lab is paused — show idle state, stop polling
              this.updateUIIdle();
              if (this.statsInterval) {
                clearInterval(this.statsInterval);
                this.statsInterval = null;
              }
            } else if (data.status === "offline" || data.status === "initializing") {
              this.updateUIIdle();
              this.updateLiveBadge(null);
            } else if (data.status === "error") {
              // API error (e.g. ownership 403) — do not overwrite live WS data
              console.debug("[Dashboard] stats API error:", data.error || "no data");
            } else {
              // Payload without a status field = real stats frame
              this.updateUI(data);
            }
          })
          .catch((err) => {
            console.warn("Stats Fetch Error:", err.message);
            this.updateUIIdle();
          });
      };

      poll(); // Initial call
      this.statsInterval = setInterval(poll, 10000); // Sample-site parity: 10s polling
      this.startStatsStream(); // Live push via RabbitMQ Web-STOMP (HTTP poll stays as fallback)
    };

    const stop = () => {
      if (this.statsInterval) {
        clearInterval(this.statsInterval);
        this.statsInterval = null;
      }
    };

    // 2. Handle Visibility & HTMX Navigation Changes to save resources
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) {
        stop();
      } else {
        start();
      }
    });

    document.addEventListener("htmx:beforeSwap", () => {
      stop();
      if (window.LabStatsSocket) window.LabStatsSocket.disconnect();
    });

    // Start initially if visible
    if (!document.hidden) {
      start();
    }
  },

  /**
   * Subscribe to live container-stats frames pushed over RabbitMQ
   * Web-STOMP (sample-site parity: /exchange/node/<routing>/overview).
   * The 10s HTTP poll stays as catch-up/fallback when the WS is down.
   */
  startStatsStream: function () {
    if (!window.SESSION_HASH || !window.location.pathname.includes('/labs/dashboard/')) {
      return;
    }
    if (typeof TomSocketClient === "undefined") {
      return; // stomp/ws bundle unavailable
    }
    if (!window.LabStatsSocket) window.LabStatsSocket = new TomSocketClient();
    const socket = window.LabStatsSocket;
    if (socket.isActive()) return;

    socket.connect(
      "/exchange/node/node." + window.SESSION_HASH + ".overview",
      (data) => {
        if (!data || typeof data !== "object" || Array.isArray(data)) return;
        if (data.status) {
          this.updateUIIdle();
          this.updateLiveBadge(null);
          return;
        }
        // Mark the stream as the live data source (HTTP poll backs off)
        this.lastStreamFrameAt = Date.now();
        this.updateUI(data);
      },
      null,
      () => console.log("[Dashboard] Lab stats stream subscribed"),
    );
  },

  /**
   * Update UI with live stats
   * @param {object} data - Stats from API
   */
  updateUI: function (data) {
    // Reject unusable frames outright (error booleans, wrapped objects,
    // frames missing the docker-stats fields) instead of painting "undefined".
    if (!data || typeof data !== "object" || Array.isArray(data)) return;
    if (!data.CPUPerc || !Array.isArray(data.cpu_h) || data.cpu_h.length === 0) return;

    const safeSetText = (id, text) => { const el = document.getElementById(id); if (el) el.innerText = text; };
    const safeSetWidth = (id, width) => { const el = document.getElementById(id); if (el) el.style.width = width; };

    // Update text stats
    const pidContainer = document.getElementById("stat-pid-container");
    if (pidContainer) pidContainer.style.display = "block";
    
    safeSetText("stat-cpu-usage", data.CPUPerc);
    safeSetWidth("stat-cpu-bar", data.CPUPerc);
    safeSetText("stat-pid-count", data.PIDs);
    safeSetText("stat-cpu-throttled", data.CPUThrottled || "0%");
    safeSetText("stat-mem-perc", data.MemPerc);
    safeSetWidth("stat-mem-bar", data.MemPerc);
    safeSetText("stat-mem-info", data.MemUsage);

    // Live badge: staleness + "Last Seen" tooltip
    this.updateLiveBadge(data.last_update_time);

    const H = (arr, n) => (Array.isArray(arr) ? arr.slice(-n) : []);
    // Exact same array-format as the sample's n-1 indexed average helper:
    // avg = sum(v / length), i.e. arithmetic mean
    const avg = (arr) => arr.reduce((acc, v, i, a) => acc + v / a.length, 0);

    // Replace arrays + regenerate newest-first time labels every frame
    // (exact sample-site updateCharts behaviour), then update() so Chart.js
    // animates the transition (1000ms easeOutQuart by default).
    const setChart = (id, values, interval) => {
      const c = this.charts[id];
      if (!c) return;
      const len = (values[0] || []).length;
      c.data.labels = this.generateTime(data.last_update_time, len, interval);
      values.forEach((arr, i) => {
        if (c.data.datasets[i]) c.data.datasets[i].data = arr || [];
      });
      c.update();
    };

    // Container Load: 1m avg (6 pts @10s), 5m (15 pts), 15m (15 pts)
    setChart("chart-avg-1", [H(data.l1_h, 6)], 10);
    setChart("chart-avg-5", [H(data.l5_h, 15)], 10);
    setChart("chart-avg-15", [H(data.l15_h, 15)], 10);

    // History: CPU Peak, PID Max, Memory High (15 pts @10s)
    setChart("chart-peak-cpu", [H(data.cpu_h, 15)], 10);
    setChart("chart-max-pid", [H(data.pids_h, 15)], 10);
    setChart("chart-high-mem", [H(data.mem_h, 15)], 10);

    // IO cards: dual lines (Net: rx/tx, Block: read/write)
    setChart("chart-net-io", [H(data.net_h, 15), H(data.net_tx_h, 15)], 10);
    setChart("chart-block-io", [H(data.block_h, 15), H(data.block_w_h, 15)], 10);

    // Stat texts — computed from the arrays exactly like the sample site:
    // load avgs = array mean (0.0003), maxes from the history arrays.
    const l1 = avg(H(data.l1_h, 6)).toFixed(4);
    const l5 = avg(data.l5_h || []).toFixed(4);
    const l15 = avg(data.l15_h || []).toFixed(4);
    safeSetText("stat-load-1", l1);
    safeSetText("stat-load-5", l5);
    safeSetText("stat-load-15", l15);

    const cpu_max = Math.max(...H(data.cpu_h, 60));
    const pid_max = Math.max(...H(data.pids_h, 60));
    const mem_max = Math.max(...H(data.mem_h, 60));
    safeSetText("stat-peak-cpu", (cpu_max * 1).toFixed(2) + "%");
    safeSetText("stat-max-pid", pid_max);
    safeSetText("stat-high-mem", this.humanFileSize(mem_max * 1048576));

    safeSetText("stat-pid-count", data.PIDs);
    safeSetText("stat-mem-info", data.MemUsage);

    // Net IO text: upload ↑ &nbsp; download ↓ (exact sample-site innerHTML)
    const caretSvg = (dir) =>
      `<svg class="icon me-2"><use xlink:href="/assets/icons/free.svg#cil-caret-${dir}"></use></svg>`;
    const ioParts = (str) =>
      (str || "").split(" / ").map((p) => p.trim());
    const [netRx, netTx] = ioParts(data.NetIO);
    const netIoEl = document.getElementById("stat-net-io");
    if (netIoEl) {
      netIoEl.innerHTML =
        (netTx || "0B") + caretSvg("top") + " &nbsp; " +
        (netRx || "0B") + caretSvg("bottom");
    }
    const [blockR, blockW] = ioParts(data.BlockIO);
    const blockIoEl = document.getElementById("stat-block-io");
    if (blockIoEl) {
      blockIoEl.innerHTML =
        (blockR || "0B") + caretSvg("top") + " &nbsp; " +
        (blockW || "0B") + caretSvg("bottom");
    }

    // Update status badge
    const badgeArea = document.getElementById("badge-area");
    if (badgeArea && !badgeArea.innerHTML.includes("Running")) {
      badgeArea.innerHTML = `<span class="badge text-bg-success border-0 px-2 py-1 small pulse">Running</span>`;
    }
  },

  /**
   * Update the live badge with staleness + tooltip (sample-site parity)
   * @param {number|null} lastUpdate - epoch seconds from stats payload
   */
  updateLiveBadge: function (lastUpdate) {
    const badge = document.getElementById("badgelive");
    if (!badge) return;

    const LIVE_MAX_AGE = 20; // seconds — matches sample site behaviour
    let seen = "unknown";

    if (typeof lastUpdate === "number" && lastUpdate > 0) {
      const ms = lastUpdate * 1000;
      const age = (Date.now() - ms) / 1000;
      seen = this.relativeTime(ms);

      const isLive = age <= LIVE_MAX_AGE;
      badge.classList.toggle("bg-danger-gradient", isLive);
      badge.classList.toggle("pulse", isLive);
      badge.classList.toggle("bg-info-gradient", !isLive);
      badge.textContent = isLive ? "Live" : "Not Live";
    } else {
      badge.classList.remove("bg-danger-gradient", "pulse");
      badge.classList.add("bg-info-gradient");
      badge.textContent = "Not Live";
    }

    try {
      const tip = coreui.Tooltip.getOrCreateInstance(badge);
      tip.setContent({ ".tooltip-inner": "Last Seen: " + seen });
    } catch (e) {
      /* coreui tooltip unavailable */
    }
  },

  /**
   * Relative time like "just now" / "12s ago" / "4m ago"
   * @param {number} ms - timestamp in milliseconds
   */
  relativeTime: function (ms) {
    const s = Math.floor((Date.now() - ms) / 1000);
    if (s < 5) return "just now";
    if (s < 60) return s + "s ago";
    const m = Math.floor(s / 60);
    if (m < 60) return m + "m ago";
    const h = Math.floor(m / 60);
    if (h < 24) return h + "h ago";
    return new Date(ms).toLocaleString();
  },

  /**
   * Generate time labels for sparkline charts (exact sample-site logic):
   * labels are newest-first, stepping BACK by `interval` seconds.
   * @param {number} lastUpdate - epoch seconds from the stats payload
   * @param {number} length   - number of data points
   * @param {number} interval - seconds between points (default 10)
   * @returns {string[]} array of "H:MM:SS AM/PM" labels, newest first
   */
  generateTime: function (lastUpdate, length, interval = 10) {
    var time = [];
    var now = new Date(lastUpdate * 1000);
    for (var i = 0; i < length; i++) {
      time.push(now.toLocaleTimeString());
      now.setTime(now.getTime() - interval * 1000);
    }
    return time;
  },

  /**
   * SI file size formatter (sample-site humanFileSize parity)
   * @param {number|string} size - bytes
   */
  humanFileSize: function (size) {
    size = Number(size) || 0;
    const units = ["B", "kB", "MB", "GB", "TB"];
    let i = 0, b = size;
    while (b >= 1000 && i < units.length - 1) { b /= 1000; i++; }
    return (i === 0 ? Math.round(b) : b.toFixed(2)) + units[i];
  },

  /**
   * Read a CoreUI CSS custom property (sample uses coreui.Utils.getStyle)
   */
  cuiColor: function (name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  },

  /**
   * Global chart options – mirrors the sample site (_chartOpts)
   */
  _chartOpts : {
    plugins: { legend: { display: false } },
    maintainAspectRatio: false,
    scales: {
      x: { display: false },
      y: { display: false }
    },
    elements: {
      line: { borderWidth: 2, tension: 0.4 },
      point: { radius: 0 }
    }
  },

  /**
   * Reset UI to idle/offline state
   */
  updateUIIdle: function () {
    const resets = {
      "stat-cpu-usage": "",
      "stat-cpu-throttled": "",
      "stat-mem-perc": "",
      "stat-mem-info": "",
      "stat-load-1": "0",
      "stat-load-5": "0",
      "stat-load-15": "0",
      "stat-peak-cpu": "",
      "stat-net-io": "",
      "stat-block-io": "",
      "stat-max-pid": "",
      "stat-high-mem": "",
    };

    for (let id in resets) {
      const el = document.getElementById(id);
      if (el) el.innerText = resets[id];
    }

    ["stat-cpu-bar", "stat-mem-bar"].forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.style.width = "0%";
    });

    const badgeArea = document.getElementById("badge-area");
    if (badgeArea) {
      badgeArea.innerHTML = `<span class="badge text-bg-danger border-0 px-2 py-1 small">Offline</span>`;
    }

    const pidContainer = document.getElementById("stat-pid-container");
    if (pidContainer) pidContainer.style.display = "none";

    // Reset charts
    Object.values(this.charts).forEach((chart) => {
      chart.data.datasets.forEach((dataset) => {
        dataset.data = new Array(this.historyLimit).fill(null);
      });
      chart.update();
    });
  },

  /* ========================================================================
   * TERMINAL / LOG MANAGEMENT
   * ====================================================================== */

  /**
   * Clear terminal display
   */
  resetTerminal: function () {
    const container = document.getElementById("live-logs-container");
    if (container) container.innerHTML = "";
  },

  /**
   * Append a command prompt line to terminal
   * @param {string} cmd - Command text
   */
  appendCommand: function (cmd) {
    const container = document.getElementById("live-logs-container");
    if (!container) return;

    const user = window.LAB_USER || "tom";
    const host = "Tomlabs";
    const div = document.createElement("div");
    div.className = "log-entry term-cmd-entry";
    div.innerHTML = `<span class="term-user">${Dashboard.escapeHtml(user)}</span>@<span class="term-host" style="color:#FFA500;">${Dashboard.escapeHtml(host)}</span> <span class="term-symbol">$</span> <span class="text-white">${Dashboard.escapeHtml(cmd)}</span>`;
    container.appendChild(div);
  },

  /**
   * Append a log message to terminal (called from MQ)
   * @param {object|string} data - Log data from MQ
   */
  appendLog: function (data) {
    const container = document.getElementById("live-logs-container");
    if (!container) return;

    // Handle structured progress from backend: {progress: pct, label: label}
    if (data && typeof data.progress === 'number') {
      if (typeof DeployProgress !== 'undefined') {
        const status = data.progress >= 100 ? 'completed' : 'running';
        DeployProgress.smoothUpdate(data.progress, data.label, status);
        if (data.progress >= 100) {
          DeployProgress.markComplete();
        }
      }
      return; // Progress messages don't go into the log panel
    }

    // Per-run sequence dedupe: drop lines already rendered (gap-fill overlap,
    // reconnect races). While a gap-fill fetch is in flight, hold live lines
    // so fetched (older) lines render first, then flush — order stays intact.
    if (data && typeof data.seq === 'number') {
      const seqKey = data.run || window.SESSION_HASH || '';
      if (typeof Dashboard.logSeq[seqKey] === 'number' && data.seq <= Dashboard.logSeq[seqKey]) {
        return;
      }
      if (Dashboard.logGap.fetching) {
        Dashboard.logGap.pending.push(data);
        return;
      }
      // Cross-session watermark: a line ≤ the mark this browser already saw
      // (survives reloads) is history — past page sessions rendered it.
      const saved = Dashboard.gapStateLoad();
      if (saved && saved.run === seqKey && data.seq <= saved.seq) {
        Dashboard.logSeq[seqKey] = Math.max(Dashboard.logSeq[seqKey] ?? -1, saved.seq);
        return;
      }
      Dashboard.logSeq[seqKey] = data.seq;
      Dashboard.gapStateSave(seqKey, Math.max(data.seq, saved && saved.run === seqKey ? saved.seq : -1));
    }

    // Extract message
    let msg = data.log || data.message || data;

    // Parse for deploy progress (fallback: log-pattern matching)
    if (typeof DeployProgress !== 'undefined') {
      DeployProgress.parseLog(msg);
    }

    // Clean up message formatting
    msg = msg.replace(/^\[\d{2}:\d{2}:\d{2}\]\s*/, "");
    msg = msg.replace(/^(\[\*\]\s*)+/, "[*] ");
    msg = msg.replace(/^(\[!\]\s*)+/, "[!] ");

    // Duplicate detection - skip if last log is identical
    const lastEntry = container.lastElementChild;
    if (lastEntry && lastEntry.innerText === msg) return;

    // Create log entry
    const div = document.createElement("div");
    div.className = "log-entry";

    // Color coding
    if (msg.startsWith("[✓]")) div.style.color = "#a6e3a1";
    if (msg.startsWith("[!]")) {
        div.style.color = "#f38ba8";
        // Show TomNotify for critical background errors
        if (msg.includes("Lab is not running")) {
            if (window.TomNotify) TomNotify.show("Lab is not running. Please start it first.", "Error", "warning", 5000);
        }
    }

    div.innerText = msg;
    container.appendChild(div);

    // Auto-scroll to bottom
    const viewport = document.getElementById("terminal-viewport");
    if (viewport) viewport.scrollTop = viewport.scrollHeight;

    // Check for completion messages
    const lower = msg.toLowerCase();
    // Code-server launch markers ("started successfully" from labsctl, the
    // worker's "[✓] Code-server ready.") complete the Launch flow — they must
    // never trigger the dashboard auto-reload: the IDE opens in its own tab
    // and reloading here wipes the live log panel the user is watching.
    const isCodeServerLaunch = /Code-server (started successfully|is already running|ready)/i.test(msg);
    if (
      msg.includes("[*] reload") ||
      (msg.includes("[✓]") &&
        (lower.includes("deployment complete") ||
          lower.includes("successfully") ||
          lower.includes("graceful shutdown") ||
          lower.includes("now offline") ||
          lower.includes("complete")))
    ) {
      // Sequence finished
      this.isProcessing = false;

      // Update ActivityTracker
      if (typeof ActivityTracker !== "undefined") {
        ActivityTracker.setProcessing(false);
      }

      if (isCodeServerLaunch) return;

      // markComplete() already scheduled a reload (2s) — don't schedule a
      // second, competing one here. Only the htmx fallback fires when the
      // structured/raw-log completion path did not run (e.g. stop, offline).
      if (typeof DeployProgress !== "undefined" && DeployProgress._completed) {
        return;
      }

      // Increased delay to 4s to ensure DB writes are fully committed/visible to PHP
      setTimeout(() => {
        if (typeof htmx !== 'undefined') {
          htmx.ajax('GET', location.href, '#main-content');
        } else {
          location.reload();
        }
      }, 4000);
    }
  },

  /**
   * Recover log lines missed while the WebSocket was disconnected.
   * Called via LogSocket's onSubscribed — fires on first subscribe AND after
   * every auto-reconnect. STOMP topics have no replay, so we refill from the
   * per-run file (/var/log/labsctl/runs/<run>.log) through /api/labs/logs —
   * but ONLY the lines after our persisted watermark: a page that watched the
   * run to the end reloads to an EMPTY terminal (everything was already seen;
   * seq dedupe handles the overlap), while a viewer who missed chunks mid-run
   * gets exactly those back.
   * Seq dedupe in appendLog guarantees every line appears exactly once.
   */
  gapFillLogs: async function (hash) {
    const target = hash || window.SESSION_HASH;
    if (!target) return;
    if (Dashboard.logGap.fetching) return;
    Dashboard.logGap.fetching = true;
    try {
      const saved = this.gapStateLoad();
      const after = saved ? saved.seq : -1;

      const resp = await fetch(
        `/api/labs/logs?hash=${encodeURIComponent(target)}&after=${after}&ts=${Date.now()}`
      );
      if (resp.ok) {
        const data = await resp.json();
        if (data && data.success && Array.isArray(data.lines)) {
          const runKey = String(data.run_id || "");
          // Different run than the one we watched → the run we saved was not
          // this file. If it is still active, show it from the top (we never
          // saw it); if it already finished leave the terminal empty — a
          // finished run is history, not missed lines.
          const isSameRun = !saved || saved.run === runKey;
          const shouldRender = isSameRun || data.active;
          const sequenceExact = data.sequence_exact !== false;
          const legacyKey = `tomlab.gapfill.legacy.${target}.${runKey}`;
          let legacyAlreadyRendered = false;
          if (!sequenceExact) {
            try {
              legacyAlreadyRendered = sessionStorage.getItem(legacyKey) === "1";
            } catch (_) { /* sessionStorage unavailable — allow replay */ }
          }

          if (shouldRender && (sequenceExact || !legacyAlreadyRendered)) {
            for (const l of data.lines) {
              Dashboard.appendLog({ log: l.log, seq: l.seq, run: runKey });
            }
            if (!sequenceExact) {
              try {
                sessionStorage.setItem(legacyKey, "1");
              } catch (_) { /* sessionStorage unavailable — allow replay */ }
            }
          }

          if (sequenceExact) {
            // Persist the waterline only when the source provides real sequence
            // numbers; legacy database snapshots cannot safely advance it.
            const liveMax =
              (typeof Dashboard.logSeq[runKey] === "number" && Dashboard.logSeq[runKey]) ||
              (data.last_seq ?? -1);
            this.gapStateSave(runKey, Math.max(after, liveMax, data.last_seq ?? -1));
          }
        }
      } else {
        console.warn("[Dashboard] log gap-fill HTTP " + resp.status);
      }
    } catch (e) {
      console.warn("[Dashboard] log gap-fill failed:", e);
    } finally {
      Dashboard.logGap.fetching = false;
      const pend = Dashboard.logGap.pending.splice(0);
      for (const p of pend) Dashboard.appendLog(p);
    }
  },
};

/* ============================================================================
 * ON-DEMAND DATA FETCHING (security: no credentials in page source)
 * ========================================================================== */
const LabData = {
  _config: null,
  _domains: null,
  _fetching: { config: null, domains: null },

  async fetch(type = 'all') {
    if (!window.SESSION_HASH) return {};
    
    // Return cached if available
    if (type === 'config' && this._config) return this._config;
    if (type === 'domains' && this._domains) return this._domains;
    
    // Avoid duplicate fetches
    if (this._fetching[type]) return this._fetching[type];
    
    this._fetching[type] = fetch(`/api/labs/lab_data?hash=${window.SESSION_HASH}&type=${type}`)
      .then(res => res.json())
      .then(data => {
        if (data.error) throw new Error(data.error);
        if (data.config) this._config = data.config;
        if (data.domains) this._domains = data.domains;
        this._fetching[type] = null;
        return data;
      })
      .catch(err => {
        console.warn('LabData fetch error:', err);
        this._fetching[type] = null;
        return {};
      });
    
    return this._fetching[type];
  },

  async getConfig() {
    const data = await this.fetch('config');
    return data.config || null;
  },

  async getDomainUsage() {
    const data = await this.fetch('domains');
    return data.domains || {};
  },

  clearCache() {
    this._config = null;
    this._domains = null;
  }
};

/* ============================================================================
 * LAB TYPE CONFIGURATION
 * Adding a new lab type = add ONE entry here. No more if/else chains.
 * ========================================================================== */
const LAB_FIELD_CONFIG = {
  minio:   { minio: 'block', n8n: 'none', vsc: 'none', gui: 'none', expose: 'none', domainSel: 'none', proxies: 'none' },
  n8n:     { minio: 'none', n8n: 'block', vsc: 'none', gui: 'none', expose: 'none', domainSel: 'none', proxies: 'none' },
  gui_essentials: { minio: 'none', n8n: 'none', vsc: 'none', gui: 'flex', expose: 'none', domainSel: 'none', proxies: 'none' },
  // default covers essentials, docker, kali, zephyr, etc.
  default: { minio: 'none', n8n: 'none', vsc: 'flex', gui: 'none', expose: 'flex', proxies: 'block' },
};

const LAB_FORM_CONFIG = {
  minio:   ['minio_console_domain', 'minio_api_domain'],
  n8n:     ['n8n_domain'],
  gui_essentials: ['gui_domain_selector'],
  default: [],
};

const LAB_ACTION_CONFIG = {
  minio:   { launch: 'minioModal' },
  n8n:     { launch: 'n8n_url' },
  default: { launch: 'codeInfoModal' },
};

function getLabFieldConfig(type) {
  return LAB_FIELD_CONFIG[type] || LAB_FIELD_CONFIG.default;
}

function getLabFormFields(type) {
  return LAB_FORM_CONFIG[type] || LAB_FORM_CONFIG.default;
}

function setLabFieldVisibility(type) {
  const cfg = getLabFieldConfig(type);
  const ids = {
    minio: 'minio_domain_wrapper',
    n8n: 'n8n_domain_wrapper',
    vsc: 'vsc_domain_wrapper',
    gui: 'gui_domain_wrapper',
    expose: 'expose_web_wrapper',
    proxies: 'http_proxies_wrapper',
  };
  for (const [key, display] of Object.entries(cfg)) {
    const el = document.getElementById(ids[key]);
    if (el) el.style.display = display;
  }
  // Domain selection visibility depends on expose_web toggle
  const wrapper = document.getElementById('domain_selection_wrapper');
  if (wrapper) {
    const exposeToggle = document.getElementById('expose_web_toggle');
    const isExposed = exposeToggle ? exposeToggle.value === 'true' : false;
    wrapper.style.display = isExposed ? 'flex' : 'none';
  }
}

/* ============================================================================
 * LAB ACTION HANDLERS
 * ========================================================================== */
/**
 * handleDeploy — fetches modal HTML on-demand via API (security: no credentials in page source)
 */
async function handleDeploy(btn, labType) {
  if (Dashboard.isProcessing) return;

  Dashboard.toggleLoading(btn, true);

  try {
    const type = labType || window.LAB_TYPE || "essentials";
    const hash = window.SESSION_HASH;

    // 1. Fetch modal content on-demand
    const response = await fetch(`/api/labs/redeploy?hash=${hash}&_t=${Date.now()}`, {
      credentials: 'same-origin'
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const html = await response.text();

    // 2. Remove any previous redeployModal, then inject into body
    const oldModal = document.getElementById('redeployModal');
    if (oldModal) oldModal.remove();
    document.body.insertAdjacentHTML('beforeend', html);

    // 3. Reset dropdown state
    const domainDropdown = document.getElementById("domain_dropdown");
    if (domainDropdown) domainDropdown.style.display = "none";

    const dropdownArrow = document.getElementById("dropdown_arrow");
    if (dropdownArrow) {
      dropdownArrow.classList.remove("bx-chevron-up");
      dropdownArrow.classList.add("bx-chevron-down");
    }

    // 4. Config-driven field visibility
    setLabFieldVisibility(type);

    // 5. Bind confirm button
    document.getElementById("redeploy-confirm-btn").onclick = () => executeRedeploy(type);

    // 6. Show modal
    new coreui.Modal(document.getElementById("redeployModal")).show();

    // 7. Draw chips from saved key selection (data attribute, never inline script)
    setTimeout(() => {
      updateSelectedDomains();
      updateDomainAvailability();
      const container = document.getElementById("ssh_key_container");
      let savedKeyIds = null;
      if (container && container.dataset.savedKeys) {
        try { savedKeyIds = JSON.parse(container.dataset.savedKeys); } catch (e) { savedKeyIds = null; }
      }
      initSshKeySelection(savedKeyIds);
    }, 200);
  } catch (e) {
    console.error("Deploy Error:", e);
    if (typeof TomNotify !== 'undefined') {
      TomNotify.show("Failed to load deploy form: " + e.message, "Error", "danger", 5000);
    }
  } finally {
    Dashboard.toggleLoading(btn, false);
  }
}

/**
 * Executes the actual POST request
 */
async function executeRedeploy(labType) {
  const modalEl = document.getElementById("redeployModal");
  const type = labType || window.LAB_TYPE || "essentials";
  const modal = coreui.Modal.getInstance(
    document.getElementById("redeployModal"),
  );

  // 1. Collect form data
  const cfg = getLabFieldConfig(type);
  const vscEl = document.getElementById("vsc_domain_selector");
  const guiEl = document.getElementById("gui_domain_selector");
  const vscDomain = (cfg.vsc !== 'none' && vscEl) ? vscEl.value : "";
  const guiDomain = (cfg.gui !== 'none' && guiEl) ? guiEl.value : "";
  const exposeToggleEl = document.getElementById("expose_web_toggle");
  const exposeWeb = exposeToggleEl ? exposeToggleEl.value : "false";
  const checkedDomains = modalEl.querySelectorAll(".domain-selector:checked");
  const domains = Array.from(checkedDomains).map((cb) => cb.value);

  // Collect lab-specific domain fields (config-driven, only visible)
  const labFields = getLabFormFields(type);
  const labFormData = {};
  labFields.forEach(fieldId => {
    const el = document.getElementById(fieldId);
    if (el && el.offsetParent !== null) labFormData[fieldId] = el.value;
  });

  // Collect proxy inputs if present
  const proxyPorts = Array.from(modalEl.querySelectorAll("input[name='deploy_proxy_port[]']")).map(el => el.value);
  const proxyDomains = Array.from(modalEl.querySelectorAll("select[name='deploy_proxy_domain[]']")).map(el => el.value);

    modal.hide();
    Dashboard.isProcessing = true;
    if (typeof ActivityTracker !== "undefined")
        ActivityTracker.setProcessing(true);

  // Add Grow Animation to Deployment Button (matches Stop/Launch behavior)
  const deployBtn = document.getElementById("btn-deploy-action"); // Modal button
  if (deployBtn) {
    deployBtn.classList.add("disabled");
    deployBtn.innerHTML = '<span class="spinner-grow spinner-grow-sm me-2" role="status" aria-hidden="true"></span> Processing';
  }

  // ALSO trigger the main header redeploy button animation
  const headerRedeployBtn = document.querySelector('.btn-lab-deploy');
  if (headerRedeployBtn) {
    Dashboard.toggleLoading(headerRedeployBtn, true);
  }

  try {
    // 2. Log to Terminal (Now shows 'minio' correctly)
    Dashboard.resetTerminal();
    Dashboard.appendCommand(
      `labsctl redeploy ${type} --hash=${window.SESSION_HASH}`,
    );

    // 3. Handshake with PHP API
    const formData = new URLSearchParams();
    formData.append("lab", type);
    formData.append("hash", window.SESSION_HASH);
    formData.append("expose_web", exposeWeb);
    formData.append("code_domain", vscDomain);

    // Append selected IP
    const ipEl = document.getElementById("reallocate_ip_selector");
    if (ipEl) formData.append("internal_ip", ipEl.value);

    // Append lab-specific domain fields
    for (const [fieldId, value] of Object.entries(labFormData)) {
      formData.append(fieldId, value);
    }

    domains.forEach((d) => formData.append("domains[]", d));

    proxyPorts.forEach((port, idx) => {
      if (port && proxyDomains[idx]) {
        formData.append("deploy_proxy_port[]", port);
        formData.append("deploy_proxy_domain[]", proxyDomains[idx]);
      }
    });

    // SSH key selection for this redeploy (multi-select array).
    // Only checked keys are sent; absent/empty means "all enabled keys (default)".
    const checkedSshKeys = modalEl.querySelectorAll(".ssh-key-checkbox:checked");
    checkedSshKeys.forEach((cb) => formData.append("ssh_key_selection[]", cb.value));

    const response = await fetch("/api/labs/deploy", {
      method: "POST",
      body: formData,
    });

    const data = await response.json();
    if (!response.ok || data.status !== "success") {
      throw new Error(data.error || `HTTP ${response.status}`);
    }

    if (data.hash) {
      const prevHash = window.SESSION_HASH;
      window.SESSION_HASH = data.hash;

      // Only reconnect if the topic actually changed or the socket dropped.
      // Tearing down a healthy socket opens a gap where early worker output
      // is lost forever (topic exchange, no durable queue for the browser),
      // so the bar would sit at 0%. For a same-hash redeploy the socket is
      // already on logs.<hash> — leave it alone.
      if (data.hash !== prevHash || !LogSocket.isConnected) {
        console.log("[Dashboard] socket reconnecting to: " + data.hash);
        LogSocket.disconnect();
        LogSocket.connect("logs." + data.hash, (d) => Dashboard.appendLog(d), null, () => Dashboard.gapFillLogs());
      }
    }

    Dashboard.appendLog("[*] Handshake accepted. Starting stream...");
    
    // Start progress tracking (parses logs from WebSocket)
    DeployProgress.start();
  } catch (e) {
    console.error("Redeploy Error:", e);
    Dashboard.appendLog("[!] Redeploy failed: " + e.message);
    Dashboard.isProcessing = false;
    DeployProgress.hide();
    if (headerRedeployBtn) Dashboard.toggleLoading(headerRedeployBtn, false);
    if (deployBtn) { deployBtn.classList.remove("disabled"); deployBtn.innerHTML = '<i class="bx bx-refresh fs-6 text-dark"></i> <span class="small text-dark">Redeploy</span>'; }
    if (typeof TomNotify !== "undefined") {
      TomNotify.show("Redeploy failed: " + e.message, "Error", "danger", 5000);
    }
  }
}

/**
 * Deployment Progress Tracker
 * Parses live WebSocket logs to calculate progress percentage
 */
const DeployProgress = {
  active: false,
  progress: 0,
  _completed: false,
  
  // Deploy step patterns mapped to percentage
  steps: [
    [/Deployment initiated/i, 5, 'Initializing'],
    [/Fetching lab metadata/i, 8, 'Loading metadata'],
    [/Starting deployment for user/i, 10, 'Starting'],
    [/Instance ID:/i, 12, 'Preparing'],
    [/Reusing existing lab IP|Assigned Docker IP/i, 15, 'Assigning IP'],
    [/Checking for conflicting containers/i, 18, 'Checking containers'],
    [/No existing container|Removing existing container/i, 20, 'Cleaning up'],
    [/Storage preserved/i, 25, 'Preserving storage'],
    [/Clearing stale VPN/i, 28, 'Clearing VPN'],
    [/Removing stale WireGuard/i, 30, 'Removing old peer'],
    [/Peer removed/i, 32, 'Peer removed'],
    [/Reusing existing keys|Generating new/i, 35, 'Configuring keys'],
    [/Peer re-registered/i, 38, 'Peer registered'],
    [/Provisioning/i, 40, 'Provisioning'],
    [/Waiting for container/i, 45, 'Starting container'],
    [/Configuring network routing/i, 50, 'Configuring network'],
    [/Routing and firewall configured/i, 55, 'Firewall ready'],
    [/Optimizing Apache/i, 58, 'Configuring Apache'],
    [/Configuring user environment/i, 60, 'Setting up user'],
    [/Syncing ssh/i, 62, 'Syncing SSH'],
    [/Starting user configuration/i, 65, 'Creating user'],
    [/User .* created/i, 68, 'User created'],
    [/System password set/i, 70, 'Password set'],
    [/SSH configured/i, 72, 'SSH ready'],
    [/Bash environment/i, 74, 'Shell ready'],
    [/Configuring WireGuard tunnel/i, 76, 'Setting up VPN'],
    [/WireGuard configured/i, 80, 'VPN ready'],
    [/Configuring persistent storage/i, 82, 'Linking storage'],
    [/Storage links configured/i, 85, 'Storage ready'],
    [/Setting up Code-Server/i, 88, 'Starting Code-Server'],
    [/Code-server started/i, 90, 'Code-Server ready'],
    [/Applying firewall rules/i, 92, 'Applying firewall'],
    [/Firewall rules applied/i, 94, 'Firewall ready'],
    [/Finalizing Traefik/i, 96, 'Configuring proxy'],
    [/Traefik config written/i, 98, 'Proxy configured'],
    [/Deployment Complete|Deploy complete|Access URL:/i, 100, 'Complete'],
  ],
  
  show() {
    const el = document.getElementById('deploy-progress-container');
    if (el) el.classList.remove('d-none');
  },
  
  hide() {
    const el = document.getElementById('deploy-progress-container');
    if (el) el.classList.add('d-none');
  },
  
  update(progress, label, status) {
    this.progress = progress;
    const bar = document.getElementById('deploy-progress-bar');
    const pct = document.getElementById('deploy-progress-percent');
    const lbl = document.getElementById('deploy-progress-label');
    const icon = document.getElementById('deploy-progress-icon');
    
    if (bar) {
      bar.style.width = progress + '%';
      bar.setAttribute('aria-valuenow', progress);
      bar.classList.remove('progress-bar-striped', 'progress-bar-animated', 'bg-success', 'bg-danger');
      if (status === 'running') {
        bar.classList.add('progress-bar-striped', 'progress-bar-animated');
        bar.style.background = 'linear-gradient(90deg, #00d4ff, #00ff88)';
      } else if (status === 'completed') {
        bar.classList.add('bg-success');
        bar.style.background = '';
      } else if (status === 'failed') {
        bar.classList.add('bg-danger');
        bar.style.background = '';
      }
    }
    if (pct) pct.textContent = progress + '%';
    if (lbl) lbl.textContent = label || 'Deploying...';
    if (icon) {
      if (status === 'completed') icon.textContent = '✅';
      else if (status === 'failed') icon.textContent = '❌';
      else icon.textContent = '🚀';
    }
  },
  
  // Called by Dashboard.appendLog for each new log line
  parseLog(line) {
    if (!this.active) return;
    
    for (const [pattern, pct, label] of this.steps) {
      if (pattern.test(line) && pct > this.progress) {
        this.update(pct, label, 'running');
        break;
      }
    }
    
    // Check completion — route through markComplete so we only ever
    // schedule ONE reload no matter which path detects it first.
    if (/Deployment Complete|Deploy complete|Access URL:/i.test(line)) {
      this.markComplete();
    }
    
    // Check failure
    if (/\[!\].*failed|Error:/i.test(line)) {
      this.update(this.progress, 'Failed', 'failed');
      this.active = false;
    }
  },
  
  // Smooth progress animation — interpolates between current and target
  _animFrame: null,
  _targetPct: 0,
  
  smoothUpdate(targetPct, label, status) {
    this._targetPct = targetPct;
    if (this._animFrame) cancelAnimationFrame(this._animFrame);
    
    const animate = () => {
      const diff = this._targetPct - this.progress;
      if (Math.abs(diff) < 0.5) {
        this.update(this._targetPct, label, status);
        return;
      }
      // Ease towards target (speed proportional to distance)
      this.progress += diff * 0.15;
      this.update(Math.round(this.progress), label, status);
      this._animFrame = requestAnimationFrame(animate);
    };
    animate();
  },
  
  // Single completion path. Both the structured {progress:100} message and
  // the raw "Deployment Complete" log can detect the end of a deploy — this
  // makes them idempotent so only ONE reload is ever scheduled.
  markComplete() {
    if (this._completed) return;
    this._completed = true;
    this.progress = 100;
    this.update(100, 'Complete', 'completed');
    this.active = false;
    setTimeout(() => window.location.reload(), 2000);
  },

  start() {
    this.active = true;
    this.progress = 0;
    this._completed = false;
    this.show();
    this.update(0, 'Starting deployment...', 'running');
  },
  
  stop() {
    this.active = false;
    setTimeout(() => this.hide(), 3000);
  }
};

/**
 * Handle Stop button click - Show Modal
 */
function handleStop() {
  if (Dashboard.isProcessing) return;
  const modalEl = document.getElementById("stopModal");
  if (!modalEl) { console.error("stopModal element not found"); return; }
  let modal = coreui.Modal.getInstance(modalEl);
  if (!modal) modal = new coreui.Modal(modalEl, { backdrop: true, keyboard: true });
  document.getElementById("stop-confirm-btn").onclick = () => executeStop();
  modal.show();
}

/**
 * Execute the actual stop request
 */
async function executeStop() {
  const modalEl = document.getElementById("stopModal");
  const modal = coreui.Modal.getInstance(modalEl);
  const btn = document.getElementById("stop-confirm-btn");
  const headerBtn = document.getElementById("btn-stop-action");
  const type = window.LAB_TYPE || "essentials";

  modal.hide();
  Dashboard.isProcessing = true;
  if (typeof ActivityTracker !== "undefined") {
    ActivityTracker.setProcessing(true);
  }

  // Trigger header button animation too
  if (headerBtn) Dashboard.toggleLoading(headerBtn, true);

  // Update modal button state (if visible)
  if (btn) {
    btn.classList.add("disabled");
    btn.innerHTML = '<span class="spinner-grow spinner-grow-sm me-2" role="status" aria-hidden="true"></span> Stopping...';
  }

  Dashboard.resetTerminal();
  Dashboard.appendCommand(`labsctl stop ${type} --hash=${window.SESSION_HASH}`);

  // Wait a bit then stop
  await new Promise((r) => setTimeout(r, 300));
  Dashboard.appendLog("[*] Analyzing active session hooks...");

  try {
    const response = await fetch("/api/labs/stop", {
      method: "POST",
      body: new URLSearchParams({
        lab: type,
        hash: window.SESSION_HASH
      }),
    });

    const data = await response.json();
    if (data.status === 'success') {
      Dashboard.appendLog("[*] Shutdown signal acknowledged. Streaming logs...");
    } else {
      Dashboard.appendLog(`[!] Error: ${data.error || 'Shutdown request failed'}`);
      Dashboard.isProcessing = false;
      if (headerBtn) Dashboard.toggleLoading(headerBtn, false);
    }
  } catch (e) {
    console.error("Stop Error:", e);
    if (headerBtn) Dashboard.toggleLoading(headerBtn, false);
    Dashboard.isProcessing = false;
  }
}

/**
 * Pause Lab - Freeze processes, keep memory, zero CPU
 */
function handlePause() {
  if (Dashboard.isProcessing) return;
  const modalEl = document.getElementById("pauseModal");
  if (!modalEl) {
    // No modal found, execute directly
    executePause();
    return;
  }
  let modal = coreui.Modal.getInstance(modalEl);
  if (!modal) modal = new coreui.Modal(modalEl, { backdrop: true, keyboard: true });
  document.getElementById("pause-confirm-btn").onclick = () => executePause();
  modal.show();
}

/**
 * Execute the actual pause request
 */
async function executePause() {
  const modalEl = document.getElementById("pauseModal");
  const modal = modalEl ? coreui.Modal.getInstance(modalEl) : null;
  const btn = document.getElementById("pause-confirm-btn");
  const headerBtn = document.getElementById("btn-pause-action");
  const type = window.LAB_TYPE || "essentials";

  if (modal) modal.hide();
  Dashboard.isProcessing = true;
  if (typeof ActivityTracker !== "undefined") {
    ActivityTracker.setProcessing(true);
  }

  if (headerBtn) Dashboard.toggleLoading(headerBtn, true);
  if (btn) {
    btn.classList.add("disabled");
    btn.innerHTML = '<span class="spinner-grow spinner-grow-sm me-2" role="status" aria-hidden="true"></span> Pausing...';
  }

  Dashboard.resetTerminal();
  Dashboard.appendCommand(`labsctl lab pause --hash=${window.SESSION_HASH}`);
  await new Promise((r) => setTimeout(r, 300));
  Dashboard.appendLog("[*] Freezing container processes...");

  try {
    const response = await fetch("/api/labs/pause", {
      method: "POST",
      body: new URLSearchParams({
        lab: type,
      }),
    });

    const data = await response.json();
    if (data.status === 'success') {
      Dashboard.appendLog("[✓] Lab paused. CPU: 0%, Memory: preserved");
      // Reload page after short delay to show paused state
      setTimeout(() => location.reload(), 1500);
    } else if (data.code === 'lab_broken') {
      // Backend says the container is gone/exited but the UI said running:
      // never show engine internals here, just tell the user what to do.
      Dashboard.appendLog("[!] Lab is not active in the backend.");
      if (window.TomNotify) {
        TomNotify.show("Somehow the lab is broken. Redeploy it to continue learning.", "Lab", "danger");
      }
      setTimeout(() => location.reload(), 2500);
    } else {
      Dashboard.appendLog(`[!] Error: ${data.error || 'Pause request failed'}`);
      Dashboard.isProcessing = false;
      if (headerBtn) Dashboard.toggleLoading(headerBtn, false);
    }
  } catch (e) {
    console.error("Pause Error:", e);
    Dashboard.appendLog(`[!] Error: ${e.message}`);
    if (headerBtn) Dashboard.toggleLoading(headerBtn, false);
    Dashboard.isProcessing = false;
  }
}

/**
 * Resume Lab - Unfreeze processes, restore CPU
 */
function handleResume() {
  if (Dashboard.isProcessing) return;
  const modalEl = document.getElementById("resumeModal");
  if (!modalEl) {
    // No modal found, execute directly
    executeResume();
    return;
  }
  let modal = coreui.Modal.getInstance(modalEl);
  if (!modal) modal = new coreui.Modal(modalEl, { backdrop: true, keyboard: true });
  document.getElementById("resume-confirm-btn").onclick = () => executeResume();
  modal.show();
}

/**
 * Execute the actual resume request
 */
async function executeResume() {
  const modalEl = document.getElementById("resumeModal");
  const modal = modalEl ? coreui.Modal.getInstance(modalEl) : null;
  const btn = document.getElementById("resume-confirm-btn");
  const headerBtn = document.getElementById("btn-resume-action");
  const type = window.LAB_TYPE || "essentials";

  if (modal) modal.hide();
  Dashboard.isProcessing = true;
  if (typeof ActivityTracker !== "undefined") {
    ActivityTracker.setProcessing(true);
  }

  if (headerBtn) Dashboard.toggleLoading(headerBtn, true);
  if (btn) {
    btn.classList.add("disabled");
    btn.innerHTML = '<span class="spinner-grow spinner-grow-sm me-2" role="status" aria-hidden="true"></span> Resuming...';
  }

  Dashboard.resetTerminal();
  Dashboard.appendCommand(`labsctl lab resume --hash=${window.SESSION_HASH}`);
  await new Promise((r) => setTimeout(r, 300));
  Dashboard.appendLog("[*] Unfreezing container processes...");

  try {
    const response = await fetch("/api/labs/resume", {
      method: "POST",
      body: new URLSearchParams({
        lab: type,
      }),
    });

    const data = await response.json();
    if (data.status === 'success') {
      Dashboard.appendLog("[✓] Lab resumed. All systems restored");
      // Reload page after short delay to show running state
      setTimeout(() => location.reload(), 1500);
    } else if (data.code === 'lab_broken') {
      // Backend says the container is gone/exited but the UI said paused:
      // never show engine internals here, just tell the user what to do.
      Dashboard.appendLog("[!] Lab is not active in the backend.");
      if (window.TomNotify) {
        TomNotify.show("Somehow the lab is broken. Redeploy it to continue learning.", "Lab", "danger");
      }
      setTimeout(() => location.reload(), 2500);
    } else {
      Dashboard.appendLog(`[!] Error: ${data.error || 'Resume request failed'}`);
      Dashboard.isProcessing = false;
      if (headerBtn) Dashboard.toggleLoading(headerBtn, false);
    }
  } catch (e) {
    console.error("Resume Error:", e);
    Dashboard.appendLog(`[!] Error: ${e.message}`);
    if (headerBtn) Dashboard.toggleLoading(headerBtn, false);
    Dashboard.isProcessing = false;
  }
}

/**
 * Launch Code-Server IDE
 * @param {Event} event
 */
async function launchCodeIDE(event, targetUrl = null) {
  // 1. Determine Target URL & Mode
  // If we are in MinIO mode, the button might be different?
  // Actually MinIO launch is separate in the modal. 
  // This function is for the main "Code" or "Launch" button on dashboard.

  const type = window.LAB_TYPE || 'essentials';
  const codeBtn = event.target.closest ? event.target.closest('[data-code-url]') : null;
  let url = targetUrl || (codeBtn && codeBtn.dataset.codeUrl) || window.CODE_SERVER_URL;
  let actionName = "Code-Server";
  let ensureAction = "ensure-codeserver";

  // MinIO Handling
  if (type === 'minio') {
    // For MinIO, we probably just want to open the console
    // But we can still "ensure" the container is running if we want.
    // However currently MinIO doesn't have an "idle timeout" feature planned yet.
    // So we just open the URL.
    if (!targetUrl) {
      const labConfig = await LabData.getConfig();
      if (labConfig && labConfig.fields) {
        const consoleField = labConfig.fields.find(f => f.label === 'MinIO Console Endpoint');
        if (consoleField) url = consoleField.value;
      }
    }
    actionName = "MinIO Console";
    ensureAction = null; // No auto-start logic for MinIO yet
  }

  const btn = event.target.closest("button");
  const originalText = btn.innerHTML;
  // True once the wake-up flow streamed worker logs into the panel — the
  // pre-launch "Connecting..." step must then NOT reset the terminal (that
  // would wipe the very log the user was shown during launch).
  let wakeStreamed = false;

  // 3. Auto-Start Logic (Only for Code-Server currently)
  // We move this BEFORE the URL check because we might get the URL from the response.
  // Fast path: ask the backend if code-server is already running. If it is, open the
  // link instantly and skip the (heavier) ensure worker. If not, fall through to the
  // wake-up flow so the user still gets "wait for readiness" feedback.
  if (ensureAction) {
    const formData = new URLSearchParams();
    formData.append("lab", type);
    formData.append("hash", window.SESSION_HASH);

    let alreadyRunning = false;
    try {
      const stResp = await fetch("/api/labs/code_status", {
        method: "POST",
        body: formData
      });
      const stData = await stResp.json();
      if (stData && (stData.running || stData.codeserver_running)) {
        alreadyRunning = true;
        if (stData.url) {
          url = stData.url;
          window.CODE_SERVER_URL = url;
        }
      }
    } catch (e) {
      // Status check failed — treat as not running and fall through to ensure.
      console.error("Code-server status check failed", e);
    }

    if (!alreadyRunning) {
      // Add spinner to button
      btn.classList.add("disabled");
      btn.innerHTML = '<span class="spinner-grow spinner-grow-sm me-2" role="status" aria-hidden="true"></span> Waking up...';
      Dashboard.resetTerminal();
      Dashboard.appendCommand(`labsctl ensure code-server --hash=${window.SESSION_HASH}`);
      Dashboard.appendLog(`[*] Ensuring ${actionName} is running...`);
      wakeStreamed = true;

      // finishReady(ok): ok=true only when a worker success marker was seen.
      // The 45s timeout and every early-out resolve ok=false — the launch is
      // judged by this value plus a final code_status re-check, never assumed.
      let finishReady = null;
      try {
        const readyPromise = new Promise((resolveReady) => {
          const origAppend = Dashboard.appendLog;
          let done = false;
          const finish = (ok) => {
            if (done) return;
            done = true;
            clearTimeout(timer);
            Dashboard.appendLog = origAppend;
            resolveReady(ok);
          };
          finishReady = finish;
          const timer = setTimeout(() => finish(false), 45000);

          Dashboard.appendLog = function (d) {
            origAppend.call(Dashboard, d);
            const msg = (d && d.log) || (d && d.message) || d || "";
            if (msg && /Code-server started successfully|Code-server is already running|Code-server ready/i.test(msg)) {
              finish(true);
            }
          };
        });

        // Ensure we're listening on the live log channel for this lab
        if (window.LogSocket && !window.LogSocket.isConnected) {
          window.LogSocket.connect(`logs.${window.SESSION_HASH}`, (d) => Dashboard.appendLog(d), null, () => Dashboard.gapFillLogs());
        }

        let response = await fetch("/api/labs/ensure_codeserver", {
          method: "POST",
          body: formData
        });

        let data = {};
        try { data = await response.json(); } catch (_) { /* non-JSON error body */ }

        if (!response.ok || data.status === "error") {
          // Queuing failed (lab stopped, deploying, access denied, ...): show
          // the real reason instead of waiting out the 45s timer.
          if (finishReady) finishReady(false);
          Dashboard.appendLog(`[!] ${data.error || `Launch failed (HTTP ${response.status}).`}`);
          btn.classList.remove("disabled");
          btn.innerHTML = originalText;
          return;
        }

        if (data.url) {
          url = data.url; // Use fresh URL from backend if provided
          window.CODE_SERVER_URL = url;
          Dashboard.appendLog(`[*] Backend returned URL: ${url}`);
        }

        // Wait for the worker's success marker (or the 45s safety timeout)
        const gotMarker = await readyPromise;

        if (!gotMarker) {
          // Marker missed or timed out — confirm reality before deciding.
          // (The marker may be absent even on success if the log stream was
          // interrupted; code_status is the ground truth.)
          let confirmed = false;
          try {
            const st2 = await fetch("/api/labs/code_status", { method: "POST", body: formData });
            const st2data = await st2.json();
            if (st2data && (st2data.running || st2data.codeserver_running)) {
              confirmed = true;
              if (st2data.url) {
                url = st2data.url;
                window.CODE_SERVER_URL = url;
              }
              Dashboard.appendLog("[✓] Code-server confirmed running (status re-check).");
            }
          } catch (_) { /* re-check failed → treat as not running */ }

          if (!confirmed) {
            Dashboard.appendLog("[!] Code-server did not start — see the errors above, then try again.");
            btn.classList.remove("disabled");
            btn.innerHTML = originalText;
            return;
          }
        }

      } catch (e) {
        console.error("Auto-start failed", e);
        if (finishReady) finishReady(false);
        Dashboard.appendLog(`[!] Auto-start trigger failed: ${e && e.message ? e.message : e}`);
        btn.classList.remove("disabled");
        btn.innerHTML = originalText;
        return;
      }
    }
  }

  if (!url || url === "") {
    Dashboard.appendLog(`[!] Critical: No URL found for ${actionName}.`);
    alert(`${actionName} URL not found. Please Redeploy your lab.`);
    btn.classList.remove("disabled");
    btn.innerHTML = originalText;
    return;
  }

  // 2. Add spinner to button
  btn.classList.add("disabled");
  btn.innerHTML = '<span class="spinner-grow spinner-grow-sm me-2" role="status" aria-hidden="true"></span> Launching...';

  // Preserve the wake-up log stream (if one ran) — only a direct/fast-path
  // open starts from a clean terminal.
  if (!wakeStreamed) {
    Dashboard.resetTerminal();
  }

  // 3. Show validation logs (Visual feedback)
  Dashboard.appendLog(`[*] Connecting to ${url}...`);
  await new Promise((r) => setTimeout(r, 800));

  // 5. Open window
  const newWin = window.open(url, "_blank");

  if (!newWin || newWin.closed || typeof newWin.closed === "undefined") {
    Dashboard.appendLog("[!] Popup Blocked! User intervention required.");
    alert("Your browser blocked the popup. Please allow popups for this site.");
  } else {
    Dashboard.appendLog(`[✓] ${actionName} Launched.`);
  }

  // Cleanup
  await new Promise((r) => setTimeout(r, 500));
  btn.classList.remove("disabled");
  btn.innerHTML = originalText;

  // Close modal if open
  const modalEl = document.getElementById("vscModal");
  if (modalEl) {
    const modal = coreui.Modal.getInstance(modalEl);
    if (modal) modal.hide();
  }
}

/* ============================================================================
 * DOMAIN SELECTION HELPERS (for Redeploy Modal)
 * ========================================================================== */

// Track dropdown state
let domainDropdownOpen = false;

/**
 * Toggle domain dropdown visibility
 *
 * Focuses the hidden input field when the container is clicked
 */
function focusSearch() {
  document.getElementById("domain_search").focus();
}

/**
 * Shows the dropdown when the input is focused or user starts typing
 */
function showDropdown() {
  const dropdown = document.getElementById("domain_dropdown");
  dropdown.style.display = "block";
  document
    .getElementById("dropdown_arrow")
    .classList.replace("bx-chevron-down", "bx-chevron-up");
}

/**
 * Toggles the dropdown specifically for the arrow click
 *
 * Filter logic: Shows matching domains as you type.
 * If searching, it ensures the list is visible.
 */
function filterDomains() {
  const searchVal = document
    .getElementById("domain_search")
    .value.toLowerCase();
  const dropdown = document.getElementById("domain_dropdown");
  const items = document.querySelectorAll(".domain-item");
  const arrow = document.getElementById("dropdown_arrow");

  if (searchVal.length > 0) {
    dropdown.style.display = "block"; // Show to display results
    arrow.classList.replace("bx-chevron-down", "bx-chevron-up");

    items.forEach((item) => {
      const text = item.innerText.toLowerCase();
      item.style.display = text.includes(searchVal) ? "block" : "none";
    });
  } else {
    // If search is cleared, hide the list unless it was manually expanded
    if (!window.dropdownManuallyExpanded) {
      dropdown.style.display = "none";
      arrow.classList.replace("bx-chevron-up", "bx-chevron-down");
    }
  }
}

/**
 * Dropdown Arrow Toggle Logic
 */
function toggleDomainDropdown(event) {
  if (event) event.stopPropagation();
  const dropdown = document.getElementById("domain_dropdown");
  const arrow = document.getElementById("dropdown_arrow");
  const isHidden = dropdown.style.display === "none" || dropdown.style.display === "";

  if (isHidden) {
    dropdown.style.display = "block";
    arrow.style.transform = "rotate(180deg)";
  } else {
    dropdown.style.display = "none";
    arrow.style.transform = "rotate(0deg)";
  }
}

// Add global state tracker
window.dropdownManuallyExpanded = false;

/**
 * Modified update function to handle placeholder behavior
 */
function updateSelectedDomains() {
  const display = document.getElementById("selected_domains_display");
  const searchInput = document.getElementById("domain_search");
  const checkedBoxes = document.querySelectorAll(".domain-selector:checked");

  display.innerHTML = "";

  if (checkedBoxes.length > 0) {
    searchInput.placeholder = ""; // Hide placeholder if domains are selected
    checkedBoxes.forEach((checkbox) => {
      const chip = document.createElement("span");
      chip.className =
        "border border-secondary border-opacity-25 rounded text-white opacity-75 d-inline-flex align-items-center px-2 py-1";
      chip.style.fontSize = "11px";
      chip.innerHTML = `
                <span>${Dashboard.escapeHtml(checkbox.value)}</span>
                <i class='bx bx-x ms-1 opacity-50 hover-opacity-100 transition-all' style="cursor:pointer; font-size: 14px;" onclick="removeDomainChip('${Dashboard.escapeHtml(checkbox.id)}'); event.stopPropagation();"></i>
            `;
      display.appendChild(chip);
    });
  } else {
    searchInput.placeholder = "Click to select domains...";
  }

  // Update domain availability across all selectors
  updateDomainAvailability();
}

/**
 * Remove a domain chip
 * @param {string} checkboxId - ID of checkbox to uncheck
 */
function removeDomainChip(checkboxId) {
  const checkbox = document.getElementById(checkboxId);
  if (checkbox) {
    checkbox.checked = false;
    updateSelectedDomains();
  }
}

/**
 * Select all domains
 */
function selectAllDomains() {
  const checkboxes = document.querySelectorAll(".domain-selector");
  checkboxes.forEach((cb) => (cb.checked = true));
  updateSelectedDomains();
}

/**
 * SSH Key multi-select — mirrors domain multi-select
 */

/**
 * Filter SSH keys as you type in the search box.
 */
function filterSshKeys() {
  const searchVal = document
    .getElementById("ssh_key_input")
    .value.toLowerCase();
  const dropdown = document.getElementById("ssh_key_dropdown");
  const items = document.querySelectorAll(".ssh-key-item");
  const arrow = document.getElementById("ssh_dropdown_arrow");

  if (searchVal.length > 0) {
    dropdown.style.display = "block"; // Show to display results
    arrow.classList.replace("bx-chevron-down", "bx-chevron-up");

    items.forEach((item) => {
      const text = item.innerText.toLowerCase();
      item.style.display = text.includes(searchVal) ? "block" : "none";
    });
  } else {
    // If search is cleared, hide the list unless it was manually expanded
    if (!window.sshDropdownManuallyExpanded) {
      dropdown.style.display = "none";
      arrow.classList.replace("bx-chevron-up", "bx-chevron-down");
    }
  }
}

/**
 * Toggle the SSH key dropdown specifically for the arrow click.
 */
function toggleSshKeyDropdown(event) {
  if (event) event.stopPropagation();
  const dropdown = document.getElementById("ssh_key_dropdown");
  const arrow = document.getElementById("ssh_dropdown_arrow");
  const isHidden = dropdown.style.display === "none" || dropdown.style.display === "";

  if (isHidden) {
    dropdown.style.display = "block";
    arrow.style.transform = "rotate(180deg)";
  } else {
    dropdown.style.display = "none";
    arrow.style.transform = "rotate(0deg)";
  }
}

/**
 * Global state tracker for SSH key dropdown manual expansion.
 */
window.sshDropdownManuallyExpanded = false;

/**
 * Update SSH key chip display based on checked checkboxes.
 */
function updateSelectedSshKeys() {
  const display = document.getElementById("selected_ssh_keys_display");
  const searchInput = document.getElementById("ssh_key_input");
  const container = document.getElementById("ssh_key_container");
  const checkedBoxes = document.querySelectorAll(".ssh-key-checkbox:checked");
  const hasKeys = document.querySelectorAll(".ssh-key-checkbox").length > 0;

  display.textContent = "";

  if (checkedBoxes.length > 0) {
    searchInput.placeholder = "";
    checkedBoxes.forEach((checkbox) => {
      const chip = document.createElement("span");
      chip.className =
        "border border-secondary border-opacity-25 rounded text-white opacity-75 d-inline-flex align-items-center px-2 py-1";
      chip.style.fontSize = "11px";
      chip.title = checkbox.value;
      const label = document.createElement("span");
      label.textContent = checkbox.value;
      chip.appendChild(label);
      const remove = document.createElement("i");
      remove.className = "bx bx-x ms-1 opacity-50 hover-opacity-100 transition-all";
      remove.style.cssText = "cursor:pointer; font-size: 14px;";
      remove.onclick = (e) => { e.stopPropagation(); removeSshKeyChip(checkbox.id); };
      chip.appendChild(remove);
      display.appendChild(chip);
    });
  } else {
    searchInput.placeholder = hasKeys ? "All enabled keys (default)" : "No SSH keys – add one in Preferences";
  }
}

/**
 * Remove an SSH key chip (uncheck the checkbox).
 * @param {string} checkboxId - ID of checkbox to uncheck
 */
function removeSshKeyChip(checkboxId) {
  const checkbox = document.getElementById(checkboxId);
  if (checkbox) {
    checkbox.checked = false;
    updateSelectedSshKeys();
  }
}

/**
 * Select all SSH keys.
 */
function selectAllSshKeys() {
  const checkboxes = document.querySelectorAll(".ssh-key-checkbox");
  checkboxes.forEach((cb) => { if (!cb.disabled) cb.checked = true; });
  updateSelectedSshKeys();
}

/**
 * Toggle a single SSH key checkbox.
 * @param {string} keyId - The key ID (ObjectId string) to toggle
 */
function toggleSshKey(keyId) {
  const checkbox = document.getElementById("ssh_key_" + keyId);
  if (checkbox && !checkbox.disabled) {
    checkbox.checked = !checkbox.checked;
    updateSelectedSshKeys();
  }
}

/**
 * Initialize SSH key selection from saved value (if any) on modal open.
 * Skips expired/disabled keys (deploy would reject them anyway).
 */
function initSshKeySelection(savedKeyIds) {
  if (!savedKeyIds) return;
  const keyIds = Array.isArray(savedKeyIds) ? savedKeyIds : [savedKeyIds];
  keyIds.forEach((kid) => {
    const checkbox = document.getElementById("ssh_key_" + kid);
    if (checkbox && !checkbox.disabled) checkbox.checked = true;
  });
  updateSelectedSshKeys();
}

/**
 * Toggle domain section visibility based on "Expose to Web" choice
 */
function toggleDomainSection() {
  const exposeToggle = document.getElementById("expose_web_toggle");
  const isExposed = exposeToggle && exposeToggle.value === "true";
  const wrapper = document.getElementById("domain_selection_wrapper");

  if (isExposed) {
    wrapper.style.display = "flex";
    wrapper.classList.replace("animate__fadeOut", "animate__fadeIn");
  } else {
    wrapper.classList.replace("animate__fadeIn", "animate__fadeOut");

    // Delay display:none to allow animation
    setTimeout(() => {
      const exposeToggleEl = document.getElementById("expose_web_toggle");
      if (exposeToggleEl && exposeToggleEl.value === "false") {
        wrapper.style.display = "none";
      }
    }, 500);

    // Clear selections when hiding
    document
      .querySelectorAll(".domain-selector")
      .forEach((cb) => (cb.checked = false));
    updateSelectedDomains();
  }
}

/**
 * Update domain availability across all selectors
 * Ensures a domain can only be used in ONE place at a time
 * Uses database-backed DOMAIN_USAGE_MAP for cross-lab checking
 */
async function updateDomainAvailability() {
  // 1. Use the database-backed usage map (already includes ALL labs)
  const usageMap = await LabData.getDomainUsage();

  // Also check currently selected domains in THIS modal (not yet saved to DB)
  const currentSelections = {};

  const vscSelector = document.getElementById("vsc_domain_selector");
  if (vscSelector && vscSelector.offsetParent !== null) {
    const vscDomain = vscSelector.value;
    if (vscDomain && !vscDomain.includes('.tomweb.shop')) {
      currentSelections[vscDomain] = { usage: 'VS Code Web', lab_type: window.LAB_TYPE };
    }
  }

  const minioConsoleSelector = document.getElementById("minio_console_domain");
  if (minioConsoleSelector && minioConsoleSelector.offsetParent !== null) {
    const consoleDomain = minioConsoleSelector.value;
    if (consoleDomain && !consoleDomain.includes('.tomweb.shop')) {
      currentSelections[consoleDomain] = { usage: 'MinIO Console', lab_type: window.LAB_TYPE };
    }
  }

  const minioApiSelector = document.getElementById("minio_api_domain");
  if (minioApiSelector && minioApiSelector.offsetParent !== null) {
    const apiDomain = minioApiSelector.value;
    if (apiDomain && !apiDomain.includes('.tomweb.shop')) {
      currentSelections[apiDomain] = { usage: 'S3 API', lab_type: window.LAB_TYPE };
    }
  }

  const n8nSelector = document.getElementById("n8n_domain_selector");
  if (n8nSelector && n8nSelector.offsetParent !== null) {
    const n8nDomain = n8nSelector.value;
    if (n8nDomain && !n8nDomain.includes('.tomweb.shop')) {
      currentSelections[n8nDomain] = { usage: 'n8n Interface', lab_type: window.LAB_TYPE };
    }
  }

  const checkedDomains = document.querySelectorAll(".domain-selector:checked");
  checkedDomains.forEach(checkbox => {
    currentSelections[checkbox.value] = { usage: 'Public Exposure', lab_type: window.LAB_TYPE };
  });

  // 2-5. Filter all selectors (reusable function replaces 4 copy-paste blocks)
  function filterSelectorOptions(selector, serviceName, allowedShared) {
    if (!selector) return;
    Array.from(selector.options).forEach(option => {
      const domain = option.value;
      if (domain === selector.value) {
        option.disabled = false;
        option.textContent = domain;
        return;
      }
      const dbUsage = usageMap[domain];
      const currentUsage = currentSelections[domain];
      let usageText = '';
      if (dbUsage && dbUsage.usage !== serviceName && !allowedShared.includes(dbUsage.usage)) {
        usageText = ` (Used: ${dbUsage.usage} in ${dbUsage.lab_type} lab)`;
      } else if (currentUsage && currentUsage.usage !== serviceName && !allowedShared.includes(currentUsage.usage)) {
        usageText = ` (Used: ${currentUsage.usage})`;
      }
      option.disabled = (usageText !== '');
      option.textContent = domain + usageText;
    });
  }

  filterSelectorOptions(vscSelector, 'VS Code Web', []);
  filterSelectorOptions(minioConsoleSelector, 'MinIO Console', ['S3 API']);
  filterSelectorOptions(minioApiSelector, 'S3 API', ['MinIO Console']);
  filterSelectorOptions(n8nSelector, 'n8n Interface', []);

  // 6. Filter public exposure domain checkboxes
  const allDomainItems = document.querySelectorAll(".domain-item");
  allDomainItems.forEach(item => {
    const checkbox = item.querySelector(".domain-selector");
    if (!checkbox) return;

    const domain = checkbox.value;
    const isCurrentlyChecked = checkbox.checked;
    const label = item.querySelector(".form-check-label");

    // Determine where the domain is used (check DB first, then current modal)
    const dbUsage = usageMap[domain];
    const currentUsage = currentSelections[domain];

    let usageLabel = '';
    let labInfo = '';
    let isUsedInSelector = false;

    if (dbUsage) {
      usageLabel = `Used: ${dbUsage.usage}`;
      labInfo = dbUsage.lab_type ? ` (${dbUsage.lab_type} lab)` : '';
      isUsedInSelector = true;
    } else if (currentUsage) {
      usageLabel = `Used: ${currentUsage.usage}`;
      isUsedInSelector = true;
    }

    if (isUsedInSelector && !isCurrentlyChecked) {
      // Domain is used elsewhere - show it but disabled with usage label
      item.style.display = '';
      item.style.opacity = '0.5';
      checkbox.disabled = true;

      // Add or update usage badge
      let usageBadge = label.querySelector('.usage-badge');
      if (!usageBadge) {
        usageBadge = document.createElement('span');
        usageBadge.className = 'usage-badge badge bg-info bg-opacity-25 text-info ms-2';
        usageBadge.style.fontSize = '9px';
        usageBadge.style.fontWeight = 'normal';
        label.appendChild(usageBadge);
      }
      usageBadge.textContent = usageLabel + labInfo;
    } else {
      // Domain is available - remove opacity and enable
      item.style.display = '';
      item.style.opacity = '1';
      checkbox.disabled = false;

      // Remove usage badge if it exists
      const existingBadge = label.querySelector('.usage-badge');
      if (existingBadge) {
        existingBadge.remove();
      }
    }
  });
}
/**
 * Professional Launcher
 * Config-driven: add new lab types in LAB_ACTION_CONFIG above
 */
function launchService(btn, type) {
  Dashboard.toggleLoading(btn, true);

  setTimeout(async () => {
    const action = LAB_ACTION_CONFIG[type] || LAB_ACTION_CONFIG.default;

    if (action.launch === 'n8n_url') {
      let url = "";
      const labConfig = await LabData.getConfig();
      if (labConfig && labConfig.fields) {
        const urlField = labConfig.fields.find(f => f.label === 'Public URL');
        if (urlField) url = urlField.value;
      }
      if (url) {
        window.open(url, '_blank');
      } else {
        alert("n8n URL not found. Please redeploy.");
      }
    } else if (action.launch === 'codeInfoModal') {
      openCodeModal(window.SESSION_HASH, window.LAB_TYPE, 'running');
    } else {
      const modalEl = document.getElementById(action.launch);
      if (!modalEl) return;
      const modal = new coreui.Modal(modalEl);
      modal.show();
    }

    Dashboard.toggleLoading(btn, false);
  }, 100);
}
/* ============================================================================
 * GUI LAUNCH: Opens the noVNC GUI desktop in a new tab
 * ============================================================================
 */
function launchGui(btn) {
  Dashboard.toggleLoading(btn, true);
  setTimeout(async () => {
    let guiUrl = "";
    const labConfig = await LabData.getConfig();
    if (labConfig && labConfig.fields) {
      const urlField = labConfig.fields.find(f => f.label === 'GUI URL');
      if (urlField) guiUrl = urlField.value;
    }
    if (guiUrl) {
      window.open(guiUrl, '_blank');
    } else {
      alert("GUI URL not found. Please redeploy.");
    }
    Dashboard.toggleLoading(btn, false);
  }, 100);
}

/* ============================================================================
 * UTILITIES: Clipboard Handling
 * ============================================================================
 * All clipboard logic is now in /js/clipboard.js (loaded separately in _master.php).
 * The delegated handler in clipboard.js handles .clipboard[data-clipboard-text] clicks.
 * ============================================================================ */

//  * EVENT LISTENERS
//  * ========================================================================== */

/**
 * Initialize dashboard when DOM is ready
 */
window.onPageLoad( () => {
  Dashboard.init();

  // Close dropdown when clicking outside
  document.addEventListener("click", function (event) {
    const dropdown = document.getElementById("domain_dropdown");
    const display = document.getElementById("selected_domains_display");

    if (dropdown && display && domainDropdownOpen) {
      if (!dropdown.contains(event.target) && !display.contains(event.target)) {
        domainDropdownOpen = false;
        dropdown.style.display = "none";
      }
    }
  });
});

// --- Challenge Labs Search & Filter Logic ---
function initChallengeSearch() {
    const searchContainer = document.getElementById('expandableSearchContainer');
    const searchInput = document.getElementById('challengeSearchInput');
    
    // Only execute on pages that have the challenge search UI
    if (!searchContainer || !searchInput) return;

    const searchBarUI = document.getElementById('searchBarUI');
    const searchLabel = document.getElementById('searchLabel');
    const filterBtn = document.getElementById('filterToggleBtn');
    const closeBtn = document.getElementById('searchCloseBtn');
    const gridContainer = document.getElementById('challengesGrid');
    
    // Parse saved filters from PHP session object on load
    const savedFilters = window.savedChallengeFilters || {};
    if(savedFilters['q']) {
        searchInput.value = savedFilters['q'];
    }
    const setChecks = (paramName, ids) => {
        if(savedFilters[paramName]) {
            const valStr = String(savedFilters[paramName]);
            const vals = valStr.split(',');
            vals.forEach(val => {
                const map = ids[val];
                if(map && document.getElementById(map)) document.getElementById(map).checked = true;
            });
        }
    };
    setChecks('plan', { 'premium': 'filterPremium', 'free': 'filterFree' });
    setChecks('filter', { 'team': 'filterTeam', 'event': 'filterEvent', 'solo': 'filterSolo', 'retired': 'filterRetired' });
    setChecks('sort', { 'new': 'sortNew', 'partial': 'sortPartial', 'completed': 'sortCompleted' });
    setChecks('level', { 'easy': 'levelEasy', 'medium': 'levelMedium', 'hard': 'levelHard' });

    // Check if there's any active filter or search text
    const hasSearchQuery = savedFilters['q'] && savedFilters['q'].trim() !== '';
    const hasAnyFilter = Object.keys(savedFilters).some(k => ['q','plan','filter','sort','level'].includes(k));
    
    // Always show floating close button if any filter/search is active
    if (hasAnyFilter && closeBtn) {
        closeBtn.classList.remove('d-none');
        closeBtn.classList.add('d-flex');
    }

    // Expand search if there's a text query
    if (hasSearchQuery && searchContainer) {
        searchContainer.classList.add('expanded');
        searchLabel.style.display = 'none';
        searchInput.style.display = 'block';
        filterBtn.classList.remove('d-none');
        filterBtn.classList.add('d-flex');
        searchBarUI.style.cursor = 'text';
    }

    if(searchBarUI) {
        searchBarUI.addEventListener('click', function(e) {
            if (e.target.closest('#filterToggleBtn') || e.target.closest('#searchCloseBtn') || e.target.closest('.dropdown-menu')) {
                return;
            }
            if (!searchContainer.classList.contains('expanded')) {
                searchContainer.classList.add('expanded');
                searchLabel.style.display = 'none';
                searchInput.style.display = 'block';
                filterBtn.classList.remove('d-none');
                filterBtn.classList.add('d-flex');
                searchBarUI.style.cursor = 'text';
                searchInput.focus();
            } else {
                // If it is already expanded, clicking anywhere on the bar should focus the input
                searchInput.focus();
            }
        });
    }

    // Collapse ONLY if input is empty. Close badge stays if filters are active.
    document.addEventListener('click', function(e) {
        if (!searchContainer) return;
        if (!searchContainer.contains(e.target) && searchInput.value.trim() === '') {
            searchContainer.classList.remove('expanded');
            searchLabel.style.display = 'block';
            searchInput.style.display = 'none';
            filterBtn.classList.add('d-none');
            filterBtn.classList.remove('d-flex');
            searchBarUI.style.cursor = 'pointer';
        }
    });

    // Close Button logic: clears everything
    if(closeBtn) {
        closeBtn.addEventListener('click', function(e) {
            e.stopPropagation();
            searchInput.value = '';
            document.querySelectorAll('.custom-search-dropdown .form-check-input').forEach(cb => cb.checked = false);
            
            searchContainer.classList.remove('expanded');
            searchLabel.style.display = 'block';
            searchInput.style.display = 'none';
            filterBtn.classList.add('d-none');
            filterBtn.classList.remove('d-flex');
            closeBtn.classList.add('d-none');
            closeBtn.classList.remove('d-flex');
            searchBarUI.style.cursor = 'pointer';
            
            triggerAjaxFetch();
        });
    }

    // Fetch update logic
    let debounceTimer;
    const triggerAjaxFetch = () => {
        clearTimeout(debounceTimer);
        debounceTimer = setTimeout(() => {
            const currentParams = new URLSearchParams(window.location.search);
            
            // Collect new params
            const q = searchInput.value.trim();
            const getChecked = (ids) => Object.entries(ids).filter(([val, id]) => document.getElementById(id).checked).map(([val, id]) => val);
            
            const plans = getChecked({'premium': 'filterPremium', 'free': 'filterFree'});
            const filters = getChecked({'team': 'filterTeam', 'event': 'filterEvent', 'solo': 'filterSolo', 'retired': 'filterRetired'});
            const sorts = getChecked({'new': 'sortNew', 'partial': 'sortPartial', 'completed': 'sortCompleted'});
            const levels = getChecked({'easy': 'levelEasy', 'medium': 'levelMedium', 'hard': 'levelHard'});
            
            if(q) currentParams.set('q', q); else currentParams.delete('q');
            if(plans.length) currentParams.set('plan', plans.join(',')); else currentParams.delete('plan');
            if(filters.length) currentParams.set('filter', filters.join(',')); else currentParams.delete('filter');
            if(sorts.length) currentParams.set('sort', sorts.join(',')); else currentParams.delete('sort');
            if(levels.length) currentParams.set('level', levels.join(',')); else currentParams.delete('level');
            
            const newUrl = window.location.pathname + '?';
            // URL history.pushState is deliberately omitted so the URL in the address bar never changes.

            // Dynamically show/hide close button based on new params
            if (currentParams.toString() !== '' && closeBtn) {
                closeBtn.classList.remove('d-none');
                closeBtn.classList.add('d-flex');
            } else if (closeBtn) {
                closeBtn.classList.add('d-none');
                closeBtn.classList.remove('d-flex');
            }

            // Fetch URL with ajax flag to get only partial HTML
            const fetchUrl = newUrl + (currentParams.toString() ? currentParams.toString() + '&ajax=1' : 'ajax=1');

            // Show loader
            if(gridContainer) {
                gridContainer.style.opacity = '0.4';
                gridContainer.style.pointerEvents = 'none';
            }

            fetch(fetchUrl)
                .then(res => res.text())
                .then(html => {
                    const doc = new DOMParser().parseFromString(html, 'text/html');
                    const newGrid = doc.getElementById('challengesGrid');
                    if(gridContainer && newGrid) {
                        gridContainer.innerHTML = newGrid.innerHTML;
                        gridContainer.style.opacity = '1';
                        gridContainer.style.pointerEvents = 'auto';
                    }
                })
                .catch(err => {
                    console.error('Fetch error:', err);
                    if(gridContainer) {
                        gridContainer.style.opacity = '1';
                        gridContainer.style.pointerEvents = 'auto';
                    }
                });
        }, 400); // 400ms debounce
    };

    // Attach listeners
    if (searchInput) {
        searchInput.addEventListener('input', triggerAjaxFetch);
    }
    const checkboxes = document.querySelectorAll('.custom-search-dropdown .form-check-input');
    checkboxes.forEach(cb => {
        cb.addEventListener('change', triggerAjaxFetch);
    });
}

if (document.readyState === 'loading') {
    window.onPageLoad( initChallengeSearch);
} else {
    initChallengeSearch();
}

function addDeployProxyRow() {
    const list = document.getElementById('deploy-proxy-container');
    if (!list) return;
    const existingRows = list.querySelectorAll('.proxy-row');
    const idx = existingRows.length;
    
    let optionsHtml = '<option value="">Select Domain...</option>';
    if (window.USER_DOMAINS) {
        window.USER_DOMAINS.forEach(d => {
            optionsHtml += `<option value="${Dashboard.escapeHtml(d)}">${Dashboard.escapeHtml(d)}</option>`;
        });
    } else {
        const firstSelect = list.querySelector('.proxy-domain-select');
        if (firstSelect) {
            optionsHtml = firstSelect.innerHTML;
        }
    }
    
    const row = document.createElement('div');
    row.className = 'row align-items-center mb-3 proxy-row';
    row.setAttribute('data-index', idx);
    row.innerHTML = `
        <label class="col-sm-4 small fw-bold text-secondary">Port & Domains</label>
        <div class="col-sm-8">
            <div class="row g-2">
                <div class="col-md-4 col-12 mb-2 mb-md-0">
                    <input type="number" name="deploy_proxy_port[]" class="form-control bg-transparent rounded-pill border-secondary border-opacity-25 shadow-none px-3 proxy-port text-white" placeholder="Port" min="1" max="65535">
                </div>
                <div class="col-md-6 col-10">
                    <select name="deploy_proxy_domain[]" class="form-select bg-transparent rounded-pill border-secondary border-opacity-25 shadow-none px-3 proxy-domain-select text-white">
                        ${optionsHtml}
                    </select>
                </div>
                <div class="col-md-2 col-2 d-flex justify-content-end">
                    <button type="button" class="btn rounded-circle d-flex align-items-center justify-content-center p-0 btn-remove-proxy border-secondary border-opacity-25 bg-body-tertiary" style="width: 36px; height: 36px; color: #be185d;" onclick="removeProxyRow(this)">
                        <i class='bx bx-trash'></i>
                    </button>
                </div>
            </div>
        </div>
    `;
    list.appendChild(row);
}

// Server Logs Toggle
window.onPageLoad( function() {
    console.log('[DEBUG] Server Logs Toggle: onPageLoad fired');
    const logsBody = document.getElementById('terminal-viewport');
    const toggleBtn = document.getElementById('serverLogsToggleBtn');
    const chevrons = document.querySelectorAll('.server-logs-chevron');
    console.log('[DEBUG] logsBody:', logsBody, 'toggleBtn:', toggleBtn);

    function setMinimizedState(isMinimized) {
        console.log('[DEBUG] setMinimizedState called with:', isMinimized);
        if (isMinimized) {
            logsBody.classList.add('logs-minimized');
            console.log('[DEBUG] Added logs-minimized, height:', getComputedStyle(logsBody).height);
            chevrons.forEach(chevron => {
                chevron.classList.remove('bx-chevron-down');
                chevron.classList.add('bx-chevron-up');
            });
        } else {
            logsBody.classList.remove('logs-minimized');
            console.log('[DEBUG] Removed logs-minimized, height:', getComputedStyle(logsBody).height);
            chevrons.forEach(chevron => {
                chevron.classList.remove('bx-chevron-up');
                chevron.classList.add('bx-chevron-down');
            });
        }
    }

    if (toggleBtn && logsBody) {
        // Retrieve state directly from the HTML injected by PHP
        const isMinimized = toggleBtn.getAttribute('data-minimized') === 'true';
        console.log('[DEBUG] Server Logs: initial isMinimized =', isMinimized);
        
        // Ensure scroll to bottom happens when new logs arrive if minimized
        const observer = new MutationObserver(() => {
            if (toggleBtn.getAttribute('data-minimized') === 'true') {
                logsBody.scrollTop = logsBody.scrollHeight;
            }
        });
        observer.observe(document.getElementById('live-logs-container'), { childList: true, subtree: true });
        
        if (isMinimized) {
            // Already set by PHP classes, just ensure scroll is at bottom initially
            setTimeout(() => { logsBody.scrollTop = logsBody.scrollHeight; }, 100);
        }

        toggleBtn.addEventListener('click', async function(e) {
            // Prevent toggling if clicked on tooltip icon
            if(e.target.closest('.terminal-info-wrapper')) return;

            const willMinimize = !logsBody.classList.contains('logs-minimized');
            console.log('[DEBUG] Server Logs clicked: willMinimize =', willMinimize, 'classList before:', logsBody.className);
            setMinimizedState(willMinimize);
            console.log('[DEBUG] Server Logs clicked: classList after:', logsBody.className);
            toggleBtn.setAttribute('data-minimized', willMinimize ? 'true' : 'false');
            
            // Save state in the database via the API
            const formData = new FormData();
            formData.append('preference_id', 'labs_serverlogs_min');
            formData.append('value', willMinimize ? '1' : '0');
            
            try {
                await fetch('/api/user/preference_save', {
                    method: 'POST',
                    body: formData
                });
            } catch (error) {
                console.error("Failed to save UI preference:", error);
            }
        });
    }
});


    

    // --- Explicit Window Exports for Inline HTML ---
    window.focusSearch = focusSearch;
    window.Dashboard = Dashboard;
    window.showDropdown = showDropdown;
    window.filterDomains = filterDomains;
    window.toggleDomainSection = toggleDomainSection;
    window.executeStop = executeStop;
    window.domainDropdownOpen = domainDropdownOpen;
    window.executeRedeploy = executeRedeploy;
    window.toggleDomainDropdown = toggleDomainDropdown;
    window.launchCodeIDE = launchCodeIDE;
    window.selectAllDomains = selectAllDomains;
    window.launchService = launchService;
    window.launchGui = launchGui;
    window.initChallengeSearch = initChallengeSearch;
    window.updateDomainAvailability = updateDomainAvailability;
    window.addDeployProxyRow = addDeployProxyRow;
    window.updateSelectedDomains = updateSelectedDomains;
    window.filterSshKeys = filterSshKeys;
    window.toggleSshKeyDropdown = toggleSshKeyDropdown;
    window.selectAllSshKeys = selectAllSshKeys;
    window.toggleSshKey = toggleSshKey;
    window.handleStop = handleStop;
    window.handlePause = handlePause;
    window.handleResume = handleResume;
    window.executePause = executePause;
    window.executeResume = executeResume;
    window.removeDomainChip = removeDomainChip;
    window.handleDeploy = handleDeploy;

  })();
} catch (e) {
  console.error("[Fatal Error in lab.js]", e);
}
