const assert = require('node:assert/strict');
const { test } = require('node:test');
const { createHmac, webcrypto } = require('node:crypto');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

const COOKIE_SESSION = 'flow-cookie-session';
const COOKIE_API = 'https://aisandbox-pa.clients6.google.com/';

const PAIRING = { key: 'a7'.repeat(32), port: 15432 };
const EXTENSION_ID = 'a'.repeat(32);
const EXTENSION_URL = 'chrome-extension://' + EXTENSION_ID + '/';

// Simulate the local server independently of the worker's Web Crypto code.
// The shared key is a fixed dummy value, private to this fixture.
function proof(label, hello, challenge) {
  return createHmac('sha256', PAIRING.key).update('flow-takes/' + label + '/' + hello + '/' + challenge).digest('hex');
}

function event() {
  const listeners = new Set();
  return {
    addListener: fn => listeners.add(fn),
    removeListener: fn => listeners.delete(fn),
    emit: (...args) => Promise.all([...listeners].map(fn => fn(...args))),
  };
}

// The WebSocket is in memory. Every test loads the canonical service worker.
// No Chrome profile, external requests, live credentials or port are involved.
async function worker({
  token = null,
  signedIn = true,
  allowedAuthUsers = null,
  legacyTab = false,
  stubApi = true,
  cachedWorkUrl = 'https://flow.google.com/',
  rpcResponses = {},
  autoPair = true,
  config = PAIRING,
  stored = { clientId: 'test-client' },
  session = {},
} = {}) {
  const sockets = [], requests = [], fetches = [];
  const createdTabs = [], removedTabs = [], updatedTabs = [], apiFetches = [], rpcCalls = [], musicFetches = [];
  const timers = new Map(), intervals = new Map(), alarms = new Set();
  const onMessage = event(), onAlarm = event();
  let reloads = 0;

  class Socket {
    static OPEN = 1;
    static CONNECTING = 0;
    readyState = Socket.CONNECTING;
    wire = [];
    frames = [];
    constructor(url) { this.url = url; sockets.push(this); }
    open() {
      this.readyState = Socket.OPEN;
      this.onopen();
      assert.match(this.wire[0], /^[0-9a-f]{64}$/);
      return this.wire[0];
    }
    send(data) {
      assert.equal(this.readyState, Socket.OPEN);
      this.wire.push(data);
      if (data.startsWith('{')) this.frames.push(JSON.parse(data));
    }
    receive(msg) { return this.onmessage({ data: JSON.stringify(msg) }); }
    close() {
      this.readyState = 3;
      this.onclose();
    }
    async verify() {
      const hello = this.open();
      const challenge = 'b2'.repeat(32);
      await this.receive({ challenge, proof: proof('server', hello, challenge) });
      assert.deepEqual(this.wire, [hello, proof('extension', hello, challenge)]);
    }
    async pair() {
      await this.verify();
      await this.receive({ type: 'paired' });
      assert.equal(this.frames[0]?.type, 'extension_ready');
    }
  }
  const executeScript = async ({ func, args = [] }) => {
    if (func.name === 'pageCookieFetch') {
      const [url, method, contentType, bodyText, apiKey, authUser] = args;
      apiFetches.push({ url, method, contentType, bodyText, apiKey, authUser });
      if (!signedIn) return [{ result: { status: 401, text: '{"error":{"code":401}}' } }];
      if (allowedAuthUsers && !allowedAuthUsers.includes(authUser)) {
        return [{ result: { status: 403, text: '{"error":{"code":403,"message":"No Flow access"}}' } }];
      }
      return [{ result: { status: 200, text: JSON.stringify({ credits: 100 }) } }];
    }
    if (func.name === 'pageFlowMusicFetch') {
      const [url, method, bodyText, streamMode] = args;
      musicFetches.push({ url, method, bodyText, streamMode });
      return [{ result: streamMode
        ? { status: 200, text: JSON.stringify({ clip_ids: ['11111111-1111-1111-1111-111111111111'] }) }
        : { status: 200, text: JSON.stringify({ job_id: 'job-1' }) } }];
    }
    if (func.name === 'pageBatchExecute') {
      const [rpcid, argsJson] = args;
      rpcCalls.push({ rpcid, args: JSON.parse(argsJson) });
      return [{ result: rpcResponses[rpcid] || { status: 200, data: null, error: 'NO_MOCK' } }];
    }
    return [{ result: 'AIzaTestPageKey' }]; // simulated Flow page metadata
  };
  const context = vm.createContext({
    console: { log() {}, warn() {}, error() {} }, URL, AbortSignal, WebSocket: Socket,
    crypto: webcrypto, TextEncoder,
    navigator: { userAgent: 'test' },
    setTimeout(fn, ms) { timers.set(fn, ms); return fn; },
    clearTimeout(fn) { timers.delete(fn); },
    setInterval(fn, ms) { intervals.set(fn, ms); return fn; },
    clearInterval(fn) { intervals.delete(fn); },
    chrome: {
      runtime: {
        id: EXTENSION_ID, getURL: name => EXTENSION_URL + name,
        onInstalled: event(), onStartup: event(), onMessage, sendMessage: async () => {},
      },
      alarms: { onAlarm, create: name => alarms.add(name), clear: name => alarms.delete(name) },
      action: { setBadgeText() {}, setBadgeBackgroundColor() {} },
      storage: {
        session: {
          get: async () => structuredClone(session),
          set: async data => Object.assign(session, structuredClone(data)),
        },
        local: {
          remove: async keys => { for (const key of keys) delete stored[key]; },
          get: async () => structuredClone(stored),
          set: async data => Object.assign(stored, structuredClone(data)),
        },
      },
      tabs: {
        query: async ({ url } = {}) => {
          const patterns = Array.isArray(url) ? url : [url].filter(Boolean);
          if (patterns.some(p => p.includes('flowmusic.app'))) return [];
          if (patterns.some(p => p.includes('labs.google'))) {
            return legacyTab ? [{ id: 9, url: 'https://labs.google/fx/tools/flow', status: 'complete' }] : [];
          }
          if (cachedWorkUrl.startsWith('https://flow.google.com/')) {
            return [{ id: 7, url: cachedWorkUrl, status: 'complete' }];
          }
          return [{ id: 8, url: 'https://flow.google.com/', status: 'complete' }];
        },
        get: async (id) => {
          if (id === 7) return { id: 7, url: cachedWorkUrl, status: 'complete' };
          if (id === 8) return { id: 8, url: 'https://flow.google.com/', status: 'complete' };
          if (id === 9 && legacyTab) return { id: 9, url: 'https://labs.google/fx/tools/flow', status: 'complete' };
          const created = createdTabs.find(tab => tab.id === id);
          if (created) return created;
          throw new Error('tab not found');
        },
        create: async (options) => {
          const tab = { id: 11 + createdTabs.length, url: options.url, status: 'complete', active: options.active };
          createdTabs.push(tab);
          return tab;
        },
        update: async (id, changes) => {
          updatedTabs.push({ id, changes });
          return { id, ...changes, status: 'complete' };
        },
        remove: async (id) => { removedTabs.push(id); },
        reload: async (id) => { reloads++; return { id }; },
        onUpdated: event(),
      },
      scripting: { executeScript },
    },
    fetch: async (url, options) => {
      fetches.push(url);
      if (url !== EXTENSION_URL + 'pairing.json') throw new Error('Unexpected network request');
      if (options.cache !== 'no-store') throw new Error('Cached pairing file');
      if (!config) throw new Error('No pairing file');
      return { ok: true, json: async () => structuredClone(config) };
    },
  });
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../background.js'), 'utf8'), context);
  context.sleep = async () => {};
  context.waitForTabComplete = async () => ({});
  context.solveCaptcha = async () => ({ token: 'captcha-token' });
  if (stubApi) context.handleApiRequest = async (msg) => requests.push(msg.id);
  if (token) vm.runInContext(`flowKey = ${JSON.stringify(token)}; metrics.tokenCapturedAt = Date.now();`, context);

  await context.ensureInitialized();
  await vm.runInContext('connecting', context);
  if (autoPair) await sockets[0].pair();

  return {
    context, stored, session, sockets, requests, fetches, createdTabs, removedTabs,
    updatedTabs, apiFetches, rpcCalls, musicFetches, timers, intervals, alarms,
    get socket() { return sockets.at(-1); },
    get frames() { return this.socket.frames; },
    reloads: () => reloads,
    async panel(type, sender = { id: EXTENSION_ID }) {
      let answer;
      await onMessage.emit({ type }, sender, data => { answer = structuredClone(data); });
      return answer;
    },
    alarm: name => onAlarm.emit({ name }),
    async reconnect() {
      await context.connectToAgent();
      await this.socket.pair();
    },
  };
}

