#!/bin/bash
# Auto-sync claude dotfiles to GitHub.
# Called by PostToolUse hook when files in ~/.claude-dotfiles/ are modified.
#
# Defense in depth:
#   - Local git pre-commit hook blocks staged secrets (see install-git-hooks.sh)
#   - This script blocks pre-push via secret-scan.sh
#   - Native git pre-push hook also blocks (belt-and-suspenders for manual `git push`)
#   - GitHub Actions runs the same scan on the server side
#   - SessionStart scans ~/.config/claude/credentials.md (warn-only)
# Every scanner layer shares the same regex from scripts/secret-scan.sh (no count here - see
# the note in that file: the numeral drifted three times). A separate control, .gitignore,
# does NOT use the regex and is frequently MUTUALLY EXCLUSIVE with it: an ignored path is
# invisible to `--working`, and for opaque-value files (.envrc) it is the only control that can
# work. Full division of responsibility: docs/SECURITY-secret-chain.md.

# PAUSE GUARD: an out-of-repo marker silences auto-sync entirely (used while agents batch-edit
# the dotfiles machinery, or while pushes are held). Out-of-repo so `git add -A` can never stage it.
_MARKER="$HOME/.claude/.dotfiles-sync-paused"
[ -f "$_MARKER" ] && exit 0

# SINGLE-FLIGHT: every tool call in every window fires this hook, and the pre-commit hook can run
# a multi-minute test suite, so overlapping runs once stacked 60 deep (load 300+, 2026-10-15).
# A run that finds another in flight exits; the next tool call after it finishes syncs the rest.
# A lock whose pid is dead is taken over, so a killed run cannot wedge sync.
_SYNC_LOCK="$HOME/.claude/.dotfiles-sync.lock"
if ! ( set -o noclobber; echo $$ > "$_SYNC_LOCK" ) 2>/dev/null; then
  kill -0 "$(cat "$_SYNC_LOCK" 2>/dev/null)" 2>/dev/null && exit 0
  /bin/rm -f "$_SYNC_LOCK"
  ( set -o noclobber; echo $$ > "$_SYNC_LOCK" ) 2>/dev/null || exit 0
fi
trap '/bin/rm -f "$_SYNC_LOCK"' EXIT

set -o pipefail
# EXPORTED: the push classifier below reads English git stderr, and an unexported
# LC_ALL does not reach the git child (clean-shell probed).
export LC_ALL=C

