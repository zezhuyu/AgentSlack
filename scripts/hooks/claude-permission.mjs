#!/usr/bin/env node
// Forward a Claude PermissionRequest to Agent Slack. Silence means use Claude's prompt.
import { appendFile, readFile, stat, truncate } from "node:fs/promises";
import { readPlanOptions, parseBashOptions, bashRules } from "./claude-plan-options.mjs";
import { homedir } from "node:os";
import { join } from "node:path";

const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
let input;
try { input = JSON.parse(Buffer.concat(chunks).toString("utf8")); } catch { process.exit(0); }

// Questions and plans need a human to read and think, so they wait much longer than a tool approval.
const INTERACTIVE_TOOLS = new Set(["AskUserQuestion", "ExitPlanMode"]);
const startedAt = Date.now();

// Small diagnostic trail (no tool input, no token) so a "Claude kept waiting" report can be traced.
async function debugLog(dataRoot, entry) {
  try {
    const file = join(dataRoot, "hook-debug.jsonl");
    const size = await stat(file).then((info) => info.size, () => 0);
    if (size > 200_000) await truncate(file, 0);
    await appendFile(file, JSON.stringify({ at: new Date().toISOString(), tool: input.tool_name, elapsed_s: Math.round((Date.now() - startedAt) / 100) / 10, ...entry }) + "\n");
  } catch { /* diagnostics only */ }
}

async function main() {
  let dataRoot = "";
  try {
    dataRoot = process.env.AGENT_SLACK_DATA_ROOT || join(homedir(), "Library", "Application Support", "agent-slack-desktop", "data");
    const token = process.env.AGENT_SLACK_HOOK_TOKEN || (await readFile(join(dataRoot, "hook-token"), "utf8")).trim();
    if (!token) return;
    const interactive = INTERACTIVE_TOOLS.has(input.tool_name);
    const planOptions = input.tool_name === "ExitPlanMode" ? await readPlanOptions() : undefined;
    const bashOptions = input.tool_name === "Bash"
      ? await readPlanOptions(screen => parseBashOptions(screen, input.permission_suggestions)) : undefined;
    const defaultWait = interactive ? 540 : 100;
    const wait = Math.max(0, Math.min(interactive ? 540 : 110, Number(process.env.AGENT_SLACK_HOOK_WAIT ?? defaultWait) || 0));
    const response = await fetch(`${process.env.AGENT_SLACK_URL || "http://127.0.0.1:8899"}/api/hooks/permission?wait=${wait}`, {
      method: "POST", headers: { "content-type": "application/json", "X-Agent-Slack-Hook-Token": token },
      body: JSON.stringify({ ...input, source: "claude", plan_options: planOptions, bash_options: bashOptions }), signal: AbortSignal.timeout((wait + 5) * 1000),
    });
    if (!response.ok) { await debugLog(dataRoot, { outcome: "http_error", status: response.status }); return; }
    const result = await response.json();
    if (result.decision !== "allow" && result.decision !== "deny") { await debugLog(dataRoot, { outcome: "no_decision", wait }); return; }
    const decision = { behavior: result.decision };
    if (result.decision === "deny" && result.reason) decision.message = String(result.reason).slice(0, 1000);
    if (result.decision === "allow" && result.answers && typeof result.answers === "object") {
      // AskUserQuestion: hand the answers chosen in Agent Slack back to Claude instead of its terminal prompt.
      decision.updatedInput = { ...(input.tool_input || {}), answers: result.answers };
    }
    // Interactive approvals require updatedInput, even when Claude supplied an empty object.
    // Echo the original CLI input, never a client-supplied plan.
    if (result.decision === "allow" && input.tool_name === "ExitPlanMode") {
      decision.updatedInput = input.tool_input || {};
      if (result.mode) {
        if (!planOptions.some(option => option.mode === result.mode)) return;
        decision.updatedPermissions = [{ type: "setMode", mode: result.mode, destination: "session" }];
      }
    }
    if (result.decision === "allow" && input.tool_name === "Bash" && result.mode) {
      if (!bashOptions.some(choice => choice.action === result.mode)) return;
      if (result.mode === "auto") decision.updatedPermissions = [{type: "setMode", mode: "auto", destination: "session"}];
      else if (result.mode === "remember") decision.updatedPermissions = bashRules(input.permission_suggestions);
      else return;
    }
    const output = { hookSpecificOutput: { hookEventName: "PermissionRequest", decision } };
    process.stdout.write(JSON.stringify(output));
    const { updatedInput, updatedPermissions, ...loggedDecision } = decision;
    await debugLog(dataRoot, { outcome: "answered", has_answers: Boolean(updatedInput?.answers), output: { hookSpecificOutput: { hookEventName: "PermissionRequest", decision: loggedDecision } } });
  } catch (error) { await debugLog(dataRoot, { outcome: "error", message: String(error?.message || error).slice(0, 200) }); /* Fail open to Claude's own prompt; never approve on bridge failure. */ }
}

await main();
