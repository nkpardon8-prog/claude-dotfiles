#!/usr/bin/env bash
# Codex research lane: research, lookups, call-site finding and log reading on Codex, so it uses no
# Claude tokens. Pins the model and effort in one place (global CLAUDE.md "Model routing"); reviews use
# codex-exec.sh with the review model instead, never this lane.
# Usage: codex-research.sh <prompt-file> <out-file> <cwd>   (same contract as codex-exec.sh)
set -uo pipefail
exec env CODEX_MODEL=gpt-6.1-terra CODEX_EFFORT=high bash "$(dirname "$0")/codex-exec.sh" "$@"
