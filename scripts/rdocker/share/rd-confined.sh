#!/bin/sh
# rd-confined: everything the pool user runs on a Mac that holds someone's personal files. Its being installed is
# what makes a Mac locked (setup-mac-worker.sh --confine). Two ways in:
#   (no arguments)       the ForceCommand of com.rdocker.sshd: runs $SSH_ORIGINAL_COMMAND
#   --service <command>  the pool's own services and root's steps as rd: a job can plant files they would load
# Whatever starts this must read no file of rd's first: rd's login shell is /bin/sh (zsh reads ~/.zshenv, bash
# ~/.bashrc), and this script reads none. The sandbox is inherited and cannot be taken off again from inside:
#   - /Users (all but the pool user's own home and the share switch) and /Volumes cannot be opened, whatever the
#     permissions of a file say; nor can the Spotlight index be asked for them
#   - no launchctl, crontab, at, app opening or login items: they start processes outside this sandbox
#   - ps is setuid, which a sandbox refuses; the runner needs it, so it alone runs outside
# Refuses to start anything while the capped volume is not mounted at ~/rr: files would land on the owner's disk.
# TMPDIR points under the cap, but /tmp and macOS's own per-user temp folder (plain `mktemp`) stay outside it, so
# no job starts either while the Mac has less than 15 GB free (services do: the prune is one).
# Still visible to a job: what other files in /private/tmp are open to everyone, and the process list with arguments.
# tests/test_add_mac.py runs the profile for real.
set -eu
PROFILE='(version 1)
(allow default)
(deny file-read* file-write* (subpath "/Users") (subpath "/Volumes"))
(allow file-read-metadata (literal "/Users") (literal "/Users/Shared"))
(allow file-read* (subpath "/Users/Shared/rdocker"))
(allow file-read* file-write* (subpath "/Users/Shared/rdocker-runs"))
(allow file-read* file-write* (subpath (param "RD_HOME")))
(deny file-write* (literal (param "RD_LIBRARY")) (subpath (param "RD_AGENTS")))
(deny lsopen)
(deny job-creation)
(deny file-mount file-unmount)
(deny mach-lookup (global-name-regex #"^com\.apple\.metadata\.mds"))
(deny process-exec* (literal "/bin/launchctl") (literal "/usr/bin/crontab") (literal "/usr/bin/at"))
(allow process-exec (with no-sandbox) (literal "/bin/ps"))'
/sbin/mount | /usr/bin/grep -q " on $HOME/rr (apfs" || {
  echo "rd-confined: the pool's own volume is not mounted at $HOME/rr; refusing" >&2; exit 75; }
service=0; if [ "${1:-}" = --service ]; then service=1; shift; fi
[ "$service" = 1 ] || [ "$(/bin/df -Pk "$HOME" | /usr/bin/awk 'NR == 2 { print int($4 / 1048576) }')" -ge 15 ] || {
  echo "rd-confined: less than 15 GB free on this Mac; refusing" >&2; exit 75; }
TMPDIR=$HOME/rr/jobtmp; export TMPDIR
[ -d "$TMPDIR" ] || /bin/mkdir -m 700 "$TMPDIR"
SHELL=/bin/zsh; export SHELL
locked() { exec /usr/bin/sandbox-exec -D "RD_HOME=$HOME" -D "RD_LIBRARY=$HOME/Library" -D "RD_AGENTS=$HOME/Library/LaunchAgents" -p "$PROFILE" "$@"; }
if [ "$service" = 1 ]; then locked "$@"; fi
if [ -n "${SSH_ORIGINAL_COMMAND:-}" ]; then
  locked "$SHELL" -c "$SSH_ORIGINAL_COMMAND"
fi
locked "$SHELL" -l
