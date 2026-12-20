#!/usr/bin/env bash
# Stop hook — when /pre-compact armed this session, starts the one detached helper
# (auto-compact-deliver.sh) that types `/compact` and then `/post-compact-resume <sid>`. The hook
# itself never types: Claude is still finishing its turn while a Stop hook runs.
#
#   1. No sentinel for this session → exit.
#   2. Resolve this session's OWN claude process (the hook is its child) and check it: start time,
#      argv, tty, foreground leader. Any doubt → abort, nothing typed, sentinel kept.
#   3. A helper already in flight → exit. At most one per session, however many Stops or re-arms.
#   4. A `.typed` marker without a live helper → that helper died with /compact typed and the outcome
#      unknown → retire the sentinel and tell the owner; never type again.
#   5. Start the helper with that identity; it re-checks it before every write.
#
# The sentinel stays until the compaction is proven (by the helper or post-compact-primer.sh) or the
# helper gives up. Diagnostics: ~/.claude/logs/auto-compact.log (verbs: LOG_VERBS.md).
# Uninstall: ~/.claude-dotfiles/scripts/hooks/uninstall-auto-compact.sh

[ "$(uname -s)" = "Darwin" ] || exit 0
[ -z "${HOME:-}" ] && exit 0
set -u

ROOT="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=lib/auto-compact-sentinel.sh
. "$ROOT/lib/auto-compact-sentinel.sh"

INPUT=$(cat)
SESSION_ID=$(printf '%s' "$INPUT" | jq -r '.session_id // empty' 2>/dev/null | tr -cd 'A-Za-z0-9_-' | head -c 128)
if [ -z "$SESSION_ID" ]; then
  SESSION_ID=$(printf '%s' "$INPUT" \
    | python3 -c 'import sys,json; print(json.load(sys.stdin).get("session_id",""))' 2>/dev/null \
    | tr -cd 'A-Za-z0-9_-' | head -c 128)
fi
if [ -z "$SESSION_ID" ]; then
  # Forward-compat diagnostic: if Claude Code ever changes the Stop-hook JSON shape,
  # log a one-time hint so the user/maintainer can see why the hook went silent.
  # Strip ALL control bytes (not just \n) so terminal escapes in a hostile payload
  # can't corrupt the log when viewed with `cat`.
  ac_log "stop no-session-id input-head=$(printf '%s' "$INPUT" | head -c 200 | tr -d '[:cntrl:]')"
  exit 0
fi

# R8: Identity-via-arg. The hook-JSON SESSION_ID (payload) is the platform's authoritative
# session_id. Thread it verbatim as the /post-compact-resume command arg.
# REAL_SID = the payload value captured here, never mutated downstream.
# The dual-SID strategy and stop-hook-refused breadcrumb block (pre-R8) are deleted:
# - dual-SID (both REAL and RESOLVED sentinels) is gone — we use REAL_SID sentinel only.
# - stop-hook-refused is gone — no dual-sentinel conflict possible anymore.
# Sentinel is the /compact TRIGGER only; handoff identity comes from the command arg.
REAL_SID="$SESSION_ID"

SENTINEL=$(ac_sentinel_path "$REAL_SID")

# GC runs on EVERY Stop: most exit at the sentinel check below. 24h outlives any live delivery.
find "$HOME/.claude/progress" -maxdepth 1 -type f \
  -name 'auto-compact-*.json.typed' \
  -mmin +1440 -delete 2>/dev/null || true

# V2-11 (R8): GC stale orphan breadcrumbs (>24h old) — sweeps migration residue from
# pre-R8 sessions that wrote breadcrumbs. Also sweep stale .session-key-* files from
# pre-R8 sessions. Both are safe to delete after 24h; no live session uses them under R8.
# The count-and-log pattern keeps the log quiet under normal operation.
GC_BREAD_COUNT=$(find "$HOME/.claude/progress" -maxdepth 1 -type f \
  -name 'breadcrumb-*.json' \
  -mmin +1440 -print -delete 2>/dev/null | wc -l | tr -d '[:space:]')
[ -n "$GC_BREAD_COUNT" ] && [ "$GC_BREAD_COUNT" -gt 0 ] && handoff_log "gc_stale_orphan_breadcrumbs count=$GC_BREAD_COUNT"

find "$HOME/.claude/progress" -maxdepth 1 -type f \
  -name '.session-key-*' \
  -mmin +1440 -delete 2>/dev/null || true

[ -f "$SENTINEL" ] || exit 0

abort() { ac_log "abort sid=$REAL_SID reason=$1"; exit 0; }

VIA=$(ac_read_sentinel_delivery "$SENTINEL") || abort sentinel-invalid

