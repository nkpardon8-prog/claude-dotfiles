#!/usr/bin/env bash
# Delivery test for Terminal.app windows: the Stop hook and the detached helper against a fake
# Claude prompt box. A throwaway HOME, a stub osascript, and a fake `claude` on its own pty (see
# lib/test-fake-claude.sh): the real osascript is never run, so no keystroke reaches any window.
#
# The stub behaves like Terminal + Claude 2.1.353 (measured): `do script` ALWAYS appends a Return; a
# backslash before that Return makes it a newline; DEL deletes one character; Return on an empty box
# or on the grey suggestion does nothing; cancelling a compaction writes nothing to the transcript
# and puts "/compact" back in the box. What Claude receives is recorded in $SUBMITTED.
#
# Exits 0 if all assertions pass, non-zero otherwise.

set -u
ROOT="${HOOKS_UNDER_TEST:-$(cd "$(dirname "$0")" && pwd)}"
# shellcheck source=lib/test-fake-claude.sh
. "$(cd "$(dirname "$0")" && pwd)/lib/test-fake-claude.sh"

PASS=0
FAIL=0
expect() { if [ "$2" = "1" ]; then PASS=$((PASS+1)); printf '  PASS  %s\n' "$1"; else FAIL=$((FAIL+1)); printf '  FAIL  %s\n' "$1"; sed 's/^/        /' "$LOG" "$STUB/writes"; fi; }

T=$(mktemp -d)
cleanup() {
  fake_claude_stop
  delivery_running "${SP:-/nonexistent}" && kill "$(delivery_pid "$LOG")" 2>/dev/null
  chflags nouchg "${SP:-/nonexistent}" 2>/dev/null
  rm -rf "$T"
}
trap cleanup EXIT

export HOME="$T/home"
mkdir -p "$HOME/.claude/progress" "$HOME/.claude/logs" "$HOME/.claude/projects/proj"
LOG="$HOME/.claude/logs/auto-compact.log"
SID="TERMSMOKE-$$"
SP="$HOME/.claude/progress/auto-compact-$SID.json"
export STUB="$T/stub" TRANSCRIPT="$HOME/.claude/projects/proj/session.jsonl"
SUBMITTED="$STUB/submitted"

cat > "$T/osascript" <<'STUBEOF'
#!/usr/bin/env python3
import json, os, subprocess, sys, time
D = os.environ["STUB"]
script, args = sys.stdin.read(), sys.argv[2:]
def path(n): return os.path.join(D, n)
def get(n, default=""):
    try: return open(path(n)).read()
    except OSError: return default
def put(n, s): open(path(n), "w").write(s)
def add(n, s): open(path(n), "a").write(s + "\n")
def tx(**d): open(os.environ["TRANSCRIPT"], "a").write(json.dumps(d, separators=(",", ":")) + "\n")
def user(s, **k): tx(type="user", message={"role": "user", "content": s}, **k)
def ran(q):
    name, _, args = q.partition(" ")
    user("<command-message>%s</command-message>\n<command-name>%s</command-name>\n<command-args>%s</command-args>" % (name[1:], name, args))
RULE = "─" * 40

def shown():
    compacting = os.path.exists(path("compacting"))
    box = get("box")
    if not box and not compacting: box = get("ghost")
    above = "✶ Compacting conversation… (1s · ↓ 3 tokens)" if compacting else get("above")
    rows = box.split("\n")
    return "\n".join(["old output", above, "", RULE, "❯\u00a0" + rows[0], *["  " + r for r in rows[1:]], RULE,
                      "  ⏵⏵ auto mode on" + (" · esc to interrupt" if compacting else ""), ""])

def finish_compaction():
    time.sleep(float(os.environ.get("STUB_COMPACT_SEC", "1")))
    while get("hold-until-resume") and not get("queue") and not get("tab-gone"): time.sleep(0.05)
    if not os.path.exists(path("compacting")): return
    os.remove(path("compacting"))
    if get("boundary-first"): return
    if get("cancel"):
        put("box", "/compact  <optional custom summarization instructions>"); return
    tx(type="system", subtype="compact_boundary", content="Conversation compacted")
    user("This session is being continued from a previous conversation", isCompactSummary=True)
    user("<local-command-caveat>x</local-command-caveat>", isMeta=True)
    user("<command-name>/compact</command-name>")
    if get("resume-lost"): user("Then run %s" % get("queue")); return
    for q in get("queue").splitlines():
        tx(type="queue-operation", operation="dequeue")
        ran(q)
    put("queue", "")

