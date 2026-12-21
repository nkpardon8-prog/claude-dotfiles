#!/bin/bash
# test-lint-skill-size.sh - fixture-based test for lint-skill-size.sh.
# Uses a throwaway git repo masquerading as $HOME/.claude-dotfiles via a
# HOME override, so no fixture ever touches the real repo.
# bash 3.2 compatible.

set -u
# Resolved from THIS FILE's location, not from $HOME (2026-08-04). The $HOME form made this
# harness rc=127 on a CI runner - HOME=/home/runner there and the checkout lives under
# /home/runner/work/..., so `cp` could not find the lint and all ten cases failed with 127.
# It was enrolled in CI while still hard-coding a developer-machine path, so the job it was
# added to had never once actually exercised it: the harness written to prove a guard was
# itself unreachable. Same pattern as the sibling test-secret-scan.sh.
_TLS_REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
LINT="$_TLS_REPO/scripts/lint-commands/lint-skill-size.sh"
[ -f "$LINT" ] || { echo "FATAL: lint not found at $LINT (repo root resolved to $_TLS_REPO)" >&2; exit 2; }
TMP=$(mktemp -d "${TMPDIR:-/tmp}/lint-size-test.XXXXXX")
trap 'rm -rf "$TMP"' EXIT

FAKE_HOME="$TMP/home"
ROOT="$FAKE_HOME/.claude-dotfiles"
mkdir -p "$ROOT/commands"

# THE COPY MUST LIVE INSIDE THE FIXTURE TREE (2026-08-03). The lint derives its ROOT from
# BASH_SOURCE - "a copy lints itself", by its own design - NOT from $HOME. The previous
# version copied it to $TMP/lint.sh and overrode HOME, so ROOT resolved to an unrelated
# ancestor of $TMP that holds no commands/: the lint matched no files and exited 0, and
# FOUR of the six cases below passed vacuously while asserting rc=1 behaviour that was
# never exercised. MEASURED: ROOT resolved to /private/var/folders/mc while the fixtures
# sat under $TMP/home/.claude-dotfiles.
#
# Placing the copy at its real relative position makes BASH_SOURCE resolve to the fixture
# tree, which is the only way these cases test anything. LINT_COPY is used everywhere
# below; $HOME is still overridden so nothing can reach the developer's real repo.
mkdir -p "$ROOT/scripts/lint-commands"
LINT_COPY="$ROOT/scripts/lint-commands/lint-skill-size.sh"
cp "$LINT" "$LINT_COPY"
# Kept so an accidental use of the old path fails loudly instead of silently linting nothing.
printf '#!/bin/bash\necho "test bug: invoke \$LINT_COPY, not this stub" >&2\nexit 99\n' > "$TMP/lint.sh"

pass=0; fail=0
check() { # check <desc> <expected-rc> <actual-rc>
    if [ "$2" = "$3" ]; then pass=$((pass+1)); else
        echo "FAIL: $1 (expected rc=$2 got rc=$3)" >&2; fail=$((fail+1)); fi
}

