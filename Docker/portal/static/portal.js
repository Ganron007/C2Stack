/* ==========================================================================
   C2Stack Flight Control — Interactive Visualizer & Controller Engine
   ========================================================================== */

function esc(str) {
  if (str === null || str === undefined) return '';
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

// Transparently attach X-API-Key if stored in session or local storage
const _rawFetch = window.fetch;
window.fetch = async function(input, init) {
  init = init || {};
  let key = sessionStorage.getItem('c2stack_api_key') || localStorage.getItem('c2stack_api_key');
  const requestUrl = typeof input === 'string' ? input : (input && input.url ? input.url : '');
  let sameOriginApi = false;
  try {
    const resolved = new URL(requestUrl, window.location.href);
    sameOriginApi = resolved.origin === window.location.origin &&
      (resolved.pathname === '/api' || resolved.pathname.startsWith('/api/'));
  } catch (err) {
    sameOriginApi = false;
  }

  function attachKey(headers, token) {
    if (typeof Headers !== 'undefined' && headers instanceof Headers) {
      if (!headers.has('X-API-Key')) headers.set('X-API-Key', token);
      return headers;
    } else if (Array.isArray(headers)) {
      headers.push(['X-API-Key', token]);
      return headers;
    } else {
      return Object.assign({}, headers, { 'X-API-Key': token });
    }
  }

  if (key && sameOriginApi) {
    init.headers = attachKey(init.headers, key);
  }

  const res = await _rawFetch.call(this, input, init);
  if (res.status === 401 && sameOriginApi && typeof window.prompt === 'function') {
    const entered = window.prompt('Operator API Key required for C2Stack control plane:');
    if (entered) {
      key = entered.trim();
      sessionStorage.setItem('c2stack_api_key', key);
      init.headers = attachKey(init.headers, key);
      return _rawFetch.call(this, input, init);
    }
  }
  return res;
};

let _statusRefresh = null;

async function authenticatedDownload(url, fallbackFilename) {
  try {
    const res = await fetch(url);
    if (!res.ok) {
      let detail = 'HTTP ' + res.status;
      try {
        const data = await res.json();
        if (data && data.detail) detail = data.detail;
      } catch (err) { /* error body was not JSON */ }
      throw new Error(detail);
    }
    const blob = await res.blob();
    let filename = fallbackFilename || 'download.bin';
    const disposition = res.headers && typeof res.headers.get === 'function'
      ? res.headers.get('Content-Disposition') : null;
    if (disposition) {
      const match = /filename\*?=(?:UTF-8''|")?([^";]+)/i.exec(disposition);
      if (match && match[1]) filename = decodeURIComponent(match[1].replace(/"/g, ''));
    }
    const objectUrl = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = objectUrl;
    link.download = filename;
    if (document.body && document.body.appendChild) {
      document.body.appendChild(link);
    }
    if (typeof link.click === 'function') link.click();
    if (document.body && document.body.removeChild) {
      document.body.removeChild(link);
    }
    setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
  } catch (err) {
    alert('Download failed: ' + err.message);
  }
}

document.addEventListener('DOMContentLoaded', () => {
  initTabs();
  initStatusHUD();
  initRedirectorVisualizer();
  initDnsDissector();
  initPayloadStudio();
  initFleetRadar();
  initOpsConsole();
  initLabConfig();
});

// ==========================================================================
// 1. Navigation Tabs
// ==========================================================================
function initTabs() {
  const tabBtns = document.querySelectorAll('.tab-btn');
  const tabPanes = document.querySelectorAll('.tab-pane');

  tabBtns.forEach(btn => {
    btn.addEventListener('click', () => {
      const targetTab = btn.getAttribute('data-tab');
      tabBtns.forEach(b => b.classList.remove('active'));
      tabPanes.forEach(p => p.classList.remove('active'));

      btn.classList.add('active');
      const pane = document.getElementById(targetTab);
      if (pane) pane.classList.add('active');
      // Opening the Operations Console should show live sessions without
      // the operator having to press Refresh (the query polls every backend).
      if (targetTab === 'tab-ops' && typeof opsRefresh === 'function') opsRefresh();
      if (targetTab === 'tab-ops' && typeof artifactRefresh === 'function') artifactRefresh();
      if (targetTab === 'tab-dns' && typeof dnsLiveRefresh === 'function') dnsLiveRefresh();
    });
  });
}

// ==========================================================================
// 2. Tab 1: Stack Controller & Health HUD
// ==========================================================================
async function initStatusHUD() {
  const grid = document.getElementById('service-grid');
  const refreshBtn = document.getElementById('refresh-status-btn');
  const syncBtn = document.getElementById('sync-docker-status-btn');

  async function fetchStatus() {
    try {
      const res = await fetch('/api/status');
      const data = await res.json();
      renderServiceGrid(data.services);

      // Update header pills
      const edgePortEl = document.getElementById('edge-port');
      const headerValEl = document.getElementById('header-val');
      if (edgePortEl && data.redirector_http_port) {
        edgePortEl.textContent = `Port ${data.redirector_http_port}`;
      }
      if (headerValEl && data.c2_header) {
        headerValEl.textContent = data.c2_header;
      }
      // Footer host target must follow the env, not a baked-in example IP.
      const victimEl = document.getElementById('footer-victim-ip');
      if (victimEl && data.victim_redirector_ip) {
        victimEl.textContent = data.victim_redirector_ip;
      }
    } catch (err) {
      grid.innerHTML = `<div class="card" style="color:var(--crimson-glow);">Failed to connect to portal API backend: ${esc(err.message)}</div>`;
    }
  }

  function renderServiceGrid(services) {
    grid.innerHTML = '';
    for (const [key, svc] of Object.entries(services)) {
      const card = document.createElement('div');
      card.className = 'service-card';

      const isRunning = svc.state === 'running';
      const statusClass = isRunning ? 'running' : 'stopped';
      const statusText = isRunning ? '● RUNNING' : '○ STOPPED';

      let portSummary = [];
      for (const [pname, pval] of Object.entries(svc.ports || {})) {
        if (typeof pval === 'number' || typeof pval === 'string') {
          portSummary.push(`<div class="service-meta-item"><span class="service-meta-label">${esc(pname.toUpperCase())}</span><span>${esc(pval)}</span></div>`);
        }
      }

      card.innerHTML = `
        <div class="service-head">
          <div>
            <div class="service-name">${esc(svc.name)}</div>
            <div class="service-role">${esc(svc.role)}</div>
          </div>
          <span class="status-badge ${statusClass}">${statusText}</span>
        </div>
        <div class="service-meta">
          ${portSummary.join('')}
          ${svc.uri_prefix ? `<div class="service-meta-item"><span class="service-meta-label">PREFIX</span><span>${esc(svc.uri_prefix)}</span></div>` : ''}
          <div class="service-meta-item"><span class="service-meta-label">CONTAINER</span><span>${svc.container ? esc(svc.container.id) : 'standalone'}</span></div>
        </div>
        <div class="service-actions">
          <button class="btn btn-sm btn-secondary" data-action="logs" data-service="${esc(key)}">📄 View Logs</button>
          <button class="btn btn-sm btn-secondary" data-action="restart" data-service="${esc(key)}">↻ Restart</button>
        </div>
      `;
      card.querySelector('[data-action="logs"]').addEventListener('click', () => viewContainerLogs(key));
      card.querySelector('[data-action="restart"]').addEventListener('click', () => restartContainer(key));
      grid.appendChild(card);
    }
  }

  _statusRefresh = fetchStatus;
  if (refreshBtn) refreshBtn.addEventListener('click', fetchStatus);
  if (syncBtn) syncBtn.addEventListener('click', fetchStatus);
  fetchStatus();
}

window.viewContainerLogs = async function(serviceName) {
  const logTitle = document.getElementById('log-service-title');
  const logBody = document.getElementById('service-logs');
  logTitle.textContent = `Active Service Logs [${serviceName}]`;
  logBody.textContent = 'Streaming logs from container socket...';

  try {
    const res = await fetch(`/api/containers/${serviceName}/logs?tail=80`);
    const data = await res.json();
    logBody.textContent = data.logs || 'No recent logs.';
  } catch (err) {
    logBody.textContent = `Error fetching logs: ${err.message}`;
  }
};

window.restartContainer = async function(serviceName) {
  try {
    const res = await fetch(`/api/containers/${serviceName}/action?action=restart`, { method: 'POST' });
    let data = {};
    try { data = await res.json(); } catch (err) { data = {}; }
    if (!res.ok || data.status !== 'ok') {
      const detail = data.detail || data.status || res.statusText || ('HTTP ' + res.status);
      alert(`Failed to restart ${serviceName}: ${detail}`);
      return;
    }
    alert(`Restart command sent to ${serviceName}:\n${data.status || 'ok'}`);
    if (typeof _statusRefresh === 'function') await _statusRefresh();
  } catch (err) {
    alert(`Failed to trigger restart: ${err.message}`);
  }
};

// ==========================================================================
// 3. Tab 2: OPSEC Redirector Visualizer
// ==========================================================================
function initRedirectorVisualizer() {
  const pathInput = document.getElementById('sim-path');
  const headerKInput = document.getElementById('sim-header-k');
  const headerVInput = document.getElementById('sim-header-v');
  const testBtn = document.getElementById('btn-fire-test');
  const diagram = document.getElementById('flow-diagram');
  const backendDetail = document.getElementById('backend-route-detail');

  // Presets
  document.getElementById('preset-valid').addEventListener('click', () => {
    pathInput.value = '/gateway/v1/telemetry';
    headerKInput.value = 'X-Request-ID';
    headerVInput.value = 'cadre-c2';
    runTest('POST');
  });

  document.getElementById('preset-scanner').addEventListener('click', () => {
    pathInput.value = '/';
    headerKInput.value = 'User-Agent';
    headerVInput.value = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) ThreatHunter/1.0';
    runTest('GET');
  });

  document.getElementById('preset-mismatch').addEventListener('click', () => {
    pathInput.value = '/unknown/admin/login';
    headerKInput.value = 'X-Request-ID';
    headerVInput.value = 'cadre-c2';
    runTest('POST');
  });

  async function runTest(method = 'POST') {
    diagram.innerHTML = '<div style="color:var(--text-muted);font-family:var(--font-mono);padding:20px;">Analyzing packet route...</div>';

    const headers = {};
    if (headerKInput.value.trim()) {
      headers[headerKInput.value.trim()] = headerVInput.value.trim();
    }

    try {
      // Real probe: an actual HTTP request through Apache, reporting the real
      // status/byte count and whether the decoy came back. The previous
      // endpoint only simulated the flow and never contacted Apache, so it
      // could "prove" a route was live while it was down.
      const res = await fetch('/api/ops/probe', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          url_path: pathInput.value.trim(),
          headers: headers,
          method: method,
        })
      });
      let data = {};
      try { data = await res.json(); } catch (err) { data = {}; }
      if (!res.ok) {
        renderTrace(opsProbeToTrace({
          ok: false,
          verdict: 'unreachable',
          url: pathInput.value.trim(),
          method: method,
          status: res.status,
          error: (data && data.detail) || ('HTTP ' + res.status),
        }), diagram, backendDetail);
        return;
      }
      data.method = method;
      renderTrace(opsProbeToTrace(data), diagram, backendDetail);
    } catch (err) {
      diagram.innerHTML = `<div style="color:var(--crimson-glow);">Simulation error: ${esc(err.message)}</div>`;
    }
  }

  if (testBtn) testBtn.addEventListener('click', () => runTest('POST'));
  runTest();
}

