// Flow Agent for Flow Takes. The extension connects only to the local runtime.
// Provider sign-in stays inside the browser. No page or header interception.

let ws = null;
let flowKey = null;
let flowAuthUser = '0';
let state = 'off'; // off | idle | running
let manualDisconnect = false;
let disconnectEpoch = 0;
let extensionClientId = '';
let metrics = {
  tokenCapturedAt: null,
  requestCount: 0,   // captcha-consuming requests only (gen image/video/upscale)
  successCount: 0,
  failedCount: 0,
  lastError: null,
};

// ─── Startup ────────────────────────────────────────────────

let initialization;
function ensureInitialized() {
  if (!initialization) initialization = init().catch((error) => {
    initialization = null;
    console.error('[Flow Agent] Initialization failed:', error);
  });
  return initialization;
}

chrome.runtime.onInstalled.addListener(ensureInitialized);
chrome.runtime.onStartup.addListener(ensureInitialized);
chrome.alarms.onAlarm.addListener(async (alarm) => {
  await ensureInitialized();
  if (alarm.name === 'reconnect') connectToAgent();
  if (alarm.name === 'keepAlive') keepAlive();
  if (alarm.name === 'flushOutbox') flushOutbox();
  if (alarm.name === 'closeIdleFlowTab') await closeIdleFlowTab();
});

async function init() {
  if (chrome.sidePanel?.setPanelBehavior) {
    try {
      await chrome.sidePanel.setPanelBehavior({ openPanelOnActionClick: true });
    } catch (error) {
      console.warn('[Flow Agent] Side Panel click behavior unavailable:', error.message);
    }
  }
  // Remove state belonging to the old multi-host extension on upgrade.
  await chrome.storage.local.remove(['customServerIp', 'flowKey', 'flowAuthUser',
    'callbackSecret', 'callbackUrl', 'requestLog', 'responseOutbox', 'metrics']);
  manualDisconnect = (await chrome.storage.local.get('manualDisconnect')).manualDisconnect === true;
  await loadOutbox();
  connectToAgent();
  // 0.5 min is Chrome's minimum alarm period — anything lower is silently clamped.
  chrome.alarms.create('keepAlive', { periodInMinutes: 0.5 });
  // Retry any responses left undelivered by a previous worker lifetime.
  chrome.alarms.create('flushOutbox', { periodInMinutes: 0.5 });
  flushOutbox();
}

ensureInitialized();

// Only use the signed-in Flow site. Do not redirect or close user-owned tabs.
const FLOW_WORK_TAB_URLS = [
  'https://flow.google.com/*',
];
const FLOW_URL = 'https://flow.google.com/';
let workTabId = null;
let flowTabOpening = null;
let workTabCreatedByExtension = false;

function scheduleFlowTabClose() {
  if (workTabCreatedByExtension) {
    chrome.alarms.create('closeIdleFlowTab', { delayInMinutes: 2 });
  }
}

async function closeIdleFlowTab() {
  if (!workTabId || !workTabCreatedByExtension) return;
  if (state === 'running') {
    scheduleFlowTabClose();
    return;
  }
  const tabId = workTabId;
  workTabId = null;
  workTabCreatedByExtension = false;
  try {
    const tab = await chrome.tabs.get(tabId);
    // A tab that was activated or navigated elsewhere belongs to the user.
    if (!tab.active && isFlowUrl(tab.url) && !tab.pendingUrl) await chrome.tabs.remove(tabId);
  } catch { /* tab was already closed */ }
}

function isFlowUrl(url) {
  return typeof url === 'string' && url.startsWith(FLOW_URL);
}

async function waitForTabComplete(tabId, maxWaitMs = 10000) {
  return new Promise((resolve) => {
    const start = Date.now();
    function listener(updatedTabId, changeInfo, tab) {
      if (updatedTabId === tabId && changeInfo.status === 'complete') {
        chrome.tabs.onUpdated.removeListener(listener);
        resolve(tab);
      }
    }
    chrome.tabs.onUpdated.addListener(listener);
    setTimeout(() => {
      chrome.tabs.onUpdated.removeListener(listener);
      chrome.tabs.get(tabId).then(resolve).catch(() => resolve(null));
    }, maxWaitMs);
  });
}

// Finds/wakes/creates the Flow tab. Returns
// the tab, or null if it couldn't be opened.
async function _getOrOpenFlowTab() {
  if (workTabId !== null) {
    try {
      const tab = await chrome.tabs.get(workTabId);
      if (!isFlowUrl(tab?.url) || (tab.pendingUrl && !isFlowUrl(tab.pendingUrl))) {
        throw new Error('Flow tab closed or navigated away');
      }
      if (tab.active) workTabCreatedByExtension = false;
      scheduleFlowTabClose();
      return tab;
    } catch (e) {
      workTabId = null; // closed by the user — fall through and open fresh
      workTabCreatedByExtension = false;
    }
  }

  const tabs = (await chrome.tabs.query({ url: FLOW_WORK_TAB_URLS }))
    .filter(tab => isFlowUrl(tab.url) && (!tab.pendingUrl || isFlowUrl(tab.pendingUrl)));
  if (tabs.length) {
    workTabId = tabs[0].id;
    workTabCreatedByExtension = false;
    return tabs[0];
  }

  const createdTab = await chrome.tabs.create({ url: FLOW_URL, active: false });
  workTabId = createdTab.id;
  workTabCreatedByExtension = true;
  await waitForTabComplete(workTabId);
  await sleep(1500);

  scheduleFlowTabClose();
  return createdTab;
}

