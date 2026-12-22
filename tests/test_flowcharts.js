const test = require("node:test");
const assert = require("node:assert/strict");
const { render, appendStream } = require("../static/markdown.js");

const diagram = src => render("```mermaid\n" + src + "\n```");

test("branching flowchart keeps escaped source and both label styles", () => {
  const html = diagram('flowchart TD\n%% comment\nA([Start]) --> B{Ready?}\nB -->|Yes| C["Proceed"]\nB -- No --> D(Wait)\nD --> B');
  assert.match(html, /<svg .*role="img"/);
  for (const label of ["Yes", "No", "Ready?", "Start", "Proceed", "Wait"]) assert.ok(html.includes('>' + label + '<'));
  assert.match(html, /<details>.*<code class="language-mermaid">flowchart TD/);
  assert.doesNotMatch(html, /NaN|undefined/);
});

test("graph supports all directions and chained nodes", () => {
  for (const dir of ["TB", "BT", "LR", "RL"]) {
    const html = diagram("graph " + dir + "; A --> B --> C");
    const coords = [...html.matchAll(/<text x="([\d.]+)" y="([\d.]+)"[^>]*>[AC]<\/text>/g)];
    assert.equal(coords.length, 2);
    const axis = dir === "LR" || dir === "RL" ? 1 : 2;
    assert.equal(+coords[0][axis] < +coords[1][axis], dir === "LR" || dir === "TB");
  }
});

test("agent content stays text and unsupported, incomplete or oversized charts stay code", () => {
  const unsafe = diagram('graph LR\nA["<script>alert(1)</script>"] -->|<img src=x>| B');
  assert.match(unsafe, /<svg /);
  assert.doesNotMatch(unsafe, /<script|<img/);
  for (const src of ["sequenceDiagram\nA->>B: hi", "graph LR\nA -->", "graph TD\nA --> B\nclick A evil", "graph TD\n" + "A --> B\n".repeat(500)]) {
    assert.match(diagram(src), /^<pre>/);
  }
  const partial = "```mermaid\ngraph LR\nA --> B";
  assert.match(render(partial), /^<pre>/);
  assert.match(appendStream(partial, "\n```").html, /<svg /);
});
