#!/bin/bash
# Behaviour test for scripts/disk-floor.sh on a fake projects tree (forced below the floor).
set -u; S=$(cd "$(dirname "$0")/.." && pwd)/disk-floor.sh
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
P=$T/projects; CH=$T/chats; ST=$T/status; mkdir -p $P/dentall/worktrees $CH $T/elsewhere
mk() { mkdir -p "$1/node_modules/x" "$1/client/node_modules/y"; echo src > "$1/a.txt"; echo 'gitdir: x' > "$1/.git"; }
old() { find "$1" -exec touch -h -t 202601010000 {} +; }
mk $P/dentall; mk $P/old-plain; old $P/old-plain
mk $P/old-keep; touch $P/old-keep/KEEP; old $P/old-keep
mk $P/mid; find $P/mid -exec touch -h -t $(date -v-3d +%Y%m%d%H%M) {} +
mk $P/fresh
mk $P/old-chat; old $P/old-chat; enc=$(printf '%s' "$P/old-chat" | tr '/._ ' '----'); mkdir -p "$CH/$enc"; touch "$CH/$enc/s.jsonl"
mk $P/dentall/worktrees/wt1; old $P/dentall/worktrees/wt1
H=$P/dentall/.claude/worktrees; mk $H/agent-old; old $H/agent-old; mk $H/agent-new; mk $H/agent-keep; touch $H/agent-keep/KEEP; old $H/agent-keep
mk $P/stats-thing; old $P/stats-thing
mk $T/elsewhere/moved; old $T/elsewhere/moved; ln -s $T/elsewhere/moved $P/linked; ln -s $T/elsewhere/moved $P/dentall/worktrees/linked
ln -s $T/no-such-drive/gone $P/dangling
out=$(FLOOR_GB=999999 PROJECTS=$P CHATS=$CH STATUS=$ST HOME=$T bash "$S" 2>&1); f=0
ck() { if eval "$2"; then echo "ok   $1"; else echo "FAIL $1"; f=1; fi; }
ck "old idle: node_modules cleared, folder stays in place" '[ ! -L $P/old-plain ] && [ ! -e $P/old-plain/node_modules ] && [ ! -e $P/old-plain/client/node_modules ] && [ "$(cat $P/old-plain/a.txt)" = src ]'
ck "dentall/worktrees entry: cleared, stays"  '[ ! -L $P/dentall/worktrees/wt1 ] && [ ! -e $P/dentall/worktrees/wt1/node_modules ] && [ -f $P/dentall/worktrees/wt1/a.txt ]'
ck "helper worktree, idle: cleared, stays"    '[ ! -e $H/agent-old/node_modules ] && [ ! -e $H/agent-old/client/node_modules ] && [ -f $H/agent-old/a.txt ]'
ck "helper worktree, fresh or KEEP: untouched" '[ -d $H/agent-new/node_modules ] && [ -d $H/agent-keep/node_modules ]'
ck "a symlinked folder is never followed"     '[ -L $P/linked ] && [ -d $T/elsewhere/moved/node_modules ] && [ -d $T/elsewhere/moved/client/node_modules ]'
ck "a dangling link is left alone"            '[ -L $P/dangling ]'
ck "KEEP untouched"                           '[ -d $P/old-keep/node_modules ]'
ck "chat-active untouched"                    '[ -d $P/old-chat/node_modules ]'
ck "stats untouched"                          '[ -d $P/stats-thing/node_modules ]'
ck "main checkout untouched"                  '[ -d $P/dentall/node_modules ]'
ck "3-day idle: node_modules cleared"         '[ ! -e $P/mid/node_modules ] && [ ! -e $P/mid/client/node_modules ] && [ -f $P/mid/a.txt ]'
ck "fresh untouched"                          '[ -d $P/fresh/node_modules ]'
ck "says when it cannot reach the floor"      'printf "%s" "$out" | grep -q "nothing left that this script may clear"'
ck "status line written below the floor"      'grep -q "floor 999999 GB" $ST'
out2=$(FLOOR_GB=0 PROJECTS=$P CHATS=$CH STATUS=$ST HOME=$T bash "$S" 2>&1)
ck "above the floor: no output, no cleaning"  '[ -z "$out2" ] && [ -d $P/fresh/node_modules ]'
ck "status line written above the floor too"  'grep -q "floor 0 GB" $ST'
[ $f = 0 ] || { echo "$out"; exit 1; }; echo "all passed"