const isSessionProbe = (f) => f.url === `${COOKIE_API}v1/credits` && f.method === 'GET';

test('paired worker sends readiness and dispatches an API request on one socket', async () => {
  const w = await worker();
  await w.socket.receive({ method: 'force_refresh', id: 'check' });
  await w.socket.receive({ method: 'api_request', id: 'mock-api' });
  assert.equal(w.sockets.length, 1);
  assert.equal(w.createdTabs.length, 0);
  assert.deepEqual(w.requests, ['mock-api']);
  assert.ok(w.apiFetches.some(isSessionProbe));
  assert.deepEqual(w.frames, [
    { type: 'extension_ready', clientId: 'test-client', flowKeyPresent: false },
    { type: 'session_ready' },
    { id: 'check', ok: true, error: null },
  ]);
  assert.deepEqual(w.fetches, [EXTENSION_URL + 'pairing.json']);
  assert.equal((await w.panel('STATUS')).connected, true);
});

test('refresh verifies the signed-in cookie session without any Labs request or tab', async () => {
  const w = await worker({ token: 'expired-bearer', legacyTab: true });
  assert.equal(await w.context.refreshFlowAuth(true), true);
  assert.equal(vm.runInContext('flowKey', w.context), COOKIE_SESSION);
  assert.equal(w.createdTabs.length, 0);
  assert.deepEqual(w.removedTabs, []);
  assert.deepEqual(w.updatedTabs, []);
  assert.equal(w.apiFetches.length, 1);
  assert.ok(isSessionProbe(w.apiFetches[0]));
  assert.equal(w.apiFetches[0].apiKey, 'AIzaTestPageKey');
});

