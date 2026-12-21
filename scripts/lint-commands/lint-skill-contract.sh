#!/bin/bash
# lint-skill-contract.sh - fail-closed contract-survival lint for the restructured
# skill files. Inventories captured 2026-08-01 PRE-restructure; any edit that drops
# a required literal fails here, converting "the slim kept every check" from a
# one-shot /tmp diff into a durable, re-runnable guard.
#
# Covers mission.md, command-steps/post-compact-resume.md, command-steps/pre-compact.md
# and codex-review.md, implement.md, plan.md (2026-08-02 parallelizer v1: the
# same-message launch registers and the mode/timeout contracts they depend on).
#
# Modes:
#   --staged   check only files in the git staged set (pre-commit use)
#   --all      check every rule unconditionally (phase-gate / CI use; default)
#
# bash 3.2 compatible. Exit 1 on any contract violation, 2 on a bad argument.

set -u

# ROOT SPLIT (2026-08-02) - two different questions, two different answers:
#   ROOT     WHERE THE FILES LIVE. Derived from this script's own location, so a copy of
#            the tree (a linked worktree, a hermetic test sandbox) lints ITS OWN
#            commands/ rather than always reaching back into $HOME.
#   GITROOT  WHICH INDEX the --staged query reads. Hooks run with cwd at the INVOKING
#            worktree root, and a main-tree `--cached` query cannot see a linked
#            worktree's index - it would report an empty staged set and skip everything.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
GITROOT="$(git rev-parse --show-toplevel 2>/dev/null || echo "$ROOT")"

MODE="${1:-}"
case "$MODE" in
    ""|--all)  MODE="--all" ;;
    --staged)  ;;
    *) echo "lint-skill-contract: unknown argument: $MODE (expected --staged or --all)" >&2; exit 2 ;;
esac

# CONTENT AUTHORITY (2026-08-03, codex-review C1 fix): WHICH BYTES do the checks read?
#   --all     the WORKING TREE ($ROOT/<path>). The phase-gate/CI invocation judges the
#             files on disk; there is no index/worktree divergence to reconcile.
#   --staged  the STAGED BLOB (`git show :<path>` from $GITROOT) - the exact bytes this
#             commit will record. Reading the WORKTREE here was the bypass (C1): a file
#             staged broken, or `git rm --cached`'d, but left clean/present in the worktree
#             sailed past the gate while the COMMITTED content was broken/absent. Selecting
#             files from the index (staged_has) but reading their content from the worktree
#             is the exact index-vs-worktree seam an attacker (or an honest stage-then-edit)
#             slips through. resolve_content closes it by materializing the staged blob.
#
# A staged DELETION is the sharpest form of that bypass: `git show :<path>` fails, so
# resolve_content returns NOTHING, and every required-literal check below fails CLOSED on
# it - a deleted guarded command is exactly the thing the machine must refuse to ship.
STAGED_TMP=""
_lint_cleanup() { [ -n "$STAGED_TMP" ] && rm -rf "$STAGED_TMP" 2>/dev/null; return 0; }
trap _lint_cleanup EXIT

# resolve_content <repo-relative-path> -> prints an absolute path whose bytes are the
# content to check for the active mode, or prints NOTHING when that content does not exist
# (worktree file absent in --all; staged deletion / unreadable blob in --staged). Memoized
# per path via the temp dir so repeated req/absent/req_before calls materialize once.
resolve_content() {
    local path="$1" out
    if [ "$MODE" != "--staged" ]; then
        [ -f "$ROOT/$path" ] && printf '%s\n' "$ROOT/$path"
        return 0
    fi
    [ -n "$STAGED_TMP" ] || STAGED_TMP="$(mktemp -d "${TMPDIR:-/tmp}/lint-staged-XXXXXX")" || return 0
    out="$STAGED_TMP/$path"
    if [ ! -f "$out" ]; then
        mkdir -p "$(dirname "$out")" 2>/dev/null || return 0
        # git show writes the staged blob; on a staged deletion (or any missing index
        # entry) it exits non-zero. Drop the truncated file so callers see "no content".
        if ! git -C "$GITROOT" show ":$path" > "$out" 2>/dev/null; then
            rm -f "$out" 2>/dev/null
            return 0
        fi
    fi
    printf '%s\n' "$out"
}