async function getOrOpenFlowTab() {
  if (flowTabOpening) return flowTabOpening;
  flowTabOpening = _getOrOpenFlowTab();
  try {
    return await flowTabOpening;
  } finally {
    flowTabOpening = null;
  }
}

let flowApiKey = null;
let flowApiKeyOrigin = null;

async function getFlowApiKey(force = false) {
  const tab = await getOrOpenFlowTab();
  if (!tab?.id) throw new Error('FLOW_TAB_UNAVAILABLE');

  const tabUrl = tab.url || tab.pendingUrl || FLOW_URL;
  let origin = '';
  try {
    origin = new URL(tabUrl).origin;
  } catch {}

  if (!force && flowApiKey && flowApiKeyOrigin === origin) return flowApiKey;

  try {
    const results = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      world: 'MAIN',
      func: () => {
        const html = document.documentElement?.innerHTML || '';
        const matches = html.match(/AIza[0-9A-Za-z_-]{30,50}/g) || [];
        return matches[0] || null;
      },
    });
    const currentKey = results?.[0]?.result || null;
    if (currentKey) {
      flowApiKey = currentKey;
      flowApiKeyOrigin = origin;
      console.log(`[Flow Agent] Captured current Flow API key for ${origin || 'active Flow tab'}`);
      return currentKey;
    }
  } catch (error) {
    console.warn('[Flow Agent] Failed to capture Flow API key from page:', error?.message || error);
  }

  throw new Error('FLOW_CLIENT_UNAVAILABLE');
}

// This timestamp describes the last account check, never a saved credential.
function isTokenFresh() {
  if (flowKey !== FLOW_COOKIE_SESSION || !metrics.tokenCapturedAt) return false;
  const ageMs = Date.now() - metrics.tokenCapturedAt;
  return ageMs < 50 * 60 * 1000; // 50 minutes
}

let flowAuthError = null;

// ─── Cookie-authenticated Flow API (runs inside a flow.google.com tab) ──────
// Google disabled the Labs bearer endpoint (labs.google/fx/api/auth/session
// now answers 410). The Flow web app authenticates with the signed-in Google
// cookies instead: SAPISIDHASH + the public web API key, sent from the
// flow.google.com origin to the *.clients6.google.com API hosts. All Flow API
// traffic is therefore executed in the MAIN world of a Flow tab, and flowKey is
// now only a marker meaning "a signed-in Flow session was verified".
const FLOW_COOKIE_SESSION = 'flow-cookie-session';
const FLOW_API_HOST_MAP = {
  'aisandbox-pa.googleapis.com': 'aisandbox-pa.clients6.google.com',
  'aisandbox-pa.sandbox.googleapis.com': 'aisandbox-pa.sandbox.clients6.google.com',
};
const RECAPTCHA_PLACEHOLDER = '__FLOW_AGENT_RECAPTCHA__';

function toCookieApiUrl(rawUrl) {
  const parsed = new URL(rawUrl);
  parsed.hostname = FLOW_API_HOST_MAP[parsed.hostname] || parsed.hostname;
  parsed.searchParams.delete('key'); // the key travels as X-Goog-Api-Key
  return parsed.toString();
}

async function runInFlowTab(func, args) {
  const tab = await getOrOpenFlowTab();
  if (!tab?.id) throw new Error('FLOW_TAB_UNAVAILABLE');
  if (tab.status !== 'complete') await waitForTabComplete(tab.id);
  const results = await chrome.scripting.executeScript({
    target: { tabId: tab.id },
    world: 'MAIN',
    args,
    func,
  });
  const result = results?.[0]?.result;
  if (!result) throw new Error('FLOW_TAB_SCRIPT_NO_RESULT');
  return result;
}

// Executed in the page. Must stay self-contained (no closure variables).
async function pageCookieFetch(url, method, contentType, bodyText, apiKey, authUser) {
  try {
    const match = document.cookie.match(/(?:^|; )SAPISID=([^;]+)/)
      || document.cookie.match(/(?:^|; )__Secure-3PAPISID=([^;]+)/);
    if (!match) return { status: 401, text: '', error: 'GOOGLE_SIGN_IN_REQUIRED' };
    const ts = Math.floor(Date.now() / 1000);
    const digest = await crypto.subtle.digest(
      'SHA-1', new TextEncoder().encode(`${ts} ${match[1]} ${location.origin}`));
    const hex = Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, '0')).join('');
    const urlMatch = location.pathname.match(/^\/u\/(\d+)(?:\/|$)/)
      || location.search.match(/[?&]authuser=(\d+)/);
    const resolvedAuthUser = authUser != null ? String(authUser) : (urlMatch ? urlMatch[1] : '0');
    const headers = {
      Authorization: `SAPISIDHASH ${ts}_${hex}`,
      'X-Goog-AuthUser': resolvedAuthUser,
      'X-Goog-Api-Key': apiKey,
    };
    if (bodyText != null) headers['Content-Type'] = contentType || 'text/plain;charset=UTF-8';
    const response = await fetch(url, {
      method,
      headers,
      credentials: 'include',
      body: bodyText == null ? undefined : bodyText,
    });
    return { status: response.status, text: await response.text() };
  } catch (error) {
    return { status: 0, text: '', error: String(error?.message || error) };
  }
}

