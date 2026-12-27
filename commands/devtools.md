---
description: Self-healing chrome-devtools connector. Ensures a debug Chrome (with the user's real profile + tabs) is running on port 9222, kills stale MCP processes, scrubs corrupt npx installs, and prompts /mcp reconnect. Also switches which machine runs the browser (this Mac, Windows, Mac or Linux host) via scripts/devtools/devtools-host. Use when chrome-devtools tool calls hang, error, stop responding, or when you just want devtools to connect to the user's existing tabs.
---

# DevTools Connect (self-healing, real-profile)

Goal: running `/devtools` on **any** agent makes the `chrome-devtools` MCP connect to the user's **real Chrome profile and existing tabs** — every time, without thinking about it.

## How this works (and the 3 things that break it)

The user's everyday Chrome runs from a **migrated profile** at `~/.chrome-debug-profile` (a copy of their real `~/Library/Application Support/Google/Chrome` profile — same logins, bookmarks, extensions, and restored tabs) with the **debug port on 9222**. The MCP connects via `--browserUrl http://127.0.0.1:9222`. This is the ONLY way to debug the user's real tabs on current Chrome. Four failure modes, each prevented below:

1. **Chrome 136+ blocks remote debugging on the *default* profile** (security: stops malware reading cookies via CDP). Symptom: socket listens on the port but `/json/version` never responds → MCP hangs forever on first call. Prevention: we run from a **non-default** `--user-data-dir` (`~/.chrome-debug-profile`), which is allowed. NEVER use `--autoConnect` (it targets the default profile and hangs). Ref: chrome-devtools-mcp issue #1830.
2. **The "Who's using Chrome?" profile picker.** If the profile has multiple people, Chrome opens the picker instead of the profile → **0 tabs, 0 windows**, only a `browser_ui` target titled "Who's using Chrome?". Prevention: always launch with `--profile-directory="Default"` (+ `picker_on_startup:false` in Local State).
3. **Stale MCP node procs / corrupt npx install cache** wedge the server. Prevention: Step 2 kills all `chrome-devtools-mcp` procs and scrubs the npx cache.
4. **Discarded / frozen background tabs hang the connection (the silent killer).** Chrome freezes or discards background tabs to save memory; a frozen tab's CDP target stops answering. On connect, chrome-devtools-mcp's `detectOpenDevToolsWindows()` probes **every** page target in a single `Promise.all` with no timeout (`McpContext.js` → `hasDevTools()`/`openDevTools()` per page). **One unresponsive tab hangs the whole enumeration forever** — `initialize` succeeds (tools list fine) but the first tool call (`list_pages`, `take_snapshot`, …) spins indefinitely. This is the failure mode where everything *looks* healthy (`/json/version` responds, tabs are listed in `/json/list`) yet tool calls never return. Prevention: **Step 1.5 wakes every tab** (`/json/activate/<id>`) before you reconnect, so all CDP targets answer. Diagnostic signature in `--logFile` debug output: `Connected Puppeteer` prints, then nothing — it's stuck in page enumeration, not the connection itself.

**Never steal the user's screen.** The user keeps working in other apps while an agent drives Chrome, so agents work in background tabs: `new_page` with `background: true`, and `select_page` without `bringToFront`. Clicks, typing, snapshots and screenshots all work on a background tab (the MCP emulates focus on every page). This is enforced, not just advised: the `PreToolUse` hook `scripts/hooks/devtools-no-focus-steal.py` rewrites those two params on every call, except in sessions that loaded `/macmini` or `/windows` (remote-desktop driving is out of its scope). One exception it can't catch: clicking a link that opens a new tab/popup — prefer `navigate_page` or `new_page {background:true}` with the link's URL.

The MCP config (`~/.claude.json` `mcpServers.chrome-devtools` + `~/.claude/chrome-devtools-mcp-entry.json`) runs `/bin/bash ~/.claude-dotfiles/scripts/devtools/devtools-host mcp`; the launcher passes `--browserUrl http://127.0.0.1:9222`. If you ever see `--autoConnect` or `127.0.0.1:9333` back in it, that's a regression.

## Agents without this MCP: `scripts/devtools/laptop-browser`

Any agent on any Mac (Codex too) drives a real Chrome on a browser machine from the shell: its own clean headless
browser per chat, the same commands as this MCP, screenshots saved on the caller's Mac, `localhost <port>` for the
caller's dev server. A chat's browser opens on the Windows laptop, or on Nick's MacBook Pro when the laptop is full (6
browsers) or not answering; `use laptop|macbook` chooses, and it stays there until `stop`. The MacBook's sshd allows no
tunnels, so `localhost` is laptop only. Both run over the pool's limited `rd` login: the laptop's Linux side, never the
Windows admin account; on the MacBook never the owner's Chrome or profile. Desktop pages open 1440 wide on both. Setup there: `~/devtools` (chrome-devtools-mcp 1.17.0) and Playwright's browsers in `~/.cache/ms-playwright`
(MacBook: `~/Library/Caches/ms-playwright`), on the laptop with their system libraries from `playwright install-deps` (root).

