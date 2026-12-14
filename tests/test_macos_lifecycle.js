const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const mainSource = fs.readFileSync(path.join(__dirname, "..", "macos", "main.js"), "utf8");

const vm = require("node:vm");
const { EventEmitter } = require("node:events");

function lifecycle() {
  const app = new EventEmitter();
  let exited = false;
  app.quit = () => {
    let blocked = false;
    app.emit("before-quit", { preventDefault() { blocked = true; } });
    if (!blocked) exited = true;
  };
  function child() {
    const instance = new EventEmitter();
    instance.pid = 100;
    instance.signals = [];
    instance.kill = (signal) => instance.signals.push(signal);
    return instance;
  }
  const context = { app, backend: child(), tunnelClient: child(), isQuitting: false,
    shutdownComplete: false, backendPort: 8899, setTimeout, clearTimeout, console };
  const section = (from, to) => mainSource.slice(mainSource.indexOf(from), mainSource.indexOf(to));
  vm.runInNewContext([
    section("function stopChild(", "async function restartBackend("),
    section("function quitEntirely(", "function configureDockMenu("),
    mainSource.slice(mainSource.indexOf("app.on('window-all-closed'")),
  ].join("\n"), context);
  return { app, context, exited: () => exited };
}

for (const action of ["last window closed", "menu quit", "system quit"]) {
  test(action + " waits for both services and tolerates a repeated quit", async () => {
    const { app, context, exited } = lifecycle();
    if (action === "last window closed") app.emit("window-all-closed");
    else if (action === "menu quit") context.quitEntirely();
    else app.quit();
    assert.equal(exited(), false);
    assert.deepEqual(context.backend.signals, ["SIGTERM"]);
    app.quit();
    assert.deepEqual(context.tunnelClient.signals, ["SIGTERM"]);
    context.backend.emit("exit");
    await new Promise(setImmediate);
    assert.equal(exited(), false);
    context.tunnelClient.emit("exit");
    await new Promise(setImmediate);
    assert.equal(exited(), true);
  });
}

test("quit menus and shortcut use the same lifecycle", () => {
  assert.match(mainSource, /accelerator: 'CommandOrControl\+Q',\s*click: quitEntirely/);
  assert.match(mainSource, /mainWindow\.on\('closed', \(\) => \{ mainWindow = null; \}\)/);
});