test('a concurrent API request waits for a single session check', async () => {
  const w = await worker({ stubApi: false });
  await Promise.all([
    w.socket.receive({ method: 'force_refresh', force: true }),
    w.socket.receive({
      method: 'api_request',
      id: 'credits-after-refresh',
      params: {
        url: 'https://aisandbox-pa.googleapis.com/v1/credits?key=OLD',
        method: 'GET',
        headers: {},
        body: null,
        captchaAction: null,
      },
    }),
  ]);
  assert.equal(w.apiFetches.length, 2);
  assert.ok(w.apiFetches.every(f => f.url.startsWith(COOKIE_API)));
  assert.ok(w.apiFetches.every(f => !f.url.includes('key=')));
  const reply = w.frames.find(msg => msg.id === 'credits-after-refresh');
  assert.equal(reply.status, 200);
  assert.equal(reply.data.credits, 100);
});

test('generation body is sent once, with the captcha token injected, from the Flow tab', async () => {
  const w = await worker({ token: COOKIE_SESSION, stubApi: false });
  const body = { clientContext: { recaptchaContext: { token: '' } },
    requests: [{ clientContext: { recaptchaContext: { token: '' } }, imageModelName: 'BELUGA' }] };
  await w.context.handleApiRequest({ id: 'gen', params: {
    url: 'https://aisandbox-pa.googleapis.com/v1/projects/p/flowMedia:batchGenerateImages?key=K',
    method: 'POST', headers: { 'content-type': 'text/plain;charset=UTF-8' }, body,
    captchaAction: 'IMAGE_GENERATION' } });
  assert.equal(w.apiFetches.length, 1);
  const sent = JSON.parse(w.apiFetches[0].bodyText);
  assert.equal(sent.clientContext.recaptchaContext.token, 'captcha-token');
  assert.equal(sent.requests[0].clientContext.recaptchaContext.token, 'captcha-token');
  assert.equal(w.apiFetches[0].url, `${COOKIE_API}v1/projects/p/flowMedia:batchGenerateImages`);
  assert.equal(w.apiFetches[0].contentType, 'text/plain;charset=UTF-8');
});

test('signed-out refresh clears the readiness flag and notifies the server', async () => {
  const w = await worker({ token: COOKIE_SESSION, signedIn: false });
  await w.socket.receive({ method: 'force_refresh', force: true });
  assert.equal(vm.runInContext('flowKey', w.context), null);
  assert.deepEqual(w.frames.slice(1), [{ type: 'session_unavailable' }]);
  assert.equal((await w.panel('STATUS')).flowKeyPresent, false);
  assert.equal(w.createdTabs.length, 0);
});

test('a refused API request clears readiness on both sides without retrying', async () => {
  const w = await worker({ token: COOKIE_SESSION, signedIn: false, stubApi: false });
  await w.socket.receive({ id: 'refused', method: 'api_request', params: {
    url: 'https://aisandbox-pa.googleapis.com/v1/credits', method: 'GET', headers: {},
  } });
  assert.equal(w.apiFetches.length, 1);
  assert.equal(w.frames.find(reply => reply.id === 'refused').status, 401);
  assert.ok(w.frames.some(reply => reply.type === 'session_unavailable'));
  assert.equal((await w.panel('STATUS')).flowKeyPresent, false);
});

