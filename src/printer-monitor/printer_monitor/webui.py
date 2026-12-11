"""Embedded zero-dependency Web UI for browsing printer vision checks and live status."""

from __future__ import annotations

import json
import logging
import threading
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from .history import CheckHistory
from .moonraker import MoonrakerError
from .vision import VisionError

LOG = logging.getLogger(__name__)

INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>3D Printer Monitor</title>
<style>
  :root {
    --bg: #0f1117;
    --panel: #171b24;
    --panel-2: #1f2532;
    --border: #2a3242;
    --text: #e6ebf5;
    --muted: #8b96ad;
    --ok: #22c55e;
    --warn: #f59e0b;
    --fail: #ef4444;
    --accent: #3b82f6;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.45;
  }
  a { color: #60a5fa; text-decoration: none; }
  a:hover { text-decoration: underline; }
  .wrap { max-width: 1320px; margin: 0 auto; padding: 20px; }
  header {
    display: flex; flex-wrap: wrap; gap: 14px; align-items: center;
    justify-content: space-between; margin-bottom: 18px;
  }
  .title-group { display: flex; align-items: center; gap: 12px; }
  h1 { margin: 0; font-size: 1.35rem; font-weight: 650; }
  .badge {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 3px 10px; border-radius: 999px; font-size: 0.78rem;
    font-weight: 600; text-transform: uppercase; letter-spacing: 0.03em;
    background: var(--panel-2); border: 1px solid var(--border);
  }
  .badge.ok, .badge.complete { color: var(--ok); border-color: rgba(34,197,94,.4); background: rgba(34,197,94,.12); }
  .badge.printing { color: #60a5fa; border-color: rgba(59,130,246,.45); background: rgba(59,130,246,.14); }
  .badge.warning, .badge.paused { color: var(--warn); border-color: rgba(245,158,11,.45); background: rgba(245,158,11,.14); }
  .badge.failed, .badge.error, .badge.offline { color: var(--fail); border-color: rgba(239,68,68,.45); background: rgba(239,68,68,.14); }
  .actions { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
  button, .btn {
    background: var(--panel-2); color: var(--text); border: 1px solid var(--border);
    padding: 7px 13px; border-radius: 8px; font-size: 0.86rem; font-weight: 500;
    cursor: pointer; display: inline-flex; align-items: center; gap: 6px;
  }
  button:hover, .btn:hover { background: #283042; text-decoration: none; }
  button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
  button.primary:hover { background: #2563eb; }
  button.warn { background: rgba(245,158,11,.15); border-color: rgba(245,158,11,.55); color: #fbbf24; }
  button.warn:hover { background: rgba(245,158,11,.25); }
  button.danger { background: #dc2626; border-color: #ef4444; color: #fff; font-weight: 700; }
  button.danger:hover { background: #b91c1c; }
  button:disabled { opacity: 0.55; cursor: wait; }
  .printer-controls {
    display: flex; flex-wrap: wrap; gap: 8px; margin-top: 14px;
    padding-top: 12px; border-top: 1px solid var(--border); align-items: center;
  }
  .printer-controls .spacer { flex: 1; }

  .top-grid {
    display: grid; grid-template-columns: 1.25fr 1fr; gap: 16px; margin-bottom: 22px;
  }
  @media (max-width: 860px) { .top-grid { grid-template-columns: 1fr; } }
  .panel {
    background: var(--panel); border: 1px solid var(--border);
    border-radius: 12px; padding: 16px;
  }
  .stats-grid {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(135px, 1fr));
    gap: 10px; margin-top: 12px;
  }
  .stat {
    background: var(--panel-2); border-radius: 8px; padding: 10px 12px;
  }
  .stat .label { font-size: 0.74rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }
  .stat .val { font-size: 1.02rem; font-weight: 600; margin-top: 2px; word-break: break-word; }
  .progress-bar {
    height: 8px; background: var(--panel-2); border-radius: 999px;
    overflow: hidden; margin-top: 10px;
  }
  .progress-fill { height: 100%; background: var(--accent); width: 0%; transition: width .3s ease; }
  .live-cam-wrap {
    position: relative; background: #090b10; border-radius: 8px; overflow: hidden;
    aspect-ratio: 4 / 3; display: flex; align-items: center; justify-content: center;
  }
  .live-cam-wrap img { width: 100%; height: 100%; object-fit: contain; display: block; }
  .cam-meta {
    display: flex; justify-content: space-between; align-items: center;
    font-size: 0.8rem; color: var(--muted); margin-top: 8px;
  }

  .toolbar {
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
    gap: 10px; margin-bottom: 14px;
  }
  .filters { display: flex; gap: 8px; flex-wrap: wrap; }
  .filters button.active { background: var(--accent); border-color: var(--accent); color: #fff; }
  .cards {
    display: grid; grid-template-columns: repeat(auto-fill, minmax(285px, 1fr)); gap: 14px;
  }
  .card {
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
    overflow: hidden; cursor: pointer; transition: transform .12s ease, border-color .12s ease;
    display: flex; flex-direction: column;
  }
  .card:hover { transform: translateY(-2px); border-color: #475569; }
  .card.status-failed, .card.status-error { border-color: rgba(239,68,68,.55); }
  .card.status-warning { border-color: rgba(245,158,11,.5); }
  .thumb {
    width: 100%; aspect-ratio: 4 / 3; object-fit: cover; background: #090b10; display: block;
  }
  .card-body { padding: 12px; display: flex; flex-direction: column; gap: 6px; flex: 1; }
  .card-top { display: flex; justify-content: space-between; align-items: center; gap: 6px; }
  .ts { font-size: 0.78rem; color: var(--muted); }
  .summary { font-size: 0.9rem; color: var(--text); }
  .meta-line { font-size: 0.78rem; color: var(--muted); display: flex; flex-wrap: wrap; gap: 8px; margin-top: auto; padding-top: 4px; }
  .empty {
    text-align: center; padding: 48px 20px; color: var(--muted);
    background: var(--panel); border: 1px dashed var(--border); border-radius: 12px;
  }

  .modal-backdrop {
    position: fixed; inset: 0; background: rgba(0,0,0,.78);
    display: none; align-items: center; justify-content: center; padding: 20px; z-index: 50;
  }
  .modal-backdrop.open { display: flex; }
  .modal {
    background: var(--panel); border: 1px solid var(--border); border-radius: 14px;
    max-width: 1040px; width: 100%; max-height: 92vh; overflow-y: auto; padding: 18px;
  }
  .modal-head { display: flex; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 14px; }
  .img-compare { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 12px; margin-bottom: 14px; }
  .img-box { background: #090b10; border: 1px solid var(--border); border-radius: 10px; overflow: hidden; }
  .img-box figcaption { padding: 6px 10px; font-size: 0.8rem; color: var(--muted); background: var(--panel-2); }
  .img-box img { width: 100%; display: block; }
  pre {
    background: #0b0e14; border: 1px solid var(--border); border-radius: 8px;
    padding: 12px; overflow-x: auto; font-size: 0.82rem; color: #cbd5e1; margin: 8px 0 0;
  }
  .toast {
    position: fixed; bottom: 18px; right: 18px; background: var(--panel-2);
    border: 1px solid var(--border); padding: 10px 14px; border-radius: 10px;
    font-size: 0.86rem; display: none; z-index: 60; max-width: 380px;
  }
  .toast.show { display: block; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="title-group">
      <h1 id="printerName">3D Printer Monitor</h1>
      <span id="stateBadge" class="badge">Loading…</span>
    </div>
    <div class="actions">
      <button id="checkNowBtn" class="primary" onclick="runCheckNow()">Run Vision Check Now</button>
      <a id="fluiddLink" class="btn" href="#" target="_blank" rel="noopener">Open Mainsail</a>
      <button id="autoBtn" onclick="toggleAuto()">Auto-refresh: ON</button>
    </div>
  </header>

  <section class="top-grid">
    <div class="panel">
      <div style="display:flex;justify-content:space-between;align-items:baseline;gap:10px;flex-wrap:wrap;">
        <div>
          <div style="font-size:0.76rem;color:var(--muted);text-transform:uppercase;">Active File</div>
          <div id="activeFile" style="font-size:1.05rem;font-weight:600;word-break:break-all;">—</div>
        </div>
        <div id="progressText" style="font-size:1.25rem;font-weight:700;">0%</div>
      </div>
      <div class="progress-bar"><div id="progressFill" class="progress-fill"></div></div>
      <div class="stats-grid">
        <div class="stat"><div class="label">Nozzle</div><div id="nozzleTemp" class="val">—</div></div>
        <div class="stat"><div class="label">Bed</div><div id="bedTemp" class="val">—</div></div>
        <div class="stat"><div class="label">Elapsed</div><div id="elapsed" class="val">—</div></div>
        <div class="stat"><div class="label">Z / Layer</div><div id="zLayer" class="val">—</div></div>
        <div class="stat"><div class="label">Failure Strikes</div><div id="strikes" class="val">0 / 2</div></div>
        <div class="stat"><div class="label">Vision Model</div><div id="modelName" class="val">—</div></div>
      </div>
      <div class="printer-controls">
        <button id="pauseBtn" class="warn" onclick="printerAction('pause')">Pause Print</button>
        <button id="resumeBtn" class="primary" style="display:none;" onclick="printerAction('resume')">Resume Print</button>
        <button id="cancelBtn" onclick="printerAction('cancel')">Cancel Print</button>
        <span class="spacer"></span>
        <button id="estopBtn" class="danger" onclick="printerAction('emergency-stop')">EMERGENCY STOP</button>
      </div>
    </div>

    <div class="panel">
      <div class="live-cam-wrap">
        <img id="liveCam" alt="Live camera snapshot" />
        <span id="liveCamPlaceholder" style="color:var(--muted);font-size:0.86rem;">Loading camera…</span>
      </div>
      <div class="cam-meta">
        <span>Live camera proxy</span>
        <span id="camUpdated">—</span>
      </div>
    </div>
  </section>

  <div class="toolbar">
    <div class="filters">
      <button class="active" data-filter="all" onclick="setFilter('all')">All</button>
      <button data-filter="ok" onclick="setFilter('ok')">OK</button>
      <button data-filter="warning" onclick="setFilter('warning')">Warning</button>
      <button data-filter="failed" onclick="setFilter('failed')">Failed</button>
      <button data-filter="alerts" onclick="setFilter('alerts')">Alerts Sent</button>
    </div>
    <div id="historyCount" style="font-size:0.84rem;color:var(--muted);">0 checks recorded</div>
  </div>

  <div id="cards" class="cards"></div>
</div>

<div id="modalBackdrop" class="modal-backdrop" onclick="closeModal(event)">
  <div class="modal" onclick="event.stopPropagation()">
    <div class="modal-head">
      <div>
        <span id="mBadge" class="badge"></span>
        <strong id="mTitle" style="margin-left:8px;font-size:1.05rem;"></strong>
        <div id="mSub" style="font-size:0.82rem;color:var(--muted);margin-top:4px;"></div>
      </div>
      <button onclick="closeModal()">Close</button>
    </div>
    <div id="mImages" class="img-compare"></div>
    <div id="mSummary" style="font-size:0.98rem;margin-bottom:10px;"></div>
    <div id="mStats" class="stats-grid" style="margin-bottom:12px;"></div>
    <div style="font-size:0.78rem;color:var(--muted);text-transform:uppercase;">Raw Model Output</div>
    <pre id="mRaw"></pre>
  </div>
</div>

<div id="toast" class="toast"></div>

<script>
let currentFilter = 'all';
let autoRefresh = true;
let entriesCache = [];
let refreshTimer = null;

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function showToast(msg) {
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.classList.add('show');
  setTimeout(() => t.classList.remove('show'), 4500);
}

function fmtTime(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  return isNaN(d) ? iso : d.toLocaleTimeString([], {hour:'2-digit', minute:'2-digit', second:'2-digit'}) + ' · ' + d.toLocaleDateString([], {month:'short', day:'numeric'});
}

function setFilter(f) {
  currentFilter = f;
  document.querySelectorAll('.filters button').forEach(b => b.classList.toggle('active', b.dataset.filter === f));
  renderCards();
}

function toggleAuto() {
  autoRefresh = !autoRefresh;
  document.getElementById('autoBtn').textContent = 'Auto-refresh: ' + (autoRefresh ? 'ON' : 'OFF');
}

async function fetchStatus() {
  try {
    const res = await fetch('/api/status');
    const s = await res.json();
    document.getElementById('printerName').textContent = s.printer_name || '3D Printer Monitor';
    document.getElementById('modelName').textContent = s.ollama_model || '—';
    const fluidd = document.getElementById('fluiddLink');
    if (s.fluidd_url) {
      fluidd.href = s.fluidd_url;
      fluidd.textContent = s.fluidd_url.includes(':4408') ? 'Open Fluidd' : s.fluidd_url.includes(':4409') ? 'Open Mainsail' : 'Open Printer UI';
      fluidd.style.display = 'inline-flex';
    } else {
      fluidd.style.display = 'none';
    }

    const badge = document.getElementById('stateBadge');
    const state = s.online ? (s.printer_state || 'standby') : 'offline';
    badge.textContent = state;
    badge.className = 'badge ' + state;

    document.getElementById('activeFile').textContent = s.filename || 'No active print';
    const pct = Math.round((s.progress || 0) * 100);
    document.getElementById('progressText').textContent = pct + '%';
    document.getElementById('progressFill').style.width = pct + '%';
    document.getElementById('nozzleTemp').textContent = s.nozzle_temp || '—';
    document.getElementById('bedTemp').textContent = s.bed_temp || '—';
    document.getElementById('elapsed').textContent = s.elapsed || '—';
    document.getElementById('zLayer').textContent = (s.z_pos != null ? s.z_pos + 'mm' : '—') + (s.layer ? ' · L' + s.layer : '');
    document.getElementById('strikes').textContent = (s.strikes || 0) + ' / ' + (s.strikes_required || 2);

    const isPrinting = state === 'printing';
    const isPaused = state === 'paused';
    document.getElementById('pauseBtn').style.display = isPaused ? 'none' : 'inline-flex';
    document.getElementById('pauseBtn').disabled = !isPrinting;
    document.getElementById('resumeBtn').style.display = isPaused ? 'inline-flex' : 'none';
    document.getElementById('cancelBtn').disabled = !(isPrinting || isPaused);
    document.getElementById('estopBtn').disabled = !s.online;
  } catch (err) {
    console.error('status error', err);
  }
}

function refreshLiveCam() {
  const img = document.getElementById('liveCam');
  const ph = document.getElementById('liveCamPlaceholder');
  const url = '/api/live-snapshot?t=' + Date.now();
  const probe = new Image();
  probe.onload = () => {
    img.src = url;
    img.style.display = 'block';
    ph.style.display = 'none';
    document.getElementById('camUpdated').textContent = 'Updated ' + new Date().toLocaleTimeString();
  };
  probe.onerror = () => {
    img.style.display = 'none';
    ph.style.display = 'block';
    ph.textContent = 'Camera unreachable (printer may be off)';
  };
  probe.src = url;
}

async function fetchHistory() {
  try {
    const res = await fetch('/api/history');
    const data = await res.json();
    entriesCache = data.entries || [];
    renderCards();
  } catch (err) {
    console.error('history error', err);
  }
}

function renderCards() {
  const container = document.getElementById('cards');
  const filtered = entriesCache.filter(e => {
    if (currentFilter === 'all') return true;
    if (currentFilter === 'alerts') return !!e.alert_sent;
    return e.status === currentFilter;
  });
  document.getElementById('historyCount').textContent = filtered.length + ' of ' + entriesCache.length + ' checks shown';

  if (!filtered.length) {
    container.innerHTML = '<div class="empty" style="grid-column:1/-1;">No matching vision checks recorded yet.<br/>Click <strong>Run Vision Check Now</strong> to test immediately, or wait for the next check while printing.</div>';
    return;
  }

  container.innerHTML = filtered.map((e, idx) => {
    const conf = e.confidence != null ? Math.round(e.confidence * 100) + '%' : '—';
    const dur = e.duration_ms ? (e.duration_ms / 1000).toFixed(1) + 's' : '';
    const imgTag = e.image
      ? `<img class="thumb" loading="lazy" src="/api/images/${encodeURIComponent(e.image)}" alt="Snapshot" />`
      : `<div class="thumb" style="display:flex;align-items:center;justify-content:center;color:var(--muted);">No image</div>`;
    const alertTag = e.alert_sent ? '<span class="badge failed" style="font-size:0.7rem;">ALERT SENT</span>' : '';
    const refTag = e.reference_image ? '<span>2-frame</span>' : '<span>1-frame</span>';
    return `
      <article class="card status-${esc(e.status)}" onclick="openModal('${esc(e.id)}')">
        ${imgTag}
        <div class="card-body">
          <div class="card-top">
            <span class="badge ${esc(e.status)}">${esc(e.status)}${e.failure_type && e.failure_type !== 'none' ? ' · ' + esc(e.failure_type) : ''}</span>
            ${alertTag}
          </div>
          <div class="ts">${esc(fmtTime(e.timestamp))} · ${esc(e.event)}</div>
          <div class="summary">${esc(e.summary)}</div>
          <div class="meta-line">
            <span>Conf ${esc(conf)}</span>
            ${dur ? `<span>${esc(dur)}</span>` : ''}
            <span>${Math.round((e.progress || 0) * 100)}%</span>
            ${refTag}
          </div>
        </div>
      </article>
    `;
  }).join('');
}

function openModal(id) {
  const e = entriesCache.find(x => x.id === id);
  if (!e) return;
  const b = document.getElementById('mBadge');
  b.textContent = e.status + (e.failure_type && e.failure_type !== 'none' ? ' · ' + e.failure_type : '');
  b.className = 'badge ' + e.status;
  document.getElementById('mTitle').textContent = e.filename || e.event;
  document.getElementById('mSub').textContent = fmtTime(e.timestamp) + ' · model=' + (e.model || '—') + (e.duration_ms ? ' · ' + (e.duration_ms/1000).toFixed(2) + 's' : '');

  const imgs = [];
  if (e.reference_image) {
    imgs.push(`<figure class="img-box" style="margin:0;"><figcaption>Image 1 · Reference (Earlier Healthy Frame)</figcaption><img src="/api/images/${encodeURIComponent(e.reference_image)}" /></figure>`);
  }
  if (e.image) {
    imgs.push(`<figure class="img-box" style="margin:0;"><figcaption>${e.reference_image ? 'Image 2 · ' : ''}Evaluated Snapshot</figcaption><img src="/api/images/${encodeURIComponent(e.image)}" /></figure>`);
  }
  document.getElementById('mImages').innerHTML = imgs.join('');
  document.getElementById('mSummary').textContent = e.summary || '';
  document.getElementById('mStats').innerHTML = [
    ['Confidence', Math.round((e.confidence || 0) * 100) + '%'],
    ['Progress', Math.round((e.progress || 0) * 100) + '% (' + (e.elapsed || '—') + ')'],
    ['Nozzle / Bed', (e.nozzle_temp || '—') + ' / ' + (e.bed_temp || '—')],
    ['Z / Layer', (e.z_pos != null ? e.z_pos + 'mm' : '—') + (e.layer ? ' · L' + e.layer : '')],
    ['Strikes', (e.strikes || 0) + ' / ' + (e.strikes_required || 2)],
    ['Alert Sent', e.alert_sent ? 'Yes (ntfy)' : 'No'],
  ].map(([k, v]) => `<div class="stat"><div class="label">${esc(k)}</div><div class="val">${esc(v)}</div></div>`).join('');

  let rawText = e.raw_response || JSON.stringify(e, null, 2);
  try { rawText = JSON.stringify(JSON.parse(rawText), null, 2); } catch (_) {}
  document.getElementById('mRaw').textContent = rawText;

  document.getElementById('modalBackdrop').classList.add('open');
}

function closeModal(ev) {
  if (!ev || ev.target.id === 'modalBackdrop') {
    document.getElementById('modalBackdrop').classList.remove('open');
  }
}
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeModal(); });

async function printerAction(action) {
  const prompts = {
    'pause': 'Pause the current print?',
    'resume': 'Resume the paused print?',
    'cancel': 'Cancel the current print? This cannot be resumed.',
    'emergency-stop': 'EMERGENCY STOP (M112)?\\n\\nThis immediately kills heaters and halts all motors. You will need to restart Klipper firmware afterward.',
  };
  if (!confirm(prompts[action] || ('Run ' + action + '?'))) return;
  try {
    const res = await fetch('/api/printer/' + action, { method: 'POST' });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
    showToast('Printer command sent: ' + action);
    setTimeout(() => { fetchStatus(); refreshLiveCam(); }, 1000);
  } catch (err) {
    showToast('Command failed: ' + err.message);
  }
}

async function runCheckNow() {
  const btn = document.getElementById('checkNowBtn');
  btn.disabled = true;
  btn.textContent = 'Analyzing with Ollama…';
  showToast('Capturing snapshot and running Ollama vision check…');
  try {
    const res = await fetch('/api/check-now', { method: 'POST' });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
    showToast(`Check complete: ${data.status} (${Math.round((data.confidence||0)*100)}%) — ${data.summary}`);
    await Promise.all([fetchStatus(), fetchHistory()]);
    refreshLiveCam();
  } catch (err) {
    showToast('Check failed: ' + err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = 'Run Vision Check Now';
  }
}

async function tick() {
  if (!autoRefresh) return;
  await Promise.all([fetchStatus(), fetchHistory()]);
  refreshLiveCam();
}

fetchStatus();
fetchHistory();
refreshLiveCam();
refreshTimer = setInterval(tick, 10000);
</script>
</body>
</html>
"""


class WebUIServer:
    """Background HTTP server serving the embedded dashboard and JSON/image API."""

    def __init__(
        self,
        host: str,
        port: int,
        history: CheckHistory,
        get_status_payload: Callable[[], dict[str, Any]],
        get_live_snapshot: Callable[[], bytes],
        trigger_manual_check: Callable[[], dict[str, Any]],
        printer_actions: dict[str, Callable[[], dict[str, Any]]] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.history = history
        self.get_status_payload = get_status_payload
        self.get_live_snapshot = get_live_snapshot
        self.trigger_manual_check = trigger_manual_check
        self.printer_actions = printer_actions or {}
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        handler_cls = self._make_handler()
        self._server = ThreadingHTTPServer((self.host, self.port), handler_cls)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="printer-monitor-webui",
            daemon=True,
        )
        self._thread.start()
        LOG.info("Web UI listening on http://%s:%d", self.host, self.port)

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                LOG.debug("webui %s - " + format, self.address_string(), *args)

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path

                if path in ("/", "/index.html"):
                    self._send_bytes(INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")
                    return

                if path == "/api/status":
                    self._send_json(owner.get_status_payload())
                    return

                if path == "/api/history":
                    qs = urllib.parse.parse_qs(parsed.query)
                    limit_raw = (qs.get("limit") or [""])[0]
                    status_filter = (qs.get("status") or [""])[0] or None
                    limit = int(limit_raw) if limit_raw.isdigit() else None
                    entries = owner.history.list_entries(limit=limit, status_filter=status_filter)
                    self._send_json({"entries": entries})
                    return

                if path.startswith("/api/images/"):
                    image_name = urllib.parse.unquote(path[len("/api/images/") :])
                    data = owner.history.get_image_bytes(image_name)
                    if data is None:
                        self._send_json({"error": "Image not found"}, status=HTTPStatus.NOT_FOUND)
                        return
                    self._send_bytes(
                        data,
                        "image/jpeg",
                        extra_headers={"Cache-Control": "public, max-age=86400"},
                    )
                    return

                if path == "/api/live-snapshot":
                    try:
                        jpeg = owner.get_live_snapshot()
                    except MoonrakerError as exc:
                        self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_GATEWAY)
                        return
                    self._send_bytes(
                        jpeg,
                        "image/jpeg",
                        extra_headers={"Cache-Control": "no-store"},
                    )
                    return

                self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

            def do_POST(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path == "/api/check-now":
                    try:
                        entry = owner.trigger_manual_check()
                    except (MoonrakerError, VisionError) as exc:
                        self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_GATEWAY)
                        return
                    except Exception as exc:  # pragma: no cover - defensive
                        LOG.exception("Manual vision check failed")
                        self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                        return
                    self._send_json(entry)
                    return

                if parsed.path.startswith("/api/printer/"):
                    action = parsed.path[len("/api/printer/") :]
                    fn = owner.printer_actions.get(action)
                    if fn is None:
                        self._send_json({"error": f"Unknown printer action: {action}"}, status=HTTPStatus.NOT_FOUND)
                        return
                    LOG.warning("Executing printer control action via Web UI: %s", action)
                    try:
                        result = fn()
                    except MoonrakerError as exc:
                        self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_GATEWAY)
                        return
                    self._send_json({"ok": True, "action": action, "moonraker": result})
                    return

                self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

            def _send_json(self, payload: dict[str, Any], status: HTTPStatus = HTTPStatus.OK) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self._send_bytes(
                    raw,
                    "application/json; charset=utf-8",
                    status=status,
                    extra_headers={"Cache-Control": "no-store"},
                )

            def _send_bytes(
                self,
                data: bytes,
                content_type: str,
                *,
                status: HTTPStatus = HTTPStatus.OK,
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                self.send_response(int(status))
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

        return Handler
