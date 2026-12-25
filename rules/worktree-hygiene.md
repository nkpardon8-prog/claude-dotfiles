# Worktree Hygiene

## Clean up your own worktree, but only once the work is done
Every task worktree leaves a full copy of the repo (1-2 GB with `node_modules`) behind; left alone they
fill the disk. The agent that made a worktree clears it, and only when **all** of these are true:
1. Its branch has landed on the base branch, or been merged/pushed the way the owner asked.
2. Its tests and checks passed **after** landing. Never clean up mid-task or to "make room".
3. The context is saved: handoff / `CLAUDE.local*.md`, plans, `tmp/` evidence, docs updates.

## Remove it in the same turn it lands
Do not leave this for later: nobody else will do it, and the disk fills (measured 2026-12-11: 461
worktrees, the Mac mini down to 1.8 GB free). When your branch lands and its checks pass, save `tmp/` and
notes, then remove your own worktree in that same turn (`git worktree remove`; the branch stays).
- Before you create a worktree: if the Mac has under 10 GB free (`df -h /System/Volumes/Data`) or you
  already hold three or more finished worktrees, clear yours first.
- Never create worktrees on `/Volumes/rd-temp`; that external drive is temporary and will be removed.
- Never touch the stats project (any path, worktree or branch with "stats" in it); the owner protects it.

## Disk floor: never under 10 GB free
A Mac under 10 GB free is in trouble: swap and builds then fill the rest and the whole machine freezes
(measured 2026-12-24: Nick's mini fell to 3.8 GB, Pane crashed and every agent tab closed). Below 10 GB:
- Start no local heavy work: generators, type-checks, builds and tests go through `rrun`, never several
  local copies at once.
- Clear `node_modules` in your own finished worktrees, and park or list the ones you are done with.
- `scripts/disk-floor.sh` (launchd, every 5 minutes on the agents' Macs) cleans automatically below
  the floor: package caches, then `node_modules` in worktrees idle 2+ days. It skips KEEP, PARKED,
  stats, in-use folders and any folder with a chat active within the idle limit, and it moves
  nothing. Past that, freeing space is each owner's job: remove a throwaway checkout as soon as its
  run ends. Status line: `~/.claude/disk-floor.last`; log: `~/.claude/disk-floor.log`.
- A worktree path that is a symlink into `/Volumes/rd-temp` cannot be opened (that drive stalled on
  2026-12-24): never list or `cd` into it; ask the pool steward (`online-docker`).

## What to clear
- Default: delete only that worktree's `node_modules` (the root and the app subfolders one level
  down). Code, `tmp/`, notes and the branch all stay.
- Remove the whole worktree only if no other `/line`-named chat, preview or agent uses it. Archive its
  untracked files (`tmp/`, `CLAUDE.local*`, plans) first; `/worktree-cleanup` does this.
- Never delete branches, chat history, or another chat's worktree.

## Park what you want to keep but are not using
`bash ~/.claude-dotfiles/scripts/worktree-park.sh park <worktree>` empties a worktree in place (about 200 MB plus
`node_modules`, 3 seconds). The folder, branch, notes, `.env` files, uncommitted work and chats stay. A chat opened or
resumed there brings the files back by itself; a window already running, or a plain shell, runs `... unpark <worktree>`.
A worktree with a `PARKED.md` in it is parked, not broken: unpark it before you read or build there. It needs no
external drive. Park only your own.

## Never touch
- A worktree with a running process, preview server, or open window inside it.
- A folder other worktrees clone packages from, a prod/release lane, or anything containing a `KEEP`
  file (an empty `KEEP` in a worktree's top folder means "always skip").

## Starting a new worktree
Start it fresh off the current base branch (`git fetch` first). Clone `node_modules` from an
up-to-date worktree (`cp -c -R`) rather than a fresh install: clones share disk space. `git stash` is
shared across all worktrees of a repo, so never run a bare `git stash pop`.

## Freed space shows up late
Deleting many cloned files frees space in the background over hours; check `df` again later before
concluding a cleanup did not work.

(SCOPE: worktrees you created for your own task. Bulk cleanups of other chats' worktrees go through
`/worktree-cleanup`, which asks each owner first.)