test('concurrent recovery commands share one session check and a fresh session uses none', async () => {
  const w = await worker({ token: COOKIE_SESSION });
  await w.context.handleAgentCommand({ method: 'refresh_flow_tab' });
  assert.equal(w.apiFetches.length, 0);
  await Promise.all([
    w.context.handleAgentCommand({ method: 'force_refresh' }),
    w.context.handleAgentCommand({ method: 'force_refresh' }),
  ]);
  assert.equal(w.apiFetches.length, 1);
  assert.equal(vm.runInContext('flowKey', w.context), COOKIE_SESSION);
});

test('work-tab lookup stays on modern Flow and never uses a Labs tab', async () => {
  const w = await worker({ legacyTab: true });
  const tab = await w.context.getOrOpenFlowTab();
  assert.equal(tab.url, 'https://flow.google.com/');
  assert.equal(w.createdTabs.length, 0);
  assert.equal(w.reloads(), 0);
});

for (const owned of [true, false]) {
  test(`a navigated tab is never redirected or closed (extension owned: ${owned})`, async () => {
    const w = await worker({ cachedWorkUrl: 'https://example.com/?next=https://flow.google.com/' });
    vm.runInContext(`workTabId = 7; workTabCreatedByExtension = ${owned};`, w.context);
    const tab = await w.context.getOrOpenFlowTab();
    assert.equal(tab.id, 8);
    assert.equal(tab.url, 'https://flow.google.com/');
    assert.deepEqual(w.updatedTabs, []);
    assert.deepEqual(w.removedTabs, []);
  });
}

test('a pending cross-origin navigation disqualifies both cached and queried tabs', async () => {
  const w = await worker();
  const departing = { id: 7, url: 'https://flow.google.com/', pendingUrl: 'https://example.com/' };
  const available = { id: 8, url: 'https://flow.google.com/' };
  w.context.chrome.tabs.get = async id => id === 7 ? departing : available;
  w.context.chrome.tabs.query = async () => [departing, available];
  vm.runInContext('workTabId = 7; workTabCreatedByExtension = true;', w.context);
  const tab = await w.context.getOrOpenFlowTab();
  assert.equal(tab.id, 8);
  assert.deepEqual(w.updatedTabs, []);
  assert.deepEqual(w.removedTabs, []);
});

test('an active tab is released when the idle alarm fires', async () => {
  const w = await worker();
  w.context.chrome.tabs.get = async () => ({ id: 7, url: 'https://flow.google.com/', active: true });
  vm.runInContext('workTabId = 7; workTabCreatedByExtension = true;', w.context);
  await w.alarm('closeIdleFlowTab');
  assert.deepEqual(w.removedTabs, []);
  assert.equal(vm.runInContext('workTabId', w.context), null);
});

test('the idle alarm releases a navigated extension tab without closing it', async () => {
  const w = await worker({ cachedWorkUrl: 'https://example.com/' });
  vm.runInContext('workTabId = 7; workTabCreatedByExtension = true;', w.context);
  await w.alarm('closeIdleFlowTab');
  assert.deepEqual(w.removedTabs, []);
  assert.equal(vm.runInContext('workTabId', w.context), null);
  assert.equal(vm.runInContext('workTabCreatedByExtension', w.context), false);
});

test('an idle Flow tab opened by the extension can still be closed', async () => {
  const w = await worker();
  vm.runInContext('workTabId = 7; workTabCreatedByExtension = true;', w.context);
  await w.alarm('closeIdleFlowTab');
  assert.deepEqual(w.removedTabs, [7]);
});

test('auth refresh reports failure when Chrome is signed out of Google', async () => {
  const w = await worker({ signedIn: false });
  assert.equal(await w.context.refreshFlowAuth(true), false);
  assert.equal(vm.runInContext('flowKey', w.context), null);
  assert.equal(vm.runInContext('flowAuthError', w.context), 'GOOGLE_SIGN_IN_REQUIRED');
});

test('no legacy bearer interception is installed', async () => {
  const w = await worker();
  assert.equal(w.context.acceptPageFlowBearer, undefined);
  assert.equal(w.context.acceptFlowBearer, undefined);
  const manifest = JSON.parse(fs.readFileSync(path.join(__dirname, '../manifest.json'), 'utf8'));
  assert.equal(manifest.content_scripts, undefined);
  assert.equal(manifest.permissions.includes('webRequest'), false);
  assert.deepEqual(manifest.host_permissions.sort(), [
    'https://flow.google.com/*', 'https://www.flowmusic.app/*',
    'https://flowmusic.app/*',
  ].sort());
});

