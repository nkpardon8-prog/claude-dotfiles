#!/usr/bin/env bash
# ctx-gate-mid-turn.sh - PostToolUse hook (no matcher): the context-budget nudge during a long turn,
# where no user prompt arrives to carry it. Tiers and state live in lib/ctx-gate-nudge.sh.
# Runs after EVERY tool call, so nothing is forked beyond cat and one jq until the aim is reached.
# Never blocks or denies; fails open.

set -uo pipefail

[ "${CLAUDE_CTX_GATE_DISABLED:-0}" = "1" ] && exit 0  # kill-switch

ROOT="${BASH_SOURCE[0]%/*}"
INPUT=$(cat)  # whole document: tool payloads are large and a truncated one cannot be parsed
SID=$(jq -r '.session_id // empty' <<< "$INPUT" 2>/dev/null)
SID=${SID//[!A-Za-z0-9_-]/}
SID=${SID:0:128}
[ -n "$SID" ] && [ -f "$HOME/.claude/progress/ctx-${SID}.txt" ] || exit 0

# shellcheck source=lib/ctx-gate-config.sh
. "$ROOT/lib/ctx-gate-config.sh" || exit 0
ctx_gate_load_pct "$SID" && [ "$((10#$CTX_GATE_PCT))" -ge "$CTX_AIM_PCT" ] || exit 0

# A worker's tool events carry the PARENT's session_id: they must not spend the main window's nudge.
_SUBAGENT_LIB="$ROOT/lib/subagent-event.sh"
[ -f "$_SUBAGENT_LIB" ] && . "$_SUBAGENT_LIB"
if declare -F hook_is_subagent_event >/dev/null && hook_is_subagent_event "$INPUT"; then exit 0; fi

# shellcheck source=lib/ctx-gate-nudge.sh
. "$ROOT/lib/ctx-gate-nudge.sh" || exit 0
ctx_gate_nudge "$SID" mid-turn
[ -n "$CTX_NUDGE_MSG" ] || exit 0
jq -n --arg ctx "$CTX_NUDGE_MSG" '{ "hookSpecificOutput": { "hookEventName": "PostToolUse", "additionalContext": $ctx } }'
exit 0
