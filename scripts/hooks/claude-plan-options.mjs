// PermissionRequest omits the dialog's choices. Read only the invoking Claude's visible pane.
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { setTimeout as wait } from "node:timers/promises";

const run = promisify(execFile);
const terminal = `on run argv
  set targetTTY to item 1 of argv
  tell application "Terminal"
    repeat with w in windows
      repeat with t in tabs of w
        if (tty of t) is targetTTY then
          return contents of (contents of t)
        end if
      end repeat
    end repeat
  end tell
  return ""
end run`;

function menuLines(screen, pattern) {
  // Terminal wraps the prompt at the window width, including inside numbered choices.
  const headers = [...screen.matchAll(pattern)];
  if (!headers.length) return [];
  const header = headers.at(-1);
  const menu = screen.slice(header.index + header[0].length).replace(/[❯›>](?=\s*\d+\.)/gu, "").replace(/\s+/g, " ").trim();
  return menu.split(/ (?=\d+\. )/, 10);
}

export function parsePlanOptions(screen) {
  const choices = [];
  for (const line of menuLines(screen, /would\s+you\s+like\s+to\s+proceed\?/gi)) {
    const match = line.match(/^(\d+)\. (.+)$/);
    if (!match || Number(match[1]) !== choices.length + 1) return [];
    const label = match[2];
    if (/^tell claude what to change/i.test(label)) return choices;
    if (label.length > 160) return [];
    // Translate only actions the permission hook can faithfully perform.
    let mode = null;
    if (/^yes, (?:and )?use auto mode$/i.test(label)) mode = "auto";
    else if (/^yes, manually approve edits$/i.test(label)) mode = "default";
    else if (/^yes, (?:and )?auto[- ]accept edits$/i.test(label)) mode = "acceptEdits";
    choices.push({label, mode});
  }
  return [];
}

// Only replay Claude's own command-scoped, project-local suggestions.
export function bashRules(suggestions) {
  if (!Array.isArray(suggestions)) return [];
  const updates = suggestions.filter(item => item?.type === "addRules");
  return updates.every(update => update.destination === "localSettings" && update.behavior === "allow"
    && Array.isArray(update.rules) && update.rules.length
    && update.rules.every(rule => rule?.toolName === "Bash" && typeof rule.ruleContent === "string"
      && rule.ruleContent.trim() && rule.ruleContent.trim() !== "*")) ? updates : [];
}

export function parseBashOptions(screen, suggestions) {
  const choices = [];
  for (const line of menuLines(screen, /do\s+you\s+want\s+to\s+proceed\?/gi)) {
    const match = line.match(/^(\d+)\. (.+)$/);
    if (!match || Number(match[1]) !== choices.length + 1) return [];
    const label = match[2].replace(/ Esc to cancel.*$/i, "");
    if (/^No$/i.test(label) && choices[0]?.action === "once") {
      return [...choices, {label, action: "deny"}];
    }
    if (label.length > 2048) return [];
    let action = null;
    if (/^Yes$/i.test(label)) action = "once";
    else if (/^Yes, and switch to auto mode(?: · .*)?$/i.test(label)) action = "auto";
    else if (/^Yes, and don['’]t ask again for /i.test(label) && bashRules(suggestions).length) action = "remember";
    choices.push({label, action});
  }
  return [];
}

export async function readPlanOptions(parse = parsePlanOptions) {
  const {TMUX_PANE, TERM_PROGRAM} = process.env;
  const tmux = /^%\d+$/.test(TMUX_PANE || "");
  if (!tmux && (process.platform !== "darwin" || TERM_PROGRAM !== "Apple_Terminal")) return [];
  try {
    const {stdout} = await run("ps", ["-p", String(process.ppid), "-o", "tty="], {timeout: 1000});
    const tty = stdout.trim();
    if (!/^(ttys\d+|pts\/\d+)$/.test(tty)) return [];
    if (tmux) {
      const pane = await run("tmux", ["display-message", "-p", "-t", TMUX_PANE, "#{pane_tty}"], {timeout: 1000});
      if (pane.stdout.trim() !== "/dev/" + tty) return [];
    }
    // The hook can start before the first terminal repaint.
    for (const delay of [160, 300, 550]) {
      await wait(delay);
      const visible = tmux
        ? await run("tmux", ["capture-pane", "-p", "-J", "-t", TMUX_PANE], {timeout: 1000})
        : await run("/usr/bin/osascript", ["-e", terminal, "/dev/" + tty], {timeout: 8000});
      const choices = parse(visible.stdout);
      if (choices.length) return choices;
    }
  } catch { /* No terminal access: keep the ordinary plan decision available. */ }
  return [];
}
