#!/bin/bash
# Tests for line-ensure-settings.py's one-time settings (apply once, merge, never re-add after an undo).
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
mkdir -p "$T/.claude"
fails=0
ok() { if eval "$2"; then echo "ok   $1"; else echo "FAIL $1"; fails=$((fails+1)); fi; }
run() { HOME="$T" LINE_SETTINGS_FILE="$T/.claude/settings.json" python3 "$HERE/line-ensure-settings.py" --quiet >/dev/null; }
j() { python3 -c "import json,sys;d=json.load(open('$T/.claude/settings.json'));print($1)"; }

echo '{"skillOverrides":{"mine":"off"},"skillListingBudgetFraction":0.05,"deniedMcpServers":[{"serverName":"x"}]}' > "$T/.claude/settings.json"
run
ok "keeps the owner's own override" '[ "$(j "d[\"skillOverrides\"][\"mine\"]")" = off ]'
ok "hides an internal sub-file" '[ "$(j "d[\"skillOverrides\"][\"god-review:CRITERIA\"]")" = user-invocable-only ]'
ok "hides an owner-only command" '[ "$(j "d[\"skillOverrides\"][\"commit\"]")" = user-invocable-only ]'
ok "never hides pre-compact" '[ "$(j "\"pre-compact\" in d[\"skillOverrides\"]")" = False ]'
ok "budget back to 0.01" '[ "$(j "d[\"skillListingBudgetFraction\"]")" = 0.01 ]'
ok "keeps existing denied server and adds the blocked connectors" \
   '[ "$(j "\",\".join(sorted(e[\"serverName\"] for e in d[\"deniedMcpServers\"]))")" = "claude.ai Apollo.io,claude.ai Claude Docs,claude.ai Gmail,claude.ai Google Calendar,claude.ai Google Drive,x" ]'
ok "done-marker written" '[ -f "$T/.claude/progress/settings-once.json" ]'

# Owner undoes one entry by hand: it must stay undone.
python3 -c "import json;p='$T/.claude/settings.json';d=json.load(open(p));d['deniedMcpServers']=[e for e in d['deniedMcpServers'] if e['serverName']!='claude.ai Google Drive'];del d['skillOverrides']['commit'];json.dump(d,open(p,'w'))"
run
ok "undone connector block stays undone" '[ "$(j "\"claude.ai Google Drive\" in [e[\"serverName\"] for e in d[\"deniedMcpServers\"]]")" = False ]'
ok "undone skill hide stays undone" '[ "$(j "\"commit\" in d[\"skillOverrides\"]")" = False ]'

deny() { j "\",\".join(sorted(e[\"serverName\"] for e in d.get(\"deniedMcpServers\",[])))"; }

ok "adds the mid-turn PostToolUse hook with no matcher" \
  '[ "$(j "[b.get(\"matcher\") for b in d[\"hooks\"][\"PostToolUse\"] for h in b[\"hooks\"] if h[\"command\"].endswith(\"ctx-gate-mid-turn.sh\")]")" = "[None]" ]'

# A Mac where the first id is done and the owner undid Drive by hand: only the second id applies.
rm -f "$T/.claude/progress/settings-once.json"
echo '{"context-trim-phase1-2026-11-21": 1}' > "$T/.claude/progress/settings-once.json"
echo '{"deniedMcpServers":[{"serverName":"x"}]}' > "$T/.claude/settings.json"
run
ok "second id adds Gmail and Claude Docs only" '[ "$(deny)" = "claude.ai Claude Docs,claude.ai Gmail,x" ]'
ok "second id does not re-apply the first id's skill hides" '[ "$(j "\"skillOverrides\" in d")" = False ]'
ok "both ids recorded" 'grep -q connectors-off-2026-12-21 "$T/.claude/progress/settings-once.json" && grep -q context-trim-phase1-2026-11-21 "$T/.claude/progress/settings-once.json"'
python3 -c "import json;p='$T/.claude/settings.json';d=json.load(open(p));d['deniedMcpServers']=[e for e in d['deniedMcpServers'] if e['serverName']!='claude.ai Gmail'];json.dump(d,open(p,'w'))"
run
ok "undone Gmail block stays undone" '[ "$(deny)" = "claude.ai Claude Docs,x" ]'

# A settings file that already has everything except the once items still gets the second id marked.
rm -f "$T/.claude/progress/settings-once.json"
run
ok "fresh marker re-applies both ids" '[ "$(deny)" = "claude.ai Apollo.io,claude.ai Claude Docs,claude.ai Gmail,claude.ai Google Calendar,claude.ai Google Drive,x" ]'

echo; [ "$fails" -eq 0 ] && echo "all passed" || echo "$fails FAILED"; exit $((fails>0))