# _pause <reason> - record a durable, human-readable reason for a held or blocked sync.
# This script runs from an `async: true` PostToolUse hook, so its stderr AND its exit
# status reach nobody. The marker is the only channel that survives; SessionStart and
# UserPromptSubmit both surface it. Marker presence also halts further auto-sync (above),
# which is deliberate - a blocked sync must stop stacking commits on a poisoned HEAD.
# Consequence, accepted: a transient network failure holds sync until a human clears it.
# The alternative was `|| true`, which lost the failure entirely.
# _pause <reason> [kind]   kind: secret | unproven | revert | other   (default: other)
#   secret   - a secret was DETECTED (scanner exit 2); rotate the credential before clearing.
#              NOT used for scan FAILURES - those are `unproven` (round-8 fix). Saying
#              "or could not be ruled out" here is what let rc=3 be filed as `secret`.
#   unproven - the gate could not PROVE the pushed range clean (scanner/TMPDIR/range failure)
#   revert   - the revert guard kept a file out of the commit (it would undo another host's work)
#   other    - routine failure (network, unresolved target); fix the cause and retry
# `kind` is a machine field on purpose. The reader must NOT infer severity by grepping the
# prose - the reason text routinely contains the word "secret" for entirely benign reasons
# (this repo's own work is named "secret-chain"), and mis-reporting a routine pause as a
# credential leak trains people to ignore the one message that matters.
_pause() {
    # Redact any userinfo in a URL before it reaches disk: git's stderr can echo a remote
    # URL, and a remote URL can embed a token. Redacting at the choke point means no caller
    # can leak one into the marker by accident. Also collapse to a single line.
    _reason=$(printf '%s' "$1" | tr '\n' ' ' | sed -e 's#://[^/@[:space:]]*@#://REDACTED@#g' | cut -c1-300)
    _kind="${2:-other}"
    # NEVER DOWNGRADE a recorded leak, and do it ATOMICALLY. Both writers used to overwrite
    # unconditionally, so a routine later failure (network down, installer missing) replaced an
    # existing `kind: secret` with `kind: other` - and because both readers route on that field,
    # the guidance silently flipped from "rotate the credential, then clear" to "just clear it".
    # A check-then-write does not fix it either: this script runs from an `async: true`
    # PostToolUse hook, so two jobs can interleave between the test and the truncate (round-6
    # finding, two reviewers). `set -C` makes the redirect an O_EXCL create, so a non-secret
    # pause can NEVER clobber an existing marker - first pause wins, no window.
    if [ "$_kind" != secret ]; then
        if ( set -C; printf 'kind: %s\nreason: %s\nset_at: %s\nset_by: dotfiles-sync\nclear_with: rm %s\n' \
                "$_kind" "$_reason" "$(date '+%Y-%m-%d %H:%M:%S')" "$_MARKER" > "$_MARKER" ) 2>/dev/null; then
            return 0
        fi
        echo "dotfiles-sync: $_reason (a pause marker is already present and was left intact)" >&2
        return 0
    fi
    # kind=secret is the ONLY upgrade allowed to overwrite: a confirmed leak must replace any
    # lesser record, and losing that record is far worse than losing a routine one.
    if ! printf 'kind: %s\nreason: %s\nset_at: %s\nset_by: dotfiles-sync\nclear_with: rm %s\n' \
            "$_kind" "$_reason" "$(date '+%Y-%m-%d %H:%M:%S')" "$_MARKER" > "$_MARKER" 2>/dev/null; then
        echo "dotfiles-sync: CRITICAL - could not write the pause marker at $_MARKER (reason: $_reason). This failure now has NO visible channel." >&2
    fi
}

DOTFILES_DIR="$HOME/.claude-dotfiles"
cd "$DOTFILES_DIR" || exit 0
# Commit-refusal hold (see "COMMIT REFUSALS" below): first-refusal epoch, out of the repo.
_HELD="$HOME/.claude/.dotfiles-sync-commit-held"
# Earlier versions captured commit output (which can carry secret-scan hit lines) in temp files
# named dotfiles-commit.XXXXXX; an interrupted run could leave one. Nothing creates them now.
# Only mktemp's own shape is removed: a plain file of ours, mode 600, six alphanumerics. A user's
# dotfiles-commit.backup (normal mode) survives.
find "${TMPDIR:-/tmp}" -maxdepth 1 -type f -user "$(id -u)" -perm 600 \
    -name 'dotfiles-commit.[A-Za-z0-9][A-Za-z0-9][A-Za-z0-9][A-Za-z0-9][A-Za-z0-9][A-Za-z0-9]' \
    -exec /bin/rm -f {} + 2>/dev/null
_COMMIT_GRACE_S=1800

# SELF-HEALING HOOK INSTALL. .git/hooks/ is untracked, so a `git pull` that brings in a
# fixed install-git-hooks.sh leaves the ALREADY-GENERATED hooks untouched - a clone would
# keep an outdated, possibly fail-open, pre-push indefinitely with no signal. Compare the
# stamped fingerprint against the current generator and reinstall when they disagree.
_installer="$DOTFILES_DIR/scripts/install-git-hooks.sh"
_stamp="$DOTFILES_DIR/.git/hooks/.secret-chain-version"
if [ ! -r "$_installer" ]; then
    # FAIL CLOSED. Skipping the check because the installer is missing is backwards: that is
    # the state in which the local hooks are most likely stale or absent entirely.
    echo "dotfiles-sync: installer missing or unreadable at $_installer - cannot verify the local secret gate." >&2
    _pause "install-git-hooks.sh missing or unreadable - local secret gate unverifiable"
    exit 9
