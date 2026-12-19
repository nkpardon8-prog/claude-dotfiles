#!/bin/bash
# Runs ON a Mac or Linux devtools host (started over ssh by devtools-host): makes sure a debug Chrome
# answers on 127.0.0.1:9222, then runs the chrome-devtools MCP on stdio. --check only reports Chrome.
set -euo pipefail
PORT=9222
PROFILE="$HOME/.devtools-agent-profile"

chrome_up() { curl -s --max-time 3 "http://127.0.0.1:$PORT/json/version" | grep -q webSocketDebuggerUrl; }

start_chrome() {
  local flags=(--remote-debugging-port=$PORT --user-data-dir="$PROFILE" --no-first-run --no-default-browser-check)
  case "$(uname -s)" in
    Darwin) open -gna "Google Chrome" --args "${flags[@]}" ;;
    Linux)
      local bin; bin="$(command -v google-chrome || command -v chromium || command -v chromium-browser || true)"
      [ -n "$bin" ] || { echo "host-mcp: no Chrome or Chromium on this host" >&2; exit 1; }
      if [ -n "${DISPLAY:-}" ]; then nohup "$bin" "${flags[@]}" >/dev/null 2>&1 &
      else nohup "$bin" --headless=new "${flags[@]}" >/dev/null 2>&1 & fi ;;
  esac
  for _ in $(seq 1 20); do chrome_up && return 0; sleep 1; done
  echo "host-mcp: Chrome did not answer on port $PORT after 20s" >&2; exit 1
}

chrome_up || start_chrome
if [ "${1:-}" = "--check" ]; then echo "chrome: up"; exit 0; fi
exec npx -y chrome-devtools-mcp@latest --browserUrl "http://127.0.0.1:$PORT" --experimentalVision