## Devtools host: which machine runs the browser (switchable)

The browser can run on this Mac or on another machine (Windows, Mac or Linux). The MCP config always starts `scripts/devtools/devtools-host mcp`, which reads the active host from `~/.claude/devtools-host` (per Mac; default `local`) and the machine list from `scripts/devtools/hosts.json`:
- `local`: today's behaviour, the real-profile Chrome on this Mac (Steps 1-2 below).
- a remote host: `ssh <alias>` runs the MCP **on that machine, beside its Chrome**, over stdio. Only short commands cross the network, so it is about 2x faster than pointing a local MCP at a remote Chrome (measured, `online docker/tmp/devtools-research/measured.md`). The remote Chrome uses a clean agent profile, debug port bound to its own 127.0.0.1, never exposed.

Commands: `devtools-host list` | `devtools-host use <name>` (then `/mcp` -> chrome-devtools -> Reconnect; new chats pick it up on their own) | `devtools-host status`. A one-off override: `DEVTOOLS_HOST=<name>`.

Keep `local` for `/windows`, `/macmini` (they drive Chrome Remote Desktop tabs in this Mac's Chrome) and for jobs that need the owner's signed-in accounts. A remote host runs the newest chrome-devtools-mcp, whose tools take a `pageId` on every call: open your own tab with `new_page` and pass its id. A host that is also an rrun pool worker is slow while it runs jobs (measured 2026-12-18: odlaptop 28.5 s vs local 4.6 s for the same six steps, laptop CPU 93%). Out of the pool, odlaptop is still about 4x to 6x slower than this Mac on an eBay search flow (measured 2026-12-19: 35 to 59 s vs 7.5 to 10 s; laptop CPU 36 to 54%, 2 GB of 14 GB RAM free, a 7 GB WSL VM running). Plain page checks are fine there: example.com open, snapshot, click a link, read load timing took about 5 s.

When the active host is remote, Steps 1, 1.5 and 2 of this skill apply to that host, not this Mac: `devtools-host status` starts its Chrome if needed, and a hung MCP is fixed by Reconnect. `devtools-host use` and the launcher switch (`devtools-host mcp` starts the MCP on the chosen host: 39 tools with `pageId` on odlaptop, 30 older tools on local) were tested 2026-12-19; a running chat still needs the Reconnect. Two known gaps on a remote host: a screenshot `filePath` saves on the host (use inline screenshots), and `localhost` means the host, so hand it a URL it can reach.

Desktop control (Windows hosts): `scripts/devtools/desk` sees and drives the WHOLE Windows screen, not only Chrome pages, with no remote desktop: `desk shot` (Read the file to see), `desk click X Y [right|double]` with X,Y read off the last shot, `desk type`, `desk key "{ENTER}"`, `desk scroll`. It talks over ssh to `windows-desktop.ps1`, an elevated logon task in the user's session on 127.0.0.1:8765 (`desk install` sets it up). Click a window before typing into it: other apps can take focus. Tested 2026-12-19 on odlaptop in Notepad: Start menu click, open, exact typing incl. symbols, right-click menu, scroll (3 lines per notch), double-click selects a word, close. Typing is slow, about 35 characters a second (`desk type` waits for it); keep typed text short. Only Notepad was driven; other apps are untested. Use the chrome-devtools tools for web pages (faster, element-level); use `desk` for anything outside a page (desktop apps, dialogs, file pickers). `/windows` (Chrome Remote Desktop) is now only the fallback when ssh is down.

Adding a host:
- **Windows:** in an admin PowerShell on it (Chrome Remote Desktop, user signed in), run `scripts/devtools/windows-setup.ps1 -PublicKey "<~/.ssh/devtools_host_ed25519.pub>"`. It installs Chrome and Node, adds the key, limits Windows OpenSSH to Tailscale (`100.64.0.0/10`), and registers the `devtools-chrome` logon task, so Chrome runs in the user's desktop session (a Chrome started straight from ssh would land in the hidden service session). Then add an ssh alias in `~/.ssh/config.d/devtools` (`User` = the name the script prints, `IdentityFile ~/.ssh/devtools_host_ed25519`) and a `hosts.json` entry with `"os": "windows"`.
- **Mac or Linux:** needs the dotfiles, Chrome and Node on it. `host-mcp.sh` starts Chrome with `~/.devtools-agent-profile` (headless on Linux without a display). Add an ssh alias and a `hosts.json` entry with `"os": "mac"` or `"linux"`.

## Step 1: Ensure the real-profile debug Chrome is up on 9222

Idempotent — launches only if the endpoint isn't already healthy.

```bash
DEBUG_PORT=9222
DEBUG_PROFILE="$HOME/.chrome-debug-profile"
CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

cdp_healthy() {
  curl -s --max-time 4 "http://127.0.0.1:$DEBUG_PORT/json/version" 2>/dev/null \
    | grep -q '"webSocketDebuggerUrl"'
}
page_count() {
  curl -s --max-time 5 "http://127.0.0.1:$DEBUG_PORT/json/list" 2>/dev/null \
    | python3 -c "import sys,json;print(len([t for t in json.load(sys.stdin) if t.get('type')=='page']))" 2>/dev/null || echo 0
}

if [ ! -d "$DEBUG_PROFILE/Default" ]; then
  echo "ERROR: migrated profile missing at $DEBUG_PROFILE — run the one-time SETUP block at the bottom of this skill first."
elif cdp_healthy; then
  echo "Debug Chrome already healthy on $DEBUG_PORT — $(page_count) tab(s) open."
else
  echo "Endpoint on $DEBUG_PORT not responding — launching real-profile debug Chrome..."
  pkill -f -- "--user-data-dir=$DEBUG_PROFILE" 2>/dev/null || true
  sleep 1
  if [ ! -x "$CHROME" ]; then
    echo "ERROR: Chrome not found at: $CHROME (edit CHROME= in this skill)."
  else
    # restore_on_startup=1 (continue where you left off) is set in Preferences during SETUP,
    # so a normal launch restores the user's tabs. --profile-directory=Default skips the picker.
    # Launching raises Chrome; remember the user's app so we can hand focus back once it's up.
    FRONT_APP=$(lsappinfo info -only bundleid "$(lsappinfo front)" 2>/dev/null | sed -n 's/.*"CFBundleIdentifier"="\([^"]*\)".*/\1/p')
    nohup "$CHROME" \
      --remote-debugging-port=$DEBUG_PORT \
      --user-data-dir="$DEBUG_PROFILE" \
      --profile-directory="Default" \
      --restore-last-session \
      --hide-crash-restore-bubble \
      --no-first-run --no-default-browser-check \
      >/dev/null 2>&1 &
    disown
    for i in $(seq 1 15); do sleep 1; cdp_healthy && break; done
    sleep 5  # let tabs restore
    [ -n "$FRONT_APP" ] && open -b "$FRONT_APP" 2>/dev/null
    if cdp_healthy; then
      echo "Debug Chrome up on $DEBUG_PORT — $(page_count) tab(s) restored."
    else
      echo "WARNING: debug Chrome did not come up healthy on $DEBUG_PORT after ~15s."
      echo "Check: lsof -nP -iTCP:$DEBUG_PORT  |  is the 'Who's using Chrome?' picker showing? (need --profile-directory)"
    fi
  fi
fi
```

## Step 1.5: Wake every tab (CRITICAL — prevents the hang on first tool call)

Chrome freezes/discards background tabs. A frozen tab's CDP target stops answering, and the MCP's page-enumeration `Promise.all` hangs on it forever (failure mode #4 above). Activating each page target wakes discarded tabs so they all respond. Idempotent; cheap; run it every time.

Activating a tab raises Chrome over whatever the user is doing, so this step **puts them back**: it re-activates the app they were in (`lsappinfo` + `open -b` — no Accessibility/Automation permission needed). (Chrome's own active tab still ends on the last one woken — `/json/list` order is not activation order, so there is no reliable way to restore it.)

```bash
DEBUG_PORT=9222
echo "Waking all tabs so none hang the MCP connection..."
FRONT_APP=$(lsappinfo info -only bundleid "$(lsappinfo front)" 2>/dev/null | sed -n 's/.*"CFBundleIdentifier"="\([^"]*\)".*/\1/p')
IDS=$(curl -s --max-time 5 "http://127.0.0.1:$DEBUG_PORT/json/list" 2>/dev/null \
  | python3 -c "import sys,json;print('\n'.join(t['id'] for t in json.load(sys.stdin) if t.get('type')=='page'))" 2>/dev/null)
N=0
for id in $IDS; do
  curl -s --max-time 4 "http://127.0.0.1:$DEBUG_PORT/json/activate/$id" >/dev/null 2>&1 && N=$((N+1))
done
[ -n "$FRONT_APP" ] && open -b "$FRONT_APP" 2>/dev/null
echo "Activated $N tab(s); handed focus back to $FRONT_APP. Waiting 6s for discarded tabs to reload..."
sleep 6
echo "Tabs woken — all CDP targets should now answer."
```

Optional responsiveness check (confirms no tab will hang the connection — needs the `ws` module that ships inside the chrome-devtools-mcp install):

```bash
WS=$(find ~/.npm/_npx -type d -name ws -path '*node_modules/ws' 2>/dev/null | head -1)
if [ -n "$WS" ]; then
cat > /tmp/cdt-probe.mjs <<EOF
import WebSocket from 'file://$WS/index.js';
import http from 'node:http';
const getJSON=p=>new Promise((res,rej)=>{http.get('http://127.0.0.1:9222'+p,r=>{let d='';r.on('data',c=>d+=c);r.on('end',()=>res(JSON.parse(d)))}).on('error',rej)});
const probe=t=>new Promise(r=>{const ws=new WebSocket(t.webSocketDebuggerUrl,{perMessageDeflate:false});const tm=setTimeout(()=>{try{ws.terminate()}catch{};r({ok:false,t})},4000);ws.on('open',()=>ws.send(JSON.stringify({id:1,method:'Runtime.evaluate',params:{expression:'1+1',returnByValue:true}})));ws.on('message',m=>{if(JSON.parse(m).id===1){clearTimeout(tm);try{ws.close()}catch{};r({ok:true,t})}});ws.on('error',()=>{clearTimeout(tm);r({ok:false,t})})});
const list=(await getJSON('/json/list')).filter(x=>x.type==='page');
const res=await Promise.all(list.map(probe));
const bad=res.filter(x=>!x.ok);
bad.forEach(x=>console.log('STILL UNRESPONSIVE:',(x.t.title||'').slice(0,55),'| id='+x.t.id));
console.log('pages:',list.length,'| unresponsive:',bad.length,bad.length?'(close these via /json/close/<id> if reconnect still hangs)':'✅ all good');
EOF
node /tmp/cdt-probe.mjs 2>/dev/null; rm -f /tmp/cdt-probe.mjs
fi
```

If a tab is **still** unresponsive after waking (rare — a genuinely crashed tab), close just that one: `curl -s "http://127.0.0.1:9222/json/close/<id>"`. Don't close the user's working tabs wholesale.

## Step 2: Kill stale MCP processes + scrub corrupt installs

The MCP server must respawn fresh so it reads the current config and connects to 9222.

```bash
BEFORE=$(pgrep -f 'chrome-devtools-mcp' 2>/dev/null | wc -l | tr -d ' ')
echo "Found $BEFORE chrome-devtools-mcp process(es)"
[ "$BEFORE" -gt 0 ] && (pgrep -fl 'chrome-devtools-mcp' 2>/dev/null || true)

pkill -TERM -f 'chrome-devtools-mcp' 2>/dev/null || true
sleep 1
pkill -KILL -f 'chrome-devtools-mcp' 2>/dev/null || true
sleep 1
SURVIVORS=$(pgrep -f 'chrome-devtools-mcp' 2>/dev/null | wc -l | tr -d ' ')
if [ "$SURVIVORS" -gt 0 ]; then
  echo "WARNING — $SURVIVORS survived SIGKILL:"; pgrep -fl 'chrome-devtools-mcp' 2>/dev/null || true
else
  echo "Clean — no chrome-devtools-mcp processes remain."
fi

# npx install scrub — removes the ENTIRE hash dir (deleting just the package leaves a
# dangling .bin symlink that makes npx fail with "Permission denied").
SCRUBBED=0
for d in ~/.npm/_npx/*/; do
  if [ -e "$d/node_modules/chrome-devtools-mcp" ] || [ -L "$d/node_modules/.bin/chrome-devtools-mcp" ]; then
    rm -rf "$d" 2>/dev/null || true; SCRUBBED=$((SCRUBBED + 1))
  fi
done
echo "npx install cache scrubbed ($SCRUBBED hash dir(s) removed)."
```

## Step 3: Print the reconnect instruction verbatim

Output verbatim. Do not summarize, paraphrase, or add a prefix:

```
Debug Chrome is up on port 9222 with your real profile + tabs, and chrome-devtools MCP is cleaned.

Next step (you must do this yourself — Claude can't restart its own MCP transport mid-session):
  1. Type /mcp into the Claude Code chat input and press Enter.
  2. A list of connections will appear. Find the one called "chrome-devtools".
  3. Select it — there will be a "Reconnect" option next to it. Choose that.
  (First time only: you may also see a one-time approval prompt asking if you trust this
  connection — that's expected and safe to accept for this project.)

It connects to your migrated profile (~/.chrome-debug-profile) — same logins, same tabs.
Always launch this Chrome via /devtools (or the `chrome-debug` alias), NOT the dock icon —
the dock icon opens the default profile, which Chrome 136+ refuses to let us debug.
```

## Step 3.5: After reconnect — route remote-desktop control to /macmini or /windows

Once the MCP is reconnected, **before doing browser work, check whether the task is actually about controlling another computer through a Chrome Remote Desktop tab** — because driving a CRD canvas is NOT normal browser automation (opaque `<canvas>`, coordinate clicks, the two-layer model). There are dedicated skills for it.

1. **Is this a remote-control task?** If the user wants to click/type/see/operate *a remote computer's desktop* (OpenDental, a remote app, "on the mac mini", "on the windows machine") — proceed. If they just want to read/debug/automate *a web page* in the browser, this section does NOT apply — continue normally with `chrome-devtools` tools.

2. **Detect CRD tabs.** `mcp.list_pages()` → any page whose URL starts with `https://remotedesktop.google.com/access/session/` is a live remote-desktop session.

3. **Identify the OS and route** (a CRD URL alone can't tell Mac from Windows — confirm by title + a screenshot):
   | What you find | Route to |
   |---|---|
   | Tab title contains `OpenDentalDev1`, or screenshot shows a **Windows 11** taskbar (bottom Start orb, tray clock `M/D/YYYY`) | **`/windows`** |
   | Screenshot shows a **macOS** menu bar (top) / Dock | **`/macmini`** |
   | Two CRD tabs (both a Mac and a Windows) | pick the one matching the user's request; if ambiguous, **ask** — never act on the wrong machine |

   Then invoke that skill (e.g. `/windows connect` or `/macmini connect`) and follow it — do not hand-roll CRD clicks from `/devtools`. Those skills own the coordinate mapping, the keyboard quirks, and the safety rails (never touch the wrong session, PHI defaults, PIN is user-only).

4. **No CRD tab present** but the user wanted remote control → tell them to open/resume the CRD session themselves (the skills never start one or type a PIN), then re-run detection.

> One-line mental model: **`/devtools` gets the MCP connected; if a Chrome Remote Desktop tab is in play, the actual driving belongs to `/macmini` or `/windows`, not to raw `chrome-devtools` calls.**

## Step 4: Sub-agent delegation for DevTools work

DevTools results (`take_snapshot`, `list_console_messages`, `list_network_requests`, `evaluate_script`, screenshots) are large and bloat the parent context. **Default:** delegate `mcp__chrome-devtools__*` calls to a sub-agent rather than driving the browser from the main thread. Brief it with the goal, URL/tab, what to look for, and ask for a short report.

**Model routing — SONNET, always. No escalation.** (Owner instruction, 2026-08-17: put the work under a Sonnet sub-agent, "that's it". The earlier two-tier routing with Opus escalation paths is WITHDRAWN — do not reintroduce it, and do not "temporarily" spawn an Opus browser agent because a task looks hard. Effort lives in the agent **definition**: the `Agent` tool's per-call `model` accepts only aliases and it has no effort parameter, so a prompt-body "work at medium effort" was only ever a hint. The two definitions below set `sonnet` plus an enforced `effort:` - pass NO per-call `model`.)

- **Always → Sonnet.** Spawn with `Agent`, `subagent_type: "devtools-worker"` (`agents/devtools-worker.md`: Sonnet, **high** effort from the definition). Sonnet's vision is strong enough for navigation, screenshots, console/network reads, and debugging.
- **CRD precision click loop (scoped exception to the EFFORT default only — the model is unchanged).** When the work is driving a Chrome Remote Desktop canvas via `/windows` or `/macmini`, the precision click loop runs in `subagent_type: "crd-clicker"` (`agents/crd-clicker.md`: Sonnet, **medium** effort from the definition) as **ONE whole-loop sub-agent** (coarse-locate → loupe → crosshair-confirm → clear → `click_at` → verify), with **JPEG screenshots** (`take_screenshot({format:'jpeg', quality:50})`) in **bounded batches of ~10 targets** (a PNG loop hits the 32MB MCP request limit and dies). This does NOT change the high-effort default for ordinary devtools delegation above.
- **Stuck is a REPORT, never an upgrade.** Brief the Sonnet sub-agent: *if you're still stuck after ~2 attempts, STOP and return an "inconclusive" report — don't thrash.* The report must be self-contained: what it tried, the current page/URL, and the open question. Hand that report to the **user** and let them decide what to do next — do NOT re-spawn the task on a bigger model.

**How the parent talks to the sub-agent (turn-based, not live):** the parent briefs fully upfront; the sub-agent then runs autonomously and the parent CANNOT steer it mid-run; its final message returns as the tool result. If the sub-agent asks a clarifying question, or you want it to try again with more guidance, answer with `SendMessage` to the *same* agent — its context, and the live Chrome page on port 9222, are preserved, so it resumes where it left off. `SendMessage` is now the ONLY continuation path; there is no model-escalation branch.

**Relax** only if the user explicitly says they want to watch the calls in the main thread — then drive `mcp__chrome-devtools__*` directly on the main model.

## SETUP (one-time, per machine) — migrate the real profile

Run this ONCE to create the debuggable copy of the user's real Chrome profile. It needs Chrome fully quit so cookie/login DBs copy cleanly.

**Before running the bash block below, tell the user first** (plain language, no jargon —
this step genuinely surprises people the first time): *"Heads up — Chrome is about to quit on
its own for about 15-20 seconds so I can safely set up a debug-friendly copy of your profile.
This is expected, not a crash. Your tabs, logins, and bookmarks will restore automatically when
it reopens — your original Chrome profile is never touched, this makes a separate copy."* Then
run it.

```bash
SRC="$HOME/Library/Application Support/Google/Chrome"
DST="$HOME/.chrome-debug-profile"

# 1) Quit Chrome gracefully (saves the tab session for restore), then force stragglers.
osascript -e 'quit app "Google Chrome"' 2>/dev/null || true; sleep 6
osascript -e 'quit app "Google Chrome"' 2>/dev/null || true; sleep 4
pkill -KILL -f 'Google Chrome' 2>/dev/null || true; sleep 2

# 2) Copy profile minus caches/locks (~5GB; logins, bookmarks, extensions, Sessions/ for restore).
rm -rf "$DST"; mkdir -p "$DST"
rsync -a \
  --exclude 'Singleton*' --exclude '*/Cache/' --exclude '*/Code Cache/' --exclude '*/GPUCache/' \
  --exclude '*/DawnCache/' --exclude '*/DawnGraphiteCache/' --exclude '*/DawnWebGPUCache/' \
  --exclude '*/GrShaderCache/' --exclude '*/ShaderCache/' --exclude '*/GraphiteDawnCache/' \
  --exclude '*/Service Worker/CacheStorage/' --exclude '*/Service Worker/ScriptCache/' \
  --exclude '*/Application Cache/' --exclude 'Crashpad/' --exclude '*/component_crx_cache/' \
  --exclude '*/extensions_crx_cache/' --exclude '*/Safe Browsing/' \
  "$SRC/" "$DST/"

# 3) Force "continue where you left off" + skip the profile picker.
python3 - <<PY
import json
p=f"$DST/Default/Preferences"; d=json.load(open(p))
d.setdefault("session",{})["restore_on_startup"]=1
d.setdefault("profile",{})["exit_type"]="Crashed"   # one-time: makes the migrated session restore on first launch
json.dump(d,open(p,"w"),separators=(",",":"))
try:
    lp=f"$DST/Local State"; ls=json.load(open(lp))
    ls.setdefault("profile",{})["picker_on_startup"]=False
    json.dump(ls,open(lp,"w"),separators=(",",":"))
except Exception as e: print("Local State:",e)
print("profile prepped: restore_on_startup=1, picker disabled")
PY
echo "SETUP done. Now run Step 1 to launch it."
```

Optional convenience alias (add to `~/.zshrc`) so the user can open their debuggable Chrome by hand:

```bash
alias chrome-debug='"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --remote-debugging-port=9222 --user-data-dir="$HOME/.chrome-debug-profile" --profile-directory="Default" --restore-last-session --hide-crash-restore-bubble --no-first-run --no-default-browser-check >/dev/null 2>&1 &'
```

## Why this exists

`chrome-devtools` MCP connecting to the user's real tabs fails for four compounding reasons, all fixed here: (1) Chrome 136+ blocks remote debugging on the default profile → we run a migrated copy from a non-default `--user-data-dir`; (2) the multi-profile "Who's using Chrome?" picker eats the launch → we force `--profile-directory=Default`; (3) stale MCP procs / corrupt npx cache → we kill + scrub; (4) **discarded/frozen background tabs hang page enumeration on the first tool call** → Step 1.5 wakes every tab via `/json/activate`. Reason #4 is the one that bites a healthy-looking setup: the endpoint responds, tabs are listed, `initialize` succeeds — but the first real tool call spins forever because one frozen tab never answers the per-page DevTools probe. Idempotent and safe to run when nothing is wedged. Never touches the user's original default profile (read-only copy), `claude-in-chrome`, or any other MCP server.
