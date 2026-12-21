#!/bin/bash
# Runs the Bash blocks of command-steps/ as written. Starter shape and size are lint-skill-size.sh's job.
# Hermetic: fake HOME, throwaway git repo. bash 3.2 compatible.
set -u
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
TMP=$(mktemp -d "${TMPDIR:-/tmp}/starters-test.XXXXXX")
trap 'rm -rf "$TMP"' EXIT
pass=0; fail=0
check() { if [ "$2" = "$3" ]; then pass=$((pass+1)); else
    echo "FAIL: $1 (expected '$2' got '$3')" >&2; fail=$((fail+1)); fi; }

PC="$REPO/command-steps/pre-compact.md"
PCR="$REPO/command-steps/post-compact-resume.md"

# block <file> <literal> - the body of the first ```bash fence containing <literal>.
block() { python3 -c '
import re,sys,textwrap
for m in re.finditer(r"^( *)```bash\n(.*?)^ *```", open(sys.argv[1]).read(), re.M | re.S):
    body = textwrap.dedent(m.group(2))
    if sys.argv[2] in body: print(body, end=""); break
else: sys.exit("no block with " + sys.argv[2])' "$1" "$2"; }
# fill <block> <placeholder> <value> - what an agent does with the placeholder line.
fill() { python3 -c 'import sys; print(sys.argv[1].replace(sys.argv[2], sys.argv[3], 1))' "$1" "$2" "$3"; }

NASTY='Next: say "it'\''s $5 `now`" $1 $(touch '"$TMP"'/pwned) \ *
second line'
for pair in "$PC|__TYPED_ARGUMENTS__|ARGUMENTS" "$PCR|__TYPED_SESSION_ID__|ARG_SID"; do
    IFS='|' read -r file ph var <<<"$pair"
    for value in "$NASTY" "" "aaaa-bbbb"; do
        script="$(fill "$(block "$file" "$ph")" "$ph" "$value")
printf '%s' \"\$$var\""
        for sh in /bin/bash zsh; do
            command -v "$sh" >/dev/null || continue
            check "$var round-trips under $sh" "$value" "$("$sh" -c "$script")"
        done
    done
done
check "typed text is never executed" "no" "$([ -e "$TMP/pwned" ] && echo yes || echo no)"

# A window that opens a starter from disk sees the placeholder unfilled; both must say what to do then.
for name in pre-compact post-compact-resume; do
    check "$name starter covers an unfilled placeholder" "1" \
        "$(grep -c 'unfilled placeholder.*carry them over exactly' "$REPO/commands/$name.md")"
done

# The resume delimiter must hold a character no valid session id can, or an id could close the heredoc.
delim="$(block "$PCR" __TYPED_SESSION_ID__ | sed -n "s/.*<<'\([^']*\)'.*/\1/p")"
check "resume delimiter cannot be a valid id" "invalid" \
    "$(printf '%s' "$delim" | grep -q '[^A-Za-z0-9_-]' && echo invalid || echo "valid:$delim")"

# --- the resume block hands step2.sh exactly the typed id --------------------------------------
STUB="$TMP/stubhome/.claude-dotfiles/scripts/hooks"; mkdir -p "$STUB"
printf 'printf "got=[%%s] n=%%s" "$1" "$#"\n' > "$STUB/post-compact-resume-step2.sh"
id="aaaabbbb-1111-2222-3333-444455556666"
script="$(fill "$(block "$PCR" __TYPED_SESSION_ID__)" __TYPED_SESSION_ID__ "$id")
$(block "$PCR" 'bash "$HOME/.claude-dotfiles/scripts/hooks/post-compact-resume-step2.sh"')"
check "step2.sh receives the exact id" "got=[$id] n=1" "$(HOME="$TMP/stubhome" bash -c "$script")"

# --- Step 3.B, run as written ----------------------------------------------------------------
FAKE="$TMP/home"; WORK="$TMP/work"; SID="11111111-2222-3333-4444-555555555555"
mkdir -p "$FAKE/.claude/chains" "$WORK"; ln -s "$REPO" "$FAKE/.claude-dotfiles"
git init -q "$WORK"
ARGS_BLOCK="$(block "$PC" __TYPED_ARGUMENTS__)"
STEP3B="$(block "$PC" 'SID_RESOLVED=')"
run3b() { ( cd "$WORK" && HOME="$FAKE" CLAUDE_SESSION_ID="$SID" bash -c "$1" 2>&1 ); }
field() { printf '%s\n' "$1" | sed -n "s/^$2=//p" | tail -n 1; }

out=$(run3b "$STEP3B"); rc=$?
check "Step 3.B without the typed arguments refuses" "nonzero:0" \
    "$([ "$rc" -ne 0 ] && echo nonzero || echo zero):$(ls "$FAKE/.claude/chains" | wc -l | tr -d ' ')"
step9="$(block "$PC" 'ARM_SCRIPT=')"
check "Step 9.0 without the typed arguments refuses" "nonzero" \
    "$(HOME="$FAKE" bash -c "$step9" >/dev/null 2>&1 && echo zero || echo nonzero)"

out=$( SID=99999999-2222-3333-4444-555555555555; run3b "$(fill "$ARGS_BLOCK" __TYPED_ARGUMENTS__ "")
$STEP3B" ); rc=$?
check "no typed arguments: Step 3.B runs, first link, no north star" "0:1:" \
    "$rc:$(field "$out" CHAIN_SEQ):$(field "$out" CHAIN_NORTH_STAR)"

out=$(run3b "$(fill "$ARGS_BLOCK" __TYPED_ARGUMENTS__ "quick no-mission Next: say \"it's \$5 \`now\`\"")
$STEP3B")
check "first link: north star is the typed text minus tokens" "Next: say \"it's \$5 \`now\`\"" "$(field "$out" CHAIN_NORTH_STAR)"

# Ledger recovery: the awk code Claude Code used to overwrite when it lived in commands/.
printf '%s\n' \
    "t	seq=2	a	b	c	d	e	f	north_star_first_120=old goal" \
    "t	seq=7	a	b	c	d	e	f	north_star_first_120=ship the thing" > "$FAKE/.claude/chains/$SID.log"
echo 'not json' > "$FAKE/.claude/chains/$SID.json"
out=$(run3b "$(fill "$ARGS_BLOCK" __TYPED_ARGUMENTS__ "no-mission")
$STEP3B")
check "corrupt manifest: seq recovered from the ledger" "8" "$(field "$out" CHAIN_SEQ)"
check "corrupt manifest: goal recovered from the ledger" "ship the thing" "$(field "$out" CHAIN_NORTH_STAR)"

echo "test-command-starters: $pass passed, $fail failed"
[ $fail -eq 0 ]