function renderTrace(data, diagram, backendDetail) {
  diagram.innerHTML = '';
  const trace = data.trace || [];

  trace.forEach((step, idx) => {
    const nodeEl = document.createElement('div');
    const isShielded = step.status === 'shield_divert' || step.status === 'decoy_served';
    const isVerified = step.status === 'header_verified' || step.status === 'c2_forwarded';

    nodeEl.className = `flow-node ${isVerified ? 'active' : ''} ${isShielded ? 'shielded' : ''}`;
    nodeEl.innerHTML = `
      <div class="flow-node-step">Step ${esc(step.step)}</div>
      <div class="flow-node-title">${esc(step.title)}</div>
      <div class="flow-node-desc">${esc(step.detail)}</div>
    `;
    diagram.appendChild(nodeEl);

    if (idx < trace.length - 1) {
      const arrow = document.createElement('div');
      arrow.className = 'flow-arrow';
      arrow.textContent = '➔';
      diagram.appendChild(arrow);
    }
  });

  const probe = data.probe || {};
  const target = probe.url ? ` Target: <code>${esc(probe.url)}</code>.` : '';
  if (probe.ok === false || probe.verdict === 'unreachable') {
    backendDetail.innerHTML = `<span style="color:var(--crimson-glow);">[PROBE FAILED]</span> ${esc(probe.error || 'Redirector did not respond')}.${target}`;
  } else if (probe.verdict === 'decoy') {
    backendDetail.innerHTML = `<span style="color:var(--crimson-glow);">[DIVERTED TO DECOY]</span> The redirector returned the decoy page (HTTP <strong>${esc(probe.status)}</strong>, ${esc(probe.bytes)} bytes). The request was not forwarded to a C2 backend.`;
  } else if (probe.verdict === 'backend_down') {
    backendDetail.innerHTML = `<span style="color:var(--crimson-glow);">[BACKEND DOWN]</span> The route matched but the backend refused the connection (HTTP <strong>${esc(probe.status)}</strong>).${target}`;
  } else if (probe.verdict === 'backend') {
    backendDetail.innerHTML = `<span style="color:var(--green-glow);">[FORWARDED TO C2]</span> The redirector reached a C2 backend (HTTP <strong>${esc(probe.status)}</strong>, ${esc(probe.bytes)} bytes).${target}`;
  } else {
    backendDetail.innerHTML = `<span style="color:var(--crimson-glow);">[UNKNOWN PROBE RESULT]</span> Verdict: <code>${esc(probe.verdict || 'unknown')}</code>.`;
  }
}

// ==========================================================================
// 4. Tab 3: DNS Covert Dissector
// ==========================================================================
let dnsLiveEvents = [];
let dnsLiveSince = null;
let dnsLiveTimer = null;
const dnsLiveSeen = new Set();
const DNS_FRAME_LABELS = {
  uk: 'KEX upload',
  uc: 'Check-in upload',
  ue: 'Upload end',
  g: 'Response poll',
};
const DNS_STATUS_CLASSES = {
  dispatched: 'running',
  response: 'running',
  buffered: 'warn',
  pending: 'warn',
  replay: 'warn',
  incomplete: 'warn',
  dispatch_error: 'warn',
  too_large: 'warn',
  rejected: 'stopped',
  crypto_reject: 'stopped',
  err: 'stopped',
};

function dnsLiveEventKey(ev) {
  return [ev.ts, ev.marker, ev.msgid, ev.seq, ev.chunks, ev.status].join('|');
}

function dnsRenderLiveFrames() {
  const tbody = document.getElementById('dns-live-tbody');
  const status = document.getElementById('dns-live-status');
  if (!tbody || !status) return;
  if (!dnsLiveEvents.length) {
    tbody.innerHTML = '<tr><td colspan="6" class="empty-row">' +
      'No live DNS frames observed yet.</td></tr>';
    status.textContent = 'No live DNS frames observed yet.';
    status.className = 'hint-inline';
    return;
  }
  tbody.innerHTML = dnsLiveEvents.slice().reverse().map(ev => {
    const marker = String(ev.marker || '?');
    const label = DNS_FRAME_LABELS[marker] || marker;
    const cls = DNS_STATUS_CLASSES[ev.status] || 'stopped';
    const detail = [
      ev.seq !== null && ev.seq !== undefined ? 'seq ' + ev.seq : '',
      ev.chunk_len !== null && ev.chunk_len !== undefined ? ev.chunk_len + 'B' : '',
      ev.chunks !== null && ev.chunks !== undefined ? ev.chunks + ' chunk(s)' : '',
    ].filter(Boolean).join(' · ') || '-';
    return '<tr>' +
      '<td><code>' + esc(ev.ts || '-') + '</code></td>' +
      '<td><span class="status-badge running">' + esc(marker) + '</span> ' + esc(label) + '</td>' +
      '<td><code>' + esc(ev.msgid || '-') + '</code></td>' +
      '<td>' + esc(detail) + '</td>' +
      '<td><span class="status-badge ' + esc(cls) + '">' +
        esc(ev.status || 'unknown') + '</span></td>' +
      '<td><code>' + esc(ev.ip || '-') + '</code></td>' +
      '</tr>';
  }).join('');
  status.textContent = dnsLiveEvents.length + ' live DNS frame(s) shown' +
    (dnsLiveSince ? ' · cursor ' + dnsLiveSince : '');
  status.className = 'hint-inline';
}

async function dnsLiveRefresh() {
  const status = document.getElementById('dns-live-status');
  try {
    let url = '/api/ops/meridian/events?limit=100';
    if (dnsLiveSince) url += '&since=' + encodeURIComponent(dnsLiveSince);
    const res = await fetch(url);
    let data = {};
    try { data = await res.json(); } catch (err) { data = {}; }
    if (!res.ok) throw new Error((data && data.detail) || ('HTTP ' + res.status));
    const incoming = Array.isArray(data.events) ? data.events : [];
    incoming.forEach(ev => {
      if (!ev || typeof ev !== 'object') return;
      const key = dnsLiveEventKey(ev);
      if (dnsLiveSeen.has(key)) return;
      dnsLiveSeen.add(key);
      dnsLiveEvents.push(ev);
    });
    if (data.cursor) dnsLiveSince = data.cursor;
    dnsLiveEvents.sort((a, b) =>
      String(a.ts || '').localeCompare(String(b.ts || '')));
    if (dnsLiveEvents.length > 200) {
      dnsLiveEvents = dnsLiveEvents.slice(-200);
    }
    dnsRenderLiveFrames();
  } catch (err) {
    if (status) {
      status.textContent = 'Live DNS frames unavailable: ' + err.message;
      status.className = 'hint-inline err';
    }
  }
}

function initDnsDissector() {
  const payloadInput = document.getElementById('dns-payload-input');
  const sessionInput = document.getElementById('dns-session-input');
  const domainInput = document.getElementById('dns-domain-input');
  const btn = document.getElementById('btn-dissect-dns');

  const metricBytes = document.getElementById('metric-bytes');
  const metricB32 = document.getElementById('metric-b32');
  const metricPackets = document.getElementById('metric-packets');
  const metricCrypto = document.getElementById('metric-crypto');
  const tbody = document.getElementById('dns-packet-tbody');
  const eduList = document.getElementById('dns-edu-notes');

  async function runDissection() {
    try {
      const res = await fetch('/api/dns/dissect', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          payload_text: payloadInput.value.trim() || 'whoami /priv',
          session_id: sessionInput.value.trim() || 'A3F99B',
          domain_suffix: domainInput.value.trim() || 'c2.lab.local',
        })
      });
      const data = await res.json();
      renderDissection(data);
    } catch (err) {
      alert(`DNS Dissection error: ${err.message}`);
    }
  }

  function renderDissection(data) {
    metricBytes.textContent = `${data.byte_length} bytes`;
    metricB32.textContent = `${data.base32_length} chars`;
    metricPackets.textContent = `${data.total_packets} packet${data.total_packets > 1 ? 's' : ''}`;
    metricCrypto.textContent = 'X25519 + AES-GCM';

    tbody.innerHTML = '';
    data.packets.forEach(pkt => {
      const tr = document.createElement('tr');
      tr.innerHTML = `
        <td><span class="status-badge running">#${esc(pkt.sequence)}/${esc(pkt.total)}</span></td>
        <td><span class="query-fqdn">${esc(pkt.generated_query)}</span></td>
        <td>${esc(pkt.chunk_len)}B / 36B</td>
        <td><span style="color:var(--green-glow);">✓ Label Safe (&lt;63B)</span></td>
        <td><button class="btn btn-sm btn-secondary" data-copy-fqdn>📋 Copy FQDN</button></td>
      `;
      tr.querySelector('[data-copy-fqdn]').addEventListener('click', () =>
        navigator.clipboard.writeText(pkt.generated_query));
      tbody.appendChild(tr);
    });

    eduList.innerHTML = '';
    (data.educational_notes || []).forEach(note => {
      const li = document.createElement('li');
      li.textContent = note;
      eduList.appendChild(li);
    });
  }

  if (btn) btn.addEventListener('click', runDissection);
  runDissection();

  const liveRefresh = document.getElementById('dns-live-refresh');
  const liveAuto = document.getElementById('dns-live-auto');
  if (liveRefresh) liveRefresh.addEventListener('click', dnsLiveRefresh);
  if (liveAuto) {
    liveAuto.addEventListener('change', e => {
      if (dnsLiveTimer) { clearInterval(dnsLiveTimer); dnsLiveTimer = null; }
      if (e.target.checked) dnsLiveTimer = setInterval(dnsLiveRefresh, 3000);
    });
  }
  dnsLiveRefresh();
}

