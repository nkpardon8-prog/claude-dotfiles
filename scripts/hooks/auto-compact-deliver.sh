#!/usr/bin/env bash
# Delivery helper for auto-compact: types `/compact`, then `/post-compact-resume <sid>`, into ONE
# session, through Terminal.app (osascript) or a Pane panel (runpane). Started detached by
# auto-compact-after-pre-compact.sh, so the Stop hook returns and Claude can go idle.
#
# Usage: auto-compact-deliver.sh <terminal|pane> <tty|panel_id> <osascript|runpane path> <sid> \
#          <sentinel> <transcript-or-empty> <claude_pid> <claude_start> <claude_tty> [pane_dir]
#
#   1. Wait until the session is truly idle for STABLE polls in a row: the transcript shows no turn
#      running and nothing queued, the screen shows no spinner, and the prompt box is empty.
#   2. Type `/compact`, look at the box, and press Enter only if it holds exactly that.
#   3. Prove Claude ACCEPTED it: "Compacting conversation" on screen, or the transcript. Not accepted
#      AND our text was seen in the box and cleared → one more try (TRIES). Anything less certain →
#      give up, never retype.
#   4. Accepted → type the resume once; Claude runs a line queued mid-compaction when it ends.
#   5. Confirm the compaction and the resume from the transcript. A compaction that stops without a
#      compact_boundary (cancelled: nothing is written, only the screen shows it) is NOT retried.
#
# Before every write: the claude this was started for is still that process, on that tty, in front.
# Before /compact also: the sentinel still exists (not disarmed) and the lock names this helper.
# Exits before /compact went in keep the sentinel, so a later Stop starts over; every later failure
# retires it. Both notify the owner with the commands to run.
#
# Terminal specifics (measured on Claude 2.1.353): `do script` always appends a Return, so text goes
# in with a trailing backslash, which makes that Return a newline; Enter is DEL + Return; clearing is
# one DEL per character. Each write re-reads the box in the same osascript call and does nothing when
# it changed since we judged it. Text in the box cannot be told from Claude's grey suggestion and
# cannot be probed safely, so it counts as the owner's draft. In Pane the first keystroke can be
# tested before Enter: a suggestion vanishes, a draft stays and gets our characters taken back out.
#
# Tunables (seconds of awake time unless noted): AUTO_COMPACT_POLL_SEC (1), _STABLE_POLLS (2, count),
# _READY_TIMEOUT_SEC (1800), _BOX_TIMEOUT_SEC (300, idle but text in a Terminal box), _KEY_GAP_SEC
# (0.8), _LOOK_SEC (5, our text must show), _ACCEPT_SEC (10), _TRIES (2, count), _RESUME_DELAY_SEC (5),
# _COMPACT_TIMEOUT_SEC (900), _CONFIRM_SEC (30, resume seen), _CALL_TIMEOUT_SEC (60, per tool call).

[ -z "${HOME:-}" ] && exit 0
set -u

ROOT="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=lib/auto-compact-sentinel.sh
. "$ROOT/lib/auto-compact-sentinel.sh"

VIA="${1:-}"; TARGET="${2:-}"; TOOL="${3:-}"; SID="${4:-}"; SENTINEL="${5:-}"; TRANSCRIPT="${6:-}"
CLAUDE_PID="${7:-}"; CLAUDE_START="${8:-}"; CLAUDE_TTY="${9:-}"; PANE_DIR="${10:-}"
LOCK="${SENTINEL}.pane-helper"; TYPED="${SENTINEL}.typed"
RESUME="/post-compact-resume $SID"

POLL="${AUTO_COMPACT_POLL_SEC:-1}"
STABLE="${AUTO_COMPACT_STABLE_POLLS:-2}"
READY_TIMEOUT="${AUTO_COMPACT_READY_TIMEOUT_SEC:-1800}"
BOX_TIMEOUT="${AUTO_COMPACT_BOX_TIMEOUT_SEC:-300}"
KEY_GAP="${AUTO_COMPACT_KEY_GAP_SEC:-0.8}"
LOOK="${AUTO_COMPACT_LOOK_SEC:-5}"
ACCEPT="${AUTO_COMPACT_ACCEPT_SEC:-10}"
TRIES="${AUTO_COMPACT_TRIES:-2}"
RESUME_DELAY="${AUTO_COMPACT_RESUME_DELAY_SEC:-5}"
COMPACT_TIMEOUT="${AUTO_COMPACT_COMPACT_TIMEOUT_SEC:-900}"
CONFIRM="${AUTO_COMPACT_CONFIRM_SEC:-30}"
CALL_TIMEOUT="${AUTO_COMPACT_CALL_TIMEOUT_SEC:-60}"
# An idle screen this many polls in a row, with no boundary, means the compaction stopped.
STOPPED_POLLS=5
CHANGES_MAX=3

