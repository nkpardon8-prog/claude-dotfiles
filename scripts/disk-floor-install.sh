#!/bin/bash
# Install the disk-floor watcher as a launchd agent (every 5 minutes) for the current user.
set -e
L=~/Library/LaunchAgents/com.claude.disk-floor.plist
cat > "$L" <<P
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>com.claude.disk-floor</string>
<key>ProgramArguments</key><array><string>/bin/bash</string><string>$HOME/.claude-dotfiles/scripts/disk-floor.sh</string></array>
<key>StartInterval</key><integer>300</integer>
<key>StandardOutPath</key><string>$HOME/.claude/disk-floor.log</string>
<key>StandardErrorPath</key><string>$HOME/.claude/disk-floor.log</string>
<key>LowPriorityIO</key><true/><key>Nice</key><integer>10</integer>
</dict></plist>
P
launchctl bootout gui/$(id -u)/com.claude.disk-floor 2>/dev/null || true
launchctl bootstrap gui/$(id -u) "$L"
echo "installed: $L"