// ==========================================================================
// 5. Tab 4: Payload Studio
// ==========================================================================
async function initPayloadStudio() {
  const fwButtons = document.querySelectorAll('.fw-nav-btn');
  const fwName = document.getElementById('fw-name');
  const fwDesc = document.getElementById('fw-desc');
  const stagersList = document.getElementById('stagers-list');
  const detectionBox = document.getElementById('detection-box');

  let payloadsData = {};
  try {
    const res = await fetch('/api/payloads');
    payloadsData = await res.json();
  } catch (err) {
    console.error('Failed to load payload studio templates', err);
  }

  function selectFramework(fwKey) {
    fwButtons.forEach(b => b.classList.remove('active'));
    const activeBtn = document.querySelector(`.fw-nav-btn[data-fw="${fwKey}"]`);
    if (activeBtn) activeBtn.classList.add('active');

    const profile = payloadsData[fwKey];
    if (!profile) return;

    fwName.textContent = profile.name;
    fwDesc.textContent = profile.description;

    stagersList.innerHTML = '';
    for (const [stitle, scode] of Object.entries(profile.stagers || {})) {
      const scard = document.createElement('div');
      scard.className = 'stager-card';
      scard.innerHTML = `
        <div class="stager-header">
          <span class="stager-title">${esc(stitle.replace('_', ' ').toUpperCase())}</span>
          <button class="btn btn-sm btn-secondary" data-copy-stager>📋 Copy One-Liner</button>
        </div>
        <div class="stager-code">${esc(scode)}</div>
      `;
      scard.querySelector('[data-copy-stager]').addEventListener('click', () =>
        navigator.clipboard.writeText(scode));
      stagersList.appendChild(scard);
    }

    const d = profile.detection || {};
    detectionBox.innerHTML = `
      <div><strong>Network Artifacts:</strong> <span style="color:var(--text-secondary);">${esc(d.network || 'Standard C2 protocol')}</span></div>
      <div><strong>Host Indicators:</strong> <span style="color:var(--text-secondary);">${esc(d.host || 'Process memory allocation')}</span></div>
      <div><strong>Key Security Events:</strong> ${(d.event_ids || []).map(e => `<span class="status-badge running" style="margin-right:6px;">${esc(e)}</span>`).join('')}</div>
    `;
  }

  fwButtons.forEach(btn => {
    btn.addEventListener('click', () => {
      selectFramework(btn.getAttribute('data-fw'));
    });
  });

  // Default to meridian
  selectFramework('meridian');
}

// ==========================================================================
// 6. Tab 5: Fleet Radar
// ==========================================================================
async function initFleetRadar() {
  const tbody = document.getElementById('fleet-tbody');
  if (!tbody) return;

  async function fetchFleet() {
    try {
      // /api/ops/sessions queries every framework readable headlessly and
      // reports each backend's status separately.
      const res = await fetch('/api/ops/sessions');
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const data = await res.json();
      const down = Object.entries(data.backends || {})
        .filter(([, v]) => !v.ok)
        .map(([k, v]) => k + ': ' + (v.error || 'unreachable'));
      tbody.innerHTML = '';
      if (!(data.sessions || []).length && !down.length) {
        tbody.innerHTML = '<tr><td colspan="7" class="empty-row">' +
          'All backends answered and none reported a live session.</td></tr>';
        return;
      }
      (data.sessions || []).forEach(sess => {
        const tr = document.createElement('tr');
        const isAlive = sess.is_alive === true;
        const unknown = sess.is_alive !== true && sess.is_alive !== false;
        const badge = unknown
          ? '<span class="status-badge warn" title="framework did not report liveness">UNKNOWN</span>'
          : isAlive
          ? '<span class="status-badge running">● ALIVE</span>'
          : '<span class="status-badge warn" title="no check-in within framework window">STALE</span>';
        const procText = [sess.process, sess.pid ? 'pid ' + sess.pid : ''].filter(Boolean).join(' / ') || '-';
        tr.innerHTML = `
          <td><code>${esc(sess.id)}</code></td>
          <td><strong style="color:var(--crimson-glow);">${esc(sess.backend ? sess.backend.toUpperCase() : '')}</strong></td>
          <td>${esc(sess.hostname || '-')}</td>
          <td><code>${esc(sess.username || '-')}</code></td>
          <td>${esc(sess.transport || '-')}</td>
          <td>${esc(procText)}</td>
          <td>${badge}</td>
        `;
        tbody.appendChild(tr);
      });

      // A backend that failed is rendered as a row rather than silently
      // omitted, so "no such backend" is never mistaken for "no agents".
      down.forEach(msg => {
        const tr = document.createElement('tr');
        tr.innerHTML = '<td colspan="7" style="color:var(--crimson-glow);">' +
          'backend unavailable - ' + esc(msg) + '</td>';
        tbody.appendChild(tr);
      });
    } catch (err) {
      tbody.innerHTML = `<tr><td colspan="7" style="color:var(--crimson-glow);">Error loading fleet sessions: ${esc(err.message)}</td></tr>`;
    }
  }

  fetchFleet();
}

/* ==========================================================================
   7. Tab 6: Operations Console - live sessions and real tasking
   --------------------------------------------------------------------------
   Every value rendered here comes from a live backend query. A backend that is
   unreachable is rendered as an explicit error on its own chip; it is never
   replaced with placeholder sessions, because an invented session list is
   indistinguishable from a real one at a glance.
   ========================================================================== */

// Native command syntax differs per framework. Feeding `whoami` to Adaptix or
// Havoc's dispatcher produces an "unknown command" error, so the presets are
// built from what each framework actually accepts.
const OPS_PRESETS = {
  meridian: ['whoami', 'ipconfig /all', 'net user', 'whoami > C:\\Users\\operator\\out.txt'],
  mythic:   ['whoami', 'ipconfig /all', 'net user', 'whoami > C:\\Users\\operator\\out.txt'],
  havoc:    ['whoami', 'shell whoami', 'powershell Get-Process', 'ls C:\\',
             'ps', 'cat C:\\Windows\\System32\\drivers\\etc\\hosts',
             'sleep 10', 'token list', 'net domain', 'config Sleep',
             'whoami > C:\\Users\\operator\\out.txt'],
  adaptix:  ['getuid', 'ls C:\\Users\\operator', 'ps list',
             'shell whoami', 'powershell whoami /priv',
             'shell whoami > C:\\Users\\operator\\out.txt'],
  // Sliver `execute` runs the binary directly with no shell: no `>`, `|`,
  // `&&`. `whoami /priv` passes /priv as an argument (harmless); shell
  // features need an explicit wrapper, hence the cmd.exe preset.
  sliver:   ['whoami', 'hostname', 'ipconfig',
             'cmd.exe "/c whoami > C:\\Users\\operator\\out.txt"'],
};

let opsSessions = [];
let opsSelected = null;
let opsTimer = null;

function opsSetOutput(text, cls) {
  const el = document.getElementById('ops-output');
  el.textContent = text;
  el.className = 'ops-output' + (cls ? ' ' + cls : '');
}

function opsRenderChips(backends) {
  const wrap = document.getElementById('backend-chips');
  wrap.innerHTML = '';
  const order = ['mythic', 'meridian', 'havoc', 'adaptix', 'sliver'];
  order.forEach(name => {
    const info = backends[name];
    const chip = document.createElement('div');
    if (!info) {
      chip.className = 'backend-chip down';
      chip.innerHTML = '<span class="dot"></span><span class="name">' +
        esc(name) + '</span><span class="detail">not reported</span>';
    } else if (info.ok) {
      chip.className = 'backend-chip ok';
      chip.innerHTML = '<span class="dot"></span><span class="name">' + esc(name) +
        '</span><span class="detail">' + (info.count || 0) + ' session(s)</span>';
    } else {
      chip.className = 'backend-chip down';
      chip.innerHTML = '<span class="dot"></span><span class="name">' + esc(name) +
        '</span><span class="detail" title="' + esc(info.error || '') +
        '">' + esc(info.error || 'unreachable') + '</span>';
    }
    wrap.appendChild(chip);
  });
}

