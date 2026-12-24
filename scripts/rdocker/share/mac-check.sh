#!/bin/sh
# mac-check.sh - read-only questions about a Mac that is, or is about to become, a pool worker. Changes nothing.
#   precheck [--user rd] [--owner <login>] [--port 2222] [--cap <GB>] [--confine]
#             may setup-mac-worker.sh start here? Every reason against it in a plain sentence, exit 1.
#   readable  what THIS user can read of the people who use this Mac: run it as rd (setup does). Counts and
#             paths only, never contents. RD_CHECK_PLACES: the folders to try, one per line (a locked-in rd cannot
#             list /Users itself, so its caller names them)
#   facts     name, chip, RAM, free disk, macOS, FileVault, Time Machine, git, node
# Env (tests): RD_CHECK_PATH (command folders), RD_CHECK_ROOT (prefix of every path looked at).
set -u
PATH=${RD_CHECK_PATH:-/usr/bin:/bin:/usr/sbin:/sbin}; export PATH
R=${RD_CHECK_ROOT:-}
KEEP_FREE_GB=25      # what stays free for the Mac's owner even when the pool has filled its cap
UNCAPPED_GB=40       # what a pool without a cap is expected to use

free_gb() { df -Pk "$R/" | awk 'NR == 2 { printf "%d\n", $4 / 1048576 }'; }

precheck() {
  user=rd owner="" port=2222 cap="" confine=0 bad=0
  while [ $# -gt 0 ]; do
    case $1 in
      --user) user=$2; shift 2 ;; --owner) owner=$2; shift 2 ;; --port) port=$2; shift 2 ;;
      --cap) cap=$2; shift 2 ;; --confine) confine=1; shift ;;
      *) echo "mac-check: unknown argument: $1" >&2; exit 2 ;;
    esac
  done
  no() { echo "CANNOT SET UP: $*"; bad=1; }
  ours=0
  if [ -f "$R/Library/LaunchDaemons/com.rdocker.sshd.plist" ]; then ours=1; fi
  if id "$user" >/dev/null 2>&1; then
    if [ "$ours" = 0 ] && ! dscl . -read "/Users/$user" RealName 2>/dev/null | grep -q 'rdocker worker'; then
      no "this Mac already has a user called '$user' that the pool did not make."
    fi
    ours=1
  elif [ -e "$R/Users/$user" ]; then no "there is already a folder /Users/$user, but no such user."; fi
  [ "$(sysctl -n hw.optional.arm64 2>/dev/null)" = 1 ] || no "this Mac does not have an Apple chip (M1 or newer)."
  if [ ! -f "$R/Library/LaunchDaemons/com.rdocker.sshd.plist" ] &&
     netstat -anp tcp 2>/dev/null | awk -v p=".$port" '$NF == "LISTEN" && substr($4, length($4) - length(p) + 1) == p { f = 1 } END { exit !f }'; then
    no "another program on this Mac already uses port $port."
  fi
  if [ "$ours" = 0 ] && diskutil info rdocker-rr >/dev/null 2>&1; then
    no "this Mac already has a disk volume called rdocker-rr."
  fi
  if [ "$ours" = 0 ]; then
    need=$(( ${cap:-$UNCAPPED_GB} + KEEP_FREE_GB )) have=$(free_gb)
    [ "${have:-0}" -ge "$need" ] || no "only ${have:-0} GB of disk is free; the pool needs $need GB free here (its own ${cap:-$UNCAPPED_GB} GB plus $KEEP_FREE_GB GB left for you)."
  fi
  grep -q '^Include /etc/ssh/sshd_config.d/\*' "$R/etc/ssh/sshd_config" 2>/dev/null ||
    no "this Mac's ssh settings do not read /etc/ssh/sshd_config.d, so the pool user could not be kept out of Remote Login."
  if [ "$confine" = 1 ]; then
    [ -x /usr/bin/sandbox-exec ] || no "this macOS has no sandbox-exec, so jobs could not be locked out of the personal files."
    home=$(dscl . -read "/Users/$owner" NFSHomeDirectory 2>/dev/null | sed -n 's/^NFSHomeDirectory: //p')
    case $home in /Users/?*) ;; *) no "the home folder of '$owner' is not in /Users, where the file lock works." ;; esac
  fi
  [ "$bad" = 0 ] || { echo "Nothing was changed on this Mac."; exit 1; }
  echo "PRECHECK-OK (nothing changed yet)"
}

