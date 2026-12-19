---
description: "Reconnect Remote Control in every /line-named window on this Mac (and ask the other Mac to do the same) so the Claude app shows each window under its /line name."
argument-hint: "[--only NAME ...] [--here-only]"
allowed-tools: Bash, SendMessage
---

# /relink - put every window on Remote Control under its /line name

Run it after switching Claude accounts, after opening or renaming windows with /line, or whenever the
Claude app shows wrong names. Safe to run any time: it remembers the Remote Control session it made for
each window (~/.claude/relink-state.json) and skips windows already linked under their current name and
the account signed in now, so
only new, renamed, or re-connected windows are touched (`--force` redoes all). Locks are per window, so runs never type into the same window.

## When to run it
Run it yourself: nothing relinks automatically (the Stop-hook self-heal was retired 2026-12-11 because it
retyped /remote-control and the limits-reset notice into windows unasked). Run it after opening, renaming
or resuming windows, or right after switching claude.ai accounts: windows relinked under a different
account are told once that usage limits reset.

## Why it works this way
The Claude app shows a Remote Control session under the name it was CONNECTED with. `/rename` does not
reach it, and `/rc NAME` while already connected does nothing. A disconnect (`/remote-control` while
connected) followed by `/rc NAME` creates a fresh session with the right name, and it overrides a name
set by hand in the app (proven 2026-11-11 on the MacBook Air).

## After switching accounts (out of credits)
Agents that stopped on a usage limit do not notice the switch on their own. Relink detects it (each link
stores a fingerprint of the account it was made under) and, right after reconnecting such a window, types
one notice into it: usage limits reset, resume anything that stopped on a limit. When the user says they
just switched accounts, pass `--notify-reset` so every relinked window gets the notice even if no earlier
fingerprint exists. `--notify-only` sends the notice without relinking.

## Steps
1. Show the plan: `python3 ~/.claude-dotfiles/scripts/relink.py --dry-run` (pass through any `--only`).
   A window without a /line name is linked under the name its status line already shows (e.g. "david-4f");
   only a window with no name at all, or not in Pane or Terminal.app, is listed as skipped.
2. Run it in the BACKGROUND (Bash `run_in_background: true`, never `&`):
   `python3 ~/.claude-dotfiles/scripts/relink.py [--only NAME ...] [--notify-reset]`
   It types only into IDLE windows (never mid-task, never over a permission prompt), waits up to 45 min
   for busy ones, and confirms each reconnect from the window's session file. This window is relinked
   too, once this turn ends and it goes idle.
3. Other Mac (skip with `--here-only`): run the same script there over ssh, also in the background:
   `ssh <host> 'PATH=/opt/homebrew/bin:$PATH; python3 ~/.claude-dotfiles/scripts/relink.py'`
   (`git -C ~/.claude-dotfiles pull --rebase -q` there first if it lacks the script). Hosts: Nick's Mac
   mini = `nickmini-docker`. Over ssh only Pane windows can be typed into (`runpane panels input`); macOS
   blocks AppleScript control of Terminal from an ssh login, so Terminal windows there are listed as
   skipped - ask a window on that Mac to run this command for those. If `line-agent-communicator.py list`
   says that Mac is on a DIFFERENT claude.ai account, tell the user: its windows show in that account's
   app until it signs into the same account.
4. When the background run finishes, show the user its table: each window, relinked or why not. The
   script prints only that table (a few lines), so never pipe it through `tail` or `head`: the pipe hides
   its exit code, which is 1 when any window was not relinked. Read the exit code from the run's completion
   notice (the ssh run reports the remote script's code) and say so if it is not 0.