// Executed in the page. Calls one Flow batchexecute RPC with the page's own
// session parameters and returns the decoded payload.
async function pageBatchExecute(rpcid, argsJson) {
  try {
    const wiz = window.WIZ_global_data;
    if (!wiz?.SNlM0e) return { status: 0, error: 'FLOW_PAGE_NOT_READY' };
    const query = new URLSearchParams({
      rpcids: rpcid,
      'source-path': location.pathname,
      bl: wiz.cfb2h || '',
      'f.sid': wiz.FdrFJe || '',
      hl: 'en',
      _reqid: String(100000 + Math.floor(Math.random() * 900000)),
      rt: 'c',
    });
    const body = new URLSearchParams({
      'f.req': JSON.stringify([[[rpcid, argsJson, null, 'generic']]]),
      at: wiz.SNlM0e,
    });
    const prefix = (location.pathname.match(/^\/u\/\d+/) || [''])[0];
    const response = await fetch(`${prefix}/_/AiSandboxAngularFrontend/data/batchexecute?${query}`, {
      method: 'POST',
      credentials: 'include',
      headers: {
        'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8',
        'X-Same-Domain': '1',
      },
      body,
    });
    const text = await response.text();
    for (const line of text.split('\n')) {
      if (!line.startsWith('[[') || !line.includes('"wrb.fr"')) continue;
      for (const entry of JSON.parse(line)) {
        if (entry[0] !== 'wrb.fr' || entry[1] !== rpcid) continue;
        return {
          status: response.status,
          data: entry[2] ? JSON.parse(entry[2]) : null,
          error: entry[2] ? null : (entry[5] ? JSON.stringify(entry[5]) : 'RPC_EMPTY_RESPONSE'),
        };
      }
    }
    return { status: response.status, error: `RPC_NO_RESULT: ${text.slice(0, 300)}` };
  } catch (error) {
    return { status: 0, error: String(error?.message || error) };
  }
}

function authUserFromUrl(rawUrl) {
  try {
    const parsed = new URL(rawUrl);
    const pathMatch = parsed.pathname.match(/^\/u\/(\d+)(?:\/|$)/);
    if (pathMatch) return pathMatch[1];
    const queryMatch = parsed.searchParams.get('authuser');
    if (queryMatch && /^\d+$/.test(queryMatch)) return queryMatch;
  } catch {}
  return null;
}

async function flowCookieFetch(url, method, body, contentType, authUser = flowAuthUser) {
  const apiKey = await getFlowApiKey();
  const bodyText = method === 'GET' || body == null
    ? null
    : (typeof body === 'string' ? body : JSON.stringify(body));
  const result = await runInFlowTab(pageCookieFetch,
    [toCookieApiUrl(url), method || 'POST', contentType || null, bodyText, apiKey, String(authUser ?? flowAuthUser ?? '0')]);
  if (result.error && !result.status) throw new Error(result.error);
  return result;
}

async function flowBatchExecute(rpcid, args) {
  return runInFlowTab(pageBatchExecute, [rpcid, JSON.stringify(args)]);
}

function fillRecaptchaPlaceholder(value, token) {
  if (value === RECAPTCHA_PLACEHOLDER) return token;
  if (Array.isArray(value)) return value.map((v) => fillRecaptchaPlaceholder(v, token));
  if (value && typeof value === 'object') {
    return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, fillRecaptchaPlaceholder(v, token)]));
  }
  return value;
}

// Verifies that the Flow tab holds a signed-in Google session able to call
// the Flow API. Only check the selected account.
async function verifyFlowCookieSession(epoch = disconnectEpoch) {
  if (manualDisconnect || epoch !== disconnectEpoch) return false;
  if (isTokenFresh()) return true;
  try {
    flowAuthError = null;
    const tab = await getOrOpenFlowTab();
    const urlAuthUser = authUserFromUrl(tab?.url || tab?.pendingUrl || '');
    const candidate = urlAuthUser || '0';
    const result = await flowCookieFetch('https://aisandbox-pa.googleapis.com/v1/credits', 'GET', null, null, candidate);
    if (manualDisconnect || epoch !== disconnectEpoch) return false;
    if (result.status === 200) {
      flowAuthUser = candidate;
      flowKey = FLOW_COOKIE_SESSION;
      metrics.tokenCapturedAt = Date.now();
      return true;
    }
    flowAuthError = result.status === 401 ? 'GOOGLE_SIGN_IN_REQUIRED' : 'FLOW_SESSION_HTTP_' + result.status;
  } catch (e) {
    flowAuthError = `FLOW_SESSION_UNAVAILABLE: ${e.message || e}`;
  }
  console.warn('[Flow Agent] Flow cookie session check failed:', flowAuthError);
  return false;
}


// ─── WebSocket to Agent ─────────────────────────────────────

async function invalidateFlowKey() {
  flowKey = null;
  metrics.tokenCapturedAt = null;

}

let authRefresh = null;
async function refreshFlowAuth(force = false) {
  if (authRefresh) return authRefresh;
  if (isTokenFresh() && !force) {
    sendToAgent({ type: 'session_ready' });
    return true;
  }
  const epoch = disconnectEpoch;
  const pending = (async () => {
    await invalidateFlowKey();
    const captured = await verifyFlowCookieSession(epoch);
    if (manualDisconnect || epoch !== disconnectEpoch) return false;
    sendToAgent({ type: flowKey ? 'session_ready' : 'session_unavailable' });
    return captured && !!flowKey;
  })();
  authRefresh = pending;
  try {
    return await pending;
  } finally {
    if (authRefresh === pending) authRefresh = null;
  }
}