function opsRenderSessions(sessions) {
  const tbody = document.getElementById('ops-tbody');
  document.getElementById('ops-count').textContent = sessions.length;
  tbody.innerHTML = '';
  if (!sessions.length) {
    tbody.innerHTML = '<tr><td colspan="5" class="empty-row">' +
      'No live sessions. Every backend answered, or reported its own error above.</td></tr>';
    return;
  }
  sessions.forEach(s => {
    const tr = document.createElement('tr');
    if (opsSelected && opsSelected.backend === s.backend &&
        String(opsSelected.id) === String(s.id)) {
      tr.className = 'selected';
    }
    // Meridian records no process name (only a pid), so fall back to the pid
    // rather than rendering a bare "?".
    const proc = [s.process, s.pid ? 'pid ' + s.pid : ''].filter(Boolean).join(' / ') || '—';
    // Stale sessions are kept by every teamserver for forensics, so mark them
    // instead of implying every listed agent is still checking in.
    const stale = s.is_alive === false;
    tr.className += stale ? ' stale' : '';
    tr.innerHTML =
      '<td><span class="fw-tag">' + esc((s.backend || '?').toUpperCase()) + '</span></td>' +
      '<td>' + esc(s.hostname || '?') + (s.transport ? ' <small>(' + esc(s.transport) + ')</small>' : '') + '</td>' +
      '<td><code>' + esc(s.username || '?') + '</code></td>' +
      '<td><code>' + esc(proc) + '</code>' +
      (stale ? ' <span class="status-badge warn" title="no check-in within the framework sleep window">STALE</span>' : '') + '</td>' +
      '<td><button class="btn btn-outline-success btn-sm">Select</button></td>';
    tr.querySelector('button').addEventListener('click', () => opsSelect(s, tr));
    tbody.appendChild(tr);
  });
}

function opsSelect(session, row) {
  opsSelected = session;
  document.querySelectorAll('#ops-tbody tr').forEach(r => r.classList.remove('selected'));
  if (row) row.classList.add('selected');

  const target = document.getElementById('ops-target');
  target.className = 'ops-target';
  target.innerHTML = '<span class="fw-tag">' + esc((session.backend || '').toUpperCase()) +
    '</span><strong>' + esc(session.hostname || '?') + '</strong> &middot; ' +
    esc(session.username || '?') +
    (session.process ? ' &middot; ' + esc(session.process) : '') +
    '<br><small>session id: ' + esc(session.id) + '</small>';

  // Presets are framework-specific; showing another framework's syntax would
  // just produce "unknown command" errors. The live catalogue
  // (/api/ops/catalogues) wins when loaded; the static list is the fallback.
  opsRenderPresets(session.backend);

  opsSetOutput('Session selected. Enter a command and press Execute.', '');
}

let opsCatalogues = null;
async function opsLoadCatalogues() {
  if (opsCatalogues) return opsCatalogues;
  try {
    const res = await fetch('/api/ops/catalogues');
    if (res.ok) opsCatalogues = await res.json();
  } catch (err) {
    opsCatalogues = null;
  }
  return opsCatalogues;
}

function opsRenderPresets(backend) {
  const presets = document.getElementById('ops-presets');
  presets.innerHTML = '';
  // Each preset is {cmd, label, title}: clicking fills cmd, hovering shows
  // the help text. Catalogue entries without examples (havoc) show the bare
  // command with its help as the tooltip.
  let items = (OPS_PRESETS[backend] || OPS_PRESETS.mythic).map(cmd => ({
    cmd: cmd, label: cmd, title: cmd,
  }));
  if (opsCatalogues && opsCatalogues[backend]) {
    const cat = opsCatalogues[backend];
    items = Object.entries(cat).map(([name, spec]) => ({
      cmd: spec.example || name,
      label: spec.example || name,
      title: (spec.example ? spec.example + '\n' : name + '\n') + spec.help,
    }));
  }
  items.forEach(({cmd, label, title}) => {
    const b = document.createElement('button');
    b.textContent = label.length > 42 ? label.slice(0, 42) + '…' : label;
    b.title = title;
    b.addEventListener('click', () => {
      document.getElementById('ops-command').value = cmd;
    });
    presets.appendChild(b);
  });
}

async function opsRefresh() {
  const btn = document.getElementById('ops-refresh');
  btn.disabled = true;
  btn.textContent = '… querying backends';
  try {
    const res = await fetch('/api/ops/sessions');
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const data = await res.json();
    opsSessions = data.sessions || [];
    opsRenderChips(data.backends || {});
    opsRenderSessions(opsSessions);
  } catch (err) {
    opsRenderChips({});
    opsSetOutput('Could not reach the portal API: ' + err.message, 'err');
  } finally {
    btn.disabled = false;
    btn.textContent = '↻ Refresh Sessions';
  }
}

async function opsRunTask() {
  if (!opsSelected) {
    opsSetOutput('Select a session first.', 'err');
    return;
  }
  const cmd = document.getElementById('ops-command').value.trim();
  if (!cmd) {
    opsSetOutput('Enter a command.', 'err');
    return;
  }
  const meta = document.getElementById('ops-output-meta');
  const runBtn = document.getElementById('ops-run');
  runBtn.disabled = true;
  meta.textContent = 'tasking…';
  // Capture the selection and the pre-queue task ids up front: the operator
  // can click another session mid-flight, and the poll must keep pointing at
  // the session the command was actually sent to.
  const sess = opsSelected;
  opsSetOutput('Sending to ' + sess.backend + ' (' + sess.id + ')…\n$ ' + cmd, 'busy');

  // Havoc `upload <remote-path>` needs the file bytes: attach the staged
  // file automatically when the command calls for it.
  let upload_data_b64 = null;
  if (sess.backend === 'havoc' && /^upload\s+\S/.test(cmd)) {
    if (!opsStagedFile) {
      opsSetOutput('Stage a file first (Payload Builds → Stage operator file).', 'err');
      runBtn.disabled = false;
      meta.textContent = '';
      return;
    }
    upload_data_b64 = opsStagedFile.b64;
  }
  // A stale session (listed by the teamserver but no longer checking in)
  // will silently swallow the task, so say so instead of letting the
  // operator wait on a result that can never arrive.
  if (sess.is_alive === false) {
    opsSetOutput('Session ' + sess.id + ' is marked STALE - no check-in within the framework sleep window.\n' +
      'Select a live session (non-dimmed row); tasking this one will queue with no reply.',
      'err');
    meta.textContent = 'stale session';
    runBtn.disabled = false;
    return;
  }
  try {
    const res = await fetch('/api/ops/task', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        backend: sess.backend,
        session_id: String(sess.id),
        command: cmd,
        wait: 25,
        upload_data_b64: upload_data_b64,
      }),
    });
    const data = await res.json();
    if (!res.ok) {
      opsSetOutput('Task failed: ' + (data.detail || res.statusText), 'err');
      meta.textContent = '';
      return;
    }
    opsShowResult(sess.backend, data);
    // Mythic: output never arrives inside /api/ops/task when the agent's
    // callback interval (10s + jitter) is longer than the wait, so keep
    // polling the response table for the task's real stdout.
    if (sess.backend === 'mythic') {
      const taskId = (data.result || {}).id || (data.result || {}).display_id;
      if (taskId && !(data.result || {}).output) {
        await opsPollMythic(taskId);
      }
    }
    // meridian + adaptix only QUEUE (their agents report on the next tick,
    // 10-30s), so /api/ops/task returns before any output exists. Poll the
    // results table for the NEW task id instead of leaving "queued".
    if (sess.backend === 'meridian' || sess.backend === 'adaptix') {
      const taskId = data.task_id || (data.result || {}).task_id ||
        (data.result || {}).queued;
      if (!taskId) {
        opsSetOutput('Task was accepted without a correlation ID; refusing to show unrelated output.', 'err');
        meta.textContent = 'missing task ID';
        return;
      }
      await opsPollResults(sess, cmd, String(taskId));
    }
  } catch (err) {
    opsSetOutput('Request failed: ' + err.message, 'err');
  } finally {
    runBtn.disabled = false;
    // Only reset the meta when the poll did not already report progress.
    if (!meta.textContent) meta.textContent = '';
  }
}

// Mythic keeps real stdout in the `response` table, reachable headlessly via
// /api/ops/results?backend=mythic&session_id=<task id> (the callback interval
// of 10s + jitter routinely outlasts the API wait).
async function opsPollMythic(taskId, attempts = 12) {
  const meta = document.getElementById('ops-output-meta');
  const out = document.getElementById('ops-output');
  for (let i = 0; i < attempts; i++) {
    await new Promise(r => setTimeout(r, 5000));
    meta.textContent = 'mythic task ' + taskId + ' · waiting for callback (' +
      ((i + 1) * 5) + 's)';
    try {
      const res = await fetch('/api/ops/results?backend=mythic&session_id=' +
        encodeURIComponent(taskId));
      if (!res.ok) return;
      const data = await res.json();
      const rows = (data.results || []).filter(r => String(r).trim());
      if (!rows.length) continue;
      out.className = 'ops-output';
      out.textContent = rows.join('\n');
      meta.textContent = 'mythic task ' + taskId + ' · output after ~' +
        ((i + 1) * 5) + 's';
      return;
    } catch (err) {
      return;
    }
  }
  meta.textContent = 'mythic task ' + taskId + ' · no output within ' +
    (attempts * 5) + 's';
}