mk() { python3 -c "
import sys
n=int(sys.argv[2]); marker=sys.argv[3]=='1'; pos=int(sys.argv[4])
s='x'*pos + ('<!-- CONTRACT-CORE-END -->\n' if marker else '')
s += 'y'*max(0, n-len(s))
open(sys.argv[1],'w').write(s[:n] if not marker else s)
" "$1" "$2" "$3" "$4"; }

# ALL FIVE guarded files must exist in the fixture. Until 2026-08-04 only three were created,
# and every --all case below passed while commands/codex-review.md and commands/implement.md
# were ABSENT - the lint simply skipped the rules it could not reach. The new guarded-file
# check in the lint caught this fixture, which is the point: a fixture missing two of the five
# targets was quietly proving less than its case names claimed.
mk "$ROOT/commands/codex-review.md" 5000 1 1000
mk "$ROOT/commands/implement.md"    5000 1 1000
# The three mission reference files are guarded too (mission rework, 2026-11-11): whole-file caps
# plus the 77 KB aggregate. Small and valid here; the cap cases at the end resize them.
mkdir -p "$ROOT/docs/mission"
mk "$ROOT/docs/mission/wake.md"         5000 0 0
mk "$ROOT/docs/mission/reference.md"    5000 0 0
mk "$ROOT/docs/mission/planted-bugs.md" 1000 0 0

# mk_starter <name> [pad-chars] - a valid starter + steps file pair, the starter padded on request.
mkdir -p "$ROOT/command-steps"
mk_starter() {
    python3 -c "
import sys
root,name,pad=sys.argv[1],sys.argv[2],int(sys.argv[3])
end='<!-- END-OF-COMMAND-STEPS %s -->' % name
open(root+'/commands/%s.md' % name,'w').write('\$ARGUMENTS\n\$HOME/.claude-dotfiles/command-steps/%s.md\n%s\n' % (name,end)+'y'*pad)
open(root+'/command-steps/%s.md' % name,'w').write('steps\n'+end+'\n')
" "$ROOT" "$1" "${2:-0}"; }

# Fixture 1: an over-long starter -> FAIL
mk_starter post-compact-resume 2000
mk "$ROOT/commands/mission.md" 30000 1 1000
mk_starter pre-compact
rc=$(HOME="$FAKE_HOME" bash "$LINT_COPY" --all >/dev/null 2>&1; echo $?)
check "oversize starter fails" 1 "$rc"

# Fixture 2: everything within limits -> PASS
mk_starter post-compact-resume
rc=$(HOME="$FAKE_HOME" bash "$LINT_COPY" --all >/dev/null 2>&1; echo $?)
check "all-good passes" 0 "$rc"

# Fixture 3: marker too deep -> FAIL
mk "$ROOT/commands/mission.md" 30000 1 19800
rc=$(HOME="$FAKE_HOME" bash "$LINT_COPY" --all >/dev/null 2>&1; echo $?)
check "marker beyond 19500 fails" 1 "$rc"

# Fixture 4: marker missing entirely -> FAIL
mk "$ROOT/commands/mission.md" 30000 0 0
rc=$(HOME="$FAKE_HOME" bash "$LINT_COPY" --all >/dev/null 2>&1; echo $?)
check "missing marker fails" 1 "$rc"

# Fixture 5: --staged mode ignores unstaged violations (empty staged set)
mk_starter post-compact-resume 5000
mk "$ROOT/commands/mission.md" 30000 1 1000
git -C "$ROOT" init -q 2>/dev/null
# --staged is run WITH CWD INSIDE THE FIXTURE REPO. The lint reads the index via GITROOT
# (`git rev-parse --show-toplevel` of the CALLER's cwd), by deliberate design so a hook
# running in a linked worktree queries that worktree's index. Invoking it from the harness's
# own cwd therefore queried the DEVELOPER'S REAL repo index, where nothing oversized is
# staged - so "staged oversize fails" asserted rc=1 against a scan of the wrong repository
# and stayed green regardless of the fixture. Same class as the ROOT defect above: the guard
# could not reach its target and reported success.
rc=$(cd "$ROOT" && HOME="$FAKE_HOME" bash "$LINT_COPY" --staged >/dev/null 2>&1; echo $?)
check "staged mode with nothing staged passes" 0 "$rc"

# Fixture 6: --staged mode catches a staged violation
git -C "$ROOT" add commands/post-compact-resume.md command-steps/post-compact-resume.md 2>/dev/null
_sout=$(cd "$ROOT" && HOME="$FAKE_HOME" bash "$LINT_COPY" --staged 2>&1 >/dev/null); rc=$?
check "staged oversize fails, for its size" "1:1" "$rc:$(printf '%s\n' "$_sout" | grep -c 'starter limit')"

# Fixture 7 (P4): the lint must FAIL CLOSED when ROOT does not resolve to a command tree.
# Run from outside its own tree, ROOT lands on an unrelated ancestor with no commands/, the
# file loop matches nothing and the old code exited 0 - a clean bill of health for a tree it
# never scanned. That defect is also what made fixtures 1-4 above vacuous for months.
cp "$LINT" "$TMP/orphan-lint.sh"
rc=$(HOME="$FAKE_HOME" bash "$TMP/orphan-lint.sh" --all >/dev/null 2>&1; echo $?)
check "lint fails closed when ROOT has no commands/" 1 "$rc"

# --- guard-integrity (2026-08-03, part 3). Three MEASURED fail-open paths in this lint,
# all the same class: it reported success having measured nothing.

# #190: an unknown argument was silently accepted (rc=0, linted nothing). The sibling
# lint-skill-contract.sh already exited 2 here; this one did not.
rc=$(HOME="$FAKE_HOME" bash "$LINT_COPY" --bogus >/dev/null 2>&1; echo $?)
check "unknown argument is refused, not silently accepted" 2 "$rc"

# #190b / #201 (round-5 review): the ROOT guard proved commands/ EXISTED but not that any
# guarded file did, so a tree with the directory present and the files renamed returned rc=0
# from --all having measured nothing. CI runs exactly --all, so renaming commands/mission.md
# would have switched the marker rule off and stayed green.
# ASSERTS THE REASON, NOT JUST THE RC. First draft of this case checked `rc == 1` and was
# VACUOUS: with the guarded-file check deleted the lint still exited 1 by another route, so
# the case stayed green under mutation and proved nothing. Keying on the specific message
# makes it discriminate - mutation-verified in BOTH directions.
# RESET ALL FIVE guarded files to a PASSING state first, and assert that baseline, before
# changing the one thing under test. Earlier fixtures deliberately leave files broken (oversize
# post-compact-resume, a too-deep marker in pre-compact), and those persist - so without this
# reset `--all` exits 1 for an unrelated reason and NO later case can discriminate. This is the
# second time that masking silently produced a vacuous case here; the baseline assertion below
# is what makes it impossible a third time, because a dirty fixture now fails loudly and
# immediately rather than quietly propping up the case that follows.
mk_starter post-compact-resume; mk_starter pre-compact
for _g in mission codex-review implement; do
    mk "$ROOT/commands/$_g.md" 5000 1 1000
done
_base=$(HOME="$FAKE_HOME" bash "$LINT_COPY" --all >/dev/null 2>&1; echo $?)
check "fixture baseline is CLEAN before the renamed-target case (else it cannot discriminate)" 0 "$_base"

mv "$ROOT/commands/mission.md" "$ROOT/commands/mission-renamed.md"
_out=$(HOME="$FAKE_HOME" bash "$LINT_COPY" --all 2>&1 >/dev/null)
_rc=$(HOME="$FAKE_HOME" bash "$LINT_COPY" --all >/dev/null 2>&1; echo $?)
# BOTH the reason AND a non-zero exit. Message-only was itself a vacuous assertion: deleting
# the `exit 1` left the lint printing its complaint and then PASSING, and this case stayed
# green (round-7 review, reproduced). A guard that reports a violation and exits 0 is not a
# guard. rc-only is equally weak here - rc=1 is reachable by other routes - so assert the pair.
check "a RENAMED guarded file fails FOR THAT REASON and EXITS NON-ZERO" \
      "reason=1 rc=nonzero" \
      "reason=$(printf '%s' "$_out" | grep -c 'guarded file(s) absent.*commands/mission\.md') rc=$([ "$_rc" -ne 0 ] && echo nonzero || echo zero)"
mv "$ROOT/commands/mission-renamed.md" "$ROOT/commands/mission.md"

# The same guard must NOT fire in --staged, which reads the index via GITROOT and never
# consults $ROOT. Firing there failed runs for a path they do not use, and forced the
# secret-scan fixture to mkdir an EMPTY commands/ to get past it - passing by having nothing
# to lint, the very masquerade this part exists to remove.
_ns="$TMP/nostaged"; mkdir -p "$_ns"
( cd "$_ns" && git init -q . && git config user.email t@t && git config user.name t ) >/dev/null 2>&1
cp "$LINT" "$_ns/lint.sh"
rc=$( cd "$_ns" && HOME="$FAKE_HOME" bash "$_ns/lint.sh" --staged >/dev/null 2>&1; echo $? )
check "--staged does NOT fail for a missing ROOT/commands (guard is --all scoped)" 0 "$rc"

# #101/#102: a PER-FILE measurement failure (unreadable/undecodable) left `n` empty, so
# `[ "$n" -gt 20000 ]` errored with "integer expression expected" and the lint exited 0.
# The preflight only covers a MISSING python3, not a file it cannot read.
mk_starter post-compact-resume 5000
mk "$ROOT/commands/mission.md" 30000 1 1000
chmod 000 "$ROOT/commands/post-compact-resume.md"
if [ "$(id -u)" -eq 0 ]; then
    # NOT `check 1 1`. That asserted a tautology and still incremented the pass counter, so a
    # root container reported "N passed" while one case had not been exercised at all - it
    # inflated the very number this mission cites as its proof. A skip is now visible and
    # counted as a skip.
    printf '  SKIP: an unmeasurable guarded file fails closed (running as root; chmod 000 has no effect)\n'
else
    rc=$(HOME="$FAKE_HOME" bash "$LINT_COPY" --all >/dev/null 2>&1; echo $?)
    check "an unmeasurable guarded file fails closed (Rule 1 / chars_of)" 1 "$rc"
fi
chmod 644 "$ROOT/commands/post-compact-resume.md"

# Rule 2's TWIN, which no test covered until 2026-08-04. The round-5 reviewer mutation-proved
# the gap: reverting marker_pos's `|| echo -2` AND its -2 branch left this harness at 10/0, so
# half the per-file fail-closed fix could regress silently while Rule 1's half stayed guarded.
# mission.md is a marker-rule file, so an unreadable one exercises marker_pos, not chars_of.
if [ "$(id -u)" -eq 0 ]; then
    printf '  SKIP: an unmeasurable MARKER file fails closed (running as root)\n'
else
    # TWO things make this case discriminate, both learned the hard way here:
    #  1. post-compact-resume.md is restored to a PASSING size first. The Rule-1 case above
    #     leaves it at 25000 chars (over the 20000 ceiling) and never shrinks it, so every
    #     later --all run exits 1 for THAT reason - a first draft of this case asserted rc=1
    #     and passed under every mutation, proving nothing.
    #  2. It asserts the specific stderr MESSAGE, not the rc. rc=1 is reachable by many
    #     routes; only this message means "the marker rule could not measure its file".
    mk_starter post-compact-resume
    chmod 000 "$ROOT/commands/mission.md"
    _mout=$(HOME="$FAKE_HOME" bash "$LINT_COPY" --all 2>&1 >/dev/null)
    _mrc=$(HOME="$FAKE_HOME" bash "$LINT_COPY" --all >/dev/null 2>&1; echo $?)
    chmod 644 "$ROOT/commands/mission.md"
    # Reason AND exit code, for the same reason as the renamed-target case above: removing
    # `fail=1` leaves the message printed and the lint passing.
    check "an unmeasurable MARKER file fails closed (Rule 2 / marker_pos)" \
          "reason=1 rc=nonzero" \
          "reason=$(printf '%s' "$_mout" | grep -c 'commands/mission\.md could not be measured') rc=$([ "$_mrc" -ne 0 ] && echo nonzero || echo zero)"
fi

# #100: in --staged the content is read THROUGH a staging tempdir, and `|| return 0` made an
# unusable TMPDIR indistinguishable from "nothing staged" - so a broken mktemp cleared an
# OVERSIZE STAGED FILE. The dir is now created eagerly in the MAIN shell: created lazily
# inside resolve_content, the exit ran in a command substitution's subshell and was swallowed.
MKBIN="$TMP/mkbin"; mkdir -p "$MKBIN"
printf '#!/bin/sh\nexit 1\n' > "$MKBIN/mktemp"; chmod +x "$MKBIN/mktemp"
mk_starter post-compact-resume 5000
git -C "$ROOT" add commands/post-compact-resume.md 2>/dev/null
rc=$(cd "$ROOT" && HOME="$FAKE_HOME" PATH="$MKBIN:$PATH" bash "$LINT_COPY" --staged >/dev/null 2>&1; echo $?)
check "an unusable staging tempdir fails closed, not 'nothing staged'" 3 "$rc"

# #202 (2026-08-17, mission part 5 verification lane): Rule 2's target list was a HARDCODED
# four-file loop, so a command file that ADOPTS the contract-core marker was never measured.
# Found live: commands/outreach.md carries the marker and sat unguarded at 19427 chars, 73
# from the threshold, with nothing that would ever have caught it crossing. The marker is the
# thing that makes a file's core survive compaction, so carrying one IS the enrollment signal
# - the guarded set must be DERIVED from it, not maintained by hand in a second place.
# Baseline first (same discipline as the renamed-target case): earlier fixtures leave files
# broken, and without a reset --all exits 1 for an unrelated reason and this case cannot
# discriminate.
mk_starter post-compact-resume; mk_starter pre-compact
for _g in mission codex-review implement; do
    mk "$ROOT/commands/$_g.md" 5000 1 1000
done
rm -f "$ROOT/commands/adopter.md"
_base2=$(HOME="$FAKE_HOME" bash "$LINT_COPY" --all >/dev/null 2>&1; echo $?)
check "fixture baseline is CLEAN before the marker-adopter case (else it cannot discriminate)" 0 "$_base2"

# A NEW file, in no hardcoded list, that carries the marker beyond 19500.
mk "$ROOT/commands/adopter.md" 30000 1 19800
_aout=$(HOME="$FAKE_HOME" bash "$LINT_COPY" --all 2>&1 >/dev/null)
_arc=$(HOME="$FAKE_HOME" bash "$LINT_COPY" --all >/dev/null 2>&1; echo $?)
# Reason AND rc, so deleting `fail=1` cannot leave this green.
check "a marker-carrying file outside the hardcoded list is GUARDED (Rule 2 derived set)" \
      "reason=1 rc=nonzero" \
      "reason=$(printf '%s' "$_aout" | grep -c 'commands/adopter\.md contract-core marker') rc=$([ "$_arc" -ne 0 ] && echo nonzero || echo zero)"

# The derived set must not WEAKEN the hand-maintained one: a guarded file that LOSES its
# marker must still fail. A purely derived set would silently drop it from the guard, which
# is the same fail-open shape one level in.
rm -f "$ROOT/commands/adopter.md"
mk "$ROOT/commands/mission.md" 30000 0 0
_lout=$(HOME="$FAKE_HOME" bash "$LINT_COPY" --all 2>&1 >/dev/null)
check "a hardcoded-list file that LOSES its marker still fails (derived set is a union, not a replacement)" \
      "1" "$(printf '%s' "$_lout" | grep -c "commands/mission\.md lacks the")"
mk "$ROOT/commands/mission.md" 5000 1 1000


# --- Test 13 (mission rework, 2026-11-11): whole-file caps for the four mission files and their
# 77 KB aggregate. The plan's size budget is only real if it is a lint failure: 40 KB holds only if
# rationale is deleted rather than moved, and a cap nobody enforces drifts back to 178 KB.
# Each case asserts the REASON and a non-zero exit, from a CLEAN baseline.
_reset_mission() {
    mk_starter post-compact-resume; mk_starter pre-compact
    for _g in mission codex-review implement; do mk "$ROOT/commands/$_g.md" 5000 1 1000; done
    mk "$ROOT/docs/mission/wake.md" 5000 0 0
    mk "$ROOT/docs/mission/reference.md" 5000 0 0
    mk "$ROOT/docs/mission/planted-bugs.md" 1000 0 0
}
_cap_case() { # _cap_case <desc> <grep-pattern>
    local out rc
    out=$(HOME="$FAKE_HOME" bash "$LINT_COPY" --all 2>&1 >/dev/null)
    rc=$(HOME="$FAKE_HOME" bash "$LINT_COPY" --all >/dev/null 2>&1; echo $?)
    check "$1" "reason=1 rc=nonzero" \
          "reason=$(printf '%s' "$out" | grep -c -- "$2" | tr -d ' ' | sed 's/^[2-9].*/1/') rc=$([ "$rc" -ne 0 ] && echo nonzero || echo zero)"
}
_reset_mission
_b3=$(HOME="$FAKE_HOME" bash "$LINT_COPY" --all >/dev/null 2>&1; echo $?)
check "fixture baseline is CLEAN before the mission cap cases" 0 "$_b3"

# Each file just over its cap fails for that reason; the same file AT its cap passes.
mk "$ROOT/commands/mission.md" 40961 1 1000
_cap_case "mission.md over its 40960-byte cap fails" "commands/mission.md is 40961 bytes"
mk "$ROOT/commands/mission.md" 40960 1 1000
rc=$(HOME="$FAKE_HOME" bash "$LINT_COPY" --all >/dev/null 2>&1; echo $?)
check "mission.md exactly at its cap passes" 0 "$rc"
_reset_mission
mk "$ROOT/docs/mission/wake.md" 15361 0 0
_cap_case "wake.md over its 15360-byte cap fails" "docs/mission/wake.md is 15361 bytes"
_reset_mission
mk "$ROOT/docs/mission/reference.md" 20481 0 0
_cap_case "reference.md over its 20480-byte cap fails" "docs/mission/reference.md is 20481 bytes"
_reset_mission
mk "$ROOT/docs/mission/planted-bugs.md" 2049 0 0
_cap_case "planted-bugs.md over its 2048-byte cap fails" "docs/mission/planted-bugs.md is 2049 bytes"

# Aggregate: the four together over 77 KB (78848 bytes) fail with the aggregate reason.
_reset_mission
mk "$ROOT/commands/mission.md" 45000 1 1000
mk "$ROOT/docs/mission/wake.md" 15000 0 0
mk "$ROOT/docs/mission/reference.md" 20000 0 0
_cap_case "the four mission files over the 77 KB aggregate fail" "mission files total 81000 bytes"

# A missing reference file is an unenforced cap, not a satisfied one.
_reset_mission
rm -f "$ROOT/docs/mission/reference.md"
_cap_case "a missing mission reference file fails closed" "guarded file(s) absent.*docs/mission/reference\.md"
_reset_mission

# --- short starters: each way a pair can break, from a clean baseline.
_starter_case() { # _starter_case <desc> <reason-pattern>
    local out rc
    out=$(HOME="$FAKE_HOME" bash "$LINT_COPY" --all 2>&1 >/dev/null); rc=$?
    check "$1" "reason=1 rc=nonzero" \
          "reason=$(printf '%s\n' "$out" | grep -c -- "$2" | tr -d ' ') rc=$([ "$rc" -ne 0 ] && echo nonzero || echo zero)"
    mk_starter pre-compact
}
mk_starter pre-compact; printf 'steps cut off\n' > "$ROOT/command-steps/pre-compact.md"
_starter_case "a truncated steps file fails" "last line of command-steps/pre-compact.md"
printf '\nawk $1\n' >> "$ROOT/commands/pre-compact.md"
_starter_case "a positional token in a starter fails" "has a positional"
printf 'no pointer\n' > "$ROOT/commands/pre-compact.md"
_starter_case "a starter without the steps path fails" "lacks: \$HOME/.claude-dotfiles/command-steps/pre-compact.md"
rm -f "$ROOT/command-steps/pre-compact.md"
_starter_case "a missing steps file fails" "guarded file(s) absent.*command-steps/pre-compact.md"
git -C "$ROOT" add -A >/dev/null 2>&1; git -C "$ROOT" -c user.email=t@t -c user.name=t commit -qm base
printf 'steps cut off\n' > "$ROOT/command-steps/pre-compact.md"; git -C "$ROOT" add command-steps/pre-compact.md
rc=$(cd "$ROOT" && HOME="$FAKE_HOME" bash "$LINT_COPY" --staged >/dev/null 2>&1; echo $?)
check "--staged catches a broken steps file when only it is staged" 1 "$rc"

echo "test-lint-skill-size: $pass passed, $fail failed"
exit $([ $fail -eq 0 ] && echo 0 || echo 1)
