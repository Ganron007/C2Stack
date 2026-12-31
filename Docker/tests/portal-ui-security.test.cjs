const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

class Element {
  constructor(tag = 'div') {
    this.tag = tag;
    this.children = [];
    this.className = '';
    this.textContent = '';
    this.innerHTML = '';
    this.style = {};
    this.events = {};
    this.value = '';
    this.disabled = false;
    this.checked = false;
    this.clicked = false;
  }
  appendChild(child) { this.children.push(child); return child; }
  removeChild(child) { this.children = this.children.filter(c => c !== child); return child; }
  querySelector() { return new Element(); }
  querySelectorAll() { return []; }
  addEventListener(type, fn) { (this.events[type] ||= []).push(fn); }
  click() { this.clicked = true; }
  setAttribute() {}
  getAttribute() { return null; }
}

const elements = new Map();
const createdElements = [];
const document = {
  body: {
    appendChild() {},
    removeChild() {},
  },
  addEventListener() {},
  querySelectorAll() { return []; },
  createElement(tag) {
    const el = new Element(tag);
    createdElements.push(el);
    return el;
  },
  getElementById(id) {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  },
};

let fetchHandler = async () => ({
  ok: true,
  status: 200,
  headers: { get: () => null },
  json: async () => ({}),
  blob: async () => new Blob(['ok']),
});
const window = {
  fetch: (...args) => fetchHandler(...args),
  location: { href: 'http://127.0.0.1:8000/', origin: 'http://127.0.0.1:8000' },
};
const store = { getItem: () => null, setItem() {} };
const alerts = [];
const objectUrls = [];

class TestURL extends URL {}
TestURL.createObjectURL = (blob) => {
  const url = 'blob:c2stack-test';
  objectUrls.push(url);
  return url;
};
TestURL.revokeObjectURL = (url) => { objectUrls.push('revoked:' + url); };

const context = vm.createContext({
  window,
  document,
  sessionStorage: store,
  localStorage: store,
  URL: TestURL,
  Headers,
  console,
  setTimeout,
  clearTimeout,
  alert: (msg) => alerts.push(msg),
  Blob,
});

const source = fs.readFileSync('Docker/portal/static/portal.js', 'utf8');
vm.runInContext(source, context, { filename: 'portal.js' });
// In a browser window is the global object (so window.fetch === fetch); the
// VM context keeps them separate, so alias the wrapped fetch explicitly.
context.fetch = window.fetch;

