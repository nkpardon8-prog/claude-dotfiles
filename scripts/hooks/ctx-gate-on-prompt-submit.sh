#!/usr/bin/env bash
# ctx-gate-on-prompt-submit.sh - UserPromptSubmit hook: context-budget nudge on a user prompt.
# Tiers and state live in lib/ctx-gate-nudge.sh, limits in lib/context-limits.conf.
# NEVER uses `permissionDecision: deny` or `decision: block`; only additionalContext. Fails open.

set -uo pipefail

[ "${CLAUDE_CTX_GATE_DISABLED:-0}" = "1" ] && exit 0  # kill-switch

ROOT="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=lib/ctx-gate-config.sh
. "$ROOT/lib/ctx-gate-config.sh" || exit 0
# shellcheck source=lib/ctx-gate-nudge.sh
. "$ROOT/lib/ctx-gate-nudge.sh" || exit 0

INPUT=$(cat)  # whole document: a truncated one cannot be parsed for the session id
SID=$(printf '%s' "$INPUT" | jq -r '.session_id // empty' 2>/dev/null | tr -cd 'A-Za-z0-9_-' | head -c 128)
[ -z "$SID" ] && exit 0  # fail-open

ctx_gate_nudge "$SID" submit
[ -n "$CTX_NUDGE_MSG" ] || exit 0
jq -n --arg ctx "$CTX_NUDGE_MSG" '{ "hookSpecificOutput": { "hookEventName": "UserPromptSubmit", "additionalContext": $ctx } }'
exit 0
