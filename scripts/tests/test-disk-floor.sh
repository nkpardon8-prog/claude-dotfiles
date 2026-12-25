#!/bin/bash
# Behaviour test for scripts/disk-floor.sh on a fake projects tree (forced below the floor).
set -u; S=$(cd "$(dirname "$0")/.." && pwd)/disk-floor.sh
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
P=$T/projects; DR=$T/drive; CH=$T/chats; mkdir -p $P/dentall/worktrees $DR/worktrees $CH
mk() { mkdir -p "$1/node_modules/x" "$1/client/node_modules/y"; echo src > "$1/a.txt"; echo 'gitdir: x' > "$1/.git"; }
old() { find "$1" -exec touch -h -t 202601010000 {} +; }
mk $P/dentall; mk $P/old-plain; old $P/old-plain
mk $P/old-keep; touch $P/old-keep/KEEP; old $P/old-keep
mk $P/mid; find $P/mid -exec touch -h -t $(date -v-3d +%Y%m%d%H%M) {} +
mk $P/fresh
mk $P/old-chat; old $P/old-chat; enc=$(printf '%s' "$P/old-chat" | tr '/._ ' '----'); mkdir -p "$CH/$enc"; touch "$CH/$enc/s.jsonl"
mk $P/dentall/worktrees/wt1; old $P/dentall/worktrees/wt1
mk $P/stats-thing; old $P/stats-thing
out=$(FLOOR_GB=999999 PROJECTS=$P DRIVE=$DR CHATS=$CH HOME=$T bash "$S" 2>&1); f=0
ck() { if eval "$2"; then echo "ok   $1"; else echo "FAIL $1"; f=1; fi; }
ck "old plain moved, symlinked, content kept" '[ -L $P/old-plain ] && [ "$(cat $P/old-plain/a.txt)" = src ] && [ ! -e $P/old-plain.moving ]'
ck "moved copy has no node_modules"          '[ ! -e $DR/worktrees/old-plain/node_modules ]'
ck "dentall/worktrees name is prefixed"       '[ -L $P/dentall/worktrees/wt1 ] && [ -d $DR/worktrees/dentall-wt-wt1 ]'
ck "KEEP untouched"                           '[ ! -L $P/old-keep ] && [ -d $P/old-keep/node_modules ]'
ck "chat-active untouched"                    '[ ! -L $P/old-chat ] && [ -d $P/old-chat/node_modules ]'
ck "stats untouched"                          '[ ! -L $P/stats-thing ] && [ -d $P/stats-thing/node_modules ]'
ck "main checkout untouched"                  '[ -d $P/dentall/node_modules ]'
ck "3-day idle: node_modules cleared, not moved" '[ ! -L $P/mid ] && [ ! -e $P/mid/node_modules ] && [ ! -e $P/mid/client/node_modules ] && [ -f $P/mid/a.txt ]'
ck "fresh untouched"                          '[ -d $P/fresh/node_modules ]'
out2=$(FLOOR_GB=0 PROJECTS=$P DRIVE=$DR CHATS=$CH HOME=$T bash "$S" 2>&1)
ck "above the floor does nothing"             '[ -z "$out2" ]'
[ $f = 0 ] || { echo "$out"; exit 1; }; echo "all passed"
