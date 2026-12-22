const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const main = fs.readFileSync('macos/main.js', 'utf8');
const app = fs.readFileSync('static/app.js', 'utf8');

test('macOS prompts for microphone only before the first decision and only grants local audio', () => {
  const configure = main.slice(main.indexOf('function configureMicrophoneAccess'), main.indexOf('function createWindow'));
  for (const status of ['granted', 'denied', 'restricted', 'not-determined']) {
    const contents = { getURL: () => 'http://127.0.0.1:8899/' };
    let prompts = 0, check;
    const context = {
      process: { platform: 'darwin' }, backendPort: 8899, mainWindow: { webContents: contents },
      session: {defaultSession: { setPermissionCheckHandler(fn) { check = fn; }, setPermissionRequestHandler() {} }},
      systemPreferences: { getMediaAccessStatus: () => status, askForMediaAccess: async () => { prompts++; } },
    };
    vm.runInNewContext(configure + '\nconfigureMicrophoneAccess();', context);
    assert.equal(prompts, status === 'not-determined' ? 1 : 0);
    assert.equal(check(contents, 'media', '', {mediaType: 'audio'}), true);
    assert.equal(check(contents, 'media', '', {mediaType: 'video'}), false);
    assert.equal(check({}, 'media', '', {mediaType: 'audio'}), false);
  }
});

test('local desktop can start without setting a web password', async () => {
  const elements = {};
  const context = {desktopClient: true, restoreSidebar() {}, sharedRead: async () => ({password_set:false, setup_token:'setup'}),
    $: (id) => elements[id] ||= { closest() { return this; } }};
  vm.runInNewContext(app.slice(app.indexOf('async function initializeAuth'), app.indexOf('$("authForm").addEventListener')), context);
  assert.equal(await context.initializeAuth(), true);
  assert.equal(elements.changePasswordBtn.textContent, 'Set web password');
  assert.equal(elements.currentPassword.hidden, true);
});
