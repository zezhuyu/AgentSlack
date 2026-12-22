const test = require("node:test");
const assert = require("node:assert/strict");
const commands = require("../static/session-commands.js");

const codex = { agent_type: "codex", commands: ["$analyze", { name: "build", description: "Build project" }] };
const claude = { agent_type: "claude", commands: ["/plugin:inspect", "stop", "/invalid/path"] };

test("session commands are limited to the active provider and installed skills", () => {
  assert.deepEqual(commands.list(null), []);
  assert.deepEqual(commands.list({ agent_type: "other" }), []);
  assert.deepEqual(commands.list(claude).map(item => item.name),
    ["help", "model", "status", "stop", "new", "permissions", "context", "review", "plan", "init", "compact", "plugin:inspect"]);
  assert.deepEqual(commands.list(codex).at(-1), { name: "build", description: "Build project" });
  assert.deepEqual(commands.parse("/analyze some code", codex), { body: "$analyze some code" });
  assert.deepEqual(commands.parse("/plugin:inspect", claude), { body: "/plugin:inspect" });
  assert.equal(commands.parse("/analyze", claude), null);
  assert.equal(commands.parse("/plan", codex), null);
  assert.equal(commands.parse("/diff", claude), null);
});

test("only exact local commands perform actions, while paths and prose pass through", () => {
  for (const action of ["help", "new", "model", "status", "stop"]) {
    assert.deepEqual(commands.parse("/" + action + " ", claude), { action });
  }
  for (const body of ["/", "/stop later", "/stop/now", "check /status", "/Users/foo", "/constructor", "/project"]) {
    assert.equal(commands.parse(body, codex), null);
  }
  assert.equal(commands.parse("/stop", null), null);
});

test("provider shortcuts use prompts and preserve multiline arguments", () => {
  assert.match(commands.parse("/init", claude).body, /CLAUDE\.md/);
  assert.match(commands.parse("/init", codex).body, /AGENTS\.md/);
  assert.match(commands.parse("/review file.js\nCheck errors", codex).body, /file.js\nCheck errors$/);
  assert.match(commands.parse("/plan improve UX", claude).body, /Do not make changes/);
});

test("autocomplete supports keyboard, click, escape, and live session changes", t => {
  class Element extends EventTarget {
    children = [];
    attrs = {};
    setAttribute(name, value) { this.attrs[name] = value; }
    removeAttribute(name) { delete this.attrs[name]; }
    append(...items) { this.children.push(...items); }
    replaceChildren() { this.children = []; }
    before(menu) { this.menu = menu; }
    focus() { document.activeElement = this; }
    get selectionStart() { return this.value.length; }
    typeValue(value) { this.value = value; this.dispatchEvent(new Event("input")); }
    key(key, options = {}) {
      return this.dispatchEvent(Object.assign(new Event("keydown", { cancelable: true }), { key, ...options }));
    }
  }
  const input = new Element();
  const previous = global.document;
  t.after(() => { global.document = previous; });
  global.document = { activeElement: input, createElement: () => new Element() };
  input.value = "/s";
  let session = codex;
  commands.bind({ input, getSession: () => session });
  assert.equal(input.menu.children.length, 2);
  assert.equal(input.key("ArrowDown"), false);
  commands.refresh();
  assert.equal(input.key("Tab"), false);
  assert.equal(input.value, "/stop ");
  assert.equal(input.menu.hidden, true);
  input.typeValue("/di");
  assert.equal(input.key("Enter", { isComposing: true }), true);
  assert.equal(input.key("Enter", { shiftKey: true }), true);
  assert.equal(input.key("Enter"), false);
  assert.equal(input.value, "/diff ");
  input.typeValue("/diff");
  assert.equal(input.key("Enter"), true);
  input.typeValue("/pl");
  assert.equal(input.menu.hidden, true);
  session = claude;
  commands.refresh();
  assert.equal(input.menu.hidden, false);
  input.menu.children[0].dispatchEvent(new Event("click"));
  assert.equal(input.value, "/plan ");
  input.typeValue("/");
  assert.equal(input.key("Escape"), false);
  commands.refresh();
  assert.equal(input.menu.hidden, true);
});

test("permissions and context are local and compact preserves provider semantics", () => {
  for (const session of [codex, claude]) {
    for (const action of ["permissions", "context"]) {
      assert.deepEqual(commands.parse("/" + action, session), {action});
    }
    assert.deepEqual(commands.parse("/permission", session), {action: "permissions"});
    assert.deepEqual(commands.parse("/compact", session), {body: "/compact"});
  }
  assert.deepEqual(commands.parse("/compact focus", codex), {action: "compactUsage"});
  assert.deepEqual(commands.parse("/compact focus", claude), {body: "/compact focus"});
});
