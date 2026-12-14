const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const app = fs.readFileSync('static/app.js', 'utf8');

function extractFunction(name) {
  const start = app.indexOf(`function ${name}(`);
  assert.notEqual(start, -1, `${name} exists`);
  let depth = 0;
  for (let index = app.indexOf('{', start); index < app.length; index += 1) {
    if (app[index] === '{') depth += 1;
    if (app[index] === '}' && --depth === 0) return app.slice(start, index + 1);
  }
  throw new Error(`unterminated ${name}`);
}

class Element {
  constructor(tagName) { this.value = ''; this.tagName = tagName; this.children = []; this.className = ''; this.textContent = ''; }
  setAttribute(key, value) { this[key] = value; }
  append(...children) { this.children.push(...children); }
  appendChild(child) { this.children.push(child); return child; }
}

function render(awaiting) {
  const messages = new Element('div');
  const context = { state: {hostSessionId: 's'}, document: { createElement: (tag) => new Element(tag) }, $: () => messages, renderMarkdown: (text) => `<md>${text}</md>` };
  vm.runInNewContext(`${extractFunction('renderQuestionForm')}\n${extractFunction('renderHostAwaiting')}\nglobalThis.renderHostAwaiting = renderHostAwaiting;`, context);
  context.renderHostAwaiting(awaiting);
  return messages.children[0];
}

test('a pending question offers selectable answers without rendering markup', () => {
  const hostile = '<img src=x onerror="alert(1)">';
  const card = render({ kind: 'question', text: hostile, options: ['Yes', hostile], multi: true });
  const form = card.children[1];
  const fields = form.children[0].children;
  assert.equal(fields[0].textContent, hostile);
  assert.equal(fields[0].innerHTML, undefined);
  assert.equal(fields[1].children[0].type, 'checkbox');
  assert.equal(fields[2].children[1].textContent, hostile);
  assert.equal(form.children.at(-1).children[0].textContent, 'Send answer');
});

test('a plan approval has its own heading and no option list', () => {
  const card = render({ kind: 'plan', text: 'Refactor the chat', options: [], multi: false, questions: 1 });
  assert.equal(card.children[0].textContent, 'Plan ready for your approval');
  assert.equal(card.children.length, 3);                        // heading, text, note
  assert.match(card.children[2].textContent, /plan card/);
  assert.equal(card.children[1].innerHTML, '<md>Refactor the chat</md>');   // plan text is rendered as markdown
});