(async () => {
  // Existing security regression checks.
  const hostile = '<img src=x onerror=alert(1)>" autofocus';
  context.opsRenderSessions([{
    id: hostile,
    backend: hostile,
    hostname: hostile,
    username: hostile,
    process: hostile,
    transport: hostile,
  }]);
  const sessionHtml = elements.get('ops-tbody').children[0].innerHTML;
  assert.ok(sessionHtml.includes('&lt;img src=x onerror=alert(1)&gt;'));
  assert.ok(!/<img\b/i.test(sessionHtml));

  context.opsRenderChips({
    havoc: { ok: false, error: hostile },
  });
  const chipsHtml = elements.get('backend-chips').children[2].innerHTML;
  assert.ok(chipsHtml.includes('&lt;img src=x onerror=alert(1)&gt;'));
  assert.ok(!/<img\b/i.test(chipsHtml));

  // BUG-01 / CODE-04: renderTrace reads data.probe and never shows undefined.
  const probeCases = [
    {
      probe: { ok: true, verdict: 'decoy', status: 404, bytes: 406,
               url: 'http://redirector:80/unknown' },
      expected: 'DIVERTED TO DECOY',
      forbidden: 'FORWARDED TO C2',
    },
    {
      probe: { ok: true, verdict: 'backend_down', status: 502, bytes: 0,
               url: 'http://redirector:80/gateway/v1/telemetry' },
      expected: 'BACKEND DOWN',
      forbidden: 'FORWARDED TO C2',
    },
    {
      probe: { ok: false, verdict: 'unreachable', url: 'http://redirector:80/x',
               error: 'connection refused' },
      expected: 'PROBE FAILED',
      forbidden: 'FORWARDED TO C2',
    },
    {
      probe: { ok: true, verdict: 'backend', status: 404, bytes: 14,
               url: 'http://redirector:80/gateway/v1/telemetry' },
      expected: 'FORWARDED TO C2',
      forbidden: 'undefined',
    },
  ];
  for (const { probe, expected, forbidden } of probeCases) {
    const diagram = new Element();
    const detail = new Element();
    context.renderTrace(context.opsProbeToTrace(probe), diagram, detail);
    assert.ok(detail.innerHTML.includes(expected),
      `expected ${expected} for ${probe.verdict}: ${detail.innerHTML}`);
    assert.ok(!detail.innerHTML.includes(forbidden),
      `unexpected ${forbidden} for ${probe.verdict}: ${detail.innerHTML}`);
    assert.ok(!detail.innerHTML.includes('undefined'));
    assert.ok(diagram.children.length >= 2);
  }

  // BUG-07 / CODE-02: Havoc result keeps partial stdout alongside errors.
  context.opsShowResult('havoc', {
    result: { output: 'partial stdout', errors: ['access denied'],
              task_id: 'task-1', raw_chunks: 2 },
  });
  const havocText = elements.get('ops-output').textContent;
  assert.ok(havocText.includes('partial stdout'));
  assert.ok(havocText.includes('access denied'));

  // BUG-08: build form maps UI values to backend values and omits Sliver c2_url.
  assert.equal(context.sliverBuildArch('x64'), 'amd64');
  assert.equal(context.sliverBuildArch('x86'), '386');
  assert.equal(context.havocBuildFormat('Exe'), 'Windows Exe');
  assert.equal(context.havocBuildFormat('Service Exe'), 'Windows Service Exe');
  assert.equal(context.havocBuildFormat('DLL'), 'Windows Dll');
  assert.equal(context.havocBuildFormat('Shellcode'), 'Windows Shellcode');

  const requests = [];
  fetchHandler = async (input, init) => {
    requests.push({ input, init, body: init && init.body ? JSON.parse(init.body) : null });
    if (String(input).endsWith('/api/ops/sliver/generate')) {
      return { ok: true, status: 200, json: async () => ({
        ok: true, kind: 'session', container_path: '/tmp/x',
        retrieve: 'docker cp c2stack-sliver-1:/tmp/x .', log: '',
      }) };
    }
    return { ok: true, status: 200, json: async () => ({
      ok: true, filename: 'demon.exe', size: 1, base64: 'AA==', console: [],
    }) };
  };
  document.getElementById('build-fw').value = 'sliver';
  document.getElementById('build-arch').value = 'x86';
  document.getElementById('build-fmt').value = 'DLL';
  document.getElementById('build-sleep').value = '30s';
  await context.opsRunBuild();
  const sliverReq = requests.at(-1);
  assert.equal(sliverReq.input, '/api/ops/sliver/generate');
  assert.equal(sliverReq.body.arch, '386');
  assert.equal(sliverReq.body.target_os, 'windows');
  assert.ok(!('c2_url' in sliverReq.body));
  assert.ok(!requests.some(r => String(r.input).endsWith('/api/status')));

  document.getElementById('build-fw').value = 'havoc';
  document.getElementById('build-arch').value = 'x64';
  document.getElementById('build-fmt').value = 'DLL';
  await context.opsRunBuild();
  const havocReq = requests.at(-1);
  assert.equal(havocReq.input, '/api/ops/havoc/build');
  assert.equal(havocReq.body.arch, 'x64');
  assert.equal(havocReq.body.format, 'Windows Dll');

  // BUG-02: authenticatedDownload uses fetch -> blob -> temporary link.
  createdElements.length = 0;
  objectUrls.length = 0;
  alerts.length = 0;
  fetchHandler = async () => ({
    ok: true,
    status: 200,
    headers: { get: () => 'attachment; filename="c2stack-lab.env"' },
    blob: async () => new Blob(['A=1']),
  });
  await context.authenticatedDownload('/api/config/env-file', 'fallback.env');
  const link = createdElements.find(el => el.tag === 'a');
  assert.ok(link);
  assert.equal(link.download, 'c2stack-lab.env');
  assert.equal(link.href, 'blob:c2stack-test');
  assert.equal(link.clicked, true);
  assert.equal(alerts.length, 0);
  assert.ok(objectUrls.some(u => String(u).startsWith('blob:')));

  fetchHandler = async () => ({
    ok: false,
    status: 401,
    json: async () => ({ detail: 'Unauthorized' }),
  });
  await context.authenticatedDownload('/api/ops/mythic/payload/x', 'x.bin');
  assert.ok(alerts.some(msg => msg.includes('Unauthorized')));

  // BUG-12: restartContainer checks HTTP/status, surfaces detail, and
  // refreshes the status HUD instead of reloading the page.
  const restartRequests = [];
  fetchHandler = async (input, init) => {
    restartRequests.push(String(input));
    if (String(input) === '/api/status') {
      return { ok: true, status: 200, json: async () => ({
        services: {}, redirector_http_port: 80, c2_header: '',
        victim_redirector_ip: '',
      }) };
    }
    if (String(input).includes('/action?action=restart')) {
      return { ok: true, status: 200, json: async () => ({
        status: 'ok', action: 'restart', service: 'sliver',
      }) };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };
  alerts.length = 0;
  await context.initStatusHUD();
  const statusBefore = restartRequests.filter(u => u === '/api/status').length;
  await context.window.restartContainer('sliver');
  assert.ok(alerts.some(msg => msg.includes('Restart command sent to sliver')));
  assert.ok(restartRequests.filter(u => u === '/api/status').length > statusBefore);

  fetchHandler = async (input) => {
    restartRequests.push(String(input));
    return { ok: false, status: 404, json: async () => ({
      detail: 'No unambiguous container for service sliver',
    }) };
  };
  alerts.length = 0;
  await context.window.restartContainer('sliver');
  assert.ok(alerts.some(msg => msg.includes('No unambiguous container')));

  // BUG-11: cfgSave counts the backend's `cleared` field.
  fetchHandler = async () => ({
    ok: true,
    status: 200,
    json: async () => ({
      applied: {}, cleared: ['c2_header_value'], settings: {},
      env_file: '', restart_required: [],
    }),
  });
  await context.cfgSave();
  const configStatus = elements.get('config-status').textContent;
  assert.ok(configStatus.includes('Saved 1 setting(s)'), configStatus);

  // DES-01: saving victim_redirector_ip surfaces the Havoc render/restart note.
  fetchHandler = async () => ({
    ok: true,
    status: 200,
    json: async () => ({
      applied: { victim_redirector_ip: '192.0.2.55' }, cleared: [],
      settings: {}, env_file: '', restart_required: [],
    }),
  });
  await context.cfgSave();
  const victimIpStatus = elements.get('config-status').textContent;
  assert.ok(victimIpStatus.includes('Render config for the stack'), victimIpStatus);
  assert.ok(victimIpStatus.includes('restart havoc'), victimIpStatus);
  assert.ok(elements.get('config-status').className.includes('warn'));

  // NEWDES-02 + FEAT-03: drift rendering escapes backend strings, the restart
  // modal is explicit, cancel sends nothing, and confirm posts only targets.
  const driftHostile = '<img src=x onerror=alert(1)>"';
  const driftPayload = {
    ok: true,
    targets: {
      redirector: {
        state: 'restart_required',
        reason: driftHostile,
        changed_fields: [driftHostile],
      },
      meridian: { state: 'render_required', reason: 'render stale', changed_fields: [] },
      havoc: { state: 'in_sync', reason: 'ok', changed_fields: [] },
    },
    summary: { restart_required: 1, render_required: 1, in_sync: 1 },
    restart_required_targets: ['redirector'],
    render_required_targets: ['meridian'],
    compose: {
      settings: {
        meridian_dns_port: {
          label: driftHostile, value: 15400, live: 15353,
          state: 'recreate_required', reason: driftHostile,
        },
      },
      recreate_required: ['meridian_dns_port'],
    },
    static_seed: {
      state: 'manual_sync_required', reason: driftHostile,
      changed_fields: [driftHostile],
    },
  };
  const driftRequests = [];
  const restartBodies = [];
  fetchHandler = async (input, init) => {
    const url = String(input);
    driftRequests.push(url);
    if (url.endsWith('/api/config/drift')) {
      return { ok: true, status: 200, json: async () => driftPayload };
    }
    if (url.endsWith('/api/config/restart')) {
      restartBodies.push(JSON.parse(init.body));
      return { ok: true, status: 200, json: async () => ({
        ok: true, restarted: ['redirector'], failed: [],
        results: [{ target: 'redirector', ok: true }],
      }) };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };

  await context.cfgLoadDrift();
  const driftTargetHtml = elements.get('config-drift-targets').innerHTML;
  assert.ok(driftTargetHtml.includes('&lt;img src=x onerror=alert(1)&gt;'));
  assert.ok(!/<img\b/i.test(driftTargetHtml));
  const driftComposeHtml = elements.get('config-drift-compose').innerHTML;
  assert.ok(driftComposeHtml.includes('Recreate Required'));
  assert.ok(driftComposeHtml.includes('&lt;img src=x onerror=alert(1)&gt;'));
  assert.ok(!/<img\b/i.test(driftComposeHtml));
  assert.equal(elements.get('config-restart').disabled, false);

  context.cfgRequestRestart();
  const modal = elements.get('config-restart-modal');
  assert.equal(modal.hidden, false);
  assert.ok(elements.get('config-restart-list').innerHTML.includes('redirector'));
  context.cfgCancelRestart();
  assert.equal(modal.hidden, true);
  assert.equal(restartBodies.length, 0);

  context.cfgRequestRestart();
  await context.cfgConfirmRestart();
  assert.equal(restartBodies.length, 1);
  assert.equal(restartBodies[0].confirm, true);
  assert.deepEqual(restartBodies[0].targets, ['redirector']);
  assert.equal(modal.hidden, true);
  assert.ok(elements.get('config-restart-status').textContent.includes('Restarted: redirector'));

  // A render-required-only report must not enable restart.
  driftPayload.restart_required_targets = [];
  driftPayload.render_required_targets = ['redirector', 'meridian'];
  driftPayload.targets.redirector.state = 'render_required';
  fetchHandler = async (input) => ({
    ok: true, status: 200, json: async () => driftPayload,
  });
  await context.cfgLoadDrift();
  assert.equal(elements.get('config-restart').disabled, true);

  // FEAT-01: live Meridian DNS frames are escaped, use the since cursor, and
  // surface backend errors honestly.
  const dnsHostile = '<img src=x onerror=alert(1)>"';
  const dnsRequests = [];
  let dnsMode = 'first';
  fetchHandler = async (input) => {
    const url = String(input);
    dnsRequests.push(url);
    if (url.includes('/api/ops/meridian/events')) {
      if (dnsMode === 'error') {
        return { ok: false, status: 502, json: async () => ({ detail: dnsHostile }) };
      }
      if (dnsMode === 'second') {
        return { ok: true, status: 200, json: async () => ({
          ok: true,
          events: [{ ts: '2027-01-01T00:00:02+00:00', marker: 'g',
                     msgid: 'bbb22222', status: 'pending' }],
          cursor: '2027-01-01T00:00:02+00:00',
        }) };
      }
      return { ok: true, status: 200, json: async () => ({
        ok: true,
        events: [{ ts: '2027-01-01T00:00:01+00:00', marker: 'uk',
                   msgid: dnsHostile, seq: 0, chunk_len: 36,
                   status: 'dispatched', ip: dnsHostile }],
        cursor: '2027-01-01T00:00:01+00:00',
      }) };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };
  await context.dnsLiveRefresh();
  const liveHtml = elements.get('dns-live-tbody').innerHTML;
  assert.ok(liveHtml.includes('&lt;img src=x onerror=alert(1)&gt;'));
  assert.ok(!/<img\b/i.test(liveHtml));
  assert.ok(liveHtml.includes('KEX upload'));
  assert.ok(elements.get('dns-live-status').textContent
    .includes('cursor 2027-01-01T00:00:01+00:00'));
  dnsMode = 'second';
  await context.dnsLiveRefresh();
  assert.ok(dnsRequests[1].includes('since=2027-01-01T00%3A00%3A01%2B00%3A00'));
  assert.ok(elements.get('dns-live-tbody').innerHTML.includes('bbb22222'));
  dnsMode = 'error';
  await context.dnsLiveRefresh();
  assert.ok(elements.get('dns-live-status').textContent
    .includes('Live DNS frames unavailable'));
  assert.ok(elements.get('dns-live-status').className.includes('err'));
  assert.equal(elements.get('dns-live-tbody').innerHTML.includes('<img'), false);

  // FEAT-02: artifact/loot browser escapes names/errors and only offers
  // downloads for artifacts whose bytes are actually available.
  const artifactHostile = '<img src=x onerror=alert(1)>"';
  fetchHandler = async (input) => {
    if (String(input).endsWith('/api/ops/artifacts')) {
      return { ok: true, status: 200, json: async () => ({
        ok: true,
        count: 2,
        artifacts: [
          { id: 'm1', backend: 'meridian', name: artifactHostile,
            path: artifactHostile, size: 824, modified: '2027-01-01T00:00:00+00:00',
            bytes_available: true, download_url: '/api/ops/artifacts/meridian/m1' },
          { id: 'y1', backend: 'mythic', name: 'metadata.txt', path: 'WS01',
            size: 13, modified: '2026-10-03T20:49:41Z',
            bytes_available: false, download_url: null },
        ],
        backends: {
          meridian: { ok: true, count: 1 },
          havoc: { ok: false, error: artifactHostile },
          mythic: { ok: true, count: 1 },
        },
      }) };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };
  await context.artifactRefresh();
  const artifactHtml = elements.get('artifact-tbody').innerHTML;
  assert.ok(artifactHtml.includes('&lt;img src=x onerror=alert(1)&gt;'));
  assert.ok(!/<img\b/i.test(artifactHtml));
  assert.ok(artifactHtml.includes('data-artifact-url="/api/ops/artifacts/meridian/m1"'));
  assert.ok(artifactHtml.includes('BYTES UNAVAILABLE'));
  assert.ok(artifactHtml.includes('metadata only'));
  assert.ok(artifactHtml.includes('havoc unavailable'));
  const artifactChips = elements.get('artifact-backends').innerHTML;
  assert.ok(artifactChips.includes('&lt;img src=x onerror=alert(1)&gt;'));
  assert.ok(!/<img\b/i.test(artifactChips));

  console.log('portal security, escaping and UI contract checks passed');
})().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
