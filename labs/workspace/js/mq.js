/**
 * Wrapped with IIFE Error Boundary
 */
try {
  (function() {
    "use strict";


/**
 * ============================================================================
 * TOM LABS - MESSAGE QUEUE CLIENT (MQ)
 * ============================================================================
 * Handles all WebSocket connections, STOMP messaging, and real-time updates
 *
 * Dependencies: stomp.js
 * Used by: lab-dashboard.js
 *
 * @version 1.0.5
 * @author Sathish46 - Tom Labs
 * ============================================================================
 */

/**
 * Hardened Socket Factory with Subscription Tracking and Delayed Binding
 */
const TomSocketClient = function () {
  this.client = null;
  this.ws = null;
  this.isConnected = false;
  this.isConnecting = false;
  this.isSubscribed = false;
  this.isSubscribing = false;
  this.subRetryCount = 0;
  this._manualClosed = false;
  this._reconnectTimer = null;
  this._gen = 0;

  /**
   * Establish WebSocket connection to RabbitMQ
   * @param {string} exchange - RabbitMQ exchange name
   * @param {function} callback - Message handler function
   * @param {object} ui - UI elements (optional, e.g., status dot)
   */
  this.connect = function (exchange, callback, ui = null, onSubscribed = null) {
    if (this.isConnected && this.isSubscribed) {
      if (typeof onSubscribed === 'function') onSubscribed();
      return;
    }
    if (this.isConnected && this.isSubscribing) return;
    if (this.isConnecting) {
      // If already connecting, poll briefly for subscription readiness
      if (typeof onSubscribed === 'function') {
        const checkReady = setInterval(() => {
          if (this.isSubscribed) {
            clearInterval(checkReady);
            onSubscribed();
          } else if (!this.isConnecting && !this.isConnected) {
            clearInterval(checkReady);
          }
        }, 100);
      }
      return;
    }
    this.isConnecting = true;
      try {
        // Same-origin WebSocket: Apache reverse-proxies /ws → RabbitMQ web_stomp
        // (127.0.0.1:15674 inside Dev_lab). Reusing location.host keeps
        // http→ws / https→wss in sync and avoids cross-origin TLS/cert failures.
        const wsProtocol = window.location.protocol === "https:" ? "wss" : "ws";
        const wsUrl = `${wsProtocol}://${location.host}/ws`;
      
      console.log(`[MQ] Connecting to WebSocket: ${wsUrl}`);
      const ws = new WebSocket(wsUrl);
      this.ws = ws;
      this._manualClosed = false;
      const gen = (this._gen = this._gen + 1);
      // Detect mid-session drops (stomp.js only reliably reports connect
      // failures): on unexpected close, auto-reconnect so onSubscribed fires
      // again and the log gap-fill can recover missed lines.
      ws.addEventListener("close", () => {
        if (this._manualClosed || gen !== this._gen) return;
        this.isConnected = false;
        this.isSubscribed = false;
        this.isSubscribing = false;
        if (ui && ui.dot) ui.dot.style.color = "#f38ba8";
        console.warn("[MQ] WebSocket closed. Reconnecting in 2s...");
        clearTimeout(this._reconnectTimer);
        this._reconnectTimer = setTimeout(
          () => this.connect(exchange, callback, ui, onSubscribed),
          2000,
        );
      });
      this.client = Stomp.over(ws);
      this.client.debug = null; // Set to console.log for debugging

      this.client.connect(
        (window.MQ_CREDENTIALS && window.MQ_CREDENTIALS.user) || "guest",
        (window.MQ_CREDENTIALS && window.MQ_CREDENTIALS.pass) || "",
        () => {
          this.isConnecting = false;
          this.isConnected = true;
          if (ui && ui.dot) ui.dot.style.color = "#a6e3a1"; // Green

          console.log(`[✓] Socket connected to exchange: ${exchange}`);

          // Start the subscription attempt
          this.safeSubscribe(exchange, callback, ui, onSubscribed);
        },
        (err) => {
          this.isConnecting = false;
          this.isConnected = false;
          this.isSubscribed = false;
          this.isSubscribing = false;
          if (ui && ui.dot) ui.dot.style.color = "#f38ba8"; // Red

          console.warn("[MQ] STOMP connection/subscription failed; retrying in 2s...", err);
          clearTimeout(this._reconnectTimer);
          this._reconnectTimer = setTimeout(
            () => this.connect(exchange, callback, ui, onSubscribed),
            2000,
          );
        },
        "/",
      );
    } catch (e) {
      this.isConnecting = false;
      console.error("Socket Error:", e);
    }
  };

  /**
   * Gracefully disconnect the WebSocket
   */
  this.disconnect = function () {
    this._manualClosed = true;
    clearTimeout(this._reconnectTimer);
    if (this.client && this.isConnected) {
      this.client.disconnect(() => {
        console.log("Socket gracefully disconnected to save resources.");
      });
      this.isConnected = false;
      this.isSubscribed = false;
      this.isConnecting = false;
      this.isSubscribing = false;
    }
  };

  /**
   * Attempts to subscribe to an exchange, with retries if the exchange isn't ready
   * @param {string} exchange - Exchange name
   * @param {function} callback - Message handler
   * @param {object} ui - UI elements
   * @param {function} onSubscribed - Optional callback once subscribed
   */
  this.safeSubscribe = function (exchange, callback, ui, onSubscribed = null) {
    const isTopic = exchange.startsWith('/') || exchange.startsWith('logs.') || exchange.includes('_stream.');
    const delayMs = isTopic ? 10 : 1000;
    this.isSubscribing = true;

    setTimeout(() => {
      if (!this.isConnected) {
        this.isSubscribing = false;
        return;
      }

      try {
        let destination;
        if (exchange.startsWith('/')) {
          destination = exchange;
        } else if (exchange.includes('_stream.') || exchange.startsWith('logs.')) {
          destination = `/topic/${exchange}`;
        } else {
          destination = `/exchange/${exchange}/#`;
        }

        const generation = this._gen;
        const receiptId = `mq-sub-${generation}-${Date.now()}`;
        this.client.onreceipt = (frame) => {
          if (frame.headers['receipt-id'] !== receiptId) return;
          if (generation !== this._gen || !this.isConnected) return;
          this.isSubscribing = false;
          this.isSubscribed = true;
          this.subRetryCount = 0;
          console.log(`[✓] Subscription confirmed to ${destination}`);
          if (typeof onSubscribed === 'function') {
            onSubscribed();
          }
        };

        this.client.subscribe(destination, (m) => {
          if (m && m.body) {
            let parsed = m.body;
            try {
              // Bare content_stream deltas are json-encoded strings starting
              // with '"' — parse them too so the callback gets clean text.
              if (
                typeof m.body === 'string' &&
                (m.body.startsWith('{') || m.body.startsWith('[') || m.body.startsWith('"'))
              ) {
                parsed = JSON.parse(m.body);
              }
            } catch (e) {}
            callback(parsed, m.headers);
          }
        }, { receipt: receiptId });
        console.log(`[MQ] Subscription requested for ${destination}`);
      } catch (e) {
        this.isSubscribing = false;
        console.warn(`[!] Subscription request failed for ${exchange}:`, e);
        if (this.subRetryCount < 10) {
          this.subRetryCount++;
          this.safeSubscribe(exchange, callback, ui, onSubscribed);
        }
      }
    }, delayMs);
  };

  /**
   * Check if socket is currently connected
   * @returns {boolean}
   */
  this.isActive = function () {
    return this.isConnected && this.isSubscribed;
  };

  /**
   * Reconnect to the exchange
   * @param {string} exchange
   * @param {function} callback
   * @param {object} ui
   */
  this.reconnect = function (exchange, callback, ui = null) {
    if (this.isConnected) {
      console.log("Socket already connected. Skipping reconnection.");
      return;
    }
    this.connect(exchange, callback, ui);
  };
};

/**
 * Lightweight Native WebSocket Client for Overview Stats
 */
const NativeSocketClient = function () {
  this.ws = null;
  this.isConnected = false;
  this.reconnectTimer = null;

  this.connect = function (path, callback, ui = null) {
    try {
      // Same-origin WebSocket: Apache proxies the path (e.g. /stats-ws) to the
      // stats-daemon (127.0.0.1:8085) on this host. location.host includes
      // the port when the page is not on a default scheme port.
      const wsProtocol = window.location.protocol === "https:" ? "wss" : "ws";
      const wsUrl = `${wsProtocol}://${location.host}${path}`;

      console.log(`[MQ Native] Connecting to WebSocket: ${wsUrl}`);
      this.ws = new WebSocket(wsUrl);

      this.ws.onopen = () => {
        this.isConnected = true;
        if (ui && ui.dot) ui.dot.style.color = "#a6e3a1"; // Green
        console.log(`[✓] Native Socket connected to ${path}`);
      };

      this.ws.onmessage = (event) => {
        try {
          const data = JSON.parse(event.data);
          callback(data);
        } catch (e) {
          console.error("Native Socket JSON parse error:", e);
        }
      };

      this.ws.onclose = () => {
        this.isConnected = false;
        if (ui && ui.dot) ui.dot.style.color = "#f38ba8"; // Red
        console.warn(`[!] Native Socket closed. Reconnecting in 2s...`);
        clearTimeout(this.reconnectTimer);
        this.reconnectTimer = setTimeout(() => this.connect(path, callback, ui), 2000);
      };

      this.ws.onerror = (err) => {
        console.error("Native Socket Error:", err);
      };

    } catch (e) {
      console.error("Native Socket Error:", e);
    }
  };

  this.disconnect = function () {
    if (this.ws && this.isConnected) {
      clearTimeout(this.reconnectTimer);
      // Remove onclose handler so it doesn't auto-reconnect when manually disconnected
      this.ws.onclose = null;
      this.ws.close();
      this.isConnected = false;
      console.log("Native Socket gracefully disconnected to save resources.");
    }
  };
};

/**
 * Global Socket Instances
 * - OverviewSocket: System-wide stats (Native WebSocket to stats-daemon)
 * - LogSocket: Instance-specific deployment logs (STOMP via RabbitMQ)
 */
const OverviewSocket = new NativeSocketClient();
const LogSocket = new TomSocketClient();

/**
 * ============================================================================
 * ACTIVITY TRACKER - Resource Optimization
 * ============================================================================
 * Disconnects sockets when user is idle or tab is hidden
 */
const ActivityTracker = {
  idleTimer: null,
  idleTimeout: 300000, // 5 Minutes (in milliseconds)
  isProcessing: false, // Flag to prevent disconnection during critical operations

  /**
   * Initialize activity tracking
   */
  init: function () {
    // 1. Listen for Tab Switching
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) {
        console.log("Tab hidden: Optimization active.");
        this.stopAllSockets();
      } else {
        console.log("Tab focused: Reconnecting...");
        this.reconnectSockets();
      }
    });

    // Flag to track if we disconnected due to being idle
    this.isIdleDisconnected = false;

    // 2. Listen for Mouse/Keyboard Activity
    const resetTimer = () => {
      clearTimeout(this.idleTimer);
      
      // Wake up if we were previously idle
      if (this.isIdleDisconnected) {
        console.log("Activity detected: Reconnecting sockets...");
        this.reconnectSockets();
        this.isIdleDisconnected = false;
      }

      this.idleTimer = setTimeout(() => {
        console.warn("User idle: Disconnecting sockets.");
        this.stopAllSockets();
        this.isIdleDisconnected = true;
      }, this.idleTimeout);
    };

    window.onload = resetTimer;
    document.onmousemove = resetTimer;
    document.onkeypress = resetTimer;
    document.onscroll = resetTimer;
    document.onclick = resetTimer;
  },

  /**
   * Stop all socket connections (called when idle or tab hidden)
   */
  stopAllSockets: function () {
    // PREVENT: If we are deploying or stopping, DO NOT close the socket
    if (this.isProcessing) {
      console.log(
        "[Optimization Bypass] System is busy with logs. Keeping socket alive.",
      );
      return;
    }

    OverviewSocket.disconnect();
    LogSocket.disconnect();

    console.log("[Optimization] All sockets disconnected to save resources.");
  },

  /**
   * Reconnect sockets when user returns
   */
  reconnectSockets: function () {
    // This will be called by the Dashboard to re-init sockets
    if (
      typeof Dashboard !== "undefined" &&
      typeof Dashboard.initSockets === "function"
    ) {
      Dashboard.initSockets();
    }
  },

  /**
   * Set processing flag to prevent socket closure during critical operations
   * @param {boolean} processing
   */
  setProcessing: function (processing) {
    this.isProcessing = processing;
    console.log(
      `[ActivityTracker] Processing mode: ${processing ? "ON" : "OFF"}`,
    );
  },
};

