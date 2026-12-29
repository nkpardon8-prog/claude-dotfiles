#!/bin/sh
# uninstall-mac-worker.sh - takes the pool off a Mac again: its services, its user (with home), its disk volume and
# its files. setup-mac-worker.sh installs it as /usr/local/libexec/rdocker-uninstall:
#   sudo sh /usr/local/libexec/rdocker-uninstall --dry-run     prints what it would remove, changes nothing
#   sudo sh /usr/local/libexec/rdocker-uninstall
# The user, the volume and the folders go only when setup recorded that it made them (/etc/rdocker/created);
# a Mac set up before that record existed keeps them and is told so. Everything else is a fixed list of the
# pool's own files. Tailscale, Apple's command line tools, Homebrew and what it installed stay.
# Env (tests): RD_UNINSTALL_ROOT (prefix of every path; commands then come from PATH).
set -eu
DRY=0
case ${1:-} in '') ;; --dry-run) DRY=1 ;; *) echo "usage: rdocker-uninstall [--dry-run]" >&2; exit 2 ;; esac
R=${RD_UNINSTALL_ROOT:-}
if [ -z "$R" ]; then
  PATH=/usr/bin:/bin:/usr/sbin:/sbin; export PATH
  [ "$DRY" = 1 ] || [ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
fi
cd /
MADE="$R/etc/rdocker/created" LEFT=0
say() { echo "rdocker-uninstall: $*"; }
left() { say "LEFT IN PLACE: $*"; LEFT=1; }
act() { if [ "$DRY" = 1 ]; then echo "would run: $*"; else "$@"; fi; }
made() { [ -f "$MADE" ] && sed -n "s/^$1 //p" "$MADE"; return 0; }

# 1. services. The worker daemon first and on its own: its last act is to give the Mac its normal sleep back.
for l in worker reporter-rd rrmount runs-public doctor power sshd steward; do
  p="$R/Library/LaunchDaemons/com.rdocker.$l.plist"
  if launchctl print "system/com.rdocker.$l" >/dev/null 2>&1; then
    act launchctl bootout "system/com.rdocker.$l" || say "com.rdocker.$l did not stop cleanly"
  fi
  [ ! -f "$p" ] || act rm -f "$p"
done
[ ! -d "$R/etc/ssh/rdocker-steward" ] || act rm -rf "$R/etc/ssh/rdocker-steward"    # rd-steward-login-mac.sh
if [ -f "$R/var/db/rdocker-disablesleep" ]; then
  act pmset -a disablesleep 0
  act rm -f "$R/var/db/rdocker-disablesleep"
fi

# 2. the user's processes, then the volume (it is mounted inside the user's home), then the user
# (record: "user rd new" just before it is created, "user rd <uid>" once it exists)
U=$(made user | tail -1) UNAME=${U%% *} UID_MADE=${U##* } H="$R/Users/${U%% *}"
now=$(id -u "${UNAME:-rd}" 2>/dev/null || true)
if [ "$UID_MADE" = new ] && [ -n "$now" ] && dscl . -read "/Users/$UNAME" RealName 2>/dev/null | grep -q 'rdocker worker'; then
  UID_MADE=$now; [ "$DRY" = 1 ] || echo "user $UNAME $now" >> "$MADE"
fi
user_ok=0
if [ -n "$U" ] && [ "$now" = "$UID_MADE" ] && [ "$now" -gt 500 ]; then
  user_ok=1
  act pkill -KILL -U "$now" || true
elif [ -n "$now" ]; then left "user ${UNAME:-rd} (no record that this setup made it)"; fi

for VOL in $(made volume | sort -u); do
  # by UUID, and only while it still carries our name: never a name lookup, never another volume
  name=$(diskutil info -plist "$VOL" 2>/dev/null | plutil -extract VolumeName raw - 2>/dev/null || true)
  if [ "$name" = rdocker-rr ]; then
    act diskutil apfs deleteVolume "$VOL" || left "disk volume rdocker-rr ($VOL): diskutil could not delete it"
  elif [ -n "$name" ]; then left "disk volume $VOL (its name is no longer rdocker-rr)"; fi
done
if [ -z "$(made volume)" ] && diskutil info rdocker-rr >/dev/null 2>&1; then left "disk volume rdocker-rr (no record that this setup made it)"; fi

if [ "$user_ok" = 1 ]; then act sysadminctl -deleteUser "$UNAME" || true; fi
if [ "$user_ok" = 1 ] && [ "$DRY" = 0 ] && id "$UNAME" >/dev/null 2>&1; then
  left "user $UNAME: macOS refused to delete it (allow Terminal when macOS asks, then run this again)"
elif [ -n "$U" ] && [ -d "$H" ] && [ ! -L "$H" ] && { [ "$user_ok" = 1 ] || [ -z "$now" ]; }; then
  # also the home an earlier run could not remove: the folder must still belong to the uid setup made
  if [ "$(stat -f %u "$H")" != "$UID_MADE" ]; then left "folder /Users/$UNAME (it does not belong to the pool's user)"
  elif [ "$DRY" = 0 ] && mount | grep -q " on $H/"; then left "folder /Users/$UNAME: something is still mounted inside it"
  else act rm -rfx "$H" || left "folder /Users/$UNAME: could not be removed completely"; fi
fi

# 3. the pool's own files
for f in /etc/ssh/sshd_config.d/100-rdocker-deny-"${UNAME:-rd}".conf \
  /etc/ssh/rdocker/sshd_config /etc/ssh/rdocker/ssh_host_ed25519_key /etc/ssh/rdocker/ssh_host_ed25519_key.pub \
  /usr/local/bin/rdocker-share /usr/local/libexec/rdocker-share /usr/local/libexec/rd-worker-mac \
  /usr/local/libexec/rd-tune /usr/local/libexec/rd-runs-public.py /usr/local/libexec/rd-doctor \
  /usr/local/libexec/rd-power-mac /usr/local/libexec/rd-mac-check /usr/local/libexec/rd-confined \
  /usr/local/libexec/rd-reporter-start \
  /var/log/rd-worker-mac.log /var/log/rd-power-mac.log /var/run/rdocker-sshd.pid; do
  # while the user is still there, so is the rule that keeps it out of Remote Login
  case $f in *-deny-*) if [ "$DRY" = 0 ] && id "${UNAME:-rd}" >/dev/null 2>&1; then left "$f (its user is still here)"; continue; fi ;; esac
  [ ! -e "$R$f" ] || act rm -f "$R$f"
done
for d in /Users/Shared/rdocker /Users/Shared/rdocker-runs; do
  if [ -d "$R$d" ] && [ ! -L "$R$d" ]; then act rm -rfx "$R$d"; fi
done
[ ! -d "$R/etc/ssh/rdocker" ] || act rmdir "$R/etc/ssh/rdocker" || left "/etc/ssh/rdocker (not empty)"
[ "$LEFT" = 0 ] || { say "NOT FINISHED: see the LEFT IN PLACE lines. This script stays, so you can run it again."; exit 1; }
act rm -f "$R/usr/local/libexec/rdocker-uninstall"
made folder | while IFS= read -r d; do   # those setup made, and rmdir spares one somebody else uses by now
  [ ! -d "$R$d" ] || act rmdir "$R$d" 2>/dev/null || true
done
act rm -f "$MADE" "$R/etc/rdocker/doctor.conf"
[ ! -d "$R/etc/rdocker" ] || act rmdir "$R/etc/rdocker" 2>/dev/null || true
if [ "$DRY" = 1 ]; then say "DRY RUN: nothing was changed"; else say "DONE: the pool is off this Mac. Tailscale is still installed (quit it and move it to the Trash if you do not want it)."; fi
