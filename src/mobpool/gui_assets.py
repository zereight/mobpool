"""Self-contained HTML, CSS, and JS assets for the mobpool local web GUI."""

from __future__ import annotations

import html


def render_index_html(csrf_token: str, default_owner: str) -> str:
    escaped_token = html.escape(csrf_token, quote=True)
    escaped_owner = html.escape(default_owner, quote=True)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="mobpool-token" content="{escaped_token}">
  <meta name="mobpool-default-owner" content="{escaped_owner}">
  <title>mobpool — Virtual Devices</title>
  <link rel="stylesheet" href="/styles.css">
</head>
<body>
  <div class="app">
    <header class="topbar">
      <div class="brand">
        <h1>mobpool</h1>
        <span id="status-pill" class="status-pill">Loading...</span>
      </div>
      <div class="topbar-actions">
        <span id="refresh-time" class="refresh-time" aria-live="polite"></span>
        <button id="btn-refresh" class="btn btn-quiet" type="button" title="Refresh device list">Refresh</button>
      </div>
    </header>

    <section class="hero" aria-label="Quick start">
      <button id="btn-acquire-ios" class="start-card" type="button">
        <span class="start-card-main">
          <span class="start-card-title">Start iOS</span>
          <span id="sub-acquire-ios" class="start-card-sub">Checking simulators...</span>
        </span>
        <span class="start-card-arrow" aria-hidden="true">+</span>
      </button>
      <button id="btn-acquire-android" class="start-card" type="button">
        <span class="start-card-main">
          <span class="start-card-title">Start Android</span>
          <span id="sub-acquire-android" class="start-card-sub">Checking emulators...</span>
        </span>
        <span class="start-card-arrow" aria-hidden="true">+</span>
      </button>
    </section>

    <section id="guard-banner" class="notice notice-warn hidden" aria-live="polite"></section>
    <section id="inflight-banner" class="notice notice-info hidden" aria-live="polite"></section>
    <section id="error-banner" class="notice notice-error hidden" role="alert"></section>

    <main class="sections">
      <section class="panel" aria-labelledby="heading-running">
        <div class="panel-head">
          <div class="panel-title-wrap">
            <h2 id="heading-running">Running</h2>
            <span id="running-count" class="count-pill">0</span>
          </div>
          <span id="running-ram" class="panel-hint"></span>
        </div>
        <div id="running-list" class="device-list"></div>
      </section>

      <section class="panel" aria-labelledby="heading-quickstart">
        <div class="panel-head panel-head-wrap">
          <div class="panel-title-block">
            <div class="panel-title-wrap">
              <h2 id="heading-quickstart">Quick-start</h2>
              <span id="quickstart-count" class="count-pill">0</span>
            </div>
            <p class="panel-sub">Devices picked by Start iOS and Start Android</p>
          </div>
          <div id="platform-tabs" class="segmented" role="tablist" aria-label="Platform filter"></div>
        </div>
        <div id="quickstart-list" class="device-list"></div>
      </section>

      <section class="panel" aria-labelledby="heading-other">
        <div class="other-bar">
          <button id="btn-toggle-other" class="collapse-toggle" type="button" aria-expanded="false" aria-controls="other-body">
            <span id="other-chevron" class="chevron" aria-hidden="true">&#9656;</span>
            <span id="heading-other" class="collapse-title">Other installed devices</span>
            <span id="other-count" class="count-pill">0</span>
          </button>
          <input id="search-input" class="search-input" type="search" placeholder="Search devices...">
        </div>
        <div id="other-body" class="other-body hidden">
          <div id="other-list" class="device-list"></div>
        </div>
      </section>
    </main>

    <footer id="activity-footer" class="activity-footer hidden">
      <button id="btn-toggle-activity" class="collapse-toggle collapse-toggle-sm" type="button" aria-expanded="false" aria-controls="activity-body">
        <span id="activity-chevron" class="chevron" aria-hidden="true">&#9656;</span>
        <span>Recent activity</span>
        <span id="activity-count" class="count-pill">0</span>
      </button>
      <div id="activity-body" class="activity-body hidden">
        <div id="activity-list" class="activity-list"></div>
      </div>
    </footer>
  </div>

  <div id="toast-container" class="toast-container" aria-live="polite"></div>

  <div id="modal-backdrop" class="modal-backdrop hidden" role="dialog" aria-modal="true" aria-labelledby="modal-title">
    <div class="modal-card">
      <h3 id="modal-title"></h3>
      <p id="modal-body" class="modal-body"></p>
      <div id="modal-extra" class="modal-extra"></div>
      <div class="modal-footer">
        <button id="modal-cancel" class="btn" type="button">Cancel</button>
        <button id="modal-confirm" class="btn btn-danger-solid" type="button">Confirm</button>
      </div>
    </div>
  </div>

  <div id="screen-backdrop" class="modal-backdrop hidden" role="dialog" aria-modal="true" aria-labelledby="screen-title">
    <div class="screen-card">
      <div class="screen-header">
        <h3 id="screen-title"></h3>
        <button id="screen-close" class="btn btn-sm" type="button">Close</button>
      </div>
      <div class="screen-stage">
        <img id="screen-image" class="screen-image hidden" alt="Live device screen" draggable="false" />
        <p id="screen-status" class="screen-status" aria-live="polite"></p>
      </div>
      <div id="screen-controls" class="screen-controls hidden">
        <div class="screen-keys">
          <button id="screen-key-back" class="btn btn-sm" type="button">Back</button>
          <button id="screen-key-home" class="btn btn-sm" type="button">Home</button>
          <button id="screen-key-recents" class="btn btn-sm" type="button">Recents</button>
          <button id="screen-key-delete" class="btn btn-sm" type="button" title="Delete one character">Delete</button>
          <button id="screen-key-enter" class="btn btn-sm" type="button">Enter</button>
        </div>
        <div class="screen-text-row">
          <input id="screen-text" class="modal-input" type="text" maxlength="500" autocomplete="off" spellcheck="false" placeholder="Type text (ASCII only), then Send" aria-label="Text to type on the device" />
          <button id="screen-text-send" class="btn btn-sm btn-primary" type="button">Send</button>
        </div>
      </div>
      <div class="screen-footer">
        <span id="screen-hint" class="screen-hint"></span>
        <button id="screen-adopt" class="btn btn-sm btn-primary hidden" type="button" title="Reserve this device so you can control it">Control</button>
        <button id="screen-refresh" class="btn btn-sm btn-quiet" type="button">Refresh now</button>
      </div>
    </div>
  </div>

  <script src="/app.js" defer></script>
</body>
</html>
"""


STYLES_CSS = r"""
:root {
  color-scheme: light dark;
  --bg: #f5f5f7;
  --surface: #ffffff;
  --surface-subtle: #f8f8fa;
  --surface-hover: #f0f1f4;
  --border: #e4e4e9;
  --border-strong: #d1d1da;
  --text: #16161a;
  --text-secondary: #585866;
  --text-muted: #7e7e8f;
  --primary: #18181c;
  --primary-hover: #2d2d35;
  --primary-text: #ffffff;
  --accent: #2563eb;
  --accent-bg: rgba(37, 99, 235, 0.09);
  --green: #16803d;
  --green-bg: rgba(22, 128, 61, 0.11);
  --amber: #a86108;
  --amber-bg: rgba(168, 97, 8, 0.11);
  --red: #c62828;
  --red-bg: rgba(198, 40, 40, 0.1);
  --radius-lg: 14px;
  --radius-md: 10px;
  --radius-sm: 8px;
  --shadow-sm: 0 1px 2px rgba(0, 0, 0, 0.04);
  --shadow-pop: 0 12px 32px rgba(0, 0, 0, 0.14);
  --font-sans: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Inter", system-ui, sans-serif;
  --font-mono: ui-monospace, "SF Mono", Menlo, Monaco, monospace;
}

@media (prefers-color-scheme: dark) {
  :root {
    --bg: #111114;
    --surface: #18181c;
    --surface-subtle: #1e1e24;
    --surface-hover: #25252d;
    --border: #2a2a33;
    --border-strong: #3a3a46;
    --text: #f3f3f6;
    --text-secondary: #a7a7b5;
    --text-muted: #7c7c8c;
    --primary: #f3f3f6;
    --primary-hover: #dcdce3;
    --primary-text: #111114;
    --accent: #60a5fa;
    --accent-bg: rgba(96, 165, 250, 0.14);
    --green: #4ade80;
    --green-bg: rgba(74, 222, 128, 0.13);
    --amber: #fbbf24;
    --amber-bg: rgba(251, 191, 36, 0.13);
    --red: #f87171;
    --red-bg: rgba(248, 113, 113, 0.14);
    --shadow-sm: 0 1px 2px rgba(0, 0, 0, 0.25);
    --shadow-pop: 0 14px 36px rgba(0, 0, 0, 0.55);
  }
}

*, *::before, *::after {
  box-sizing: border-box;
}

html, body {
  margin: 0;
  padding: 0;
  background: var(--bg);
  color: var(--text);
  font-family: var(--font-sans);
  font-size: 14px;
  line-height: 1.45;
  -webkit-font-smoothing: antialiased;
}

