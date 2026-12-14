#!/usr/bin/env node
// Claude PostToolUse/PostToolUseFailure: tell Agent Slack the tool finished, so a card still waiting on a person
// (because the terminal answered first) is closed. Never prints anything and never blocks the agent.
import { readFile } from "node:fs/promises";
import { homedir } from "node:os";
import { join } from "node:path";

const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
try {
  const input = JSON.parse(Buffer.concat(chunks).toString("utf8"));
  const dataRoot = process.env.AGENT_SLACK_DATA_ROOT || join(homedir(), "Library", "Application Support", "agent-slack-desktop", "data");
  const token = process.env.AGENT_SLACK_HOOK_TOKEN || (await readFile(join(dataRoot, "hook-token"), "utf8")).trim();
  if (token) {
    await fetch(`${process.env.AGENT_SLACK_URL || "http://127.0.0.1:8899"}/api/hooks/permission-done`, {
      method: "POST", headers: { "content-type": "application/json", "X-Agent-Slack-Hook-Token": token },
      body: JSON.stringify({ session_id: input.session_id, tool_name: input.tool_name }), signal: AbortSignal.timeout(3000),
    });
  }
} catch { /* best effort */ }