// meridian/adaptix tasking is asynchronous: the agent answers on its next
// Poll the exact task id returned by the backend; no neighboring task can
// satisfy this request even if it completed later or shares the command text.
async function opsPollResults(sess, cmd, expectedTaskId, attempts = 12) {
  const meta = document.getElementById('ops-output-meta');
  const out = document.getElementById('ops-output');
  for (let i = 0; i < attempts; i++) {
    await new Promise(r => setTimeout(r, 5000));
    meta.textContent = sess.backend + ' · waiting for result (' + ((i + 1) * 5) + 's)';
    try {
      const url = '/api/ops/results?backend=' + encodeURIComponent(sess.backend) +
        '&session_id=' + encodeURIComponent(sess.id);
      const res = await fetch(url);
      if (!res.ok) return;
      const data = await res.json();
      const rows = (data.results || []).filter(r => {
        const id = r.a_task_id || r.task_id;
        return String(id || '') === expectedTaskId;
      });
      if (!rows.length) continue;
      const text = rows.slice(0, 3).map(r => {
        const body = ((r.a_text && r.a_text.trim()) || r.a_message || r.stdout || '').trim();
        const stderr = ((r.stderr_b64 && r.stderr_b64.trim()) || r.stderr || '').trim();
        const head = r.a_cmdline || r.module || 'task';
        const exit = r.exit_code != null ? '\n(exit ' + r.exit_code + ')' : '';
        let block = '$ ' + head;
        if (body) block += '\n' + body;
        if (stderr) block += '\n[stderr]\n' + stderr;
        if (!body && !stderr) block += '\n(no output)';
        return block + exit;
      }).join('\n\n');
      out.className = 'ops-output';
      out.textContent = text;
      meta.textContent = sess.backend + ' · result after ~' + ((i + 1) * 5) + 's';
      return;
    } catch (err) {
      return;
    }
  }
  meta.textContent = sess.backend + ' · no output within ' + (attempts * 5) +
    's (task queued; check the agent is still checking in)';
}

// Each backend returns task output in a different shape; normalise them so the
// console shows the command's actual stdout instead of a JSON envelope.
function opsShowResult(backend, data) {
  const meta = document.getElementById('ops-output-meta');
  let text = '';

  if (backend === 'havoc') {
    const r = data.result || {};
    const parts = [];
    if (r.output) parts.push(r.output);
    if ((r.errors || []).length) parts.push((r.errors || []).join('\n'));
    text = parts.length ? parts.join('\n') : '(no output returned)';
    meta.textContent = 'task ' + (r.task_id || '') + ' · ' + (r.raw_chunks || 0) + ' frames';
  } else if (backend === 'adaptix') {
    // Real output lives in a_message for most AxScript commands (getuid,
    // getsystem, disks, ...); a_text only carries stdout of stream commands
    // like shell/powershell. Show whichever is present, newest first.
    const tasks = (data.results || []).slice().reverse();
    const withOutput = tasks.filter(t => (t.a_message || t.a_text || '').trim());
    if (withOutput.length) {
      text = withOutput.slice(0, 3).map(t => {
        const body = (t.a_text && t.a_text.trim()) || t.a_message;
        return '$ ' + (t.a_cmdline || '') + '\n' + body;
      }).join('\n\n');
    } else {
      text = '(queued; polling for the completed task…)';
    }
    meta.textContent = (withOutput.length || 0) + ' with output / ' +
      tasks.length + ' task(s)';
  } else if (backend === 'mythic') {
    const r = data.result || {};
    // Output comes from the response table (task.stdout never carries it
    // in this stack). Falls back to the raw envelope while polling.
    text = r.output || '(task ' + (r.display_id || r.id || '') +
      ' queued; waiting for the agent callback…)';
    meta.textContent = 'task ' + (r.id || r.display_id || '');
  } else if (backend === 'meridian') {
    // meridian_exec only QUEUES the task and returns a task id; the stdout
    // lands in the results table a moment later.
    text = 'queued task ' + ((data.result && data.result.queued) || '') +
      '\nWaiting for the agent to report back…';
    meta.textContent = 'meridian (async)';
  } else if (backend === 'sliver') {
    const r = data.result || {};
    if (r.async && r.queued) {
      // Beacon task: queued, executes on next checkin. States poll at
      // /api/ops/sliver/tasks?beacon_id=… (result text stays console-only).
      text = 'Beacon task queued: ' + r.queued +
        '\nExecutes on next checkin (~60s). States: GET /api/ops/sliver/tasks?beacon_id=' +
        (r.session_id || '');
      meta.textContent = 'beacon ' + (r.session_id || '') + ' (async)';
    } else {
      text = r.output || (r.ok === false ? (r.raw || 'task failed') : '(no output returned)');
      meta.textContent = 'session ' + (r.session_id || '');
    }
  } else {
    text = JSON.stringify(data, null, 2);
  }
  opsSetOutput(text, text.startsWith('(no output') ? '' : '');
}

function sliverBuildArch(arch) {
  return arch === 'x86' ? '386' : 'amd64';
}

function havocBuildFormat(fmt) {
  const formats = {
    'Exe': 'Windows Exe',
    'Service Exe': 'Windows Service Exe',
    'DLL': 'Windows Dll',
    'Shellcode': 'Windows Shellcode',
  };
  return formats[fmt] || fmt || 'Windows Exe';
}

async function opsRunBuild() {
  const fw = document.getElementById('build-fw').value;
  const out = document.getElementById('build-output');
  const btn = document.getElementById('build-run');
  const arch = document.getElementById('build-arch').value;
  const fmt = document.getElementById('build-fmt').value;
  const sleep = document.getElementById('build-sleep').value;

  btn.disabled = true;
  const buildIntro = {
    havoc: 'Havoc compiles Demon payloads server-side; the first build can take '
      + '30-90s while the mingw cross-gcc runs.\n\n',
    sliver: 'Sliver compiles with garble (~40s warm, minutes cold).\n\n',
    mythic: 'Mythic/Apollo compiles server-side with dotnet (can take minutes).\n\n',
    adaptix: 'Adaptix compiles the beacon server-side with mingw g++.\n\n',
  }[fw] || 'Building payload server-side.\n\n';
  out.className = 'ops-output build-out busy';
  out.textContent = buildIntro + 'building…';

  try {
    if (fw === 'mythic') {
      await opsRunMythicBuild(out, btn);
      return;
    }
    let url, body;
    if (fw === 'adaptix') {
      url = '/api/ops/adaptix/agent';
      body = { agent: 'beacon', listener: 'cadre_http', arch: arch,
               format: fmt, sleep: sleep, jitter: 0 };
    } else if (fw === 'sliver') {
      url = '/api/ops/sliver/generate';
      // c2_url is omitted so the portal derives it from live labconfig
      // (victim IP + redirector port + configured Sliver prefix).
      body = { kind: 'session', target_os: 'windows',
               arch: sliverBuildArch(arch) };
    } else {
      url = '/api/ops/havoc/build';
      body = { arch: arch, format: havocBuildFormat(fmt) };
    }
    const res = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await res.json();
    if (!res.ok) {
      out.className = 'ops-output build-out err';
      out.textContent = 'Build failed: ' + (data.detail || res.statusText);
      return;
    }
    out.className = 'ops-output build-out';
    if (fw === 'sliver') {
      // 48 MB binaries stay server-side; the operator fetches with docker cp.
      out.textContent = 'Sliver ' + (data.kind || '') + ' implant built.\n' +
        'Container path: ' + (data.container_path || '') + '\n' +
        'Retrieve with: ' + (data.retrieve || '') + '\n\n' +
        (data.log || '');
      return;
    }
    const b64 = data.base64 || '';
    const head = (data.filename || 'payload') + ' — ' + (data.size || 0) + ' bytes\n';
    const link = b64
      ? 'Download: data:application/octet-stream;base64,' + b64.slice(0, 40) +
        '… (full payload below)\n\n'
      : '';
    const console_ = (data.console || []).join('\n');
    out.textContent = head + link +
      (b64 ? '\nbase64 payload (' + b64.length + ' chars):\n' + b64 : '') +
      (console_ ? '\n\nBuild log:\n' + console_ : '');
  } catch (err) {
    out.className = 'ops-output build-out err';
    out.textContent = 'Request failed: ' + err.message;
  } finally {
    btn.disabled = false;
  }
}