show() { printf '    %s\n' "$1" | LC_ALL=C tr -d '\000-\010\013-\037\177'; }
visible_entries() {   # $1 folder, $2 f (plain files) | d (folders): prints those this user can open, at most 20
  n=0
  for e in "$1"/* "$1"/.[!.]*; do
    [ ! -L "$e" ] || continue
    case $2 in f) [ -f "$e" ] && [ -r "$e" ] || continue ;; d) [ -d "$e" ] && [ -r "$e" ] && [ -x "$e" ] || continue ;; esac
    case $e in "$R/Users/Shared/rdocker"|"$R/Users/Shared/rdocker-runs") continue ;; esac
    n=$((n + 1)); [ "$n" -gt 20 ] || show "$e"
  done
  [ "$n" -le 20 ] || echo "    ... and $((n - 20)) more"
  total=$((total + n))
  echo "  $n $( [ "$2" = f ] && echo 'loose file(s)' || echo 'folder(s)' ) readable in $1"
}
readable() {
  total=0 me=$(id -un)
  echo "What $me can read (paths and counts only):"
  places=${RD_CHECK_PLACES:-$(for p in "$R"/Users/* "$R"/Volumes/* "$R"/Volumes/.[!.]*; do echo "$p"; done)}
  while IFS= read -r h; do
    [ ! -L "$h" ] && [ "$h" != "$R/Users/$me" ] || continue
    if [ ! -d "$h" ]; then [ -z "${RD_CHECK_PLACES:-}" ] || echo "$h: closed for $me"; continue; fi
    case $h in "$R"/Volumes/*)
      if [ -r "$h" ] && [ -x "$h" ]; then
        echo "other drive $h: opens for $me"; visible_entries "$h" f; visible_entries "$h" d
      else echo "other drive $h: closed for $me"; fi
      continue ;;
    esac
    if [ "$h" != "$R/Users/Shared" ]; then
      open=no; [ -r "$h" ] && [ -x "$h" ] && open=yes
      echo "home folder $h: permissions $(stat -f '%Sp %Su:%Sg' "$h" 2>/dev/null || echo 'hidden from this user'), opens for $me: $open"
      [ "$open" = yes ] || continue
    else echo "shared folder $h:"; fi
    visible_entries "$h" f; visible_entries "$h" d
  done <<PLACES
$places
PLACES
  echo "READABLE-TOTAL $total"
}

facts() {
  echo "computer name: $(scutil --get ComputerName 2>/dev/null || hostname)"
  echo "chip: $(sysctl -n machdep.cpu.brand_string), $(sysctl -n hw.logicalcpu) cores"
  echo "memory: $(( $(sysctl -n hw.memsize) / 1073741824 )) GB"
  echo "free disk: $(free_gb) GB"
  echo "macOS: $(sw_vers -productVersion)"
  echo "FileVault: $(fdesetup status 2>/dev/null | head -1)"
  if tmutil destinationinfo 2>/dev/null | grep -q '^ID '; then
    last=$(tmutil latestbackup 2>/dev/null | sed -n 's/.*\([0-9]\{4\}-[0-9]\{2\}-[0-9]\{2\}-[0-9]\{6\}\).*/\1/p' | tail -1)
    if [ -z "$last" ]; then echo "Time Machine: set up, but the date of the last backup cannot be read now (backup disk away, or Terminal may not look)"
    elif [ "$(date -j -f %Y-%m-%d-%H%M%S "$last" +%s)" -ge $(( $(date +%s) - 7 * 86400 )) ]; then echo "Time Machine: recent, last backup $last"
    else echo "Time Machine: OLD, last backup $last"; fi
  else echo "Time Machine: NOT SET UP (no backup of this Mac)"; fi
  if xcode-select -p >/dev/null 2>&1; then echo "git: ready"
  else echo "git: MISSING (run: xcode-select --install)"; fi
  if [ -x "$R/opt/homebrew/opt/node/bin/node" ]; then echo "node: $("$R/opt/homebrew/opt/node/bin/node" -v)"
  else echo "node: not there yet (the steward adds it inside the pool user's own folder)"; fi
}

cmd=${1:-}; [ $# -eq 0 ] || shift
case $cmd in
  precheck) precheck "$@" ;;
  readable) readable ;;
  facts) facts ;;
  *) echo "usage: mac-check.sh precheck|readable|facts" >&2; exit 2 ;;
esac
