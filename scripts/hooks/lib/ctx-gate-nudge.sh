# lib/ctx-gate-nudge.sh - the one context-budget decision, shared by the UserPromptSubmit hook
# (ctx-gate-on-prompt-submit.sh) and the PostToolUse hook (ctx-gate-mid-turn.sh).
# Needs lib/ctx-gate-config.sh sourced first.
#
#   below aim   silent
#   aim..limit  at most once per 5-point bucket, shared by both events
#   >= limit    every user prompt; mid-turn at most once per percentage point
#
# The two limit paths keep separate state so neither event can swallow the other's nudge.

# ctx_gate_sentinel_fresh <sid> <event> - 0 when /pre-compact already armed an auto-compact (< 30 min
# old, or a delivery under way). A symlinked sentinel is rejected: a same-UID attacker could point it
# at a file with a chosen mtime.
ctx_gate_sentinel_fresh() {
  local sid="$1" event="$2" path mtime age
  path="$HOME/.claude/progress/auto-compact-${sid}.json"
  [ -e "$path" ] || path="$path.consumed"
  if [ -L "$path" ]; then
    ctx_gate_log "ctx-nudge event=$event sid=$sid action=reject-symlink-sentinel"
    return 1
  fi
  [ -f "$path" ] || return 1
  mtime=$(stat -f %m "$path" 2>/dev/null || stat -c %Y "$path" 2>/dev/null || printf '')
  if [ -z "$mtime" ]; then
    ctx_gate_log "ctx-nudge event=$event sid=$sid action=skip reason=sentinel-stat-failed-assume-fresh"
    return 0
  fi
  age=$(( $(date +%s) - mtime ))
  if [ "$age" -lt 0 ]; then
    ctx_gate_log "ctx-nudge event=$event sid=$sid action=stale-sentinel reason=future-dated-mtime mtime=$mtime"
    return 1
  fi
  [ "$age" -lt 1800 ] || return 1
  # Mid-turn runs after every tool call, so its routine skips are not logged.
  [ "$event" = submit ] && ctx_gate_log "ctx-nudge event=$event sid=$sid action=skip reason=sentinel-fresh age=${age}s"
  return 0
}

# ctx_gate_nudge <sid> <submit|mid-turn> - sets CTX_NUDGE_MSG (empty = say nothing).
ctx_gate_nudge() {
  local sid="$1" event="$2" pct bucket marker last=""
  CTX_NUDGE_MSG=""
  if ! ctx_gate_load_pct "$sid"; then
    [ "$event" = submit ] && ctx_gate_log "ctx-nudge event=$event sid=$sid action=skip reason=no-ctx-sidecar"
    return 0
  fi
  pct=$((10#$CTX_GATE_PCT))
  marker="$HOME/.claude/progress/.ctx-zone-bucket-${sid}"
  if [ "$pct" -lt "$CTX_LIMIT_PCT" ] && [ -f "$marker.limit" ]; then rm -f "$marker.limit"; fi
  [ "$pct" -ge "$CTX_AIM_PCT" ] || return 0
  ctx_gate_sentinel_fresh "$sid" "$event" && return 0

  if [ "$pct" -ge "$CTX_LIMIT_PCT" ]; then
    if [ "$event" = mid-turn ]; then
      [ -f "$marker.limit" ] && IFS= read -r last < "$marker.limit"
      last=${last//[!0-9]/}
      [ -n "$last" ] && [ "$pct" -le "$((10#$last))" ] && return 0
      printf '%s\n' "$pct" > "$marker.limit" 2>/dev/null
    fi
    CTX_NUDGE_MSG="Context at ${pct}%, at or past the ${CTX_LIMIT_PCT}% limit. Finish the step in hand (or answer the user's short question), start nothing new, and run Skill(pre-compact) in this turn; if /pre-compact is already running, just finish it. Run the skill itself: hand-editing the handoff or mission file does not count, because only the skill mines context, appends the ledger, arms auto-compact and refreshes the mission banner. What survives the compaction is the mission file and log, the memory directory and the handoff file; conversation text does not."
    ctx_gate_log "ctx-nudge event=$event sid=$sid pct=$pct action=limit-nudge"
    return 0
  fi

  bucket=$((pct / 5))
  [ -f "$marker" ] && IFS= read -r last < "$marker"
  if [ "$bucket" = "${last//[!0-9]/}" ]; then
    [ "$event" = submit ] && ctx_gate_log "ctx-nudge event=$event sid=$sid pct=$pct action=skip reason=same-bucket-as-last"
    return 0
  fi
  printf '%s\n' "$bucket" > "$marker" 2>/dev/null
  CTX_NUDGE_MSG="Context at ${pct}% (aim ${CTX_AIM_PCT}%, limit ${CTX_LIMIT_PCT}%). Checkpoint with Skill(pre-compact) at the next natural stopping point, never mid-edit, so it is done before the limit. Do not mention the percentage to the user. Run the skill itself: hand-editing the handoff or mission file does not count, because only the skill mines context and arms auto-compact."
  ctx_gate_log "ctx-nudge event=$event sid=$sid pct=$pct action=aim-nudge"
}