fail=0

# In --staged mode, a file outside the staged set is not this commit's business.
staged_has() { # staged_has <repo-relative-path>
    [ "$MODE" != "--staged" ] && return 0
    git -C "$GITROOT" diff --cached --name-only 2>/dev/null | grep -qxF -- "$1"
}

# NOTE: grep -cF counts matching LINES, not occurrences. A min-count of N therefore means
# "N separate lines carry this literal" - verify that shape before raising a min.
req() { # req <file> <fixed-string> [min-count]
    local rel="$1" s="$2" min="${3:-1}" f n
    staged_has "$rel" || return 0
    f="$(resolve_content "$rel")"
    if [ -z "$f" ]; then
        echo "lint-skill-contract: FAIL $rel is missing/deleted in the checked tree (cannot prove required literal is present, need >=$min): $s" >&2
        fail=1; return 0
    fi
    n=$(grep -cF -- "$s" "$f" 2>/dev/null || true)
    if [ "${n:-0}" -lt "$min" ]; then
        echo "lint-skill-contract: FAIL $rel missing required literal (need >=$min, have ${n:-0}): $s" >&2
        fail=1
    fi
}

# A literal that must NOT survive. Swept wording re-grows by copy-paste from an older
# revision; req() cannot catch that, because the replacement text is present too.
absent() { # absent <file> <fixed-string>
    local rel="$1" s="$2" f hits
    staged_has "$rel" || return 0
    f="$(resolve_content "$rel")"
    if [ -z "$f" ]; then
        echo "lint-skill-contract: FAIL $rel is missing (cannot prove the banned literal is gone): $s" >&2
        fail=1; return 0
    fi
    hits=$(grep -nF -- "$s" "$f" || true)
    if [ -n "$hits" ]; then
        echo "lint-skill-contract: FAIL $rel still carries a banned literal: $s" >&2
        echo "$hits" >&2
        fail=1
    fi
}

# FIRST-occurrence character offset (chars, not bytes - mirrors lint-skill-size.sh's
# marker_pos, because the 20,000-char re-injection ceiling it guards is counted in chars).
# -1 when absent.
first_pos() { # first_pos <abs-file> <fixed-string>
    python3 -c "
import sys
s=open(sys.argv[1],encoding='utf-8').read()
print(s.find(sys.argv[2]))" "$1" "$2" 2>/dev/null || echo -1
}

# A literal that must sit ABOVE the contract-core marker - i.e. inside the first slice a
# post-compaction agent is re-injected with. Text below the marker is invisible to that
# agent, so a register that drifts below it is present in the file and absent in practice.
# FAILS CLOSED: a missing literal, a missing marker, or an unreadable file all fail.
req_before() { # req_before <file> <fixed-string>
    local rel="$1" s="$2" f p m
    staged_has "$rel" || return 0
    f="$(resolve_content "$rel")"
    if [ -z "$f" ]; then
        echo "lint-skill-contract: FAIL $rel is missing (cannot check contract-core position): $s" >&2
        fail=1; return 0
    fi
    p=$(first_pos "$f" "$s")
    m=$(first_pos "$f" "<!-- CONTRACT-CORE-END -->")
    if [ "${p:--1}" -lt 0 ]; then
        echo "lint-skill-contract: FAIL $rel missing required literal (contract-core position check): $s" >&2
        fail=1; return 0
    fi
    if [ "${m:--1}" -lt 0 ]; then
        echo "lint-skill-contract: FAIL $rel lacks the '<!-- CONTRACT-CORE-END -->' marker, so the contract-core position of this literal cannot be proven: $s" >&2
        fail=1; return 0
    fi
    if [ "$p" -ge "$m" ]; then
        echo "lint-skill-contract: FAIL $rel has a contract-core literal at char $p, BELOW the marker at char $m (a post-compaction agent never sees it): $s" >&2
        fail=1
    fi
}

