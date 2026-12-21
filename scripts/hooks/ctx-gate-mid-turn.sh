#!/usr/bin/env bash
# ctx-gate-mid-turn.sh - PostToolUse hook (no matcher): the context-budget nudge during a long turn,
# where no user prompt arrives to carry it. Tiers and state live in lib/ctx-gate-nudge.sh.
# Runs after EVERY tool call, so nothing but one jq is forked until the aim is reached.
# Never blocks or denies; fails open.

set -uo pipefail

[ "${CLAUDE_CTX_GATE_DISABLED:-0}" = "1" ] && exit 0  # kill-switch

ROOT="${BASH_SOURCE[0]%/*}"
# jq reads the whole payload (large, and unparseable if truncated); bash keeps only the two fields.
EVENT=$(jq -c '{session_id, agent_id}' 2>/dev/null)
[[ $EVENT =~ \"session_id\":\"([A-Za-z0-9_-]+)\" ]] || exit 0
SID=${BASH_REMATCH[1]:0:128}
[ -f "$HOME/.claude/progress/ctx-${SID}.txt" ] || exit 0

# shellcheck source=lib/ctx-gate-config.sh
. "$ROOT/lib/ctx-gate-config.sh" || exit 0
ctx_gate_load_pct "$SID" && [ "$((10#$CTX_GATE_PCT))" -ge "$CTX_AIM_PCT" ] || exit 0

# A worker's tool events carry the PARENT's session_id: they must not spend the main window's nudge.
_SUBAGENT_LIB="$ROOT/lib/subagent-event.sh"
[ -f "$_SUBAGENT_LIB" ] && . "$_SUBAGENT_LIB"
if declare -F hook_is_subagent_event >/dev/null && hook_is_subagent_event "$EVENT"; then exit 0; fi

# shellcheck source=lib/ctx-gate-nudge.sh
. "$ROOT/lib/ctx-gate-nudge.sh" || exit 0
ctx_gate_nudge "$SID" mid-turn
[ -n "$CTX_NUDGE_MSG" ] || exit 0
jq -n --arg ctx "$CTX_NUDGE_MSG" '{ "hookSpecificOutput": { "hookEventName": "PostToolUse", "additionalContext": $ctx } }'
exit 0
