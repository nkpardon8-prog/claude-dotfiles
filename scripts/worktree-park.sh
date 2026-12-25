#!/bin/bash
# Park a git worktree without losing it: the folder, its branch, its notes, .env files and chats stay;
# the tracked files (git has them) and node_modules go. Opening a chat there brings the files back.
#   worktree-park.sh park <worktree>...     empty it (refuses when in use, KEEP, stats, main checkout)
#   worktree-park.sh unpark [<worktree>]    bring the files back (default: the current folder)
#   worktree-park.sh status [<worktree>]    parked | not parked
#   worktree-park.sh hook                   SessionStart: unparks the session's own folder
# Files with uncommitted changes, untracked and ignored files are never removed (node_modules excepted).
set -u
NOTE=PARKED.md
MARK=worktree-parked

# <dir> -> sets TOP and GD (the worktree's own git dir); reads files only, so the hook costs nothing
locate() {
  local d l; d=$(cd "$1" 2>/dev/null && pwd -P) || return 1
  while [ "$d" != / ]; do
    if [ -f "$d/.git" ]; then
      l=$(sed -n 's/^gitdir: //p' "$d/.git"); case "$l" in /*) ;; *) l="$d/$l";; esac
      [ -d "$l" ] || return 1
      TOP=$(dirname "$(cat "$l/gitdir" 2>/dev/null)"); GD=$l    # git's own spelling of the path (case)
      [ "$TOP" -ef "$d" ] || return 1
      return 0
    fi
    [ -d "$d/.git" ] && return 1
    d=$(dirname "$d")
  done; return 1
}

in_use() { lsof -a -d cwd -Fn 2>/dev/null | grep -qF -e "n$1/" || lsof -a -d cwd -Fn 2>/dev/null | grep -qxF "n$1"; }

# another worktree that would lose something: one inside this folder, or one whose packages link into it
dependent() {
  git -C "$1" worktree list --porcelain | sed -n 's/^worktree //p' | while IFS= read -r w; do
    [ "$w" = "$1" ] && continue
    case "$w" in "$1"/*) echo "$w is inside it"; break;; esac
    # a worktree on an external drive, or moved behind a link, is never read: a stalled drive hangs every read
    case "$w" in "${PARK_EXTERNAL:-/Volumes}"/*) continue;; esac
    [ -L "$w" ] && continue
    for n in "$w"/node_modules "$w"/*/node_modules; do
      [ -L "$n" ] && case "$(cd "$n" 2>/dev/null && pwd -P)" in "$1"/*) echo "$w uses its packages"; break;; esac
    done
  done | head -1
}

tracked_state() { git -C "$1" status --porcelain --untracked-files=no; }

park_one() {
  local p=$1 before after x
  locate "$p" || { echo "SKIP $p: not a linked worktree"; return 1; }
  p=$TOP
  case "$p" in *stats*) echo "SKIP $p: stats project"; return 1;; esac
  [ -e "$p/KEEP" ] && { echo "SKIP $p: KEEP"; return 1; }
  [ -e "$GD/locked" ] && { echo "SKIP $p: locked"; return 1; }
  [ -e "$GD/$MARK" ] && { echo "already parked: $p"; return 0; }
  for x in index.lock MERGE_HEAD CHERRY_PICK_HEAD REVERT_HEAD rebase-merge rebase-apply; do
    [ -e "$GD/$x" ] && { echo "SKIP $p: git work in progress ($x)"; return 1; }
  done
  [ "$(git -C "$p" config --bool core.sparseCheckout)" = true ] && { echo "SKIP $p: already a sparse checkout"; return 1; }
  [ -n "$(git -C "$p" ls-files -- "$NOTE")" ] || [ -e "$p/$NOTE" ] && { echo "SKIP $p: has its own $NOTE"; return 1; }
  in_use "$p" && { echo "SKIP $p: in use"; return 1; }
  x=$(dependent "$p"); [ -n "$x" ] && { echo "SKIP $p: $x"; return 1; }
  git -C "$p" ls-files -v | LC_ALL=C grep -q '^[Ss]' && { echo "SKIP $p: has skip-worktree files"; return 1; }
  before=$(tracked_state "$p") || { echo "SKIP $p: git status failed"; return 1; }
  x=$(git -C "$p" rev-parse --path-format=absolute --git-common-dir)/info/exclude
  mkdir -p "$(dirname "$x")"; grep -qxF "/$NOTE" "$x" 2>/dev/null || {
    [ -s "$x" ] && [ -n "$(tail -c 1 "$x")" ] && echo >> "$x"
    echo "/$NOTE" >> "$x"
  }
  # the marker first: a park that dies half way is still repaired by unpark
  date '+%F %T' > "$GD/$MARK"
  cat > "$p/$NOTE" <<EOF
# This worktree is parked, not lost
Its files were emptied to save disk space; the branch, commits, notes and uncommitted work are all here.
Bring the files back (seconds): bash ~/.claude-dotfiles/scripts/worktree-park.sh unpark "$p"
A new or resumed Claude chat in this folder does that by itself. node_modules: clone them from an
up-to-date worktree (cp -c -R), or install.
EOF
  git -C "$p" sparse-checkout set --no-cone /CLAUDE.md /AGENTS.md /.gitignore /.claude/ >/dev/null 2>&1 \
    || { echo "FAIL $p: git could not empty it; restoring"; unpark_one "$p"; return 1; }
  after=$(tracked_state "$p")
  [ "$before" = "$after" ] || { echo "FAIL $p: git status changed; restoring"; unpark_one "$p"; return 1; }
  in_use "$p" && { echo "SKIP $p: opened just now; restoring"; unpark_one "$p"; return 1; }
  for x in "$p"/node_modules "$p"/*/node_modules; do
    [ -d "$x" ] && [ ! -L "$x" ] && git -C "$p" check-ignore -q "$x" && rm -rf "$x"
  done
  echo "parked: $p"
}