M="commands/mission.md"
MW_WAKE="docs/mission/wake.md"
MW_REF="docs/mission/reference.md"
# --- /mission playbook pins (mission rework proto=2, 2026-11-11) ---------------------------------------
# The permission allowlist byte-matches this invocation prefix. The rework cut the playbook from 178 KB
# to about 26 KB: 17 true invocation lines in mission.md, 5 in wake.md (the file every tick reads).
req "$M" "bash /Users/omidzahrai/.claude-dotfiles/scripts/hooks/mission-write.sh" 15
req "$MW_WAKE" "bash /Users/omidzahrai/.claude-dotfiles/scripts/hooks/mission-write.sh" 4
# tilde/$HOME variants of the invocation would MISS the allowlist byte-match and permission-prompt an
# autonomous run - forbid them in the playbook AND both reference files an agent executes from.
for _mf_rel in "$M" "$MW_WAKE" "$MW_REF"; do
    staged_has "$_mf_rel" || continue
    mf="$(resolve_content "$_mf_rel")"
    if [ -z "$mf" ]; then
        echo "lint-skill-contract: FAIL $_mf_rel is missing/deleted (cannot check mission-write.sh invocation shape)" >&2
        fail=1
    else
        bad=$(grep -nE '(~|\$HOME)/\.claude-dotfiles/scripts/hooks/mission-write\.sh' "$mf" || true)
        if [ -n "$bad" ]; then
            echo "lint-skill-contract: FAIL $_mf_rel has ~/\$HOME mission-write.sh invocation variant(s) (allowlist requires the absolute literal path):" >&2
            echo "$bad" >&2
            fail=1
        fi
    fi
done
# LOG shapes and lifecycle tokens the resume read and the writer key on.
for tok in "[mission] FAIL" "[mission] live-verify" \
           "[mission] MISSION-CLEARED" "[mission] MISSION-REBASELINED" "[mission] MISSION-START" \
           "[mission] PART-DONE" "[mission] PART-RETIRED" "[mission] PART-START" \
           "[mission] SNAPSHOT" "[mission] test-trust" "[mission] VOID" \
           "panel-unavailable-3x" \
           "[mission] RECIPE part=" "[mission] SWEEP part=" "[mission] FULL-SUITE part=" \
           "[mission] ANCHOR part=" "proto=2 worktree=" "park=<reason>" \
           "budget-state" "part-over-budget" "part-retired"; do
    req "$M" "$tok"
done
# bank-review is the ONLY writer of proto=2 review evidence and of every dry= raise. Its instruction
# must survive in the re-injected core: a conductor that forgets it hand-logs evidence the writer refuses.
req "$M" "bank-review" 3
req_before "$M" "bank-review"
req_before "$M" "budget-state"
# The short tick: a cold wake reads wake.md, never the whole playbook (about 46k tokens per tick).
req "$M" "docs/mission/wake.md"
req "$M" "Read <WAKE> and run its §12.1 wake routine"
req "$M" "§12.1 wake routine"
absent "$M" "Read the PLAYBOOK"
# Retired fixed-count review rules (replaced by recipe budgets and the wall clock).
absent "$M" "BLOCKING-producing rounds"
absent "$M" "dry pair EXEMPT"
absent "$M" "MISSION_PART_MAX_TICKS"
# wake.md: the routine, its exit gate, the verbatim resume-read awk (09 extracts it), the budget read.
req "$MW_WAKE" "## §12.1 The wake routine"
req "$MW_WAKE" "EXIT GATE"
req "$MW_WAKE" 'last_decision=$(awk -F'
req "$MW_WAKE" 'mission_state=$(awk -F'
req "$MW_WAKE" "budget-state"
# ------------------------------------------------------------------------------------------------------