/**
 * ============================================================================
 * MQ UTILITIES - Helper Functions
 * ============================================================================
 */
const MQUtils = {
  /**
   * Update MQ status indicator in UI
   * @param {string} status - 'connected', 'disconnected', 'connecting'
   */
  updateStatusIndicator: function (status) {
    const dot = document.getElementById("mq-status-dot");
    if (!dot) return;

    const colors = {
      connected: "#a6e3a1", // Green
      disconnected: "#f38ba8", // Red
      connecting: "#f9e2af", // Yellow
    };

    dot.style.color = colors[status] || colors.disconnected;
  },

  /**
   * Log MQ events to console (debug mode)
   * @param {string} message
   * @param {string} type - 'info', 'warn', 'error'
   */
  log: function (message, type = "info") {
    const prefix = "[MQ]";
    switch (type) {
      case "warn":
        console.warn(prefix, message);
        break;
      case "error":
        console.error(prefix, message);
        break;
      default:
        console.log(prefix, message);
    }
  },

  /**
   * Parse incoming message (handle both JSON and plain text)
   * @param {*} data
   * @returns {object|string}
   */
  parseMessage: function (data) {
    if (typeof data === "string") {
      try {
        return JSON.parse(data);
      } catch (e) {
        return data;
      }
    }
    return data;
  },
};

/**
 * Export for use in other modules (if using ES6 modules)
 * For legacy script tags, these are already global
 */
if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    TomSocketClient,
    OverviewSocket,
    LogSocket,
    ActivityTracker,
    MQUtils,
  };
}


    

    // --- Explicit Window Exports for Inline HTML ---
    window.ActivityTracker = ActivityTracker;
    window.LogSocket = LogSocket;
    window.MQUtils = MQUtils;
    window.NativeSocketClient = NativeSocketClient;
    window.TomSocketClient = TomSocketClient;
    window.OverviewSocket = OverviewSocket;

  })();
} catch (e) {
  console.error("[Fatal Error in mq.js]", e);
}
