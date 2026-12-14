const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.resolve(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'static/index.html'), 'utf8');
const app = fs.readFileSync(path.join(root, 'static/app.js'), 'utf8');

function extractFunction(name) {
  const start = app.indexOf(`async function ${name}(`);
  assert.notEqual(start, -1, `${name} exists`);
  let depth = 0;
  for (let index = app.indexOf('{', start); index < app.length; index += 1) {
    if (app[index] === '{') depth += 1;
    if (app[index] === '}' && --depth === 0) return app.slice(start, index + 1);
  }
  throw new Error(`unterminated ${name}`);
}

function harness(responses) {
  const elements = new Map();
  const calls = [];
  const context = {
    Boolean,
    Error,
    $: (id) => {
      if (!elements.has(id)) elements.set(id, { checked: false, disabled: false, textContent: '' });
      return elements.get(id);
    },
    api: async (url, options) => {
      calls.push({ url, options });
      const result = responses.shift();
      if (result instanceof Error) throw result;
      return result;
    },
  };
  vm.runInNewContext(`${extractFunction('refreshRemoteHostSessionsSetting')}\n${extractFunction('saveRemoteHostSessionsSetting')}\nglobalThis.refresh = refreshRemoteHostSessionsSetting; globalThis.save = saveRemoteHostSessionsSetting;`, context);
  return { context, calls, elements };
}

test('Server Settings loads the persisted toggle and saves changes through GET and POST', async () => {
  const h = harness([{ enabled: true, forced_off: false }, { enabled: false, forced_off: false }]);
  await h.context.refresh();
  assert.equal(h.calls[0].url, '/api/v1/host-remote');
  assert.equal(h.elements.get('remoteHostSessionsEnabled').checked, true);
  assert.equal(h.elements.get('remoteHostSessionsEnabled').disabled, false);
  assert.match(h.elements.get('remoteHostSessionsStatus').textContent, /Enabled/);

  h.elements.get('remoteHostSessionsEnabled').checked = false;
  await h.context.save();
  assert.equal(h.calls[1].url, '/api/v1/host-remote');
  assert.equal(h.calls[1].options.method, 'POST');
  assert.deepEqual(JSON.parse(h.calls[1].options.body), { enabled: false });
  assert.equal(h.elements.get('remoteHostSessionsEnabled').checked, false);
  assert.equal(h.elements.get('remoteHostSessionsEnabled').disabled, false);
  assert.match(h.elements.get('remoteHostSessionsStatus').textContent, /off/i);
});

test('forced-off setting disables the checkbox and failed saves restore server state', async () => {
  const h = harness([
    { enabled: false, forced_off: true },
    new Error('Remote host sessions are disabled by AGENT_SLACK_REMOTE_HOST_SESSIONS=0'),
    { enabled: false, forced_off: true },
  ]);
  await h.context.refresh();
  const checkbox = h.elements.get('remoteHostSessionsEnabled');
  assert.equal(checkbox.checked, false);
  assert.equal(checkbox.disabled, true);
  assert.match(h.elements.get('remoteHostSessionsStatus').textContent, /Disabled by AGENT_SLACK_REMOTE_HOST_SESSIONS=0/);

  checkbox.disabled = false;
  checkbox.checked = true;
  await h.context.save();
  assert.equal(h.calls[1].options.method, 'POST');
  assert.equal(checkbox.checked, false);
  assert.equal(checkbox.disabled, true);
  assert.match(h.elements.get('remoteHostSessionsStatus').textContent, /disabled by AGENT_SLACK_REMOTE_HOST_SESSIONS=0/i);
});

test('Server Settings exposes and wires the owner-controlled remote host-session switch', () => {
  assert.match(html, /id="remoteHostSessionsEnabled" type="checkbox"/);
  assert.match(html, /Allow ChatGPT tunnel to list, read, and resume native host sessions/);
  assert.match(app, /\$\("remoteHostSessionsEnabled"\)\.addEventListener\("change", saveRemoteHostSessionsSetting\)/);
});
