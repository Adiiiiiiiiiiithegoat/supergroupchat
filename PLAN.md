# supergroupchat v1

## Setup
- [x] git init + initial commit of spec
- [x] Verify claude CLI flags against `claude --help`

## Backend
- [x] sqlite schema (runs, threads, messages)
- [x] claude subprocess runner (stream-json parse, taskkill tree)
- [x] Loop driver: discuss → start → executor/planner rounds, auto-commit, diff stat
- [x] STATUS parsing, round cap, pause / stop / resume
- [x] Branch threads with forked planner session
- [x] REST + websocket API

## Frontend
- [x] Timeline, live streaming, top bar controls, composer
- [x] Branch side panel, phone-width layout

## Ship
- [x] run.bat + README notes on flag differences
- [x] Smoke test: real round, pause, branch

## Follow-ups
- [ ] Click-test branch panel + live streaming in a real browser (Chrome extension was down during smoke test)

## Review fixes
- [x] Planner errors posted as system so the executor report stays pending (+ test)
- [x] Pause on usage/rate limit; limited executor round not counted or committed
- [x] Default .gitignore for new workspaces
- [x] Keep user ~/.claude/CLAUDE.md out of agent sessions (claudeMdExcludes)
- [x] Reset 'running' runs to 'paused' on startup

## Hardening
- [x] Startup self-check for the CLAUDE.md exclusion (banner + console, SKIP_STARTUP_CHECK)
- [x] Auto-resume after a usage limit (scheduled, cancellable, survives restart)

## Remote access (groupchat.solutionhaven.net, no Cloudflare Access)
- [x] Password (argon2) + TOTP login, setup script with terminal QR
- [x] Server-side 7-day sessions, signed HttpOnly/Secure/Strict cookie, logout
- [x] Guard every route + websocket; Origin check on POSTs and websocket
- [x] Login lockout (5 fails → 15 min, CF-Connecting-IP), log failures; ALLOW_LOCAL
- [x] Auth tests pass
- [x] Tunnel "supergroupchat" + ingress via API, proxied CNAME groupchat
- [x] cloudflared installed, start-all.bat
- [x] Verify login page, rejected API/websocket, dashboard untouched
- [x] PUBLIC_URL in .env so a second copy can run its own tunnel + hostname; README steps
- [x] Real login through the tunnel (password + TOTP) end to end

## UI redesign
- [x] Backend: archive/delete runs, last activity, speaking state (+ test)
- [x] Prompts: no DONE without verification; Executor stops reporting commit status
- [x] Warm palette, light/dark + toggle, serif agent text, sidebar/drawer
- [x] Header: phase stepper, round, one primary action, ⋯ and account menus
- [x] Messages: cards/bubbles, status pills, markdown, tools/diff summaries, round dividers, needs-you bar
- [x] Live typing with timer + latest tool, smart auto-scroll, jump to latest
- [x] Side threads: Ask about this, draft until first send, close with editable note, reopen read-only
- [x] Screenshots desktop/390px light/dark + headless interaction checks
- [x] AA contrast in both themes (darker filled buttons, muted, links, pills, diff colours, field borders)
- [x] Always-visible "Ask" on touch; long-press opens the side thread
- [x] Confirm Source Serif 4 loads (webfont, font-display: swap)
- [x] Restart server; tunnel serves the page, logged-out requests rejected

## Desktop polish
- [x] Tab title + favicon badge for Needs you / Working
- [x] Favicon served as /favicon.svg so refresh no longer flashes the old orange icon; login mark fixed
- [x] Per-run ⋯ menu in the sidebar (Archive / Stop / Delete)
- [x] Date dividers, Copy button on code blocks
- [x] Keyboard: / composer, Esc closes side thread, Alt+↑/↓ runs; Tab walk all visible with focus rings
- [ ] Look it over in real Chrome (extension reported "No group"; headless used so far)

