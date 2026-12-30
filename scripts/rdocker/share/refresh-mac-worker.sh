#!/bin/sh
# Brings the root-owned files of a Mac that is already a pool worker up to this bundle's version, as root (sudo).
# mac-bundle.py --refresh prints the line that runs it. Safe to re-run: only files that differ are replaced, and only
# a service whose file changed is restarted (none of them runs jobs). It never touches a job, the worker's sshd, macOS
# Remote Login, Tailscale or the share level. When a check fails the old files go back.
#   refresh-mac-worker.sh [--user rd]
set -u
PATH=${RD_REFRESH_PATH:-/usr/bin:/bin:/usr/sbin:/sbin}
ROOT=${RD_REFRESH_ROOT:-}            # tests
WAIT_S=${RD_REFRESH_WAIT_S:-120}     # tests
RD_USER=rd
[ "${1:-}" != --user ] || RD_USER=${2:?}
fail() { echo "FAILED: $*"; exit 1; }
[ "$(id -u)" = 0 ] || fail "run it with sudo"
SRC=$(cd "$(dirname "$0")" && pwd)
LIBEXEC=$ROOT/usr/local/libexec
DAEMONS=$ROOT/Library/LaunchDaemons
SHARED=$ROOT/Users/Shared
launchctl print system/com.rdocker.worker >/dev/null 2>&1 || fail "this Mac is not a pool worker (com.rdocker.worker is not loaded); nothing was changed"
RD_HOME=$(dscl . -read "/Users/$RD_USER" NFSHomeDirectory 2>/dev/null | awk '{ print $2 }')
[ -n "$RD_HOME" ] || fail "no user $RD_USER; nothing was changed"
[ -d "$LIBEXEC" ] && [ ! -L "$LIBEXEC" ] && [ -z "$(find "$LIBEXEC" -maxdepth 0 \( ! -user root -o -perm +022 \))" ] ||
  fail "$LIBEXEC is not root's alone; nothing was changed"
work=$(mktemp -d) || fail "no temp folder; nothing was changed"
# rd-worker-mac holds the Mac awake: this hold covers the moment it restarts, or an idle Mac could fall asleep.
caffeinate -s -i -w $$ &
trap 'rm -rf "$work"' EXIT
trap '' HUP INT TERM   # a closed Terminal window must not leave a service stopped halfway

changed=""
backup_of() { echo "$work/old$(echo "$1" | tr / _)"; }
replace() {   # <new file> <installed file> <mode>
  cmp -s "$1" "$2" && return 0
  [ ! -f "$2" ] || cp -p "$2" "$(backup_of "$2")" || return 1
  changed="$changed $2"
  install -o root -g wheel -m "$3" "$1" "$2" && echo "updated $2"
}
is_changed() { case " $changed " in *" $1 "*) return 0 ;; esac; return 1; }
restart() {   # <service name> <its program>: a changed plist needs a reload, a changed program only a new process
  label=com.rdocker.$1 plist=$DAEMONS/com.rdocker.$1.plist
  if is_changed "$plist" || ! launchctl print "system/$label" >/dev/null 2>&1; then
    launchctl bootout "system/$label" 2>/dev/null
    tries=0
    until launchctl bootstrap system "$plist" 2>/dev/null; do   # refused while the old process is still ending
      tries=$((tries + 1)); [ "$tries" -lt 15 ] || return 1
      sleep 1
    done
  elif is_changed "$2"; then launchctl kickstart -k "system/$label" >/dev/null || return 1
  else return 0; fi
  echo "restarted $label"
}
restart_all() {
  restart worker "$LIBEXEC/rd-worker-mac" && restart runs-public "$LIBEXEC/rd-runs-public.py" &&
    restart power "$LIBEXEC/rd-power-mac" && restart doctor none   # launchd starts the doctor's file anew every 30 s
}
put_back() {
  back="The files from before are back"
  for f in $changed; do
    if [ -f "$(backup_of "$f")" ]; then install -o root -g wheel -m "$(stat -f %Lp "$(backup_of "$f")")" "$(backup_of "$f")" "$f"
    else rm -f "$f"; fi || back="Putting $f back failed too"
  done
  restart_all >/dev/null || back="$back, but a service did not start again"
  fail "$1. $back; send this text to the pool steward"
}
written_since() {   # <file> <epoch>: its ts is that new. The folder belongs to another user: only a plain file is read
  [ -f "$1" ] && [ ! -L "$1" ] || return 1
  ts=$(head -c 4096 "$1" | tr ',' '\n' | sed -n 's/^"\{0,1\}ts"\{0,1\}[=:]\([0-9]\{9,12\}\)$/\1/p' | head -1)
  [ -n "$ts" ] && [ "$ts" -ge "$2" ]
}
check() {   # <what> <file its service keeps fresh> <epoch>
  until written_since "$2" "$3"; do
    [ "$(date +%s)" -lt "$deadline" ] || put_back "$1 did not report within $WAIT_S s"
    sleep 1
  done
}

for s in worker power; do cp "$SRC/com.rdocker.$s.plist" "$work/$s.plist" || fail "the bundle is incomplete; nothing was changed"; done
for s in doctor runs-public; do
  RD_LOCK=$LIBEXEC/rd-confined sh "$SRC/rd-service-plist.sh" "$SRC/com.rdocker.$s.plist" "$RD_USER" "$RD_HOME" > "$work/$s.plist" ||
    fail "the bundle is incomplete; nothing was changed"
done
while read -r from to mode; do
  replace "$from" "$to" "$mode" || put_back "could not replace $to"
done <<EOF
$SRC/rdocker-share.sh $ROOT/usr/local/bin/rdocker-share 755
$SRC/rdocker-share.sh $LIBEXEC/rdocker-share 755
$SRC/../server/rd-tune.sh $LIBEXEC/rd-tune 755
$SRC/../server/rd-doctor.sh $LIBEXEC/rd-doctor 755
$SRC/rd-worker-mac.sh $LIBEXEC/rd-worker-mac 755
$SRC/rd-runs-public.py $LIBEXEC/rd-runs-public.py 755
$SRC/rd-power-mac.sh $LIBEXEC/rd-power-mac 755
$work/worker.plist $DAEMONS/com.rdocker.worker.plist 644
$work/runs-public.plist $DAEMONS/com.rdocker.runs-public.plist 644
$work/power.plist $DAEMONS/com.rdocker.power.plist 644
$work/doctor.plist $DAEMONS/com.rdocker.doctor.plist 644
EOF
began=$(date +%s)
deadline=$((began + WAIT_S))
restart_all || put_back "a service did not start again"
[ -n "$changed" ] || began=$((began - 120))   # nothing replaced: a recent report is proof enough
check "the worker service" "$SHARED/rdocker/status" "$began"
check "the waiting-jobs count" "$SHARED/rdocker-runs/wait" "$began"
check "the doctor" "$ROOT$RD_HOME/rr/state/doctor.json" "$began"
for s in sshd worker runs-public doctor power; do
  launchctl print "system/com.rdocker.$s" >/dev/null 2>&1 || put_back "com.rdocker.$s is not loaded"
done
echo "OK: this Mac's pool files are up to date ($(echo "$changed" | wc -w | tr -d ' ') replaced). No job was stopped."
