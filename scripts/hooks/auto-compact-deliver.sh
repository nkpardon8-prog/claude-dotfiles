#!/usr/bin/env bash
# Delivery helper for auto-compact: types `/compact`, then `/post-compact-resume <sid>`, into ONE
# session, through Terminal.app (osascript) or a Pane panel (runpane). Started detached by
# auto-compact-after-pre-compact.sh, so the Stop hook returns and Claude can go idle.
#
# Usage: auto-compact-deliver.sh <terminal|pane> <tty|panel_id> <osascript|runpane path> <sid> \
#          <sentinel> <transcript-or-empty> <claude_pid> <claude_start> <claude_tty> [pane_dir]
#
#   1. Wait until the session is truly idle for STABLE polls in a row: the transcript says the last turn
#      ended with nothing queued, the screen shows no spinner, and the prompt box is empty.
#   2. Consume the sentinel (atomic rename). It is permission for ONE delivery: if that fails, or it is
#      gone, nothing is typed; once consumed, no later Stop can type for this arming.
#   3. Type `/compact`, look at the box, and press Enter only if it holds exactly that.
#   4. Prove Claude ACCEPTED it: "Compacting conversation" on screen, or the transcript. Otherwise clear
#      our text, if we saw it appear and the box still holds exactly that, and give up. `/compact` is
#      never typed twice.
#   5. Accepted → type the resume once; Claude runs a line queued mid-compaction when it ends.
#   6. Confirm the compaction and the resume from the transcript. A compaction that stops without a
#      compact_boundary (cancelled: nothing is written, only the screen shows it) is not repeated.
#
# The sentinel is renamed back only when positively nothing was written, and the wait goes on.
# Every ending spends the arming; every unsuccessful one notifies the owner with the commands to run.
# Runs with the session's delivery lock on fd 9 (ac_lock_delivery), which the kernel frees at exit.
# Before every write: the claude this was started for is still that process, on that tty, in front.
#
# Terminal specifics (measured on Claude 2.1.353): `do script` always appends a Return, so text goes
# in with a trailing backslash, which makes that Return a newline; Enter is DEL + Return; clearing is
# one DEL per character. Each write re-reads the box in the same osascript call and does nothing when
# it changed since we judged it.
#
# Text in an idle box may be Claude's grey suggestion or the owner's draft; the screen cannot tell them
# apart, and Claude shows suggestions even when the setting is off. So our text goes in and is judged
# before Enter: a suggestion vanishes, a draft stays and gets our characters taken back out (that was a
# write, so it ends the delivery). In Terminal the text must first sit unchanged for GHOST_WAIT seconds,
# and a restored draft keeps one empty line at the cursor: the Return `do script` adds must not submit it.
#
# Accepted: an owner who types Claude's literal placeholder text reads as an empty box.
# Accepted: a box holding only spaces reads as empty.
# Accepted: a draft containing a pasted copy of Claude's own empty prompt box, at full width, reads as empty.
# Accepted: a draft left idle with the cursor in its middle, or a cursor moved in the second our text is in it,
#   can keep our text or lose characters; it is never submitted.
# Accepted: a key pressed in the milliseconds between the last check and the write.
# Accepted: an AppleScript call delayed so long that the tty went to another Claude tab with an identical box.
# Accepted: someone pointing the no-fire test variables at a copy of the real binary.
# Accepted: a killed helper's shell keeps the lock until its transport call times out (over-caution only).
# Accepted: another command quoting the exact resume tags and session id counts as our resume (hides a notice).
#
# Tunables (seconds of awake time unless noted): AUTO_COMPACT_POLL_SEC (1), _STABLE_POLLS (2, count),
# _READY_TIMEOUT_SEC (1800), _BOX_TIMEOUT_SEC (300, idle but text in the box), _KEY_GAP_SEC
# (0.8), _LOOK_SEC (5, our text must show), _ACCEPT_SEC (10), _RESUME_DELAY_SEC (5),
# _COMPACT_TIMEOUT_SEC (900), _CONFIRM_SEC (30, resume seen), _CALL_TIMEOUT_SEC (60, per tool call).

