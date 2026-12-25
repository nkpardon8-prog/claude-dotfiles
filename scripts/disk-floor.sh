#!/bin/bash
# Keep a Mac above a free-disk floor (default 10 GB). Run every few minutes by launchd.
# Above the floor it does nothing. Below it, in order, stopping once back above:
#   1. package-manager download caches (skipped while an install runs)
#   2. node_modules in worktrees idle DAYS_NM days (default 2)
#   3. moves worktrees idle DAYS_MOVE days (default 7) to the external drive, leaving a symlink
# Every step skips: the main checkout, KEEP, PARKED.md, "stats" paths, folders a process uses,
# and folders with a chat transcript newer than the idle limit. Nothing is ever deleted except
# rebuildable caches and node_modules; moved folders keep every file and stay at the same path.
# Env: FLOOR_GB, PROJECTS, DRIVE, DAYS_NM, DAYS_MOVE, DRY=1 (print only), CHATS (default ~/.claude/projects)
FLOOR_GB=${FLOOR_GB:-10}
P=${PROJECTS:-/Users/omidzahrai/Developer/CODEBASES/integrateAPI/projects}
DRIVE=${DRIVE:-/Volumes/rd-temp}; D=$DRIVE/worktrees
CHATS=${CHATS:-$HOME/.claude/projects}
DAYS_NM=${DAYS_NM:-2}; DAYS_MOVE=${DAYS_MOVE:-7}
VOL=${VOL:-/System/Volumes/Data}
free_gb() { df -k "$VOL" | tail -1 | awk '{print int($4/1048576)}'; }
log() { echo "$(date '+%m-%d %H:%M:%S') $*"; }
above() { [ "$(free_gb)" -ge "$FLOOR_GB" ]; }
above && exit 0
log "free $(free_gb) GB < floor $FLOOR_GB GB: cleaning"
lock=/tmp/disk-floor.lock; mkdir "$lock" 2>/dev/null || { log "another run is active"; exit 0; }
trap 'rmdir "$lock"' EXIT
inuse=$(mktemp); { lsof -Fn -d cwd 2>/dev/null | grep ^n | cut -c2-; ps -Ao command; } > "$inuse"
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
trees() { for w in "$P"/*/ "$P"/dentall/worktrees/*/; do [ -d "$w" ] && echo "${w%/}"; done; }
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
above && { log "back to $(free_gb) GB"; exit 0; }
# 3. move long-idle worktrees to the drive
mount | grep -q " on $DRIVE " || [ -d "$D" ] || { log "drive $DRIVE not mounted: cannot move"; exit 0; }
answers() { ( ls "$1" >/dev/null 2>&1 ) & local p=$! i; for i in 1 2 3 4 5 6 7 8 9 10; do kill -0 $p 2>/dev/null || { wait $p; return; }; sleep 0.5; done; kill $p 2>/dev/null; return 1; }
answers "$DRIVE" || { log "drive $DRIVE not answering within 5 s: no moves (unplug/replug it)"; exit 0; }
mkdir -p "$D"
trees | while read -r w; do
  above && break
  eligible "$w" "$DAYS_MOVE" || continue
  case "$w" in "$P"/dentall/worktrees/*) name=dentall-wt-$(basename "$w");; *) name=$(basename "$w");; esac
  dst=$D/$name; [ -e "$dst" ] && { log "skip $name: $dst exists"; continue; }
  [ "${DRY:-0}" = 1 ] && { log "would move $w -> $dst"; continue; }
  rsync -a "$w/" "$dst/" || { log "copy failed $name"; rm -rf "$dst"; continue; }
  [ "$(rsync -anc --delete "$w/" "$dst/" | grep -vc '^$')" -eq 0 ] || { log "verify failed $name: original kept"; continue; }
  mv "$w" "$w.moving" && ln -s "$dst" "$w" && rm -rf "$w.moving" && log "moved $w -> $dst" \
    || { log "swap failed $name"; [ -e "$w.moving" ] && [ ! -e "$w" ] && mv "$w.moving" "$w"; }
done
rm -f "$inuse"
log "done: $(free_gb) GB free"