test('reconnect reports only the session flag and a fresh per-socket challenge', async () => {
  const w = await worker({ token: COOKIE_SESSION });
  const previous = w.socket;
  previous.close();
  assert.equal((await w.panel('STATUS')).connected, false);
  assert.ok(w.alarms.has('reconnect'));
  await w.reconnect();
  assert.equal(w.sockets.length, 2);
  assert.notEqual(previous.wire[0], w.socket.wire[0]);
  assert.deepEqual(w.frames, [{ type: 'extension_ready', clientId: 'test-client', flowKeyPresent: true }]);
  assert.ok(!w.alarms.has('reconnect'));
  await w.socket.receive({ method: 'force_refresh', id: 'refresh' });
  assert.equal(w.createdTabs.length, 0);
  assert.deepEqual(w.frames[1], { type: 'session_ready' });
  for (const socket of w.sockets) {
    const wire = JSON.stringify(socket.wire);
    for (const forbidden of [COOKIE_SESSION, 'token_captured', 'AIzaTestPageKey', PAIRING.key, 'Bearer ']) {
      assert.ok(!wire.includes(forbidden));
    }
  }
});

test('media download URL resolves through Flow\'s media RPC in the Flow tab', async () => {
  const signed = 'https://flow-content.google/image/test-media?Expires=1&KeyName=k&Signature=s';
  const w = await worker({ rpcResponses: { as29s: { status: 200, data: ['test-media', 'p', [null, signed]] } } });
  await w.context.handleGetMediaUrl({ id: 'download-test', params: { media_id: 'test-media' } });
  assert.deepEqual(w.rpcCalls, [{ rpcid: 'as29s', args: ['test-media'] }]);
  assert.ok(w.frames.some(c => c.id === 'download-test' && c.result?.url === signed));
});

test('flow_rpc replaces the recaptcha placeholder and returns the decoded payload', async () => {
  const w = await worker({ token: COOKIE_SESSION,
    rpcResponses: { b7qELb: { status: 200, data: [[['layer-1'], ['layer-2']]] } } });
  await w.context.handleAgentCommand({ id: 'rpc-1', method: 'flow_rpc', params: {
    rpcid: 'b7qELb', captchaAction: 'IMAGE_GENERATION',
    args: ['media', null, [null, 22, null, null, null, 'p', null, null, null, null,
      ['__FLOW_AGENT_RECAPTCHA__', 1]], null, 'REQ'] } });
  assert.equal(w.rpcCalls.length, 1);
  assert.deepEqual(w.rpcCalls[0].args[2][10], ['captcha-token', 1]);
  const reply = w.frames.find(c => c.id === 'rpc-1');
  assert.equal(reply.status, 200);
  assert.deepEqual(reply.data, [[['layer-1'], ['layer-2']]]);
});

test('flow_rpc reports RPC failures instead of empty success', async () => {
  const w = await worker({ token: COOKIE_SESSION });
  await w.context.handleAgentCommand({ id: 'rpc-2', method: 'flow_rpc',
    params: { rpcid: 'missing', args: [] } });
  const reply = w.frames.find(c => c.id === 'rpc-2');
  assert.match(reply.error, /^RPC_FAILED: NO_MOCK/);
});

test('cookie API URLs move to the clients6 host and drop the key query', async () => {
  const w = await worker();
  assert.equal(w.context.toCookieApiUrl('https://aisandbox-pa.googleapis.com/v1/credits?key=X&a=1'),
    'https://aisandbox-pa.clients6.google.com/v1/credits?a=1');
  assert.equal(w.context.toCookieApiUrl('https://www.flowmusic.app/x'), 'https://www.flowmusic.app/x');
});

test('aged session is re-verified before an API request is sent', async () => {
  const w = await worker({ token: COOKIE_SESSION, stubApi: false });
  vm.runInContext('metrics.tokenCapturedAt = 1', w.context);
  await w.context.handleApiRequest({ id: 'age-test', params: {
    url: 'https://aisandbox-pa.googleapis.com/v1/credits', method: 'GET',
    headers: {}, body: null, captchaAction: null,
  } });
  assert.equal(w.apiFetches.length, 2);
  assert.ok(isSessionProbe(w.apiFetches[0]));
  assert.equal(vm.runInContext('flowKey', w.context), COOKIE_SESSION);
});

test('recovery reports a correlated sign-in failure instead of leaving backend waiting', async () => {
  const w = await worker({ signedIn: false });
  await w.context.handleAgentCommand({ id: 'recovery-1', method: 'force_refresh' });
  const outcome = w.frames.find(x => x.id === 'recovery-1');
  assert.equal(outcome.ok, false);
  assert.equal(outcome.error, 'GOOGLE_SIGN_IN_REQUIRED');
});

