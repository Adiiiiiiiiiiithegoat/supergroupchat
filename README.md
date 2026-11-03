# supergroupchat

Group chat between you, a Planner Claude and Claude Code, running a build loop you can pause and branch. See CLAUDE.md for the full design.

Setup:
    python -m venv .venv
    .venv\Scripts\activate
    pip install -r requirements.txt
    python -m playwright install chromium
    copy .env.example .env
    python -m backend.auth_setup
    run.bat
Then open http://localhost:8787 (binds 127.0.0.1 only) and log in.

## Login

Single user: password (argon2 hash) + TOTP code. `python -m backend.auth_setup` asks for a password, shows a QR code
for your authenticator app, checks one code, and writes `PASSWORD_HASH`, `TOTP_SECRET`, `SESSION_SECRET` into `.env`.
Re-running it replaces them and logs out every session. Run it in a normal terminal (it asks for input).

- Every route and the websocket need a session, except `GET/POST /login`. Sessions last 7 days and are stored hashed in
  the `sessions` table: **Log out** deletes yours; `DELETE FROM sessions` in `data/sgc.db` kills all of them.
- POSTs and the websocket must have `Origin` = `https://groupchat.solutionhaven.net` or `http://localhost:<PORT>` /
  `http://127.0.0.1:<PORT>`.
- 5 failed logins from one IP (`CF-Connecting-IP`, so the real client behind the tunnel) in 15 minutes lock that IP out
  for 15 minutes. Every failed attempt is printed and appended to `data/auth.log`.
- `ALLOW_LOCAL=1` skips login for loopback requests without `CF-Connecting-IP`. cloudflared also connects from
  127.0.0.1, but Cloudflare always adds that header, so tunnel traffic still needs a login.
- Lockouts and the "TOTP code already used" marker are in memory; a restart clears them.
- Tests: `python -m backend.test_auth`

## Remote access (Cloudflare Tunnel)

