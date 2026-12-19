#!/bin/bash
# End-to-end harness for the dotfiles-sync REVERT GUARD (scripts/lib/sync-revert-guard.sh).
#
# Run: bash scripts/hooks/test-sync-revert-guard.sh      (exit 0 = all pass, 1 = failure)
#
# Drives the REAL scripts/dotfiles-sync.sh on two sandboxed "Macs" (host-a, host-b) that share a
# bare remote, the way the fleet does. Each host has its own $HOME and clone; `hostname` and `gh`
# are PATH shims (the sync reads `hostname -s` for its commit subject and asks `gh` whether the
# target is private). Everything the sync and its generated git hooks execute is copied from THIS
# checkout, so the harness tests the code beside it, not the live ~/.claude-dotfiles.
#
# Incident it reproduces: auto-sync 5e15bea6 (2026-11-09, macbookair-m4) committed rdocker files
# built on copies that predated 4bac4e0c, a fix pulled from another machine, and deleted every
# line that fix added. HERMETIC in the same way as test-secret-scan.sh.

set -u
exec </dev/null

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

PASS=0; FAIL=0
chk() { # chk <name> <got> <want>
    if [ "$2" = "$3" ]; then
        PASS=$((PASS + 1)); printf '  PASS  %s\n' "$1"
    else
        FAIL=$((FAIL + 1)); printf '  FAIL  %s   got=<%s> want=<%s>\n' "$1" "$2" "$3"
    fi
}

WORK=$(mktemp -d) || { echo "mktemp failed"; exit 1; }
WORK=$(cd "$WORK" && pwd -P)
cleanup() { chmod -R u+rwX "$WORK" 2>/dev/null; rm -rf "$WORK"; }
trap 'cleanup' EXIT
trap 'cleanup; exit 3' HUP INT TERM