# Release the in-flight lock on any exit, but only if it is still ours.
trap '[ "$(cat "$LOCK" 2>/dev/null)" = "$$" ] && rm -f "$LOCK" 2>/dev/null' EXIT

bad_args() { ac_log "deliver-helper abort sid=$SID reason=$1"; exit 0; }
for _v in "$STABLE" "$READY_TIMEOUT" "$BOX_TIMEOUT" "$LOOK" "$ACCEPT" "$TRIES" "$COMPACT_TIMEOUT" "$CONFIRM" "$CALL_TIMEOUT"; do
  case "$_v" in ''|*[!0-9]*) bad_args "bad-tunable value=$_v" ;; esac
done
for _v in "$POLL" "$KEY_GAP" "$RESUME_DELAY"; do
  case "$_v" in ''|*[!0-9.]*) bad_args "bad-tunable value=$_v" ;; esac
done
case "$VIA" in
  terminal) WHERE="tty=$TARGET"; TEST_TOOL="${AUTO_COMPACT_TEST_OSASCRIPT:-}"
            [ "$TARGET" = "$CLAUDE_TTY" ] || bad_args "bad-args $WHERE" ;;
  pane)     WHERE="delivery=pane panel=$TARGET"; TEST_TOOL="${AUTO_COMPACT_TEST_RUNPANE:-}"
            ac_validate_pane_panel_id "$TARGET" && [ -d "$PANE_DIR" ] || bad_args "bad-args $WHERE" ;;
  *)        bad_args "bad-args via=$VIA" ;;
esac
{ [ -n "$SID" ] && [ -x "$TOOL" ]; } || bad_args "bad-args $WHERE"
if [ -n "${AUTO_COMPACT_TEST_NO_FIRE:-}" ] && [ "$TOOL" != "$TEST_TOOL" ]; then bad_args "test-no-fire $WHERE"; fi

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
# Writers print typed | changed (positively nothing written) | failed (unknown).

call_tool() { perl -e 'alarm shift; exec @ARGV' "$CALL_TIMEOUT" "$TOOL" "$@" 2>/dev/null; }
repeat() { local i; for ((i = 0; i < $2; i++)); do printf '%s' "$1"; done; }

rp() { call_tool "$@" --pane-dir "$PANE_DIR" --json; }
rp_write() {
  [ "$(rp panels input --panel "$TARGET" "$@" --yes | jq -r '.ok // false' 2>/dev/null)" = "true" ] && printf 'typed' || printf 'failed'
}
pane_read() { rp panels screen --panel "$TARGET" --limit 60 | jq -r 'select(.ok == true) | .text // ""' 2>/dev/null; }
pane_type() { rp_write --text "$1"; }
pane_enter() { rp_write --keys enter; }
pane_clear() { rp_write --keys "backspace$(repeat ,backspace "$1")"; }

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

