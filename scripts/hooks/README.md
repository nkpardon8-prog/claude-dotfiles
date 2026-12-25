# scripts/hooks/

Lifecycle hook scripts that cross the Claude/host boundary — distinct from `scripts/progress/`,
which now holds only `on-session-start-cleanup.sh` (GCs stale progress files + pre-compact/
auto-compact sentinels). The old progress-bar subsystem that fed statusline line 2 was removed on
2026-06-18 — line 2 is now a manual per-window `/line` label rendered directly by `statusline.sh`
(see [STATUSLINE.md](../../docs/STATUSLINE.md)).

## What lives here

Several subsystems now share this directory. Auto-compact (documented in full below) was the
first; the rest arrived alongside `/pre-compact`, `/mission`, and the prod-coordination work.

**Registered as Claude Code hooks** (see `settings.json.template` for the exact matchers):

| Script | Hook event | Purpose |
|---|---|---|
| `auto-compact-after-pre-compact.sh` | `Stop` | When `/pre-compact` armed a sentinel, starts the one detached helper that types `/compact` and then the resume. Types nothing itself. |
| `mission-liveness.sh` | `Stop` | Blocks (exit 2) a `/mission` turn that ended with work owed and no `ScheduleWakeup` in it, so a naked yield cannot freeze the run. Inert unless the session armed it (`~/.claude/progress/mission-liveness-<sid>.json`); silent for a MISSION file that is only a `/pre-compact` seed (no `MISSION MODE:` PLAN line, no `[mission]` log record beyond MISSION-START / WORK-START); yields to an in-flight auto-compact; blocks a given `prompt_id` at most once. Decisions logged to `~/.claude/logs/mission-liveness.log`. |
| `post-compact-primer.sh` | `SessionStart` (`compact\|resume\|startup\|clear`) | Source-routing primer: resolves the pending SID-tagged handoff and emits session-start navigation. |
| `stale-handoff-guard.sh` | `SessionStart` (after the primer) | Quarantines an un-tagged `CLAUDE.local.md` so a months-old handoff cannot be silently re-ingested. |
| `line-reassert-identity.sh` | `SessionStart` (`startup\|resume\|clear\|compact`, async) | Re-applies this window's peer address from its `/line` caption. The caption is keyed by `sessionId` and survives a resume; the address lives under the `pid` and is re-derived by the harness, so a resumed window silently reverted to an auto-generated handle. Reads `.session_id` from the hook's **stdin JSON** (env vars only as fallback - the harness does not export them into hook processes, and reading env alone made this a permanent silent no-op). No-op when the address is already `nameSource: explicit`; fail-open on every path; each re-assert appends one bounded line to `~/.claude/logs/line-reassert.log`. |
| `line-replies-notice.sh` | `SessionStart` (`startup\|resume\|clear\|compact`) | Reports how many unread peer replies wait in `~/claude-agent-replies/`, and the command to read them. The dropbox was write-only in practice: `reply` said "they have to look" and nothing ever looked. Silent at zero, so it stays credible. Never prints a reply's content, sender, or FILENAME - hook stdout is injected raw and a filename is attacker-chosen; peer text may only enter a context through the framed `replies` output. |
| `skill-shadow-check.sh` | `SessionStart` (`startup\|resume`) | Warns when a local `~/.claude/skills/<name>/` directory shares a name with a synced `commands/<name>.md`: the local copy wins lookup, so every agent on that machine runs it stale. 2026-11-12 an April `plan`/`implement` copy hid the /mission modes on Nick's Mac mini. Silent at zero; prints the move-aside command. |
| `shared-path-overwrite-guard.sh` | `PreToolUse` (`Write\|Edit`) | Copies a file to `<name>.bak-<UTC minute>` before an agent overwrites it in `~/Downloads`, `~/Desktop`, or `~/Documents`. The machine behind `rules/destructive-actions.md`, after an agent overwrote another agent's draft there with no backup. **Never blocks** - it makes the destruction reversible, it does not police intent, because it sits in front of every `Write` on a machine running ~18 windows. Exempts git working trees (git already keeps the prior version), skips `.bak-*` targets so chains cannot form, **skips any target that is a symlink** (following one materialised the link target's secret into `~/Downloads` as a new plaintext file), reads stdin to EOF and lets `jq` bound it (a 256KB `head -c` cap truncated the JSON of any Write over ~256KB, so the guard was absent for the largest overwrites and gave the writer EPIPE), skips on a terminal stdin so it can never stall a Write, prunes its own `.bak-<stamp>` files older than 14 days by the stamp in the NAME (`cp -p` keeps the original mtime, so an mtime-based prune would delete a fresh backup of an old file), and fails open on every error. Kill switch: `SHARED_PATH_GUARD_DISABLED=1`. Does NOT cover `Bash` (`rm`, `mv`, `>`). |
| `rules-in-force.py` | `SessionStart` (`startup\|resume\|clear\|compact`), `UserPromptSubmit`, `SubagentStart` | Every window and subagent follows the CURRENT rules (2026-11-17). A project's CLAUDE.md lives in git, so a worktree carries a stale copy (294 of 309 dentall worktrees were 500+ commits behind, and the main folder sat on a June branch), and Claude Code reads CLAUDE.md only at window start. At session start it fetches the base branch (`origin/HEAD`, at most once per 2 min per repo, 8s cap) and, when the checkout's CLAUDE.md differs, injects the base branch's copy as "RULES IN FORCE"; it always prints one "Rules loaded" line. On each prompt it compares the global rules (`~/.claude/CLAUDE.md` + `~/.claude/rules/`) and the base branch's CLAUDE.md with what the session loaded and injects only the changed lines as "RULES CHANGED" (a diff, never a reload, so the prompt cache survives; fetch runs in the background every 10 min). SubagentStart injects the base copy into subagents in a stale checkout (Explore and Plan load no CLAUDE.md and are skipped). Output stays under 9,800 characters (Claude Code cuts hook text over 10,000 to a preview); larger text spills to a file the note says to read. Also re-runs `install-codex.sh --rules-only` when the global rules no longer match the `rules-source` hash in `~/.codex/AGENTS.md`. State `~/.claude/progress/rules-state/`, log `~/.claude/logs/rules-in-force.log`, fail-open. Registered on every Mac by `scripts/line-ensure-settings.py`. Tests: `test-rules-in-force.sh`. |
| `ctx-gate-on-prompt-submit.sh` | `UserPromptSubmit` | Context-budget nudge off the statusline's `ctx-<sid>.txt` sidecar (percent of the full window). Two tiers, aim and limit, set only in `lib/context-limits.conf`; the decision is `lib/ctx-gate-nudge.sh`. A fresh auto-compact sentinel silences it. |
| `ctx-gate-mid-turn.sh` | `PostToolUse` (no matcher) | The same nudge during a long turn. Silent for subagent events; never blocks. |
| `dotfiles-sync-pause-notice.sh` | `UserPromptSubmit` | Surfaces a HELD/BLOCKED dotfiles auto-sync at the next prompt (the async PostToolUse sync's stderr reaches nobody). Routes on the marker's `kind:` (`secret`, `unproven`, `revert` - the revert guard kept a file out of a commit - or other). |
| `mission-pending-reask.sh` | `UserPromptSubmit` | Re-asks an active mission's OPEN questions the moment a human is back. The away rule is "write the question down and move on", but nothing implemented the other half - a question recorded at 3am was never actually asked, because the next turn resumed mid-build and never opened the zone. Resolves the mission STRICTLY by sid (never cwd, never mtime - siblings share repos), skips archived/backup copies, and only fires for an `active`/`unknown` lifecycle (`unknown` IS the normal state of a healthy active mission). Labels each question BLOCKING vs non-blocking by cross-referencing the `AWAIT kind=human` marker, since the zone line shape alone cannot tell `pending` from `pending-stop`. Injected text is framed as untrusted recorded data and byte-capped; the copy-runnable `resolve` command ships with it. Throttled to once per session per pd-id-set, so an unanswered question does not nag every prompt but a NEW one fires at once. Fires on every prompt, so it is kept cheap: ONE python parse of the payload, then an early exit before any git/lib work when no mission is armed for this sid (the `mission-liveness-<sid>.json` sentinel `mission-liveness.sh` uses); registered with a 15s timeout. Silent when there is nothing, and ALWAYS exits 0 - it must never swallow a prompt. Kill switch: `MISSION_REASK_DISABLED=1`. |
| `ctx-gate-precompact-safety.sh` | `PreCompact` (matcher `auto`) | Last-resort safety net when native auto-compaction is about to fire without a handoff. |
| `prod-coordination-gate.py` | `PreToolUse` | Serializes prod-mutating ops across parallel Claude instances via `~/.claude/prod.lock`. Classifies what a command **runs**, not every phrase it mentions: quoted string arguments and heredoc bodies are stripped before matching, so a commit message or a `mission-write.sh` note that merely *quotes* `prisma migrate deploy` no longer takes the lock. Fail-closed carve-outs keep the text intact where a quoted string really is code (`bash -c`, `ssh`, `psql -c`, `\| sh`, any `$(`/backtick) or where the quoting is unbalanced. Holds the lock for the **duration of one command only**: the PostToolUse half below releases it, and a lock whose holder is **provably dead** (recorded `{pid, pid_start}`, positive `ps` death reading or a start-time mismatch from pid reuse) is auto-reclaimed at any age via unlink-then-link. A live holder, a `ps` that failed, and a legacy pid-less lock are all still refused and preserved for a human. TTL 300s. |
| `prod-lock-release.py` | `PostToolUse` (`Bash`) | Releases `~/.claude/prod.lock` when the command that took it returns. **Nothing released it before this existed** - the only exit was aging into "stale", which blocks and preserves, so measured holds ran 2d17h / 18h52m / 4h+, every one of them from a command that touched nothing in production. Decides by **identity, not classification**: it removes a lock only when the recorded `sid` is this session's, so it needs no third copy of the drift-guarded classifier. Never blocks; always exits 0; never touches an absent, malformed, or foreign lock. Known gap (probed): the harness fires no PostToolUse hook at all for a Bash call that exits non-zero, so a failed command's lock waits for the session's next successful Bash command or for the dead-holder reclaim. |
| `no-detach-gate.py` | `PreToolUse` | Fail-OPEN backstop: blocks a shell-detach (`nohup`/`&`/`disown`/`setsid`) wrapping a `codex` launch, which would orphan it from the harness completion wake. Only detach-around-codex; the Chrome/statusline `nohup`s pass. |
| `no-docker-desktop.py` | `PreToolUse` (`Bash`) | Blocks launching laptop Docker Desktop (`open -a Docker`, `open .../Docker.app`, AppleScript activate, `docker desktop start`) - it costs GBs of RAM and Docker runs on the Mac mini; tells the agent to run `rdocker doctor`. `RDOCKER_LOCAL_START=1` in the command allows it. Also blocks container sweeps by pattern (`docker rm $(docker ps ...)`, `| xargs docker rm`, prune) - the mini engine is shared by every agent; `RDOCKER_ALLOW_SWEEP=1` allows. Logs blocks to `~/.local/state/rdocker/blocked-desktop.log`. Fails open. |
| `rrun-route.py` | `PreToolUse` (`Bash`) | Rewrites every heavy one-shot dev command to `rrun <cmd>` so it runs on the compute pool, not the agent's Mac: `npx tsc` checks (`--noEmit`, or `-p`/`-b` configs with `"noEmit": true`), `npx vitest run`, `npx jest`, `npx eslint`, `npm test` / `npm run test*` / `typecheck*` / `lint*` (script defined in package.json, body not watching/serving/writing), mapped `npm run build`, and rdocker's `rr_route_patterns` (DB tests: runner + Postgres together, 12 s instead of 673 s split), `gen:demo-endpoints` / `gen-demo-endpoints.mjs` with `--check` only (the writing form stays: no copy-back). Never: watch/UI/dev-server/install runs, write-back flags (`--coverage`, `--fix`, `-u`, `--outputFile`, emitting `tsc`), pnpm/yarn/bun, bare tool names, no git repo / unknown cwd, a pnpm/yarn/bun lockfile (see `commands/docker.md`). Patterns are rdocker's `rr_route_patterns` (`rd_common.DEFAULTS` + `~/.config/rdocker/config.json`), read from the rd_common beside `~/.local/bin/rrun`, so the hook and the shim's safety net share one list. A substring prefilter keeps every other Bash call near-free. Segment-safe: rewrites a matching `&&`/`;`/`|` segment only when the match is in unquoted text and the segment is a plain `npm`/`node`/`npx`/`pnpm`/`yarn`/`bun` call (leading `K=V` stay an env prefix and each name gets `rrun -e K`, so values never enter argv; `RDOCKER_MODE=local` is dropped; a value beyond `[A-Za-z0-9_./:@%+,=-]`, whitespace other than space/tab, or an earlier `export`/`set -a`/`setopt allexport`/`source`/`.`/array assignment, or a bare assignment to an already-exported or shell-special name (`PATH=/x;`, `IFS=`, zsh `path=(...)`) leaves the command alone; a bare assignment to any other name, e.g. `SP=/tmp/x &&`, is shell-local and no longer blocks); a heredoc body (`<<W`, `<<'W'`, `<<"W"`, `<<-W`) is opaque text owned by its segment, so later segments still route but body text never does, and an uncertain heredoc (`<<<`, no terminator, two on one line, `$`/backtick in the delimiter) leaves the command alone; any `$(`/backtick (also inside an unquoted heredoc body)/unbalanced quote, or one matching segment it does not understand, leaves the whole command alone - so `git commit -m "...test:db..."` is never touched. Returns ONLY `updatedInput`, never a permission decision. No-op when rrun is not installed, on the mini, when the command already says `rrun`, or with `RRUN=0` / `real-od/` / `doctor-drive` / `--approve=browser`. Since 2026-11-13 (fail-closed) it also routes: `node <file>.mjs` that a check/lint/typecheck/verify/test package.json script runs with a body of exactly `node <file>`; an exact allowlist of dentall checker names (`check:update-record`, `check:*-coverage`...) whose body is exactly `node scripts/check-<x>.mjs` (the name veto otherwise applies to every script; checker bodies may not --inspect/c8/nyc/--coverage/--update/-u/--watch/VAR=; build-like scripts, and any runner call in a body that cannot be followed past its flags, meet only the build rule; any body with -u/--update/UPDATE_*=/*SNAPSHOT*= stays local); a `$(...)`/backtick that is exactly `git diff --name-only` / `git ls-files` / `find <relative dirs>` piped only into grep/head/tail/sort/uniq (no `$`, `~`, `..`, absolute paths); a heredoc line carrying the run; an earlier `export A=b` / `source f` (forwarded as `rrun -e A`; never `.env*` files, secret-looking names, PATH/HOME/NODE_OPTIONS). Any word naming this Mac (`localhost`, 127.0.0.0/8 incl. `127.1`, `0.0.0.0`, `0` as a host, `::1`...) or `--inspect`, or a command over 8 KB, keeps it here. Every heavy-looking command leaves one JSON line in `~/.local/state/rdocker/hook.log` (routed / local / skipped + a reason code, secrets redacted, heredoc bodies not logged, rotated at 5 MB, never fails the hook). Fails open. Tests: `scripts/rdocker/tests/test_hook.py`. |
| `devtools-no-focus-steal.py` | `PreToolUse` (`mcp__chrome-devtools__select_page\|new_page`) | Rewrites `select_page` to `bringToFront:false` and `new_page` to `background:true` so an agent driving Chrome never pulls the user's screen to the browser. Skipped in sessions that loaded `/macmini` or `/windows` (remote-desktop driving). Fails open. Registered in `settings.json.template` like every other hook; merge it into each Mac's `~/.claude/settings.json`. |
| `prod-ledger.py` | `SessionStart` (`inject`) + `PostToolUse` (`record`) | Shared ledger of prod-facing actions (push / deploy / migrate) so parallel agents know what is already live. Shares the gate's classifier verbatim (the fixture suite pins them byte-identical), including the inert-data stripping - `kind_of()` reads the stripped text too, so a real deploy whose commit message mentions a push is no longer filed as `push`. |

**Invoked by skills or by hand** (not hook-registered):

| Script | Called by | Purpose |
|---|---|---|
| `arm-auto-compact.sh` | `/pre-compact` Step 9.0 | Writes the auto-compact sentinel. |
| `mission-write.sh` | `/pre-compact`, `/mission` | The ONLY mutator of the on-disk `MISSION.<sid>.*` artifacts; dispatches into `lib/mission-bridge.sh`. Verbs incl. `await` (open/update the durable AWAIT "work in flight" marker) and the read-only `await-state` (bare-token: newest outstanding AWAIT, or `none`) consumed by the `/mission` wake routine. proto=2 (mission rework, 2026-11-11): `bank-review` (sole writer of review evidence and every `dry=` raise), read-only `budget-state` and `known-reds key\|diff\|record`, the RECIPE/SWEEP/FULL-SUITE/park/ANCHOR shapes and their refusals; rewrites `<root>/tmp/mission/MORNING.md` (via `lib/mission-status.sh`) after PART-DONE, PART-RETIRED, MISSION-CLEARED, any FAIL and an opened human STOP. Grammar: `docs/mission/reference.md`. Proofs: `test-mission-proto2.sh`, `test-mission-lifecycle.sh`. |
| `mission-watchdog.sh` | `/mission`, beside each long helper (`run_in_background`) | Detection only: watches ONE helper's own output paths; exit 0 on its done-marker, 3 `STALL` after 20 idle minutes (`MISSION_WATCHDOG_MIN`), 4 at the class deadline (a test run past its deadline is marked overdue, never stopped). Writes `~/.claude/progress/mission-liveness/<sid>.watchdog.<label>`; never kills, never owns continuation. Proof: `test-mission-watchdog.sh`. |
| `lib/mission-status.sh` | `/mission status`, the writer's morning refresh | Read-only status lines per part (wall and live-wait minutes, tokens by tag, rounds, sweeps, escapes, outcome incl. deferred parts from the strategist's `tmp/mission/recipes.md`) and `MORNING.md`. Proof: `test-mission-status.sh`. |
| `mission-drift-check.sh` | operator, by hand | Read-only report of per-part working-tree drift since each convergence snapshot. Reports; never enforces. |
| `../codex-build-chunk.sh` | `/mission` §6.5 | The ONLY sanctioned way to let Codex WRITE code (`-s workspace-write`); everywhere else Codex is `-s read-only`. REFUSES unless the target is a LINKED git worktree - in a main tree `.git/` is inside the writable root and the mission bridge sits beside it, whereas a linked worktree's real gitdir is outside, so the sandbox boundary enforces "Codex never writes the bridge" rather than a prompt. Also refuses a non-toplevel dir, an unregistered worktree, a dirty start, any post-run HEAD/ref/index movement (Codex must edit files only - instructed AND verified), any `MISSION.*` path in the diff, and **zero changed files, which is a failure and never an `ok`**. `status=ok` means Codex ran and touched nothing forbidden; it is NOT a verdict that the change is correct - Claude runs the tests before it counts. Proof: `test-codex-build-chunk.sh`. |
| `post-compact-resume-step2.sh` | `/post-compact-resume` | Identity-via-arg reader; takes the session id threaded verbatim from the Stop hook. |
| `diagnose-pre-compact.sh` | operator, by hand | Prints hook registration, sentinel, handoff, and recent log state for the `/pre-compact` + ctx-gate system. |
| `uninstall-auto-compact.sh` | operator, by hand | Removes the Stop hook entry and cleans runtime state. |

**Shared code and contracts:**

- `lib/` - shared helpers: `auto-compact-sentinel.sh`, `ctx-gate-config.sh`, `ctx-gate-nudge.sh`, `context-limits.conf`, `handoff-chain.sh`,
  `handoff-config.sh`, `handoff-locate.sh`, `handoff-marker.sh`, `handoff-resolve.sh`,
  `mission-bridge.sh`, `post-compact-primer-helpers.sh`, `writer-verify.sh`.
- `LOG_VERBS.md` - the canonical registry of every log action verb these scripts emit. It is
  **machine-enforced, in both directions**: `test-ctx-gate.sh` §G5 FAILS if a script emits a verb
  that is not documented here, and also if a verb documented here has no emit site. Adding or
  renaming a log verb means editing `LOG_VERBS.md` in the same change.
- `mission-bridge-assumptions/` and `session-correlation-assumptions/` - hermetic assumption
  suites (each `bash <dir>/run-all.sh`, with per-assumption `.fingerprint.json` files that pin
  the behavior each test depends on).
- `test-*.sh` - per-subsystem harnesses (`test-auto-compact.sh`, `test-ctx-gate.sh`,
  `test-chain-primitives.sh`, `test-mission-bridge.sh`, `test-mission-drift-check.sh`,
  `test-stale-handoff-guard.sh`, `test-handoff-smoke-check.sh`, `test-secret-scan.sh`,
  `test-sync-revert-guard.sh` (drives the real `dotfiles-sync.sh` on two sandboxed hosts),
  `test-engine-header.sh`, `test-lint-skill-size.sh`, `test-command-starters.sh` (runs the Bash
  blocks of `command-steps/` as written), the mission rework's `test-mission-proto2.sh`,
  `test-mission-lifecycle.sh` (end-to-end lifecycle traces), `test-mission-status.sh`,
  `test-mission-watchdog.sh`), plus `verify-test-integrity.sh`, which
  checks that each adversarial defense's test actually fails when the defense is removed.

## Auto-compact

Wires `/pre-compact` → automatic `/compact` → `/post-compact-resume`, so the user can run
`/pre-compact`, walk away, and return to a compacted, resumed session.

One delivery engine, two transports. `/pre-compact` writes a per-session JSON sentinel; the next Stop
hook proves which claude process is its own and starts ONE detached helper
(`auto-compact-deliver.sh`), which waits for true idle, types, and proves each step. The transport is
four small functions (read, type, Enter, clear): Terminal.app through AppleScript `do script` (no
keystroke synthesis, only Automation permission), Pane through `runpane`.

The sentinel is permission for ONE delivery. Right before its first write the helper renames it to
`.consumed`; if that fails, nothing is typed. A crash after that can lose a delivery, never repeat one, and
the same handoff's nonce cannot arm again while that file is there.

What the helper guarantees:

- Nothing is typed unless the transcript says the turn ended with nothing queued, and the screen agrees.
- `/compact` is typed once per arming and never retried. If it is not accepted, the helper clears its own
  text (only if it saw that text appear and the box still holds exactly that) and gives up.
- The resume is typed once, only after Claude showed it accepted `/compact`.
- One helper per session: it holds a kernel lock for its whole life. A Stop or a re-arm meanwhile does nothing.
- Every ending spends the arming; every unsuccessful one notifies with the commands to run.
- Right before every write it re-checks pid, start time, argv, tty and foreground leader.

**Terminal prompt box.** The screen text has no colour, so Claude's grey "suggested next prompt" looks
like a draft, and `do script` always presses Return, so it cannot be probed safely. Any text except
Claude's known placeholder counts as a draft: the helper waits (`AUTO_COMPACT_BOX_TIMEOUT_SEC`, 5 min),
then gives up and notifies. The suggestion was measured to appear 4 s or more after a
turn ends and the helper types about 2 s after it, so a normal run gets in first.

### Files

| File | Role |
|---|---|
| `auto-compact-after-pre-compact.sh` | Stop hook (registered in `~/.claude/settings.json`). Resolves and checks this session's own `claude`, refuses when a helper is already in flight, starts the helper. Never types. |
| `auto-compact-deliver.sh` | The detached helper: wait for idle, `/compact`, proof, resume, proof. Its header holds the sequence, the Terminal quirks and the tunables. |
| `arm-auto-compact.sh` | Invoked by `/pre-compact` Step 9.0. Walks the process tree to find the controlling TTY, sanity-checks the host (Mac/Terminal.app/no tmux), checks the Stop hook is registered in `settings.json` (via `jq`, not `grep`), proactively probes Automation permission with a 2-second alarm, writes a JSON sentinel. Supports `--dry-run` (resolve everything, don't write) and `no-auto-compact` / `--no-auto-compact` / `no auto compact` (skip + disarm prior). |
| `lib/auto-compact-sentinel.sh` | Shared helpers: paths, schema (v1: `schema_version`, `target_tty`, `originating_command` — `armed_at` removed in round 4, mtime is canonical), validation (anchored TTY regex, symlink reject, size guard, schema/originating_command check), bounded log ring at `~/.claude/logs/auto-compact.log` (mode 600). Source-guarded to be safe under double-sourcing. |
| `uninstall-auto-compact.sh` | Removes the Stop hook entry from `settings.json` (via `jq`) and cleans runtime state (sentinels, log; a lock file is never deleted, a helper may hold it). Soft — leaves source scripts. Re-running `/pre-compact` after uninstall is harmless: arm-script's registration check refuses to write an orphan sentinel. |
| `test-auto-compact.sh` | Arming, sentinel format and validation, identity helpers, opt-out, host refusals, skill-prose contract. |
| `test-auto-compact-terminal.sh`, `test-auto-compact-pane.sh` | Delivery per transport, against a fake prompt box: happy path, draft, queued line, repeated and simultaneous Stops, re-arm, cancel, lost Return, helper killed, rename refused, changed identity, tab gone. The hook runs under a fake `claude` on its own pty (`lib/test-fake-claude.sh`). |

### Data layout

- Sentinels: `~/.claude/progress/auto-compact-<session_id>.json` (mode 600)
- Beside it: `.consumed` (the sentinel once a helper started typing; never grants another delivery) and `.lock` (the delivery lock, held through an open file, so its existence means nothing; never deleted)
- Diagnostic log: `~/.claude/logs/auto-compact.log` (mode 600, bounded ring at ~64KB)
- Pruned: stale sentinels (armed or consumed) >12h via `scripts/progress/on-session-start-cleanup.sh`

### Worker (subagent) compactions

A worker's auto-compaction fires `PreCompact` and `SessionStart(source=compact)` with the
PARENT window's `session_id` plus a non-empty string `agent_id`. The user-level compact-path hooks
ignore those events (`lib/subagent-event.sh`, `hook_is_subagent_event`, checked right after stdin is
read): the safety hook never blocks a worker, the primer prints one reminder line telling the worker
to re-read its note file and touches none of the parent's sentinel, sidecar or transfer notice, the
stale-handoff guard, `/line` hooks and `prod-ledger.py inject` stay silent, and `rules-in-force.py
session-start` prints the same rules note `subagent` mode gives without touching saved state.
Malformed input or a missing, empty or non-string `agent_id` runs the normal main-window path.
Project-level hooks, the age-based cleanup and the dotfiles pull still run on a worker compaction.
Tests: the `§W` cases in `test-ctx-gate.sh`, `7w` in `test-rules-in-force.sh`, case 9 in
`test-stale-handoff-guard.sh`.

### Running the tests

```sh
~/.claude-dotfiles/scripts/hooks/test-auto-compact.sh
~/.claude-dotfiles/scripts/hooks/test-auto-compact-terminal.sh
~/.claude-dotfiles/scripts/hooks/test-auto-compact-pane.sh
```

All assertions must pass before committing changes to anything in this directory. The
test harnesses never fire `/compact`: they use a throwaway HOME and stub tools, and
`AUTO_COMPACT_TEST_NO_FIRE` makes hook and helper refuse any tool that resolves outside a temp directory. Real end-to-end
verification requires running `/pre-compact` and observing the next session compact.

### Threat model + security notes

Same-UID malicious processes (in-Claude tool calls, MCP servers, prompt-injection payloads
with shell access) are NOT in scope — anyone with that level of access can do worse than
forge a sentinel. Defenses target accidental misuse, race conditions, and external
attackers without same-UID access:

- TTY anchored to `^/dev/ttys[0-9]+$` (rejects AppleScript metacharacters)
- The tty and the typed text are passed via osascript `argv` (never string-interpolated)
- Sentinels: mode 600, symlink-rejected, size-bounded (4KB), schema-validated
- A kernel lock and the atomic rename of the sentinel prevent double-fire on concurrent Stop events
- The session's own `claude` (pid, start time, argv, tty, foreground leader) is re-checked before every write

### Adding another hook subsystem

Factor any cross-cutting helpers into `lib/`, follow the `ac_*` (auto-compact prefix) → your own
prefix convention to avoid namespace clashes, register the script in `settings.json.template` if
it is hook-driven, add it to the inventory table above, and document every log verb it emits in
`LOG_VERBS.md` (otherwise `test-ctx-gate.sh` §G5 fails). Tests live alongside the code under a
`test-*` prefix.

See `docs/COMMANDS.md` (`/pre-compact` row) and `docs/ARCHITECTURE.md` ("Other lifecycle
hooks") for cross-references.
