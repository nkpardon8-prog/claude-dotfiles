#!/usr/bin/env bash
# 09 - agents/*.md must name a model alias; a pinned ID needs its reason on the next line.
# A pinned ID keeps running the old model after a release with nothing going red.
# NEGATIVE CONTROL: LINTCMD_NEGATIVE_CONTROL=head (the previous lint allowed listed full IDs).
set -uo pipefail
DIR0="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
. "${DIR0}/_lib.sh"
lc_gate
lc_setup "09-agent-model-alias"
lc_baseline

mkdir -p "${FIX}/agents" || { echo "INFRA: cannot create agents/" >&2; exit 3; }
agent() {  # agent <frontmatter lines for model>
  printf -- '---\nname: a\n%b\neffort: high\n---\nbody\n' "$1" > "${FIX}/agents/a.md"
}

agent 'model: sonnet'
lc_run 0 "B1 alias passes" "$FIX" "$CONTRACT"

agent 'model: claude-sonnet-5-5'
lc_run 1 "B2 pinned ID fails" "$FIX" "$CONTRACT"
lc_out_has "use an alias" "B2 says how to fix"

agent 'model: claude-sonnet-5-5\n# pinned: reason'
lc_run 0 "B3 pinned ID with its reason passes" "$FIX" "$CONTRACT"

agent 'model: sonet'
lc_run 1 "B4 typo fails" "$FIX" "$CONTRACT"

lc_finish '{"alias":"exit 0","pin":"exit 1 with fix","pin_with_reason":"exit 0","typo":"exit 1"}' \
  "5 assertions (agent model alias rule)"
