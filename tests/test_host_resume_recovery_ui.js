const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const app = fs.readFileSync('static/app.js', 'utf8');

function extractFunction(name) {
  const start = app.indexOf(`async function ${name}(`);
  assert.notEqual(start, -1, `${name} exists`);
  let depth = 0;
  for (let index = app.indexOf(') {', start) + 2; index < app.length; index += 1) {
    if (app[index] === '{') depth += 1;
    if (app[index] === '}' && --depth === 0) return app.slice(start, index + 1);
  }
  throw new Error(`unterminated ${name}`);
}

function notFound() {
  const error = new Error('Host session not found');
  error.status = 404;
  error.code = 'host_session_not_found';
  return error;
}

test('structured not-found refreshes the list and retries once with the refreshed session id', async () => {
  const calls = [];
  let refreshes = 0;
  const state = {
    hostPendingPrompts: new Map(), hostResumes: new Map([['stale-id', true]]),
    hostResumeAliases: new Map([['stale-id', 'fresh-id']]), hostSessionId: 'stale-id', hostSessions: [],
    hostSessionsView: false,
  };
  const controls = { stopRunBtn: { hidden: false, disabled: false } };
  const context = {
    state,
    api: async (path, options) => {
      calls.push({ path, options });
      if (options?.method === 'POST' && calls.filter((item) => item.options?.method === 'POST').length === 1) throw notFound();
      if (options?.method === 'POST') return { status: 'running' };
      return { status: 'completed', request_id: 'request-1', session_id: 'fresh-id' };
    },
    loadAllSessions: async () => {
      refreshes += 1;
      state.hostSessions = [{ session_id: 'fresh-id' }];
    },
    waitForHostSessionResume: async (id) => {
      assert.equal(id, 'fresh-id');
      return { status: 'completed', session_id: 'fresh-id' };
    },
    transferPendingHostPrompts: (from, to) => { if (state.hostSessionId === from) state.hostSessionId = to; },
    openHostSession: async () => {}, saveHostPendingPrompts() {},
    document: { querySelectorAll: () => [], createElement: (tag) => ({ tagName: tag, children: [], setAttribute() {}, appendChild(item) { this.children.push(item); } }) },
    $: (id) => id === 'messages' ? { appendChild() {}, scrollTop: 0, scrollHeight: 0 } : controls[id] || { textContent: '', hidden: false, disabled: false },
    renderUnonboardedHostSessions() {}, syncHostComposer() {},
    encodeURIComponent, Error, Map, Promise,
  };
  vm.runInNewContext(`${extractFunction('resumeHostSessionInBackground')}\nglobalThis.runResume = resumeHostSessionInBackground;`, context);

  await context.runResume('stale-id', 'continue', { requestId: 'request-1' });

  const posts = calls.filter((item) => item.options?.method === 'POST');
  assert.equal(refreshes, 3, 'recovery refreshes once, then completion and cleanup refresh the list');
  assert.equal(posts.length, 2, 'the request is retried only once');
  assert.match(posts[0].path, /stale-id\/resume$/);
  assert.match(posts[1].path, /fresh-id\/resume$/);
  assert.equal(state.hostSessionId, 'fresh-id');
  assert.equal(controls.stopRunBtn.hidden, true);
});

test('API errors preserve the structured host-session not-found code', async () => {
  const context = {
    state: { activeServerId: null },
    fetch: async () => ({ ok: false, status: 404, text: async () => JSON.stringify({
      code: 'host_session_not_found', error: 'Host session not found',
    }) }),
    showAuthDialog() {}, Error, JSON,
  };
  vm.runInNewContext(`${extractFunction('api')}\nglobalThis.callApi = api;`, context);

  await assert.rejects(context.callApi('/api/host-sessions/missing/resume'), (error) => {
    assert.equal(error.status, 404);
    assert.equal(error.code, 'host_session_not_found');
    assert.equal(error.message, 'Host session not found');
    return true;
  });
});

test('a refreshed list without the missing id shows a friendly error and retry action', async () => {
  const messages = { children: [], appendChild(item) { this.children.push(item); }, scrollTop: 0, scrollHeight: 1 };
  const made = [];
  class Element {
    constructor(tag) { this.tagName = tag; this.children = []; this.dataset = {}; this.className = ''; this.textContent = ''; }
    setAttribute() {}
    appendChild(child) { this.children.push(child); return child; }
    focus() {}
  }
  const state = { hostPendingPrompts: new Map(), hostResumes: new Map([['missing', true]]), hostResumeAliases: new Map(),
    hostSessionId: 'missing', hostSessions: [], hostSessionsView: false };
  const context = {
    state,
    api: async () => { throw notFound(); },
    loadAllSessions: async () => { state.hostSessions = []; },
    document: { querySelectorAll: () => [], createElement: (tag) => { const item = new Element(tag); made.push(item); return item; } },
    $: (id) => id === 'messages' ? messages : { value: '', focus() {}, hidden: false, disabled: false },
    saveHostPendingPrompts() {}, renderUnonboardedHostSessions() {}, syncHostComposer() {},
    encodeURIComponent, Error, Map, Promise,
  };
  vm.runInNewContext(`${extractFunction('resumeHostSessionInBackground')}\nglobalThis.runResume = resumeHostSessionInBackground;`, context);

  await context.runResume('missing', 'try again', { requestId: 'request-2' });

  const error = messages.children[0];
  assert.match(error.textContent, /no longer available/i);
  assert.equal(error.children[0].textContent, 'Retry');
});

test('a lost POST acknowledgement reconnects to the matching job without sending twice', async () => {
  let posts = 0;
  const prompt = { request_id: 'send-1', body: 'continue' };
  const state = { hostPendingPrompts: new Map([['s', [prompt]]]), hostResumes: new Map([['s', true]]),
    hostResumeAliases: new Map(), hostSessions: [], hostSessionId: 's' };
  const context = {
    state, $: () => ({}), saveHostPendingPrompts() {}, loadAllSessions: async () => {}, openHostSession: async () => {},
    api: async (_, options) => {
      if (options?.method === 'POST') { posts++; throw new TypeError('connection reset'); }
      return { status: 'running', request_id: 'send-1' };
    },
    waitForHostSessionResume: async (id, requestId) => {
      assert.equal(id, 's');
      assert.equal(requestId, 'send-1');
      return { session_id: id, reply: 'done' };
    },
  };
  vm.runInNewContext(extractFunction('resumeHostSessionInBackground'), context);
  await context.resumeHostSessionInBackground('s', prompt.body, { requestId: prompt.request_id });
  assert.equal(posts, 1);
  assert.equal(prompt.completed, true);
  assert.equal(prompt.partial_text, 'done');
});

test('temporary gateway failures retry reads without replaying writes or authentication failures', async () => {
  const replies = [502, 503, 504, 200, 502, 401, 502, 502, 502, 502];
  let signIns = 0;
  const context = {
    state: {}, setTimeout: (fn) => fn(), showAuthDialog: () => signIns++,
    fetch: async () => {
      const status = replies.shift();
      return { ok: status === 200, status, json: async () => ({ ready: true }), text: async () => '' };
    },
  };
  vm.runInNewContext(extractFunction('api'), context);
  assert.equal((await context.api('/api/v1/auth/status')).ready, true);
  await assert.rejects(context.api('/api/messages', { method: 'POST' }), { status: 502 });
  await assert.rejects(context.api('/api/servers'), { status: 401 });
  assert.equal(signIns, 1);
  await assert.rejects(context.api('/api/servers'), { status: 502 });
  assert.equal(replies.length, 0);
});