# Every write goes through here.
write() {  # write <type|enter|clear> [arg] → rc 0 typed; WROTE holds the outcome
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

# Pane's agent state for this panel: idle | working | blocked | unknown | none (not listed).
agent_state() {
  rp workspace state | jq -r --arg p "$TARGET" '
    [.. | objects | select(.panelId? == $p and has("agentState")) | .agentState][0] // "none"' 2>/dev/null \
    || printf 'none'
}

# Session transcript, read from the end (last 512KB): idle | busy | unknown.
#   busy = the latest turn-relevant entry is an assistant message, a user prompt / tool result,
#          or a queued line nobody has taken yet;
#   idle = it is a turn end (stop_hook_summary, turn_duration), a compact_boundary, or an
#          interrupt, with no line queued during that last turn still waiting to be taken. Local commands (2.1.319: user caveat/command lines; 2.1.32x: system
#          local_command) and bookkeeping entries are skipped. unknown = no transcript or no
#          decisive entry (then the screen decides alone).
transcript_state() {
  [ -n "$TRANSCRIPT" ] || { printf 'unknown'; return; }
  tail -c 524288 "$TRANSCRIPT" 2>/dev/null | python3 -I -c '
import json, sys
lines = sys.stdin.read().split("\n")
consumed = 0
def text_of(c):
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return " ".join(str(x.get("text") or x.get("type") or "") for x in c if isinstance(x, dict))
    return ""
ended = False   # passed the latest turn end: only look for a line queued during that turn
for l in reversed(lines):
    try:
        d = json.loads(l)
    except Exception:
        continue
    t = d.get("type")
    if ended and not (t == "queue-operation" or (t == "system" and d.get("subtype") in ("stop_hook_summary", "turn_duration", "compact_boundary"))):
        continue
    if t == "system":
        if d.get("subtype") in ("stop_hook_summary", "turn_duration", "compact_boundary"):
            if ended:
                break       # the turn before: nothing queued in the latest one is still pending
            ended = True
        continue
    if t == "queue-operation":
        if d.get("operation") == "enqueue":
            if consumed > 0:
                consumed -= 1; continue
            print("busy"); sys.exit()
        consumed += 1
        continue
    if ended:
        continue
    if t == "assistant":
        print("busy"); sys.exit()
    if t == "user":
        if d.get("isMeta"):
            continue
        s = text_of((d.get("message") or {}).get("content")).lstrip()
        if s.startswith("[Request interrupted"):
            print("idle"); sys.exit()
        if s.startswith(("<local-command", "<command-name>", "<command-message>")):
            continue
        print("busy"); sys.exit()
print("idle" if ended else "unknown")
' 2>/dev/null || printf 'unknown'
}

transcript_size() {
  local s=0
  [ -n "$TRANSCRIPT" ] && s=$(wc -c < "$TRANSCRIPT" 2>/dev/null | tr -d '[:space:]')
  case "$s" in ''|*[!0-9]*) s=0 ;; esac
  printf '%s' "$s"
}

# What the transcript shows about our /compact since byte offset T_OFFSET:
#   boundary = a compact_boundary (compaction finished)
#   started  = Claude 2.1.319 records the "/compact" prompt when it starts
#   ended    = after it: a local-command caveat or an assistant turn with no boundary
#              (compaction was cancelled or failed; 2.1.319 wrote a lone caveat, live 2026-11-16);
#              started-ended = both (accepted, then stopped - never retried)
#   none
compact_evidence() {
  [ -n "$TRANSCRIPT" ] || { printf 'none'; return; }
  tail -c +$((T_OFFSET + 1)) "$TRANSCRIPT" 2>/dev/null | python3 -I -c '
import json, sys
started = ended = False
for l in sys.stdin:
    try:
        d = json.loads(l)
    except Exception:
        continue
    t = d.get("type")
    if t == "system" and d.get("subtype") == "compact_boundary":
        print("boundary"); sys.exit()
    c = (d.get("message") or {}).get("content")
    s = c.strip() if isinstance(c, str) else ""
    if t == "user" and (s == "/compact" or s.startswith("<command-name>/compact<")):
        started = True; continue
    if t == "assistant" or (t == "user" and "<local-command-caveat>" in s):
        ended = True
print("started-ended" if started and ended else "ended" if ended else "started" if started else "none")
' 2>/dev/null || printf 'none'
}

# ------------------------------------------------------------------ ways to stop

notify_commands() { ac_notify "$1 Run /compact then $RESUME yourself."; }

# Final: this arming is spent, later Stops type nothing.
give_up() {
  rm -f "$SENTINEL" "$TYPED" 2>/dev/null
  ac_log "deliver-gave-up sid=$SID $WHERE reason=$1 (sentinel retired; nothing more will be typed)"
  notify_commands "Auto-compact did not run for session ${SID:0:8} ($1)."
  exit 0
}

# Nothing of ours ever reached the box: keep the sentinel so a later Stop starts over.
stand_down() {
  [ "$try" = "0" ] || give_up "$1"
  rm -f "$TYPED" 2>/dev/null
  ac_log "deliver-helper abort sid=$SID $WHERE reason=$1 (nothing typed; sentinel kept for a later Stop)"
  notify_commands "Auto-compact is waiting in session ${SID:0:8} ($1)."
  exit 0
}

