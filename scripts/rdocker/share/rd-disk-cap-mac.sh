#!/bin/sh
# rd-disk-cap-mac.sh - put a Mac rdocker worker's disk use (/Users/rd/rr: job checkouts, package caches, logs,
# the Colima Docker VM, npm cache) on its own APFS volume with a hard quota, so the pool can never use more
# than CAP of this Mac's SSD (the Linux workers' equivalent: rd-rrfs's fixed-size ~/rr image).
#   sudo sh share/rd-disk-cap-mac.sh <CAP e.g. 40g> [--docker] [--reporter <fleet name>]
#   --docker    re-run setup-mac-worker.sh --docker afterwards (Colima for db jobs; its VM lives under the cap)
#   --reporter  run the dashboard reporter as rd under that name (key minted here, never printed)
# Pauses the share while it moves ~/rr (running jobs finish first, at most 15 min), then restores the level (off
# stays off). setup-mac-worker.sh --disk-cap runs it on a new Mac before the daemons exist: nothing to pause then.
# Safe to re-run: an existing rdocker-rr volume mounted at /Users/rd/rr is kept. Run from the unpacked bundle.
set -eu
CAP=${1:?usage: sudo sh rd-disk-cap-mac.sh <CAP e.g. 40g> [--docker] [--reporter NAME]}; shift
DOCKER=""; RNAME=""
while [ $# -gt 0 ]; do case $1 in --docker) DOCKER=1; shift ;; --reporter) RNAME=${2:?}; shift 2 ;; *) echo "unknown: $1"; exit 2 ;; esac; done
case $RNAME in *[!a-z0-9-]*) echo "bad --reporter name"; exit 2 ;; esac
OWNER=${SUDO_USER:-}
[ "$(id -u)" = 0 ] && [ -n "$OWNER" ] || { echo "run with sudo from your own account"; exit 1; }
RD=/Users/rd; RR=$RD/rr; HERE=$(cd "$(dirname "$0")/.." && pwd)   # the bundle root (share/ is in it)
say() { echo "rd-disk-cap: $*"; }
LOCK=/usr/local/libexec/rd-confined
as_rd() {   # once the volume is mounted; on a locked Mac inside the lock
  if [ -f "$LOCK" ]; then sudo -u rd -H /bin/sh "$LOCK" --service "$@"; else sudo -u rd -H "$@"; fi
}
if [ -L "$RR" ] && [ "$(readlink "$RR")" != rr.noindex ]; then say "$RR is a link somewhere else; refusing"; exit 1; fi
was=$(cat /Users/Shared/rdocker/share 2>/dev/null || echo off)
LIVE=0; if [ -f /Library/LaunchDaemons/com.rdocker.worker.plist ]; then LIVE=1; fi

if mount | grep -q " on $RR (apfs"; then
  say "$RR is already its own volume: $(df -h "$RR" | tail -1)"
else
  if [ "$LIVE" = 1 ]; then
  say "pausing the pool here (share off) and waiting for running jobs to finish (at most 15 min)"
  sudo -u "$OWNER" /usr/local/bin/rdocker-share off >/dev/null
  i=0; while pgrep -u rd -f rrun-runner >/dev/null 2>&1; do i=$((i+1)); [ $i -gt 180 ] && { say "jobs still running after 15 min; stopping them"; sudo -u "$OWNER" /usr/local/bin/rdocker-share stop >/dev/null; sleep 20; break; }; sleep 5; done
  launchctl bootout system/com.rdocker.worker 2>/dev/null || true
  fi
  [ -e "$RR" ] || sudo -u rd mkdir -m 755 "$RR"
  CONT=$(diskutil info -plist / | plutil -extract APFSContainerReference raw -)
  if ! diskutil info rdocker-rr >/dev/null 2>&1; then
    diskutil apfs addVolume "$CONT" APFS rdocker-rr -quota "$CAP" -nomount
    install -d -o root -g wheel -m 755 /etc/rdocker   # what rdocker-uninstall may delete
    echo "volume $(diskutil info -plist rdocker-rr | plutil -extract VolumeUUID raw -)" >> /etc/rdocker/created
  fi
  DEV=$(diskutil info -plist rdocker-rr | plutil -extract DeviceIdentifier raw -)
  mkdir -p "$RD/rr.new"
  diskutil mount -mountPoint "$RD/rr.new" "$DEV"
  diskutil enableOwnership "$RD/rr.new"
  say "copying the worker's files onto the capped volume"
  rsync -aH "$RR/" "$RD/rr.new/"
  diskutil unmount "$RD/rr.new"; rmdir "$RD/rr.new"
  mv "$RR" "$RD/rr.old"; mkdir "$RR"
  diskutil mount -mountPoint "$RR" "$DEV"
  diskutil enableOwnership "$RR"
  chown rd:staff "$RR"; chmod 755 "$RR"
fi

# mounted at /Users/rd/rr at every boot: a LaunchDaemon (macOS refuses writes to /etc/fstab here). Retried every
# minute: on a FileVault Mac the volume stays locked until someone signs in, and macOS then auto-mounts it at
# /Volumes/rdocker-rr, so the job moves it from there to $RR; otherwise jobs land in an empty ~/rr.
MP=/Library/LaunchDaemons/com.rdocker.rrmount.plist
cat > "$MP" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.rdocker.rrmount</string>
  <key>ProgramArguments</key><array><string>/bin/sh</string><string>-c</string>
    <string>mount | grep -qE " on $RR(\.noindex)? [(]apfs" || { /usr/sbin/diskutil unmount rdocker-rr >/dev/null 2>&amp;1; /usr/sbin/diskutil mount -mountPoint $RR rdocker-rr; }</string></array>
  <key>RunAtLoad</key><true/>
  <key>StartInterval</key><integer>60</integer>
