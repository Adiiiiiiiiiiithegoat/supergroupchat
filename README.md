# supergroupchat

A private group chat between you and two Claude Code sessions: a **Planner** that thinks and reviews, and an
**Executor** that writes the code. They pass work back and forth in a loop while you watch, pause, step in, or
ask side questions.

It runs on your own Windows machine, drives the `claude` CLI in headless mode, and uses your Claude Pro / Max
login. No Anthropic API key is involved.

```
 you ──discuss──▶ Planner ──instruction──▶ Executor ──edits code──▶ workspace
                     ▲                                                   │
                     └──── report + git diff --stat ◀── auto-commit ◀────┘
                                (repeats until STATUS: DONE / NEED_ADITYA / round cap)
```

---

## Contents

- [How it works](#how-it-works)
- [Features](#features)
- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Using it](#using-it)
- [Configuration](#configuration)
- [Project layout](#project-layout)
- [Login and security](#login-and-security)
- [Remote access (Cloudflare Tunnel)](#remote-access-cloudflare-tunnel)
- [Feature details](#feature-details)
- [How the agents are driven](#how-the-agents-are-driven)
- [Tests](#tests)
- [Roadmap](#roadmap)

---

## How it works

1. **Discuss.** You describe what you want built. The Planner can read the target folder (the *workspace*) and
   research on the web, but it can't edit anything. Before you start the loop it only plans.
2. **Start building.** The Planner writes the first instruction for the Executor.
3. **Loop.** Each round:
   - The Executor carries out the instruction and reports back.
   - The backend commits the workspace (`sgc: round N`) and collects `git diff --stat HEAD~1`.
   - The Planner reviews the report, the diff, any screenshots and the running services, then writes the next
     instruction.
   - Every Planner message ends with `STATUS: CONTINUE`, `STATUS: DONE` or `STATUS: NEED_ADITYA`. Only
     `CONTINUE` keeps the loop going. A round cap (`MAX_ROUNDS`, default 15) stops it either way.
4. **Pause / Stop / Resume.** Pause waits for the current step to finish. Stop kills everything right away.
   While a run is paused, your messages go to the Planner, which can change its next instruction.
5. **Side threads.** Ask about any message without adding to the main conversation. The Planner session is
   forked (`--resume … --fork-session`). Changes you agree on there are passed to the main Planner (the side
   Planner ends its reply with `FOR MAIN:`), which folds them into the Executor's next instruction.

The workspace can be any folder. If it isn't a git repo yet, the backend runs `git init` on it.

## Features

- **Live streaming:** the reply appears token by token, with the agent's current tool call shown as it runs.
- **Side threads** on any message, each with its own forked Planner session.
- **Per-run models** for the Planner and the Executor. A change applies from the next turn.
- **Attachments:** paste, drop or attach images and PDFs.
- **Visual review:** the Executor screenshots the app it's building (desktop and phone widths) and the Planner
  looks at the screenshots before it calls UI work done.
- **Planner web research** (WebSearch and WebFetch), with source URLs cited.
- **Activity and services:** a live feed of each agent's notes and tool calls; long-running dev servers and watchers that persist across rounds, with live logs in the UI.
- **Executor permissions:** *Allow everything* (bypass) or *Ask first*, where each tool call outside the
  allowlist shows up in the chat as Allow / Always allow / Deny.
- **Token savings:** sessions are resumed only while the prompt cache is warm, keep-alive pings keep them warm,
  context compacts at 200k, and the Planner can give the Executor a clean session for unrelated work.
- **Usage:** 5-hour and weekly plan usage in the control rail and status bar, plus tokens per round and per project.
- **Usage limits:** when a limit is hit the run pauses, resumes on its own a minute after the reset, and carries on
  where it was cut off.
- **Prompting per model:** the Planner writes instructions the way Anthropic recommends for the Executor's model.
- **Remote access** over a Cloudflare Tunnel, behind a password + TOTP login. The layout works on phones.
- **Terminal-style UI** in light and dark, with WCAG AA contrast in both. A command palette (Ctrl+K), keyboard
  shortcuts, and a tab badge when the Planner needs you.

## Requirements

- Windows 10/11 (process handling uses Job Objects and `taskkill`)
- Python 3.11+
- [Claude Code](https://docs.claude.com/en/docs/claude-code) installed and logged in (`claude` on `PATH`)
- Git
- Optional: `cloudflared` for remote access

## Quick start

```bat
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python -m playwright install chromium
copy .env.example .env
python -m backend.auth_setup
run.bat
```

Then open <http://localhost:8787> and log in. The server only listens on 127.0.0.1.

`auth_setup` asks for a password, shows a QR code for your authenticator app, checks one code, and writes the
secrets into `.env`. Run it in a normal terminal, because it reads from the keyboard.

> Run the server with `run.bat` or `python -m backend.main`, never `uvicorn --reload`. Reload mode can switch
> asyncio to the selector loop, and that loop can't start subprocesses on Windows.

## Using it

- **New project:** pick a folder (or a recent one), describe what you want, then click **Start building**.
- **Layout:** projects on the left, the chat in the middle, a control rail on the right. In the chat the Planner's
  messages sit in the left lane and each Executor reply sits beside the instruction it answers, in the right lane,
  with the round number between them. Your messages and system notes span both lanes. Below 1100px the projects list
  becomes a drawer (≡); on a phone, chat and control are two tabs.
- The header's main button follows the run state: **start building**, **pause** or **resume**. Stop, rename,
  archive and delete are in the ⋯ menu (and the command palette). Delete removes the project from the app and never
  touches the workspace.
- **Folding:** click a message's text (or its ▾) to fold it to its header plus a short summary, in its lane;
  click the folded card to open it again. The round label between
  the lanes (or **fold all**, or the palette) folds both cards of a round. Both agents end each message with a
  `SUMMARY:` line (about 20 output tokens, no extra calls); the app stores it, hides it from the chat, and cuts it
  from the instruction before the Executor sees it. Older messages without one show their first sentence. Folds
  are remembered per browser.
- **Side thread:** hover a message (on a phone, long-press it or tap **ask**) and choose **ask**. It opens over the
  control rail. Nothing is created until you send the first question. Agree on a change there and it goes to the
  main Planner automatically ("Sent to the main Planner" shows in the thread). When you close it you can discard it
  or send an editable note to the main chat. A closed thread reopens read-only from the chip under its message or
  the rail's side-thread list.
- **Control rail:** the round tracker with each round's diff (click one to jump to it), each agent's context and
  cache use, what the agent is doing right now, the services with logs / restart / stop, and the side threads.
  **full activity** opens the whole feed: what the agents say and do, in order, with tool calls folded into lines
  like "read 3 files, ran 2 shell commands" (open one for the calls).
- **Status bar** (bottom): run state and round; click the models to change them, MCP servers too, or the
  permission mode (`allow-all` / `ask-first`) to switch it.
- **Keyboard:** `Ctrl+K` opens the command palette (every action, plus "go to <project>" and themes), `/` focuses
  the composer, `Esc` closes the side thread or activity, `Alt+↑/↓` switches projects.
- The tab title and icon show `● Needs you` when the Planner is waiting for you, and a short chime plays.

## Configuration

`.env` (copy it from `.env.example`):

| Key | Default | Meaning |
|---|---|---|
| `PORT` | `8787` | HTTP port (127.0.0.1 only) |
| `MAX_ROUNDS` | `15` | Rounds per Start/Resume before the loop pauses (Resume grants that many more) |
| `DEFAULT_WORKSPACE` | | Folder suggested for new runs |
| `KEEP_WARM_HOURS` | `8` | How long after a run's last message to keep pinging its sessions so the prompt cache stays warm (`0` = off) |
| `PLANNER_ROLLOVER_TOKENS` | `120000` | Planner context size at which it writes handoff notes and continues in a fresh session (`0` = off) |
| `SKIP_STARTUP_CHECK` | `0` | `1` skips the startup CLAUDE.md-exclusion self-check (one short Planner turn) |
| `PASSWORD_HASH`, `TOTP_SECRET`, `SESSION_SECRET` | | Written by `python -m backend.auth_setup` |
| `ALLOW_LOCAL` | `0` | `1` lets requests from this machine (not through the tunnel) skip login |
| `TUNNEL_TOKEN` | | cloudflared run token, used by `start-all.bat` and `start-hidden.pyw` |
| `PUBLIC_URL` | `https://groupchat.solutionhaven.net` | The tunnel's public hostname: the allowed `Origin`, and what Start opens |

Agent behaviour lives in `prompts/planner.md` and `prompts/executor.md`. Sessions snapshot their system prompt,
so edits there only affect **new** runs.

## Project layout

```
backend/
  main.py          FastAPI app: REST + websocket, loop driver, keep-alives, auto-resume
  agents.py        claude CLI runner: flags, stream-json parsing, STATUS/FRESH parsing (self-check: python -m backend.agents)
  db.py            sqlite (data/sgc.db): runs, threads, messages, sessions, services
  auth.py          login, sessions, Origin checks, lockout
  auth_setup.py    password + TOTP setup
  services.py      long-running per-run processes and their logs
  jobs.py          Windows Job Objects (kill-on-close)
  test_*.py        tests
frontend/          index.html + login.html (vanilla JS/CSS, no build step)
prompts/           system prompts appended for the Planner and the Executor
tools/
  svc.py           service helper the Executor calls
  screenshot.py    Playwright screenshot helper the Executor calls
run.bat            server, visible window
start-all.bat      server + tunnel, visible windows
start-hidden.pyw   server + tunnel, no windows (desktop shortcut); "stop" argument stops both
stop.bat           stops the server tree and the tunnel
data/              db, logs, generated agent settings (gitignored)
PLAN.md            build plan / checklist
```

## Login and security

One user, logged in with a password (argon2 hash) and a TOTP code. Re-running `auth_setup` replaces the secrets
and logs out every session.

- Every route and the websocket need a session, except `GET/POST /login`. Sessions last 7 days and are stored
  hashed in the `sessions` table. **Log out** deletes yours, and `DELETE FROM sessions` in `data/sgc.db` ends all
  of them.
- POSTs and the websocket must send `Origin` = `PUBLIC_URL`, `http://localhost:<PORT>`
  or `http://127.0.0.1:<PORT>`.
- 5 failed logins from one IP in 15 minutes lock that IP out for 15 minutes. The IP comes from
  `CF-Connecting-IP`, so it's the real client behind the tunnel. Failures are printed and appended to
  `data/auth.log`.
- `ALLOW_LOCAL=1` only applies to loopback requests **without** `CF-Connecting-IP`. cloudflared also connects
  from 127.0.0.1, but Cloudflare always adds that header, so tunnel traffic still has to log in.
- Lockouts and the "TOTP code already used" marker are kept in memory, so a restart clears them.
- `ANTHROPIC_API_KEY` is removed from the agents' environment, so turns always use the Claude login.

## Remote access (Cloudflare Tunnel)

The tunnel "supergroupchat" is remotely managed. Its ingress (`groupchat.solutionhaven.net` →
`http://localhost:8787`, everything else → 404) is configured in Cloudflare, not in a local file.

- **Always up (watcher):** `pythonw start-hidden.pyw watch` checks every 20 s and restarts the server if it
  stops answering for ~1 min, and the tunnel if it dies or stays unconnected for 5 min (cloudflared exits for good
  when DNS isn't up yet, e.g. right after boot or a network switch: that took the site down on 2026-12-06). A
  "Supergroupchat watcher" shortcut in the Startup folder runs it at login; the desktop Start shortcut also
  launches it (only one ever runs). Stop writes `data/stopped` so the watcher stands down until the next Start or
  login. Restarts are logged to `data/logs/watch.log`. It can't help while the laptop sleeps.
- **Everyday (headless):** the desktop shortcuts run `pythonw start-hidden.pyw` and `pythonw start-hidden.pyw
  stop`. Start skips whatever is already running (it checks ports 8787 and 20241, the tunnel's metrics port),
  waits for both, then opens the site. If either fails, a message box names it and its log. Logs go to
  `data/logs/server.log` and `tunnel.log`, rotated to `.1` past 5 MB. Stop kills the server's whole process tree,
  including agent turns and services; services that were running start again on the next start. Icons are in
  `tools/`. There's no `.pyw` file association on this machine, so the shortcuts call `pythonw.exe` directly.
- **Debugging:** `run.bat` (server only) or `start-all.bat` (server + tunnel), both in visible windows.
- **Always-on tunnel** (admin terminal, not installed by default): `cloudflared service install <TUNNEL_TOKEN>`.
  That service covers only the tunnel; the server still needs to be started. Remove it with
  `cloudflared service uninstall`.

### Your own copy (another machine, same domain)

Each copy needs its **own** tunnel and hostname; never reuse someone else's token (two connectors on one tunnel
split traffic between both laptops). Anyone with a Cloudflare account role that can manage tunnels and DNS on
`solutionhaven.net` (e.g. Administrator, or Cloudflare Zero Trust + DNS) does this themselves:

1. Zero Trust → Networks → Tunnels → Create a tunnel → Cloudflared. Name it after yourself, e.g. `sgc-<name>`.
2. Copy the token from the install command (the long `eyJ...` string). Don't run the command. Put it in your
   `.env` as `TUNNEL_TOKEN=`.
3. Next → Public hostname: subdomain e.g. `<name>-groupchat`, domain `solutionhaven.net`, type HTTP, URL
   `localhost:8787`. Save. Cloudflare creates the DNS record.
4. In `.env`, set `PUBLIC_URL=https://<name>-groupchat.solutionhaven.net` (without it every POST and the websocket
   are refused as a bad Origin), then `python -m backend.auth_setup` for your own login.
5. `start-all.bat`. The site is live once the tunnel window shows "Registered tunnel connection".

If the dashboard has no Create button or the hostname step can't pick `solutionhaven.net`, your role lacks the
permission: ask the account owner to raise it (Members → your role), not to make the tunnel for you.

## Feature details

### Models

- Each run has a Planner model and an Executor model: Default (the CLI's), `fable`, `opus`, `sonnet`, `haiku`, or a
  custom name. Custom names must match `[A-Za-z0-9][A-Za-z0-9._:[\]-]{0,79}`. `claude` is a `.cmd` shim and
  cmd.exe re-parses its arguments, so nothing with spaces or `&|<>^"` is allowed through.
- `--model` is passed on every turn together with `--resume`, so a change applies from the agent's next turn in the
  same session. Side threads use the Planner model. Each message shows the model that actually answered.
- A rejected model is treated as a model error, not a usage limit. That covers an unknown name (404) and a model
  your plan doesn't include (429 `credits_required`). Either one posts a highlighted system message and pauses the
  loop with no retry and no auto-resume. A rejected Executor turn isn't counted or committed.

### Executor permissions

- **Allow everything** (default): `--permission-mode bypassPermissions`.
- **Ask first:** `--permission-mode acceptEdits` plus an allowlist (file tools, common dev commands, and the
  `vercel` / `neonctl` / `curl` cloud CLIs, so the Executor can do cloud setup once you've logged in). Any other
  tool call is sent to the UI as a permission prompt (`--input-format stream-json --permission-prompt-tool stdio`)
  and you choose Allow, Allow and don't ask again, or Deny.
- In both modes `Monitor` is disallowed, because every Monitor event re-reads the whole context.

### Sessions and token use

- Claude Code's prompt cache lasts an hour. Resuming a session after that re-writes its whole context at 2x the
  input price. So the Executor resumes its session only while the cache is warm (under about 55 min since its
  last turn) and starts a fresh session otherwise. The exception is a turn that was cut off, which always continues.
- **Cold Planner:** once the Planner's context is over ~40k tokens, a cold session is replaced by a fresh one too
  (side threads included). It starts from the Planner's own handoff notes, which its first keep-alive after new
  chat asks it to write while still warm, plus the chat since those notes. With no notes yet (laptop asleep, usage
  limit) it gets all of Aditya's messages and the most recent ~15k tokens of chat. Smaller contexts just resume.
- **Planner rollover:** when a warm Planner's context passes `PLANNER_ROLLOVER_TOKENS` (120k), its next turn first
  writes handoff notes (you see them stream in the live card), then continues in a fresh session seeded the same
  way. This replaces re-reading a huge context on every call and Claude Code's generic auto-compact at 200k.
- **Keep-alives:** one-line turns refresh warm sessions every ~50 min until `KEEP_WARM_HOURS` after the run's last
  message.
- **`EXECUTOR: FRESH`:** when the next task has nothing to do with the Executor's recent work, the Planner adds this
  line and the Executor starts a clean session.
- Both agents auto-compact at 200k (`CLAUDE_CODE_AUTO_COMPACT_WINDOW`).
- Each message card shows its token counts: context size, tokens read, and tokens written to the cache (billed at
  2x input; shown in amber from 50k up, which means a re-write). The run menu (⋯) totals them per agent.

### Crashes and long jobs

- If `claude` doesn't start at all (its auto-update removes the program for 10-15 s), the turn is run again after 20 s.
- If the Executor crashes mid-turn it is retried once in the same session, then the run pauses. A crash isn't counted
  or committed, and Resume continues it.
- `ScheduleWakeup`, `CronCreate` and `Monitor` are disallowed for the Executor: they end the turn expecting a wake-up
  that a one-shot `claude -p` never gets. Its prompt says to wait for long jobs inside the turn instead, and
  `BASH_MAX_TIMEOUT_MS` lets one command wait up to 30 minutes.

### Prompting notes per model

- `prompts/models/<model>.md` holds short notes distilled from Anthropic's "Prompting Claude ..." pages. For a model
  without one, sgc fetches its page once and has a Sonnet turn distil it into `data/model-notes/` (gitignored; delete a
  file to remake it). With no page or no network the loop goes on without notes and tries again an hour later.
- The Planner gets the notes for the Executor's model with its first message after Start, and again when that model
  changes or the Planner's session is fresh. An alias ("opus") or the default counts as what it last ran as.

### Plan usage

- Claude Code reports 5-hour and weekly usage (`rate_limit_event.unifiedWindows`, tested on 2.1.358) with every turn. The last values
  are kept in the db. They are display only: nothing pauses until a limit is actually hit. Use outside sgc shows up
  at the next agent turn.
- Tokens per round cover the instruction, any cut-off tries and the round itself. Turns you stopped, keep-alives and
  handoff notes report no usage to the chat, so they aren't in the totals.

### Usage limits and auto-resume

- A turn counts as limited if the stream's `rate_limit_event` says `rejected`, or if the result is an error with
  status 429 or limit wording. The run pauses and shows the reset time. A limited Executor turn isn't counted or
  committed. Resume continues it in the same session, however long the wait was, with a note to carry on from where
  it left off. Stop and a server restart work the same way (`runs.executor_cut` marks the unfinished turn). If Claude
  Code no longer has the session, a fresh one is told to pick up from the uncommitted edits.
- If the reset time is known, the run resumes on its own 60 s after the reset. The header shows "Auto-resuming
  at …" with a Cancel button. Stop, a manual Start or Resume, or a message in the main thread cancels it too. The
  time is stored on the run, so it survives a restart.
- Limit detection has only been tested against simulated results (no real limit could be triggered), so the
  exact wording of a real limit is a best guess.

### Research, attachments and screenshots

- **Research:** the Planner has `WebSearch` and `WebFetch` (still no Edit/Write). Its prompt tells it to look
  things up when a decision depends on current docs, versions or APIs, and to cite the URLs.
- **Attachments:** PNG, JPG, WebP, GIF and PDF, up to 20 MB each. Use the paperclip, Ctrl+V (images) or drag and
  drop, in either composer. The type is read from the file's first bytes, never from its name. Files are saved to
  `<workspace>/.sgc/attachments/`, and the Planner's prompt lists their paths so it can Read them or pass them to
  the Executor. Uploads are a raw POST body, so the 20 MB cap holds while the file streams in.
- **Screenshots:** `python tools/screenshot.py <url-or-html-file> <name>` saves full-page
  `.sgc/screenshots/round-<N>-<name>-1440.png` and `-390.png` and prints any page errors. The helper's path is
  added to every Executor instruction. Screenshots taken during a round are attached to the Executor's message and
  listed for the Planner to review. The `python` on `PATH` needs `playwright` and its Chromium.
- **Serving:** `GET /api/runs/<id>/files/<attachments|screenshots>/<name>` requires a login, accepts only plain
  file names (letters, digits, `._-`, an allowed extension), must resolve inside that run's `.sgc` folder, and
  sends `nosniff`.
- **Git:** `.sgc/attachments/`, `.sgc/screenshots/` and `.sgc/logs/` are ignored, through the default
  `.gitignore` for new workspaces or through `.sgc/.gitignore` for existing ones. Uploads never end up in
  `sgc: round N` commits.

### Services (Terminals)

- The Executor manages long-running processes with
  `python tools/svc.py start <name> -- <command> | stop <name> | restart <name> | status | logs <name> [--tail N]`.
  For `&&` or pipes, quote the command as one argument.
- Each service runs as `cmd /c <command>` in the workspace, in its own process group. Output goes to
  `<workspace>/.sgc/logs/<name>.log` (rotated past 5 MB, ANSI colours stripped) and live to the UI. Services keep
  running across rounds, and the ones running when the server stops are started again when it starts.
- **Job Objects:** each run has a kill-on-close Windows Job Object. Agent turns and services are placed in it, so
  everything they start belongs to it. **Stop** terminates the job, which also catches orphaned grandchildren
  that `taskkill /T` can't reach. If the backend dies, Windows kills the job's processes.
- **Helper API** (`/svc/*`): loopback only, never through the tunnel, and it needs that run's random per-start
  token (`X-SGC-Token`, passed to Executor turns as `SGC_RUN_TOKEN`).
- The Planner gets the services list (status, command, log path) with each Executor report.

### MCP servers

- Agent turns load **no** MCP servers by default: every turn passes `--strict-mcp-config --mcp-config
  data/mcp-none.json`. That skips user-level servers, plugin servers, the workspace's `.mcp.json` and claude.ai
  connectors.
- To give a run's Executor some servers, tick them in the model menu (or call
  `POST /api/runs/{id}/mcp {"servers": [...]}`). The choices come from `~/.claude.json` and the workspace's
  `.mcp.json`. Each turn writes the chosen definitions to a temporary `data/mcp-*.json` file, which is deleted
  afterwards because definitions can contain tokens.
- The Planner never gets MCP servers, since their tools can write.

## How the agents are driven

Each turn is one subprocess:

```
claude -p --output-format stream-json --verbose --include-partial-messages [--resume <session>] [--model <m>] ...
```

The working directory is the workspace and the prompt goes in on stdin. The stream is parsed line by line:
partial text and tool summaries go to the UI live, and the final `result` event supplies the reply text and the
`session_id`.

| | Planner | Executor |
|---|---|---|
| Tools | `Read Glob Grep WebSearch WebFetch`, read-only git, subagents | everything (bypass) or an allowlist + UI prompts |
| Disallowed | `Edit Write NotebookEdit Monitor` | `Monitor` |
| Unlisted tool | denied (`--permission-prompts none`) | allowed (bypass) or asked in the UI |
| System prompt | `prompts/planner.md` | `prompts/executor.md` |

Differences from the original spec, verified against Claude Code 2.1.316–2.1.325 on this machine:

- System prompts use `--append-system-prompt-file`, which works but isn't listed in `--help`. Because `claude` is
  `claude.cmd`, cmd.exe cuts a multi-line `--append-system-prompt` at the first newline.
- The prompt always goes through stdin, never argv. That avoids the same newline problem, and `--allowedTools` is
  variadic, so a trailing prompt would be read as a tool name.
- **Your `~/.claude/CLAUDE.md` is kept out of agent sessions.** `--setting-sources project,local` doesn't do this
  (tested). Instead the backend writes `data/agent-settings.json` with `claudeMdExcludes` and passes it via
  `--settings`. The workspace's own CLAUDE.md still loads. Because `claudeMdExcludes` is undocumented, every server
  start runs a background self-check turn. If the exclusion stops working, a warning banner appears on the page.
- **Planner subagents** were tested: a subagent the Planner starts has no Write/Edit, and its shell writes are
  denied. If a CLI update changes that, add `Agent Task` to the Planner's `--disallowedTools` in
  `backend/agents.py`.
- Stop uses Job Objects plus `taskkill /T /F`. `proc.terminate()` alone would leave the node child running behind
  the `.cmd` shim.
- Workspaces with no commits get an empty `sgc: initial` commit, so `git diff --stat HEAD~1` works from round 1.
- When the round cap is hit the run becomes `stopped`. `NEED_ADITYA` makes it `paused` (reply, then Resume).
  Runs left `running` by a crash come back as `paused`.
- While a run is paused, an Executor report waits for Resume before the Planner reviews it. If you send a
  message, the Planner gets the report and your message together.

## Tests

```bat
python -m backend.agents            :: status / tool / permission parsing self-check
python -m backend.style             :: model names and prompting-notes self-check
python -m backend.jobs              :: Job Object self-check
python -m backend.test_auth
python -m backend.test_attachments  :: upload limit, type sniffing, path traversal, auth/Origin
python -m backend.test_services
python -m backend.test_loop
```

## Roadmap

See [PLAN.md](PLAN.md). Next up: a terminal-style live activity view, run export with an end-of-run summary,
project notes shared across runs, Mermaid rendering in chat, and phone push notifications when the Planner needs
you.
