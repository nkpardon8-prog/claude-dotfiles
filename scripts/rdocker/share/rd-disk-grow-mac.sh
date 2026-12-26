#!/bin/sh
# rd-disk-grow-mac.sh - give the pool a bigger (or smaller) disk limit on a Mac worker.
#   sudo sh rd-disk-grow-mac.sh <CAP e.g. 45g>        run from the Mac owner's own admin account
# macOS cannot change an APFS quota, so this makes a second volume with the new one, copies what is worth keeping
# (logs, state, git objects, the tool caches; work copies and packages are rebuilt by the next jobs), swaps the two
# and deletes the old volume only once the new one is mounted at /Users/rd/rr. It touches nothing outside the pool's
# own volume. Running jobs finish first (at most 20 min, else it stops and changes nothing); any failure before the
# delete puts the old volume back. The Mac's own data keeps at least KEEP_GB free however full the pool gets.
set -eu
CAP=${1:?usage: sudo sh rd-disk-grow-mac.sh <CAP e.g. 45g>}
case $CAP in *[!0-9g]*|*g*g|g|0*|*[!g]) echo "bad size: $CAP (like 45g)"; exit 2 ;; esac
RR=${RD_GROW_RR:-/Users/rd/rr}; VOL=${RD_GROW_VOL:-rdocker-rr}; KEEP_GB=${RD_GROW_KEEP_GB:-20}
RECORD=${RD_GROW_RECORD:-/etc/rdocker/created}; WAIT_S=${RD_GROW_WAIT_S:-1200}
DAEMONS=${RD_GROW_DAEMONS:-/Library/LaunchDaemons}; SHARE=${RD_GROW_SHARE:-/Users/Shared/rdocker/share}
SERVICES="worker doctor reporter-rd runs-public sshd rrmount"
NEW=$VOL-new; OLD=$VOL-old
say() { echo "rd-disk-grow: $*"; }
[ -n "${RD_GROW_RR:-}" ] || [ "$(id -u)" = 0 ] || { say "run it with sudo"; exit 1; }
info() { diskutil info -plist "$1" 2>/dev/null | plutil -extract "$2" raw - 2>/dev/null; }
mounted() { mount | grep -q " on $RR (apfs"; }
# Spotlight can hold a volume open for as long as it likes; by the time this runs no job and no pool service is left
let_go() {
  for t in 1 2 3; do diskutil unmount "$1" >/dev/null 2>&1 && return; sleep 2; done
  sync; diskutil unmount force "$1" >/dev/null
}

mounted || { say "$RR is not the pool's own volume; nothing to change"; exit 1; }
OLD_ID=$(info "$RR" VolumeUUID); CONT=$(info "$RR" APFSContainerReference)
[ -n "$OLD_ID" ] && [ -n "$CONT" ] && [ "$(info "$RR" VolumeName)" = "$VOL" ] || { say "cannot identify the pool's volume; nothing changed"; exit 1; }
for n in "$NEW" "$OLD"; do ! diskutil info "$n" >/dev/null 2>&1 || { say "a volume called $n is already there (an earlier try?); nothing changed"; exit 1; }; done
used=$(df -k "$RR" | awk 'NR == 2 { print int($3 / 1000000) }'); free=$(( $(info "$RR" APFSContainerFree) / 1000000000 ))
[ $(( free + used - ${CAP%g} )) -ge "$KEEP_GB" ] || {
  say "$CAP is too much: this Mac has $free GB free and the pool uses $used GB; at least $KEEP_GB GB must stay free"; exit 1; }