</dict></plist>
PLIST
chown root:wheel "$MP"; chmod 644 "$MP"
launchctl bootout system/com.rdocker.rrmount 2>/dev/null || true
launchctl bootstrap system "$MP" 2>/dev/null || true
mount | grep -q " on $RR (apfs" || { say "the capped volume is not mounted at $RR; refusing"; exit 1; }
  mdutil -i off "$RR" >/dev/null 2>&1 || true
# Time Machine's local snapshots keep deleted checkouts alive: the volume fills although rd-tune prunes it
tmutil addexclusion -v "$RR" >/dev/null 2>&1 || say "Time Machine may still copy $RR: add rdocker-rr in System Settings > General > Time Machine > Options"
tmutil deletelocalsnapshots "$RR" >/dev/null 2>&1 || true
  # the Docker VM and the package caches live under the cap too
  for d in colima npm cache; do as_rd mkdir -p "$RR/home/$d"; done
  [ -d "$RD/.npm" ] && [ ! -L "$RD/.npm" ] && { as_rd rsync -a "$RD/.npm/" "$RR/home/npm/"; rm -rf "$RD/.npm"; }
  [ -d "$RD/.cache" ] && [ ! -L "$RD/.cache" ] && { as_rd rsync -a "$RD/.cache/" "$RR/home/cache/"; rm -rf "$RD/.cache"; }
  [ -e "$RD/.colima" ] || as_rd ln -s "$RR/home/colima" "$RD/.colima"
  [ -e "$RD/.npm" ] || as_rd ln -s "$RR/home/npm" "$RD/.npm"
  [ -e "$RD/.cache" ] || as_rd ln -s "$RR/home/cache" "$RD/.cache"
  rm -rf "$RD/rr.old"
  say "done: $(df -h "$RR" | tail -1)"

# the dashboard reporter, as rd (only rd can read its ~/rr): a LaunchDaemon with UserName rd; its key is minted
# here and never printed (the owner pipes it into the dashboard's secret store over ssh)
if [ -n "$RNAME" ]; then
  [ -f "$HERE/reporter/rd-reporter.mjs" ] || { say "reporter/rd-reporter.mjs is not in this bundle"; exit 1; }
  as_rd mkdir -p "$RD/.local/share/rdocker/reporter" "$RD/.config/rdocker"
  as_rd /bin/sh -c 'cat > "$HOME/.local/share/rdocker/reporter/rd-reporter.mjs"' < "$HERE/reporter/rd-reporter.mjs"
  # perl, not python: a new Mac has no python until Apple's command line tools are installed
  # shellcheck disable=SC2016  # Perl, expanded by perl
  as_rd /usr/bin/perl -MJSON::PP -e 'use strict; use Fcntl; my $p = "$ENV{HOME}/.config/rdocker/reporter.json";
    my $old = eval { local $/; open my $f, "<", $p or die; decode_json(<$f>) } || {};
    my $key = $old->{key} || do { open my $r, "<:raw", "/dev/urandom" or die; read($r, my $b, 32) == 32 or die; unpack "H*", $b };
    unlink "$p.tmp"; sysopen(my $o, "$p.tmp", O_WRONLY | O_CREAT | O_EXCL, 0600) or die "reporter.json: $!\n";
    print $o encode_json({ name => $ARGV[0], url => "wss://spine-fleet.zomid777.workers.dev/ingest", key => $key,
      role => "worker", rrRoot => "$ENV{HOME}/rr" });
    close $o or die; rename "$p.tmp", $p or die' "$RNAME"
  install -o root -g wheel -m 755 "$HERE/share/rd-reporter-start.sh" /usr/local/libexec/rd-reporter-start
  PL=/Library/LaunchDaemons/com.rdocker.reporter-rd.plist
  LOG=$RR/log/rd-reporter.log; [ ! -f "$LOCK" ] || LOG=/dev/null   # launchd must not follow a job's link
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
  sh "$HERE/share/rd-service-plist.sh" "$PL.in" rd "$RD" > "$PL"; rm -f "$PL.in"
  chown root:wheel "$PL"; chmod 644 "$PL"
  launchctl bootout system/com.rdocker.reporter-rd 2>/dev/null || true
  pkill -u rd -f rd-reporter.mjs 2>/dev/null || true   # a hand-started one: never two for one name
  if launchctl bootstrap system "$PL"; then say "dashboard reporter loaded as $RNAME (as rd; it waits for node when there is none)"
  else say "WARNING: the dashboard reporter did not load; re-run this setup"; fi
fi

if [ "$LIVE" = 0 ]; then say "RD-DISK-CAP-OK cap=$CAP"; exit 0; fi
if [ -n "$DOCKER" ]; then say "turning on Docker for pool jobs"; sh "$HERE/share/setup-mac-worker.sh" --docker
else launchctl bootstrap system /Library/LaunchDaemons/com.rdocker.worker.plist 2>/dev/null || launchctl kickstart -k system/com.rdocker.worker; fi
case $was in off|'') ;; *) printf '%s\n' "$was" > /Users/Shared/rdocker/share.tmp && chown "$OWNER" /Users/Shared/rdocker/share.tmp && chmod 644 /Users/Shared/rdocker/share.tmp && mv -f /Users/Shared/rdocker/share.tmp /Users/Shared/rdocker/share ;; esac
say "sharing restored: $(cat /Users/Shared/rdocker/share). RD-DISK-CAP-OK cap=$CAP"