fi
if [ -r "$_installer" ]; then
    _want=$(shasum "$_installer" 2>/dev/null | awk '{print $1}')
    _have=$(cat "$_stamp" 2>/dev/null)
    if [ -z "$_want" ]; then
        # Cannot compute the fingerprint, so cannot tell whether the installed hooks are
        # the current ones. Silently skipping here would let a stale fail-open hook survive
        # exactly when the check that exists to catch it stopped working.
        echo "dotfiles-sync: could not fingerprint $_installer - cannot verify the local secret gate." >&2
        _pause "could not verify the installed git hooks are current"
        exit 8
    fi
    if [ "$_want" != "$_have" ]; then
        if bash "$_installer" >/dev/null 2>&1; then
            echo "(dotfiles-sync: git hooks were stale - reinstalled from $_installer)" >&2
        else
            echo "dotfiles-sync: FAILED to refresh the git hooks - the local secret gate may be stale or absent." >&2
            _pause "git hook reinstall failed - the local secret gate may be stale"
            exit 7
        fi
    fi
fi

# Bail only when there is genuinely nothing to do. A clean tree does NOT mean nothing is
# pending: a previously blocked or failed push leaves commits sitting locally, and exiting
# here would strand them forever once the pause was cleared.
if git diff --quiet HEAD 2>/dev/null && git diff --cached --quiet 2>/dev/null && [ -z "$(git ls-files --others --exclude-standard)" ]; then
    /bin/rm -f "$_HELD"   # the refused edit was committed some other way; a later refusal starts fresh
    if _ahead=$(git rev-list --count '@{u}..HEAD' 2>/dev/null); then
        [ "${_ahead:-0}" -eq 0 ] && exit 0
        echo "(dotfiles-sync: tree clean but ${_ahead} commit(s) unpushed - attempting to deliver them.)" >&2
    else
        # No upstream, or the lookup failed. Collapsing that to "0 unpushed" would strand
        # local commits permanently on exactly the branches least likely to be noticed.
        echo "(dotfiles-sync: tree clean and no usable upstream for the current branch - attempting a push anyway.)" >&2
    fi
fi

# Pre-push secret scan (working tree + untracked files about to be staged)
# Invoked through `bash`, matching pre-commit and pre-push (2026-08-03, round-3 review): this
# was the THIRD executing consumer and the only one the exec-bit class fix missed. A lost
# executable bit here returns 126, which falls into the `*)` arm below and writes a permanent
# `unproven` pause marker - halting all auto-sync until a human clears it.
bash "$DOTFILES_DIR/scripts/secret-scan.sh" --working
rc=$?
case "$rc" in
    0) ;;  # clean — proceed
    2) echo "(secret-scan blocked auto-push)" >&2; _pause "secret-scan detected a secret in the working tree" secret; exit 2 ;;
    # rc=3 is "could not PROVE clean", which is exactly what `unproven` means - it was filed as
    # `secret`, which both overstates the finding (no secret was detected) and force-overwrites
    # a genuine `kind: secret` marker under the only-secret-may-overwrite rule. Telling someone
    # to rotate a credential that may not exist is the cry-wolf failure this field exists to
    # prevent, and it is the same class as the round-6 downgrade bug in the other direction.
    *) echo "(secret-scan failed with exit $rc — refusing to push)" >&2; _pause "secret-scan could not prove the working tree clean (exit $rc)" unproven; exit 3 ;;
esac

# REVERT GUARD (2026-11-17). Auto-sync 5e15bea6 (2026-11-09, macbookair-m4) committed rdocker
# files built on a copy that predated 4bac4e0c, a fix pulled from another machine two days
# earlier, and silently deleted every line that fix added. Found 6 days later, when worker
# builds broke. scripts/lib/sync-revert-guard.sh refuses any MODIFIED file whose working copy
# equals an old version or wipes out another host's recent lines: it saves the copy under
# $_QUAR_ROOT, restores the file from HEAD, and prints the refused paths. Everything else
# commits as usual. FAIL CLOSED: a missing or failing guard means nothing is committed, the same
# posture as the installer check above.
_host=$(hostname -s)
_guard="$DOTFILES_DIR/scripts/lib/sync-revert-guard.sh"
_QUAR_ROOT="$HOME/.claude/.sync-quarantine"
_ALLOW_REVERT="$HOME/.claude/.dotfiles-sync-allow-revert"
if [ ! -r "$_guard" ]; then
    echo "dotfiles-sync: revert guard missing at $_guard - refusing to commit." >&2
    _pause "revert guard missing or unreadable ($_guard) - nothing committed"
    exit 12