.hidden {
  display: none !important;
}

.app {
  max-width: 860px;
  margin: 0 auto;
  padding: 24px 20px 44px;
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.topbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.brand {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}

.brand h1 {
  margin: 0;
  font-size: 20px;
  font-weight: 700;
  letter-spacing: -0.025em;
}

.status-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border-radius: 999px;
  background: var(--surface);
  border: 1px solid var(--border);
  font-size: 12px;
  font-weight: 500;
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
}

.status-pill.is-warn {
  color: var(--amber);
  background: var(--amber-bg);
  border-color: transparent;
}

.status-pill.is-danger {
  color: var(--red);
  background: var(--red-bg);
  border-color: transparent;
}

.topbar-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}

.refresh-time {
  color: var(--text-secondary);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.btn {
  appearance: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  height: 34px;
  padding: 0 13px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-strong);
  background: var(--surface);
  color: var(--text);
  font-family: inherit;
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  transition: background-color 0.12s ease, border-color 0.12s ease, opacity 0.12s ease;
}

.btn:hover:not(:disabled) {
  background: var(--surface-hover);
}

.btn:focus-visible,
.start-card:focus-visible,
.collapse-toggle:focus-visible,
.seg-btn:focus-visible,
.menu-item:focus-visible,
input:focus-visible,
select:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}

.btn:disabled {
  opacity: 0.42;
  cursor: not-allowed;
}

.btn-quiet {
  border-color: var(--border);
  color: var(--text-secondary);
}

.btn-quiet.is-active {
  background: var(--surface-hover);
  border-color: var(--border-strong);
  color: var(--text);
}

.btn-primary {
  background: var(--primary);
  border-color: var(--primary);
  color: var(--primary-text);
}

.btn-primary:hover:not(:disabled) {
  background: var(--primary-hover);
  border-color: var(--primary-hover);
}

.btn-danger {
  color: var(--red);
  border-color: var(--border-strong);
}

.btn-danger:hover:not(:disabled) {
  background: var(--red-bg);
  border-color: var(--red);
}

.btn-danger-solid {
  background: var(--red);
  border-color: var(--red);
  color: #ffffff;
}

.btn-danger-solid:hover:not(:disabled) {
  opacity: 0.9;
}

.btn-sm {
  height: 30px;
  padding: 0 11px;
  font-size: 12.5px;
}

.btn-icon {
  width: 30px;
  height: 30px;
  padding: 0;
  font-size: 15px;
  line-height: 1;
}

.btn-copy {
  height: 22px;
  padding: 0 7px;
  border-radius: 6px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--text-muted);
  font-family: var(--font-mono);
  font-size: 11px;
  cursor: pointer;
  transition: background-color 0.12s ease, color 0.12s ease;
}

.btn-copy:hover {
  background: var(--surface-hover);
  color: var(--text);
}

.btn-copy.copied {
  color: var(--green);
  background: var(--green-bg);
}

.setting-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.setting-label {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text);
}

.modal-select,
.modal-input {
  height: 34px;
  padding: 0 10px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-strong);
  background: var(--bg);
  color: var(--text);
  font-family: inherit;
  font-size: 13px;
}

.check-row {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  cursor: pointer;
  font-size: 13px;
}

.check-row input[type="checkbox"] {
  margin-top: 3px;
  accent-color: var(--accent);
  cursor: pointer;
}

.check-row span {
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.check-row strong {
  font-weight: 500;
  color: var(--text);
}

.check-row small {
  font-size: 12px;
  color: var(--text-muted);
}

.hero {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
}

.start-card {
  appearance: none;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 16px 18px;
  border-radius: var(--radius-lg);
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text);
  font-family: inherit;
  text-align: left;
  cursor: pointer;
  box-shadow: var(--shadow-sm);
  transition: border-color 0.14s ease, background-color 0.14s ease, transform 0.1s ease;
}

.start-card:hover:not(:disabled) {
  border-color: var(--border-strong);
  background: var(--surface-subtle);
}

.start-card:active:not(:disabled) {
  transform: translateY(1px);
}

.start-card:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.start-card-main {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
}

.start-card-title {
  font-size: 16px;
  font-weight: 650;
  letter-spacing: -0.015em;
}

.start-card-sub {
  font-size: 12.5px;
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
}

.start-card-arrow {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  border-radius: 999px;
  background: var(--primary);
  color: var(--primary-text);
  font-size: 18px;
  font-weight: 500;
  flex-shrink: 0;
}

.start-card:disabled .start-card-arrow {
  background: var(--border-strong);
  color: var(--text-muted);
}

.notice {
  padding: 10px 14px;
  border-radius: var(--radius-md);
  font-size: 13px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.notice-info {
  background: var(--accent-bg);
  color: var(--text);
  border: 1px solid var(--border);
}

.notice-warn {
  background: var(--amber-bg);
  color: var(--amber);
}

.notice-error {
  background: var(--red-bg);
  color: var(--red);
  flex-direction: row;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.inflight-row {
  display: flex;
  align-items: center;
  gap: 10px;
}

.spinner {
  width: 14px;
  height: 14px;
  border-radius: 50%;
  border: 2px solid var(--border-strong);
  border-top-color: var(--accent);
  animation: spin 0.75s linear infinite;
  flex-shrink: 0;
}

@keyframes spin {
  to {
    transform: rotate(360deg);
  }
}

.sections {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.panel {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow-sm);
}

.panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 14px 16px;
  border-bottom: 1px solid var(--border);
}

.panel-head-wrap {
  flex-wrap: wrap;
}

.panel-title-block {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.panel-title-wrap {
  display: flex;
  align-items: center;
  gap: 8px;
}

.panel-head h2 {
  margin: 0;
  font-size: 14.5px;
  font-weight: 650;
  letter-spacing: -0.01em;
}

.panel-sub {
  margin: 0;
  font-size: 12px;
  color: var(--text-muted);
}

.panel-hint {
  font-size: 12px;
  color: var(--text-muted);
  font-variant-numeric: tabular-nums;
}

.count-pill {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 22px;
  height: 20px;
  padding: 0 7px;
  border-radius: 999px;
  background: var(--surface-subtle);
  border: 1px solid var(--border);
  color: var(--text-secondary);
  font-size: 11.5px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.segmented {
  display: inline-flex;
  padding: 2px;
  border-radius: var(--radius-sm);
  background: var(--surface-subtle);
  border: 1px solid var(--border);
}

.seg-btn {
  appearance: none;
  border: none;
  background: transparent;
  color: var(--text-secondary);
  font-family: inherit;
  font-size: 12px;
  font-weight: 500;
  padding: 4px 10px;
  border-radius: 6px;
  cursor: pointer;
}

.seg-btn:hover {
  color: var(--text);
}

.seg-btn.active {
  background: var(--surface);
  color: var(--text);
  box-shadow: var(--shadow-sm);
}

.device-list {
  display: flex;
  flex-direction: column;
}

.device-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  padding: 13px 16px;
  border-bottom: 1px solid var(--border);
}

.device-row:last-child {
  border-bottom: none;
}

.device-info {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}

.device-title-line {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.plat-badge {
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 7px;
  border-radius: 6px;
  border: 1px solid var(--border);
  background: var(--surface-subtle);
  font-size: 11px;
  font-weight: 600;
  color: var(--text-secondary);
}

.device-name {
  font-size: 14px;
  font-weight: 600;
  color: var(--text);
}

.device-os {
  font-size: 12px;
  color: var(--text-muted);
}

.device-meta-line {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  font-size: 12.5px;
  color: var(--text-secondary);
}

.state-tag {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-weight: 500;
}

.dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--text-muted);
  flex-shrink: 0;
}

.state-tag.is-green {
  color: var(--green);
}

.state-tag.is-green .dot {
  background: var(--green);
}

.state-tag.is-amber {
  color: var(--amber);
}

.state-tag.is-amber .dot {
  background: var(--amber);
}

.state-tag.is-red {
  color: var(--red);
}

.state-tag.is-red .dot {
  background: var(--red);
}

.meta-pill {
  font-size: 11.5px;
  color: var(--text-muted);
  font-variant-numeric: tabular-nums;
}

.slim-tag {
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 5px;
  background: var(--green-bg);
  color: var(--green);
  font-weight: 500;
}

.row-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}

.menu-wrap {
  position: relative;
}

.menu-pop {
  position: absolute;
  right: 0;
  top: calc(100% + 6px);
  min-width: 196px;
  padding: 5px;
  border-radius: var(--radius-md);
  background: var(--surface);
  border: 1px solid var(--border-strong);
  box-shadow: var(--shadow-pop);
  z-index: 30;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.menu-item {
  appearance: none;
  width: 100%;
  text-align: left;
  padding: 7px 10px;
  border: none;
  border-radius: 6px;
  background: transparent;
  color: var(--text);
  font-family: inherit;
  font-size: 12.5px;
  cursor: pointer;
}

.menu-item:hover:not(:disabled) {
  background: var(--surface-hover);
}

.menu-item:disabled {
  opacity: 0.42;
  cursor: not-allowed;
}

.menu-item.is-danger {
  color: var(--red);
}

.empty-box {
  padding: 20px 16px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  color: var(--text-muted);
  font-size: 13px;
}

.other-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 14px;
  flex-wrap: wrap;
}

