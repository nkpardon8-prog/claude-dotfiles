#!/bin/bash
# line-mail-install.sh - install or remove the LaunchAgent that delivers shared-mailbox messages on THIS Mac.
#
#   line-mail-install.sh install     create the mailbox folders and the LaunchAgent, load it
#   line-mail-install.sh uninstall   unload and delete the LaunchAgent (mailbox folders and messages stay)
#   line-mail-install.sh status      show whether it is installed and loaded
#
# Nothing stays running: launchd starts `line-codex-tab.py deliver-inbox` only when a file appears in this
# Mac's inbox (WatchPaths, at most one run per 5 seconds) and once when the agent loads (to catch messages
# that arrived while the Mac was off). Safe to run twice. It touches only:
#   ~/Library/LaunchAgents/com.omid.line-mail.plist
#   <iCloud Drive>/claude-mail/<this-host-id>/{in,out}
# Run it as the owner's own user on each of the owner's own Macs; never for another person's account.
set -euo pipefail

LABEL="com.omid.line-mail"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
HERE="$(cd "$(dirname "$0")" && pwd)"
TOOL="$HERE/line-codex-tab.py"
DOMAIN="gui/$(id -u)"

pick_python() {
  # the communicator needs Python 3.10+; use the first python3 on PATH that has it
  local p
  for p in "$(command -v python3 || true)" /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
    [ -n "$p" ] && [ -x "$p" ] && "$p" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null && { echo "$p"; return; }
  done
  echo "no python3 >= 3.10 found" >&2
  exit 1
}

case "${1:-}" in
  install)
    PY="$(pick_python)"
    INBOX="$("$PY" "$TOOL" mail-dirs --create)"
    echo "mailbox folders ready: $(dirname "$INBOX")/{in,out}"
    mkdir -p "$HOME/Library/LaunchAgents"
    TMP="$(mktemp "$PLIST.XXXXXX")"
    cat > "$TMP" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PY</string>
    <string>$TOOL</string>
    <string>deliver-inbox</string>
  </array>
  <key>WatchPaths</key>
  <array><string>$INBOX</string></array>
  <key>ThrottleInterval</key><integer>5</integer>
  <key>RunAtLoad</key><true/>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>$(dirname "$PY"):/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string></dict>
  <key>StandardOutPath</key><string>/dev/null</string>
  <key>StandardErrorPath</key><string>/dev/null</string>
</dict>
</plist>
EOF
    plutil -lint "$TMP" >/dev/null
    chmod 644 "$TMP"
    mv "$TMP" "$PLIST"
    echo "wrote $PLIST (runs: $PY $TOOL deliver-inbox; watches: $INBOX; throttle 5s)"
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    launchctl bootstrap "$DOMAIN" "$PLIST"
    echo "loaded $LABEL in $DOMAIN (runs only when a file appears; no resident process)"
    ;;
  uninstall)
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null && echo "unloaded $LABEL" || echo "$LABEL was not loaded"
    if [ -e "$PLIST" ]; then rm "$PLIST"; echo "deleted $PLIST"; else echo "no $PLIST to delete"; fi
    echo "mailbox folders and any messages in them were left alone"
    ;;
  status)
    [ -e "$PLIST" ] && echo "plist: $PLIST" || echo "plist: not installed"
    launchctl print "$DOMAIN/$LABEL" 2>/dev/null | grep -E "state =|runs =|last exit code|watch" || echo "launchd: not loaded"
    ;;
  *)
    echo "usage: $0 install|uninstall|status" >&2
    exit 2
    ;;
esac
