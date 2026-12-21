#!/usr/bin/env bash
# ctx-gate-config.sh - context limits and shared helpers for the context-gate hooks and statusline.
# Also sourced from the Bash tool (commands/implement.md), which may be zsh.
#
# Idempotent source guard — second sourcing is a no-op (avoids `readonly` redeclaration
# errors if any caller transitively re-sources this lib).
[ -n "${_CTX_GATE_CONFIG_LOADED:-}" ] && return 0
_CTX_GATE_CONFIG_LOADED=1

# ---------------------------------------------------------------------------
# Log configuration
# ---------------------------------------------------------------------------
readonly CTX_GATE_LOG="$HOME/.claude/logs/ctx-gate.log"
readonly CTX_GATE_LOG_MAX=32768

# ---------------------------------------------------------------------------
# Kill-switch
# If anything goes wrong in production, set this env var to disable ALL gating
# without editing settings.json.
#
# Usage from terminal: `export CLAUDE_CTX_GATE_DISABLED=1` BEFORE launching `claude`.
#
# Each hook script MUST check this env var itself at the very top before any other
# logic. Sourcing this lib does NOT enforce the kill-switch.
#   [ "${CLAUDE_CTX_GATE_DISABLED:-0}" = "1" ] && exit 0
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Helper: ctx_gate_log <message>
# ---------------------------------------------------------------------------
# Appends timestamped line to ctx-gate.log. Bounded ring (keep last 16KB when >32KB).
# Fail-open: never returns non-zero.
ctx_gate_log() {
  local dir
  dir=$(dirname "$CTX_GATE_LOG")
  [ -d "$dir" ] || { mkdir -p "$dir" 2>/dev/null; chmod 700 "$dir" 2>/dev/null; }
  ( umask 077 && printf '%s %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*" >> "$CTX_GATE_LOG" ) 2>/dev/null || return 0
  local size
  size=$(wc -c < "$CTX_GATE_LOG" 2>/dev/null | tr -d '[:space:]')
  if [ -n "$size" ] && [ "$size" -gt "$CTX_GATE_LOG_MAX" ]; then
    local tmp
    tmp="${CTX_GATE_LOG}.tmp.$$"
    ( umask 077 && tail -c $((CTX_GATE_LOG_MAX / 2)) "$CTX_GATE_LOG" > "$tmp" ) 2>/dev/null && mv "$tmp" "$CTX_GATE_LOG" 2>/dev/null
  fi
  return 0
}

# ---------------------------------------------------------------------------
# Helpers: ctx_gate_load_pct <sid> / ctx_gate_read_pct <sid>
# ---------------------------------------------------------------------------
# Read ctx% from the statusline's sidecar ~/.claude/progress/ctx-<sid>.txt. load sets CTX_GATE_PCT
# without forking; read prints it. Both return non-zero when it is missing or unreadable, which hooks
# MUST treat as "ctx unknown" and not gate.
ctx_gate_load_pct() {
  local file="$HOME/.claude/progress/ctx-${1}.txt" raw=""
  CTX_GATE_PCT=""
  [ -f "$file" ] && [ -r "$file" ] || return 1
  IFS= read -r raw < "$file"
  raw=${raw:0:8}
  CTX_GATE_PCT=${raw//[!0-9]/}
  [ -n "$CTX_GATE_PCT" ]
}

ctx_gate_read_pct() {
  ctx_gate_load_pct "$1" || return 1
  printf '%s' "$CTX_GATE_PCT"
}

# ---------------------------------------------------------------------------
# Limits: CTX_AIM_PCT / CTX_LIMIT_PCT, from context-limits.conf beside this file
# ---------------------------------------------------------------------------
# The conf is parsed, never sourced. CTX_AIM_PCT_OVERRIDE / CTX_LIMIT_PCT_OVERRIDE are for tests.
# Anything invalid or missing falls back to 40/50 and logs one line.
_ctx_gate_load_limits() {
  local self="${BASH_SOURCE[0]:-$1}" conf key value aim="" limit=""
  conf="${self%/*}/context-limits.conf"
  if [ -r "$conf" ]; then
    while IFS='=' read -r key value || [ -n "$key" ]; do
      case "$key" in
        CTX_AIM_PCT) aim=$value ;;
        CTX_LIMIT_PCT) limit=$value ;;
      esac
    done < "$conf"
  fi
  aim=${CTX_AIM_PCT_OVERRIDE:-$aim}
  limit=${CTX_LIMIT_PCT_OVERRIDE:-$limit}
  if ! { [[ $aim =~ ^[1-9][0-9]?$ ]] && [[ $limit =~ ^[1-9][0-9]?$ ]] && [ "$aim" -lt "$limit" ] && [ "$limit" -le 89 ]; }; then
    ctx_gate_log "limits action=bad-limits aim=${aim:-unset} limit=${limit:-unset} using=40/50"
    aim=40
    limit=50
  fi
  CTX_AIM_PCT=$aim
  CTX_LIMIT_PCT=$limit
}
_ctx_gate_load_limits "$0"
readonly CTX_AIM_PCT CTX_LIMIT_PCT  # outside the function: zsh makes an in-function readonly local