P="command-steps/post-compact-resume.md"
for tok in "no-handoff" "arg-not-my-session" "self-unverifiable" "oversize" \
           "already-resumed" "multi-marker-detected" "handoff-mutated-mid-read" \
           "sid-known-hardlinked" "snapshot-failed" "invalid-handoff-name" \
           "invalid-session-arg" "no-session-arg"; do
    req "$P" "$tok"
done

req "commands/pre-compact.md" "Anti-shadowing guard"
C="command-steps/pre-compact.md"
for tok in "handoff_canonical_root" "ac_resolve_session_id" "_resolver_extract_marker_sid" \
           "writer_verify_marker_sid" "END-OF-HANDOFF" "CLAUDE_SESSION_ID" \
           "pre-compact-template.md" "Halt" "HALT_TRIPPED"; do
    req "$C" "$tok"
done
# All 24 step headings must survive (renumbering forbidden)
for h in "## Step 1:" "## Step 2:" "## Step 3:" "### Step 3.A:" "### Step 3.B:" \
         "### Step 3.C:" "### Step 3.D:" "### Step 3.E:" "### Step 3.F:" "### Step 3.G:" \
         "## Step 4:" "### Step 4.G:" "## Step 5:" "## Step 6:" "### Step 6A:" \
         "### Step 6B:" "### Step 6C:" "### Step 6D:" "## Step 7:" "## Step 8:" \
         "## Step 9:" "### Step 9.0:" "### Step 9.1:" "### Step 9.1.x:"; do
    req "$C" "$h"
done

# --------------------------------------------------------------------------------------
# parallelizer v1 (2026-08-02). These three files carry the launch REGISTERS - the
# sentences that make an agent spawn work in one message instead of one at a time - plus
# the mode and timeout contracts the registers depend on. Every failure they exist to
# prevent is silent: a dropped register does not error, it just serializes, and the loss
# is invisible in the transcript. So the literals are pinned here.

I="commands/implement.md"
# Two SEPARATE lines carry it (verified 2026-08-02): the bounded launch register in the
# contract core, and the wave-mode spawn step below the marker. grep -cF counts lines.
req "$I" "in a SINGLE message" 2
req "$I" "NO_REVIEW = true"
req "$I" "--no-review"
req "$I" "verify-parallel-wave"
req "$I" "merge-wave.sh"
req "$I" "chunk-id | phase"
# The register itself must survive INSIDE the re-injected contract core; the wave-mode
# occurrence below the marker is deliberately not position-gated (mid-wave compaction
# resume is out of scope).
req_before "$I" "in a SINGLE message"