async function handleAgentCommand(msg) {
  if (manualDisconnect) return;
  if (msg.method === 'api_request') {
    await handleApiRequest(msg);
  } else if (msg.method === 'get_media_url') {
    await handleGetMediaUrl(msg);
  } else if (msg.method === 'flow_rpc') {
    await handleFlowRpc(msg);
  } else if (msg.method === 'upload_video') {
    await handleUploadVideo(msg);
  } else if (msg.method === 'get_status') {
    sendToAgent({
      id: msg.id,
      result: {
        state,
        flowKeyPresent: isTokenFresh(),
        manualDisconnect,
        tokenAge: metrics.tokenCapturedAt ? Date.now() - metrics.tokenCapturedAt : null,
        metrics,
      },
    });
  } else if (msg.method === 'refresh_flow_tab' || msg.method === 'force_refresh') {
    const ok = await refreshFlowAuth(msg.force === true || msg.method === 'force_refresh');
    if (msg.id) sendToAgent({ id: msg.id, ok,
      error: ok ? null : (flowAuthError || 'FLOW_AUTH_CAPTURE_FAILED') });
  } else if (msg.type === 'pong') {
    // keepalive response
  }
}

// The unpacked folder gets one private pairing key from Flow Takes setup.
// Only a fresh challenge is sent before the server proves it knows that key.
function hex(bytes) {
  return Array.from(new Uint8Array(bytes), b => b.toString(16).padStart(2, '0')).join('');
}

async function openPairedSocket() {
  const config = await fetch(chrome.runtime.getURL('pairing.json'), { cache: 'no-store' });
  const { key, port } = await config.json();
  if (typeof key !== 'string' || !/^[a-f0-9]{64}$/.test(key) ||
      !Number.isInteger(port) || port < 1024 || port > 65535) throw new Error('Invalid local pairing');
  const utf8 = new TextEncoder();
  const shared = await crypto.subtle.importKey('raw', utf8.encode(key),
    { name: 'HMAC', hash: 'SHA-256' }, false, ['sign', 'verify']);
  if (manualDisconnect) return;

  const socket = new WebSocket('ws://127.0.0.1:' + port + '/ws');
  ws = socket;
  const hello = hex(crypto.getRandomValues(new Uint8Array(32)));
  const timer = setTimeout(() => { if (!socket.paired) socket.close(); }, 10000);
  let heartbeat;
  const current = () => ws === socket && !manualDisconnect && socket.readyState === WebSocket.OPEN;
  let stage = 'opening';

  socket.onopen = () => {
    if (!current()) return;
    stage = 'verify';
    socket.send(hello);
  };
  socket.onmessage = async ({ data }) => {
    if (!current()) return;
    try {
      const msg = JSON.parse(data);
      if (stage === 'verify') {
        stage = 'checking';
        if (![msg.challenge, msg.proof].every(s => typeof s === 'string' && /^[a-f0-9]{64}$/.test(s))) {
          throw new Error('Server identity missing');
        }
        const proof = Uint8Array.from(msg.proof.match(/../g), pair => parseInt(pair, 16));
        const context = hello + '/' + msg.challenge;
        if (!await crypto.subtle.verify('HMAC', shared, proof, utf8.encode('flow-takes/server/' + context))) {
          throw new Error('Server identity mismatch');
        }
        const reply = await crypto.subtle.sign('HMAC', shared, utf8.encode('flow-takes/extension/' + context));
        if (!current()) return;
        stage = 'confirm';
        socket.send(hex(reply));
        return;
      }
      if (stage === 'confirm' && msg.type === 'paired') {
        stage = 'registering';
        const storage = await chrome.storage.local.get(['clientId']);
        const id = storage.clientId || 'client-' + crypto.randomUUID();
        if (!storage.clientId) await chrome.storage.local.set({ clientId: id });
        if (!current()) return;
        extensionClientId = id;
        socket.send(JSON.stringify({ type: 'extension_ready', clientId: id, flowKeyPresent: isTokenFresh() }));
        clearTimeout(timer);
        socket.paired = true;
        // Keep a verified connection alive during long-running jobs.
        heartbeat = setInterval(() => { if (current()) socket.send('{"type":"ping"}'); }, 20000);
        stage = 'ready';
        chrome.alarms.clear('reconnect');
        setState('idle');
        flushOutbox(true);
        return;
      }
      if (stage !== 'ready') throw new Error('Unpaired connection');
      if (msg.type === 'ack') {
        if (Object.hasOwn(outbox, msg.id)) {
          delete outbox[msg.id];
          persistOutbox();
        }
      } else {
        await handleAgentCommand(msg);
      }
    } catch {
      if (!socket.paired) {
        metrics.lastError = 'PAIRING_FAILED';
        socket.close();
      } else {
        console.error('[Flow Agent] Invalid local command or response');
      }
    }
  };
  socket.onclose = () => {
    clearTimeout(timer);
    if (heartbeat) clearInterval(heartbeat);
    if (ws !== socket) return;
    ws = null;
    setState('off');
    if (!manualDisconnect) scheduleReconnect();
  };
  socket.onerror = () => { metrics.lastError = 'WS_ERROR'; };
}

let connecting = null;
async function connectToAgent() {
  if (manualDisconnect || ws) return;
  if (!connecting) {
    connecting = openPairedSocket().catch(() => {
      metrics.lastError = 'PAIRING_FAILED';
      if (!manualDisconnect) scheduleReconnect();
    }).finally(() => { connecting = null; });
  }
  return connecting;
}

function paired() {
  return !manualDisconnect && ws?.readyState === WebSocket.OPEN && ws.paired === true;
}

function scheduleReconnect() {
  chrome.alarms.create('reconnect', { delayInMinutes: 0.5 });
}

function keepAlive() {
  if (paired()) ws.send(JSON.stringify({ type: 'ping' }));
  else connectToAgent();
}