unpark_one() {
  locate "$1" || { echo "SKIP $1: not a linked worktree"; return 1; }
  [ -e "$GD/$MARK" ] || { echo "not parked: $TOP"; return 0; }
  git -C "$TOP" sparse-checkout disable || { echo "FAIL $TOP: git could not bring the files back"; return 1; }
  rm -f "$TOP/$NOTE" "$GD/$MARK"
  echo "unparked: $TOP"
}

hook() {
  local cwd out
  cwd=$(/usr/bin/python3 -c 'import json,sys; print(json.load(sys.stdin).get("cwd") or "")' 2>/dev/null)
  locate "${cwd:-$PWD}" && [ -e "$GD/$MARK" ] || return 0
  if out=$(unpark_one "$TOP" 2>&1); then
    echo "This worktree had been parked to save disk space. Its files are back now ($TOP); nothing was lost. node_modules may be missing: clone them from an up-to-date worktree (cp -c -R) if you need them."
  else
    echo "WARNING: this worktree is parked (its files are emptied, nothing is lost) and bringing them back failed: $out. Run: bash ~/.claude-dotfiles/scripts/worktree-park.sh unpark \"$TOP\""
  fi
}

verb=${1:-}; [ $# -gt 0 ] && shift
rc=0
case "$verb" in
  park) [ $# -gt 0 ] || { echo "usage: worktree-park.sh park <worktree>..."; exit 2; }
        for w in "$@"; do park_one "$w" || rc=1; done;;
  unpark) unpark_one "${1:-$PWD}" || rc=1;;
  status) locate "${1:-$PWD}" && [ -e "$GD/$MARK" ] && echo "parked: $TOP" || echo "not parked";;
  hook) hook;;
  *) sed -n '2,8p' "$0"; exit 2;;
esac
exit $rc