test('missing session never sends a generation request to Google', async () => {
  const w = await worker({ signedIn: false, stubApi: false });
  await w.context.handleApiRequest({ id: 'missing-session', params: {
    url: 'https://aisandbox-pa.googleapis.com/v1/projects/p/flowMedia:batchGenerateImages',
    method: 'POST', headers: {}, body: { requests: [] }, captchaAction: 'IMAGE_GENERATION' } });
  assert.equal(w.apiFetches.length, 1);
  assert.ok(isSessionProbe(w.apiFetches[0]));
  assert.equal(w.frames.find(x => x.id === 'missing-session').auth_error, true);
});

test('Flow Music requests run in a flowmusic.app tab with cookies, never a bearer', async () => {
  const w = await worker({ stubApi: false });
  await w.context.handleApiRequest({ id: 'music-1', params: {
    url: 'https://www.flowmusic.app/__api/conversation', method: 'POST',
    headers: {}, body: { parts: [] }, captchaAction: null } });
  await w.context.handleApiRequest({ id: 'music-2', params: {
    url: 'https://www.flowmusic.app/__api/messages/job-1/stream?last_id=0', method: 'GET',
    headers: {}, body: {}, captchaAction: null } });
  assert.equal(w.createdTabs[0].url, 'https://www.flowmusic.app/');
  assert.equal(w.musicFetches.length, 2);
  assert.equal(w.musicFetches[0].streamMode, false);
  assert.equal(w.musicFetches[1].streamMode, true);
  assert.equal(w.musicFetches[1].bodyText, null);
  assert.equal(w.frames.find(c => c.id === 'music-1').data.job_id, 'job-1');
  assert.deepEqual(w.frames.find(c => c.id === 'music-2').data.clip_ids,
    ['11111111-1111-1111-1111-111111111111']);
  assert.equal(w.apiFetches.length, 0);
});

test('a refused session never causes a different account to be used', async () => {
  const w = await worker({ allowedAuthUsers: ['1'], stubApi: false });
  assert.equal(await w.context.verifyFlowCookieSession(), false);
  assert.deepEqual(w.apiFetches.map(f => f.authUser), ['0']);
  assert.equal(vm.runInContext('flowKey', w.context), null);
});

test('verifyFlowCookieSession tries the /u/N/ account index from the Flow tab URL first', async () => {
  const w = await worker({ cachedWorkUrl: 'https://flow.google.com/u/2/', allowedAuthUsers: ['2'] });
  const ok = await w.context.verifyFlowCookieSession();
  assert.equal(ok, true);
  assert.deepEqual(w.apiFetches.map(f => f.authUser), ['2']);
});

test('missing or invalid pairing data fails before any socket opens', async () => {
  for (const config of [null, {}, { ...PAIRING, key: 'short' }, { ...PAIRING, port: 80 },
    { ...PAIRING, port: 65536 }, { ...PAIRING, port: '15432' }]) {
    const w = await worker({ autoPair: false, config });
    assert.equal(w.sockets.length, 0);
    assert.deepEqual(w.fetches, [EXTENSION_URL + 'pairing.json']);
    assert.equal((await w.panel('STATUS')).connected, false);
    assert.ok(w.alarms.has('reconnect'));
  }
});

test('a legacy installation clears stale credentials and keeps only local preferences', async () => {
  const stored = {
    clientId: 'test-client', flowKey: 'obsolete-token', customServerIp: 'https://example.invalid',
    callbackSecret: 'obsolete', callbackUrl: 'https://example.invalid', responseOutbox: { id: 'obsolete' },
  };
  const w = await worker({ stored });
  assert.deepEqual(stored, { clientId: 'test-client' });
  assert.equal(w.socket.url, 'ws://127.0.0.1:' + PAIRING.port + '/ws');
  assert.deepEqual(w.frames, [{ type: 'extension_ready', clientId: 'test-client', flowKeyPresent: false }]);
  assert.deepEqual(w.fetches, [EXTENSION_URL + 'pairing.json']);
});

test('proof exchange sends no profile or job data before mutual confirmation', async () => {
  const w = await worker({ autoPair: false, token: COOKIE_SESSION, stored: {} });
  assert.equal((await w.panel('STATUS')).connected, false);
  await w.socket.verify();
  assert.equal((await w.panel('STATUS')).connected, false);
  assert.deepEqual(w.stored, {});
  await w.socket.receive({ type: 'paired' });
  assert.equal((await w.panel('STATUS')).connected, true);
  assert.match(w.stored.clientId, /^client-[0-9a-f-]{36}$/);
  assert.deepEqual(w.frames, [{ type: 'extension_ready', clientId: w.stored.clientId, flowKeyPresent: true }]);
  assert.equal(w.timers.size, 0);
  assert.equal(w.apiFetches.length, 0);
  assert.deepEqual(w.stored, { clientId: w.stored.clientId });
});