function sendToAgent(msg) {
  if (msg.id) {
    outbox[msg.id] = { msg, nextAt: 0, attempts: 0 };
    persistOutbox();
    flushOutbox();
  } else if (paired()) {
    ws.send(JSON.stringify(msg));
  }
}

// Hold a response across service worker restarts until the same paired
// server acknowledges it. Never retry the actual provider operation.
let outbox = {};

async function loadOutbox() {
  const { responseOutbox } = await chrome.storage.session.get('responseOutbox');
  if (responseOutbox && typeof responseOutbox === 'object') outbox = responseOutbox;
}

function persistOutbox() {
  chrome.storage.session.set({ responseOutbox: outbox }).catch(() => {
    console.warn('[Flow Agent] Reply pending in memory only');
  });
}

function flushOutbox(reconnected = false) {
  if (!paired()) return;
  const now = Date.now();
  for (const entry of Object.values(outbox)) {
    if (!reconnected && entry.nextAt > now) continue;
    ws.send(JSON.stringify(entry.msg));
    entry.attempts++;
    entry.nextAt = now + Math.min(30000, 1000 * 2 ** entry.attempts);
  }
}

// Require the Flow page's own security checks. Never install scripts on its behalf.
let recaptchaSiteKey = null;
let recaptchaSiteKeyOrigin = null;