## Capabilities (research, visual input, visual review)
- [x] Research: Planner gets WebSearch + WebFetch; planner.md says when to research and to cite URLs
- [x] Attachments: images + PDFs via attach button, Ctrl+V paste and drag-and-drop (main + side-thread composers)
- [x] Attachments stored in <workspace>/.sgc/attachments/, gitignored, auth-protected; thumbnails / PDF chips in the UI
- [x] Planner prompt lists attachment paths and Reads them; Planner can pass paths to the Executor
- [x] Visual review: Executor screenshots the running app (headless Playwright) into .sgc/screenshots/
- [x] Screenshots shown in the chat; Planner Reads them and reviews the UI, not just the code
- [x] Model control: pick the model for Planner and Executor separately (per run, changeable any time, applies from the next turn); model shown on each message
- [x] Terminals: backend-managed long-running processes (dev servers, watchers) that persist across rounds; Executor starts/stops them via a helper; logs in .sgc/logs/ and a Terminals panel in the UI
- [x] Executor may use background commands and subagents within a turn; all its processes cleaned up on Stop
- [x] Real-turn tests: web lookup, attached screenshot described, PDF read, UI screenshot reviewed
- [x] Screenshot helper must run as a plain command (env prefix / cd && got it denied in a real loop)
- [x] Planner subagents tested: no Write/Edit, shell writes denied; left allowed
- [x] Real-turn tests: model switch mid-run (haiku -> sonnet, same session), rejected model pauses
- [x] Real-turn tests: service from round 1 still serving in round 2; Stop kills it; restarts with the server
- [x] Restart run.bat so the live server runs the new code

## MCP servers
- [x] Agent turns load no MCP servers (--strict-mcp-config with an empty --mcp-config); verified with real turns
- [x] Per-run option: tick servers for the Executor in the model menu (from ~/.claude.json and .mcp.json)
- [x] Real-turn test: an enabled stdio server loads for the Executor only and its tool works
- [x] Restart run.bat so the live server runs the new code

## Headless start
- [x] start-hidden.pyw: server + tunnel with no windows, logs in data/logs (rotated past 5 MB), no second copies
- [x] Wait for both, open the site; message box naming what failed and its log
- [x] stop.bat (server tree incl. agents/services + tunnel), message box confirms
- [x] Desktop shortcuts "Supergroupchat" / "Stop Supergroupchat" with icons replace Supergroupchat.bat
- [x] Tested: start, second start, stop, bad token + missing backend failure box, log rotation
- [x] Watcher (start-hidden.pyw watch): restarts a dead/hung server and a dead/unconnected tunnel; one copy only
- [x] Watcher runs at login (Startup folder shortcut); Stop makes it stand down until next Start/login
- [x] Tested: killed cloudflared and the server, both back within ~20 s / ~80 s

