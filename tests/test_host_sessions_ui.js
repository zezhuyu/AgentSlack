const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const root = path.join(__dirname, "..");
const app = fs.readFileSync(path.join(root, "static", "app.js"), "utf8");
const styles = fs.readFileSync(path.join(root, "static", "styles.css"), "utf8");

test("host session list refreshes every five seconds while visible", () => {
  assert.match(app, /!document\.hidden && \(state\.hostSessionsView \|\| state\.activeServerId\)\) loadAllSessions\(\);[\s\S]*?\}, 5000\)/);
});

test("unavailable host sessions remain readable and explain why they cannot resume", () => {
  assert.doesNotMatch(app, /button\.disabled = !session\.available/);
  assert.match(app, /button\.classList\.toggle\("unavailable", !session\.available\)/);
  assert.match(app, /Folder unavailable; this session is read-only/);
  assert.match(app, /const isRunning = session\.status === "Running" \|\| isResuming/);
});

test("host resume state is tracked independently by session id", () => {
  assert.match(app, /hostResumes: new Map\(\)/);
  assert.match(app, /hostResumes\.set\(sessionId, true\)/);
  assert.match(app, /hostResumes\.delete\(sessionId\)/);
  const sendBranch = app.match(/async function sendMessage\(retryPrompt, queueOnly = false\) \{([\s\S]*?)\n  if \(pathCommand\)/)?.[1] || "";
  assert.doesNotMatch(sendBranch, /await waitForHostSessionResume\(sessionId\)/);
  assert.match(app, /void resumeHostSessionInBackground\(sessionId, body, \{ requestId \}\)/);
});

test("resume status updates immediately in the list and open session header", () => {
  const sendBranch = app.match(/async function sendMessage\(retryPrompt, queueOnly = false\) \{([\s\S]*?)\n  if \(pathCommand\)/)?.[1] || "";
  assert.match(sendBranch, /state\.hostResumes\.set\(sessionId, true\);\s*if \(state\.hostSessionsView\) renderUnonboardedHostSessions\(\); else renderProjectHostSessions\(\);\s*renderHostSessionDetails\(session\)/);
  assert.match(app, /const isResuming = session\.resuming \|\| state\.hostResumes\.has\(session\.session_id\);\s*const status = session\.awaiting \? "Needs you" : isResuming \? "Resuming…"/);
  assert.match(app, /state\.hostResumes\.delete\(sessionId\);[\s\S]*?if \(state\.hostSessionsView\) renderUnonboardedHostSessions\(\);[\s\S]*?await loadAllSessions\(\)/);
});

test("running sessions have an accessible pulsing dot with reduced motion support", () => {
  assert.match(app, /host-session-dot/);
  assert.match(styles, /\.host-session-dot[\s\S]*?animation: host-session-pulse/);
  assert.match(styles, /@media \(prefers-reduced-motion: reduce\)[\s\S]*?\.host-session-dot \{ animation: none; \}/);
});

test("host composer follows the open session availability and resume state", () => {
  assert.match(app, /function syncHostComposer\(session\)/);
  assert.match(app, /state\.hostResumes\.has\(session\.session_id\) \|\| session\.resuming/);
  assert.match(app, /!available \|\| Boolean\(state\.hostSubagentId\)/);
  assert.match(app, /syncHostComposer\(session\)/);
});

test("resume progress renders its elapsed clock, loading stage, and Stop action", () => {
  const elements = Object.fromEntries(["sendBtn", "queueBtn", "messageInput", "stopRunBtn"].map((id) => [id, {}]));
  const context = {
    state: { hostSessionId: "session-1" },
    $: (id) => elements[id],
  };
  const renderer = app.match(/function renderHostResumeProgress\(sessionId, status\) \{[\s\S]*?\n\}/)?.[0];
  const clock = app.match(/function formatClock\(seconds\) \{[\s\S]*?\n\}/)?.[0];
  assert.ok(renderer && clock, "resume progress renderer and clock exist");
  vm.runInNewContext(`${clock}\n${renderer}\nglobalThis.render = renderHostResumeProgress;`, context);
  context.render("session-1", { stage: "starting", elapsed: 42 });
  assert.equal(elements.sendBtn.textContent, "Send");
  assert.equal(elements.queueBtn.hidden, false);
  assert.equal(elements.messageInput.placeholder, "Loading session… 0:42 · Send now or queue");
  assert.equal(elements.stopRunBtn.hidden, false);
  assert.equal(elements.stopRunBtn.textContent, "Stop");
  context.render("session-1", { stage: "working", elapsed: 61 });
  assert.equal(elements.messageInput.placeholder, "Working… 1:01 · Send now or queue");
});

test("resume details render safe raw error text, place Retry on the question, and preserve the composer", () => {
  const resume = app.match(/async function resumeHostSessionInBackground\(sessionId, body, options\) \{[\s\S]*?\n\}/)?.[0] || "";
  const inline = app.slice(app.indexOf("function markPendingPromptFailed"), app.indexOf("function formatClock"));
  assert.match(inline, /summary\.textContent = "Details"/);
  assert.match(inline, /raw\.textContent = pending\.detail/);
  assert.match(inline, /retry\.textContent = "Retry"/);
  assert.doesNotMatch(resume, /messageInput|host-session-error/);
  assert.match(resume, /if \(session\) syncHostComposer\(session\)/);
  assert.match(resume, /state\.hostResumes\.delete\(sessionId\)/);
  assert.match(app, /hostHint\.textContent = session\.resume_hint \|\| ""/);
});

test("host session polling reloads changed messages while preserving reading position", () => {
  assert.match(app, /state\.currentChatUpdatedAt !== \(activeSession\.updated_at \|\| null\)/);
  assert.match(app, /activeSession\.size_bytes !== undefined && state\.currentChatSize !== activeSession\.size_bytes/);
  assert.match(app, /const cached = state\.hostSessionDetails\.get\(sessionId\);\s*if \(cached && !preserveScroll\) renderHostSession\(cached/);
  assert.match(app, /refreshHostDetail\(activeSession\.session_id\)/);
  assert.match(app, /async function refreshHostDetail[\s\S]*?await openHostSession\(sessionId, \{ preserveScroll: true \}\)/);
  assert.match(app, /messages\.scrollTop = preserveScroll && !followLatest \? previousScrollTop : messages\.scrollHeight/);
  assert.match(app, /if \(requestId !== state\.hostSessionOpenRequest \|\| \(!state\.hostSessionsView && !state\.activeServerId\)\) return/);
});

test("failed host session reloads are non-blocking and deduplicated until success", () => {
  assert.match(app, /hostSessionLastError: new Map\(\)/);
  const openSession = app.match(/async function openHostSession\(sessionId, \{ preserveScroll = false \} = \{\}\) \{([\s\S]*?)\n\}\n\nfunction renderHostSession/)?.[1] || "";
  const catchBranch = openSession.match(/\} catch \(error\) \{([\s\S]*?)\n  \}/)?.[1] || "";
  assert.doesNotMatch(catchBranch, /alert\s*\(/);
  assert.match(catchBranch, /state\.hostSessionLastError\.get\(sessionId\) !== message/);
  assert.match(catchBranch, /state\.hostSessionLastError\.set\(sessionId, message\)/);
  assert.match(app, /state\.hostSessionLastError\.delete\(sessionId\)/);
  assert.match(catchBranch, /row\.setAttribute\("role", "status"\)/);
  assert.match(catchBranch, /item\.dataset\.hostSessionError === sessionId/);
  assert.doesNotMatch(catchBranch, /messages\.innerHTML\s*=/);
  assert.match(catchBranch, /console\.warn\("Unable to load host session"/);
});

test("a running session's refresh cannot supersede a newer sidebar click", async () => {
  const reads = new Map();
  const rendered = [];
  const state = { hostSessionsView: true, hostSessions: [], hostSessionId: "running",
    hostSessionOpenRequest: 0, hostResumes: new Map([["running", true]]), hostSessionLastError: new Map(), hostSessionDetails: new Map() };
  const open = require("node:vm").runInNewContext(
    app.slice(app.indexOf("async function openHostSession("), app.indexOf("function renderHostSession(")) + "\nopenHostSession",
    { state, switchDraft() {}, setChatTitle() {}, $: () => ({}), document: { querySelectorAll: () => [] },
      api: path => new Promise(resolve => reads.set(path.split("/").pop(), resolve)),
      renderHostSession: session => rendered.push(session.session_id) });
  const old = open("running", { preserveScroll: true });
  const first = open("first");
  const second = open("second");
  assert.equal(state.hostSessionId, "second");
  const token = state.hostSessionOpenRequest;
  await open("running", { preserveScroll: true });
  await open("second", { preserveScroll: true });
  assert.equal(state.hostSessionOpenRequest, token);
  for (const id of ["first", "second", "running"]) reads.get(id)({ session_id: id });
  await Promise.all([old, first, second]);
  assert.deepEqual(rendered, ["second"]);
});
