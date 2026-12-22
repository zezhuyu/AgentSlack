(function initSessionCommands(root) {
  const local = {
    help: "List this agent’s commands",
    model: "Choose a model for the next message",
    status: "Show session status",
    stop: "Stop the current turn",
    new: "Start a new session",
    permissions: "Choose permissions for the next turn",
    context: "Show latest recorded context usage",
  };
  // Headless sessions don't have a terminal command palette. These shortcuts
  // send ordinary requests, so they also work when a turn is queued.
  const prompts = {
    codex: {
      review: ["Ask Codex to review changes", "Review the specified changes, or the current uncommitted changes by default. Report actionable findings with file and line references, ordered by severity. Do not edit files."],
      diff: ["Ask Codex to summarize the diff", "Inspect the current Git diff, including staged changes, and summarize what changed and any risks. Do not edit files."],
      init: ["Ask Codex to prepare AGENTS.md", "Inspect the project and prepare a concise AGENTS.md with build, test, and contribution instructions. Preserve existing instructions."],
    },
    claude: {
      review: ["Ask Claude to review a PR or changes", "Review the specified pull request or the current changes. Report concrete problems with file and line references and suggested fixes. Do not edit files."],
      plan: ["Ask Claude for a plan only", "Propose a step-by-step implementation plan for the request below. Do not make changes. Wait for approval."],
      init: ["Ask Claude to prepare CLAUDE.md", "Inspect the project and prepare a concise CLAUDE.md with architecture, build, and test instructions. Preserve existing instructions."],
    },
  };

  function list(session) {
    const provider = session?.agent_type;
    if (!Object.hasOwn(prompts, provider)) return [];
    const commands = new Map(Object.entries(local));
    for (const [name, [description]] of Object.entries(prompts[provider])) commands.set(name, description);
    commands.set("compact", "Compact the session context");
    for (const entry of Array.isArray(session.commands) ? session.commands : []) {
      const raw = typeof entry === "string" ? entry : entry?.name;
      if (typeof raw !== "string") continue;
      const name = raw.replace(/^[/$]/, "");
      if (!/^[\w][\w.:-]*$/.test(name) || commands.has(name)) continue;
      commands.set(name, entry.description || "Installed skill");
    }
    return Array.from(commands, ([name, description]) => ({ name, description }));
  }

  function parse(body, session) {
    const match = String(body).trim().match(/^\/([\w.:-]+)(?:\s+([\s\S]*))?$/);
    if (match?.[1] === "permission") match[1] = "permissions";
    if (!match || !list(session).some(item => item.name === match[1])) return null;
    const [, name, args] = match;
    if (name === "permissions" || name === "context") return { action: name };
    if (name === "compact") return args && session.agent_type === "codex"
      ? { action: "compactUsage" } : { body: body.trim() };
    if (Object.hasOwn(local, name)) return args ? null : { action: name };
    const provider = session.agent_type;
    if (Object.hasOwn(prompts[provider], name)) {
      return { body: prompts[provider][name][1] + (args ? "\n\n" + args : "") };
    }
    return { body: (provider === "codex" ? "$" : "/") + name + (args ? " " + args : "") };
  }

  let active = null;
  function bind({ input, getSession, onCommand }) {
    const menu = document.createElement("div");
    menu.id = "sessionCommands";
    menu.className = "session-commands";
    menu.setAttribute("role", "listbox");
    menu.setAttribute("aria-label", "Session commands");
    menu.hidden = true;
    input.before(menu);
    input.setAttribute("aria-controls", menu.id);
    input.setAttribute("aria-autocomplete", "list");
    let index = 0;
    let matches = [];
    let lastKey = null;

    function close() {
      menu.hidden = true;
      input.removeAttribute("aria-activedescendant");
      menu.replaceChildren();
      matches = [];
    }
    function select(next) {
      menu.children[index]?.setAttribute("aria-selected", "false");
      index = (next + matches.length) % matches.length;
      const option = menu.children[index];
      option.setAttribute("aria-selected", "true");
      input.setAttribute("aria-activedescendant", option.id);
      option.scrollIntoView?.({ block: "nearest" });
    }
    function choose(item) {
      if (!matches.includes(item) || !list(getSession()).some(command => command.name === item.name)) return close();
      close();
      input.value = "/" + item.name + " ";
      input.focus();
      input.dispatchEvent(new Event("input", { bubbles: true }));
      onCommand?.(item.name);
    }
    function refresh() {
      const query = input.value.match(/^\/([\w.:-]*)$/);
      const session = getSession();
      if (!query || document.activeElement !== input || input.selectionStart !== input.value.length) {
        lastKey = null;
        return close();
      }
      const items = list(session).filter(item => item.name.toLowerCase().startsWith(query[1].toLowerCase()));
      const key = JSON.stringify([session?.session_id, session?.agent_type, input.value, items]);
      if (lastKey === key) return;
      lastKey = key;
      close();
      if (!items.length) return;
      matches = items;
      items.forEach((item, i) => {
        const button = document.createElement("button");
        button.type = "button";
        button.id = menu.id + "-" + i;
        button.tabIndex = -1;
        button.setAttribute("role", "option");
        button.setAttribute("aria-selected", "false");
        const name = document.createElement("strong");
        name.textContent = "/" + item.name;
        const description = document.createElement("span");
        description.textContent = item.description;
        button.append(name, description);
        button.addEventListener("mousedown", event => event.preventDefault());
        button.addEventListener("click", () => choose(item));
        menu.append(button);
      });
      menu.hidden = false;
      select(0);
    }
    input.addEventListener("keydown", event => {
      if (menu.hidden || event.isComposing || event.shiftKey || event.altKey || event.metaKey || event.ctrlKey) return;
      if (!["ArrowDown", "ArrowUp", "Escape", "Tab", "Enter"].includes(event.key)) return;
      if (event.key === "Enter" && input.value === "/" + matches[index].name) return close();
      event.preventDefault();
      event.stopImmediatePropagation();
      if (event.key === "Escape") close();
      else if (event.key === "ArrowDown") select(index + 1);
      else if (event.key === "ArrowUp") select(index - 1);
      else choose(matches[index]);
    }, true);
    for (const event of ["focus", "input", "click"]) {
      input.addEventListener(event, () => {
        lastKey = null;
        refresh();
      });
    }
    input.addEventListener("blur", () => {
      lastKey = null;
      setTimeout(() => { if (document.activeElement !== input) close(); }, 150);
    });
    active = { refresh, close };
    refresh();
  }

  const api = { list, parse, bind, refresh: () => active?.refresh(), close: () => active?.close() };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  if (root) root.SessionCommands = api;
})(typeof window === "undefined" ? null : window);