for (const phase of ['before-proof', 'before-confirmation']) {
  test('an early command closes the socket ' + phase, async () => {
    const w = await worker({ autoPair: false, token: COOKIE_SESSION });
    if (phase === 'before-proof') w.socket.open();
    else await w.socket.verify();
    const before = w.socket.wire.slice();
    await w.socket.receive({ method: 'api_request', id: 'early' });
    assert.equal(w.socket.readyState, 3);
    assert.equal((await w.panel('STATUS')).connected, false);
    assert.deepEqual(w.socket.wire, before);
    assert.deepEqual(w.requests, []);
    assert.deepEqual(w.apiFetches, []);
    assert.ok(w.alarms.has('reconnect'));
  });
}

test('invalid or unrecognized peer messages release only the initial challenge', async () => {
  const challenge = 'b2'.repeat(32);
  for (const message of [{ type: 'paired' }, { type: 'callback_config', secret: 'local' },
    { challenge, proof: 'invalid' }, { challenge, proof: 'b7'.repeat(32) }]) {
    const w = await worker({ autoPair: false, token: COOKIE_SESSION });
    const hello = w.socket.open();
    await w.socket.receive(message);
    assert.deepEqual(w.socket.wire, [hello]);
    assert.equal(w.socket.readyState, 3);
    assert.equal((await w.panel('STATUS')).connected, false);
    assert.deepEqual(w.requests, []);
    assert.deepEqual(w.createdTabs, []);
  }
});

test('heartbeat starts only after pairing and ends on disconnect or socket loss', async () => {
  const w = await worker({ autoPair: false });
  await w.socket.verify();
  assert.equal(w.intervals.size, 0);
  await w.socket.receive({ type: 'paired' });
  assert.equal(w.intervals.size, 1);
  const [[tick, interval]] = w.intervals;
  assert.ok(interval > 0 && interval < 30000);
  tick();
  const old = w.socket;
  assert.deepEqual(old.frames.slice(1), [{ type: 'ping' }]);
  await w.panel('DISCONNECT');
  assert.equal(w.intervals.size, 0);
  await w.panel('RECONNECT');
  await w.reconnect();
  tick(); // Already queued by the previous connection.
  assert.equal(old.frames.length, 2);
  assert.equal(w.frames.length, 1);
  assert.equal(w.intervals.size, 1);
  w.socket.close();
  assert.equal(w.intervals.size, 0);
});

test('disconnect during pairing prevents late confirmation from registering the client', async () => {
  const w = await worker({ autoPair: false, token: COOKIE_SESSION });
  const old = w.socket;
  await old.verify();
  await w.panel('DISCONNECT');
  await old.receive({ type: 'paired' });
  assert.deepEqual(old.frames, []);
  assert.equal((await w.panel('STATUS')).connected, false);
  assert.equal(w.alarms.has('reconnect'), false);
  assert.equal(w.timers.size, 0);
});

test('a silent listener times out and schedules a fresh connection', async () => {
  const w = await worker({ autoPair: false });
  const hello = w.socket.open();
  const [[timeout, delay]] = w.timers;
  assert.equal(delay, 10000);
  timeout();
  assert.deepEqual(w.socket.wire, [hello]);
  assert.equal(w.socket.readyState, 3);
  assert.ok(w.alarms.has('reconnect'));
  await w.reconnect();
  assert.equal((await w.panel('STATUS')).connected, true);
});

test('manual disconnect blocks stale commands and automatic reconnect until resumed', async () => {
  const w = await worker({ token: COOKIE_SESSION });
  const old = w.socket;
  assert.deepEqual(await w.panel('DISCONNECT'), { ok: true });
  assert.equal(w.stored.manualDisconnect, true);
  assert.equal(old.readyState, 3);
  assert.equal((await w.panel('STATUS')).connected, false);
  await w.alarm('reconnect');
  await w.alarm('keepAlive');
  assert.equal(w.sockets.length, 1);
  const resumed = await worker({ stored: w.stored, autoPair: false });
  assert.equal(resumed.sockets.length, 0);
  assert.equal((await resumed.panel('STATUS')).manualDisconnect, true);

  assert.deepEqual(await w.panel('RECONNECT'), { ok: true });
  await w.reconnect();
  assert.equal(w.stored.manualDisconnect, false);
  assert.equal(w.frames[0].flowKeyPresent, false);
  await old.receive({ method: 'api_request', id: 'stale' });
  await w.socket.receive({ method: 'api_request', id: 'new' });
  assert.deepEqual(w.requests, ['new']);
});