X="commands/codex-review.md"
# Every lens invocation must carry the self-timeout: the collection step is a bounded wait
# on the .status sidecars, and a backgrounded pass that never writes one hangs the wait to
# its ceiling instead of degrading to "lens not usable".
req "$X" "CODEX_TIMEOUT_SECS=3600" 4
req "$X" "Codex-passes:"
req "$X" "Report-file:"
req "$X" "EXACTLY 6 tool calls"
req "$X" "EXACTLY 1 Agent call"
req "$X" "EXACTLY 3 Agent calls"
req "$X" "NON-CODE TARGETS ONLY"
# MODEL ROUTING IS PART OF THE CONTRACT, NOT A STYLE CHOICE (2026-08-17, part-5 verify lane).
# The Adversarial + FP-filter lens OVERRULES the other lanes and filters their false positives,
# so it is the one lane where judgment quality is load-bearing - it is the verdict author. Its
# `model: "opus"` lived ONLY in prose: the sole model-touching machine check validates the
# VOCABULARY (opus|sonnet|haiku|fable all pass), never the TIER, so silently re-routing the
# verdict lane to sonnet kept CI fully green. That is a cheaper model waving through its own
# tier's work - the exact failure the routing was built to prevent, with nothing to catch it.
# Pinned as the FULL phrase, not the bare model token: the bare token also appears on the
# non-code branch, so a bare pin would stay satisfied by the OTHER line while this one drifted.
req "$X" 'the Adversarial + FP-filter lens, passing **`model: "opus"`**'
# Both workforce lanes route through the review-lane-sonnet agent DEFINITION (Sonnet, effort
# medium - the Agent call's model takes only an alias and has no effort param, so the definition is
# the only place effort is enforced): line 110 (code path, 2 Agent calls) and line 113 (non-code
# path). Floor of 2 = two separate lines carry it, so dropping either one fails.
req "$X" 'subagent_type: "review-lane-sonnet"' 2
# BOTH reviewer families must be COUNTED, not just launched (2026-08-17, owner ruling
# "we cannot move on without reviewing"). The Claude half had no sidecar, no count and no
# parser, so a lens that silently failed to spawn left `Codex-passes: 4/4` intact and the
# round banked AS CONVERGED. Pin all three legs of the new contract - the emitted token, the
# per-lens sidecar that makes the count evidence rather than recollection, and the mission-side
# parse - so removing any one of them goes red instead of quietly restoring the false green.
req "$X" "Claude-lenses: N/3"
req "$X" "claude-<slug>.usable"
# Item 7: the round line proves ARITHMETIC, not that a review happened. REVIEW-EVIDENCE binds a
# clean round to the report that produced it, and _mw_partdone_check refuses convergence unless both
# folding rounds read codex=4/4 claude=3/3. The gate is only reachable if the playbook still tells the
# agent to EMIT the line - that emission is the one half no machine can force, so pin the instruction.
# (Mission rework 2026-11-11: for proto=2 parts the writer verb bank-review parses both headers and
# writes REVIEW-EVIDENCE itself, so the mission.md pins moved to the bank-review pins in the M block.)
# The counts and the non-code scoping are what an agent reads BEFORE it launches, and
# Step 4 is entered by both target classes - a count that drifts below the marker is a
# count nobody applies.
req_before "$X" "EXACTLY 6 tool calls"
req_before "$X" "EXACTLY 1 Agent call"
req_before "$X" "EXACTLY 3 Agent calls"
req_before "$X" "NON-CODE TARGETS ONLY"
# Swept wording: the old four-Bash schedule. It contradicts the six-call schedule that
# replaced it, and re-grows by copy-paste from an older revision.
absent "$X" "Spawn ALL FOUR Bash calls in a SINGLE message"

# /god-review triage: dead-code deletions always route to HUMAN_GATE. Without this line a single-file
# deletion in ordinary source falls through to AUTO_FIX and is applied unreviewed.
req "commands/god-review.md" "comes from the \`dead-code-conservatism\` lens or recommends deleting code"
req "commands/god-review.md" "not a deletion, not deferrable, not replayed."
L="commands/plan.md"
# plan.md's register carries no EXACTLY-count (the third explorer is conditional), so the
# register sentence and the same-message literal ARE the contract.
req "$L" "CRITICAL - research is a parallel fan-out"
req "$L" "in a SINGLE message"

# --- Codex effort is PINNED per lane, never inherited (2026-08-17) ---
# Until this date NOTHING anywhere set CODEX_EFFORT, so codex-exec.sh's effort branch was dead
# code and every Codex pass silently ran at whatever ~/.codex/config.toml happened to say. The
# failure was invisible: a lane running at the wrong effort returns a weaker review, not an error.
# These pins are the machine that keeps a caller from quietly dropping back to inheritance.
# NOTE the shape being pinned is the SAME-LINE env prefix. req() counts LINES, so a prefix that
# gets split onto its own line would still satisfy a naive grep while no longer applying to the
# command - hence the literal includes the trailing `bash `.
req "$X" 'CODEX_EFFORT="$EFFORT" CODEX_TIMEOUT_SECS=3600 bash ' 4
req "$L" 'CODEX_EFFORT="${SOL_EFFORT:-medium}" bash '
req "commands/mission.md" 'CODEX_EFFORT="${SOL_EFFORT:-medium}" bash '
req "commands/prepare-pr.md" 'CODEX_EFFORT="${SOL_EFFORT:-medium}" bash '
# plan.md runs TWO Codex lanes at DIFFERENT efforts on purpose: executability at xhigh (a missed
# dependency there costs a whole implementation round), value-critic at high. Pinning both is what
# stops the pair collapsing back into one lane, or into two lanes with the same prompt and effort -
# which is what it was before 2026-08-17 (two reviewers, byte-identical prompts, called independent).
# Pinned to lane A's exact invocation (incl. "$PROMPT_A"), Sol at SOL_EFFORT (owner 2026-11-17: medium, high when critical), NOT a bare effort prefix:
# plan.md's meta-reviewer also runs Codex at xhigh, and a generic pin would let that line satisfy
# this check even if the executability lane were deleted or dropped to another effort.
req "$L" 'CODEX_MODEL=gpt-6.2-sol CODEX_EFFORT="${SOL_EFFORT:-medium}" bash ~/.claude-dotfiles/scripts/codex-exec.sh "$PROMPT_A"'
# The DIRECT `codex exec` sites in codex-review.md (4 file/describe lenses + the Step 6 verify)
# deliberately do NOT take this prefix - they never read the variable. Do not "fix" them by adding one.

