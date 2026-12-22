<p align="center">
  <img src="static/logo.png" width="128" alt="AgentSlack logo">
</p>

<h1 align="center">AgentSlack</h1>

<p align="center">Run and follow Codex and Claude Code sessions from your Mac, browser, or iPhone.</p>

[Quick start](#quick-start) · [Setup prompt](#set-up-with-an-agent) · [How it works](#how-it-works)

## Quick start

1. [Install the macOS app](#install-a-release-build) or [run from source](#run).
   Install and sign in to Codex CLI or Claude Code on the machine running AgentSlack.
2. Open the **Agent** tab and choose an existing terminal session from the sidebar, or select **New session**.
   For a new session, enter a project folder, choose a provider and model, and send your first message.
3. Follow progress messages and compact tool previews as the agent works. In a native session,
   you can pick a model for your next message or queue a follow-up while a turn is running.

For persistent DMs, groups, and meetings with project agents, use **+** in the workspace
rail to add your project folder. For mobile access, set a web password in **Server Settings**
on the Mac, open your trusted HTTPS address in Safari, and choose **Add to Home Screen**.
See the [iOS setup guide](ios/README.md) for the native app.

### Screenshots

The desktop and mobile web views below show the current interface with sample session data.

| Desktop | iPhone-sized web app |
| --- | --- |
| <img src="docs/images/desktop-session.png" width="720" alt="AgentSlack desktop with a native session, intermediate updates, and tool previews"> | <img src="docs/images/mobile-session.png" width="240" alt="AgentSlack mobile chat with intermediate updates and the Working tool preview"> |

## Set up with an agent

Paste this into a Codex or Claude Code session on the machine where you want to run AgentSlack.
Replace the two paths first.

```text
Set up AgentSlack for me. The AgentSlack checkout is <AGENTSLACK_REPO_PATH>
and the project I want to work on is <PROJECT_FOLDER>.

1. Read the AgentSlack README and check whether the desktop app or a local
   backend is already running. Verify that Codex CLI or Claude Code is available.
   If sign-in needs my interaction, tell me exactly which prompt to complete.
2. Open the installed macOS app if available. Otherwise, start the checkout
   using the README's local run instructions. Bind it to localhost and verify
   the app responds. Reuse an existing healthy installation if possible.
3. Help me open the project folder and start or select a native session.
   Use “Summarize the project structure without editing files” as the first
   message. Confirm that the session shows a reply.
4. Report the app URL, provider, project folder, and any setup step that
   still needs my input. Keep LAN access and remote connectors opt-in.
```

If you are configuring a ChatGPT Project with the connector already enabled,
use the [AgentSlack project instructions](docs/chatgpt-agent-slack-project-prompt.md)
with that project's exact workspace key.

## How it works

```mermaid
flowchart LR
    Desktop[macOS app] --> Backend[Local AgentSlack backend]
    Web[Browser or iPhone] --> Backend
    ChatGPT[ChatGPT] -. Optional MCP tunnel .-> Backend
    Backend --> CLI[Codex CLI or Claude Code]
    CLI --> Project[Local project folder]
    CLI --> Transcript[Native session transcript]
    Transcript --> Backend
```

The backend runs on your machine. It reads native transcripts for session history and progress.
Project workspaces also provide persistent chats, agent profiles, and shared project memory.

### Choosing the agent and model for a chat

New chats and chats with no agent reply yet can choose Codex or Claude Code and select a model from the available list. The choice is saved with the chat and applies to its runs. After the first agent reply, or while a run is active, the controls lock and the selected agent and model remain visible in the chat header.

## What it does

- discovers agent definitions from:
  - `.claude/agents/*.md`
  - `.claude/subagents/*/<subagent-name>.md`
  - `.codex/agents/**/*.md`
- creates a coworker directory with title, summary, prompt source, and profile metadata
- creates persistent direct messages and group chats
- stores each chat's full history on disk
- stores per-agent memory files with:
  - recent channels
  - recent responsibilities
  - last response summary
  - message ledger
- supports manual and automatic meetings
- registers multiple agent-system folders as isolated servers and switches between them from the workspace rail
- supports any host-defined orchestrator and participant-routing rules through `.agent-slack.json`
- runs replies through the locally authenticated Codex or Claude Code CLI
- falls back to an actionable local-runner error when neither CLI is available

## Run

From the AgentSlack checkout, run the local server with Python 3:

```bash
python3 run.py --project-root "/path/to/your/project" --host 127.0.0.1 --port 8899
```

Open [http://127.0.0.1:8899](http://127.0.0.1:8899) and follow first-run sign-in setup.

Set `AGENT_SLACK_IP` and `AGENT_SLACK_PORT` to choose the listener address and
port. `AGENT_SLACK_HOST` is also accepted as an alias for `AGENT_SLACK_IP`.
For example, to listen on all network interfaces at port 9000:

```bash
AGENT_SLACK_IP=0.0.0.0 AGENT_SLACK_PORT=9000 python run.py
```

The web UI and API share this listener. From another device on the same
network, open `http://<this-computer-lan-ip>:9000` (find the computer's LAN IP
in its network settings). Command-line `--host` and `--port` options take
precedence over the environment variables.

The macOS app authenticates with a private launch credential. You can use it
without setting a password. To enable browser or iOS sign-in, set a web
password in Server Settings on the Mac. Choose **Trust this device for 90 days**
on personal browsers to stay signed in across backend restarts. The Home
Screen app selects this by default. Sign out on shared devices. Password
changes and **Sign out all browsers and iOS devices** revoke remote sign-ins.
Use HTTPS and a trusted network or authenticated tunnel for remote access.

Local macOS builds use an Apple Development signing identity. Keep the same
team and bundle identifier across updates to preserve macOS privacy decisions.
macOS controls the microphone, folder access and Keychain consent prompts.

## Push notifications

Push notifications require HTTPS through a reverse proxy. On iOS, install Agent
Slack from Safari's Share menu with **Add to Home Screen**, then open the Home
Screen app before enabling notifications (iOS 16.4+). Safari 18.4+ uses
Declarative Web Push; older supported browsers use the service worker fallback.
Install the optional crypto dependency with `pip install -r requirements-push.txt`.
Set `AGENT_SLACK_PUSH_SUBJECT` to a valid `mailto:` or HTTPS contact URI (default
`mailto:agent-slack@localhost`). VAPID keys and subscriptions are stored in
`<data-root>/push.json` with owner-only permissions; back up that file to retain
subscriptions and the VAPID identity. Enable notifications in Server Settings,
then use **Send test** to confirm delivery. Agent completion and failure
notifications open the related chat when available.

Omit `--project-root` to start with an empty server registry, then use the `+` button in the workspace rail and enter an agent-system folder. Use `--data-root <folder>` to move the server registry, chats, and memories out of the source tree.

Agent replies use `AGENT_SLACK_CLI=auto` by default, preferring Codex and then Claude Code. Set `AGENT_SLACK_CLI=codex` or `AGENT_SLACK_CLI=claude` to force a runner, and optionally set `AGENT_SLACK_CLI_TIMEOUT` to change the 180-second reply timeout. Both runners execute with the same unrestricted filesystem, command, network, MCP, plugin, and user-configuration access as their trusted terminal CLIs. Agent Slack also directs either runner to honor matching skills from project and user `.agents/skills`, `.claude/skills`, and `.codex/skills` roots.

## macOS app

### Install a release build

1. Download the latest `Agent Slack` macOS release from
   [GitHub Releases](https://github.com/zezhuyu/AgentSlack/releases).
2. Open the downloaded DMG and drag `Agent Slack.app` into `/Applications`.
3. In Terminal, remove the quarantine attribute so macOS can open the app:

   ```bash
   sudo xattr -rd com.apple.quarantine "/Applications/Agent Slack.app"
   ```

### ChatGPT MCP and Slack connectors

The optional connectors resolve every request through `workspace_key`, then
through the existing server registry. They cannot read another registered
project, arbitrary absolute paths, secrets, or excluded build/dependency
directories.

Install the connector dependencies with `python3 -m pip install -r
requirements-connectors.txt`. The macOS app starts the MCP HTTP endpoint
automatically alongside the normal AgentSlack backend:

```bash
http://127.0.0.1:8899/mcp
```

Use the OpenAI Secure MCP Tunnel to forward that private endpoint to ChatGPT.
The macOS app automatically downloads the matching official `tunnel-client`
release for the Mac from OpenAI's public release channel, verifies the release
digest when provided, stores it under app data, and starts it as needed.
The standalone stdio adapter remains available for tunnel profiles that use a
command instead of a local HTTP URL. Use the project instruction:
`workspace_key: seens; use AgentSlack MCP for local project context; use
create_task for implementation work.`

From the macOS app's Server Settings, choose **Install** under **Claude local
MCP**. This registers the already-bundled AgentSlack backend in Claude
Desktop's `claude_desktop_config.json`, preserving a backup of any existing
file. No separate AgentSlack MCP package is needed. Restart Claude Desktop
after installation. Claude Desktop and Claude Code launch the packaged backend
with `--mcp-stdio`; every tool call still requires
`workspace_key` and remains restricted to the configured project roots.

MCP task calls continue in the same Agent Slack chat for a conversation:
ChatGPT supplies its conversation identity automatically through
`openai/session`; Claude connectors do not send a conversation id, so pass the
returned `session_id` from an earlier call to continue that chat. Calls without
either identity start a new chat each time.

For Claude Platform MCP tunnels, use the **Claude MCP Tunnel** Configure button
in Server Settings. Create the tunnel in Claude Console, paste its domain and
token, and Agent Slack prepares the pinned `mcp-proxy`/`cloudflared` Docker
Compose stack, generates the local certificates, and starts it. Upload the
generated `data/ca.crt` in the tunnel's Certificates section in Claude Console,
then attach the route URL shown by Agent Slack (for example
`https://agent-slack.<domain>/mcp`) to the Claude agent. Claude's tunnel service
is separate from OpenAI's tunnel client; a local stdio server cannot be used by
Claude's remote API directly.

### Starting native sessions

In the sidebar choose **New session**. Enter a unique folder name or an
absolute path, choose Codex or Claude Code, and send the first message.
Directory suggestions include registered projects and folders with existing
native sessions. Start typing an absolute path to browse other local folders.
In a native session, choose a model beside Send for the next message.
Each queued message keeps its selection. **Session default** leaves the
model flag unset, so the CLI can inherit its previous selection.

### Commands and files in native sessions

Type `/` in the Mac or web composer to see commands for the selected agent.
Tap a suggestion or use the arrow keys and Tab, then add any arguments and send.
`/help`, `/status`, `/model`, `/new` and `/stop` act inside Agent Slack.
`/stop` applies to turns Agent Slack controls. Shortcuts like Codex `/diff`
and Claude `/plan` send prompts. The menu also includes installed skills
and Claude command files. Interactive terminal menus remain in the CLI.

- Send `/permissions` (or `/permission`) to pick permissions for your next
  message in this session. Codex supports read-only and workspace-write.
  Claude Code supports standard approvals, plan mode and automatic edit
  acceptance. A queued message keeps its selection on retry.
- Send `/context` to see the last recorded token count and transcript size.
  Claude counts include cached input. Codex also shows the context limit
  when the transcript includes it.
- Send `/compact` to request native compaction. Codex uses the app-server
  protocol and requires an available thread. Claude accepts optional focus
  instructions. Wait for the provider to confirm completion.

Use the paperclip, paste, or drop files into a chat. A signed-in browser on
another device can upload up to ten files of 50 MB each per message.
The Mac stores the files and sends their local paths to the agent. Files
can be sent without text. Wait for uploads to finish before switching chats.
Switching during upload keeps the unsent draft in the original chat until
you reload the page.

### Remote native host sessions

The ChatGPT/OpenAI MCP tunnel can optionally expose native Claude Code and
Codex sessions. This is off by default. In the macOS app's **Server Settings**,
enable **Allow ChatGPT tunnel to list, read, and resume native host sessions**
to publish the bounded host-session tools. The switch is enforced by the
backend; `AGENT_SLACK_REMOTE_HOST_SESSIONS=0` forces it off. When enabled, the
tools list active sessions by default with optional project and text filters,
cap history and message sizes, include pending questions and queued messages,
reject subagent and ambiguous-session resumes, and limit sends to ten per
minute. Sends can optionally wait up to 50 seconds for a reply; otherwise,
poll the returned request ID with the status tool. A forked resume returns its
new session ID. The tools record list/read/send/status/cancel calls in
`host-remote-audit.jsonl` under the Agent Slack data directory. Audit records
store the message SHA-256 digest and character length without plaintext. Common
credential-shaped strings are also filtered from remote text; this is a
best-effort filter, not a guarantee. Keep the MCP tunnel restricted to
your own ChatGPT account and disable this setting when remote access is not
needed.

After enabling remote sessions and refreshing the ChatGPT connector, use
`get_host_session_options` with a partial folder name to look up known
directories and provider model IDs. Use `start_host_session` with a returned
directory token or unique name, `provider` (`codex` or `claude`), optional
`model`, and `message`. The remote tool only accepts known directories.
Poll `get_host_session_resume_status` with the launch response’s
`poll_session_id` as `session_id` and its `request_id`. After completion,
use the returned native `session_id` with `send_host_session_message`.
Pass `model` on each turn where you want an override. Set `queue_if_busy`
to true to enqueue a follow-up and poll with its own request ID.

For Slack Socket Mode, create a Slack app with Socket Mode enabled, subscribe
to `app_mention`, grant `app_mentions:read`, `chat:write`, `files:write`, and
the channel history/read scopes required by the workspace. Set
`SLACK_BOT_TOKEN=xoxb-...` and `SLACK_APP_TOKEN=xapp-...`, then run:

```bash
python3 -m agent_slack.slack_connector --data-root "$HOME/Library/Application Support/Agent Slack/data"
```

Set the target channel ID in that project’s `.agent-slack.json` under
`connectors.slack.channel_id`. Tokens are environment variables only.

The Electron shell packages a universal2 frozen backend and static UI into an installable `Agent Slack.app`. Installed apps do not require system Python. They use the locally authenticated Codex or Claude Code CLI; credentials are never bundled and no model API is called.

Local builds require a valid Apple Development identity in Keychain. Public distribution requires a Developer ID certificate and notarization credentials.

```bash
cd subsystems/agent_slack/macos
npm install
python3 -m pip install -r requirements-build.txt
npm run backend
npm run build  # unpacked .app for local verification
npm run dist   # arm64 + x64 DMGs
npm run verify # frozen-backend smoke test, signatures, and DMG integrity
```

`npm run verify` boots the packaged backend against a temporary generic Codex
agent system and verifies both top-level and nested agent discovery. Run the
Python and Markdown regression suites from the repository root:

```bash
.venv/bin/python -m pytest -q subsystems/agent_slack/tests
node --test subsystems/agent_slack/tests/test_markdown_renderer.js
```

The desktop app uses a native folder chooser when adding a server. Runtime state is stored under `~/Library/Application Support/Agent Slack/data`, outside the read-only app bundle and outside connected agent-system folders.

Closing the last desktop window or pressing `Cmd+Q` quits Agent Slack and
stops its backend and Secure MCP Tunnel. This disconnects mobile and remote
clients. To keep them connected, minimize the window or hide the app with
`Cmd+H`. **Launch at Login** starts the app in the menu bar without opening
a window. Use the menu-bar icon to open a window or quit the app. The
desktop API uses `0.0.0.0:8899` by default; `AGENT_SLACK_IP` and
`AGENT_SLACK_PORT` override those values globally. `AGENT_SLACK_HOST` remains a
backward-compatible alias for `AGENT_SLACK_IP`.

## iOS app

The native SwiftUI client lives in [`ios/`](./ios). It connects to one or more
Agent Slack daemons, exposes every registered agent-system workspace, and
supports people, direct messages, group chats, streamed replies, Markdown, and
structured JSON cards on iPhone and iPad. The web, macOS, and iOS composers can
attach files or photos; the Mac daemon stores each upload and gives the agent
its validated absolute path with the user's prompt.

Open `ios/AgentSlack.xcodeproj`, run the shared `AgentSlack` scheme, then use
**Add Server** with the API URL copied from the macOS menu-bar app. The iOS
client requires iOS 17 or later and has no third-party dependencies. See
[`ios/README.md`](./ios/README.md) for setup and security notes.

## Server behavior

- each server has a stable generated ID and points to one local agent-system root folder
- each server can use a custom PNG, JPEG, WebP, or GIF logo selected when it is created or from Server Settings
- the server rail creates and switches servers without restarting the app
- agent discovery, `.agent-slack.json`, CLI working directory, chats, and memories are scoped to that server
- duplicate folder registration reuses the existing server instead of creating conflicting state
- browser requests carry the selected server ID so another window cannot redirect an in-flight run
- missing folders remain visible but disabled until the folder becomes available again

## Chat behavior

- Select any agent in the **People** list to open a direct message; Agent Slack reopens the existing DM or creates one when needed
- Create a group chat by choosing multiple agents in **New Chat**; the group is persisted in the sidebar and remains available for follow-up messages
- Messaging a configured system orchestrator can create a separate automatic meeting group with architecture-routed participants; the new group appears in the sidebar and opens before replies stream
- Automatic meetings preserve the source direct message, while subsequent messages inside the meeting continue with the same group instead of creating another channel
- In a **direct message** chat, pressing `Send` behaves like Slack:
  - your message is posted immediately
  - the direct-message agent shows a working indicator and streams its reply automatically
- In a direct message to an orchestrator declared in `.agent-slack.json`, `Send` automatically selects matching subagents and runs the orchestrator last for synthesis
- In a **group chat**:
  - if a configured orchestrator is a member, `Send` triggers an orchestrator-led meeting across the current chat members
  - otherwise, `Send` starts one selected host-agent session; that host agent owns any native subagent delegation
- `Run Members`, `Auto Meeting`, and `Manual Meeting` remain available when you want to force or shape orchestration explicitly
- Agent CLIs run with project tools enabled so substantive requests must produce findings, not a promise to investigate
- Agent replies are requested as Slack-ready Markdown rather than JSON envelopes; the shared, server-agnostic renderer displays structured JSON from any connected agent system as readable cards, including nested objects and arrays
- Native agent sessions continue in the backend if the initiating browser disconnects, and emitted subagent/final results persist in the meeting thread
- Messages render safe ChatGPT-style Markdown, including headings, lists, links, code blocks, blockquotes, and tables
- Open chats and the sidebar synchronize every two seconds across desktop, web, and the native iOS client; focus changes trigger an immediate refresh
- In the message composer, `Return` sends and `Shift+Return` inserts a newline; IME composition is never submitted prematurely
- Attach files with the paperclip button, paste screenshots, or drag files into the composer. On iPhone and iPad, the picker offers the system photo and file sources; attachments can be sent without accompanying text.
- Images up to 5 MB each (five per turn) are passed directly to Claude Code and Codex; other file types remain available by validated path. The agent is instructed to open and read each attachment before answering.
- Files and images upload to the selected server before the message is posted; messages retain attachment metadata and render previews or download cards after reload
- On mobile, Send stays above the device safe area and People opens the same dynamically discovered agent list in a drawer

## Outside access

- local API: `http://127.0.0.1:8899/api/v1`
- LAN access: enabled by default; use **Copy API URL** from the desktop menu-bar icon
- internet access: put the daemon behind an authenticated reverse proxy or private tunnel; Agent Slack itself does not authenticate requests
- same-origin browser app: the UI and JSON API are served from the same daemon, so no separate frontend build or CORS setup is required

### Run behind a reverse proxy / Tailscale

The browser app supports a URL sub-path. `AGENT_SLACK_BASE_PATH` defaults to
`/agent_slack`; the server accepts requests with or without that prefix, so it
works with proxies that strip the location prefix and proxies that preserve it.
Set it to another leading-slash path to use a different mount, or to an empty
string to disable prefix stripping. Browser API and artifact URLs remain
root-relative in the app and `base-path.js` derives the public mount from its
own script URL. This leaves the un-prefixed API URLs used by the native iOS and
macOS clients unchanged.

The installed Tailscale CLI accepts this form (`tailscale serve --help`):

```sh
tailscale serve --bg --https=443 --set-path /agent_slack http://127.0.0.1:8899
```

For nginx, define the WebSocket mapping once in the `http` block:

```nginx
map $http_upgrade $connection_upgrade {
    default upgrade;
    ''      close;
}
```

Add this exact location once to redirect the no-trailing-slash URL while
retaining its query string:

```nginx
location = /agent_slack { return 308 /agent_slack/$is_args$args; }
```

For strip mode, use a trailing slash on `proxy_pass` to remove the location
prefix:

```nginx
location /agent_slack/ {
    proxy_pass http://127.0.0.1:8899/;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-Prefix /agent_slack;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection $connection_upgrade;
    proxy_buffering off;
    proxy_read_timeout 3600s;
}
```

For keep mode, omit the URI suffix on `proxy_pass` so the daemon receives
`/agent_slack/` and strips it:

```nginx
location /agent_slack/ {
    proxy_pass http://127.0.0.1:8899;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection $connection_upgrade;
    proxy_buffering off;
    proxy_read_timeout 3600s;
}
```

`proxy_buffering off` preserves NDJSON streaming, and the Upgrade headers carry
the voice WebSocket handshake. `X-Forwarded-Proto` lets login cookies include
`Secure` when TLS terminates at the proxy. For strip mode, `X-Forwarded-Prefix`
sets the cookie path to `/agent_slack`; in keep mode the server detects that
path from the request itself.

The stable mobile-client contract, endpoint list, server-selection header, and
NDJSON streaming examples are documented in [MOBILE-API.md](./MOBILE-API.md).

## Permission requests & session notifications

Agent Slack can receive native Claude Code and Codex `PermissionRequest` hooks.
Install the scripts and preview the config snippets with:

```sh
python3 scripts/hooks/install-hooks.py
```

The installer prints mergeable entries for `~/.claude/settings.json` and
`~/.codex/hooks.json`; it does not edit them unless you explicitly pass
`--apply`. Applying first creates timestamped `.bak-*` copies and merges the
entries without removing existing hooks. The scripts use Node's built-in
`fetch` and have no package dependencies. They read the hook token from
`AGENT_SLACK_HOOK_TOKEN` or `<AGENT_SLACK_DATA_ROOT>/hook-token` (the desktop
default is `~/Library/Application Support/agent-slack-desktop/data/hook-token`)
and send requests to `AGENT_SLACK_URL` (default `http://127.0.0.1:8899`).

Permission cards show the source, tool, project, a short summary and expiry.
Approve or deny in the authenticated Agent Slack UI. If the bridge is
unavailable, the request expires, or the user takes no action, the hook prints
nothing and Claude/Codex continue with their own permission prompt. Agent Slack
never auto-approves on a failure path. Push notifications are alerts only; the
hook's synchronous decision is the permission gate. Hook payloads can contain
commands and file paths, so keep the token private and protect access to the
Agent Slack account.

For Claude Code plans, review the live permission card and select **Yes, and use
auto mode** or **Yes, manually approve edits**. Both approve the plan and apply
the chosen mode to the current Claude session only. To stay in plan mode, type
feedback and choose **Send**. If the request expires, answer in Claude Code.
Questions and plans wait up to 540 s for an answer; other tools 100 s.
`<data-root>/hook-debug.jsonl` records each hook outcome (no tool input or token).

Imported project sidebars list host sessions under their project root; the
global Host Sessions view lists sessions outside imported roots. Session
notifications link to the corresponding host conversation. Managed Agent Slack
runs keep streamed text while work is active and show the final response when
the run completes.

Provider-native Claude and Codex sub-agents are grouped under their launching
host session instead of appearing as separate sessions. Their status and
progress are visible in the Agents panel; opening a card shows a read-only
transcript and progress history.

If your Codex config already routes `PermissionRequest` to the VibeBridge hook
at `127.0.0.1:8875`, either replace that entry with the Agent Slack script or
keep both hook handlers in the event list. Existing handlers remain in place
when using the installer; inspect the merged config to avoid duplicate
permission bridges.

## Data layout

Daemon mode stores state under `subsystems/agent_slack/data/` by default. Desktop mode uses its Application Support directory. Both use this layout:

```text
<data-root>/
  servers.json
  servers/<server-id>/
    agents.json
    chats/<chat-id>.json
    memories/<agent-id>.json
    memories/<agent-id>.md
```

## Generic use on other projects

From your AgentSlack checkout, point the server at the project you want to use:

```bash
python3 run.py --project-root "/path/to/your/project" --host 127.0.0.1 --port 8899
```

If the target project uses Claude/Codex-style markdown agent definitions, the app will discover them automatically.

For automatic subagent routing, add the versioned architecture manifest described in [AGENT-SYSTEM-COMPATIBILITY.md](./AGENT-SYSTEM-COMPATIBILITY.md). Without a manifest, DMs, groups, and manual meetings still work.

For the full integration contract, see [REQUIREMENTS.md](./REQUIREMENTS.md).

## Current limits

- group chat orchestration is sequential, not concurrent
- memory summarization remains heuristic
- agent discovery is markdown-definition based; if a project stores agents in a different format, add a discovery adapter in this subfolder

### Share a Codex thread with a terminal

Run `codex app-server daemon start` and open the thread with
`codex resume --remote unix:// SESSION_ID`. For a new thread, use
`codex --remote unix://`. Agent Slack detects the local Codex control socket
and uses the same server for subsequent turns. Both clients must use the
same Codex home. Let the current turn finish before sending from the other client.

A terminal opened in standalone mode must exit and rejoin the shared server
once. With no socket Agent Slack uses ordinary CLI resume. Agent Slack never forks to resolve an ownership conflict. After Claude rejects
a local send before starting a turn, Agent Slack checks the full session ID.
If the unique background owner reports both done and idle, Agent Slack stops
that owner and retries once on the original session. Busy, blocked, ambiguous
and remote MCP sessions require manual review.

### Share an interactive Claude Code terminal

Start a new session with `agent-slack-claude` or reopen an idle conversation
with `agent-slack-claude SESSION_UUID`. The launcher in
`scripts/agent-slack-claude` uses the installed Mac app. It enables only the
local `agent_slack_live` development channel for that invocation. Review
Claude's project and channel trust prompts. A supported Claude Code account
with channels enabled is required. Start a conversation in the terminal so
Agent Slack can discover its transcript. Use a separate launcher invocation
per session and avoid switching threads inside that terminal.

Agent Slack forwards messages over a private per-user Unix socket. Replies
are read from the original transcript. Tool approvals stay in the terminal.
Stopping the wait in Agent Slack does not interrupt the shared Claude process.
If delivery is uncertain, check the terminal before resending. Ordinary
`claude` sessions cannot retroactively enable the channel.

## License

Agent Slack is available under the [MIT License](LICENSE).