def submit(text):
    if not text.strip(): return
    add("submitted", text.strip().replace("\n", "\\n"))
    if os.path.exists(path("compacting")):
        add("queue", text.strip()); tx(type="queue-operation", operation="enqueue", content=text.strip())
    elif text.strip() == "/compact":
        put("compacting", "1")
        if get("boundary-first"): tx(type="system", subtype="compact_boundary", content="Conversation compacted")
        subprocess.Popen([sys.executable, __file__, "--finish"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    elif text.startswith("/"): ran(text.strip())
    else: user(text.strip())

def do_script(payload):
    add("writes", json.dumps(payload))
    box = get("box")
    for c in payload: box = box[:-1] if c == "\x7f" else box + c
    if box.endswith("\\"): put("box", box[:-1] + "\n"); return
    n = int(get("returns", "0")) + 1; put("returns", str(n))
    if n <= int(os.environ.get("STUB_RETURNS_LOST", "0")): put("box", box); return
    put("box", ""); submit(box)

if "--finish" in sys.argv: finish_compaction(); sys.exit()
if not args or args[0] != get("tty") or os.path.exists(path("tab-gone")): print("no-tab"); sys.exit()
if len(args) == 1: print(shown() + "."); sys.exit()
if get("slow-write"): put("write-started", "1"); time.sleep(float(get("slow-write")))
if os.path.exists(path("owner-types-first")):   # the owner's key lands between our look and our write
    put("box", get("box") + get("owner-types-first")); os.remove(path("owner-types-first"))
if 'do script "/compact"' in script:            # the old hook: both lines, unconditionally
    do_script("/compact"); do_script("/post-compact-resume " + args[2]); print("fired+queued-resume")
elif shown().split("\n❯")[-1].startswith(args[1]): do_script(args[2]); print("typed")
else: print("changed")
STUBEOF
chmod +x "$T/osascript"

export AUTO_COMPACT_TEST_NO_FIRE=1 AUTO_COMPACT_TEST_OSASCRIPT="$T/osascript"
export AUTO_COMPACT_POLL_SEC=0.2 AUTO_COMPACT_KEY_GAP_SEC=0.1 AUTO_COMPACT_LOOK_SEC=2
export AUTO_COMPACT_GHOST_WAIT_SEC=1 AUTO_COMPACT_READY_TIMEOUT_SEC=8 AUTO_COMPACT_BOX_TIMEOUT_SEC=2 AUTO_COMPACT_COMPACT_TIMEOUT_SEC=8
export AUTO_COMPACT_RESUME_DELAY_SEC=0.2 AUTO_COMPACT_ACCEPT_SEC=2 AUTO_COMPACT_CONFIRM_SEC=5
unset PANE_PANEL_ID PANE_RUNPANE_BIN TERM_PROGRAM TMUX STY CLAUDE_CODE_SESSION_ID
export CLAUDE_SESSION_ID="$SID"

arm() { in_fake_claude "$ROOT/arm-auto-compact.sh" "" "nonce-$$" </dev/null; }
stop_hook() { printf '{"session_id":"%s","transcript_path":"%s"}' "$SID" "$TRANSCRIPT" | in_fake_claude "$@" "$ROOT/auto-compact-after-pre-compact.sh"; }
turn_starts() { printf '%s\n' '{"type":"user","message":{"role":"user","content":"next"}}' >> "$TRANSCRIPT"; }
turn_ends() { printf '%s\n' '{"type":"assistant","message":{"role":"assistant","content":"done"}}' '{"type":"system","subtype":"turn_duration"}' >> "$TRANSCRIPT"; }
helper_pid() { delivery_pid "$LOG"; }
dispatched() { grep -c deliver-dispatched "$LOG"; }
wait_for() { local i=0; until eval "$1"; do i=$((i+1)); [ "$i" -ge "${WAIT_TRIES:-200}" ] && return 1; sleep 0.1; done; }
wait_helper() { wait_for '! delivery_running "$SP"'; wait_for '[ ! -f "$STUB/compacting" ]'; }
submitted() { grep -cxF -- "$1" "$SUBMITTED" 2>/dev/null; }
pairs() { printf '%s+%s' "$(submitted /compact)" "$(submitted "/post-compact-resume $SID")"; }
writes() { wc -l < "$STUB/writes" 2>/dev/null | tr -d ' '; }
logged() { grep -qE -- "$1" "$LOG" 2>/dev/null && echo 1; }
reset() {
  fake_claude_stop; chflags nouchg "$SP" 2>/dev/null; rm -rf "$STUB" "$SP" "$SP".*; mkdir -p "$STUB"
  touch "$SUBMITTED" "$STUB/writes"; : > "$LOG"; : > "$TRANSCRIPT"; turn_ends
  fake_claude_start "$T"; printf '%s' "$FAKE_CLAUDE_TTY" > "$STUB/tty"
}

echo "== happy path: exactly one /compact and one resume =="
reset; arm
expect "armed for this tty" "$(grep -q "\"target_tty\":\"$FAKE_CLAUDE_TTY\"" "$SP" && echo 1)"
stop_hook; expect "hook exit 0" "$([ $? = 0 ] && echo 1)"
expect "the hook itself types nothing" "$([ "$(writes)" = 0 ] && echo 1)"
wait_helper
expect "one /compact, one resume" "$([ "$(pairs)" = 1+1 ] && echo 1)"
expect "nothing else was submitted" "$([ "$(wc -l < "$SUBMITTED" | tr -d ' ')" = 2 ] && echo 1)"
expect "/compact accepted before the resume was typed" "$(awk '/deliver-compact-accepted/{a=NR} /deliver-resume-queued/{r=NR} END{exit !(a && r && a<r)}' "$LOG" && echo 1)"
expect "compaction and resume confirmed from the transcript" "$([ -n "$(logged deliver-compact-confirmed)" ] && logged deliver-resume-confirmed)"
expect "nothing of this arming left, lock free" "$([ ! -e "$SP" ] && [ ! -e "$SP.consumed" ] && ! delivery_running "$SP" && echo 1)"
stop_hook; wait_helper
expect "the next Stop types nothing" "$([ "$(pairs)" = 1+1 ] && echo 1)"

echo "== owner's draft in the box: our text taken back out, never submitted, owner told =="
reset; arm; printf 'half-typed thought' > "$STUB/box"
stop_hook; wait_helper
expect "draft kept, plus one empty line; nothing submitted" "$([ "$(cat "$STUB/box"; echo .)" = "half-typed thought
." ] && [ ! -s "$SUBMITTED" ] && echo 1)"
expect "recognised as a draft" "$(logged 'deliver-draft-detected')"
expect "notified with the exact commands" "$(logged "notify .*/compact .*/post-compact-resume $SID")"
n=$(writes); rm -f "$STUB/box"; stop_hook; wait_helper
expect "that arming is spent: a later Stop types nothing" "$([ "$(writes)" = "$n" ] && [ "$(dispatched)" = 1 ] && echo 1)"

echo "== a draft still being typed is not touched =="
reset; arm; printf 'a' > "$STUB/box"; AUTO_COMPACT_GHOST_WAIT_SEC=4 AUTO_COMPACT_BOX_TIMEOUT_SEC=3 stop_hook
for _k in b c d e f g h; do sleep 0.4; printf '%s' "$_k" >> "$STUB/box"; done; wait_helper
expect "nothing written" "$([ "$(writes)" = 0 ] && [ "$(cat "$STUB/box")" = abcdefgh ] && logged 'reason=box-not-empty')"

echo "== a draft with a blank first row and a typed divider is not an empty box =="
reset; arm; printf '\n──────────' > "$STUB/box"; AUTO_COMPACT_READY_TIMEOUT_SEC=2 stop_hook; wait_helper
expect "nothing written" "$([ "$(writes)" = 0 ] && echo 1)"

echo "== Claude's grey suggestion: replaced by our text, delivered =="
reset; arm; printf 'lmk when the canvas is ready' > "$STUB/ghost"; stop_hook; wait_helper
expect "one pair, suggestion never submitted" "$([ "$(pairs)" = 1+1 ] && [ "$(wc -l < "$SUBMITTED" | tr -d ' ')" = 2 ] && echo 1)"
expect "logged as a suggestion" "$(logged deliver-suggestion-replaced)"

echo "== the known placeholder is an empty box =="
reset; arm; printf 'Try "how does <filepath> work?"' > "$STUB/ghost"; stop_hook; wait_helper
expect "delivered one pair" "$([ "$(pairs)" = 1+1 ] && echo 1)"

echo "== owner starts typing between our look and our write =="
reset; arm; printf 'hi' > "$STUB/owner-types-first"; stop_hook; wait_helper
expect "nothing joined or submitted" "$([ ! -s "$SUBMITTED" ] && [ "$(cat "$STUB/box")" = hi ] && echo 1)"
reset; arm; printf 'hi' > "$STUB/owner-types-first"; AUTO_COMPACT_BOX_TIMEOUT_SEC=8 stop_hook
wait_for '[ -n "$(logged "screen=box-text")" ]'; rm -f "$STUB/box"; wait_helper
expect "nothing had been written, so it still delivers once the box is empty" "$([ "$(pairs)" = 1+1 ] && echo 1)"

echo "== a /compact is already queued: ours is not added =="
reset; arm
printf '%s\n' '{"type":"queue-operation","operation":"enqueue","content":"/compact"}' >> "$TRANSCRIPT"
stop_hook
wait_for '[ -n "$(logged "wait=.*busy")" ]'
expect "waits while it is queued" "$([ "$(writes)" = 0 ] && echo 1)"
printf '%s\n' '{"type":"queue-operation","operation":"dequeue"}' '{"type":"system","subtype":"compact_boundary"}' >> "$TRANSCRIPT"
wait_helper
expect "that compaction counts: nothing typed, sentinel retired" "$([ "$(writes)" = 0 ] && [ ! -f "$SP" ] && echo 1)"

echo "== a line queued during the turn that just ended is still waiting: two end records, one turn =="
reset; arm; turn_starts
printf '%s\n' '{"type":"assistant","message":{"role":"assistant","content":"done"}}' '{"type":"queue-operation","operation":"enqueue","content":"next"}' \
  '{"type":"system","subtype":"stop_hook_summary"}' '{"type":"system","subtype":"turn_duration"}' >> "$TRANSCRIPT"
AUTO_COMPACT_READY_TIMEOUT_SEC=2 stop_hook; wait_helper
expect "nothing typed" "$([ "$(writes)" = 0 ] && logged 'reason=never-idle')"

QUEUED='{"type":"queue-operation","operation":"enqueue","content":"next"}'
TAKEN='{"type":"queue-operation","operation":"dequeue"}'
echo "== two lines queued, one taken, its turn ends: the other is still waiting =="
reset; arm; printf '%s\n' "$QUEUED" "$QUEUED" '{"type":"system","subtype":"turn_duration"}' "$TAKEN" >> "$TRANSCRIPT"; turn_starts; turn_ends
AUTO_COMPACT_READY_TIMEOUT_SEC=2 stop_hook; wait_helper
expect "nothing typed" "$([ "$(writes)" = 0 ] && logged 'reason=never-idle')"

echo "== what empties the queue: each item taken or removed, popAll, or a restarted Claude =="
for _emptied in "$TAKEN
{\"type\":\"queue-operation\",\"operation\":\"remove\",\"content\":\"next\",\"reason\":\"absorbed_mid_turn\"}" \
  '{"type":"queue-operation","operation":"popAll","content":"next"}' \
  '{"type":"attachment","attachment":{"type":"hook_success","hookEvent":"SessionStart","hookName":"SessionStart:resume"}}'; do
  reset; arm; printf '%s\n' "$QUEUED" "$QUEUED" "$_emptied" >> "$TRANSCRIPT"; turn_starts; turn_ends
  stop_hook; wait_helper
  expect "delivered after: $(printf '%s' "$_emptied" | tail -1 | cut -c1-70)" "$([ "$(pairs)" = 1+1 ] && echo 1)"
done

notice() { printf '{"type":"queue-operation","operation":"%s","content":"<task-notification>\\n<tool-use-id>%s</tool-use-id>"}\n' "$1" "$2"; }
STARTED_HERE='{"type":"assistant","message":{"role":"assistant","content":[{"type":"tool_use","id":"toolu_ours","name":"Bash"}]}}'
echo "== a finished-job notice for a subagent waits in this queue until that subagent takes it: not ours to wait for =="
reset; arm; { printf '%s\n' "$STARTED_HERE"; notice enqueue toolu_helper; } >> "$TRANSCRIPT"; turn_starts; turn_ends
stop_hook; wait_helper
expect "delivered" "$([ "$(pairs)" = 1+1 ] && echo 1)"

echo "== a notice for a job this session started, still waiting beside one a subagent took: nothing typed =="
reset; arm; { printf '%s\n' "$STARTED_HERE"; notice enqueue toolu_ours; notice enqueue toolu_helper; notice remove toolu_helper; } >> "$TRANSCRIPT"; turn_starts; turn_ends
AUTO_COMPACT_READY_TIMEOUT_SEC=2 stop_hook; wait_helper
expect "nothing typed" "$([ "$(writes)" = 0 ] && logged 'reason=never-idle')"

echo "== a transcript that does not say idle: nothing typed =="
reset; arm; : > "$TRANSCRIPT"; AUTO_COMPACT_READY_TIMEOUT_SEC=2 stop_hook; wait_helper
expect "nothing typed" "$([ "$(writes)" = 0 ] && logged 'reason=never-idle')"

echo "== Stops and a re-arm while a delivery is pending =="
reset; arm; turn_starts; stop_hook; cp "$SP" "$T/armed.json"
stop_hook; in_fake_claude bash -c '"$0" "" other-nonce > "$1"' "$ROOT/arm-auto-compact.sh" "$T/arm.out" </dev/null; stop_hook
expect "still the same single helper" "$([ "$(dispatched)" = 1 ] && delivery_running "$SP" && echo 1)"
expect "re-arm wrote nothing and says it is already armed" "$(cmp -s "$SP" "$T/armed.json" && grep -q '^armed (already' "$T/arm.out" && echo 1)"
expect "nothing typed while the turn runs" "$([ "$(writes)" = 0 ] && echo 1)"
turn_ends
wait_for '[ -f "$STUB/compacting" ]'; stop_hook; arm; stop_hook
expect "re-arm after /compact went in writes no new sentinel" "$([ ! -e "$SP" ] && echo 1)"
wait_helper; stop_hook; wait_helper
expect "one pair in total" "$([ "$(pairs)" = 1+1 ] && echo 1)"

echo "== compaction cancelled by the user (nothing on disk) =="
reset; arm; echo 1 > "$STUB/cancel"; export AUTO_COMPACT_RESUME_DELAY_SEC=3; stop_hook; wait_helper
export AUTO_COMPACT_RESUME_DELAY_SEC=0.2
expect "recognised as stopped" "$(logged 'deliver-gave-up .*reason=compaction-stopped')"
expect "no resume typed" "$([ "$(pairs)" = 1+0 ] && echo 1)"
stop_hook; wait_helper
expect "later Stops do not retry" "$([ "$(pairs)" = 1+0 ] && echo 1)"

echo "== Return lost: our text is cleared, /compact is never typed again =="
reset; arm; STUB_RETURNS_LOST=1 stop_hook; wait_helper; stop_hook; wait_helper
expect "typed once, box empty again" "$([ "$(grep -c '/compact' "$STUB/writes")" = 1 ] && [ ! -s "$STUB/box" ] && logged 'deliver-clear .*result=cleared')"
expect "gave up, owner told" "$([ -n "$(logged 'deliver-gave-up .*reason=compact-not-accepted')" ] && logged 'notify ')"
expect "nothing submitted" "$([ "$(pairs)" = 0+0 ] && echo 1)"

echo "== boundary written before the spinner was seen: still confirmed, still resumed =="
reset; arm; echo 1 > "$STUB/boundary-first"; stop_hook; wait_helper
expect "accepted, confirmed, one pair" "$([ "$(pairs)" = 1+1 ] && logged deliver-compact-confirmed)"

echo "== the resume is only mentioned after the boundary, not run =="
reset; arm; echo 1 > "$STUB/resume-lost"; AUTO_COMPACT_CONFIRM_SEC=2 STUB_COMPACT_SEC=4 stop_hook; wait_helper
expect "not taken as proof, owner told" "$([ -z "$(logged deliver-resume-confirmed)" ] && [ -n "$(logged deliver-resume-unconfirmed)" ] && logged 'notify ')"

echo "== compaction finishes before the resume is typed: it is typed at the idle prompt =="
reset; arm; AUTO_COMPACT_RESUME_DELAY_SEC=2 STUB_COMPACT_SEC=0.5 stop_hook; wait_helper
expect "one pair, resume seen running" "$([ "$(pairs)" = 1+1 ] && logged deliver-resume-confirmed)"

echo "== the owner starts a message while compaction runs: the resume does not touch it =="
reset; arm; AUTO_COMPACT_RESUME_DELAY_SEC=1 STUB_COMPACT_SEC=3 stop_hook
wait_for '[ -f "$STUB/compacting" ]'; printf 'also check the' > "$STUB/box"; wait_helper
expect "message untouched, only /compact submitted, owner told" "$([ "$(cat "$STUB/box")" = "also check the" ] && [ "$(pairs)" = 1+0 ] && [ -n "$(logged 'deliver-resume-skipped')" ] && logged 'notify ')"

echo "== a queued line followed by 600 KB of transcript still counts =="
reset; arm; printf '%s\n' '{"type":"queue-operation","operation":"enqueue","content":"later"}' >> "$TRANSCRIPT"
python3 -c 'import json; print(json.dumps({"type":"assistant","message":{"role":"assistant","content":"x"*600000}}))' >> "$TRANSCRIPT"
printf '%s\n' '{"type":"system","subtype":"turn_duration"}' >> "$TRANSCRIPT"
AUTO_COMPACT_READY_TIMEOUT_SEC=2 stop_hook; wait_helper
expect "nothing typed while it waits" "$([ "$(writes)" = 0 ] && echo 1)"

echo "== consuming keeps the time the sentinel was armed =="
reset; arm; touch -t 202601010000 "$SP"; STUB_COMPACT_SEC=2 stop_hook; wait_for '[ -f "$STUB/compacting" ]'
expect "same mtime once consumed" "$([ "$(stat -f %Sm -t %Y%m%d%H%M "$SP.consumed")" = 202601010000 ] && echo 1)"
wait_helper

echo "== the lock file cannot be opened: not armed =="
reset; mkdir "$SP.lock"; in_fake_claude bash -c '"$0" "" n1 > "$1"' "$ROOT/arm-auto-compact.sh" "$T/arm.out" </dev/null
expect "says NOT armed, writes no sentinel" "$([ ! -e "$SP" ] && grep -q '^NOT armed' "$T/arm.out" && echo 1)"

echo "== the sentinel cannot be consumed (disk or permission): nothing typed =="
reset; arm; chflags uchg "$SP"; stop_hook; wait_helper
expect "nothing written" "$([ "$(writes)" = 0 ] && echo 1)"
expect "owner told" "$([ -n "$(logged 'reason=sentinel-not-consumed')" ] && logged 'notify ')"
chflags nouchg "$SP"

echo "== helper killed right after consuming the sentinel: a later Stop types nothing =="
reset; arm; echo 2 > "$STUB/slow-write"; stop_hook
wait_for '[ -e "$STUB/write-started" ]'; kill -9 "$(helper_pid)"; wait_for '[ "$(writes)" != 0 ]'; rm -f "$STUB/slow-write"
stop_hook; wait_helper
expect "no second helper, only the write already under way, nothing submitted" "$([ "$(dispatched)" = 1 ] && [ "$(writes)" = 1 ] && [ ! -s "$SUBMITTED" ] && echo 1)"

echo "== helper killed while compacting: a later Stop types nothing =="
reset; arm; export STUB_COMPACT_SEC=4; stop_hook
wait_for '[ -f "$STUB/compacting" ]'; kill -9 "$(helper_pid)"; wait_for '[ ! -f "$STUB/compacting" ]'; unset STUB_COMPACT_SEC
stop_hook; wait_helper
expect "no second /compact, no second helper" "$([ "$(submitted /compact)" = 1 ] && [ "$(dispatched)" = 1 ] && echo 1)"
in_fake_claude bash -c '"$0" "" "$2" > "$1"' "$ROOT/arm-auto-compact.sh" "$T/arm.out" "nonce-$$" </dev/null
expect "the spent nonce cannot arm again" "$([ ! -e "$SP" ] && grep -q '^NOT armed' "$T/arm.out" && echo 1)"
chmod 000 "$SP.consumed"
in_fake_claude bash -c '"$0" "" fresh-nonce > "$1"' "$ROOT/arm-auto-compact.sh" "$T/arm.out" </dev/null
expect "a consumed record that cannot be read refuses to arm" "$([ ! -e "$SP" ] && grep -q '^NOT armed' "$T/arm.out" && echo 1)"
chmod 600 "$SP.consumed"
in_fake_claude bash -c '"$0" "" fresh-nonce > "$1"' "$ROOT/arm-auto-compact.sh" "$T/arm.out" </dev/null
expect "a fresh nonce can" "$([ -f "$SP" ] && grep -q '^armed' "$T/arm.out" && echo 1)"

echo "== identity changed between Stop and typing =="
reset; arm; turn_starts; stop_hook; wait_for '[ -n "$(logged "wait=")" ]'
fake_claude_stop; fake_claude_start "$T"; printf '%s' "$FAKE_CLAUDE_TTY" > "$STUB/tty"; turn_ends; wait_helper
expect "nothing written to whatever runs there now" "$([ "$(writes)" = 0 ] && echo 1)"
expect "logged identity-changed" "$(logged 'reason=identity-changed')"

echo "== tab gone =="
reset; arm; turn_starts; stop_hook; wait_for '[ -n "$(logged "wait=")" ]'; touch "$STUB/tab-gone"; turn_ends; wait_helper
expect "nothing written, nothing submitted" "$([ "$(writes)" = 0 ] && [ ! -s "$SUBMITTED" ] && echo 1)"

echo "== disarmed while waiting =="
reset; arm; turn_starts; stop_hook; in_fake_claude "$ROOT/arm-auto-compact.sh" no-auto-compact </dev/null; turn_ends; wait_helper
expect "nothing typed after the opt-out" "$([ "$(writes)" = 0 ] && echo 1)"

echo "== two Stops at the same moment: one helper, one pair =="
for _round in 1 2 3; do
  reset; arm; echo 1 > "$STUB/hold-until-resume"
  printf '{"session_id":"%s","transcript_path":"%s"}' "$SID" "$TRANSCRIPT" > "$T/stop.json"
  in_fake_claude bash -c '"$0" < "$1" & "$0" < "$1" & wait' "$ROOT/auto-compact-after-pre-compact.sh" "$T/stop.json" </dev/null
  wait_helper
  expect "round $_round: one helper" "$([ "$(dispatched)" = 1 ] && echo 1)"
  expect "round $_round: one pair" "$([ "$(pairs)" = 1+1 ] && echo 1)"
done

echo "== a Stop hook that is not a child of any claude =="
reset; arm
perl -MPOSIX -e 'exit if fork; POSIX::setsid(); sleep 1; open STDIN, "<", shift; exec @ARGV' "$T/stop.json" "$ROOT/auto-compact-after-pre-compact.sh"
wait_for '[ -n "$(logged "abort sid=")" ]'
expect "aborts, sentinel kept, nothing written" "$([ -f "$SP" ] && [ "$(writes)" = 0 ] && logged 'reason=own-claude-unresolved')"

echo "== AUTO_COMPACT_TEST_NO_FIRE without a stub: no helper =="
reset; arm; stop_hook env -u AUTO_COMPACT_TEST_OSASCRIPT
expect "logged test-no-fire, sentinel kept, nothing written" "$([ -f "$SP" ] && [ "$(writes)" = 0 ] && logged "test-no-fire sid=$SID tty=$FAKE_CLAUDE_TTY")"

echo "== AUTO_COMPACT_TEST_NO_FIRE with a stub that resolves outside the temp dirs: no helper =="
reset; arm; ln -sf /usr/bin/true "$T/not-a-stub"; stop_hook env AUTO_COMPACT_TEST_OSASCRIPT="$T/not-a-stub"
expect "refused, sentinel kept" "$([ -f "$SP" ] && [ "$(dispatched)" = 0 ] && logged test-no-fire)"

echo "== AUTO_COMPACT_TEST_NO_FIRE: the helper itself refuses the real osascript =="
reset; arm; ln -sf /usr/bin/osascript "$T/real-osascript"
env -u AUTO_COMPACT_TEST_OSASCRIPT "$ROOT/auto-compact-deliver.sh" terminal "$FAKE_CLAUDE_TTY" "$T/real-osascript" "$SID" "$SP" "$TRANSCRIPT" \
  "$FAKE_CLAUDE_PID" "$(ps -o lstart= -p "$FAKE_CLAUDE_PID")" "$FAKE_CLAUDE_TTY"
expect "refused" "$(logged 'deliver-helper abort .*reason=test-no-fire')"

echo
printf 'PASS: %d  FAIL: %d\n' "$PASS" "$FAIL"
[ "$FAIL" = "0" ]