fi
_refused=$(SRG_HOST="$_host" SRG_QUAR_ROOT="$_QUAR_ROOT" SRG_ALLOW_FILE="$_ALLOW_REVERT" bash "$_guard")
_grc=$?
if [ "$_grc" -ne 0 ]; then
    echo "dotfiles-sync: revert guard failed (exit $_grc) - refusing to commit." >&2
    _pause "revert guard could not check the working tree (exit $_grc) - nothing committed" other
    exit 12
fi
if [ -n "$_refused" ]; then
    _rlist=$(printf '%s\n' "$_refused" | awk -F'\t' '{ printf "%s%s (undoes %s)", (NR > 1 ? ", " : ""), $1, substr($3, 1, 8) }')
    _rdir=$(printf '%s\n' "$_refused" | head -1 | cut -f4)
    echo "dotfiles-sync: REVERT GUARD refused: $_rlist. Saved copies + override steps: $_rdir/REASONS.txt" >&2
    # The details path goes FIRST: _pause truncates the reason to 300 characters.
    _pause "see $_rdir/REASONS.txt - refused to commit $_rlist" revert
fi

# VISIBILITY-AWARE PUSH GUARD (2026-07-12). The user EXPLICITLY accepts this repo being PUBLIC
# (informed choice after a private-vs-public review + a clean secret audit), so a public target
# WARNS but PROCEEDS — the pre-push secret-scan above is the real "nothing private" gate, and it
# hard-blocks any actual secret regardless of visibility. The guard still FAILS CLOSED on genuine
# UNCERTAINTY (gh error / unresolvable target): it can't confirm the push target is the repo the
# user meant, so it holds rather than push blind. A held push is never silent — the SessionStart
# guard surfaces a PAUSED/held notice with the unpushed count.
# SAME-REMOTE BINDING (codex-review CRITICAL 2026-07-12): a bare `gh repo view` resolves its repo
# from $GH_REPO or cwd's default remote, while a bare `git push` targets the branch's tracking
# remote — these can DIFFER, so a private result for some OTHER repo could authorize pushing THIS
# one to a public origin. Bind both to ONE explicitly-resolved remote: derive owner/repo from the
# exact remote we will push to, query THAT repo's visibility, and push to THAT remote by name.
_remote=$(git rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null | cut -d/ -f1)
[ -n "$_remote" ] || _remote=origin
_url=$(git remote get-url "$_remote" 2>/dev/null)
# owner/repo from either https://github.com/OWNER/REPO(.git) or git@github.com:OWNER/REPO(.git).
# Portable (BSD/GNU sed): strip a trailing .git and slash, THEN the host prefix — no non-greedy ops.
_slug=$(printf '%s' "$_url" | sed -e 's#\.git$##' -e 's#/$##' -e 's#^.*github\.com[:/]##')
# `git add -A`'s status is CHECKED (2026-08-03, round-6 review). It was unchecked, and the
# next line treats "nothing staged" as benign - so a FAILED staging looked exactly like a
# clean tree: this script exited 0, wrote NO pause marker, and the edit never reached the
# remote. Silent non-delivery, which is worse than the loud jam it replaced, and it directly
# contradicts this file's own _pause doctrine that the marker is the only channel that
# survives an async hook.
#
# MEASURED, two ordinary shapes: (a) an untracked NESTED REPO with no commit - `git add -A`
# exits 128 and stages NOTHING AT ALL, including unrelated real edits; (b) a contended
# .git/index.lock, which two overlapping async PostToolUse syncs can produce on their own.
# Shape (a) is the very shape round 5 taught the scanner to tolerate: removing the loud
# failure upstream exposed a silent one here.
# RETRY BEFORE PAUSING (round-7 review). This script runs from an `async: true` PostToolUse
# hook, so two invocations overlap routinely and an ordinary `.git/index.lock` collision is
# EXPECTED, not exceptional. The first version of this guard paused on the first failure,
# which turned a transient collision into a DURABLE halt - the loser wrote a marker that
# stops every future run, while the winner went on to commit and push perfectly well. That
# is the false-positive direction again: a guard that jams the toolchain gets switched off.
# A bounded retry distinguishes "someone else holds the index for a moment" from a real,
# persistent failure (an untracked nested repo, a stale lock), and only the latter pauses.
_add_ok=0
for _try in 1 2 3 4 5; do
    if git add -A; then _add_ok=1; break; fi
    sleep 1
