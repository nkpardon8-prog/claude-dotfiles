#!/bin/sh
# The daemons step of a Mac worker, as root (sudo): everything that keeps it in the pool after sleep, wifi
# changes, Tailscale reconnects and reboots. Safe to re-run. setup-mac-worker.sh (the full setup: rd user,
# keys, sshd, share switch, node, menu bar) ends by running it; on its own it refreshes the daemons. Run it
# from the unpacked bundle (share/ next to server/rd-doctor.sh and reporter/rd-reporter.mjs):
#   - /usr/local/bin/rdocker-share (the owner's switch; the menu-bar plugin finds it there), and a root-owned
#     copy in /usr/local/libexec that the root daemon runs (never through PATH)
#   - com.rdocker.worker LaunchDaemon (rd-worker-mac: keep-awake while sharing (lid closed or on battery too, off below 10 % battery), sshd re-kick, the
#     jobs count for the menu bar, the owner's "Off now (stop jobs)", the ~/rr prune every 10 min) and the
#     prune it runs as rd: server/rd-tune.sh -> /usr/local/libexec/rd-tune
#   - com.rdocker.runs-public (rd-runs-public.py, as rd): its recent runs without private text, for the owner's
#     reporter
#   - com.rdocker.doctor (install-doctor-mac.sh) and com.rdocker.power (install-power-mac.sh)
#   - the owner's reporter (his LaunchAgent com.rdocker.reporter), when it is installed: new rd-reporter.mjs + restart
# Never touches the share level, the rd user, the sshd config or Tailscale (setup-mac-worker.sh owns those).
# Ends with a status summary.
#   install-worker-mac.sh [--user rd]        (--user: the worker account, passed to install-doctor-mac.sh)
set -e
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
RD_USER=rd
while [ $# -gt 0 ]; do
  case "$1" in
    --user) RD_USER=${2:?}; shift 2 ;;
    *) echo "install-worker-mac: unknown argument: $1" >&2; exit 1 ;;
  esac
done
SRC=$(cd "$(dirname "$0")" && pwd)
for f in rdocker-share.sh rd-worker-mac.sh com.rdocker.worker.plist rd-runs-public.py com.rdocker.runs-public.plist install-doctor-mac.sh install-power-mac.sh; do
  [ -f "$SRC/$f" ] || { echo "install-worker-mac: $f missing next to this script"; exit 1; }
done
TUNE="$SRC/rd-tune.sh"; [ -f "$TUNE" ] || TUNE="$SRC/../server/rd-tune.sh"
[ -f "$TUNE" ] || { echo "install-worker-mac: rd-tune.sh not found next to this script or in ../server"; exit 1; }

# The owner's switch writes the share file in /Users/Shared/rdocker as the owner: the folder is his, 0755, never
# group/world-writable (the root daemon reads the level from it). Made before install-power-mac.sh, which
# would otherwise create it as root.
OWNER=${SUDO_USER:-}
SD=/Users/Shared/rdocker
if [ -L "$SD" ] || { [ -e "$SD" ] && [ ! -d "$SD" ]; }; then echo "install-worker-mac: $SD is not a plain directory; fix it first"; exit 1; fi
if [ ! -d "$SD" ]; then
  if [ -n "$OWNER" ] && [ "$OWNER" != root ]; then install -d -o "$OWNER" -g staff -m 755 "$SD"
  else install -d -m 755 "$SD"; echo "note: $SD made root-owned (no sudo caller): the owner cannot set the share level until it is his"; fi
fi
so=$(stat -f %Su "$SD")
if [ "$so" != root ] && { [ -z "$OWNER" ] || [ "$so" != "$OWNER" ]; }; then
  echo "install-worker-mac: $SD belongs to $so, not to ${OWNER:-the owner} or root: refusing (it holds the share switch)"; exit 1
fi
chmod go-w "$SD"

# The root daemon runs the switch from /usr/local/libexec, root-owned, never through PATH (/usr/local/bin is
# writable by the owner on some Macs: an Intel Homebrew); the owner and the menu use /usr/local/bin.
install -d -m 755 /usr/local/bin
if [ -L /usr/local/libexec ] || { [ -e /usr/local/libexec ] && [ ! -d /usr/local/libexec ]; }; then
  echo "install-worker-mac: /usr/local/libexec is not a plain directory; refusing"; exit 1; fi
install -d -o root -g wheel -m 755 /usr/local/libexec
chown root:wheel /usr/local/libexec && chmod 755 /usr/local/libexec
install -m 755 "$SRC/rdocker-share.sh" /usr/local/bin/rdocker-share
install -o root -g wheel -m 755 "$SRC/rdocker-share.sh" /usr/local/libexec/rdocker-share
install -o root -g wheel -m 755 "$SRC/rd-worker-mac.sh" /usr/local/libexec/rd-worker-mac
install -o root -g wheel -m 755 "$TUNE" /usr/local/libexec/rd-tune
install -m 644 "$SRC/com.rdocker.worker.plist" /Library/LaunchDaemons/com.rdocker.worker.plist
launchctl bootout system/com.rdocker.worker 2>/dev/null || true
launchctl bootstrap system /Library/LaunchDaemons/com.rdocker.worker.plist
echo "WORKER-SET"