for (const reconnectFirst of [false, true]) {
  test(`a session check started before disconnect is ignored (reconnected: ${reconnectFirst})`, { timeout: 2000 }, async () => {
    const w = await worker();
    let release, notify;
    const waiting = new Promise(done => { notify = done; });
    const finish = new Promise(done => { release = done; });
    const execute = w.context.chrome.scripting.executeScript;
    w.context.chrome.scripting.executeScript = async options => {
      if (options.func.name === 'pageCookieFetch') {
        notify();
        await finish;
      }
      return execute(options);
    };
    const pending = w.socket.receive({ method: 'force_refresh', force: true });
    await waiting;
    await w.panel('DISCONNECT');
    const reconnect = async () => {
      await w.panel('RECONNECT');
      await w.reconnect();
    };
    if (reconnectFirst) await reconnect();
    release();
    await pending;
    assert.equal((await w.panel('STATUS')).flowKeyPresent, false);
    if (!reconnectFirst) await reconnect();
    assert.deepEqual(w.frames, [{ type: 'extension_ready', clientId: 'test-client', flowKeyPresent: false }]);
  });
}

test('an extension tab or foreign sender cannot impersonate the side panel', async () => {
  const w = await worker();
  for (const sender of [{ id: 'invalid' }, { id: EXTENSION_ID, tab: { id: 1 } }]) {
    assert.equal(await w.panel('DISCONNECT', sender), undefined);
    assert.equal(await w.panel('STATUS', sender), undefined);
    assert.equal(await w.panel('REFRESH_TOKEN', sender), undefined);
  }
  assert.equal((await w.panel('STATUS')).connected, true);
  assert.deepEqual(w.apiFetches, []);
});

test('re-pairing delivers an unacknowledged reply without repeating its provider request', async () => {
  const w = await worker({ stubApi: false, token: COOKIE_SESSION });
  const command = { id: 'one-shot', method: 'api_request', params: {
    url: 'https://aisandbox-pa.googleapis.com/v1/projects/p/flowMedia:batchGenerateImages',
    method: 'POST', body: { requests: [] },
  } };
  await w.socket.receive(command);
  assert.equal(w.apiFetches.length, 1);
  const reply = w.frames.find(frame => frame.id === command.id);
  assert.equal(reply.status, 200);
  assert.deepEqual(w.session.responseOutbox[command.id].msg, reply);
  assert.equal(w.stored.responseOutbox, undefined);

  const previous = w.socket;
  previous.close();
  await w.context.connectToAgent();
  await w.socket.verify();
  assert.deepEqual(w.frames, []);
  await w.socket.receive({ type: 'paired' });
  assert.deepEqual(w.frames.slice(1), [reply]);
  await previous.receive({ type: 'ack', id: command.id });
  await w.socket.receive({ type: 'ack', id: 'unrelated' });
  assert.ok(w.session.responseOutbox[command.id]);
  await w.socket.receive({ type: 'ack', id: command.id });
  assert.deepEqual(w.session.responseOutbox, {});
  w.socket.close();
  await w.reconnect();
  assert.equal(w.frames.length, 1);
  assert.equal(w.apiFetches.length, 1);
});

test('queued outbox alarm cannot release a pending reply before successful pairing', async () => {
  const reply = { id: 'receipt', result: { state: 'idle' } };
  const session = { responseOutbox: { receipt: { msg: reply, nextAt: 0, attempts: 0 } } };
  const w = await worker({ session, autoPair: false });
  await w.socket.verify();
  await w.alarm('flushOutbox');
  await w.alarm('keepAlive');
  assert.equal(w.socket.wire.length, 2);
  assert.equal(w.sockets.length, 1);
  await w.socket.receive({ type: 'paired' });
  assert.deepEqual(w.frames.slice(1), [reply]);
  await w.socket.receive({ type: 'ack', id: 'receipt' });
  await w.alarm('flushOutbox');
  assert.deepEqual(w.frames.slice(1), [reply]);
  assert.deepEqual(session.responseOutbox, {});
});

test('service worker restart releases pending responses only after another successful pairing', async () => {
  const w = await worker();
  await w.socket.receive({ method: 'get_status', id: 'pending' });
  const reply = w.frames.find(frame => frame.id === 'pending');
  assert.ok(reply);
  w.socket.close();
  const restored = await worker({ stored: w.stored, session: w.session, autoPair: false });
  restored.socket.open();
  await restored.socket.receive({ type: 'ack', id: 'pending' });
  assert.deepEqual(restored.frames, []);
  assert.ok(restored.session.responseOutbox.pending);
  await restored.reconnect();
  assert.deepEqual(restored.frames.slice(1), [reply]);
  await restored.socket.receive({ type: 'ack', id: 'pending' });
  assert.deepEqual(restored.session.responseOutbox, {});
});