.collapse-toggle {
  appearance: none;
  display: inline-flex;
  align-items: center;
  gap: 8px;
  border: none;
  background: transparent;
  color: var(--text);
  font-family: inherit;
  font-size: 14px;
  font-weight: 600;
  cursor: pointer;
  padding: 4px 2px;
}

.collapse-toggle-sm {
  font-size: 12.5px;
  font-weight: 500;
  color: var(--text-secondary);
}

.chevron {
  display: inline-block;
  font-size: 11px;
  color: var(--text-muted);
  transition: transform 0.14s ease;
}

.chevron.is-open {
  transform: rotate(90deg);
}

.search-input {
  height: 32px;
  width: 220px;
  max-width: 100%;
  padding: 0 10px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
  background: var(--surface-subtle);
  color: var(--text);
  font-family: inherit;
  font-size: 12.5px;
}

.other-body {
  border-top: 1px solid var(--border);
}

.activity-footer {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 2px 2px;
}

.activity-body {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 8px 12px;
}

.activity-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 220px;
  overflow-y: auto;
}

.activity-row {
  display: flex;
  align-items: baseline;
  gap: 10px;
  font-size: 12px;
  color: var(--text-secondary);
}

.activity-time {
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-muted);
  flex-shrink: 0;
}

.activity-status {
  font-weight: 600;
  flex-shrink: 0;
}

.activity-status.is-ok {
  color: var(--green);
}

.activity-status.is-fail {
  color: var(--red);
}

.activity-msg {
  word-break: break-word;
}

.toast-container {
  position: fixed;
  right: 18px;
  bottom: 18px;
  display: flex;
  flex-direction: column;
  gap: 8px;
  z-index: 60;
  max-width: 380px;
}

.toast {
  padding: 10px 14px;
  border-radius: var(--radius-md);
  background: var(--primary);
  color: var(--primary-text);
  font-size: 13px;
  box-shadow: var(--shadow-pop);
}

.toast.is-error {
  background: var(--red);
  color: #ffffff;
}

.modal-backdrop {
  position: fixed;
  inset: 0;
  background: rgba(0, 0, 0, 0.45);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px;
  z-index: 80;
}