done
if [ "$_add_ok" -ne 1 ]; then
    echo "dotfiles-sync: git add -A FAILED after 5 attempts - nothing was staged, so nothing can be delivered. Common causes: an untracked nested git repo in the tree, or a stale .git/index.lock." >&2
    _pause "git add -A failed after retries - nothing staged, edits are NOT delivered" other
    exit 10
fi
# A refused file was restored from HEAD, but an agent can write it again between the guard and
# `git add -A`. Unstage every refused path unconditionally so this commit can never carry one;
# a rewritten copy stays in the working tree and the guard judges it again next run.
if [ -n "$_refused" ]; then
    printf '%s\n' "$_refused" | cut -f1 | while IFS= read -r _rp; do
        git reset -q HEAD -- "$_rp" || { echo "dotfiles-sync: could not unstage refused $_rp - refusing to commit." >&2; exit 1; }
    done || { _pause "could not unstage a file the revert guard refused - nothing committed" other; exit 12; }
fi
# COMMIT REFUSALS: RETRY BEFORE PAUSING, and say why. This hook fires after every tool call, so it
# routinely stages a file an agent is halfway through editing, and a pre-commit lint or test
# refuses it. Pausing on that first refusal halted all sync until a human removed the marker,
# even after the author finished the edit a minute later. A secret, or a staged set the scanner
# cannot prove clean, still pauses at once; any other refusal is held and retried by the next run,
# and only pauses (naming the refusing check) once it has persisted for the whole grace window.
#
# The staged set is scanned ONCE, before the commit, and the pause decision branches on that one
# verdict. Rescanning the index after a refusal is wrong: another git process can drop the
# offending blob between two scans, and the clean second verdict then files a detected secret as a
# retryable refusal. Neither the scanner's output nor the commit's output is ever printed or
# written to disk: both can carry the matched secret text. Proof: scripts/hooks/test-sync-revert-guard.sh,
# "T12" to "T15".
if git diff --cached --quiet; then
    /bin/rm -f "$_HELD"   # nothing staged - benign, fall through (push may still deliver an earlier held commit)