# --- codex-review MODEL is pinned to gpt-6.2-sol on every Codex call (mission rework, 2026-11-11) ---
# An unpinned lane runs whatever ~/.codex/config.toml names, and a weaker model returns a weaker
# review, not an error - the same silent shape as the effort pins above. Diff lanes take the env
# prefix (same-line, so it still applies to the command); direct sites take `exec -m`. Terra is a
# product model, never a code-review model: its absence is pinned in both casings.
req "$X" 'CODEX_MODEL=gpt-6.2-sol CODEX_EFFORT="$EFFORT" CODEX_TIMEOUT_SECS=3600 bash ' 4
req "$X" "exec -m gpt-6.2-sol -o " 5
req "$X" "| Model: gpt-6.2-sol | Codex-passes: N/4 | Claude-lenses: N/3 | Verified: [Y/N]"
absent "$X" "terra"
absent "$X" "Terra"
# Delta/ledger contract /mission parses (Step 0b + 6e). Dropping any leg silently turns a mission
# round into one that can never prove `tagged == blocking`.
req "$X" "Scope: <delta|full> base=<sha12> head=<sha12>"
req "$X" "TAG | <TYPE-KEY> | new|repeat | DESIGN|IMPL|PROOF | <area> | <one line>"
req "$X" "Verify: ok tagged=<t> blocking=<b> | Ledger: new=<n> repeat=<n> | Areas-new:"
req "$X" "Verify: failed"
req "$X" "Verify: deferred"
# An unresolved PHI/money/auth/OD-write risk is UNCERTAIN | BLOCKING and must count toward blocking=,
# or the mission writer banks the round clean (scripts/hooks/test-ledger-verify-count.sh runs the count).
req "$X" "mark it UNCERTAIN | BLOCKING, never NONBLOCKING"
req "$X" '(CONFIRMED|UNCERTAIN) \| BLOCKING'
req "$X" "| <severity correction or -> | <evidence>"
# A /mission round (--ledger or --verify) runs at high, final: no xhigh, no self-escalation (mission
# rework 2026-11-11). Without the pin, Step 0's one-shot escalation would quietly fire inside a loop.
req_before "$X" 'a /mission round: take the caller'"'"'s `--effort` (`medium`, or `high` for a `tier=high` part), default `medium`, final'
# Panel completeness per scope (plan 4.2): the code-round panel is 4 Codex + 3 Claude + the outer
# implementation-reviewer (the --with file) + verify. Plan rounds are /plan --mission's contract.
req "$X" "A mission code round is complete only with"