# A run from inside a git hook inherits GIT_DIR / GIT_INDEX_FILE; never let the sandbox use them.
for _v in $(env | sed -n 's/^\(GIT_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$_v"; done
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null
export GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.invalid
export GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.invalid

SHIM="$WORK/bin"; mkdir -p "$SHIM"
printf '#!/bin/sh\necho "$FAKE_HOST"\n' > "$SHIM/hostname"
printf '#!/bin/sh\necho true\n' > "$SHIM/gh"
chmod +x "$SHIM/hostname" "$SHIM/gh"

# --- fixture --------------------------------------------------------------------------------
git init -q --bare -b main "$WORK/remote.git"
SEED="$WORK/seed"; git clone -q "$WORK/remote.git" "$SEED" 2>/dev/null
for f in scripts/dotfiles-sync.sh scripts/lib/sync-revert-guard.sh scripts/lib/portable-timeout.sh \
         scripts/install-git-hooks.sh scripts/secret-scan.sh \
         scripts/lint-commands/lint-skill-size.sh scripts/lint-commands/lint-skill-contract.sh; do
    mkdir -p "$SEED/$(dirname "$f")"; cp -p "$REPO/$f" "$SEED/$f" || { echo "fixture: cannot copy $f"; exit 1; }
done
base_file() { # base_file <name>: the version both hosts start from
    printf '%s\n' '#!/usr/bin/perl' 'use strict;' '' "sub build_$1 {" '    my ($dir) = @_;' \
        '    my $status = run_install($dir);' '    return $status;' '}' '' '1;'
}
for t in t1 t2 t3 t4 t5 t6 t7 t8 t9 t10 t11; do base_file "$t" > "$SEED/$t.pl"; done
base_rules() { # a CLAUDE.md-shaped file whose version line hosts move forward
    printf '%s\n' '# Rules' '' 'Rules version: 2026-12-04.' '' 'Push only through the safe gate.' \
        'Never echo a secret value.' 'Review every change with Sol.'
}
for r in r1 r2 r3 r4 r5 r6 r8 r9; do base_rules > "$SEED/$r.md"; done
{ base_rules; echo 'Rules version: 2026-12-04.'; } > "$SEED/r7.md"
echo notes > "$SEED/notes.txt"
( cd "$SEED" && git checkout -q -b main 2>/dev/null; git add -A && git commit -qm "seed" && git push -q origin main ) \
    || { echo "fixture seed failed"; exit 1; }

mkhost() { mkdir -p "$WORK/$1/.claude"; git clone -q "$WORK/remote.git" "$WORK/$1/.claude-dotfiles" 2>/dev/null; }
mkhost host-a; mkhost host-b
A="$WORK/host-a/.claude-dotfiles"; B="$WORK/host-b/.claude-dotfiles"
MA="$WORK/host-a/.claude/.dotfiles-sync-paused"
QA="$WORK/host-a/.claude/.sync-quarantine"
ALLOW_A="$WORK/host-a/.claude/.dotfiles-sync-allow-revert"

# sync <host> [env...]: run the real sync script as that host; prints its exit code.
sync() {
    local h="$1"; shift
    git -C "$WORK/$h/.claude-dotfiles" rev-parse HEAD > "$WORK/$h.before"
    env "$@" HOME="$WORK/$h" FAKE_HOST="$h" PATH="$SHIM:$PATH" \
        bash "$WORK/$h/.claude-dotfiles/scripts/dotfiles-sync.sh" > "$WORK/$h.log" 2>&1
    echo $?
}
# hgit <host> <git args>: git in that host's clone with that host's $HOME. The generated hooks
# resolve "$HOME/.claude-dotfiles/...", so a bare `git push` here would run the REAL repo's
# scanner on a Mac and find none on Linux (caught by the Linux proof run, 2026-11-17).
hgit() { local h="$1"; shift; HOME="$WORK/$h" git -C "$WORK/$h/.claude-dotfiles" "$@"; }
pull() { hgit "$1" pull -q --ff-only 2>/dev/null; }
# commit_push <host> <message> [date]: a MANUAL commit (not an auto-sync), pushed; prints ok/failed.
commit_push() {
    local h="$1" m="$2" d="${3:-}"
    if [ -n "$d" ]; then
        GIT_AUTHOR_DATE="$d" GIT_COMMITTER_DATE="$d" hgit "$h" commit -qam "$m" --no-verify
    else
        hgit "$h" commit -qam "$m" --no-verify
    fi && hgit "$h" push -q origin main >/dev/null 2>&1 && echo ok || echo failed
}
kind() { sed -n 's/^kind: //p' "$MA" 2>/dev/null; }
reason() { sed -n 's/^reason: //p' "$MA" 2>/dev/null; }
# committed <path>: did A's last sync commit that path? (diff against the HEAD it started from)
committed() { git -C "$A" diff --name-only "$(cat "$WORK/host-a.before")" HEAD | grep -cxF "$1"; }
clean_vs_head() { git -C "$A" diff --quiet HEAD -- "$1" && echo yes || echo no; }
pushed() { [ "$(git -C "$A" rev-parse HEAD)" = "$(git --git-dir="$WORK/remote.git" rev-parse main)" ] && echo yes || echo no; }
reset_a() { rm -f "$MA"; }

# B's fix: four lines inserted into the sub (the shape of 4bac4e0c).
b_fix() {
    perl -0pi -e 's/(    my \$status = run_install\(\$dir\);\n)/$1    rebuild_local_links(\$dir) if has_local_links(\$dir);\n    warn "rebuilt local packages in \$dir\\n";\n    \$status ||= verify_links(\$dir);\n    record_link_state(\$dir, \$status);\n/' "$B/$1"
}

echo "== B commits a fix to every test file (auto-sync from host-b) =="
pull host-b
for t in t1 t2 t3 t4 t7 t8; do b_fix "$t.pl"; done
chk "host-b sync commits and pushes" "$(sync host-b)" "0"
chk "host-b commit subject names host-b" \
    "$(git -C "$B" log -1 --format=%s | grep -c ' from host-b$')" "1"
pull host-a
chk "host-a has B's fix after pulling" "$(grep -c rebuild_local_links "$A/t1.pl")" "1"

echo "== T1 incident, exact copy: A's agent copies the pre-fix file back (check a) =="
reset_a
base_file t1 > "$A/t1.pl"; echo "a's unrelated edit" >> "$A/notes.txt"
B_FIX=$(git -C "$B" rev-parse --short=8 HEAD)
chk "sync still succeeds (the rest commits and pushes)" "$(sync host-a)" "0"
chk "the stale t1.pl is NOT in A's commit" "$(committed t1.pl)" "0"
chk "the unrelated edit IS in A's commit" "$(committed notes.txt)" "1"
chk "A's commit was pushed" "$(pushed)" "yes"
chk "t1.pl restored to HEAD (B's fix intact)" "$(clean_vs_head t1.pl)" "yes"
chk "pause marker kind is revert" "$(kind)" "revert"
chk "pause reason names the file" "$(reason | grep -c 't1.pl')" "1"
chk "pause reason names the commit it would undo" "$(reason | grep -c "undoes $B_FIX")" "1"
_q=$(find "$QA" -path '*/t1.pl' | head -1)
chk "refused copy saved outside the repo, byte-for-byte" "$(cmp -s "$_q" <(base_file t1) && echo same)" "same"
chk "REASONS.txt records check (a) and the override" \
    "$(grep -c -e '(a) working copy is byte-identical' -e 'dotfiles-sync-allow-revert' "$(dirname "$_q")/REASONS.txt")" "2"
chk "the per-prompt notice explains the revert pause" \
    "$(HOME="$WORK/host-a" bash "$REPO/scripts/hooks/dotfiles-sync-pause-notice.sh" | grep -c 'REVERT GUARD')" "1"
echo x >> "$A/notes.txt"
chk "while paused, the next sync does nothing" "$(sync host-a):$(committed notes.txt)" "0:0"

echo "== T2 incident, real shape: stale pre-fix copy PLUS A's own new work (check b) =="
reset_a
{ base_file t2; printf '%s\n' 'sub a_new_feature { return fleet_schedule(@_); }'; } > "$A/t2.pl"
chk "sync succeeds" "$(sync host-a)" "0"
chk "t2.pl is not committed" "$(committed t2.pl)" "0"
chk "pause kind revert, check (b) in REASONS.txt" \
    "$(kind):$(grep -c '(b) working copy deletes 4 of the 4' "$(find "$QA" -path '*/t2.pl' -exec dirname {} \; | head -1)/REASONS.txt")" "revert:1"
chk "the pending notes.txt edit was committed alongside" "$(committed notes.txt)" "1"

echo "== T2 override: allow file, one use =="
reset_a
cp "$(find "$QA" -path '*/t2.pl' | head -1)" "$A/t2.pl"
echo t2.pl > "$ALLOW_A"
chk "sync commits the allowed revert" "$(sync host-a):$(committed t2.pl)" "0:1"
chk "no pause marker" "$([ -f "$MA" ] && echo present || echo absent)" "absent"
chk "allow file consumed (deleted when empty)" "$([ -f "$ALLOW_A" ] && echo present || echo absent)" "absent"

echo "== T3 partial revert: A deletes 3 of the 4 lines B just added =="
reset_a
grep -v -e 'warn "rebuilt' -e verify_links -e record_link_state "$A/t3.pl" > "$WORK/t3" && cat "$WORK/t3" > "$A/t3.pl"
chk "sync succeeds" "$(sync host-a)" "0"
chk "t3.pl refused (not committed, restored)" "$(committed t3.pl):$(clean_vs_head t3.pl)" "0:yes"
chk "pause kind revert" "$(kind)" "revert"

echo "== T4 legitimate edit: A changes other lines =="
reset_a
perl -pi -e 's{return \$status;}{return \$status || 0;}' "$A/t4.pl"
chk "sync commits it" "$(sync host-a):$(committed t4.pl)" "0:1"
chk "no pause marker" "$([ -f "$MA" ] && echo present || echo absent)" "absent"

echo "== T4b ordinary edit of ONE of B's four lines (below the 50% bar) =="
reset_a
perl -pi -e 's/warn "rebuilt local packages/warn "rebuilt local file: packages/' "$A/t4.pl"
chk "sync commits it" "$(sync host-a):$(committed t4.pl)" "0:1"
chk "no pause marker" "$([ -f "$MA" ] && echo present || echo absent)" "absent"

echo "== T5 A deletes its OWN recent lines (auto-sync from host-a) =="
reset_a
perl -pi -e 's/(    return \$status;)/    log_status(\$status, "build finished");\n    notify_owner(\$status, "build finished");\n$1/' "$A/t5.pl"
chk "A's addition commits" "$(sync host-a):$(committed t5.pl)" "0:1"
base_file t5 > "$A/t5.pl"   # byte-identical to the pre-add version: (a) and (b) both see it
chk "A's own removal commits" "$(sync host-a):$(committed t5.pl)" "0:1"
chk "no pause marker" "$([ -f "$MA" ] && echo present || echo absent)" "absent"

echo "== T6 A deletes lines from its own MANUAL commit (recognised via the reflog) =="
reset_a
perl -pi -e 's/(    return \$status;)/    log_status(\$status, "manual commit line");\n$1/' "$A/t6.pl"
chk "A's manual commit pushed" "$(commit_push host-a "t6: manual commit on host-a")" "ok"
base_file t6 > "$A/t6.pl"
chk "A's removal of its own manual lines commits" "$(sync host-a):$(committed t6.pl)" "0:1"
chk "no pause marker" "$([ -f "$MA" ] && echo present || echo absent)" "absent"

echo "== T7 env override: DOTFILES_SYNC_ALLOW_REVERT =="
reset_a
base_file t7 > "$A/t7.pl"
chk "sync commits the allowed exact revert" "$(sync host-a DOTFILES_SYNC_ALLOW_REVERT=t0.pl:t7.pl):$(committed t7.pl)" "0:1"
chk "no pause marker" "$([ -f "$MA" ] && echo present || echo absent)" "absent"

echo "== T8 a MANUAL (non-auto-sync) commit from B counts as another host =="
reset_a; pull host-b
perl -pi -e 's/(    return \$status;)/    audit_trail(\$dir, "manual fix from host b");\n    audit_flush(\$dir, "manual fix from host b");\n$1/' "$B/t9.pl"
chk "B's manual commit pushed" "$(commit_push host-b "t9: manual fix on host-b")" "ok"
pull host-a
chk "A pulled B's manual fix" "$(grep -c audit_trail "$A/t9.pl")" "1"
grep -v audit_ "$A/t9.pl" > "$WORK/t9"; cat "$WORK/t9" > "$A/t9.pl"; echo "# a's tweak" >> "$A/t9.pl"
chk "sync succeeds" "$(sync host-a)" "0"
chk "t9.pl refused (not committed, restored)" "$(committed t9.pl):$(clean_vs_head t9.pl):$(kind)" "0:yes:revert"

echo "== T9 windows: B's lines from 20 days ago may be removed (not exact) =="
reset_a; pull host-b
perl -pi -e 's/(    return \$status;)/    legacy_shim(\$dir, "twenty days old");\n$1/' "$B/t10.pl"
_old=$(( $(date +%s) - 20 * 86400 ))
chk "B's 20-day-old commit pushed" "$(commit_push host-b "auto-sync: old from host-b" "@$_old")" "ok"
pull host-a
chk "A pulled it" "$(grep -c legacy_shim "$A/t10.pl")" "1"
grep -v legacy_shim "$A/t10.pl" > "$WORK/t10"; echo "# a's tweak" >> "$WORK/t10"; cat "$WORK/t10" > "$A/t10.pl"
chk "a 20-day-old foreign line is outside the 14-day partial window" "$(sync host-a):$(committed t10.pl)" "0:1"

echo "== T10 fail closed: guard missing -> nothing committed =="
reset_a
_head=$(git -C "$A" rev-parse HEAD)
mv "$A/scripts/lib/sync-revert-guard.sh" "$WORK/guard.bak"
echo "edit while guard missing" >> "$A/t11.pl"
chk "sync exits 12" "$(sync host-a)" "12"
chk "HEAD unchanged" "$(git -C "$A" rev-parse HEAD)" "$_head"
chk "pause marker names the missing guard" "$(reason | grep -c 'revert guard missing')" "1"
mv "$WORK/guard.bak" "$A/scripts/lib/sync-revert-guard.sh"
reset_a
chk "with the guard back, the edit commits" "$(sync host-a):$(committed t11.pl)" "0:1"

echo "== T11 a refused path is unstaged even if rewritten before git add -A =="
# Structural: the race window (agent rewrites the file between guard and add) cannot be timed
# from outside, so pin the mechanism that closes it.
chk "sync unstages every refused path after git add -A" \
    "$(grep -c 'git reset -q HEAD -- "\$_rp"' "$REPO/scripts/dotfiles-sync.sh")" "1"
_add_ln=$(grep -n 'if git add -A; then _add_ok=1' "$REPO/scripts/dotfiles-sync.sh" | cut -d: -f1)
_rst_ln=$(grep -n 'git reset -q HEAD -- "\$_rp"' "$REPO/scripts/dotfiles-sync.sh" | cut -d: -f1)
_cmt_ln=$(grep -n 'git commit -m "auto-sync:' "$REPO/scripts/dotfiles-sync.sh" | cut -d: -f1)
chk "unstage sits between git add -A and git commit" \
    "$([ "$_add_ln" -lt "$_rst_ln" ] && [ "$_rst_ln" -lt "$_cmt_ln" ] && echo yes)" "yes"

echo "== T17 forward bump of B's Rules version line (the 2026-12-18 CLAUDE.md false positive) =="
# B's 395764d4 changed only the "Rules version" line; A then moved that same line to a newer date.
reset_a; pull host-b
perl -pi -e 's/^Rules version: 2026-12-04\./Rules version: 2026-12-11./' "$B/r1.md"
chk "B's one-line commit pushed" "$(commit_push host-b "r1: rules version from host-b")" "ok"
pull host-a
perl -pi -e 's/^Rules version: 2026-12-11\./Rules version: 2026-12-18./' "$A/r1.md"
chk "A's forward bump commits" "$(sync host-a):$(committed r1.md)" "0:1"
chk "no pause marker" "$([ -f "$MA" ] && echo present || echo absent)" "absent"

echo "== T18 real revert of B's one-line change (old line put back) is still refused =="
reset_a; pull host-b
perl -pi -e 's/^Rules version: 2026-12-04\./Rules version: 2026-12-11./' "$B/r2.md"
chk "B's one-line commit pushed" "$(commit_push host-b "r2: rules version from host-b")" "ok"
pull host-a
perl -pi -e 's/^Rules version: 2026-12-11\./Rules version: 2026-12-04./' "$A/r2.md"
echo "A new rule added on host-a in the same file." >> "$A/r2.md"
chk "sync succeeds" "$(sync host-a)" "0"
chk "r2.md refused (not committed, restored)" "$(committed r2.md):$(clean_vs_head r2.md):$(kind)" "0:yes:revert"
chk "REASONS.txt says the whole file was restored" \
    "$(grep -c 'RESTORED: the WHOLE file' "$(find "$QA" -path '*/r2.md' -exec dirname {} \; | head -1)/REASONS.txt")" "1"

echo "== T19 multi-line change from B fully reverted is still refused =="
reset_a; pull host-b
perl -pi -e 's/^Push only through the safe gate\./Push only through npm run safe-push on the pool./; s/^Never echo a secret value\./Never echo a secret value; name its env var./; s/^Review every change with Sol\./Review every change with Codex Sol at medium./' "$B/r3.md"
chk "B's three-line commit pushed" "$(commit_push host-b "r3: three rules from host-b")" "ok"
pull host-a
base_rules > "$A/r3.md"; echo "A new rule added on host-a in the same file." >> "$A/r3.md"
chk "sync succeeds" "$(sync host-a)" "0"
chk "r3.md refused (not committed, restored)" "$(committed r3.md):$(clean_vs_head r3.md):$(kind)" "0:yes:revert"

echo "== T20 forward edit of B's changed line that also drops B's ADDED lines is still refused =="
reset_a; pull host-b
perl -pi -e 's/^Rules version: 2026-12-04\./Rules version: 2026-12-11./; s/^(Review every change with Sol\.)/$1\nRun the update harness before every release.\nRecord each dev push in the push queue file./' "$B/r4.md"
chk "B's commit pushed" "$(commit_push host-b "r4: version and two new rules from host-b")" "ok"
pull host-a
base_rules | sed 's/^Rules version: 2026-12-04\./Rules version: 2026-12-18./' > "$A/r4.md"
chk "sync succeeds" "$(sync host-a)" "0"
chk "r4.md refused (not committed, restored)" "$(committed r4.md):$(clean_vs_head r4.md):$(kind)" "0:yes:revert"
reset_a

# b_bump <file>: B moves the version line 2026-12-04 -> 2026-12-11 (one line), A pulls it.
b_bump() {
    reset_a; pull host-b
    perl -0pi -e 's/^Rules version: 2026-12-04\./Rules version: 2026-12-11./m' "$B/$1"   # first only
    hgit host-b commit -qam "$1: rules version from host-b" --no-verify && hgit host-b push -q origin main >/dev/null 2>&1
    pull host-a
}
# refused_rules <name> <file>: sync A and expect the file refused and restored.
refused_rules() {
    chk "$1: sync succeeds" "$(sync host-a)" "0"
    chk "$1: $2 refused (not committed, restored)" "$(committed "$2"):$(clean_vs_head "$2"):$(kind)" "0:yes:revert"
    reset_a
}

echo "== T21 the version line moved to an OLDER date than HEAD's (not the pre-B one) is refused =="
b_bump r5.md
perl -pi -e 's/^Rules version: 2026-12-11\./Rules version: 2026-12-10./' "$A/r5.md"
refused_rules T21 r5.md

echo "== T22 the version line bumped AND another line changed is refused =="
b_bump r6.md
perl -pi -e 's/^Rules version: 2026-12-11\./Rules version: 2026-12-18./' "$A/r6.md"
echo "A new rule added on host-a in the same file." >> "$A/r6.md"
refused_rules T22 r6.md

echo "== T23 B bumps the first of two identical lines; A restores it and bumps the second =="
b_bump r7.md
perl -0pi -e 's/^Rules version: 2026-12-11\./Rules version: 2026-12-04./m; s/Rules version: 2026-12-04\.\n\z/Rules version: 2026-12-18.\n/' "$A/r7.md"
chk "T23 fixture: first line restored, second bumped" \
    "$(grep -c '^Rules version: 2026-12-04\.$' "$A/r7.md"):$(grep -c '^Rules version: 2026-12-18\.$' "$A/r7.md")" "1:1"
refused_rules T23 r7.md

echo "== T24 the pre-B line with one extra space between words is refused =="
b_bump r8.md
perl -pi -e 's/^Rules version: 2026-12-11\./Rules version:  2026-12-04./' "$A/r8.md"
refused_rules T24 r8.md

echo "== T25 a failing working-tree diff fails closed (nothing committed) =="
b_bump r9.md
perl -pi -e 's/^Rules version: 2026-12-11\./Rules version: 2026-12-04./' "$A/r9.md"
echo "a's tweak" >> "$A/r9.md"
FAILGIT="$WORK/failgit"; mkdir -p "$FAILGIT"
_realgit=$(command -v git)
cat > "$FAILGIT/git" <<STUB
#!/bin/bash
# Fail only the guard's patch-producing diff; every other git call is real.
if [ "\$1" = diff ] && [[ " \$* " == *" --no-ext-diff -U0 HEAD "* ]]; then echo "fatal: simulated" >&2; exit 128; fi
exec "$_realgit" "\$@"
STUB
chmod +x "$FAILGIT/git"
_head=$(git -C "$A" rev-parse HEAD)
chk "T25: sync exits 12" "$(PATH="$FAILGIT:$PATH" sync host-a)" "12"
chk "T25: HEAD unchanged" "$(git -C "$A" rev-parse HEAD)" "$_head"
reset_a
refused_rules "T25 with git working again" r9.md

echo "== T12 a pre-commit lint refuses a half-finished edit: hold and retry, pause only if it persists =="
# Incident shape: auto-sync staged commands/plan.md mid-edit, lint-skill-contract refused it,
# the author fixed it a minute later, and sync stayed paused until a human removed the marker.
reset_a
HELD_A="$WORK/host-a/.claude/.dotfiles-sync-commit-held"
rm -f "$HELD_A"
mkdir -p "$A/commands"
# The finished edit is the real skill (passes both lints); half-finished = it plus padding past the
# 20,000-char cap, so lint-skill-size refuses it.
done_skill() { cat "$REPO/commands/post-compact-resume.md"; }
big_skill() { done_skill; awk 'BEGIN { for (i = 0; i < 420; i++) print "Resume step " i ": reread the handoff file and continue the task."; }'; }
big_skill > "$A/commands/post-compact-resume.md"
echo "a's edit alongside" >> "$A/notes.txt"
_head=$(git -C "$A" rev-parse HEAD)
chk "refused commit exits 5" "$(sync host-a)" "5"
chk "no pause marker on the first refusal" "$([ -f "$MA" ] && echo present || echo absent)" "absent"
chk "HEAD unchanged" "$(git -C "$A" rev-parse HEAD)" "$_head"
chk "refusal is held for retry" "$([ -s "$HELD_A" ] && echo held)" "held"
chk "the log names the refusing lint" "$(grep -c 'commit refused (lint-skill-size' "$WORK/host-a.log")" "1"
done_skill > "$A/commands/post-compact-resume.md"
chk "once the edit is finished, the next sync commits it" "$(sync host-a):$(committed commands/post-compact-resume.md)" "0:1"
chk "and pushes it" "$(pushed)" "yes"
chk "the hold is cleared" "$([ -f "$HELD_A" ] && echo present || echo absent)" "absent"
chk "no pause marker" "$([ -f "$MA" ] && echo present || echo absent)" "absent"
big_skill > "$A/commands/post-compact-resume.md"
chk "a new refusal is held again" "$(sync host-a):$([ -f "$MA" ] && echo paused || echo none)" "5:none"
echo $(( $(date +%s) - 1900 )) > "$HELD_A"   # refused for longer than the 30-minute grace window
chk "a refusal that persists past the window exits 5" "$(sync host-a)" "5"
chk "and pauses with kind other" "$(kind)" "other"
chk "the pause reason names the refusing lint" "$(reason | grep -c 'lint-skill-size')" "1"
done_skill > "$A/commands/post-compact-resume.md"; reset_a; rm -f "$HELD_A"

echo "== T13 a secret refusal pauses at once on the FIRST verdict, even if a rescan comes back clean =="
# Shape: another git process removes the offending blob between two scans, so a second scan of
# the index is clean. The stub scanner reports a hit on its first --staged call and clean after.
reset_a
SCAN_N="$WORK/scan-calls"; rm -f "$SCAN_N"
cp "$A/scripts/secret-scan.sh" "$WORK/secret-scan.real"
# skip-worktree keeps the stub out of `git add -A` and out of the revert guard's view.
git -C "$A" update-index --skip-worktree scripts/secret-scan.sh
FIX_SECRET="FIXTURE-MATCHED-$(printf 'TEXT')-7731"
cat > "$A/scripts/secret-scan.sh" <<STUB
#!/bin/bash
[ "\$1" = --staged ] || exit 0
n=\$(( \$(cat "$SCAN_N" 2>/dev/null || echo 0) + 1 )); echo "\$n" > "$SCAN_N"
if [ "\$n" -eq 1 ]; then
    { echo "BLOCKED: secret detected. Aborting."; echo "notes.txt:1:token=$FIX_SECRET"; } >&2
    exit 2
fi
exit 0
STUB
echo "a's edit for T13" >> "$A/notes.txt"
_head=$(git -C "$A" rev-parse HEAD)
chk "secret refusal exits 2" "$(sync host-a)" "2"
chk "and pauses at once with kind secret" "$(kind)" "secret"
chk "nothing was committed" "$(git -C "$A" rev-parse HEAD)" "$_head"
chk "no retry hold was started" "$([ -f "$HELD_A" ] && echo present || echo absent)" "absent"

echo "== T14 refusal output never carries the scanner's matched text =="
chk "the sync log has no matched text" "$(grep -c "$FIX_SECRET" "$WORK/host-a.log")" "0"
chk "the pause marker has no matched text" "$(cat "$MA" 2>/dev/null | grep -c "$FIX_SECRET")" "0"
# The same holds when the refusal reaches the commit itself (pre-scan clean, hook scanner hits).
reset_a; echo 0 > "$SCAN_N"
perl -0pi -e 's/-eq 1 \]/-eq 2 ]/' "$A/scripts/secret-scan.sh"
chk "a secret caught only by the hook's scanner exits 2" "$(sync host-a)" "2"
chk "and pauses at once with kind secret (no 30-minute retry)" "$(kind):$([ -f "$HELD_A" ] && echo held || echo none)" "secret:none"
chk "that log has no matched text either" "$(grep -c "$FIX_SECRET" "$WORK/host-a.log")" "0"
reset_a; echo 0 > "$SCAN_N"
env HOME="$WORK/host-a" FAKE_HOST=host-a PATH="$SHIM:$PATH" \
    bash -x "$A/scripts/dotfiles-sync.sh" > "$WORK/host-a.xlog" 2>&1
chk "under bash -x the commit output (matched text) is never traced" "$(grep -c "$FIX_SECRET" "$WORK/host-a.xlog")" "0"
chk "and that run still paused as secret" "$(kind)" "secret"
chk "no commit-output temp file is left behind" \
    "$(find "${TMPDIR:-/tmp}" -maxdepth 1 -name 'dotfiles-commit.*' -newer "$SCAN_N" 2>/dev/null | wc -l | tr -d ' ')" "0"
cp "$WORK/secret-scan.real" "$A/scripts/secret-scan.sh"
git -C "$A" update-index --no-skip-worktree scripts/secret-scan.sh; git -C "$A" checkout -q HEAD -- notes.txt
reset_a; rm -f "$HELD_A"

echo "== T15 a hold value with a leading zero is read as base 10 =="
big_skill > "$A/commands/post-compact-resume.md"
echo 08 > "$HELD_A"   # digit-only, valid, and octal-invalid; an epoch of 8 is far past the grace window
chk "a refusal with hold 08 exits 5 and pauses" "$(sync host-a):$(kind)" "5:other"
chk "with no arithmetic error in the log" "$(grep -c 'value too great for base' "$WORK/host-a.log")" "0"
reset_a
echo "$(date +%s)" > "$HELD_A"; _hv=$(cat "$HELD_A"); chmod 000 "$HELD_A"
chk "an unreadable hold pauses instead of retrying forever" "$(sync host-a):$(kind)" "5:other"
chk "with a plain message" "$(grep -c 'retry hold file cannot be read' "$WORK/host-a.log")" "1"
chmod 600 "$HELD_A"
chk "and keeps its original start" "$(cat "$HELD_A")" "$_hv"

echo "== T16 an empty hold that cannot be written pauses instead of restarting the clock =="
reset_a; rm -f "$HELD_A"
: > "$HELD_A"; chmod 400 "$HELD_A"
chk "a read-only empty hold pauses" "$(sync host-a):$(kind)" "5:other"
chk "with a plain message" "$(grep -c 'retry hold file cannot be written' "$WORK/host-a.log")" "1"
chmod 600 "$HELD_A"
done_skill > "$A/commands/post-compact-resume.md"; reset_a; rm -f "$HELD_A"

echo
echo "---- $PASS passed, $FAIL failed ----"
[ "$FAIL" -eq 0 ] || exit 1
exit 0