// Mythic/Apollo builds take minutes (dotnet), so submit returns a uuid
// immediately and the UI polls the phase, then offers the in-portal download.
async function opsRunMythicBuild(out, btn) {
  const output_type = document.getElementById('build-moutput').value;
  const debug = document.getElementById('build-mdebug').value === 'true';
  const keying = document.getElementById('build-mkeying').value.trim();
  const body = { output_type: output_type, debug: debug };
  if (keying) {
    const parts = keying.split(':');
    if (parts.length !== 2 || !parts[0] || !parts[1]) {
      out.className = 'ops-output build-out err';
      out.textContent = 'Keying must look like Hostname:WIN-TARGET or Domain:LAB.';
      btn.disabled = false;
      return;
    }
    body.enable_keying = true;
    body.keying_method = parts[0];
    body.keying_value = parts[1];
  }
  out.className = 'ops-output build-out busy';
  out.textContent = 'Submitting Apollo ' + output_type + ' build…';
  try {
    const sub = await fetch('/api/ops/mythic/build', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const sj = await sub.json();
    if (!sub.ok) {
      out.className = 'ops-output build-out err';
      out.textContent = 'Submit failed: ' + (sj.detail || sub.statusText);
      btn.disabled = false;
      return;
    }
    const uuid = sj.uuid;
    out.textContent = 'Build queued: ' + uuid + '\ndotnet takes minutes — polling…';
    for (let i = 0; i < 40; i++) {
      await new Promise(r => setTimeout(r, 15000));
      const st = await fetch('/api/ops/mythic/build/' + uuid);
      const sj2 = await st.json();
      if (!st.ok) {
        out.textContent = 'Status error: ' + (sj2.detail || st.statusText);
        break;
      }
      if (sj2.phase === 'success') {
        out.className = 'ops-output build-out';
        out.innerHTML = '';
        out.appendChild(document.createTextNode(
          'Apollo ' + output_type + ' built.\n'));
        const a = document.createElement('button');
        a.type = 'button';
        a.textContent = '⬇ Download payload (' + uuid + ')';
        a.className = 'btn btn-primary';
        a.addEventListener('click', () =>
          authenticatedDownload(sj2.download_url, 'apollo-' + uuid + '.bin'));
        out.appendChild(a);
        break;
      }
      if (sj2.phase === 'error') {
        out.className = 'ops-output build-out err';
        out.textContent = 'Build failed:\n' + (sj2.message || '') + '\n' +
          (sj2.stderr || '').slice(-1500);
        break;
      }
      out.textContent = 'Build ' + sj2.phase + '… (' + (i + 1) +
        '/40 polls)\n' + (sj2.message || '');
    }
  } catch (err) {
    out.className = 'ops-output build-out err';
    out.textContent = 'Request failed: ' + err.message;
  } finally {
    btn.disabled = false;
  }
}

let artifactData = null;

function artifactFormatSize(size) {
  const n = Number(size);
  if (!Number.isFinite(n) || n < 0) return '?';
  if (n < 1024) return n + ' B';
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
  return (n / (1024 * 1024)).toFixed(1) + ' MB';
}

function artifactRender(data) {
  const tbody = document.getElementById('artifact-tbody');
  const status = document.getElementById('artifact-status');
  const chips = document.getElementById('artifact-backends');
  if (!tbody || !status) return;
  if (!data || typeof data !== 'object') {
    status.textContent = 'Artifact listing unavailable.';
    status.className = 'hint-inline err';
    return;
  }
  const artifacts = Array.isArray(data.artifacts) ? data.artifacts : [];
  const backends = data.backends || {};
  const names = Object.keys(backends);
  if (chips) {
    chips.innerHTML = names.map(name => {
      const info = backends[name] || {};
      const cls = info.ok ? 'ok' : 'down';
      const detail = info.ok
        ? (info.count || 0) + ' artifact(s)'
        : (info.error || 'unreachable');
      return '<div class="backend-chip ' + cls + '">' +
        '<span class="dot"></span><span class="name">' +
        esc(name) + '</span><span class="detail" title="' +
        esc(detail) + '">' + esc(detail) + '</span></div>';
    }).join('');
  }
  const rows = artifacts.map(a => {
    const backend = String(a.backend || '?');
    const name = String(a.name || a.path || '(unnamed)');
    const path = String(a.path || '');
    const available = a.bytes_available === true && !!a.download_url;
    const badge = available
      ? '<span class="status-badge running">READY</span>'
      : '<span class="status-badge stopped">BYTES UNAVAILABLE</span>';
    const action = available
      ? '<button class="btn btn-sm btn-secondary" data-artifact-url="' +
        esc(a.download_url) + '" data-artifact-name="' +
        esc(name) + '">⬇ Download</button>'
      : '<span class="hint-inline">metadata only</span>';
    return '<tr>' +
      '<td><span class="fw-tag">' + esc(backend.toUpperCase()) + '</span></td>' +
      '<td><strong>' + esc(name) + '</strong>' +
        (path && path !== name
          ? '<br><small class="artifact-path">' + esc(path) + '</small>'
          : '') + '</td>' +
      '<td>' + esc(artifactFormatSize(a.size)) + '</td>' +
      '<td><code>' + esc(a.modified || '-') + '</code></td>' +
      '<td>' + badge + '</td><td>' + action + '</td>' +
      '</tr>';
  }).join('');
  const downRows = names.filter(name => !(backends[name] || {}).ok)
    .map(name => '<tr><td colspan="6" style="color:var(--crimson-glow);">' +
      esc(name) + ' unavailable - ' +
      esc((backends[name] || {}).error || 'unreachable') + '</td></tr>').join('');
  if (!rows && !downRows) {
    tbody.innerHTML = '<tr><td colspan="6" class="empty-row">' +
      'No downloaded artifacts found across Meridian, Havoc, or Mythic.</td></tr>';
  } else {
    tbody.innerHTML = rows + downRows;
    tbody.querySelectorAll('[data-artifact-url]').forEach(btn => {
      btn.addEventListener('click', () =>
        authenticatedDownload(
          btn.getAttribute('data-artifact-url'),
          btn.getAttribute('data-artifact-name') || 'artifact.bin'));
    });
  }
  const errorCount = names.filter(name => !(backends[name] || {}).ok).length;
  status.textContent = artifacts.length + ' artifact(s)' +
    (errorCount ? ' · ' + errorCount + ' backend unavailable' : '');
  status.className = 'hint-inline' + (errorCount ? ' warn' : '');
}

async function artifactRefresh() {
  const status = document.getElementById('artifact-status');
  if (status) {
    status.textContent = 'Loading artifacts…';
    status.className = 'hint-inline';
  }
  try {
    const res = await fetch('/api/ops/artifacts');
    let data = {};
    try { data = await res.json(); } catch (err) { data = {}; }
    if (!res.ok) throw new Error((data && data.detail) || ('HTTP ' + res.status));
    artifactData = data;
    artifactRender(data);
  } catch (err) {
    artifactData = null;
    if (status) {
      status.textContent = 'Artifacts unavailable: ' + err.message;
      status.className = 'hint-inline err';
    }
  }
}
window.artifactRefresh = artifactRefresh;

function initOpsConsole() {
  // Populate immediately - without this the table sits on its
  // "Loading live sessions." placeholder until the operator presses
  // Refresh (or ticks auto-refresh). The query takes a few seconds
  // because every backend is polled sequentially.
  opsRefresh();
  artifactRefresh();
  document.getElementById('artifact-refresh').addEventListener('click', artifactRefresh);
  // Load the tasking vocabularies in the background; preset buttons upgrade
  // to catalogue examples (with help text) once it arrives.
  opsLoadCatalogues().then(() => {
    if (opsSelected) opsRenderPresets(opsSelected.backend);
  });
  document.getElementById('ops-refresh').addEventListener('click', opsRefresh);
  document.getElementById('ops-run').addEventListener('click', opsRunTask);
  document.getElementById('build-run').addEventListener('click', opsRunBuild);
  document.getElementById('ops-command').addEventListener('keydown', e => {
    if (e.key === 'Enter') opsRunTask();
  });
  document.getElementById('ops-auto').addEventListener('change', e => {
    if (opsTimer) { clearInterval(opsTimer); opsTimer = null; }
    if (e.target.checked) opsTimer = setInterval(opsRefresh, 15000);
  });

  // Per-framework build forms share one row: only Mythic/Apollo hides the
  // arch/format/sleep row; Havoc needs arch+format but no sleep.
  document.getElementById('build-fw').addEventListener('change', e => {
    const fw = e.target.value;
    const hav = fw === 'havoc';
    const slv = fw === 'sliver';
    const myt = fw === 'mythic';
    document.getElementById('build-fmt-wrap').style.display =
      myt ? 'none' : '';
    const sleep = document.getElementById('build-sleep');
    document.getElementById('build-sleep-wrap').style.display =
      (hav || slv || myt) ? 'none' : '';
    if (hav) sleep.value = '';
    document.getElementById('build-arch-wrap').style.display =
      myt ? 'none' : '';
    for (const id of ['build-moutput-wrap', 'build-mdebug-wrap',
                      'build-mkeying-wrap']) {
      document.getElementById(id).style.display = myt ? '' : 'none';
    }
  });
  document.getElementById('stage-run').addEventListener('click', opsStageFile);
}

// ============================================================================
// Lab Configuration (tab-config)
// ============================================================================
// Every address, port, prefix and header the lab uses is editable here.
// This is the answer to "I need the portal to point at MY network": the
// settings live in the portal (overriding Docker/.env), so a new user
// configures the stack from the browser instead of editing files.
//
// The UI keeps the distinction the backend makes: portal-scope values apply
// immediately, stack-scope values are rendered into lab_render and then
// applied by restarting the named consumers. Host-published port changes need
// a Compose recreate, so the drift HUD reports that separately.
let cfgSnapshot = null;
let cfgDriftReport = null;
let cfgPendingRestartTargets = [];

const DRIFT_META = {
  in_sync: { label: 'In Sync', cls: 'running' },
  render_required: { label: 'Render Needed', cls: 'warn' },
  restart_required: { label: 'Restart Required', cls: 'warn' },
  recreate_required: { label: 'Recreate Required', cls: 'warn' },
  manual_sync_required: { label: 'Manual Seed Sync', cls: 'warn' },
  unknown: { label: 'Unknown', cls: 'stopped' },
};

function driftBadge(state) {
  const meta = DRIFT_META[state] || DRIFT_META.unknown;
  return '<span class="status-badge ' + esc(meta.cls) + '">' +
    esc(meta.label) + '</span>';
}

async function initLabConfig() {
  document.getElementById('config-save').addEventListener('click', cfgSave);
  document.getElementById('config-reload').addEventListener('click', () => {
    cfgRender();
    cfgStatus('Reloaded from the portal.', '');
  });
  document.getElementById('config-env').addEventListener('click', () => {
    authenticatedDownload('/api/config/env-file', 'c2stack-lab.env');
  });
  document.getElementById('config-apply').addEventListener('click', cfgApply);
  document.getElementById('config-show').addEventListener('click', cfgShowRendered);
  document.getElementById('config-drift-refresh').addEventListener('click', cfgLoadDrift);
  document.getElementById('config-restart').addEventListener('click', cfgRequestRestart);
  document.getElementById('config-restart-cancel').addEventListener('click', cfgCancelRestart);
  document.getElementById('config-restart-confirm').addEventListener('click', cfgConfirmRestart);
  cfgLoad();
  cfgLoadDrift();
}

async function cfgLoadDrift() {
  const summaryEl = document.getElementById('config-drift-summary');
  if (summaryEl) {
    summaryEl.textContent = 'Checking drift…';
    summaryEl.className = 'hint-inline';
  }
  try {
    const res = await fetch('/api/config/drift');
    if (!res.ok) throw new Error('HTTP ' + res.status);
    cfgDriftReport = await res.json();
  } catch (err) {
    cfgDriftReport = null;
    if (summaryEl) {
      summaryEl.textContent = 'Could not check drift: ' + err.message;
      summaryEl.className = 'hint-inline err';
    }
    cfgRenderDrift();
    return;
  }
  cfgRenderDrift();
}

function cfgRenderDrift() {
  const summaryEl = document.getElementById('config-drift-summary');
  const targetsEl = document.getElementById('config-drift-targets');
  const composeEl = document.getElementById('config-drift-compose');
  const seedEl = document.getElementById('config-drift-seed');
  const restartBtn = document.getElementById('config-restart');
  const restartStatus = document.getElementById('config-restart-status');
  if (!cfgDriftReport || !cfgDriftReport.ok) {
    if (!summaryEl.textContent || summaryEl.textContent.startsWith('Checking')) {
      summaryEl.textContent = 'Drift report unavailable.';
    }
    targetsEl.innerHTML = '';
    composeEl.innerHTML = '';
    seedEl.innerHTML = '';
    cfgPendingRestartTargets = [];
    restartBtn.disabled = true;
    return;
  }
  const data = cfgDriftReport;
  const targets = data.targets || {};
  const targetOrder = ['redirector', 'meridian', 'havoc'];
  const counts = data.summary || {};
  const parts = [];
  ['in_sync', 'render_required', 'restart_required', 'unknown'].forEach(key => {
    if (counts[key]) parts.push((DRIFT_META[key] || { label: key }).label + ': ' + counts[key]);
  });
  const composeRecreate = (data.compose && data.compose.recreate_required) || [];
  if (composeRecreate.length) parts.push('Compose recreate: ' + composeRecreate.length);
  summaryEl.textContent = parts.length ? parts.join(' · ') : 'No drift detected.';
  summaryEl.className = 'hint-inline' + (
    (data.restart_required_targets || []).length ||
    (data.render_required_targets || []).length ||
    composeRecreate.length ? ' warn' : '');

  targetsEl.innerHTML = targetOrder.map(key => {
    const info = targets[key];
    if (!info) return '';
    const changed = (info.changed_fields || []).map(esc).join(', ');
    return '<div class="drift-card">' +
      '<div class="drift-card-head"><strong>' + esc(key.toUpperCase()) + '</strong>' +
      driftBadge(info.state) + '</div>' +
      '<div class="drift-reason">' + esc(info.reason || '') + '</div>' +
      (changed ? '<div class="drift-fields">Changed: ' + changed + '</div>' : '') +
      '</div>';
  }).join('');

  const composeSettings = (data.compose && data.compose.settings) || {};
  const composeRows = Object.keys(composeSettings).map(key => {
    const info = composeSettings[key];
    const live = info.live === null || info.live === undefined ? '?' : info.live;
    return '<tr><td>' + esc(info.label || key) + '</td><td>' + esc(info.value) +
      '</td><td>' + esc(live) + '</td><td>' + driftBadge(info.state) +
      (info.reason ? '<div class="drift-reason">' + esc(info.reason) + '</div>' : '') +
      '</td></tr>';
  }).join('');
  composeEl.innerHTML = composeRows
    ? '<div class="drift-section"><h4>Published port mappings (Compose recreate)</h4>' +
      '<table class="drift-table"><thead><tr><th>Setting</th><th>Saved</th>' +
      '<th>Live</th><th>Status</th></tr></thead><tbody>' + composeRows +
      '</tbody></table></div>'
    : '';

  const seed = data.static_seed || {};
  seedEl.innerHTML = seed.state
    ? '<div class="drift-section"><h4>Mythic httpx static seed (manual)</h4>' +
      '<div class="drift-reason">' + driftBadge(seed.state) + ' ' +
      esc(seed.reason || '') +
      ((seed.changed_fields || []).length
        ? ' · Changed: ' + (seed.changed_fields || []).map(esc).join(', ') : '') +
      '</div></div>'
    : '';

  const renderNeeded = data.render_required_targets || [];
  cfgPendingRestartTargets = (data.restart_required_targets || [])
    .filter(name => Object.prototype.hasOwnProperty.call(targets, name));
  restartBtn.disabled = cfgPendingRestartTargets.length === 0;
  if (renderNeeded.length && !cfgPendingRestartTargets.length) {
    restartStatus.textContent = 'Render the stack first, then restart: ' + renderNeeded.join(', ');
    restartStatus.className = 'hint-inline warn';
  } else if (cfgPendingRestartTargets.length) {
    restartStatus.textContent = 'Confirmation required before restarting: ' +
      cfgPendingRestartTargets.join(', ');
    restartStatus.className = 'hint-inline warn';
  } else if (composeRecreate.length) {
    restartStatus.textContent = 'Host-port changes need a Compose recreate: ' +
      composeRecreate.join(', ');
    restartStatus.className = 'hint-inline warn';
  } else {
    restartStatus.textContent = 'No rendered consumers need a restart.';
    restartStatus.className = 'hint-inline';
  }
}

function cfgRequestRestart() {
  const modal = document.getElementById('config-restart-modal');
  const list = document.getElementById('config-restart-list');
  const status = document.getElementById('config-restart-status');
  const targets = cfgPendingRestartTargets.slice();
  if (!targets.length) {
    status.textContent = 'No restart-required rendered consumers.';
    status.className = 'hint-inline';
    return;
  }
  list.innerHTML = targets.map(name => '<li>' + esc(name) + '</li>').join('');
  modal.hidden = false;
  status.textContent = 'Explicit confirmation required before restarting: ' + targets.join(', ');
  status.className = 'hint-inline warn';
}

function cfgCancelRestart() {
  const modal = document.getElementById('config-restart-modal');
  const status = document.getElementById('config-restart-status');
  modal.hidden = true;
  status.textContent = 'Restart cancelled; no containers were touched.';
  status.className = 'hint-inline';
}

async function cfgConfirmRestart() {
  const modal = document.getElementById('config-restart-modal');
  const confirmBtn = document.getElementById('config-restart-confirm');
  const status = document.getElementById('config-restart-status');
  const targets = cfgPendingRestartTargets.slice();
  if (!targets.length) {
    cfgCancelRestart();
    return;
  }
  confirmBtn.disabled = true;
  status.textContent = 'Restarting ' + targets.join(', ') + '…';
  status.className = 'hint-inline warn';
  let resultText = '';
  let resultClass = 'hint-inline';
  try {
    const res = await fetch('/api/config/restart', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ targets: targets, confirm: true }),
    });
    let data = {};
    try { data = await res.json(); } catch (err) { data = {}; }
    if (!res.ok) {
      status.textContent = 'Restart failed: ' + (data.detail || res.statusText);
      status.className = 'hint-inline err';
      return;
    }
    const restarted = data.restarted || [];
    const failed = data.failed || [];
    const details = (data.results || []).filter(r => !r.ok && r.error)
      .map(r => r.target + ': ' + r.error).join('; ');
    resultText = (restarted.length ? 'Restarted: ' + restarted.join(', ') : 'No containers restarted.') +
      (failed.length ? ' · Failed: ' + failed.join(', ') : '') +
      (details ? ' (' + details + ')' : '');
    resultClass = 'hint-inline' + (failed.length ? ' err' : '');
    modal.hidden = true;
    await cfgLoadDrift();
    status.textContent = resultText;
    status.className = resultClass;
    if (typeof _statusRefresh === 'function') await _statusRefresh();
  } catch (err) {
    status.textContent = 'Restart request failed: ' + err.message;
    status.className = 'hint-inline err';
  } finally {
    confirmBtn.disabled = false;
  }
}