## Polish
- [x] Login code field labelled as the dynamic Python auth code
- [x] Token-level response streaming (--include-partial-messages, live_delta events, one render per frame)
- [x] Planner only plans until Start building (prompt rule + per-turn planning note from the backend)
- [x] Arcade chime when it's my turn (reply outside a running loop, branch reply, or loop stops)
- [x] Rename runs (run menu → Rename run…; blank resets to the folder name)
- [x] Token diet: Executor resumes only while its cache is warm (<55 min), else fresh; auto-compact at 200k; Monitor blocked
- [x] Executor permission prompts relayed to the UI (Allow / Allow, don't ask again / Deny), like the terminal
- [x] Executor 'Allow everything' (bypass) switch per run, on by default
- [x] Keep-alive pings keep warm sessions cached for KEEP_WARM_HOURS (no cold re-writes after short breaks)
- [x] Planner can start a clean Executor session for unrelated work (EXECUTOR: FRESH)
- [x] Per-message token counts (ctx · read) in the card header
- [x] Executor does cloud setup itself (vercel, neonctl, curl allowed; Aditya only logs in)
- [x] Strip ANSI colour codes from service logs
- [x] Round cap pauses instead of ending the run; each Resume grants MAX_ROUNDS more
- [x] Side threads: changes agreed there go to the main Planner (FOR MAIN:) for the next instruction
- [x] Messages sent while the Planner is mid-reply are no longer skipped
- [x] Cold Planner with a big context starts fresh from its own handoff notes + the chat since (no full re-write)
- [x] Cache writes shown separately on each card (amber when large); per-agent token totals in the run menu
- [x] Planner rollover at PLANNER_ROLLOVER_TOKENS (120k): handoff notes, then a fresh session
- [ ] Watch one real run through a rollover and a cold start; check the notes the Planner writes

## UI redesign 2: terminal look
- [x] 8 static mockups with fake data (in git history)
- [x] Shortlist: Mission Control, Two Lanes, Terminal; other 5 deleted
- [x] Three mixes: Mission+Lanes, Mission+Terminal, Lanes+Terminal
- [x] Mix of all three (terminal panes + control rail + lanes)
- [x] All-three page with T/M/L intensity dials (1-3) and 6 presets; light/dark toggle on every mockup
- [x] Terminal level 2.5 + "Hacker 2.5" preset (Hacker kept)
- [x] Final pick: Hacker (terminal 3 centre, mission control 3, two lanes) with the right rail at terminal 2; other mockups deleted (history: 250aea4)
- [x] Rebuild frontend/index.html in the chosen direction, all current features kept
- [x] Control rail: round tracker + per-round diffs, context/cache meters, live agent, services, side threads
- [x] Command palette (Ctrl+K) wired to real actions; status bar buttons for models and permissions
- [x] Browser check of every button against an isolated test instance (desktop + 390px); mockups/ removed
- [x] Shortcut icons and scrollbars in the terminal style
- [x] Fold messages and whole rounds; folded cards stay in their lanes as header + summary
- [x] Agents end each message with a SUMMARY line (stored in meta, hidden in chat, cut before the Executor sees it)
- [x] Speaker bars 8px; "runs" shown as "projects" everywhere in the UI

## Rounds, usage, prompting (2026-12-24)
- [x] A cut-off Executor turn (limit, Stop, restart) continues its own session instead of starting over
- [x] An Executor crash is retried once, then pauses; it doesn't count as a round
- [x] Executor waits for long jobs inside its turn instead of ending rounds with "still running"
- [x] Round counter: `round 16 · 0 of 15 since resume`
- [x] 5-hour and weekly usage % with reset times in the control rail, plus tokens per round and per project (no auto-pause)
- [x] Planner writes instructions using Anthropic's prompting notes for the Executor's current model; notes made automatically for new models
- [x] A turn waits out Claude Code's auto-update instead of failing
- [x] Pause pressed before a limit hits no longer auto-resumes
- [x] Shared database connection locked (screenshots loading at once could crash the loop)
- [x] Deployed on the laptop behind the tunnel
- [ ] Watch one real usage limit cut off and continue

## Later
- [ ] Activity feed: show tool output too, and token-by-token text
- [ ] Check on the real phone (Ask button, long-press, drawer, live message)
- [ ] Run export: transcript + end-of-run summary in <workspace>/.sgc/
- [ ] Project notes file read by every new run (memory across runs)
- [ ] Render Mermaid diagrams/charts in chat; inline HTML previews
- [ ] Read-only access to other project folders for the Planner
- [ ] Phone push notification when the Planner needs me (ntfy)

## Review pass (2026-11-16)
- [x] A message or system note landing mid-turn no longer wipes the live streaming card
- [x] Service log rotation survives a locked log file (pump used to die and block the service)
- [x] ALLOW_LOCAL checks the Host header (DNS rebinding); leftover per-turn MCP configs removed at startup
- [x] Side-thread turn failures are reported in the thread; start-hidden shows a box on any startup error
- [x] Round commits run off the event loop; indexes on messages; reconnect keeps the side thread open

## Activity feed
- [x] Side panel shows what the agents say and do, live and in order (tool calls grouped, terminal-style)
- [x] Steps kept in each message's meta, so past turns and a reloaded page show them too
- [x] Service logs still one click away in the same panel; browser-checked at 1440 and 390
