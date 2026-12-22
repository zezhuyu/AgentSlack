const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const app = require("node:fs").readFileSync("static/app.js", "utf8");

function sidebar(api) {
  const timers = new Map(), cache = new Map();
  const context = {
    api, timers, cache, AbortController, state: {servers: []},
    document: {hidden: false}, window: {location: {pathname: "/"}},
    localStorage: {getItem: key => cache.get(key), setItem: (k,v) => cache.set(k,v), removeItem: k => cache.delete(k)},
    setTimeout(fn, delay) { timers.set(fn, delay); return fn; },
    clearTimeout(fn) { timers.delete(fn); }, renderServers() {},
  };
  vm.runInNewContext(app.slice(app.indexOf("const pendingReads ="), app.indexOf("function renderServers()")), context);
  return context;
}

test("sidebar keeps only labels and IDs and recovers without changing selection", async () => {
  let data = {active_server_id:"a", servers:[{server_id:"a", name:"One", project_root:"private", availability_pending:true}]};
  const ui = sidebar(async () => data);
  await ui.loadServers();
  assert.deepEqual([...ui.timers.values()], [1000]);
  assert.deepEqual(JSON.parse([...ui.cache.values()][0]), [{server_id:"a",name:"One"}]);
  ui.state.servers = [];
  ui.restoreSidebar();
  assert.equal(ui.state.servers[0].name, "One");
  data = {};
  await ui.loadServers(true);
  assert.equal(ui.state.servers.length, 1);
  assert.deepEqual([...ui.timers.values()], [2000]);
  data = {active_server_id:"b",servers:[]};
  await ui.loadServers(true);
  assert.equal(ui.state.activeServerId, "a");
  assert.equal(ui.state.servers.length, 0);
  assert.deepEqual([...ui.timers.values()], [15000]);
  ui.forgetSidebar();
  assert.equal(ui.timers.size + ui.cache.size, 0);
});

test("parallel polls share a single read, release on timeout and discard stale sign-out results", async () => {
  let calls = 0, resolve;
  const ui = sidebar((url, {signal}) => new Promise((done, reject) => {
    calls++;
    resolve = done;
    signal.addEventListener("abort", () => reject(Error("timeout")));
  }));
  const reads = [ui.sharedRead("sessions"),ui.sharedRead("sessions")];
  assert.equal(calls, 1);
  [...ui.timers.keys()][0]();
  await assert.rejects(Promise.all(reads), /timeout/);
  const next = ui.sharedRead("sessions");
  assert.equal(calls, 2);
  resolve({});
  await next;
  const list = ui.loadServers();
  ui.forgetSidebar();
  resolve({servers:[{server_id:"a", name:"One"}]});
  await list;
  assert.equal(ui.cache.size + ui.timers.size + ui.state.servers.length, 0);
});
