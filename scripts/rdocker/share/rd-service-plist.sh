#!/bin/sh
# rd-service-plist.sh <template plist> <user> <home> - prints the LaunchDaemon of a service that runs as the pool
# user. On a locked Mac (rd-confined installed; RD_LOCK in tests) it starts inside the lock, and launchd opens no
# log file in the user's home, where a job could have put a link.
set -eu
LOCK=${RD_LOCK:-/usr/local/libexec/rd-confined}
if [ -f "$LOCK" ]; then
  set -- "$@" "<string>/bin/sh</string><string>$LOCK</string><string>--service</string>" "s#<string>__HOME__/Library/Logs/[^<]*#<string>/dev/null#"
else set -- "$@" "" ""; fi
sed -e "$5" -e "s#__LOCK__#$4#" -e "s#__USER__#$2#g" -e "s#__HOME__#$3#g" "$1"