.modal-card {
  width: 100%;
  max-width: 420px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: 20px;
  box-shadow: var(--shadow-pop);
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.modal-card h3 {
  margin: 0;
  font-size: 16px;
  font-weight: 650;
}

.modal-body {
  margin: 0;
  font-size: 13.5px;
  color: var(--text-secondary);
  white-space: pre-line;
}

.modal-extra {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.modal-footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 4px;
}

.screen-card {
  max-width: 100%;
  max-height: 100%;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: 16px;
  box-shadow: var(--shadow-pop);
  display: flex;
  flex-direction: column;
  gap: 10px;
  min-width: 280px;
}

.screen-header,
.screen-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.screen-header h3 {
  margin: 0;
  font-size: 15px;
  font-weight: 650;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.screen-stage {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  min-height: 160px;
}

/* No object-fit: the element box must equal the drawn image so that
   click coordinates can map straight onto device pixels later. */
.screen-image {
  display: block;
  width: auto;
  height: auto;
  max-width: 100%;
  max-height: calc(100vh - 260px);
  border: 1px solid var(--border);
  border-radius: 8px;
  background: #000000;
  /* Also when view-only: dragging must not select or drag the picture. */
  user-select: none;
  -webkit-user-select: none;
  -webkit-user-drag: none;
}

.screen-image.is-interactive {
  cursor: pointer;
  touch-action: none;
}

/* The confirm dialog can open from inside the screen viewer. */
#modal-backdrop {
  z-index: 90;
}

.screen-controls {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.screen-keys,
.screen-text-row {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}

.screen-text-row .modal-input {
  flex: 1;
  min-width: 140px;
}

.screen-status {
  margin: 8px 0 0;
  font-size: 13px;
  color: var(--text-secondary);
  text-align: center;
}

.screen-status.is-error {
  color: var(--red);
}

.screen-hint {
  font-size: 12px;
  color: var(--text-secondary);
}

@media (max-width: 640px) {
  .hero {
    grid-template-columns: 1fr;
  }
  .device-row {
    flex-direction: column;
    align-items: flex-start;
  }
  .row-actions {
    width: 100%;
    justify-content: flex-end;
  }
  .search-input {
    width: 100%;
  }
}
"""


APP_JS = r"""
(function () {
  "use strict";

  const tokenMeta = document.querySelector('meta[name="mobpool-token"]');
  const defaultOwnerMeta = document.querySelector('meta[name="mobpool-default-owner"]');
  const CSRF_TOKEN = tokenMeta ? tokenMeta.content : "";
  const DEFAULT_OWNER = defaultOwnerMeta ? defaultOwnerMeta.content : "mobpool-gui";

  const uiState = {
    state: null,
    platformFilter: "all",
    search: "",
    allDevicesOpen: false,
    activityOpen: false,
    openMenuId: null,
    pollTimer: null,
    jobPollTimer: null,
    inFlight: false,
    seenFinishedJobs: new Set(),
    modalConfirmHandler: null,
    screen: null,
  };

  function el(tag, attrs, children) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const [key, val] of Object.entries(attrs)) {
        if (val === null || val === undefined || val === false) continue;
        if (key === "class") {
          node.className = val;
        } else if (key === "text") {
          node.textContent = String(val);
        } else if (key.startsWith("on") && typeof val === "function") {
          node.addEventListener(key.slice(2).toLowerCase(), val);
        } else if (key === "disabled" || key === "checked") {
          node[key] = Boolean(val);
        } else {
          node.setAttribute(key, String(val));
        }
      }
    }
    if (children) {
      for (const child of children) {
        if (child === null || child === undefined || child === false) continue;
        node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
      }
    }
    return node;
  }

  function clearNode(node) {
    while (node && node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function formatGb(bytes) {
    const val = Number(bytes || 0);
    if (!Number.isFinite(val) || val <= 0) return "";
    return (val / (1024 ** 3)).toFixed(1) + " GB";
  }

  function formatTime(epochSec) {
    if (!epochSec) return "";
    try {
      return new Date(epochSec * 1000).toLocaleTimeString([], {
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      });
    } catch (_) {
      return "";
    }
  }

  function shortId(id) {
    const raw = String(id || "");
    if (raw.length <= 12) return raw;
    return raw.slice(0, 8);
  }

  function showToast(message, isError) {
    const container = document.getElementById("toast-container");
    const toast = el("div", {
      class: "toast" + (isError ? " is-error" : ""),
      text: message,
    });
    container.appendChild(toast);
    window.setTimeout(() => {
      if (toast.parentNode) toast.parentNode.removeChild(toast);
    }, isError ? 5200 : 3200);
  }

  function showErrorBanner(message) {
    const banner = document.getElementById("error-banner");
    clearNode(banner);
    if (!message) {
      banner.classList.add("hidden");
      return;
    }
    banner.classList.remove("hidden");
    banner.appendChild(el("span", { text: message }));
    banner.appendChild(
      el("button", {
        type: "button",
        class: "btn btn-sm",
        text: "Dismiss",
        onClick: () => showErrorBanner(""),
      })
    );
  }

  function setRefreshLoading(loading) {
    const btn = document.getElementById("btn-refresh");
    if (!btn) return;
    btn.disabled = loading;
    btn.textContent = loading ? "Refreshing..." : "Refresh";
    btn.setAttribute("aria-busy", loading ? "true" : "false");
  }

  async function apiGet(path) {
    const resp = await fetch(path, {
      method: "GET",
      cache: "no-store",
      headers: { Accept: "application/json" },
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.error || "Request failed (" + resp.status + ")");
    }
    return data;
  }

  async function apiPost(path, payload) {
    const resp = await fetch(path, {
      method: "POST",
      cache: "no-store",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
        "X-Mobpool-Token": CSRF_TOKEN,
      },
      body: JSON.stringify(payload || {}),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const err = new Error(data.error || data.message || "Request failed (" + resp.status + ")");
      err.status = resp.status;
      err.data = data.data || null;
      throw err;
    }
    return data;
  }

  function getDefaultOwner() {
    return DEFAULT_OWNER;
  }

  function getDefaultTtlSec() {
    const sec = Number(uiState.state && uiState.state.config && uiState.state.config.default_ttl_sec);
    return Number.isFinite(sec) && sec >= 60 ? sec : 3600;
  }

  function activeJobs() {
    const jobs = (uiState.state && uiState.state.in_flight) || [];
    return Array.isArray(jobs) ? jobs : [];
  }

  function isDeviceBusy(deviceId) {
    return activeJobs().some((job) => job.device_id === deviceId || job.action === "init");
  }

  function isAcquireBusy(platform) {
    return activeJobs().some(
      (job) =>
        (job.action === "acquire" && job.platform === platform) ||
        (job.action === "pool" && job.platform === platform) ||
        job.action === "init"
    );
  }

  function getStartBlocker(state, platform) {
    if (!state) return "Loading...";
    const meta = (state.platforms && state.platforms[platform]) || {};
    const platName = platform === "ios" ? "iOS" : "Android";
    if (!meta.available) {
      return meta.reason ? platName + " unavailable (" + meta.reason + ")" : platName + " unavailable";
    }
    const totalBooted = Number(state.total_booted || 0);
    const totalCap = Number((state.caps && state.caps.total) || 2);
    if (totalBooted >= totalCap) {
      return totalBooted + " of " + totalCap + " devices running — stop one first";
    }
    const platBooted = Number((state.counts && state.counts[platform]) || 0);
    const platCap = Number((state.caps && state.caps[platform]) || 1);
    if (platBooted >= platCap) {
      return platName + " limit reached (" + platBooted + "/" + platCap + ") — stop one first";
    }
    const freePct = state.free_memory_pct;
    const minFree = Number(state.min_free_pct || 25);
    if (typeof freePct === "number" && freePct < minFree) {
      return "Mac memory is low (" + freePct + "% free, needs " + minFree + "%)";
    }
    return "";
  }

  function openModal(options) {
    const backdrop = document.getElementById("modal-backdrop");
    const title = document.getElementById("modal-title");
    const body = document.getElementById("modal-body");
    const extra = document.getElementById("modal-extra");
    const confirmBtn = document.getElementById("modal-confirm");

    title.textContent = options.title || "Confirm";
    body.textContent = options.body || "";
    clearNode(extra);
    if (options.extraNode) {
      extra.appendChild(options.extraNode);
    }
    confirmBtn.textContent = options.confirmLabel || "Confirm";
    confirmBtn.className = options.danger ? "btn btn-danger-solid" : "btn btn-primary";
    uiState.modalConfirmHandler = options.onConfirm || null;
    backdrop.classList.remove("hidden");
  }

  function closeModal() {
    const backdrop = document.getElementById("modal-backdrop");
    backdrop.classList.add("hidden");
    uiState.modalConfirmHandler = null;
  }

  const SCREEN_POLL_MS = 1000;
  const SCREEN_RETRY_MS = 2500;
  // A live stream is asked again at once; the server holds the request
  // until a newer frame exists, so this is not a busy loop.
  const SCREEN_LIVE_MS = 10;
  // Without a stream, the frame is refreshed this soon after an input.
  const SCREEN_AFTER_INPUT_MS = 150;
  const SCREEN_INPUT_QUEUE_MAX = 8;
  // A drag is replayed on the device after the mouse is released, so its
  // length is capped to keep the wait short.
  const SCREEN_SWIPE_MAX_MS = 800;

  const SCREEN_KEYS = ["back", "home", "recents", "delete", "enter"];

  function setScreenStatus(message, isError) {
    const status = document.getElementById("screen-status");
    status.textContent = message || "";
    status.className = isError ? "screen-status is-error" : "screen-status";
  }

  // Control needs a device this GUI reserved and a platform that can forward input.
  function applyScreenControl(session, dev) {
    const reserved = Boolean(dev.owner && dev.owner.is_self && dev.owner.source === "mobpool");
    const canInput = Boolean(dev.can_input);
    const canControl = reserved && canInput;
    const keys = Array.isArray(dev.input_keys) ? dev.input_keys : [];
    // A running device nobody reserved can be reserved from here.
    const canAdopt = !dev.owner && canInput;
    session.canControl = canControl;
    session.keys = keys;
    session.name = dev.name;
    if (!canControl) session.pointer = null;
    document.getElementById("screen-image").classList.toggle("is-interactive", canControl);
    document.getElementById("screen-controls").classList.toggle("hidden", !canControl);
    document.getElementById("screen-adopt").classList.toggle("hidden", !canAdopt);
    for (const key of SCREEN_KEYS) {
      document.getElementById("screen-key-" + key).classList.toggle("hidden", !keys.includes(key));
    }
    document.getElementById("screen-text").placeholder = dev.platform === "ios"
      ? "Type text (ASCII only, English keyboard), then Send"
      : "Type text (ASCII only), then Send";
    let hint = "Click or drag on the screen to control it";
    if (!canControl) {
      if (reserved) {
        hint = "View only · " + (dev.input_note || "control is not available");
      } else if (canAdopt) {
        hint = "View only · not reserved — press Control to reserve it";
      } else if (!dev.owner) {
        hint = "View only · " + (dev.input_note || "control is not available");
      } else {
        hint = "View only · reserved by another session";
      }
    }
    document.getElementById("screen-hint").textContent = hint;
  }

  function openScreenViewer(dev) {
    closeScreenViewer();
    uiState.openMenuId = null;
    uiState.screen = {
      deviceId: dev.device_id,
      name: dev.name,
      timer: null,
      objectUrl: null,
      loading: false,
      canControl: false,
      keys: [],
      pointer: null,
      frameSeq: null,
      inputChain: Promise.resolve(),
      inputPending: 0,
      adopting: false,
    };
    document.getElementById("screen-title").textContent = dev.name;
    document.getElementById("screen-image").classList.add("hidden");
    document.getElementById("screen-text").value = "";
    applyScreenControl(uiState.screen, dev);
    setScreenStatus("Loading screen...", false);
    document.getElementById("screen-backdrop").classList.remove("hidden");
    loadScreenFrame();
  }

  // Keeps an open viewer in step with the latest state: a reservation that
  // was just taken (or ran out) changes what the viewer may do.
  function syncScreenViewer() {
    const session = uiState.screen;
    if (!session || !uiState.state) return;
    const devices = Array.isArray(uiState.state.devices) ? uiState.state.devices : [];
    const dev = devices.find((d) => d.device_id === session.deviceId);
    if (dev && dev.state === "Booted") applyScreenControl(session, dev);
  }

  async function adoptScreenDevice(session, force) {
    if (uiState.screen !== session || session.adopting) return;
    session.adopting = true;
    try {
      await apiPost("/api/adopt", { device_id: session.deviceId, force: Boolean(force) });
      await fetchState(true);
      if (uiState.screen === session) setScreenStatus("", false);
    } catch (err) {
      const previous = err.data && err.data.requires_force ? err.data.previous : null;
      if (previous && !force && uiState.screen === session) {
        const names = Array.isArray(previous.commands) && previous.commands.length
          ? previous.commands.join(", ")
          : "unknown process";
        openModal({
          title: "Take over a device that may be in use?",
          body:
            "The reservation of " + session.name + " by " + (previous.owner || "another session") +
            " ran out, but that session still looks alive (" + names + ").\n" +
            "Controlling it now may interrupt their work.",
          confirmLabel: "Control anyway",
          danger: true,
          onConfirm: () => adoptScreenDevice(session, true),
        });
      } else {
        if (uiState.screen === session) setScreenStatus(err.message, true);
        showToast(err.message, true);
        await fetchState(true);
      }
    } finally {
      session.adopting = false;
    }
  }

  function confirmAdoptScreenDevice() {
    const session = uiState.screen;
    if (!session || session.adopting) return;
    const mins = Math.round(getDefaultTtlSec() / 60);
    openModal({
      title: "Reserve this device to control it?",
      body:
        session.name + " is running without a reservation. If another session started it " +
        "outside mobpool, your clicks will interrupt it.\n" +
        "Reserving makes it yours for " + mins + "m: you can control it, and Stop & clean will remove its apps.",
      confirmLabel: "Reserve & control",
      onConfirm: () => adoptScreenDevice(session, false),
    });
  }

  function closeScreenViewer() {
    const session = uiState.screen;
    uiState.screen = null;
    document.getElementById("screen-backdrop").classList.add("hidden");
    if (!session) return;
    if (session.timer) window.clearTimeout(session.timer);
    const img = document.getElementById("screen-image");
    img.removeAttribute("src");
    if (session.objectUrl) URL.revokeObjectURL(session.objectUrl);
  }

  function scheduleScreenFrame(session, delayMs) {
    if (uiState.screen !== session || document.hidden) return;
    if (session.timer) window.clearTimeout(session.timer);
    session.timer = window.setTimeout(loadScreenFrame, delayMs);
  }

  // The next frame is scheduled only after the previous response settles,
  // so a slow capture never stacks requests.
  async function loadScreenFrame() {
    const session = uiState.screen;
    if (!session || session.loading) return;
    if (session.timer) {
      window.clearTimeout(session.timer);
      session.timer = null;
    }
    session.loading = true;
    let retryMs = SCREEN_POLL_MS;
    try {
      let url = "/api/screen?device_id=" + encodeURIComponent(session.deviceId);
      if (session.frameSeq !== null) url += "&after=" + session.frameSeq;
      const resp = await fetch(url, {
        method: "GET",
        cache: "no-store",
        headers: { "X-Mobpool-Token": CSRF_TOKEN },
      });
      if (uiState.screen !== session) return;
      if (!resp.ok) {
        const data = await resp.json().catch(() => ({}));
        if (uiState.screen !== session) return;
        session.frameSeq = null;
        setScreenStatus(data.error || "Request failed (" + resp.status + ")", true);
        // Busy or a failed capture may recover; other refusals will not.
        retryMs = resp.status === 429 || resp.status === 502 ? SCREEN_RETRY_MS : 0;
      } else {
        // Only live stream frames carry a number; screenshots keep the timer.
        const seq = Number.parseInt(resp.headers.get("X-Mobpool-Frame-Seq") || "", 10);
        const blob = await resp.blob();
        if (uiState.screen !== session) return;
        session.frameSeq = Number.isSafeInteger(seq) && seq >= 0 ? seq : null;
        if (session.frameSeq !== null) retryMs = SCREEN_LIVE_MS;
        const previousUrl = session.objectUrl;
        session.objectUrl = URL.createObjectURL(blob);
        const img = document.getElementById("screen-image");
        img.onload = () => {
          if (previousUrl) URL.revokeObjectURL(previousUrl);
        };
        img.src = session.objectUrl;
        img.classList.remove("hidden");
        setScreenStatus("", false);
      }
    } catch (err) {
      if (uiState.screen !== session) return;
      session.frameSeq = null;
      setScreenStatus("Cannot reach mobpool: " + err.message, true);
      retryMs = SCREEN_RETRY_MS;
    } finally {
      session.loading = false;
    }
    if (retryMs > 0) scheduleScreenFrame(session, retryMs);
  }

  // Inputs go out one at a time in the order they were made. A click made
  // while an earlier one is still on its way waits instead of being lost.
  function sendScreenInput(payload) {
    const session = uiState.screen;
    if (!session || !session.canControl) return Promise.resolve(false);
    if (session.inputPending >= SCREEN_INPUT_QUEUE_MAX) {
      setScreenStatus("Too many inputs are waiting; slow down.", true);
      return Promise.resolve(false);
    }
    session.inputPending += 1;
    const result = session.inputChain.then(() => deliverScreenInput(session, payload));
    session.inputChain = result.then(() => {
      session.inputPending -= 1;
    });
    return result;
  }

  async function deliverScreenInput(session, payload) {
    if (uiState.screen !== session || !session.canControl) return false;
    try {
      await apiPost("/api/input", Object.assign({ device_id: session.deviceId }, payload));
      if (uiState.screen !== session) return true;
      setScreenStatus("", false);
      // A live stream shows the result by itself.
      if (session.frameSeq === null && !document.hidden) {
        if (session.timer) window.clearTimeout(session.timer);
        session.timer = window.setTimeout(loadScreenFrame, SCREEN_AFTER_INPUT_MS);
      }
      return true;
    } catch (err) {
      if (uiState.screen === session) setScreenStatus(err.message, true);
      return false;
    }
  }

  // Position inside the image as 0..1 fractions. The image box equals the
  // drawn image (no letterboxing), so this maps straight onto device pixels.
  function screenPointFromEvent(ev) {
    const rect = document.getElementById("screen-image").getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return null;
    const clamp = (value) => Math.min(1, Math.max(0, value));
    return {
      x: clamp((ev.clientX - rect.left) / rect.width),
      y: clamp((ev.clientY - rect.top) / rect.height),
      clientX: ev.clientX,
      clientY: ev.clientY,
      at: Date.now(),
    };
  }

  function onScreenPointerDown(ev) {
    const session = uiState.screen;
    if (!session || !session.canControl || ev.button !== 0) return;
    ev.preventDefault();
    session.pointer = screenPointFromEvent(ev);
    if (ev.target.setPointerCapture) ev.target.setPointerCapture(ev.pointerId);
  }

  function onScreenPointerUp(ev) {
    const session = uiState.screen;
    if (!session || !session.pointer) return;
    const start = session.pointer;
    session.pointer = null;
    const end = screenPointFromEvent(ev);
    if (!end) return;
    const moved = Math.hypot(end.clientX - start.clientX, end.clientY - start.clientY);
    if (moved < 8) {
      sendScreenInput({ type: "tap", x: start.x, y: start.y });
    } else {
      sendScreenInput({
        type: "swipe",
        x: start.x,
        y: start.y,
        x2: end.x,
        y2: end.y,
        duration_ms: Math.min(SCREEN_SWIPE_MAX_MS, Math.max(100, end.at - start.at)),
      });
    }
  }

  async function sendScreenText() {
    const input = document.getElementById("screen-text");
    const text = input.value;
    if (!text) return;
    if (await sendScreenInput({ type: "text", text: text })) input.value = "";
  }

  async function submitAction(path, payload) {
    uiState.openMenuId = null;
    showErrorBanner("");
    try {
      const res = await apiPost(path, payload);
      if (res.job) {
        showToast(res.job.label + "...", false);
        await fetchState(true);
        scheduleJobPoll();
      } else if (res.message) {
        showToast(res.message, !res.ok);
        await fetchState(true);
      }
    } catch (err) {
      showToast(err.message, true);
      showErrorBanner(err.message);
      await fetchState(true);
    }
  }

  function scheduleJobPoll() {
    if (uiState.jobPollTimer) {
      window.clearTimeout(uiState.jobPollTimer);
      uiState.jobPollTimer = null;
    }
    if (activeJobs().length > 0) {
      uiState.jobPollTimer = window.setTimeout(async () => {
        await fetchState(false);
        if (activeJobs().length > 0) {
          scheduleJobPoll();
        }
      }, 700);
    }
  }

  function scheduleNextPoll() {
    if (uiState.pollTimer) {
      window.clearTimeout(uiState.pollTimer);
      uiState.pollTimer = null;
    }
    if (document.hidden) return;
    uiState.pollTimer = window.setTimeout(async () => {
      await fetchState(false);
      scheduleNextPoll();
    }, 8000);
  }

  function notifyNewCompletedJobs(recentJobs) {
    if (!Array.isArray(recentJobs)) return;
    for (const job of recentJobs) {
      if (!job || !job.id || job.status === "running") continue;
      if (uiState.seenFinishedJobs.has(job.id)) continue;
      uiState.seenFinishedJobs.add(job.id);
      if (uiState.state !== null) {
        const ok = job.status === "succeeded";
        showToast((ok ? "Done: " : "Failed: ") + (job.message || job.label), !ok);
      }
    }
  }

  async function fetchState(forceRefresh) {
    if (uiState.inFlight && !forceRefresh) return;
    uiState.inFlight = true;
    if (forceRefresh) setRefreshLoading(true);
    try {
      const url = forceRefresh ? "/api/state?refresh=1" : "/api/state";
      const data = await apiGet(url);
      showErrorBanner("");
      const hadState = uiState.state !== null;
      const recentJobs = Array.isArray(data.recent_jobs) ? data.recent_jobs : [];
      if (!hadState) {
        for (const job of recentJobs) {
          if (job && job.id && job.status !== "running") {
            uiState.seenFinishedJobs.add(job.id);
          }
        }
      } else {
        notifyNewCompletedJobs(recentJobs);
      }
      uiState.state = data;
      renderAll();
      syncScreenViewer();
      if (activeJobs().length > 0) {
        scheduleJobPoll();
      }
    } catch (err) {
      showErrorBanner("Cannot reach mobpool: " + err.message);
    } finally {
      uiState.inFlight = false;
      if (forceRefresh) setRefreshLoading(false);
    }
  }

  async function copyTargetId(targetId, btn) {
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(targetId);
      } else {
        const area = el("textarea", { text: targetId });
        document.body.appendChild(area);
        area.select();
        document.execCommand("copy");
        document.body.removeChild(area);
      }
      const prev = btn.textContent;
      btn.textContent = "Copied!";
      btn.classList.add("copied");
      window.setTimeout(() => {
        btn.textContent = prev;
        btn.classList.remove("copied");
      }, 1200);
    } catch (_) {
      showToast("Copy failed", true);
    }
  }

  function confirmForceStop(dev) {
    const keepBox = el("input", { type: "checkbox", checked: false });
    const extra = el("label", { class: "check-row" }, [
      keepBox,
      el("span", {}, [
        el("strong", { text: "Keep installed apps on device" }),
        el("small", { text: "Turn on to avoid deleting their app data." }),
      ]),
    ]);
    openModal({
      title: "Stop someone else's device?",
      body:
        dev.name +
        " is currently in use by " +
        dev.owner.label +
        ".\nStopping it may interrupt their work.",
      extraNode: extra,
      confirmLabel: "Force stop",
      danger: true,
      onConfirm: () => {
        submitAction("/api/release", {
          device_id: dev.device_id,
          keep_apps: keepBox.checked,
          force: true,
        });
      },
    });
  }

  function confirmForceSlim(dev) {
    openModal({
      title: "Optimize someone else's device?",
      body:
        dev.name +
        " is currently in use by " +
        dev.owner.label +
        ".\nOptimizing RAM (Slim) may boot or reboot the device.",
      confirmLabel: "Optimize anyway",
      danger: true,
      onConfirm: () => {
        submitAction("/api/slim", {
          device_id: dev.device_id,
          platform: dev.platform,
          force: true,
        });
      },
    });
  }

  function openInitPoolModal(defaultPlatform) {
    const platSelect = el("select", { class: "modal-select" }, [
      el("option", { value: "all", text: "Both iOS and Android" }),
      el("option", { value: "ios", text: "iOS only" }),
      el("option", { value: "android", text: "Android only" }),
    ]);
    if (defaultPlatform && ["all", "ios", "android"].includes(defaultPlatform)) {
      platSelect.value = defaultPlatform;
    }
    const countInput = el("input", {
      type: "number",
      min: "1",
      max: "8",
      placeholder: "Automatic (recommended)",
      class: "modal-input",
    });
    const wrap = el("div", { class: "setting-field" }, [
      el("label", { class: "setting-label", text: "Platform" }),
      platSelect,
      el("label", { class: "setting-label", text: "Devices per platform (optional)" }),
      countInput,
    ]);
    openModal({
      title: "Auto-pick Quick-start devices",
      body:
        "Picks available shut-down devices, optimizes them for low RAM, and saves them to your Quick-start list.\nDevices currently running or in use are skipped.",
      extraNode: wrap,
      confirmLabel: "Auto-pick",
      danger: false,
      onConfirm: () => {
        const payload = { platform: platSelect.value };
        const parsed = parseInt(countInput.value, 10);
        if (Number.isFinite(parsed) && parsed >= 1) {
          payload.count = parsed;
        }
        submitAction("/api/init", payload);
      },
    });
  }

  function renderTopStatus(state) {
    const pill = document.getElementById("status-pill");
    const totalBooted = Number(state.total_booted || 0);
    const totalCap = Number((state.caps && state.caps.total) || 2);
    const iosCount = Number((state.counts && state.counts.ios) || 0);
    const iosCap = Number((state.caps && state.caps.ios) || 2);
    const androidCount = Number((state.counts && state.counts.android) || 0);
    const androidCap = Number((state.caps && state.caps.android) || 1);
    const freePct = state.free_memory_pct;
    const minFree = Number(state.min_free_pct || 25);

    const memPart = typeof freePct === "number" ? " · " + freePct + "% RAM free" : "";
    pill.textContent = totalBooted + " / " + totalCap + " running" + memPart;
    pill.title =
      "iOS " +
      iosCount +
      "/" +
      iosCap +
      " · Android " +
      androidCount +
      "/" +
      androidCap +
      (typeof freePct === "number" ? " · min " + minFree + "% free RAM" : "");

    pill.className = "status-pill";
    if (totalBooted >= totalCap || (typeof freePct === "number" && freePct < minFree)) {
      pill.classList.add("is-danger");
    } else if (typeof freePct === "number" && freePct < minFree + 10) {
      pill.classList.add("is-warn");
    }

    const refreshBtn = document.getElementById("btn-refresh");
    const refreshTime = document.getElementById("refresh-time");
    if (state.timestamp) {
      const updatedAt = formatTime(state.timestamp);
      if (refreshBtn) {
        refreshBtn.title = "Refresh device list (updated " + updatedAt + ")";
      }
      if (refreshTime) {
        refreshTime.textContent = "Updated " + updatedAt;
      }
    }
  }

  function renderHero(state) {
    const guardBanner = document.getElementById("guard-banner");
    const totalBooted = Number(state.total_booted || 0);
    const totalCap = Number((state.caps && state.caps.total) || 2);
    const freePct = state.free_memory_pct;
    const minFree = Number(state.min_free_pct || 25);

    let globalWarn = "";
    if (typeof freePct === "number" && freePct < minFree) {
      globalWarn =
        "Mac memory is low (" +
        freePct +
        "% free, needs at least " +
        minFree +
        "%) — close apps or stop a device before starting another.";
    } else if (totalBooted >= totalCap) {
      globalWarn =
        totalBooted +
        " of " +
        totalCap +
        " devices are running — stop a running device below to start another.";
    }
    if (globalWarn) {
      guardBanner.textContent = globalWarn;
      guardBanner.classList.remove("hidden");
    } else {
      guardBanner.textContent = "";
      guardBanner.classList.add("hidden");
    }

    for (const plat of ["ios", "android"]) {
      const btn = document.getElementById("btn-acquire-" + plat);
      const sub = document.getElementById("sub-acquire-" + plat);
      if (!btn || !sub) continue;
      const meta = (state.platforms && state.platforms[plat]) || {};
      const count = Number((state.counts && state.counts[plat]) || 0);
      const cap = Number((state.caps && state.caps[plat]) || 1);
      const poolCount = Number(meta.pool_count || 0);
      const busy = isAcquireBusy(plat);
      const blocker = getStartBlocker(state, plat);

      if (!meta.available) {
        btn.disabled = true;
        sub.textContent = meta.reason ? "Unavailable (" + meta.reason + ")" : "Not installed";
      } else if (busy) {
        btn.disabled = true;
        sub.textContent = "Starting...";
      } else if (blocker) {
        btn.disabled = true;
        sub.textContent = blocker;
      } else if (poolCount === 0) {
        btn.disabled = true;
        sub.textContent = "Pick a Quick-start device below first";
      } else {
        btn.disabled = false;
        sub.textContent = count + " / " + cap + " running · " + poolCount + " in Quick-start";
      }
    }
  }

  function renderInFlight() {
    const banner = document.getElementById("inflight-banner");
    clearNode(banner);
    const jobs = activeJobs();
    if (jobs.length === 0) {
      banner.classList.add("hidden");
      return;
    }
    banner.classList.remove("hidden");
    for (const job of jobs) {
      const elapsed = Math.max(0, Math.round(Date.now() / 1000 - (job.started_at || 0)));
      banner.appendChild(
        el("div", { class: "inflight-row" }, [
          el("span", { class: "spinner", "aria-hidden": "true" }),
          el("strong", { text: job.label }),
          el("span", { class: "meta-pill", text: elapsed + "s" }),
        ])
      );
    }
  }

  function renderPlatformTabs(devices) {
    const tabs = document.getElementById("platform-tabs");
    clearNode(tabs);
    const defs = [
      { id: "all", label: "All" },
      { id: "ios", label: "iOS" },
      { id: "android", label: "Android" },
    ];
    for (const item of defs) {
      tabs.appendChild(
        el("button", {
          type: "button",
          role: "tab",
          "aria-selected": String(uiState.platformFilter === item.id),
          class: "seg-btn" + (uiState.platformFilter === item.id ? " active" : ""),
          text: item.label,
          onClick: () => {
            uiState.platformFilter = item.id;
            uiState.openMenuId = null;
            renderAll();
          },
        })
      );
    }
  }

  function makeCopyButton(dev) {
    const targetId = dev.target_id || dev.device_id;
    const btn = el("button", {
      type: "button",
      class: "btn-copy",
      text: shortId(targetId) + " · Copy",
      title: "Copy ID: " + targetId,
    });
    btn.addEventListener("click", () => copyTargetId(targetId, btn));
    return btn;
  }

  function makeMoreMenu(menuKey, items) {
    if (!items || items.length === 0) return null;
    const isOpen = uiState.openMenuId === menuKey;
    const wrap = el("div", { class: "menu-wrap" });
    const trigger = el("button", {
      type: "button",
      class: "btn btn-icon btn-quiet" + (isOpen ? " is-active" : ""),
      text: "⋯",
      title: "More actions",
      "aria-expanded": String(isOpen),
      onClick: (ev) => {
        ev.stopPropagation();
        uiState.openMenuId = isOpen ? null : menuKey;
        renderAll();
      },
    });
    wrap.appendChild(trigger);
    if (isOpen) {
      const pop = el("div", { class: "menu-pop", role: "menu" });
      for (const item of items) {
        pop.appendChild(
          el("button", {
            type: "button",
            role: "menuitem",
            class: "menu-item" + (item.danger ? " is-danger" : ""),
            text: item.label,
            disabled: Boolean(item.disabled),
            title: item.title || null,
            onClick: (ev) => {
              ev.stopPropagation();
              uiState.openMenuId = null;
              item.onClick();
            },
          })
        );
      }
      wrap.appendChild(pop);
    }
    return wrap;
  }

  function renderRunningSection(state, devices) {
    const list = document.getElementById("running-list");
    const countEl = document.getElementById("running-count");
    const ramEl = document.getElementById("running-ram");
    clearNode(list);

    const running = devices.filter((d) => d.state === "Booted");
    countEl.textContent = String(running.length);
    const ramText = formatGb(state.total_ram_bytes);
    ramEl.textContent = running.length > 0 && ramText ? ramText + " total RAM" : "";

    if (running.length === 0) {
      list.appendChild(
        el("div", { class: "empty-box" }, [
          el("span", { text: "No devices running right now. Click Start iOS or Start Android above." }),
        ])
      );
      return;
    }

    for (const dev of running) {
      const busy = isDeviceBusy(dev.device_id);
      const ownedByOther = Boolean(dev.owner && !dev.owner.is_self);
      const isSelfMobpool = Boolean(dev.owner && dev.owner.is_self && dev.owner.source === "mobpool");

      let statusClass = "is-green";
      let statusText = "Running";
      if (dev.owner) {
        if (dev.owner.is_self) {
          statusClass = "is-green";
          if (typeof dev.owner.expires_in_sec === "number") {
            const mins = Math.max(0, Math.round(dev.owner.expires_in_sec / 60));
            statusText = "Yours · " + mins + "m left";
          } else {
            statusText = "Yours";
          }
        } else {
          statusClass = "is-red";
          statusText = "In use by " + dev.owner.label;
        }
      } else if (dev.is_orphan) {
        statusClass = "is-amber";
        statusText = "Started outside mobpool";
      }

      const metaChildren = [
        el("span", { class: "state-tag " + statusClass }, [
          el("span", { class: "dot", "aria-hidden": "true" }),
          el("span", { text: statusText }),
        ]),
      ];
      const devRam = formatGb(dev.ram_bytes);
      if (devRam) {
        metaChildren.push(el("span", { class: "meta-pill", text: devRam + " RAM" }));
      }
      if (dev.slim_status && dev.slim_status.startsWith("slim")) {
        metaChildren.push(el("span", { class: "slim-tag", text: "Slim" }));
      }
      metaChildren.push(makeCopyButton(dev));

      const actions = [];
      if (isSelfMobpool) {
        actions.push(
          el("button", {
            type: "button",
            class: "btn btn-sm btn-quiet",
            text: "+1h",
            disabled: busy,
            title: "Add 1 hour to your reservation",
            onClick: () => {
              const remaining = Math.max(0, Number(dev.owner.expires_in_sec || 0));
              const nextTtl = Math.min(86400, remaining + 3600);
              submitAction("/api/renew", {
                device_id: dev.device_id,
                ttl_sec: nextTtl,
              });
            },
          })
        );
      }

      if (ownedByOther) {
        actions.push(
          el("button", {
            type: "button",
            class: "btn btn-sm btn-danger",
            text: "Force stop",
            disabled: busy,
            onClick: () => confirmForceStop(dev),
          })
        );
      } else {
        actions.push(
          el("button", {
            type: "button",
            class: "btn btn-sm btn-danger",
            text: "Stop & clean",
            disabled: busy,
            title: "Clean installed apps and shut down",
            onClick: () =>
              submitAction("/api/release", {
                device_id: dev.device_id,
                keep_apps: false,
                force: false,
              }),
          })
        );
      }

      if (!ownedByOther) {
        actions.unshift(
          el("button", {
            type: "button",
            class: "btn btn-sm btn-quiet",
            text: "View screen",
            title: "Show this device's screen here",
            onClick: () => openScreenViewer(dev),
          })
        );
      }

      const menuItems = [];
      if (!ownedByOther) {
        menuItems.push({
          label: "Stop (keep apps)",
          disabled: busy,
          onClick: () =>
            submitAction("/api/release", {
              device_id: dev.device_id,
              keep_apps: true,
              force: false,
            }),
        });
      }
      if (dev.can_slim) {
        menuItems.push({
          label: "Optimize RAM (Slim)",
          disabled: busy,
          onClick: () => {
            if (ownedByOther) {
              confirmForceSlim(dev);
            } else {
              submitAction("/api/slim", {
                device_id: dev.device_id,
                platform: dev.platform,
                force: false,
              });
            }
          },
        });
      }
      if (!ownedByOther) {
        menuItems.push({
          label: dev.in_pool ? "Remove from Quick-start" : "Pin to Quick-start",
          disabled: busy,
          onClick: () =>
            submitAction("/api/pool", {
              platform: dev.platform,
              device_id: dev.device_id,
              in_pool: !dev.in_pool,
              prepare: false,
            }),
        });
      }
      const menu = makeMoreMenu("run:" + dev.device_id, menuItems);
      if (menu) actions.push(menu);

      list.appendChild(
        el("div", { class: "device-row" }, [
          el("div", { class: "device-info" }, [
            el("div", { class: "device-title-line" }, [
              el("span", { class: "plat-badge", text: dev.platform === "ios" ? "iOS" : "Android" }),
              el("span", { class: "device-name", text: dev.name }),
              dev.os_version ? el("span", { class: "device-os", text: dev.os_version }) : null,
            ]),
            el("div", { class: "device-meta-line" }, metaChildren),
          ]),
          el("div", { class: "row-actions" }, actions),
        ])
      );
    }
  }

  function matchesPlatform(dev) {
    return uiState.platformFilter === "all" || dev.platform === uiState.platformFilter;
  }

  function matchesSearch(dev) {
    if (!uiState.search) return true;
    const q = uiState.search.toLowerCase();
    const hay = [
      dev.name,
      dev.device_id,
      dev.target_id,
      dev.os_version,
      dev.platform,
      dev.owner ? dev.owner.label : "",
    ]
      .join(" ")
      .toLowerCase();
    return hay.includes(q);
  }

  function totalPoolCountForFilter(state) {
    const pools = (state && state.pools) || {};
    const iosLen = Array.isArray(pools.ios) ? pools.ios.length : 0;
    const androidLen = Array.isArray(pools.android) ? pools.android.length : 0;
    if (uiState.platformFilter === "ios") return iosLen;
    if (uiState.platformFilter === "android") return androidLen;
    return iosLen + androidLen;
  }

  function renderQuickStartSection(state, devices) {
    const list = document.getElementById("quickstart-list");
    const countEl = document.getElementById("quickstart-count");
    clearNode(list);

    const poolStopped = devices.filter(
      (d) => d.state !== "Booted" && d.in_pool && matchesPlatform(d)
    );
    countEl.textContent = String(poolStopped.length);

    if (poolStopped.length === 0) {
      const configuredPoolCount = totalPoolCountForFilter(state);
      if (configuredPoolCount === 0) {
        list.appendChild(
          el("div", { class: "empty-box" }, [
            el("span", { text: "No Quick-start devices picked yet." }),
            el("button", {
              type: "button",
              class: "btn btn-primary btn-sm",
              text: "Auto-pick best devices",
              onClick: () => openInitPoolModal(uiState.platformFilter),
            }),
          ])
        );
      } else {
        list.appendChild(
          el("div", { class: "empty-box" }, [
            el("span", { text: "All Quick-start devices are currently running above." }),
          ])
        );
      }
      return;
    }

    for (const dev of poolStopped) {
      const busy = isDeviceBusy(dev.device_id);
      const ownedByOther = Boolean(dev.owner && !dev.owner.is_self);
      const blocker = getStartBlocker(state, dev.platform);
      const startDisabled = busy || isAcquireBusy(dev.platform) || ownedByOther || Boolean(blocker);
      const startTitle = ownedByOther
        ? "In use by " + dev.owner.label
        : blocker || "Start this device";

      const metaChildren = [];
      if (ownedByOther) {
        metaChildren.push(
          el("span", { class: "state-tag is-red" }, [
            el("span", { class: "dot", "aria-hidden": "true" }),
            el("span", { text: "In use by " + dev.owner.label }),
          ])
        );
      } else if (dev.owner && dev.owner.is_self) {
        metaChildren.push(
          el("span", { class: "state-tag is-green" }, [
            el("span", { class: "dot", "aria-hidden": "true" }),
            el("span", { text: "Reserved by you" }),
          ])
        );
      } else {
        metaChildren.push(el("span", { class: "meta-pill", text: "Ready" }));
      }
      metaChildren.push(makeCopyButton(dev));

      const menuItems = [];
      if (dev.can_slim) {
        menuItems.push({
          label: "Optimize RAM (Slim)",
          disabled: busy || ownedByOther,
          title: ownedByOther ? "In use by " + dev.owner.label : "Apply low-RAM profile",
          onClick: () =>
            submitAction("/api/slim", {
              device_id: dev.device_id,
              platform: dev.platform,
              force: false,
            }),
        });
      }
      menuItems.push({
        label: "Remove from Quick-start",
        disabled: busy,
        onClick: () =>
          submitAction("/api/pool", {
            platform: dev.platform,
            device_id: dev.device_id,
            in_pool: false,
          }),
      });

      const actions = [
        el("button", {
          type: "button",
          class: "btn btn-primary btn-sm",
          text: "Start",
          disabled: startDisabled,
          title: startTitle,
          onClick: () =>
            submitAction("/api/acquire", {
              platform: dev.platform,
              device_id: dev.device_id,
              allow_non_pool: false,
              owner: getDefaultOwner(),
              ttl_sec: getDefaultTtlSec(),
            }),
        }),
        makeMoreMenu("qs:" + dev.device_id, menuItems),
      ];

      list.appendChild(
        el("div", { class: "device-row" }, [
          el("div", { class: "device-info" }, [
            el("div", { class: "device-title-line" }, [
              el("span", { class: "plat-badge", text: dev.platform === "ios" ? "iOS" : "Android" }),
              el("span", { class: "device-name", text: dev.name }),
              dev.os_version ? el("span", { class: "device-os", text: dev.os_version }) : null,
            ]),
            el("div", { class: "device-meta-line" }, metaChildren),
          ]),
          el("div", { class: "row-actions" }, actions),
        ])
      );
    }
  }

  function renderOtherSection(state, devices) {
    const list = document.getElementById("other-list");
    const countEl = document.getElementById("other-count");
    const body = document.getElementById("other-body");
    const chevron = document.getElementById("other-chevron");
    const toggleBtn = document.getElementById("btn-toggle-other");
    clearNode(list);

    const others = devices.filter(
      (d) => d.state !== "Booted" && !d.in_pool && matchesPlatform(d) && matchesSearch(d)
    );
    countEl.textContent = String(others.length);

    const isOpen = uiState.allDevicesOpen || Boolean(uiState.search);
    body.classList.toggle("hidden", !isOpen);
    chevron.classList.toggle("is-open", isOpen);
    toggleBtn.setAttribute("aria-expanded", String(isOpen));

    if (!isOpen) return;

    if (others.length === 0) {
      list.appendChild(
        el("div", { class: "empty-box" }, [
          el("span", {
            text: uiState.search ? "No matching devices found." : "No other devices installed.",
          }),
        ])
      );
      return;
    }

    for (const dev of others) {
      const busy = isDeviceBusy(dev.device_id);
      const ownedByOther = Boolean(dev.owner && !dev.owner.is_self);
      const blocker = getStartBlocker(state, dev.platform);
      const startDisabled = busy || isAcquireBusy(dev.platform) || ownedByOther || Boolean(blocker);
      const startTitle = ownedByOther
        ? "In use by " + dev.owner.label
        : blocker || "Start this device (applies low-RAM slim setup on first start)";
      const pinDisabled = busy || isAcquireBusy(dev.platform) || ownedByOther;
      const pinTitle = ownedByOther
        ? "In use by " + dev.owner.label
        : "Add to Quick-start list and optimize RAM";

      const metaChildren = [];
      if (ownedByOther) {
        metaChildren.push(
          el("span", { class: "state-tag is-red" }, [
            el("span", { class: "dot", "aria-hidden": "true" }),
            el("span", { text: "In use by " + dev.owner.label }),
          ])
        );
      } else if (dev.owner && dev.owner.is_self) {
        metaChildren.push(
          el("span", { class: "state-tag is-green" }, [
            el("span", { class: "dot", "aria-hidden": "true" }),
            el("span", { text: "Reserved by you" }),
          ])
        );
      }
      metaChildren.push(makeCopyButton(dev));

      const actions = [
        el("button", {
          type: "button",
          class: "btn btn-sm",
          text: "Start",
          disabled: startDisabled,
          title: startTitle,
          onClick: () =>
            submitAction("/api/acquire", {
              platform: dev.platform,
              device_id: dev.device_id,
              allow_non_pool: true,
              owner: getDefaultOwner(),
              ttl_sec: getDefaultTtlSec(),
            }),
        }),
        el("button", {
          type: "button",
          class: "btn btn-sm btn-quiet",
          text: "Pin",
          disabled: pinDisabled,
          title: pinTitle,
          onClick: () =>
            submitAction("/api/pool", {
              platform: dev.platform,
              device_id: dev.device_id,
              in_pool: true,
              prepare: true,
            }),
        }),
      ];

      list.appendChild(
        el("div", { class: "device-row" }, [
          el("div", { class: "device-info" }, [
            el("div", { class: "device-title-line" }, [
              el("span", { class: "plat-badge", text: dev.platform === "ios" ? "iOS" : "Android" }),
              el("span", { class: "device-name", text: dev.name }),
              dev.os_version ? el("span", { class: "device-os", text: dev.os_version }) : null,
            ]),
            el("div", { class: "device-meta-line" }, metaChildren),
          ]),
          el("div", { class: "row-actions" }, actions),
        ])
      );
    }
  }

  function renderActivity(recentJobs) {
    const footer = document.getElementById("activity-footer");
    const list = document.getElementById("activity-list");
    const count = document.getElementById("activity-count");
    const body = document.getElementById("activity-body");
    const chevron = document.getElementById("activity-chevron");
    const toggleBtn = document.getElementById("btn-toggle-activity");
    clearNode(list);

    const items = Array.isArray(recentJobs) ? recentJobs : [];
    footer.classList.toggle("hidden", items.length === 0);
    count.textContent = String(items.length);
    body.classList.toggle("hidden", !uiState.activityOpen);
    chevron.classList.toggle("is-open", uiState.activityOpen);
    toggleBtn.setAttribute("aria-expanded", String(uiState.activityOpen));

    if (items.length === 0 || !uiState.activityOpen) return;

    if (items.length === 0) {
      list.appendChild(el("div", { class: "meta-pill", text: "No actions yet." }));
      return;
    }
    for (const job of items.slice(0, 20)) {
      const cls =
        job.status === "succeeded" ? " is-ok" : job.status === "failed" ? " is-fail" : "";
      list.appendChild(
        el("div", { class: "activity-row" }, [
          el("span", { class: "activity-time", text: formatTime(job.finished_at || job.started_at) }),
          el("span", { class: "activity-status" + cls, text: job.status }),
          el("div", {
            class: "activity-msg",
            text: job.label + (job.message ? " — " + job.message : ""),
          }),
        ])
      );
    }
  }

  function renderAll() {
    if (!uiState.state) return;
    const devices = Array.isArray(uiState.state.devices) ? uiState.state.devices : [];
    renderTopStatus(uiState.state);
    renderHero(uiState.state);
    renderInFlight();
    renderPlatformTabs(devices);
    renderRunningSection(uiState.state, devices);
    renderQuickStartSection(uiState.state, devices);
    renderOtherSection(uiState.state, devices);
    renderActivity(uiState.state.recent_jobs);
  }

  function bindEvents() {
    document.getElementById("btn-refresh").addEventListener("click", () => fetchState(true));

    document.getElementById("btn-acquire-ios").addEventListener("click", () => {
      submitAction("/api/acquire", {
        platform: "ios",
        owner: getDefaultOwner(),
        ttl_sec: getDefaultTtlSec(),
      });
    });

    document.getElementById("btn-acquire-android").addEventListener("click", () => {
      submitAction("/api/acquire", {
        platform: "android",
        owner: getDefaultOwner(),
        ttl_sec: getDefaultTtlSec(),
      });
    });

    document.getElementById("btn-toggle-other").addEventListener("click", () => {
      uiState.allDevicesOpen = !uiState.allDevicesOpen;
      renderAll();
    });

    document.getElementById("btn-toggle-activity").addEventListener("click", () => {
      uiState.activityOpen = !uiState.activityOpen;
      renderAll();
    });

    document.getElementById("search-input").addEventListener("input", (ev) => {
      uiState.search = ev.target.value.trim();
      if (uiState.search && !uiState.allDevicesOpen) {
        uiState.allDevicesOpen = true;
      }
      renderAll();
    });

    document.getElementById("modal-cancel").addEventListener("click", closeModal);
    document.getElementById("modal-confirm").addEventListener("click", () => {
      const handler = uiState.modalConfirmHandler;
      closeModal();
      if (typeof handler === "function") handler();
    });

    document.getElementById("modal-backdrop").addEventListener("click", (ev) => {
      if (ev.target.id === "modal-backdrop") closeModal();
    });

    const screenImage = document.getElementById("screen-image");
    screenImage.addEventListener("pointerdown", onScreenPointerDown);
    screenImage.addEventListener("pointerup", onScreenPointerUp);
    screenImage.addEventListener("pointercancel", () => {
      if (uiState.screen) uiState.screen.pointer = null;
    });
    for (const key of SCREEN_KEYS) {
      document.getElementById("screen-key-" + key).addEventListener("click", () => {
        const session = uiState.screen;
        if (!session || !session.keys.includes(key)) return;
        sendScreenInput({ type: "key", key: key });
      });
    }
    document.getElementById("screen-text-send").addEventListener("click", sendScreenText);
    document.getElementById("screen-text").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.preventDefault();
        sendScreenText();
      }
    });
    document.getElementById("screen-close").addEventListener("click", closeScreenViewer);
    document.getElementById("screen-refresh").addEventListener("click", loadScreenFrame);
    document.getElementById("screen-adopt").addEventListener("click", confirmAdoptScreenDevice);
    document.getElementById("screen-backdrop").addEventListener("click", (ev) => {
      if (ev.target.id === "screen-backdrop") closeScreenViewer();
    });

    document.addEventListener("click", () => {
      if (uiState.openMenuId !== null) {
        uiState.openMenuId = null;
        renderAll();
      }
    });

    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") {
        // A confirm dialog on top of the screen viewer closes first.
        if (!document.getElementById("modal-backdrop").classList.contains("hidden")) {
          closeModal();
          return;
        }
        closeScreenViewer();
        if (uiState.openMenuId !== null) {
          uiState.openMenuId = null;
          renderAll();
        }
      }
    });

    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) {
        if (uiState.screen) loadScreenFrame();
        fetchState(false).then(scheduleNextPoll);
      } else if (uiState.pollTimer) {
        window.clearTimeout(uiState.pollTimer);
        uiState.pollTimer = null;
      }
    });
  }

  bindEvents();
  fetchState(true).then(scheduleNextPoll);
})();
"""