else
    bash "$DOTFILES_DIR/scripts/secret-scan.sh" --staged >/dev/null 2>&1
    _src=$?
    case "$_src" in
        0) ;;
        2)
            echo "dotfiles-sync: secret-scan found a secret in the staged files - nothing committed. Details: bash $DOTFILES_DIR/scripts/secret-scan.sh --staged" >&2
            _pause "secret-scan found a secret in the staged files - nothing committed" secret; exit 2 ;;
        *)
            _pause "secret-scan could not prove the staged files clean (exit $_src) - nothing committed" unproven; exit 3 ;;
    esac
    # The raw commit output can carry matched secret text: keep xtrace off while it is held.
    case $- in *x*) _xt=1 ;; *) _xt=0 ;; esac
    set +x
    _cout=$(git commit -m "auto-sync: $(date +%Y-%m-%d-%H:%M) from $_host" 2>&1)
    _crc=$?
    _hook_secret=0
    if [ "$_crc" -ne 0 ]; then
        case "$_cout" in *'BLOCKED: secret detected'*) _hook_secret=1 ;; esac
        # Name the refusing check from the output ABOVE the scanner's banner only; the banner's
        # hit lines carry matched text.
        _why=$(printf '%s\n' "$_cout" | sed -e '/^BLOCKED: secret detected/,$d' -e '/^=====/,$d' \
            | grep -m1 -E 'FAIL|BLOCKED|Failed|error|fatal' | cut -c1-200)
    fi
    _cout=""
    [ "$_xt" = 1 ] && set -x
    if [ "$_crc" -eq 0 ]; then
        /bin/rm -f "$_HELD"
    else
        if [ "$_hook_secret" = 1 ]; then
            echo "dotfiles-sync: the commit hook found a secret in the staged files - nothing committed. Details: bash $DOTFILES_DIR/scripts/secret-scan.sh --staged" >&2
            _pause "the commit hook's secret scan found a secret in the staged files - nothing committed" secret; exit 2
        fi
        if [ -e "$_HELD" ] && [ ! -r "$_HELD" ]; then
            echo "dotfiles-sync: commit refused and the retry hold file cannot be read - pausing instead of retrying forever." >&2
            _pause "commit refused (${_why:-no hook output}) and $_HELD is unreadable - fix its permissions or remove it, then rm the marker" other
            exit 5
        fi
        _now=$(date +%s)
        # The hold is a first-refusal epoch. Read it as base 10: a digit-only value with a leading
        # zero (08) is octal-invalid and aborts the arithmetic. A missing or malformed value means
        # no hold has started; an unreadable hold pauses (above).
        _first=""
        [ -r "$_HELD" ] && _first=$(head -1 "$_HELD" 2>/dev/null)
        case "$_first" in
            ''|*[!0-9]*) _first="" ;;
            *) [ "${#_first}" -le 12 ] && _first=$((10#$_first)) || _first="" ;;
        esac
        if [ -z "$_first" ]; then
            _first=$_now
            echo "$_now" > "$_HELD"
        fi
        if [ $((_now - _first)) -lt "$_COMMIT_GRACE_S" ]; then
            echo "dotfiles-sync: commit refused (${_why:-no hook output}) - holding, the next run retries; pauses after $((_COMMIT_GRACE_S / 60)) min of refusals." >&2
            exit 5
        fi
        echo "dotfiles-sync: COMMIT REFUSED for $(( (_now - _first) / 60 )) min - staged changes are NOT committed and NOT pushed." >&2
        _pause "commit refused by pre-commit for $(( (_now - _first) / 60 )) min: ${_why:-no hook output} - fix it, then rm the marker" other
        exit 5
    fi
fi
# FETCH BEFORE PUSH (2026-08-17). This script NEVER fetched: its only remote reads were
# `ls-remote` and `gh repo view`, and neither updates a ref. THREE machines push to this one
# repo, so `origin/<branch>` goes stale routinely - and a stale tracking ref is not a cosmetic
# problem here, it is what BREAKS THE SECRET GATE. `git push` negotiates the real remote tip
# with the server and hands the pre-push hook a `remote_sha` that is NOT in the local object
# store; the hook builds "$remote_sha..$local_sha" and BOTH its git calls die with
# `fatal: Invalid revision range`, so it trips `_unproven` and files a `kind: unproven` pause.
# That is a fail-closed secret gate refusing to certify - correct behaviour, WRONG CAUSE - and
# it halts all auto-sync until a human clears the marker. It happened on 2026-08-17 and cost a
# manual rebase. Reproduced byte-identically in a sandbox against the real generated hook;
# the regression case lives in scripts/hooks/test-secret-scan.sh.
_fetch_ok=0
_pt="$DOTFILES_DIR/scripts/lib/portable-timeout.sh"
# BOUNDED. This runs from an `async: true` PostToolUse hook while the user is working, and a
# fetch against an unreachable host can sit in TCP connect for over a minute. A MISSING lib
# must not become a failure mode of its own, so it falls back to a bare fetch rather than
# pausing - the timeout is insurance on latency, not part of the safety contract.
if [ -r "$_pt" ]; then
    . "$_pt"
    _ferr=$(pt_run 60 git fetch --quiet "$_remote" 2>&1) && _fetch_ok=1
else
    _ferr=$(git fetch --quiet "$_remote" 2>&1) && _fetch_ok=1
fi
if [ "$_fetch_ok" -ne 1 ]; then
    # DELIBERATELY NO PAUSE. A failed fetch is the offline case, and what happens next -
    # attempt the push, let it fail, classify it - is EXACTLY the behaviour this script had
    # before the fetch existed. So a fetch that cannot run leaves the daemon no worse off than
    # it was. Turning "no network" into a durable halt would be a strictly worse guard than the
    # problem it was added to fix, and this file has already been burned three times by guards
    # that jam the toolchain in the false-positive direction.
    echo "(dotfiles-sync: git fetch from ${_remote} failed - $(printf '%s' "$_ferr" | tr '\n' ' ' | cut -c1-160). Proceeding WITHOUT a freshness check; a stale ref can still make the pre-push gate report RANGE-NOT-PROVEN-CLEAN.)" >&2
fi

# DIVERGENCE GATE. Fetching alone is NOT sufficient. On the day this was diagnosed local main
# was [ahead 1, behind 3] and the remote tip was not an ancestor, so post-fetch the RANGE gate
# passes (the object is now local) and git then rejects the push as non-fast-forward - which
# this script files as a generic `kind: other` pause carrying git's own prose and no action.
# Detect the shape ourselves and say the actionable thing.
#
# WHY DETECT-AND-STOP, NOT AUTO-REBASE. Rebase is the clever option and it is the wrong one
# here. This script runs UNATTENDED, from an async hook, WITH NO HUMAN PRESENT, against a tree
# the user is actively editing - and by this point `git add -A` + `git commit` above have
# already turned that dirty tree into a real commit. An automatic rebase would replay the
# user's own work onto a moved base and can stop mid-way in a CONFLICTED state; nobody is there
# to resolve it, and every subsequent sync run would then operate on a repo with a rebase in
# progress. The asymmetry decides it: a refused push costs one manual `git pull --rebase`, a
# wedged unattended rebase costs work that no longer exists in a reviewable form. Stopping is
# also the posture the rest of this file already takes on every genuine uncertainty.
_ups=$(git rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null)
if [ "$_fetch_ok" -eq 1 ] && [ -n "$_ups" ] && git rev-parse --verify --quiet "$_ups" >/dev/null 2>&1; then
    if git merge-base --is-ancestor "$_ups" HEAD 2>/dev/null; then
        : # remote tip is an ancestor of HEAD (or equal): the push is a fast-forward. Proceed.
    elif git merge-base --is-ancestor HEAD "$_ups" 2>/dev/null; then
        # Strictly BEHIND with nothing of our own. Another machine already carries everything
        # we have. This is the ordinary state of an idle machine, not a fault - exit quietly
        # rather than pausing, or a machine that merely sits still would halt its own sync.
        echo "(dotfiles-sync: local is behind ${_ups} and has nothing of its own to deliver - nothing to push.)" >&2
        exit 0
    else
        _ab=$(git rev-list --left-right --count "${_ups}...HEAD" 2>/dev/null | tr '\t' ' ')
        echo "dotfiles-sync: DIVERGED from ${_ups} (behind/ahead: ${_ab:-unknown}) - another machine pushed work this one does not have. NOT rebasing automatically: no human is present to resolve a conflict. Committed locally only." >&2
        _pause "diverged from ${_ups} (behind/ahead: ${_ab:-unknown}) - run: cd $DOTFILES_DIR && git pull --rebase, resolve any conflict, then rm $_MARKER" other
        exit 11
    fi
fi

# Empty $GH_TOKEN-free env is fine; -R pins the query to the push target so $GH_REPO can't hijack it.
if [ -n "$_slug" ]; then
    _vis=$(GH_REPO= gh repo view "$_slug" --json isPrivate -q .isPrivate 2>/dev/null)
else
    _vis=""   # could not resolve the push target's slug — fail closed (hold)
fi
# A failed push used to be `|| true` — the single worst line in this script: the commit
# stays local, the next edit re-fires the sync, and nothing anywhere says the push died.
_push_or_pause() {
    if ! _perr=$(git push "$_remote" 2>&1); then
        echo "dotfiles-sync: PUSH FAILED to ${_slug:-$_remote} — committed locally only." >&2
        # A push rejected by our own pre-push hook means a secret is in the commits being
        # pushed - a materially different situation from a network failure, and the reader
        # must be told to rotate rather than to clear the marker and retry.
        # Classified with bash pattern matching rather than `printf | grep -q`. A reviewer
        # argued the pipe could report a false negative under `pipefail` when grep exits early
        # and printf takes SIGPIPE - which would record a CONFIRMED SECRET as a routine
        # failure. PROBED: it does NOT reproduce (bash's builtin printf, 5MB payload, rc=0 and
        # PIPESTATUS=0), so this is not a bug fix. It is kept because `case` is strictly
        # simpler - no subshell, no pipe, no pipefail interaction - and removes the question
        # permanently from the one classification that must never be wrong.
        case "$_perr" in
          *"BLOCKED: secret detected"*)
            _pause "pre-push rejected the push: a secret is present in the commits being pushed" secret ;;
          *"RANGE-NOT-PROVEN-CLEAN"*)
            # rc=3 from the gate: it could not PROVE the range clean (scanner missing, TMPDIR
            # unusable, commits unenumerable). That is not a confirmed leak, but it is also not
            # a routine network failure - clearing it and retrying just pushes unproven bytes.
            # It needs its own machine kind so the readers can say the right thing.
            # Extract the reason from the TOKEN line. This still grepped the old "failing
            # closed" prose, which `_unproven` no longer prints - so every direct _unproven
            # failure (mktemp, scanner missing, unenumerable range) recorded an EMPTY reason in
            # the only channel the async hook has.
            _pause "pre-push could not prove the pushed range clean: $(printf '%s' "$_perr" | grep -m1 'RANGE-NOT-PROVEN-CLEAN')" unproven ;;
          *)
            # Before pausing: ask the REMOTE whether this commit already landed. This hook is
            # async and "two invocations overlap routinely" (see the index-lock note above), so
            # when two runs race, the loser's `git push` returns non-zero for work the winner
            # already pushed - and the marker it writes halts syncing repo-wide until a human
            # clears it. Observed TWICE on 2026-08-12: `git push` reported failure while
            # `ls-remote` showed the remote already at our HEAD, both times a false alarm.
            #
            # Deliberately placed in this branch ALONE, after the secret and unproven arms.
            # A pre-push rejection must never be softened by a race check, and it cannot reach
            # here anyway: if the hook rejects a secret it rejects it for every racing run, so
            # the remote could not be holding our HEAD in the first place.
            _head=$(git rev-parse HEAD 2>/dev/null)
            _branch=$(git rev-parse --abbrev-ref HEAD 2>/dev/null)
            _rhead=$(git ls-remote "$_remote" "refs/heads/${_branch}" 2>/dev/null | awk 'NR==1{print $1}')
            if [ -n "$_head" ] && [ "$_head" = "$_rhead" ]; then
                echo "dotfiles-sync: push errored, but the remote is already at ${_head} — a concurrent sync won the race. Work is pushed; NOT pausing." >&2
                return 0
            fi
            _pause "push to ${_slug:-$_remote} failed: $(printf '%s' "$_perr" | head -1)" ;;
        esac
        exit 6
    fi
}

case "$_vis" in
  true)
    _push_or_pause ;;                                               # private — silent push
  false)
    echo "(dotfiles-sync: pushing to a PUBLIC repo ${_slug:-$_remote} — you accepted this; secret-scan passed above.)" >&2
    _push_or_pause ;;                                               # public — warn + push (user's choice)
  *)
    echo "(dotfiles-sync: PUSH HELD — could not resolve/confirm the push target ${_slug:-$_remote} (isPrivate='${_vis:-unknown}'); committed locally only. Re-run this script once gh can see the repo.)" >&2
    _pause "could not resolve/confirm the push target ${_slug:-$_remote} (isPrivate=${_vis:-unknown})"
    exit 4 ;;                                                       # genuine uncertainty — fail closed
esac