[ -z "${HOME:-}" ] && exit 0
set -u

ROOT="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=lib/auto-compact-sentinel.sh
. "$ROOT/lib/auto-compact-sentinel.sh"

VIA="${1:-}"; TARGET="${2:-}"; TOOL="${3:-}"; SID="${4:-}"; SENTINEL="${5:-}"; TRANSCRIPT="${6:-}"
CLAUDE_PID="${7:-}"; CLAUDE_START="${8:-}"; CLAUDE_TTY="${9:-}"; PANE_DIR="${10:-}"
CONSUMED="${SENTINEL}.consumed"
RESUME="/post-compact-resume $SID"

POLL="${AUTO_COMPACT_POLL_SEC:-1}"
STABLE="${AUTO_COMPACT_STABLE_POLLS:-2}"
READY_TIMEOUT="${AUTO_COMPACT_READY_TIMEOUT_SEC:-1800}"
BOX_TIMEOUT="${AUTO_COMPACT_BOX_TIMEOUT_SEC:-300}"
GHOST_WAIT="${AUTO_COMPACT_GHOST_WAIT_SEC:-20}"
KEY_GAP="${AUTO_COMPACT_KEY_GAP_SEC:-0.8}"
LOOK="${AUTO_COMPACT_LOOK_SEC:-5}"
ACCEPT="${AUTO_COMPACT_ACCEPT_SEC:-10}"
RESUME_DELAY="${AUTO_COMPACT_RESUME_DELAY_SEC:-5}"
COMPACT_TIMEOUT="${AUTO_COMPACT_COMPACT_TIMEOUT_SEC:-900}"
CONFIRM="${AUTO_COMPACT_CONFIRM_SEC:-30}"
CALL_TIMEOUT="${AUTO_COMPACT_CALL_TIMEOUT_SEC:-60}"
# An idle screen this many polls in a row, with no boundary, means the compaction stopped.
STOPPED_POLLS=5
CHANGES_MAX=3

# This arming is spent however the run ends.
trap 'rm -f "$SENTINEL" "$CONSUMED" 2>/dev/null' EXIT

bad_args() { ac_log "deliver-helper abort sid=$SID reason=$1"; exit 0; }
for _v in "$STABLE" "$READY_TIMEOUT" "$BOX_TIMEOUT" "$GHOST_WAIT" "$LOOK" "$ACCEPT" "$COMPACT_TIMEOUT" "$CONFIRM" "$CALL_TIMEOUT"; do
  case "$_v" in ''|*[!0-9]*) bad_args "bad-tunable value=$_v" ;; esac
done
for _v in "$POLL" "$KEY_GAP" "$RESUME_DELAY"; do
  case "$_v" in ''|*[!0-9.]*) bad_args "bad-tunable value=$_v" ;; esac
done
case "$VIA" in
  terminal) WHERE="tty=$TARGET"
            [ "$TARGET" = "$CLAUDE_TTY" ] || bad_args "bad-args $WHERE" ;;
  pane)     WHERE="delivery=pane panel=$TARGET"
            ac_validate_pane_panel_id "$TARGET" && [ -d "$PANE_DIR" ] || bad_args "bad-args $WHERE" ;;
  *)        bad_args "bad-args via=$VIA" ;;
esac
{ [ -n "$SID" ] && [ -x "$TOOL" ]; } || bad_args "bad-args $WHERE"
if [ -n "${AUTO_COMPACT_TEST_NO_FIRE:-}" ] && ! ac_is_test_stub "$TOOL"; then bad_args "test-no-fire $WHERE"; fi

