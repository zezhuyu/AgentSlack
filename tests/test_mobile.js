const test = require("node:test");
const assert = require("node:assert/strict");
const mobile = require("../static/mobile.js");

test("keyboard is detected only when the visible viewport shrinks substantially", () => {
  assert.equal(mobile.isKeyboardOpen(844, 844), false);
  assert.equal(mobile.isKeyboardOpen(844, 800), false);
  assert.equal(mobile.isKeyboardOpen(844, 500), true);
});

test("the conversation drawer is limited to the single-pane phone and tablet breakpoint", () => {
  assert.equal(mobile.isDrawerViewport(382), true);
  assert.equal(mobile.isDrawerViewport(639), true);
  assert.equal(mobile.isDrawerViewport(844), true);
  assert.equal(mobile.isDrawerViewport({ innerWidth: 1023 }), true);
  assert.equal(mobile.isDrawerViewport(1024), false);
});

test("textarea height grows with content but stops at its maximum", () => {
  assert.equal(mobile.fitHeight(44, 132), 44);
  assert.equal(mobile.fitHeight(300, 132), 132);
  assert.equal(mobile.fitHeight(-5, 132), 0);
});

test("near-bottom check keeps the newest message pinned", () => {
  assert.equal(mobile.isNearBottom({ scrollHeight: 1000, scrollTop: 700, clientHeight: 280 }), true);
  assert.equal(mobile.isNearBottom({ scrollHeight: 1000, scrollTop: 100, clientHeight: 280 }), false);
});

test("larger Home Screen text uses iOS standalone or installed touch mode only", () => {
  assert.equal(mobile.isHomeScreen({ navigator: { standalone: true } }), true);
  assert.equal(mobile.isHomeScreen({ navigator: { standalone: false } }), false);
  assert.equal(mobile.isHomeScreen({ matchMedia: query => ({
    matches: query === "(display-mode: standalone) and (pointer: coarse)"
  }) }), true);
  assert.equal(mobile.isHomeScreen({ matchMedia: () => ({ matches: false }) }), false);
});

test("iOS Home Screen prevents focus zoom without permanently disabling pinch zoom", () => {
  const original = "width=device-width, initial-scale=1, viewport-fit=cover";
  const meta = { content: original };
  const handlers = {};
  const listen = (name, callback) => { handlers[name] = callback; };
  let timer;
  const win = {
    navigator: { standalone: false }, visualViewport: { scale: 1 },
    document: { querySelector: () => meta, addEventListener: listen },
    addEventListener: listen,
    setTimeout(callback) { timer = callback; }, clearTimeout() { timer = null; },
  };
  mobile.setupFocusZoom(win);
  assert.deepEqual(handlers, {});
  win.navigator.standalone = true;
  mobile.setupFocusZoom(win);
  const target = { matches: () => true };
  const touch = { target, type: "touchstart", touches: [{}] };
  handlers.touchstart(touch);
  assert.equal(meta.content, original + ", maximum-scale=1");
  timer();
  assert.equal(meta.content, original);
  handlers.touchstart(touch);
  handlers.focus({ target, type: "focus" });
  assert.equal(timer, null);
  assert.equal(meta.content, original + ", maximum-scale=1");
  handlers.touchstart({ ...touch, touches: [{}, {}] });
  assert.equal(meta.content, original);
  handlers.focus({ target, type: "focus" });
  handlers.blur();
  assert.equal(meta.content, original);
  win.visualViewport.scale = 1.5;
  handlers.touchstart(touch);
  assert.equal(meta.content, original);
});

test("returning from background discards zero heights, stale keyboard pans and frozen frames", () => {
  const values = {}, handlers = {}, frames = new Map(), timers = new Map();
  let seq = 0;
  const listen = (name, fn) => { handlers[name] = fn; };
  const vv = {height: 844, offsetTop: 0, scale: 1, addEventListener: listen};
  const doc = {hidden: false, addEventListener: listen, querySelectorAll: () => [],
    documentElement: {style: {setProperty: (k,v) => values[k] = v}, classList: {toggle() {}}}};
  const win = {navigator: {standalone: true}, document: doc, visualViewport: vv, innerHeight: 844,
    requestAnimationFrame(fn) { frames.set(++seq, fn); return seq; },
    cancelAnimationFrame(id) { frames.delete(id); }, addEventListener: listen,
    setTimeout(fn) { timers.set(++seq, fn); return seq; }, clearTimeout(id) { timers.delete(id); },
    scrollTo(x, y) { this.scrollY = y; }};
  mobile.setupViewport(win);
  handlers.resize();
  doc.activeElement = {matches: () => true, blur() { doc.activeElement = null; }};
  doc.hidden = true;
  handlers.visibilitychange();
  assert.equal(doc.activeElement, null);
  assert.equal(frames.size, 0);
  vv.height = 0; vv.offsetTop = 385; win.scrollY = 385;
  doc.hidden = false;
  handlers.pageshow();
  assert.equal(values["--vvh"], "844px");
  assert.equal(values["--vv-top"], "0px");
  assert.equal(win.scrollY, 0);
  vv.height = 480;
  handlers.visibilitychange();
  assert.equal(values["--vvh"], "844px");
  doc.activeElement = {matches: () => true};
  handlers.focus();
  assert.equal(values["--vvh"], "480px");
  assert.equal(values["--vv-top"], "364px");
  vv.height = 844;
  for (const run of timers.values()) run();
  assert.equal(values["--vv-top"], "0px");
  vv.scale = 2; vv.height = 200; win.scrollY = 120;
  handlers.pageshow();
  assert.equal(win.scrollY, 120);
  assert.equal(values["--vvh"], "844px");
});