identity_lost() {
  [ -e "$TYPED" ] && give_up identity-changed
  ac_log "deliver-helper abort sid=$SID $WHERE reason=identity-changed pid=$CLAUDE_PID (nothing typed; sentinel kept)"
  exit 0
}

still_wanted() {
  if [ "$(cat "$LOCK" 2>/dev/null)" != "$$" ]; then ac_log "deliver-helper abort sid=$SID $WHERE reason=superseded"; exit 0; fi
  if [ ! -f "$SENTINEL" ]; then
    rm -f "$TYPED" 2>/dev/null
    ac_log "deliver-helper abort sid=$SID $WHERE reason=disarmed"; exit 0
  fi
  if [ "$(compact_evidence)" = "boundary" ]; then
    rm -f "$SENTINEL" "$TYPED" 2>/dev/null
    ac_log "deliver-helper abort sid=$SID $WHERE reason=already-compacted (sentinel retired)"; exit 0
  fi
}

# ------------------------------------------------------------------ steps

# Sets VERDICT: ready (empty box) | maybe-ghost (Pane: text that may be Claude's suggestion) |
# box-text (idle, but the box holds text we must leave alone) | busy; DETAIL is for the log.
KNOWN_DRAFT=""
check_ready() {
  local agent=none tstate
  VERDICT=busy
  tstate=$(transcript_state)
  if [ "$VIA" = "terminal" ] && [ "$tstate" != "idle" ]; then DETAIL="-/-/$tstate"; return; fi
  [ "$VIA" = "pane" ] && agent=$(agent_state)
  read_screen
  case "$agent" in
    none|unknown) [ "$ACTIVITY" = "idle" ] && agent="idle(screen)" ;;
    # Pane reports "working" while ANY background agent, shell or wakeup runs. The transcript decides
    # about the MAIN turn, and background work survives a compaction.
    working) [ "$ACTIVITY" = "idle" ] && [ "$tstate" = "idle" ] && agent="idle(background)" ;;
  esac
  [ "$ACTIVITY" = "idle" ] || case "$agent" in none|unknown) ;; *) agent="$agent+screen-$ACTIVITY" ;; esac
  DETAIL="$agent/$COMPOSER/$tstate"
  case "$agent" in idle|"idle(screen)"|"idle(background)") ;; *) return ;; esac
  [ "$tstate" = "busy" ] && return
  case "$COMPOSER" in
    empty) VERDICT=ready ;;
    text) if [ "$VIA" = "pane" ] && [ "$HELD" != "$KNOWN_DRAFT" ]; then VERDICT=maybe-ghost; else VERDICT=box-text; fi ;;
  esac
}

# Returns once the session has been ready for STABLE polls, with the same box each time.
wait_ready() {
  local start box_since="" streak=0 prev="" last="" t
  start=$(now)
  while :; do
    ac_claude_is "$CLAUDE_PID" "$CLAUDE_START" "$CLAUDE_TTY" || identity_lost
    still_wanted
    check_ready
    [ "$DETAIL" != "$last" ] && ac_log "deliver-helper sid=$SID $WHERE wait=pre-compact screen=$VERDICT agent/composer/transcript=$DETAIL"
    last="$DETAIL"; t=$(now)
    case "$VERDICT" in
      ready|maybe-ghost)
        if [ "$streak" -gt 0 ] && [ "$HELD" = "$prev" ]; then streak=$((streak + 1)); else streak=1; fi
        [ "$streak" -ge "$STABLE" ] && return ;;
      *) streak=0 ;;
    esac
    prev="$HELD"
    if [ "$VIA" = "terminal" ] && [ "$VERDICT" = "box-text" ]; then
      box_since="${box_since:-$t}"
      [ $((t - box_since)) -ge "$BOX_TIMEOUT" ] && stand_down box-not-empty
    else
      box_since=""
    fi
    [ $((t - start)) -ge "$READY_TIMEOUT" ] && stand_down never-idle
    sleep "$POLL"
  done
}

# clear_ours <text> <label> → rc 0 only when the box was seen to hold exactly our text and is now
# empty. Never touches other text.
clear_ours() {
  local result
  read_screen
  if box_is "$1"; then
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
    KNOWN_DRAFT="$HELD"
    result="left-alone (the prompt box holds other text)"
  else
    result="nothing-to-clear composer=$COMPOSER"
  fi
  ac_log "deliver-clear sid=$SID $WHERE step=$2 result=$result"
  [ "$result" = "cleared" ]
}