// Render the sibling containers' config files, then show drift and offer an
// explicitly confirmed restart. Rendering is separated from restarting on
// purpose: bouncing a live C2 backend is not something a settings form should
// do unasked.
async function cfgApply() {
  const btn = document.getElementById('config-apply');
  const status = document.getElementById('config-apply-status');
  btn.disabled = true;
  status.textContent = 'rendering…';
  try {
    const res = await fetch('/api/config/apply', { method: 'POST' });
    const data = await res.json();
    if (!res.ok) {
      status.textContent = 'Render failed: ' + (data.detail || res.statusText);
      status.className = 'hint-inline err';
      return;
    }
    if (!data.ok) {
      status.textContent = 'Rendered with errors: ' +
        (data.errors || []).join('; ');
      status.className = 'hint-inline err';
    } else {
      const written = (data.written || []).map(w =>
        w.target + ' (' + w.bytes + ' B)').join(', ');
      const learned = Object.keys(data.discovered_from_stack || {});
      const restart = data.restart_required || [];
      status.textContent = 'Rendered ' + written +
        (restart.length
          ? '. Restart to apply: ' + restart.join(', ')
          : '. Rendered files already match saved settings — no restart required.') +
        (learned.length
          ? ' · read live values from: ' + learned.join(', ')
          : '');
      status.className = 'hint-inline' + (restart.length ? ' warn' : '');
    }
    // The render may have adopted live values, so re-read rather than reuse
    // the pre-render snapshot.
    await cfgLoad();
    cfgShowRendered();
    await cfgLoadDrift();
  } catch (err) {
    status.textContent = 'Render request failed: ' + err.message;
    status.className = 'hint-inline err';
  } finally {
    btn.disabled = false;
  }
}

async function cfgShowRendered() {
  const out = document.getElementById('config-rendered-out');
  try {
    const res = await fetch('/api/config/rendered');
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const data = await res.json();
    let text = '';
    for (const [name, info] of Object.entries(data.rendered || {})) {
      text += '===== ' + name + ' (' + info.path + ') =====\n';
      text += info.content ? info.content + '\n' : '(not rendered — ' +
        (info.note || 'absent') + ')\n\n';
    }
    out.style.display = '';
    out.textContent = text || '(nothing rendered yet)';
  } catch (err) {
    out.style.display = '';
    out.textContent = 'Could not read rendered configs: ' + err.message;
  }
}

async function cfgLoad() {
  const wrap = document.getElementById('config-fields');
  wrap.innerHTML = '<p class="empty-row">Loading configuration…</p>';
  try {
    const res = await fetch('/api/config');
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const data = await res.json();
    cfgSnapshot = data;
    cfgRender();
    document.getElementById('config-env-out').textContent =
      (data.env_lines || []).join('\n') || '(no stack-scope settings)';
  } catch (err) {
    wrap.innerHTML = '<p class="empty-row">Could not load configuration: ' +
      esc(err.message) + '</p>';
  }
}