was=$(cat "$SHARE" 2>/dev/null || echo off); paused=0 swapped=0 done=0
services() {   # on | off
  if [ "$1" = off ]; then for s in $SERVICES; do launchctl bootout "system/com.rdocker.$s" 2>/dev/null || true; done; return; fi
  for s in rrmount sshd worker doctor reporter-rd runs-public; do
    [ -f "$DAEMONS/com.rdocker.$s.plist" ] || continue
    launchctl print "system/com.rdocker.$s" >/dev/null 2>&1 || launchctl bootstrap system "$DAEMONS/com.rdocker.$s.plist" || say "WARNING: $s did not start"
  done
}
set_share() { printf '%s\n' "$1" | cat > "$SHARE"; }   # written in place: the file keeps its owner
finish() {
  rc=$?; trap - EXIT INT TERM HUP; set +e
  if [ "$done" = 0 ]; then
    say "stopped before the end; putting everything back"
    [ "$(info "$RR" VolumeUUID)" = "$OLD_ID" ] || let_go "$RR"
    mounted || diskutil mount -mountPoint "$RR" "$OLD_ID" >/dev/null
    [ "$swapped" = 0 ] || diskutil rename "$OLD_ID" "$VOL" >/dev/null
    [ -z "${NEW_ID:-}" ] || [ "$(info "$RR" VolumeUUID)" != "$OLD_ID" ] || diskutil apfs deleteVolume "$NEW_ID" >/dev/null
    rmdir "$RR.new" 2>/dev/null
    [ "$(info "$RR" VolumeUUID)" = "$OLD_ID" ] && say "the old volume is back in place" || say "WARNING: the old volume is not mounted; nothing on it was deleted"
    [ "$rc" != 0 ] || rc=1
  fi
  if [ "$paused" = 1 ]; then services on; set_share "$was"; fi
  exit "$rc"
}
trap finish EXIT; trap 'exit 130' INT TERM HUP

say "pausing the pool here; running jobs finish first"
paused=1; set_share off
i=0; while pgrep -u rd -f rrun-runner >/dev/null 2>&1; do
  [ "$i" -lt "$WAIT_S" ] || { say "jobs still running after $(( WAIT_S / 60 )) min; try again later"; exit 1; }
  sleep 5; i=$((i + 5)); done
services off
pkill -u rd -f 'rd-tune.sh __prune-loop' 2>/dev/null || true

diskutil apfs addVolume "$CONT" APFS "$NEW" -quota "$CAP" -nomount >/dev/null
NEW_ID=$(info "$NEW" VolumeUUID); [ -n "$NEW_ID" ] || { say "the new volume did not appear"; exit 1; }
mkdir -p "$RR.new"; diskutil mount -mountPoint "$RR.new" "$NEW_ID" >/dev/null
[ -n "${RD_GROW_RR:-}" ] || diskutil enableOwnership "$RR.new" >/dev/null
say "copying logs, state, git objects and tool caches"
rsync -aH --exclude /w --exclude /w2 --exclude /deps --exclude /jobtmp --exclude /spool --exclude /tmp --exclude /.trash \
  --exclude /slots --exclude /slots.cap --exclude /wait --exclude /state/prune.lock --exclude /state/prune-loop.lock \
  --exclude /.Spotlight-V100 --exclude /.fseventsd --exclude /.Trashes --exclude /.TemporaryItems "$RR/" "$RR.new/"
# renamed while mounted: diskutil refuses to rename an unmounted volume
swapped=1; diskutil rename "$OLD_ID" "$OLD" >/dev/null; diskutil rename "$NEW_ID" "$VOL" >/dev/null
let_go "$RR.new"; rmdir "$RR.new"
let_go "$RR"
diskutil mount -mountPoint "$RR" "$NEW_ID" >/dev/null
[ -n "${RD_GROW_RR:-}" ] || { diskutil enableOwnership "$RR" >/dev/null; chown rd:staff "$RR"; chmod 755 "$RR"; }
[ "$(info "$RR" VolumeUUID)" = "$NEW_ID" ] && [ -d "$RR/log" ] || { say "the new volume is not in place"; exit 1; }
mdutil -i off "$RR" >/dev/null 2>&1 || true
tmutil addexclusion -v "$RR" >/dev/null 2>&1 || true
done=1
if [ -f "$RECORD" ]; then sed "s/^volume $OLD_ID\$/volume $NEW_ID/" "$RECORD" > "$RECORD.tmp" && cat "$RECORD.tmp" > "$RECORD"; rm -f "$RECORD.tmp"; fi
diskutil apfs deleteVolume "$OLD_ID" >/dev/null || say "WARNING: the old volume ($OLD) could not be deleted; delete it in Disk Utility"
say "RD-DISK-GROW-OK cap=$CAP: $(df -h "$RR" | tail -1)"