# type_ours <text> <label> <held-before> → 0 the box holds exactly our text | 1 unknown | 2 the box
# held a draft, which is back as it was | 3 that draft could not be restored | 4 nothing was written
type_ours() {
  local text="$1" label="$2" before="$3" start without
  if ! write type "$text"; then
    ac_log "deliver-type-failed sid=$SID $WHERE step=$label via=text outcome=$WROTE"
    [ "$WROTE" = "changed" ] && return 4
    return 1
  fi
  start=$(now)
  while :; do
    sleep "$KEY_GAP"
    read_screen
    if box_is "$text"; then
      [ -n "$before" ] && ac_log "deliver-suggestion-replaced sid=$SID $WHERE step=$label (the text in the box was Claude's grey suggestion)"
      return 0
    fi
    without="${HELD/$text/}"
    if [ -n "$before" ] && [ "$HELD" != "$without" ] && [ "$without" = "$before" ]; then
      write clear "$((${#text} - 1))"
      sleep "$KEY_GAP"
      read_screen
      [ "$HELD" = "$before" ] || return 3
      ac_log "deliver-draft-detected sid=$SID $WHERE step=$label (the box held real text; our ${#text} characters removed)"
      return 2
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
  local start size t
  start=$(now)
  while :; do
    size=$(transcript_size)
    read_screen
    if [ "$ACTIVITY" = "compacting" ]; then SIGNAL=screen-compacting; T_OFFSET="$size"; return 0; fi
    case "$(compact_evidence)" in boundary|started|started-ended) SIGNAL="transcript-$(compact_evidence)"; return 0 ;; esac
    t=$(($(now) - start))
    if [ "$t" -ge "$ACCEPT" ]; then
      [ "$ACTIVITY" = "busy" ] || [ "$(transcript_state)" = "busy" ] || return 1
      [ "$t" -ge "$COMPACT_TIMEOUT" ] && return 1
    fi
    sleep 0.5
  done
}

# Types the resume at most once. RESUMED: 0 not yet (no box on screen) | 1 queued | 2 skipped.
deliver_resume() {
  local before="" rc
  [ "$COMPOSER" = "absent" ] && return
  if [ "$COMPOSER" = "text" ]; then before="$HELD"; fi
  if [ -n "$before" ] && [ "$VIA" = "terminal" ]; then rc=2; else type_ours "$RESUME" resume "$before"; rc=$?; fi
  RESUMED=2
  case "$rc" in
    0) if press_enter resume; then
         RESUMED=1
         ac_log "deliver-resume-queued sid=$SID $WHERE"
         handoff_log "compact_chained sid=$SID $WHERE result=fired+resume-queued"
         return
       fi ;;
    2|3|4)
      ac_log "deliver-resume-skipped sid=$SID $WHERE reason=box-not-empty"
      ac_notify "Session ${SID:0:8} is compacting, but the prompt box had text so /post-compact-resume was not typed. Run $RESUME in that window."
      return ;;
  esac
  clear_ours "$RESUME" resume
  ac_notify "Session ${SID:0:8} is compacting, but /post-compact-resume could not be typed. Run $RESUME in that window."
}

# With no usable transcript the primer retiring the sentinel is the proof.
compaction_finished() {
  if [ -n "$TRANSCRIPT" ]; then [ "$EVIDENCE" = "boundary" ]; else [ ! -f "$SENTINEL" ]; fi
}

# Resume ran = a post-compact-resume line AFTER the compact_boundary (a queued line can be
# recorded before compaction finishes; only one after the boundary proves it ran).
resume_ran() {
  tail -c +$((T_OFFSET + 1)) "$TRANSCRIPT" 2>/dev/null |
    awk '/"subtype":"compact_boundary"/{b=1; next} b && /post-compact-resume/{f=1} END{exit !f}'
}

# ------------------------------------------------------------------ the run

