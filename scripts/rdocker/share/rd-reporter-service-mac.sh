#!/bin/sh
# rd-reporter-service-mac.sh - make the dashboard reporter of a Mac worker's pool user a LaunchDaemon
# (com.rdocker.reporter-rd), so it starts at boot. Needs rd's reporter.json and rd-reporter.mjs in place, and
# rd-reporter-start.sh and rd-service-plist.sh beside this file. Safe to re-run; touches no job.
#   sudo sh rd-reporter-service-mac.sh
set -eu
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
HERE=$(cd "$(dirname "$0")" && pwd); RD=/Users/rd; LOCK=/usr/local/libexec/rd-confined
[ -f "$RD/.config/rdocker/reporter.json" ] && [ -f "$RD/.local/share/rdocker/reporter/rd-reporter.mjs" ] || {
  echo "rd has no dashboard reporter on this Mac: nothing changed"; exit 1; }
install -d -o root -g wheel -m 755 /usr/local/libexec
install -o root -g wheel -m 755 "$HERE/rd-reporter-start.sh" /usr/local/libexec/rd-reporter-start
PL=/Library/LaunchDaemons/com.rdocker.reporter-rd.plist
LOG=$RD/rr/log/rd-reporter.log; [ ! -f "$LOCK" ] || LOG=/dev/null   # launchd must not follow a job's link
cat > "$PL.in" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.rdocker.reporter-rd</string>
  <key>UserName</key><string>rd</string>
  <key>ProgramArguments</key><array>__LOCK__<string>/bin/sh</string><string>/usr/local/libexec/rd-reporter-start</string></array>
  <key>EnvironmentVariables</key><dict><key>HOME</key><string>$RD</string></dict>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/><key>ThrottleInterval</key><integer>60</integer>
  <key>ProcessType</key><string>Background</string><key>LowPriorityIO</key><true/><key>Nice</key><integer>10</integer>
  <key>StandardOutPath</key><string>$LOG</string><key>StandardErrorPath</key><string>$LOG</string>
</dict></plist>
PLIST
sh "$HERE/rd-service-plist.sh" "$PL.in" rd "$RD" > "$PL"; rm -f "$PL.in"
chown root:wheel "$PL"; chmod 644 "$PL"
launchctl bootout system/com.rdocker.reporter-rd 2>/dev/null || true
while launchctl print system/com.rdocker.reporter-rd >/dev/null 2>&1; do sleep 1; done   # bootout returns early
pkill -u rd -f rd-reporter.mjs 2>/dev/null || true   # a hand-started one: never two for one name
launchctl bootstrap system "$PL"
echo "OK. The dashboard reporter now starts by itself after a restart. Nothing else to do."