test('the permission plan card sends explicit approval for the displayed request', async () => {
  const fn = extractFunction('renderPlanForm');
  assert.match(fn, /renderMarkdown\(/);
  assert.doesNotMatch(fn, /answer in the terminal/);
  assert.match(fn, /Tell Claude what to change/);
  assert.match(fn, /decision: "deny"/);
  let sent;
  const context = { document: { createElement: t => new Element(t) }, renderMarkdown: t => t,
    api: async (path, opts) => { sent = [path, JSON.parse(opts.body)]; }, loadPermissions: async () => {} };
  vm.runInNewContext(fn, context);
  const plan_options = [{ label: 'Manual first', mode: 'default' }, { label: 'Auto second', mode: 'auto' }];
  for (const [index, {mode}] of plan_options.entries()) {
    sent = undefined;
    const card = new Element('article');
    context.renderPlanForm({ plan_options, request_id: 'req', tool_input: { plan: '# Example' } }, card);
    const list = card.children[1];
    const buttons = list.children.slice(0, 2);
    list.querySelectorAll = () => buttons;
    assert.equal(buttons[0].textContent, 'Manual first');
    assert.equal(buttons[1].textContent, 'Auto second');
    assert.equal(sent, undefined);
    await buttons[index].onclick();
    assert.ok(buttons.every(button => button.disabled));
    assert.deepEqual(sent, ['/api/permissions/req/decision', { decision: 'allow', mode }]);
  }
});

test('awaiting sessions are marked in the list and detail view', () => {
  assert.match(app, /session\.awaiting \? "Needs you"/);
  assert.match(app, /is-awaiting/);
  assert.match(app, /if \(session\.awaiting\) renderHostAwaiting\(session\.awaiting\)/);
});

test('the card shows every question and its own choices', () => {
  const card = render({kind: 'question', questions: 2, items: [
    { text: 'Scope?', options: ['Both'] }, { text: 'When?', options: ['Today'] }
  ]});
  const fields = card.children[1].children;
  assert.equal(fields[0].children[0].textContent, 'Scope?');
  assert.equal(fields[1].children[0].textContent, 'When?');
  assert.equal(fields[1].children[1].children[0].type, 'radio');
  assert.equal(fields[1].children[1].children[0].value, 'Today');
});

test('desktop question notification opens its originating session', () => {
  const main = fs.readFileSync('macos/main.js', 'utf8');
  const code = main.slice(main.indexOf('function showQuestionNotification'), main.indexOf('async function startBackend'));
  let click, url, shown;
  class Notification {
    static isSupported() { return true; }
    constructor(data) { this.data = data; }
    on(name, handler) { if (name === 'click') click = handler; }
    show() { shown = this.data; }
  }
  vm.runInNewContext(code + 'showQuestionNotification(line)', {
    line: JSON.stringify({title: 'Session', body: 'Scope?', sid: 'example'}), Notification,
    backendPort: 8899, showWindow() {}, mainWindow: {loadURL(value) { url = value; }}
  });
  assert.equal(shown.body, 'Scope?');
  click();
  assert.equal(url, 'http://127.0.0.1:8899/#host=example');
});

for (const native of [true, false]) {
  test(`mixed ${native ? 'native' : 'permission'} questions validate and submit all fields together`, async () => {
    const card = new Element('article');
    let result;
    const context = {
      document: { createElement: tag => new Element(tag) },
      api: async (_, opts) => { result = JSON.parse(opts.body).answers; },
      loadPermissions: async () => {},
    };
    vm.runInNewContext(extractFunction('renderQuestionForm'), context);
    const questions = [
      { question: 'Pick?', options: [{ label: 'A' }, { label: 'B' }] },
      { question: 'Several?', multiSelect: true, options: [{ label: 'X' }, { label: 'Y' }] },
      { question: 'Why?' },
    ];
    context.renderQuestionForm({ tool_input: { questions } }, card, native ? async a => { result = a; } : null);
    const form = card.children[0];
    const [single, multi, free] = form.children.map(node => node.children);
    const send = () => form.onsubmit({ preventDefault() {} });
    const first = single[1].children[0];
    first.checked = true;
    single.at(-1).value = 'custom';
    single.at(-1).oninput();
    assert.equal(first.checked, false);
    await send();
    assert.equal(result, undefined);
    assert.match(form.children.at(-2).textContent, /each question/);
    multi[1].children[0].checked = multi[2].children[0].checked = true;
    multi.at(-1).value = 'Z';
    free.at(-1).value = '試試 ✅';
    await send();
    assert.deepEqual({...result}, { 'Pick?': 'custom', 'Several?': 'X, Y, Z', 'Why?': '試試 ✅' });
  });
}

test('Claude terminal choices follow the live menu order and omit surrounding text', async () => {
  const { parsePlanOptions } = await import('../scripts/hooks/claude-plan-options.mjs');
  const header = 'Private plan\nClaude has written up a plan. Would you like to proceed?\n';
  const end = '\n  3. Tell Claude what to change\nPrivate footer';
  const screen = header + '  1. Yes, manually approve edits\n ❯ 2. Yes, auto-accept edits' + end;
  assert.deepEqual(parsePlanOptions(screen), [
    {label: 'Yes, manually approve edits', mode: 'default'},
    {label: 'Yes, auto-accept edits', mode: 'acceptEdits'},
  ]);
  assert.deepEqual(parsePlanOptions(header + '1. Yes, and use auto mode\n2. Yes, clear context and use auto mode' + end), [
    {label: 'Yes, and use auto mode', mode: 'auto'},
    {label: 'Yes, clear context and use auto mode', mode: null},
  ]);
  assert.deepEqual(parsePlanOptions(header + '1. Yes, and use auto mode'), []);
  assert.deepEqual(parsePlanOptions('1. Yes, manually approve edits' + end), []);
});

test('Apple Terminal can wrap the plan question and choices across lines', async () => {
  const { parsePlanOptions } = await import('../scripts/hooks/claude-plan-options.mjs');
  const screen = '  Claude has written up a plan and is ready to execute. Would you like to \n   proceed?\n   ❯ 1. Yes, and use auto mode\n     2. Yes, manually \n        approve edits\n     3. Tell Claude what to change\n';
  assert.deepEqual(parsePlanOptions(screen), [
    {label: 'Yes, and use auto mode', mode: 'auto'},
    {label: 'Yes, manually approve edits', mode: 'default'},
  ]);
});

test('Bash menu follows live choices and only offers scoped Claude rules', async () => {
  const { parseBashOptions } = await import('../scripts/hooks/claude-plan-options.mjs');
  const screen = "Do you want to proceed?\n❯ 1. Yes\n  2. Yes, and don't ask again for rtk read and rtk curl\n commands in /project\n  3. Yes, and switch to auto mode · auto mode handles these prompts for you\n 4. No\n Esc to cancel · Tab to amend";
  const update = {type:'addRules', behavior:'allow', destination:'localSettings', rules:[
    {toolName:'Bash', ruleContent:'rtk read:*'}, {toolName:'Bash', ruleContent:'rtk curl:*'}]};
  const options = parseBashOptions(screen, [update]);
  assert.deepEqual(options.map(o => o.action), ['once','remember','auto','deny']);
  assert.equal(options[1].label, "Yes, and don't ask again for rtk read and rtk curl commands in /project");
  assert.equal(parseBashOptions(screen, [])[1].action, null);
  assert.equal(parseBashOptions(screen, [{...update,destination:'userSettings'}])[1].action, null);
  assert.equal(parseBashOptions(screen, [{...update,rules:[{toolName:'Bash'}]}])[1].action, null);
  assert.deepEqual(parseBashOptions('Do you want to proceed?\n1. Yes\n2. No').map(o=>o.action), ['once','deny']);
  assert.deepEqual(parseBashOptions('Do you want to proceed?\n1. Yes'), []);
});