`start-all.bat` starts the server and `cloudflared tunnel run --token %TUNNEL_TOKEN%` (token from `.env`). The tunnel
"supergroupchat" is remotely managed: its ingress (groupchat.solutionhaven.net → http://localhost:8787, else 404)
lives in Cloudflare, not in a local config file.

**Headless (everyday):** the desktop shortcuts run `pythonw start-hidden.pyw` (start) and `start-hidden.pyw stop`;
`stop.bat` does the same stop. Start skips whichever of server/tunnel is already up (found by port: 8787 and the
tunnel's metrics port 20241), waits for both, then opens https://groupchat.solutionhaven.net; if either fails it shows
a message box naming it and its log. Output goes to `data/logs/server.log` / `tunnel.log` (rotated to `.1` past 5 MB).
Stop kills the server's process tree (agent turns and services go with it; services that were running come back on the
next start, as with any restart). `run.bat` / `start-all.bat` stay for debugging with visible windows. There's no
`.pyw` file association on this machine, so the shortcuts name `pythonw.exe` explicitly; icons are in `tools/`.

Always-on instead (from an admin terminal; not installed by default):

    cloudflared service install <TUNNEL_TOKEN>

That runs only the tunnel as a Windows service; the server itself still needs `run.bat` (or a scheduled task).
`cloudflared service uninstall` removes it.

Use: **New run** (pick a folder or a recent one), describe what you want, then **Start building**. The one header
button follows the run state (Start building / Pause / Resume); Stop, Archive and Delete are in the ⋯ menu (Delete
only removes the run from the app, never the workspace). Hover a message (long-press on a phone) and choose
**Ask about this** for a side thread; nothing is created until you send the first question. Closing it offers
Discard or Send note to main chat (the note is editable first). On touch screens every message shows a small
**Ask** button, and long-pressing a message opens its side thread too. Each sidebar run has its own ⋯ menu
(Archive / Stop / Delete) on hover. Keyboard: `/` types a message, `Esc` closes the side thread, `Alt+↑/↓` switches
runs (also listed in the account menu). The tab title and icon show `● Needs you` when the Planner is waiting.

Contrast: every text/background pair in both themes is AA (4.5:1 text, 3:1 UI). Filled buttons use `#BD5938`
(white text 4.52:1; `#C6613F` only reaches 4.05:1), and `#D97757` is kept for accents (pills with dark text,
highlights, borders, dark-theme focus). When changing a colour token, recheck its pairs. Closed side threads reopen read-only from the chip
under their message. Theme (System/Light/Dark) and Log out are in the account menu.

Self-check for the status/tool parsing: `python -m backend.agents`

## Research, attachments, screenshots

- **Research:** the Planner has `WebSearch` and `WebFetch` (still no Edit/Write). `prompts/planner.md` tells it to
  look things up when a decision depends on current docs, versions, APIs or comparisons, and to cite the URLs.
- **Attachments:** both composers take images and PDFs from the paperclip button, Ctrl+V (images) or drag-and-drop
  anywhere over the chat column / side thread (a dashed drop zone shows). Previews with remove buttons appear above
  the text box; a message can be attachments only. PNG, JPG, WebP, GIF and PDF up to 20MB each; the type comes from
  the file's first bytes, never its name. Files go to `<workspace>/.sgc/attachments/<random>.<ext>`.
  The Planner's prompt lists their full paths and tells it to Read them; it can hand a path to the Executor.
- **Serving:** `GET /api/runs/<id>/files/<attachments|screenshots>/<name>` needs a login like every route, and only
  serves names like `abc.png` (letters, digits, `._-`; png/jpg/gif/webp/pdf; no slashes) that resolve inside that
  run's `.sgc/attachments` or `.sgc/screenshots`, with `nosniff`. Uploads are a raw POST body (not multipart) so the
  20MB cap holds while the file streams in.
- **Screenshots:** `python tools/screenshot.py <url-or-html-file> <name>` (run from the workspace) saves full-page
  `.sgc/screenshots/round-<N>-<name>-1440.png` and `-390.png` and prints any page errors. The backend sets
  `SGC_ROUND` and appends the helper's full path to every Executor instruction. Screenshots written during a round
  are attached to the Executor's message (thumbnails, click to enlarge) and listed in the Planner's prompt, which
  tells it to Read them and review the UI before marking visual work DONE. The helper runs with the `python` on
  PATH, so that one needs `playwright` (from requirements.txt) and its Chromium.
- **Git:** new workspaces get `.sgc/attachments/` and `.sgc/screenshots/` in their default `.gitignore`. Workspaces
  with an older `.gitignore` are covered by `.sgc/.gitignore` (written the first time either folder is created), so
  uploads never land in `sgc: round N` commits; only that small `.sgc/.gitignore` does.
- Prompt changes apply to new runs only (system prompt snapshot), so runs created before this keep the old prompts.
- Tests: `python -m backend.test_attachments` (upload limit, type sniffing, path traversal, auth/Origin).

## Models

- Each run has a Planner model and an Executor model (the chip button in the header, and the New run dialog):
  Default (the CLI's), `fable`, `opus`, `sonnet`, `haiku` (the aliases `claude --help` names for `--model`), or
  Custom for a full model name. Names must match `[A-Za-z0-9][A-Za-z0-9._:[\]-]{0,79}`: `claude` is a `.cmd` shim
  and cmd.exe re-parses its arguments, so nothing with spaces or `&|<>^"` gets near it.
- The model is read per turn and passed as `--model` alongside `--resume`, so a change applies from that agent's
  next turn in the same session (tested: haiku then sonnet, same session id, the second turn remembered the first).
  Side threads use the Planner model.
- Each agent message stores the model that actually answered (`message.model` from the stream-json `assistant`
  events, main agent only) and shows it next to the name.
- A rejected model is not a usage limit. Claude Code 2.1.317 answers an unknown name with a 404 "There's an issue
  with the selected model", and a model the plan doesn't include (`fable` on Pro) with a 429 "You're out of usage
  credits. Switch to another model" plus a `rate_limit_event` with `errorCode: credits_required` and a reset time.
  Both are treated as a model error: a highlighted system message with the CLI's text, the loop pauses, nothing is
  retried and no auto-resume is scheduled. A rejected Executor turn isn't counted or committed.

## Services (Terminals)

- Long-running processes per run (dev servers, watchers, databases). The Executor manages them with
  `python tools/svc.py start <name> -- <command> | stop <name> | restart <name> | status | logs <name> [--tail N]`;
  the full path is in every Executor instruction's footer. For `&&` or pipes, quote the command as one argument.
- The backend runs `cmd /c <command>` with the workspace as cwd, in its own process group (a Ctrl+C in the server
  console doesn't end them). Output goes through a pipe to `<workspace>/.sgc/logs/<name>.log` (moved to `.log.1`
  past 5MB) and live to the UI. Services persist across rounds; the ones running when the server stops are started
  again (same command) when it starts.
- **Job Objects:** each run has a Windows Job Object with kill-on-close (`backend/jobs.py`). Agent turns and services
  are put in it, so everything they start belongs to it too. Run **Stop** stops the services and terminates the
  job, which also kills processes the Executor left behind whose parent already exited (`taskkill /T` can't reach
  those). If the backend dies, Windows kills the job's processes, so nothing is orphaned; startup restarts the
  services. **Delete** run does the same and forgets its services. Single services stop with `taskkill /T /F`.
- **Helper API** `/svc/*`: only loopback requests without `CF-Connecting-IP` (so never via the tunnel), and only
  with the run's token (`X-SGC-Token`). The backend makes a random token per run each start and passes it to
  Executor turns as `SGC_RUN_TOKEN` with `SGC_SVC_URL`; a token only reaches its own run's services. The UI routes
  (`/api/runs/<id>/services...`) need a login like everything else.
- **UI:** the terminal button in the header (with a running count) opens Terminals: each service with its status,
  Start/Restart and Stop, and a live tail of the selected log. Side panel on desktop, bottom sheet on phones.
- The Planner gets a services list (status, command, log path) with each Executor report and can Read the logs.
- `.sgc/logs/` is in the default `.gitignore` and `.sgc/.gitignore` (older `.sgc/.gitignore` files get it appended).
- Tests: `python -m backend.test_services`, `python -m backend.jobs`.

## Planner subagents

The Planner's tool list includes the subagent tool (`Task` in the init event, called as `Agent`). Tested with a real
turn on 2.1.317 (twice): a general-purpose subagent started by the Planner had no Write/Edit tools (its ToolSearch
for them found nothing) and its shell write (`echo ... > file`) was denied by `--permission-prompts none`; the folder
was unchanged on disk. So subagents stay allowed. If a CLI update changes that, add `Agent Task` to the Planner's
`--disallowedTools` in `backend/agents.py`.

## MCP servers

Agent turns load no MCP servers: every turn passes `--strict-mcp-config --mcp-config data/mcp-none.json` (an empty
`mcpServers`), so user-level servers (a broken Neon, say), plugin servers, the workspace's `.mcp.json` and the
claude.ai connectors are all skipped. Checked with real turns on 2.1.317: the init event's `mcp_servers` is `[]` for
both agents.

To give a run's Executor some servers, tick them under **MCP servers for the Executor** in the model menu (or
`POST /api/runs/{id}/mcp {"servers": [...]}`). The list offers servers from `~/.claude.json` (user scope and this
workspace's local scope) and the workspace's `.mcp.json`. Each turn writes the chosen definitions to a temporary
`data/mcp-*.json` file (deleted after the turn, because definitions can hold tokens) and allows their tools with
`mcp__<server>`. The Planner never gets any, since server tools can write. claude.ai connectors and plugin servers
can't be enabled this way. Tested with a real turn: a stdio server enabled for the Executor showed as `connected` and
its tool returned its value.

## Differences from the spec (checked against Claude Code 2.1.316, re-checked on 2.1.317)

All spec flags exist. Changes:
- System prompts use `--append-system-prompt-file prompts/*.md` (works, but isn't listed in `--help`). `claude` resolves
  to `claude.cmd`, and cmd.exe cuts a multi-line `--append-system-prompt` argument at the first newline.
- The prompt always goes via stdin, never argv: same newline problem, and `--allowedTools` is variadic so a trailing
  positional prompt would be eaten as a tool name.
- Added `--permission-prompts none`, so a tool outside the allowlist is denied instead of hanging a headless turn.
- Your user-level `~/.claude/CLAUDE.md` is kept out of Planner/Executor sessions. `--setting-sources project,local`
  does **not** do this in 2.1.316 (tested: the user CLAUDE.md still loaded). The backend writes
  `data/agent-settings.json` with `{"claudeMdExcludes": ["C:/Users/<you>/.claude/CLAUDE.md"]}` and passes it via
  `--settings`. Tested with a real turn: the user file is gone, the workspace's own CLAUDE.md still loads.
  (`CLAUDE_CODE_DISABLE_CLAUDE_MDS=1` also exists but drops the workspace CLAUDE.md too.)
  Because `claudeMdExcludes` is undocumented, every server start runs a background self-check: one short Planner
  turn with the normal flags in a temp folder whose CLAUDE.md holds a random marker. The agent must echo the marker,
  answer `USER_CLAUDE_MD=NO`, and not quote your CLAUDE.md's first line. Otherwise a warning banner appears on the
  page (also returned in `/api/config`) and is printed in the console with the CLI version. `SKIP_STARTUP_CHECK=1` in
  `.env` turns it off.
- `ANTHROPIC_API_KEY` is stripped from the child env so turns always use the Claude Pro login.
- Sessions use the CLI default `--system-prompt-snapshot on`: an edit to `prompts/*.md` only affects new runs.
- Usage/rate limits: a turn counts as limited if the stream's `rate_limit_event` says `rejected`, or the result is an
  error with `api_error_status` 429 or limit wording ("usage limit", "hit your limit", ...). The run pauses with the
  reset time. A limited Executor turn isn't counted as a round or committed; Resume reruns the same instruction.
  This was tested with simulated results only, because I couldn't trigger a real limit, so the exact wording a real
  limit produces is a best guess.
- Auto-resume: if the loop was running and the reset time is known, the run auto-resumes 60s after the reset. The
  top bar shows "Auto-resuming at …" with a Cancel button. Stop, manual Start/Resume, or a main-thread message also
  cancel it. The time is stored on the run (`auto_resume_at`) and re-scheduled on server start; an overdue one fires
  right away. If the reset time is unknown, it just pauses and waits for you.
- Round cap sets status `stopped`. Planner `NEED_ADITYA` sets `paused` (reply, then Resume).
- While paused, an executor report waits for Resume before the Planner reviews it, unless you send a message (then
  the Planner gets the report and your message together).
- Workspaces with no commits get an empty `sgc: initial` commit so `git diff --stat HEAD~1` works from round 1.