# Transcript usable only if it is a regular .jsonl under ~/.claude/projects (path came from the
# Stop-hook payload; re-checked here because this is a separate process).
case "$TRANSCRIPT" in
  "$HOME"/.claude/projects/*.jsonl) { [ -f "$TRANSCRIPT" ] && [ ! -L "$TRANSCRIPT" ]; } || TRANSCRIPT="" ;;
  *) TRANSCRIPT="" ;;
esac

# Seconds the Mac has been awake (CLOCK_UPTIME_RAW): a lid closed mid-wait must not use up a timeout.
now() { perl -MTime::HiRes=clock_gettime -e 'print int clock_gettime(8)'; }

# ------------------------------------------------------------------ transports
# <via>_read          → the screen as text; empty when it cannot be read
# <via>_type <text>   → put <text> in the box, not submitted
# <via>_enter         → submit the box
# <via>_clear <count> → delete <count> characters (and the newline our typing may have left)
# <via>_untype <count> → take <count> characters of ours out of the owner's draft, never submitting it
# Writers print typed | changed (positively nothing written) | failed (unknown).

# fd 9 closed: nothing a tool leaves running may keep the delivery lock.
call_tool() { perl -e 'alarm shift; exec @ARGV' "$CALL_TIMEOUT" "$TOOL" "$@" 2>/dev/null 9>&-; }
repeat() { local i; for ((i = 0; i < $2; i++)); do printf '%s' "$1"; done; }

rp() { call_tool "$@" --pane-dir "$PANE_DIR" --json; }
rp_write() {
  [ "$(rp panels input --panel "$TARGET" "$@" --yes | jq -r '.ok // false' 2>/dev/null)" = "true" ] && printf 'typed' || printf 'failed'
}
pane_read() { rp panels screen --panel "$TARGET" --limit 60 | jq -r 'select(.ok == true) | .text // ""' 2>/dev/null; }
pane_type() { rp_write --text "$1"; }
pane_enter() { rp_write --keys enter; }
pane_clear() { rp_write --keys "backspace$(repeat ,backspace "$1")"; }
pane_untype() { pane_clear "$(($1 - 1))"; }

# One argument (tty) reads the tab; three (tty, box, payload) type the payload only if the prompt box
# still starts with <box>. 10095 is the prompt mark.
tab_script() {
  cat <<'EOF'
on run argv
  set theTTY to item 1 of argv
  if application "Terminal" is not running then return "no-tab"
  set theTab to missing value
  tell application "Terminal"
    repeat with w in windows
      try
        repeat with t in tabs of w
          if (tty of t) is theTTY then set theTab to contents of t
        end repeat
      end try
    end repeat
    if theTab is missing value then return "no-tab"
    set shown to history of theTab
    if (length of shown) > 20000 then set shown to text -20000 thru -1 of shown
    if (count argv) is 1 then return shown & "."
    set AppleScript's text item delimiters to {linefeed & (character id 10095)}
    set box to last text item of shown
    considering case
      if not (box starts with (item 2 of argv)) then return "changed"
    end considering
    do script (item 3 of argv) in theTab
    return "typed"
  end tell
end run
EOF
}
terminal_read() { tab_script | call_tool - "$TARGET"; }
terminal_write() {
  local r
  [ -n "$BOX" ] || { printf 'changed'; return; }
  r=$(tab_script | call_tool - "$TARGET" "$BOX" "$1")
  case "$r" in typed|changed) printf '%s' "$r" ;; no-tab) printf 'changed' ;; *) printf 'failed' ;; esac
}
DEL=$'\177'
terminal_type() { terminal_write "$1\\"; }
terminal_enter() { terminal_write "$DEL"; }
terminal_clear() { terminal_write "$(repeat "$DEL" "$(($1 + 1))")"; }
terminal_untype() { terminal_write "$(repeat "$DEL" "$(($1 + 1))")\\"; }

# Every write goes through here.
write() {  # write <type|enter|clear|untype> [arg] → rc 0 typed; WROTE holds the outcome
  ac_claude_is "$CLAUDE_PID" "$CLAUDE_START" "$CLAUDE_TTY" || identity_lost
  WROTE=$("${VIA}_$1" "${2:-}")
  [ "$WROTE" = "typed" ]
}

# ------------------------------------------------------------------ what Claude shows

# read_screen sets ACTIVITY (idle | busy | compacting | dialog | unknown), HELD (the text in the
# prompt box on one line; "" for empty or the known placeholder), COMPOSER (empty | text | queued |
# absent) and BOX (the box as drawn, for terminal_write).
read_screen() {
  local out
  out=$("${VIA}_read" | python3 -I -B -c '
import importlib.util, sys
spec = importlib.util.spec_from_file_location("line_codex_tab", sys.argv[1])
tabs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tabs)
text = sys.stdin.buffer.read().decode("utf-8", "replace")
activity, held = tabs.claude_prompt(text)
if activity in ("dialog", "unknown"):
    composer = "absent"
elif held.startswith("Press up to edit queued messages"):
    composer = "queued"
else:
    composer = "text" if held else "empty"
box = ""
drawn, rule, _ = text.rpartition("\n❯")[2].partition("\n───")
if rule and composer != "absent":
    box = drawn + rule
sys.stdout.buffer.write("\n".join((activity, composer, held, box)).encode("utf-8"))
' "$ROOT/../line-codex-tab.py" 2>/dev/null)
  { IFS= read -r ACTIVITY; IFS= read -r COMPOSER; IFS= read -r HELD; IFS= read -r -d '' BOX; } <<EOF
$out
EOF
  BOX="${BOX%$'\n'}"
  [ -n "$ACTIVITY" ] || { ACTIVITY=unknown; COMPOSER=absent; }
}
ACTIVITY=unknown; COMPOSER=absent; HELD=""; BOX=""

bare() { printf '%s' "$1" | tr -d '[:space:]'; }   # a narrow window wraps our text: ignore blanks
box_is() { [ "$COMPOSER" = "text" ] && [ "$(bare "$HELD")" = "$(bare "$1")" ]; }

# Session transcript (last 8MB): idle | busy | unknown.
#   busy = a turn is running, or a queued line was not taken yet, whichever turn it was queued in;
#   idle = the last turn ended (turn end records, a compact_boundary or an interrupt) and nothing waits;
#   unknown = no decisive record. Local commands and bookkeeping records are skipped.
# Queue operations seen in real transcripts: enqueue; dequeue and remove (one line); popAll (all). The
# queue lives in memory, so a restarted Claude (a SessionStart other than compact) begins with none.
# A finished-job notice for a job this session did not start is a subagent's: it waits in the same queue until that
# subagent takes it, so it never counts here.
transcript_state() {
  tail -c 8388608 "$TRANSCRIPT" 2>/dev/null | python3 -I -c '
import json, re, sys
state, queued, started = "unknown", 0, set()
def for_a_subagent(text):
    job = re.search(r"<tool-use-id>([^<]+)</tool-use-id>", text) if text.startswith("<task-notification>") else None
    return bool(job) and job.group(1) not in started
for line in sys.stdin:
    try:
        d = json.loads(line)
    except ValueError:
        continue
    kind, sub, op = d.get("type"), d.get("subtype"), d.get("operation")
    if kind == "queue-operation":
        if op in ("enqueue", "remove") and for_a_subagent(str(d.get("content") or "")):
            continue
        queued = queued + 1 if op == "enqueue" else 0 if op == "popAll" else max(0, queued - 1)
    elif kind == "attachment":
        hook = (d.get("attachment") or {}).get("hookName")
        if hook in ("SessionStart:resume", "SessionStart:startup", "SessionStart:clear"):
            queued = 0
    elif kind == "system" and sub in ("stop_hook_summary", "turn_duration", "compact_boundary"):
        state = "idle"
    elif kind == "assistant" or (kind == "user" and not d.get("isMeta") and not d.get("isCompactSummary")):
        c = (d.get("message") or {}).get("content")
        if isinstance(c, list):
            started.update(x.get("id") for x in c if isinstance(x, dict) and x.get("type") == "tool_use")
            c = " ".join(str(x.get("text") or "") for x in c if isinstance(x, dict))
        c = str(c or "").lstrip()
        if kind == "user" and c.startswith(("<local-command", "<command-name>", "<command-message>")):
            continue
        state = "idle" if kind == "user" and c.startswith("[Request interrupted") else "busy"
print("busy" if queued else state)
' 2>/dev/null || printf 'unknown'
}

# What the transcript shows since we pressed Enter (byte offset T_OFFSET), the furthest of:
#   none | started (2.1.319 records the "/compact" prompt at the start) | compacted (compact_boundary) |
#   resumed (after the boundary Claude RAN our resume; a mention of it, or a queued line, is not proof).
progress() {
  tail -c +$((T_OFFSET + 1)) "$TRANSCRIPT" 2>/dev/null | python3 -I -c '
import json, re, sys
sid, seen = sys.argv[1], "none"
for line in sys.stdin:
    try:
        d = json.loads(line)
    except ValueError:
        continue
    if d.get("type") == "system" and d.get("subtype") == "compact_boundary":
        seen = "compacted"
    c = (d.get("message") or {}).get("content")
    if d.get("type") != "user" or not isinstance(c, str):
        continue
    c = c.strip()
    if seen == "none" and (c == "/compact" or c.startswith("<command-name>/compact<")):
        seen = "started"
    if seen == "compacted" and c.startswith(("<command-message>", "<command-name>")) \
            and "<command-name>/post-compact-resume</command-name>" in c \
            and re.search(r"<command-args>\s*%s\s*</command-args>" % re.escape(sid), c):
        seen = "resumed"; break
print(seen)
' "$SID" 2>/dev/null || printf 'none'
}

# ------------------------------------------------------------------ ways to stop

give_up() {
  ac_log "deliver-gave-up sid=$SID $WHERE reason=$1 (this arming is spent)"
  ac_notify "Auto-compact stopped in session ${SID:0:8} ($1). If it did not compact, run /compact then $RESUME yourself."
  exit 0
}

identity_lost() { give_up identity-changed; }

still_wanted() {
  ac_claude_is "$CLAUDE_PID" "$CLAUDE_START" "$CLAUDE_TTY" || identity_lost
  [ -f "$SENTINEL" ] || { ac_log "deliver-helper abort sid=$SID $WHERE reason=disarmed"; exit 0; }
  case "$(progress)" in compacted|resumed)
    ac_log "deliver-helper abort sid=$SID $WHERE reason=already-compacted"; exit 0 ;;
  esac
}

consume() { mv -f "$SENTINEL" "$CONSUMED" 2>/dev/null || give_up sentinel-not-consumed; }
# Only when positively nothing was written.
give_back() { mv -f "$CONSUMED" "$SENTINEL" 2>/dev/null || give_up sentinel-not-restored; }

# ------------------------------------------------------------------ steps

# Sets VERDICT: ready (empty box) | maybe-ghost (text that may be Claude's suggestion) |
# box-text (idle, but the box holds text we must leave alone, or Terminal text younger than GHOST_WAIT) | busy; DETAIL is for the log.
check_ready() {
  local tstate
  VERDICT=busy
  tstate=$(transcript_state)
  if [ "$tstate" != "idle" ]; then DETAIL="-/$tstate"; return; fi
  read_screen
  DETAIL="$COMPOSER/$tstate"
  [ "$ACTIVITY" = "idle" ] || { DETAIL="$DETAIL screen-$ACTIVITY"; return; }
  case "$COMPOSER" in
    empty) VERDICT=ready ;;
    text) if box_is /compact || box_is "$RESUME"; then VERDICT=box-text; else VERDICT=maybe-ghost; fi ;;
  esac
}

# Returns once the session has been ready for STABLE polls, with the same box each time.
wait_ready() {
  local start box_since="" held_since="" streak=0 prev="" last="" t
  start=$(now)
  while :; do
    still_wanted
    check_ready
    t=$(now)
    if [ "$VERDICT" = "maybe-ghost" ] && [ "$VIA" = "terminal" ]; then
      [ -n "$held_since" ] && [ "$HELD" = "$prev" ] || held_since="$t"
      [ $((t - held_since)) -ge "$GHOST_WAIT" ] || VERDICT=box-text
    else
      held_since=""
    fi
    [ "$DETAIL" != "$last" ] && ac_log "deliver-helper sid=$SID $WHERE wait=pre-compact screen=$VERDICT composer/transcript=$DETAIL"
    last="$DETAIL"
    case "$VERDICT" in
      ready|maybe-ghost)
        if [ "$streak" -gt 0 ] && [ "$HELD" = "$prev" ]; then streak=$((streak + 1)); else streak=1; fi
        [ "$streak" -ge "$STABLE" ] && return ;;
      *) streak=0 ;;
    esac
    prev="$HELD"
    if [ "$VERDICT" = "box-text" ]; then
      box_since="${box_since:-$t}"
      [ $((t - box_since)) -ge "$BOX_TIMEOUT" ] && give_up box-not-empty
    else
      box_since=""
    fi
    [ $((t - start)) -ge "$READY_TIMEOUT" ] && give_up never-idle
    sleep "$POLL"
  done
}

# Removes our text if we saw it appear and the box still holds exactly that; never touches other text.
clear_ours() {  # clear_ours <text> <label>
  local result
  read_screen
  if [ "$INSERTED" = "0" ]; then
    result="nothing-to-clear (our text was not seen to appear) composer=$COMPOSER"
  elif box_is "$1"; then
    write clear "${#1}"
    sleep "$KEY_GAP"
    read_screen
    # Other text here is Claude's suggestion coming back.
    if [ "$WROTE" = "typed" ] && [ "$COMPOSER" != "absent" ] && ! box_is "$1"; then
      result=cleared
    else
      result="not-cleared outcome=$WROTE composer=$COMPOSER screen=$ACTIVITY"
    fi
  elif [ "$COMPOSER" = "text" ]; then
    result="left-alone (the prompt box holds other text)"
  else
    result="nothing-to-clear composer=$COMPOSER"
  fi
  ac_log "deliver-clear sid=$SID $WHERE step=$2 result=$result"
}

# type_ours <text> <label> <held-before> → 0 the box holds exactly our text | 1 unknown | 2 positively
# nothing was written | 3 a draft got our text and is back as it was. INSERTED=1 once the box went from
# <held-before>, which is never our text, to exactly our text.
type_ours() {
  local text="$1" label="$2" before="$3" start
  INSERTED=0
  if ! write type "$text"; then
    ac_log "deliver-type-failed sid=$SID $WHERE step=$label via=text outcome=$WROTE"
    [ "$WROTE" = "changed" ] && return 2
    return 1   # text that shows up now could be the owner's: never cleared
  fi
  start=$(now)
  while :; do
    sleep "$KEY_GAP"
    read_screen
    if box_is "$text"; then
      INSERTED=1
      [ -n "$before" ] && ac_log "deliver-suggestion-replaced sid=$SID $WHERE step=$label (the text in the box was Claude's grey suggestion)"
      return 0
    fi
    if [ -n "$before" ] && box_is "$before$text"; then
      write untype "${#text}"
      sleep "$KEY_GAP"
      read_screen
      [ "$HELD" = "$before" ] || return 1
      ac_log "deliver-draft-detected sid=$SID $WHERE step=$label (the box held real text; our ${#text} characters removed)"
      return 3
    fi
    [ $(($(now) - start)) -ge "$LOOK" ] && return 1
  done
}

press_enter() {
  write enter && return 0
  ac_log "deliver-type-failed sid=$SID $WHERE step=$1 via=enter outcome=$WROTE"
  return 1
}

# → rc 0 with SIGNAL set once Claude shows it took our /compact. A turn that slipped in first queues
# it, so a busy session extends the wait.
compact_accepted() {
  local start seen t
  start=$(now)
  while :; do
    read_screen
    if [ "$ACTIVITY" = "compacting" ]; then SIGNAL=screen-compacting; return 0; fi
    seen=$(progress)
    if [ "$seen" != "none" ]; then SIGNAL="transcript-$seen"; return 0; fi
    t=$(($(now) - start))
    if [ "$t" -ge "$ACCEPT" ]; then
      [ "$ACTIVITY" = "busy" ] || [ "$(transcript_state)" = "busy" ] || return 1
      [ "$t" -ge "$COMPACT_TIMEOUT" ] && return 1
    fi
    sleep 0.5
  done
}

# Types the resume, once. Sets RESUMED=1 when it was submitted, 2 when it was not.
deliver_resume() {
  local before="" rc=2
  [ "$COMPOSER" = "absent" ] && return
  [ "$COMPOSER" = "text" ] && before="$HELD"
  if [ -z "$before" ] || { [ "$VIA" = "pane" ] && ! box_is "$RESUME"; }; then type_ours "$RESUME" resume "$before"; rc=$?; fi
  if [ "$rc" = "0" ] && press_enter resume; then
    RESUMED=1
    ac_log "deliver-resume-queued sid=$SID $WHERE"
    handoff_log "compact_chained sid=$SID $WHERE result=fired+resume-queued"
    return
  fi
  RESUMED=2
  if [ "$rc" -ge 2 ]; then
    ac_log "deliver-resume-skipped sid=$SID $WHERE reason=box-not-empty"
    ac_notify "Session ${SID:0:8}: the prompt box had text, so /post-compact-resume was not typed. Run $RESUME in that window."
  else
    clear_ours "$RESUME" resume
    ac_notify "Session ${SID:0:8}: /post-compact-resume could not be typed. Run $RESUME in that window."
  fi
}

# ------------------------------------------------------------------ the run

ac_log "deliver-helper start sid=$SID $WHERE"
[ -n "$TRANSCRIPT" ] || give_up no-transcript
T_OFFSET=$(wc -c < "$TRANSCRIPT" | tr -d '[:space:]')
changes=0
while :; do
  wait_ready
  consume
  type_ours /compact compact "$HELD"; rc=$?
  [ "$rc" = "2" ] || break
  give_back
  changes=$((changes + 1))
  [ "$changes" -ge "$CHANGES_MAX" ] && give_up draft-in-the-box
done
[ "$rc" = "3" ] && give_up draft-in-the-box
if [ "$rc" != "0" ] || [ "$ACTIVITY" != "idle" ] || ! press_enter compact || ! compact_accepted; then
  clear_ours /compact compact
  give_up compact-not-accepted
fi
ac_log "deliver-compact-accepted sid=$SID $WHERE signal=$SIGNAL"

sleep "$RESUME_DELAY"
START=$(now)
RESUMED=0
idle=0
while [ "$(progress)" != "compacted" ] && [ "$(progress)" != "resumed" ]; do
  read_screen
  if [ "$ACTIVITY" = "idle" ]; then idle=$((idle + 1)); else idle=0; fi
  [ "$idle" -ge "$STOPPED_POLLS" ] && give_up compaction-stopped-before-finishing
  [ "$RESUMED" = "0" ] && [ "$ACTIVITY" = "compacting" ] && deliver_resume
  [ $(($(now) - START)) -ge "$COMPACT_TIMEOUT" ] && give_up compaction-not-finished
  sleep "$POLL"
done
ac_log "deliver-compact-confirmed sid=$SID $WHERE after=$(($(now) - START))s"

# Finished before the resume went in: it runs at once from the idle prompt.
START=$(now)
while [ "$RESUMED" = "0" ]; do
  check_ready
  [ "$VERDICT" = "busy" ] || deliver_resume
  if [ "$RESUMED" = "0" ] && [ $(($(now) - START)) -ge "$CONFIRM" ]; then
    ac_log "deliver-resume-skipped sid=$SID $WHERE reason=not-idle"
    ac_notify "Session ${SID:0:8} compacted, but /post-compact-resume could not be typed. Run $RESUME in that window."
    RESUMED=2
  fi
  sleep "$POLL"
done
[ "$RESUMED" = "1" ] || exit 0

START=$(now)
until [ "$(progress)" = "resumed" ]; do
  if [ $(($(now) - START)) -ge "$CONFIRM" ]; then
    ac_log "deliver-resume-unconfirmed sid=$SID $WHERE (submitted but not seen running within ${CONFIRM}s)"
    ac_notify "Session ${SID:0:8} compacted, but /post-compact-resume was not seen running. Run $RESUME in that window."
    exit 0
  fi
  sleep 1
done
ac_log "deliver-resume-confirmed sid=$SID $WHERE"