# --- /plan --mission and --roadmap (mission rework 2026-11-11, plan 3.1 + 4.3) ---
# bank-review scope=plan parses this round report; each literal below is a field it reads or a
# rule a silent drift would remove (a missing lane token reads as a complete panel).
req "$L" "--mission"
req "$L" "--roadmap"
req "$L" "Plan-review: round=<K> | Model: gpt-6.2-sol | Plan-lanes: N/4"
req "$L" "TAG | <TYPE-KEY> | new|repeat | DESIGN|IMPL|PROOF | <area> | <one line>"
req "$L" "Verify: ok tagged=<t> blocking=<b> | Ledger: new=<n> repeat=<n> | Areas-new:"
req "$L" "Design-new: <n> | Open-design: <n>"
req "$L" "## Builder notes"
req "$L" "[mission] RECIPE part=<N> v=<1|2> tier=<low|normal|high>"
absent "$L" "gpt-6-sol"
absent "$L" "terra"

# --- implement.md Step 3 (mission rework 5.1): NO_REVIEW skips only the WAVE GATE, never the
# same-tree chunk-parallel register, so /mission's parallel chunks still spawn in one message.
req_before "$I" "skip the WAVE GATE; Step 4's same-tree parallel register still applies"
absent "$I" "otherwise proceed serial"

# --- agents/*.md frontmatter: model + effort must be values the harness ACTUALLY honors ---
# PROVEN by live probe 2026-08-17, not assumed: frontmatter `model:` and `effort:` are both
# honored at dispatch (a session at effort=medium dispatched a definition pinned `high` and the
# run recorded `high`), and a bare alias like `model: sonnet` is accepted.
#
# WHY THIS GUARD EXISTS: an UNRECOGNISED effort VALUE is discarded silently and falls back to the
# session default - identical in every observable way to having no key at all. The probe set
# `effort: banana` and got `medium` with NO error anywhere. So a typo here does not fail, it just
# quietly un-pins the agent, and the file still LOOKS configured. That is a silent failure in a
# shape that already recurred once (effort was added to 14 files in a single bulk edit), which is
# the bar this repo sets before adding a machine.
# Values per CHANGELOG.md:224-225. `max` is confirmed available on opus; availability on other
# models is UNTESTED, so this checks the vocabulary only, never the model/effort pairing.
_agents_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)/agents"
if [ -d "$_agents_dir" ]; then
    for _af in "$_agents_dir"/*.md; do
        [ -f "$_af" ] || continue
        _an="$(basename "$_af" .md)"
        # read ONLY the frontmatter block, so a body mention can never satisfy or trip this
        _fm="$(awk 'NR==1 && $0=="---"{inb=1;next} inb && $0=="---"{exit} inb' "$_af")"
        _am="$(printf '%s\n' "$_fm" | sed -n 's/^model: *//p' | head -1)"
        _ae="$(printf '%s\n' "$_fm" | sed -n 's/^effort: *//p' | head -1)"
        # An alias follows the current model; a pinned ID silently stays on an old one. A pin needs its
        # reason as a '#' comment on the line right after 'model:'.
        _why="$(printf '%s\n' "$_fm" | awk 'f{print; exit} /^model:/{f=1}')"
        case "$_am" in
            opus|sonnet|haiku|fable) ;;
            "") echo "lint-skill-contract: FAIL agents/$_an.md has no 'model:' in frontmatter (it would inherit the session silently)" >&2; fail=1 ;;
            claude-*) case "$_why" in
                    "#"*) ;;
                    *) echo "lint-skill-contract: FAIL agents/$_an.md pins model '$_am': use an alias (opus|sonnet|haiku|fable), or explain the pin in a '# ...' comment on the next line" >&2; fail=1 ;;
                esac ;;
            *)  echo "lint-skill-contract: FAIL agents/$_an.md model '$_am' is not a model: use opus|sonnet|haiku|fable" >&2; fail=1 ;;
        esac
        case "$_ae" in
            low|medium|high|xhigh|max) ;;
            "") echo "lint-skill-contract: FAIL agents/$_an.md has no 'effort:' in frontmatter (it would inherit the session silently)" >&2; fail=1 ;;
            *)  echo "lint-skill-contract: FAIL agents/$_an.md effort '$_ae' is not honored (low|medium|high|xhigh|max); an unknown value is DISCARDED silently" >&2; fail=1 ;;
        esac
    done
fi

[ $fail -eq 0 ] && echo "lint-skill-contract: OK"
exit $fail
