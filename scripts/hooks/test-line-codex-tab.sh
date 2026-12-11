#!/usr/bin/env bash
# Tests for scripts/line-codex-tab.py (Codex tabs and Claude windows, Terminal and Pane, ssh hop) and the
# Codex rows in line-agent-communicator.py. Everything is faked (osascript, runpane, ssh, window directory):
# no real tab or panel is typed into and no network is touched.
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
exec python3 -I "$ROOT/tests/test_line_codex_tab.py" "$@"