function cfgStatus(msg, cls) {
  const el = document.getElementById('config-status');
  el.textContent = msg;
  el.className = 'hint-inline' + (cls ? ' ' + cls : '');
}

function cfgRender() {
  const wrap = document.getElementById('config-fields');
  const settings = (cfgSnapshot && cfgSnapshot.settings) || {};
  wrap.innerHTML = '';
  const order = Object.keys(settings);
  if (!order.length) {
    wrap.innerHTML = '<p class="empty-row">No settings exposed.</p>';
    return;
  }
  for (const key of order) {
    const s = settings[key];
    const row = document.createElement('div');
    row.className = 'config-row';
    const stack = s.scope === 'stack';
    // Provenance matters: "stack" means the value was read back off a running
    // container, so the UI is showing what is genuinely live rather than a
    // documented default the lab never adopted.
    const src = s.source || 'default';
    const srcLabel = { override: 'OVERRIDDEN', env: 'ENV', stack: 'FROM STACK',
                       default: 'DEFAULT' }[src] || src.toUpperCase();
    row.innerHTML =
      '<div class="config-label">' +
        '<strong>' + esc(s.label) + '</strong> ' +
        '<span class="status-badge ' + (stack ? 'stopped' : 'running') + '" ' +
        'title="' + (stack
          ? 'Read by the other containers at boot. Change here, then press "Render config for the stack" and restart them.'
          : 'Applied immediately by the portal.') + '">' +
          (stack ? 'STACK' : 'PORTAL') + '</span>' +
        ' <span class="status-badge ' +
          (src === 'override' ? 'running' : 'stopped') + '">' +
          esc(srcLabel) + '</span>' +
        '<small class="config-help">' + esc(s.help) + '</small>' +
        '<small class="config-env">env: ' + esc(s.env) + '</small>' +
      '</div>' +
      '<div class="config-input">' +
        '<input type="text" class="code-input" data-cfg-key="' + esc(key) + '" ' +
        'value="' + esc(s.value) + '" ' +
        'placeholder="' + esc(s.default) + '">' +
        '<div class="config-input-actions">' +
          '<button class="btn btn-outline btn-sm" data-cfg-reset="' + esc(key) + '">Reset</button>' +
        '</div>' +
      '</div>';
    wrap.appendChild(row);
  }
  wrap.querySelectorAll('[data-cfg-key]').forEach(inp => {
    inp.addEventListener('input', () => cfgStatus('Unsaved changes.', 'warn'));
  });
  wrap.querySelectorAll('[data-cfg-reset]').forEach(btn => {
    btn.addEventListener('click', () => {
      const key = btn.getAttribute('data-cfg-reset');
      const spec = settings[key];
      const inp = wrap.querySelector('[data-cfg-key="' + key + '"]');
      // Empty = clear the override and fall back to env/default, which is
      // what "reset" means when the portal owns the value.
      inp.value = spec.overridden ? '' : String(spec.default);
      cfgStatus('Unsaved changes.', 'warn');
    });
  });
}

async function cfgSave() {
  const btn = document.getElementById('config-save');
  const values = {};
  const clear = [];
  const settings = (cfgSnapshot && cfgSnapshot.settings) || {};
  document.querySelectorAll('#config-fields [data-cfg-key]').forEach(inp => {
    const key = inp.getAttribute('data-cfg-key');
    const spec = settings[key];
    const typed = inp.value.trim();
    // An emptied field for a previously-overridden key means "drop my
    // override"; for a non-overridden key it means "leave it alone".
    if (typed === '' && spec && spec.overridden) { clear.push(key); return; }
    if (typed === '' || typed === String(spec && spec.value)) return;
    values[key] = typed;
  });
  btn.disabled = true;
  try {
    const res = await fetch('/api/config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ values, clear }),
    });
    const data = await res.json();
    if (!res.ok) {
      cfgStatus('Rejected: ' + (data.detail || res.statusText), 'err');
      return;
    }
    const n = Object.keys(data.applied || {}).length + (data.cleared || []).length;
    const restart = data.restart_required || [];
    const victimIpChanged =
      Object.prototype.hasOwnProperty.call(data.applied || {}, 'victim_redirector_ip') ||
      (data.cleared || []).includes('victim_redirector_ip');
    const victimIpNote = victimIpChanged
      ? ' Note: Havoc Demon builds bake this IP into havoc.yaotl Hosts - ' +
        'press "Render config for the stack" and restart havoc.'
      : '';
    cfgSnapshot = { ...cfgSnapshot, settings: data.settings };
    cfgRender();
    document.getElementById('config-env-out').textContent =
      (data.env_file || '').split('\n').filter(l =>
        l.trim() && !l.startsWith('#')).join('\n') ||
      '(no stack-scope settings)';
    if (restart.length) {
      // Point at the render button: that is now the actual next step, so
      // telling the operator to hand-edit .env would send them down a path
      // that is no longer necessary.
      cfgStatus('Saved ' + n + ' setting(s). Stack-scope (' + restart.join(', ') +
        '): press "Render config for the stack" below, then restart those ' +
        'containers.' + victimIpNote, 'warn');
    } else if (victimIpChanged) {
      cfgStatus('Saved ' + n + ' setting(s) — applied immediately.' + victimIpNote, 'warn');
    } else {
      cfgStatus('Saved ' + n + ' setting(s) — applied immediately.', '');
    }
    cfgLoadDrift();
  } catch (err) {
    cfgStatus('Save failed: ' + err.message, 'err');
  } finally {
    btn.disabled = false;
  }
}

// Staged operator file: uploaded to Mythic once (returns agent_file_id for
// register_coff flows) and ALSO held in memory so Havoc `upload <path>`
// tasks can attach the bytes (upload_data_b64).
let opsStagedFile = null;

async function opsStageFile() {
  const input = document.getElementById('stage-file');
  const status = document.getElementById('stage-status');
  const out = document.getElementById('build-output');
  if (!input.files || !input.files.length) {
    status.textContent = 'Pick a file first.';
    return;
  }
  const file = input.files[0];
  const buf = new Uint8Array(await file.arrayBuffer());
  let b64 = '';
  for (let i = 0; i < buf.length; i += 0x8000) {
    b64 += String.fromCharCode.apply(null, buf.subarray(i, i + 0x8000));
  }
  b64 = btoa(b64);
  opsStagedFile = { name: file.name, size: file.size, b64: b64 };
  status.textContent = 'Staged locally: ' + file.name + ' (' + file.size +
    ' B). Uploading to Mythic…';
  try {
    const fd = new FormData();
    fd.append('file', new Blob([buf]), file.name);
    const res = await fetch('/api/ops/mythic/upload', {
      method: 'POST', body: fd,
    });
    const data = await res.json();
    if (!res.ok) {
      status.textContent = 'Local only (' + file.name + '): Mythic upload failed: ' +
        (data.detail || res.statusText);
      return;
    }
    opsStagedFile.agent_file_id = data.agent_file_id;
    status.textContent = 'Staged: ' + file.name + ' (' + file.size +
      ' B) → Mythic agent_file_id ' + data.agent_file_id +
      '. Use register_file with this name, then execute_coff.';
    out.className = 'ops-output build-out';
    out.textContent = 'Staged ' + file.name + ' in Mythic.\nagent_file_id: ' +
      data.agent_file_id + '\nNext: register_file {"existingFile": "' +
      file.name + '"} on a callback, then execute_coff.';
  } catch (err) {
    status.textContent = 'Local only (' + file.name + '): ' + err.message;
  }
}

/* --------------------------------------------------------------------------
   Real redirector probe -> flow-diagram steps.

   The redirector visualizer used to render a hardcoded narrative: whatever you
   clicked, it drew "header verified -> forwarded to backend" and invented a
   200 response. Now that /api/ops/probe performs a real request, the diagram is
   derived from the actual result, so a route whose backend is down shows as
   down.
   -------------------------------------------------------------------------- */
function opsProbeToTrace(p) {
  const method = p.method || 'GET';
  const trace = [{
    step: 1,
    title: 'Request reaches the redirector',
    node: 'Apache Listener',
    detail: method + ' ' + (p.url || '') + ' with the supplied headers.',
    status: 'received',
  }];

  if (!p.ok) {
    trace.push({
      step: 2, title: 'Redirector unreachable', node: 'Apache Listener :80',
      detail: p.error || 'no response',
      status: 'shield_divert',
    });
    return { trace: trace, probe: p };
  }

  if (p.verdict === 'decoy') {
    trace.push({
      step: 2, title: 'Header gate rejected the request', node: 'Rewrite Rule',
      detail: 'The gate header was missing or wrong, so the request never reached a C2 backend.',
      status: 'shield_divert',
    });
    trace.push({
      step: 3, title: 'Serve Decoy CDN Content', node: 'CloudEdge CDN Engine',
      detail: 'Returned the benign decoy page (' + p.bytes + ' bytes).',
      status: 'decoy_served',
    });
  } else if (p.verdict === 'backend_down') {
    trace.push({
      step: 2, title: 'Header gate passed, backend refused', node: 'mod_proxy',
      detail: 'Apache matched the route but got HTTP ' + p.status +
              ' from the backend: the route is wired but nothing is listening.',
      status: 'shield_divert',
    });
  } else {
    trace.push({
      step: 2, title: 'Header gate verified', node: 'Rewrite Rule',
      detail: 'Gate header matched; the request was proxied onward.',
      status: 'header_verified',
    });
    trace.push({
      step: 3, title: 'Forwarded to C2 backend', node: 'c2_core',
      detail: 'Real response: HTTP ' + p.status + ', ' + p.bytes + ' bytes, ' +
              (p.content_type || 'no content-type'),
      status: 'c2_forwarded',
    });
  }
  return { trace: trace, probe: p };
}
