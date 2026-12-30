#!/bin/bash
# Keep a Mac above a free-disk floor (default 10 GB). Run every few minutes by launchd.
# Every run writes one status line to $STATUS. Above the floor it does nothing else. Below it, in
# order, stopping once back above:
#   1. package-manager download caches (skipped while an install runs)
#   2. node_modules in worktrees idle DAYS_NM days (default 2)
# Step 2 never follows a symlinked folder (its target may be a drive that hangs every read) and skips
# the main checkout, KEEP, PARKED.md, "stats" paths, folders a process uses, and folders with a chat
# transcript newer than the idle limit. Nothing is deleted except rebuildable caches and node_modules,
# and nothing is moved. Still under the floor after both steps: the log says so; the rest is for the
# folders' owners (rules/worktree-hygiene.md).
# Env: FLOOR_GB, PROJECTS, DAYS_NM, DRY=1 (print only), CHATS (default ~/.claude/projects), STATUS
FLOOR_GB=${FLOOR_GB:-10}
P=${PROJECTS:-/Users/omidzahrai/Developer/CODEBASES/integrateAPI/projects}
CHATS=${CHATS:-$HOME/.claude/projects}
DAYS_NM=${DAYS_NM:-2}
STATUS=${STATUS:-$HOME/.claude/disk-floor.last}
VOL=${VOL:-/System/Volumes/Data}
free_gb() { df -k "$VOL" | tail -1 | awk '{print int($4/1048576)}'; }
log() { echo "$(date '+%m-%d %H:%M:%S') $*"; }
above() { [ "$(free_gb)" -ge "$FLOOR_GB" ]; }
echo "$(date '+%m-%d %H:%M:%S') free $(free_gb) GB, floor $FLOOR_GB GB" > "$STATUS" 2>/dev/null
above && exit 0
log "free $(free_gb) GB < floor $FLOOR_GB GB: cleaning"
lock=/tmp/disk-floor.lock; mkdir "$lock" 2>/dev/null || { log "another run is active"; exit 0; }
trap 'rmdir "$lock"' EXIT
inuse=$(mktemp); { lsof -b -w -Fn -d cwd 2>/dev/null | grep ^n | cut -c2-; ps -Ao command; } > "$inuse"
now=$(date +%s)
idle_days() {   # index and HEAD only: removing node_modules or a reflog rewrite must not make a folder look fresh
  local w=$1 gd last; if [ -d "$w/.git" ]; then gd=$w/.git; else gd=$(sed -n 's/^gitdir: //p' "$w/.git" 2>/dev/null); fi
  last=$(stat -f %m "$w/.git" "$gd/index" "$gd/HEAD" 2>/dev/null | sort -n | tail -1)
  echo $(( (now-${last:-$now})/86400 )); }
chat_recent() { local enc; enc=$(printf '%s' "$1" | tr '/._ ' '----'); [ -n "$(find "$CHATS/$enc" "$CHATS/$enc"-* -maxdepth 1 -name '*.jsonl' -mtime -"$2" 2>/dev/null | head -1)" ]; }
eligible() {   # $1 worktree, $2 idle days needed
  local w=$1; [ -L "$w" ] && return 1; [ -e "$w/.git" ] || return 1; [ "$w" = "$P/dentall" ] && return 1
  case "$w" in *stats*) return 1;; esac
  [ -e "$w/KEEP" ] || [ -e "$w/PARKED.md" ] && return 1
  [ "$(idle_days "$w")" -ge "$2" ] || return 1
  grep -qF -- "$w" "$inuse" && return 1
  chat_recent "$w" "$2" && return 1
  return 0
}
trees() { local w; for w in "$P"/* "$P"/dentall/worktrees/* "$P"/dentall/.claude/worktrees/*; do [ -L "$w" ] && continue; [ -d "$w" ] && echo "$w"; done; }
# 1. caches
if ! grep -qE 'npm (ci|install)|pnpm install' "$inuse"; then
  for c in "$HOME/.npm/_cacache" "$HOME/.npm/_npx"; do [ -d "$c" ] && { log "cache $c"; [ "${DRY:-0}" = 1 ] || rm -rf "$c"; }; done
fi
above && { log "back to $(free_gb) GB"; exit 0; }
# 2. node_modules in idle worktrees
trees | while read -r w; do
  eligible "$w" "$DAYS_NM" || continue
  for d in "$w/node_modules" "$w"/*/node_modules; do
    [ -d "$d" ] && [ ! -L "$d" ] || continue
    log "node_modules $d"; [ "${DRY:-0}" = 1 ] || rm -rf "$d"
  done
done
rm -f "$inuse"
above && { log "back to $(free_gb) GB"; exit 0; }
log "still $(free_gb) GB < floor $FLOOR_GB GB: nothing left that this script may clear"