# The walk climbs only this hook's own ancestry, so it can never reach a sibling session
# (proof: session-correlation-assumptions/).
CLAUDE_PID=$(ac_resolve_own_claude_pid) || abort own-claude-unresolved
CLAUDE_START=$(ac_pid_starttime "$CLAUDE_PID")
[ -n "$CLAUDE_START" ] || abort "starttime-empty pid=$CLAUDE_PID"
ac_pid_argv_is_claude "$CLAUDE_PID" || abort "argv-mismatch pid=$CLAUDE_PID"
CLAUDE_TTY=$(ac_pid_tty "$CLAUDE_PID")
ac_validate_tty "$CLAUDE_TTY" || abort "tty-unresolved pid=$CLAUDE_PID tty=${CLAUDE_TTY:-none}"
ac_pid_is_foreground_leader_on_tty "$CLAUDE_PID" "${CLAUDE_TTY#/dev/}" \
  || abort "not-foreground-leader pid=$CLAUDE_PID tty=$CLAUDE_TTY"

PANE_DIR=""
if [ "$VIA" = "pane" ]; then
  PANE_FIELDS=$(ac_read_sentinel_pane "$SENTINEL") || abort "pane-fields-invalid delivery=pane"
  IFS=$'\t' read -r TARGET TOOL PANE_DIR <<EOF
$PANE_FIELDS
EOF
  WHERE="delivery=pane panel=$TARGET"
  # The hook inherits its session's environment: a different panel id there means this sentinel is
  # not for this panel.
  if [ -n "${PANE_PANEL_ID:-}" ] && [ "$PANE_PANEL_ID" != "$TARGET" ]; then
    abort "pane-panel-mismatch delivery=pane sentinel_panel=$TARGET env_panel=$PANE_PANEL_ID"
  fi
  TEST_TOOL="${AUTO_COMPACT_TEST_RUNPANE:-}"
else
  TARGET="$CLAUDE_TTY"
  WHERE="tty=$TARGET"
  TOOL=/usr/bin/osascript
  TEST_TOOL="${AUTO_COMPACT_TEST_OSASCRIPT:-}"
fi

if HELPER=$(ac_helper_in_flight "$SENTINEL"); then
  ac_log "deliver-skip sid=$REAL_SID reason=helper-in-flight pid=$HELPER"
  exit 0
fi
LOCK="${SENTINEL}.pane-helper"

if [ -e "${SENTINEL}.typed" ]; then
  rm -f "$SENTINEL" "${SENTINEL}.typed" "$LOCK" 2>/dev/null
  ac_log "deliver-outcome-unknown sid=$REAL_SID $WHERE (/compact was typed and its helper is gone; sentinel retired, nothing typed)"
  ac_notify "Auto-compact typed /compact in session ${REAL_SID:0:8} but could not see the result. If it did not compact, run /compact then /post-compact-resume $REAL_SID yourself."
  exit 0
fi

# Under AUTO_COMPACT_TEST_NO_FIRE only a harness stub may stand in for the real tool.
if [ -n "${AUTO_COMPACT_TEST_NO_FIRE:-}" ]; then
  if [ -z "$TEST_TOOL" ]; then
    ac_log "test-no-fire sid=$REAL_SID $WHERE (no stub: helper not started, no keystrokes sent)"
    exit 0
  fi
  TOOL="$TEST_TOOL"
fi
{ [ -f "$TOOL" ] && [ -x "$TOOL" ]; } || abort "tool-missing $WHERE bin=$TOOL"

# noclobber: of two Stops at once, one creates the lock. The helper also refuses to type unless the
# lock names it.
rm -f "$LOCK" 2>/dev/null
( set -C; umask 077; printf '%s\n' "$$" > "$LOCK" ) 2>/dev/null || exit 0

TRANSCRIPT=$(printf '%s' "$INPUT" | jq -r '.transcript_path // empty' 2>/dev/null | tr -d '[:cntrl:]')
# Own session (setsid) and no hook pipes, so Claude Code does not wait for it.
perl -MPOSIX -e 'POSIX::setsid(); exec @ARGV' \
  "$ROOT/auto-compact-deliver.sh" "$VIA" "$TARGET" "$TOOL" "$REAL_SID" "$SENTINEL" "$TRANSCRIPT" \
  "$CLAUDE_PID" "$CLAUDE_START" "$CLAUDE_TTY" "$PANE_DIR" </dev/null >/dev/null 2>&1 &
printf '%s\n' "$!" > "$LOCK"
ac_log "deliver-dispatched sid=$REAL_SID $WHERE helper_pid=$!"
exit 0