# Only the dashboard's run counts depend on this step, so its failure must not stop the refresh below.
# (set -e is off inside a function called by `if`: every step returns by hand.)
runs_public() {
  rh=$(dscl . -read "/Users/$RD_USER" NFSHomeDirectory 2>/dev/null | awk '{ print $2 }')
  [ -n "$rh" ] || { echo "no user $RD_USER"; return 1; }
  # /Users/Shared is writable by everyone: the folder must be the pool user's own, never a link
  rdir=/Users/Shared/rdocker-runs
  if [ ! -e "$rdir" ] && [ ! -L "$rdir" ]; then mkdir "$rdir" && chown "$RD_USER" "$rdir" || return 1; fi
  if [ -L "$rdir" ] || [ ! -d "$rdir" ] || [ "$(stat -f %Su "$rdir")" != "$RD_USER" ]; then
    echo "$rdir is not a plain folder owned by $RD_USER"; return 1; fi
  chmod 755 "$rdir" || return 1
  rp=/Library/LaunchDaemons/com.rdocker.runs-public.plist
  install -o root -g wheel -m 755 "$SRC/rd-runs-public.py" /usr/local/libexec/rd-runs-public.py || return 1
  sed -e "s#__USER__#$RD_USER#g" -e "s#__HOME__#$rh#g" "$SRC/com.rdocker.runs-public.plist" > "$rp.tmp" || return 1
  chmod 644 "$rp.tmp" && mv -f "$rp.tmp" "$rp" || return 1
  launchctl bootout system/com.rdocker.runs-public 2>/dev/null || true
  launchctl bootstrap system "$rp"
}
if runs_public; then echo "RUNS-PUBLIC-SET"
else echo "RUNS-PUBLIC-FAILED (this Mac's runs will not show on the dashboard; the rest of the install continues)"; fi

sh "$SRC/install-doctor-mac.sh" --user "$RD_USER"
sh "$SRC/install-power-mac.sh"

# The reporter runs in the owner's own login session (gui domain), so it is refreshed for the sudo caller.
MJS="$SRC/../reporter/rd-reporter.mjs"
if [ -n "$OWNER" ] && [ "$OWNER" != root ] && [ -f "$MJS" ]; then
  OH=$(dscl . -read "/Users/$OWNER" NFSHomeDirectory 2>/dev/null | awk '{ print $2 }')
  OUID=$(id -u "$OWNER")
  if [ -n "$OH" ] && [ -d "$OH/.local/share/rdocker/reporter" ]; then
    install -o "$OWNER" -m 644 "$MJS" "$OH/.local/share/rdocker/reporter/rd-reporter.mjs"
    if launchctl kickstart -k "gui/$OUID/com.rdocker.reporter" 2>/dev/null; then echo "REPORTER-SET"
    else echo "REPORTER-COPIED (com.rdocker.reporter is not loaded in $OWNER's session; log in, or load its plist)"; fi
    # The control-only share helper (reporter/share-control-mac.sh helper-*) runs the same file.
    if launchctl print "gui/$OUID/com.rdocker.reporter-ctl" >/dev/null 2>&1; then
      launchctl kickstart -k "gui/$OUID/com.rdocker.reporter-ctl" && echo "REPORTER-CTL-SET"
    fi
  else echo "REPORTER-SKIPPED (no $OH/.local/share/rdocker/reporter)"; fi
fi

state() { s=$(launchctl print "$1" 2>/dev/null | awk '$1 == "state" { print $3; exit }'); echo "${s:-NOT LOADED}"; }
echo "---- status"
for l in sshd worker runs-public doctor power; do echo "com.rdocker.$l: $(state "system/com.rdocker.$l")"; done
[ -n "${OUID:-}" ] && echo "com.rdocker.reporter: $(state "gui/$OUID/com.rdocker.reporter")"
[ -n "${OUID:-}" ] && launchctl print "gui/$OUID/com.rdocker.reporter-ctl" >/dev/null 2>&1 && echo "com.rdocker.reporter-ctl: $(state "gui/$OUID/com.rdocker.reporter-ctl")"
echo "share level: $(/usr/local/libexec/rdocker-share level) (sticky; only the owner's switch or menu changes it)"
TS=/Applications/Tailscale.app/Contents/MacOS/Tailscale
[ -x "$TS" ] || TS=$(command -v tailscale 2>/dev/null || true)
if [ -n "$TS" ]; then echo "tailscale: $("$TS" ip -4 2>/dev/null | head -1) $("$TS" status --self --peers=false 2>/dev/null | head -1)"
else echo "tailscale: CLI not found"; fi