async function getFlowRecaptchaSiteKey(tabId, force = false) {
  const tab = await chrome.tabs.get(tabId);
  const tabUrl = tab?.url || tab?.pendingUrl || FLOW_URL;
  let origin = '';
  try {
    origin = new URL(tabUrl).origin;
  } catch {}

  if (!force && recaptchaSiteKey && recaptchaSiteKeyOrigin === origin) {
    return recaptchaSiteKey;
  }

  try {
    const results = await chrome.scripting.executeScript({
      target: { tabId },
      world: 'MAIN',
      func: () => {
        const html = document.documentElement?.innerHTML || '';
        const configured = html.match(/["']xZbWve["']\s*:\s*["']([^"']+)["']/)?.[1];
        if (configured?.startsWith('6L')) return configured;
        return (html.match(/6L[0-9A-Za-z_-]{30,80}/g) || [])[0] || null;
      },
    });
    const currentKey = results?.[0]?.result || null;
    if (currentKey) {
      recaptchaSiteKey = currentKey;
      recaptchaSiteKeyOrigin = origin;
      return currentKey;
    }
  } catch (error) {
    console.warn('[Flow Agent] Failed to capture reCAPTCHA site key from Flow page:', error?.message || error);
  }

  throw new Error('FLOW_VERIFICATION_UNAVAILABLE');
}

async function requestCaptchaFromFlowPage(tabId, pageAction) {
  const siteKey = await getFlowRecaptchaSiteKey(tabId);
  const results = await chrome.scripting.executeScript({
    target: { tabId },
    world: 'MAIN',
    args: [siteKey, pageAction],
    func: async (siteKey, action) => {
      if (!window.grecaptcha?.enterprise?.execute) throw new Error('FLOW_VERIFICATION_UNAVAILABLE');
      return await new Promise((resolve, reject) => {
        window.grecaptcha.enterprise.ready(async () => {
          try {
            resolve({
              token: await window.grecaptcha.enterprise.execute(siteKey, { action }),
            });
          } catch (error) {
            reject(error);
          }
        });
      });
    },
  });

  const result = results?.[0]?.result;
  if (!result?.token) throw new Error('RECAPTCHA_MAIN_WORLD_NO_TOKEN');
  return result;
}

async function requestCaptchaFromTab(tabId, requestId, pageAction) {
  const tab = await chrome.tabs.get(tabId);
  const tabUrl = tab?.url || tab?.pendingUrl || '';
  if (tabUrl.startsWith('https://flow.google.com')) {
    try {
      return await requestCaptchaFromFlowPage(tabId, pageAction);
    } catch (error) {
      throw new Error(`FLOW_MAIN_CAPTCHA: ${error?.message || String(error)}`);
    }
  }

  throw new Error('FLOW_TAB_UNAVAILABLE');
}

async function solveCaptcha(requestId, captchaAction) {
  const tab = await getOrOpenFlowTab();
  if (!tab) return { error: 'NO_FLOW_TAB' };

  try {
    const resp = await Promise.race([
      requestCaptchaFromTab(tab.id, requestId, captchaAction),
      new Promise((_, rej) => setTimeout(() => rej(new Error('CAPTCHA_TIMEOUT')), 30000)),
    ]);
    return resp;
  } catch (e) {
    return { error: e.message };
  }
}

// Executed in the Flow page (MAIN world). Uploads a video the way Flow's web
// app does: Scotty resumable upload to /upload/v1/flow/upload/video/{project},
// same-origin with the session cookies. Observed in Flow's bundle 2026-12-12.
async function pageScottyUploadVideo(projectId, b64, mimeType, fileName) {
  try {
    const bin = atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    const xsrf = (() => {
      for (const c of (document.cookie || '').split(';')) {
        const i = c.indexOf('=');
        if (i > 0 && c.slice(0, i).trim() === 'XSRF-TOKEN') {
          let v = c.slice(i + 1);
          try { v = decodeURIComponent(v); } catch (e) { /* keep raw */ }
          return v.replace(/^"|"$/g, '');
        }
      }
      return null;
    })();
    const base = {};
    if (xsrf) base['X-Framework-Xsrf-Token'] = xsrf;
    if (fileName) base['Slug'] = encodeURIComponent(fileName);
    const path = projectId
      ? `/upload/v1/flow/upload/video/${encodeURIComponent(projectId)}`
      : '/upload/v1/flow/upload/video/no-project';
    const start = await fetch(path, {
      method: 'POST',
      credentials: 'include',
      headers: Object.assign({}, base, {
        'X-Goog-Upload-Protocol': 'resumable',
        'X-Goog-Upload-Command': 'start',
        'X-Goog-Upload-Header-Content-Length': String(bytes.length),
        'X-Goog-Upload-Header-Content-Type': mimeType,
      }),
    });
    const uploadUrl = start.headers.get('X-Goog-Upload-URL');
    if (!uploadUrl) {
      const t = await start.text();
      return { status: start.status, error: `START_FAILED ${start.status}: ${t.slice(0, 500)}` };
    }
    const up = await fetch(uploadUrl, {
      method: 'POST',
      credentials: 'include',
      headers: Object.assign({}, base, {
        'X-Goog-Upload-Command': 'upload, finalize',
        'X-Goog-Upload-Offset': '0',
      }),
      body: bytes,
    });
    const text = await up.text();
    let data = null;
    try { data = JSON.parse(text); } catch (e) { data = null; }
    if (!up.ok || !data) {
      return { status: up.status, error: `UPLOAD_FAILED ${up.status}: ${text.slice(0, 800)}` };
    }
    return { status: up.status, data };
  } catch (e) {
    return { status: 0, error: `UPLOAD_ERROR: ${e && e.message || e}` };
  }
}

async function handleUploadVideo(msg) {
  const { id, params } = msg;
  const { projectId, b64, mimeType, fileName } = params || {};
  if (!b64) { sendToAgent({ id, error: 'MISSING_VIDEO_DATA' }); return; }
  setState('running');
  try {
    if (authRefresh) await authRefresh;
    if (!isTokenFresh() && !await refreshFlowAuth(true)) {
      sendToAgent({ id, status: 503, error: flowAuthError || 'NO_FLOW_KEY', auth_error: true });
      return;
    }
    const result = await runInFlowTab(pageScottyUploadVideo, [projectId || '', b64, mimeType || 'video/mp4', fileName || 'video.mp4']);
    if (!result || result.data == null) {
      sendToAgent({ id, status: (result && result.status) || 500, error: (result && result.error) || 'UPLOAD_FAILED' });
      return;
    }
    sendToAgent({ id, status: 200, data: result.data });
  } catch (e) {
    sendToAgent({ id, error: `UPLOAD_ERROR: ${e.message}` });
  } finally {
    setState('idle');
  }
}

// ─── Flow Music (flowmusic.app) ─────────────────────────────
// Flow Music keeps its Supabase session in cookies (sb-sb-auth-token.N). The
// extension no longer caches a token: each request runs in a flowmusic.app tab
// and reads the page's current access token from that cookie.
const FLOW_MUSIC_URL = 'https://www.flowmusic.app/';
const FLOW_MUSIC_TAB_URLS = ['https://www.flowmusic.app/*', 'https://flowmusic.app/*'];
let musicTabId = null;

async function getOrOpenFlowMusicTab() {
  if (musicTabId !== null) {
    try {
      const tab = await chrome.tabs.get(musicTabId);
      if (tab?.url && /^https:\/\/(www\.)?flowmusic\.app\//.test(tab.url)) return tab;
    } catch { /* closed */ }
    musicTabId = null;
  }
  const tabs = await chrome.tabs.query({ url: FLOW_MUSIC_TAB_URLS });
  if (tabs.length) {
    musicTabId = tabs[0].id;
    return tabs[0];
  }
  const created = await chrome.tabs.create({ url: FLOW_MUSIC_URL, active: false });
  musicTabId = created.id;
  await waitForTabComplete(created.id);
  await sleep(1500);
  return created;
}

// Executed in the page. Self-contained. Reads the current Supabase access
// token from the session cookie on every call (the page keeps it refreshed),
// since /__api/conversation rejects cookie-only requests. In stream mode it
// reads the SSE job stream until completion and returns only the clip ids.
async function pageFlowMusicFetch(url, method, bodyText, streamMode) {
  try {
    const readAccessToken = () => {
      const chunks = document.cookie.split('; ')
        .filter((c) => /^sb-[^=]*auth-token(\.\d+)?=/.test(c))
        .sort((a, b) => {
          const n = (c) => Number((c.match(/auth-token\.(\d+)=/) || [0, -1])[1]);
          return n(a) - n(b);
        })
        .map((c) => decodeURIComponent(c.slice(c.indexOf('=') + 1)));
      let raw = chunks.join('');
      if (!raw) {
        const key = Object.keys(localStorage).find((k) => k.startsWith('sb-') && k.includes('auth-token'));
        raw = key ? localStorage.getItem(key) || '' : '';
      }
      if (raw.startsWith('base64-')) raw = atob(raw.slice(7).replace(/-/g, '+').replace(/_/g, '/'));
      try {
        const session = JSON.parse(raw);
        return session?.access_token || session?.currentSession?.access_token || null;
      } catch {
        return null;
      }
    };
    const token = readAccessToken();
    const headers = { 'content-type': 'application/json', accept: streamMode ? 'text/event-stream' : '*/*' };
    if (token) headers.authorization = `Bearer ${token}`;
    const response = await fetch(url, {
      method,
      credentials: 'include',
      headers,
      body: bodyText == null ? undefined : bodyText,
    });
    if (!streamMode || !response.ok) {
      return { status: response.status, text: await response.text() };
    }
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    const clipIds = [];
    let buffer = '';
    const started = Date.now();
    while (Date.now() - started < 110000) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      for (const m of buffer.matchAll(/"clip_id":\s*"([0-9a-f-]{36})"/g)) {
        if (!clipIds.includes(m[1])) clipIds.push(m[1]);
      }
      if (buffer.includes('event: complete') || buffer.includes('event: final')) break;
    }
    try { await reader.cancel(); } catch {}
    return { status: 200, text: JSON.stringify({ clip_ids: clipIds }) };
  } catch (error) {
    return { status: 0, text: '', error: String(error?.message || error) };
  }
}

async function flowMusicFetch(url, method, body) {
  const tab = await getOrOpenFlowMusicTab();
  if (!tab?.id) throw new Error('FLOW_MUSIC_TAB_UNAVAILABLE');
  const streamMode = url.includes('/__api/messages/') && url.includes('/stream');
  const bodyText = method === 'GET' || body == null ? null : JSON.stringify(body);
  const results = await chrome.scripting.executeScript({
    target: { tabId: tab.id },
    world: 'MAIN',
    args: [url, method, bodyText, streamMode],
    func: pageFlowMusicFetch,
  });
  const result = results?.[0]?.result;
  if (!result) throw new Error('FLOW_MUSIC_SCRIPT_NO_RESULT');
  if (result.error && !result.status) throw new Error(result.error);
  return result;
}

async function handleApiRequest(msg) {
  const { id, params } = msg;
  const { url, method, headers, body, captchaAction } = params;

  if (!url) {
    sendToAgent({ id, error: 'MISSING_URL' });
    return;
  }

  const isFlowMusic = url.startsWith('https://www.flowmusic.app/') || url.startsWith('https://flowmusic.app/');
  const isGoogleAi = url.startsWith('https://aisandbox-pa.googleapis.com/');

  if (!isGoogleAi && !isFlowMusic) {
    sendToAgent({ id, error: 'INVALID_URL' });
    return;
  }

  setState('running');
  const hasCaptcha = !!captchaAction;
  if (hasCaptcha) metrics.requestCount++;

  try {
    if (isFlowMusic) {
      const result = await flowMusicFetch(url, method || 'POST', body);
      let responseData;
      try {
        responseData = JSON.parse(result.text || '');
      } catch {
        responseData = result.text || '';
      }
      sendToAgent({ id, status: result.status, data: responseData });
      setState('idle');
      return;
    }

    // Google AI Sandbox requests
    // Refresh aged credentials before any generation/captcha request is sent.
    if (authRefresh) await authRefresh;
    if (!isTokenFresh() && !await refreshFlowAuth(true)) {
      sendToAgent({ id, status: 503, error: flowAuthError || 'NO_FLOW_KEY', auth_error: true });
      setState('idle');
      return;
    }
    // Step 1: Solve captcha if needed
    let captchaToken = null;
    if (captchaAction) {
      const captchaResult = await solveCaptcha(id, captchaAction);
      captchaToken = captchaResult?.token || null;
      if (!captchaToken) {
        // Cannot proceed without captcha — API will 403
        const err = captchaResult?.error || 'CAPTCHA_FAILED';
        console.error(`[Flow Agent] Captcha failed for ${captchaAction}: ${err}`);
        sendToAgent({ id, status: 403, error: `CAPTCHA_FAILED: ${err}` });
        if (hasCaptcha) { metrics.failedCount++; metrics.lastError = `CAPTCHA_FAILED: ${err}`; }
        setState('idle');
        return;
      }
    }

    // Step 2: Inject captcha token into body
    let finalBody = body;
    if (captchaToken && finalBody) {
      finalBody = JSON.parse(JSON.stringify(finalBody)); // deep clone
      if (finalBody.clientContext?.recaptchaContext) {
        finalBody.clientContext.recaptchaContext.token = captchaToken;
      }
      if (finalBody.requests && Array.isArray(finalBody.requests)) {
        for (const req of finalBody.requests) {
          if (req.clientContext?.recaptchaContext) {
            req.clientContext.recaptchaContext.token = captchaToken;
          }
        }
      }
    }

    // Step 3: Send the request from the Flow tab with the signed-in Google
    // cookies (SAPISIDHASH). The retired bearer token is no longer used.
    const contentType = headers?.['content-type'] || headers?.['Content-Type'] || null;
    const response = await flowCookieFetch(url, method || 'POST', finalBody, contentType);

    let responseData;
    const responseText = response.text || '';
    try {
      responseData = JSON.parse(responseText);
    } catch {
      responseData = responseText;
    }

    // A 401 means the Google session in Chrome is gone; force re-verification.
    if (response.status === 401) {
      console.warn('[Flow Agent] 401 UNAUTHENTICATED — Flow cookie session needs re-verification');
      await invalidateFlowKey();
      sendToAgent({ type: 'session_unavailable' });
    }

    sendToAgent({
      id,
      status: response.status,
      data: responseData,
    });

    if (response.status >= 200 && response.status < 300) {
      if (hasCaptcha) { metrics.successCount++; metrics.lastError = null; }
    } else {
      if (hasCaptcha) { metrics.failedCount++; metrics.lastError = `API_${response.status}`; }
    }
  } catch (e) {
    sendToAgent({
      id,
      status: 500,
      error: e.message || 'API_REQUEST_FAILED',
    });
    if (hasCaptcha) { metrics.failedCount++; metrics.lastError = 'REQUEST_FAILED'; }
  } finally {
    setState('idle');
  }
}

// kind ("image" | "video") picks the asset: a video's id also has an /image/
// thumbnail, so without a kind the first signed URL could be the poster frame.
function findSignedMediaUrl(value, mediaId, kind) {
  const prefix = kind ? `https://flow-content.google/${kind}/` : 'https://flow-content.google/';
  let found = null;
  JSON.stringify(value, (_key, v) => {
    if (!found && typeof v === 'string' && v.startsWith(prefix)
        && (!mediaId || v.includes(mediaId))) {
      found = v;
    }
    return v;
  });
  return found;
}

// Resolves a media id to its short-lived signed flow-content.google URL via
// Flow's own media RPC (the Labs TRPC redirect endpoint was retired).
async function handleGetMediaUrl(msg) {
  const { id, params } = msg;
  const mediaId = params?.media_id;
  if (!mediaId) { sendToAgent({ id, error: 'MISSING_MEDIA_ID' }); return; }
  try {
    const result = await flowBatchExecute('as29s', [mediaId]);
    const url = result.data ? findSignedMediaUrl(result.data, mediaId, params?.kind) : null;
    if (!url) {
      sendToAgent({ id, status: result.status || 500, error: `MEDIA_URL_FAILED: ${result.error || 'NO_URL'}` });
      return;
    }
    sendToAgent({ id, status: 200, result: { url } });
  } catch (error) {
    sendToAgent({ id, error: `MEDIA_URL_FAILED: ${error.message}` });
  }
}

// Runs one Flow batchexecute RPC in the Flow tab. When captchaAction is set,
// every RECAPTCHA_PLACEHOLDER string inside args is replaced by a fresh token.
async function handleFlowRpc(msg) {
  const { id, params } = msg;
  const { rpcid, args, captchaAction } = params || {};
  if (!rpcid || !Array.isArray(args)) { sendToAgent({ id, error: 'INVALID_RPC_REQUEST' }); return; }
  setState('running');
  try {
    if (authRefresh) await authRefresh;
    if (!isTokenFresh() && !await refreshFlowAuth(true)) {
      sendToAgent({ id, status: 503, error: flowAuthError || 'NO_FLOW_KEY', auth_error: true });
      return;
    }
    let finalArgs = args;
    if (captchaAction) {
      const captcha = await solveCaptcha(id, captchaAction);
      if (!captcha?.token) {
        sendToAgent({ id, status: 403, error: `CAPTCHA_FAILED: ${captcha?.error || 'NO_TOKEN'}` });
        return;
      }
      finalArgs = fillRecaptchaPlaceholder(args, captcha.token);
    }
    const result = await flowBatchExecute(rpcid, finalArgs);
    if (result.data == null) {
      sendToAgent({ id, status: result.status || 500, error: `RPC_FAILED: ${result.error || 'UNKNOWN'}` });
      return;
    }
    sendToAgent({ id, status: 200, data: result.data });
  } catch (error) {
    sendToAgent({ id, status: 500, error: `RPC_FAILED: ${error.message || error}` });
  } finally {
    setState('idle');
  }
}

// ─── State & Popup ──────────────────────────────────────────

function setState(newState) {
  state = manualDisconnect ? 'off' : newState;
  const badges = { idle: '●', running: '▶', off: '○' };
  const colors = { idle: '#22c55e', running: '#f59e0b', off: '#6b7280' };
  chrome.action.setBadgeText({ text: badges[state] || '' });
  chrome.action.setBadgeBackgroundColor({ color: colors[state] || '#000' });
  broadcastStatus();
}

function broadcastStatus() {
  chrome.runtime.sendMessage({ type: 'STATUS_PUSH' }).catch(() => { });
}

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  if (sender.id !== chrome.runtime.id || sender.tab) return false;
  if (msg.type === 'STATUS') {
    reply({
      connected: paired(),
      transport: paired() ? 'ws' : 'none',
      flowKeyPresent: isTokenFresh(),
      manualDisconnect,
      tokenAge: metrics.tokenCapturedAt ? Date.now() - metrics.tokenCapturedAt : null,
      metrics: {
        requestCount: metrics.requestCount,
        successCount: metrics.successCount,
        failedCount: metrics.failedCount,
        lastError: metrics.lastError,
      },
      state,
      clientId: extensionClientId,
    });
  }

  if (msg.type === 'DISCONNECT') {
    manualDisconnect = true;
    disconnectEpoch++;
    authRefresh = null;
    metrics.tokenCapturedAt = null;
    chrome.storage.local.set({ manualDisconnect });
    flowKey = null;
    const socket = ws;
    ws = null;
    if (socket) socket.close();
    setState('off');
    reply({ ok: true });
    return true;
  }

  if (msg.type === 'RECONNECT') {
    manualDisconnect = false;
    chrome.storage.local.set({ manualDisconnect });
    connectToAgent();
    reply({ ok: true });
    return true;
  }

  if (msg.type === 'OPEN_FLOW_TAB') {
    chrome.tabs.query({
      url: FLOW_WORK_TAB_URLS,
    }).then((tabs) => {
      if (tabs.length) {
        chrome.tabs.update(tabs[0].id, { active: true });
        reply({ ok: true, tabId: tabs[0].id });
      } else {
        chrome.tabs.create({ url: FLOW_URL })
          .then((tab) => reply({ ok: true, tabId: tab.id }))
          .catch((e) => reply({ error: e.message }));
      }
    }).catch((e) => reply({ error: e.message }));
    return true;
  }

  if (msg.type === 'REFRESH_TOKEN') {
    if (!paired()) { reply({ ok: false }); return true; }
    refreshFlowAuth(true)
      .then((ok) => reply(ok ? { ok: true } : { ok: false, error: 'FLOW_AUTH_BOOTSTRAP_FAILED' }))
      .catch((e) => reply({ error: e.message }));
    return true;
  }

  return false;
});

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}