ac_log "deliver-helper start sid=$SID $WHERE transcript=$([ -n "$TRANSCRIPT" ] && echo yes || echo no)"
try=0
changes=0
accepted=0
T_OFFSET=$(transcript_size)
while [ "$try" -lt "$TRIES" ]; do
  wait_ready
  T_OFFSET=$(transcript_size)
  : > "$TYPED"
  type_ours /compact compact "$HELD"; rc=$?
  case "$rc" in
    2|4)   # the owner is using the box: not a try, wait for it to empty
      rm -f "$TYPED" 2>/dev/null
      [ "$rc" = "2" ] && KNOWN_DRAFT="$HELD"
      changes=$((changes + 1))
      [ "$changes" -ge "$CHANGES_MAX" ] && give_up draft-in-the-box
      continue ;;
    3) give_up draft-not-restored ;;
  esac
  try=$((try + 1))
  if [ "$rc" = "0" ] && [ "$ACTIVITY" = "idle" ] && press_enter compact; then
    if compact_accepted; then
      accepted=1
      ac_log "deliver-compact-accepted sid=$SID $WHERE try=$try signal=$SIGNAL"
      break
    fi
    ac_log "deliver-compact-not-accepted sid=$SID $WHERE try=$try within=${ACCEPT}s composer=$COMPOSER screen=$ACTIVITY"
  fi
  clear_ours /compact compact && [ "$ACTIVITY" != "compacting" ] || give_up compact-outcome-unknown
done
[ "$accepted" = "1" ] || give_up "compact-not-accepted-after-$TRIES-tries"

sleep "$RESUME_DELAY"
START=$(now)
RESUMED=0
idle=0
while :; do
  EVIDENCE=$(compact_evidence)
  compaction_finished && break
  read_screen
  if [ "$ACTIVITY" = "idle" ]; then idle=$((idle + 1)); else idle=0; fi
  case "$EVIDENCE" in ended|started-ended) idle=$STOPPED_POLLS ;; esac
  [ "$idle" -ge "$STOPPED_POLLS" ] && give_up compaction-stopped-before-finishing
  [ "$RESUMED" = "0" ] && [ "$ACTIVITY" = "compacting" ] && deliver_resume
  if [ $(($(now) - START)) -ge "$COMPACT_TIMEOUT" ]; then
    ac_log "deliver-compact-unconfirmed sid=$SID $WHERE timeout=${COMPACT_TIMEOUT}s resume_queued=$RESUMED (sentinel left for the primer)"
    ac_notify "Auto-compact for session ${SID:0:8} has not finished after ${COMPACT_TIMEOUT}s. Check the window."
    exit 0
  fi
  sleep "$POLL"
done
if [ -n "$TRANSCRIPT" ]; then SIGNAL=transcript-compact-boundary; else SIGNAL=sentinel-retired; fi
ac_log "deliver-compact-confirmed sid=$SID $WHERE signal=$SIGNAL after=$(($(now) - START))s"

# Finished before the resume went in: it runs at once from the idle prompt.
START=$(now)
while [ "$RESUMED" = "0" ]; do
  read_screen
  [ "$ACTIVITY" = "idle" ] && deliver_resume
  [ "$RESUMED" = "0" ] || break
  if [ $(($(now) - START)) -ge "$CONFIRM" ]; then
    ac_log "deliver-resume-skipped sid=$SID $WHERE reason=not-idle"
    ac_notify "Session ${SID:0:8} compacted, but /post-compact-resume could not be typed. Run $RESUME in that window."
    break
  fi
  sleep "$POLL"
done

if [ "$RESUMED" = "1" ] && [ -n "$TRANSCRIPT" ]; then
  START=$(now)
  until resume_ran; do
    [ $(($(now) - START)) -ge "$CONFIRM" ] && break
    sleep 1
  done
  if resume_ran; then
    ac_log "deliver-resume-confirmed sid=$SID $WHERE signal=transcript"
  else
    ac_log "deliver-resume-unconfirmed sid=$SID $WHERE (queued but not seen after compaction within ${CONFIRM}s; check the window)"
    ac_notify "Session ${SID:0:8} compacted, but /post-compact-resume was not seen running. Run $RESUME in that window."
  fi
fi
# The primer retires the sentinel too, but only when a handoff file exists.
if [ -f "$SENTINEL" ]; then
  rm -f "$SENTINEL" 2>/dev/null
  ac_log "deliver-sentinel-retired sid=$SID $WHERE (compaction confirmed)"
fi
rm -f "$TYPED" 2>/dev/null
exit 0
