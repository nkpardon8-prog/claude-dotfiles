#!/bin/sh
# rd-worker-mac: keeps a Mac worker in the pool through sleep, wifi changes, Tailscale reconnects and reboots.
# Runs as root from the LaunchDaemon com.rdocker.worker (RunAtLoad + KeepAlive; install-worker-mac.sh). Every
# RD_TICK_S (15 s):
#   awake  sharing on (any level but off) -> the Mac stays awake, lid open or closed, plugged in or not:
#          `pmset -a disablesleep 1` (root; the only thing that holds a closed lid) plus `caffeinate -s` on AC /
#          `caffeinate -i` on battery. On battery below RD_BATT_MIN (10 %) everything is released and the Mac
#          sleeps as usual (asleep = unreachable; the pool routes around it); it holds again from RD_BATT_RESUME
#          (15 %) or on AC; after a daemon restart it also waits for 15 % when on battery. Share off -> released.
#          The mark file RD_NOSLEEP_MARK is written BEFORE the switch is set and means "this daemon turned
#          disablesleep on": a daemon killed while holding puts it back at its next start; a switch that was
#          already on without our mark (the owner's own) is never touched. It reads the owner's switch
#          (`rdocker-share level`) and never writes it: only the owner changes sharing.
#   status jobs running here (rd's held slots, which the owner cannot read) -> RD_STATUS_FILE ("jobs=N", "ts=")
#          for the owner's menu bar and `rdocker-share status`; rewritten when it changes, else every 45 s.
#   stop   the owner's "Off now (stop jobs)" (`rdocker-share stop` writes off + RD_STOP_REQ) -> USR1 to rd's
#          runners (rr_runner.pl: before GO refused like share off, a started command stopped like a client
#          KILL - runs.log `interrupted`), now and once more on the next tick; the request file is removed.
#          Only the rd user's `rrun-runner` processes, never the owner's own (a local rrun is one too).
#   sshd   com.rdocker.sshd listens on the Tailscale address only, and Tailscale comes up after launchd at boot,
#          and can drop and return on wake, a wifi change or a reconnect. When that address is on an interface
#          but nothing listens on it for 2 ticks in a row -> `launchctl kickstart -k system/com.rdocker.sshd` (a
#          plist that is not loaded is bootstrapped). While the address is not up, nothing is done.
#   prune  every RD_PRUNE_EVERY_S (600 s, and at start): `rd-tune prune` as rd, in the background - the Linux
#          workers' ~/rr prune (rd-tune.sh: never a mirror a run uses; under disk pressure also the Colima
#          images/volumes no container uses), single instance and at low priority; it logs what it removed.
# Logs only changes (stdout; the plist sends it to /var/log/rd-worker-mac.log).
# Env (tests): RD_SHARE_CMD, RD_SSHD_CONF, RD_SSHD_PLIST, RD_IFCONFIG, RD_LSOF, RD_LAUNCHCTL, RD_CAFFEINATE,
# RD_PMSET, RD_BATT_MIN, RD_BATT_RESUME, RD_NOSLEEP_MARK,
# RD_TICK_S, RD_TICKS (stop after that many ticks; 0 = run forever), RD_USER, RD_SLOTS_DIR, RD_STATUS_FILE,
# RD_STOP_REQ, RD_PKILL, RD_TUNE (rd-tune.sh), RD_SUDO, RD_LOCK, RD_PRUNE_EVERY_S.
set -u
SHARE=${RD_SHARE_CMD:-/usr/local/libexec/rdocker-share}   # root-owned copy (install-worker-mac.sh), never PATH
RDU=${RD_USER:-rd}
SLOTS=${RD_SLOTS_DIR:-/Users/$RDU/rr/slots}
STATUS=${RD_STATUS_FILE:-/Users/Shared/rdocker/status}
REQ=${RD_STOP_REQ:-/Users/Shared/rdocker/stop-jobs}
PKILL=${RD_PKILL:-/usr/bin/pkill}
CONF=${RD_SSHD_CONF:-/etc/ssh/rdocker/sshd_config}
PLIST=${RD_SSHD_PLIST:-/Library/LaunchDaemons/com.rdocker.sshd.plist}
LABEL=com.rdocker.sshd
IFCONFIG=${RD_IFCONFIG:-/sbin/ifconfig}
LSOF=${RD_LSOF:-/usr/sbin/lsof}
LCTL=${RD_LAUNCHCTL:-/bin/launchctl}
CAFF=${RD_CAFFEINATE:-/usr/bin/caffeinate}
PMSET=${RD_PMSET:-/usr/bin/pmset}
BATT_MIN=${RD_BATT_MIN:-10}                 # on battery below this %: stop holding the Mac awake
BATT_RESUME=${RD_BATT_RESUME:-15}           # and hold again from this % (or on AC): no flapping around the limit
NOSLEEP_MARK=${RD_NOSLEEP_MARK:-/var/db/rdocker-disablesleep}
TICK=${RD_TICK_S:-15}
TICKS=${RD_TICKS:-0}
TUNE=${RD_TUNE:-/usr/local/libexec/rd-tune}   # root-owned copy (install-worker-mac.sh)
LOCK=${RD_LOCK:-/usr/local/libexec/rd-confined}   # there on a locked Mac: whatever runs as rd goes through it
SUDO=${RD_SUDO:-/usr/bin/sudo}
PRUNE_EVERY=${RD_PRUNE_EVERY_S:-600}

log() { echo "$(date +%Y-%m-%dT%H:%M:%S%z) $*"; }

# ------------------------------------------------------------------------------------------------ awake
cpid="" chold="" last_lvl="" last_mode="" low=1   # low=1 at start: on battery it holds from 15 %, not 10 %
mine() {    # $cpid is still the caffeinate this loop started: our child, named like $CAFF (never a reused pid)
  [ -n "$cpid" ] || return 1
  # shellcheck disable=SC2046  # two words on purpose: ppid and command path
  set -- $(ps -o ppid= -o comm= -p "$cpid" 2>/dev/null)
  [ "${1:-}" = "$$" ] && [ "${2##*/}" = "${CAFF##*/}" ]
}
release() { if mine; then kill "$cpid" 2>/dev/null; wait "$cpid" 2>/dev/null; fi; cpid="" chold=""; }
sleep_disabled() {   # 0 | 1: the Mac's own SleepDisabled setting (unreadable = 0)
  v=$("$PMSET" -g 2>/dev/null | awk '$1 == "SleepDisabled" { print $2; exit }')
  [ "$v" = 1 ] && echo 1 || echo 0
}
nosleep_on() {
  cur=$(sleep_disabled)
  if [ -f "$NOSLEEP_MARK" ]; then [ "$cur" = 1 ] && return 0          # ours and still on
  else [ "$cur" = 1 ] && return 0; fi                                   # on without our mark: the owner's, leave it
  : > "$NOSLEEP_MARK" || { log "disablesleep not set (cannot write $NOSLEEP_MARK)"; return 0; }   # intent first, then the switch
  if "$PMSET" -a disablesleep 1 >/dev/null 2>&1; then log "disablesleep on (sharing: Mac stays awake, lid closed too)"
  else log "disablesleep on failed (mark kept: the switch may be half set; retried next tick)"; fi
}
nosleep_off() {
  [ -f "$NOSLEEP_MARK" ] || return 0
  if "$PMSET" -a disablesleep 0 >/dev/null 2>&1; then rm -f "$NOSLEEP_MARK"; log "disablesleep off"
  else log "disablesleep off failed (will retry)"; fi
}
rest() { release; nosleep_off; }
trap 'rest; exit 0' TERM INT HUP
power() {   # -> src (ac | batt | unknown) and pct: the lowest present InternalBattery. A Mac with no battery that
            # says "AC Power" is ac; a reading that fails or cannot be parsed is unknown (nothing is held then)
  src=unknown pct=100
  out=$("$PMSET" -g batt 2>/dev/null) || return 0
  case $out in *"Battery Power"*) src=batt ;; *"AC Power"*) src=ac ;; *) return 0 ;; esac
  p=$(printf '%s\n' "$out" | awk '/InternalBattery/ { for (i = 1; i <= NF; i++) if ($i ~ /^[0-9]+%;?$/) { v = $i + 0; if (m == "" || v < m) m = v } } END { if (m != "") print m }')
  case $p in
    ''|*[!0-9]*) case $out in *InternalBattery*) src=unknown ;; esac ;;   # a battery line we cannot read; no battery line = a desktop
    *) pct=$p ;;
  esac
}
hold() {    # $1 = caffeinate flag; one assertion, replaced when the flag changes
  [ -n "$cpid" ] && ! mine && cpid="" chold=""
  [ "$chold" = "$1" ] && return 0
  release
  "$CAFF" "$1" -w $$ & cpid=$! chold=$1
}
awake() {
  lvl=$("$SHARE" level 2>/dev/null)
  case $lvl in off|low|medium|high|custom|max) ;; *) lvl=unknown ;; esac
  [ "$lvl" != "$last_lvl" ] && log "share level $lvl"
  last_lvl=$lvl
  mode=rest src=ac pct=100
  case $lvl in
    low|medium|high|custom|max)
      power
      case $src in
        ac) low=0 mode=ac ;;
        batt)
          if [ "$pct" -lt "$BATT_MIN" ]; then low=1
          elif [ "$low" = 1 ] && [ "$pct" -lt "$BATT_RESUME" ]; then low=1
          else low=0; fi
          [ "$low" = 1 ] || mode=batt ;;
      esac ;;
  esac
  case $mode in
    ac)   hold -s; nosleep_on ;;
    batt) hold -i; nosleep_on ;;
    *)    rest ;;
  esac
  [ "$mode" = "$last_mode" ] && return 0
  case $mode in
    ac)   log "awake hold (plugged in and sharing)" ;;
    batt) log "awake hold (on battery at $pct %: no sleep, lid open or closed, until below $BATT_MIN %)" ;;
    *)    if [ "$src" = unknown ] && [ "$lvl" != off ] && [ "$lvl" != unknown ]; then log "awake release (power state unreadable: the Mac sleeps as usual)"
          elif [ "$src" = batt ] && [ "$low" = 1 ] && [ "$lvl" != off ] && [ "$lvl" != unknown ]; then log "awake release (battery $pct %: the Mac sleeps as usual until $BATT_RESUME %)"
          elif [ -n "$last_mode" ] && [ "$last_mode" != rest ]; then log "awake release (share $lvl)"; fi ;;
  esac
  last_mode=$mode
}

# ------------------------------------------------------------------------------------------------- sshd
miss=0
sshd_heal() {
  ip=$(awk '$1 == "ListenAddress" { print $2; exit }' "$CONF" 2>/dev/null)
  port=$(awk '$1 == "Port" { print $2; exit }' "$CONF" 2>/dev/null)
  [ -n "$ip" ] && [ -n "${port:-}" ] || return 0
  "$IFCONFIG" 2>/dev/null | grep -q "inet $ip " || { miss=0; return 0; }    # Tailscale not up: nothing can bind
  if "$LSOF" -nP -iTCP@"$ip":"$port" -sTCP:LISTEN -t >/dev/null 2>&1; then miss=0; return 0; fi
  miss=$((miss + 1))
  [ "$miss" -ge 2 ] || return 0
  if "$LCTL" print "system/$LABEL" >/dev/null 2>&1; then
    if "$LCTL" kickstart -k "system/$LABEL" >/dev/null 2>&1; then log "sshd kickstart (nothing listening on $ip:$port)"
    else log "sshd kickstart failed (nothing listening on $ip:$port)"; fi
  elif [ -f "$PLIST" ]; then
    if "$LCTL" bootstrap system "$PLIST" >/dev/null 2>&1; then log "sshd bootstrap $PLIST (was not loaded)"
    else log "sshd bootstrap failed ($PLIST)"; fi
  else log "sshd missing: no $LABEL loaded and no $PLIST"; fi
  miss=-2    # give it a minute before the next try
}

# ----------------------------------------------------------------------------------------------- status
last_status="" status_at=0
jobs_here() {   # held slots: a .who (never a symlink) whose pid is alive
  n=0
  for w in "$SLOTS"/*.who; do
    [ -f "$w" ] && [ ! -L "$w" ] || continue
    pid=$(awk '{ print $3; exit }' "$w" 2>/dev/null)
    case $pid in ''|*[!0-9]*) continue ;; esac
    kill -0 "$pid" 2>/dev/null && n=$((n + 1))
  done
  echo "$n"
}
status() {
  j=$(jobs_here) now=$(date +%s)
  [ "$j" = "$last_status" ] && [ $((now - status_at)) -lt 45 ] && return 0
  d=$(dirname "$STATUS")
  [ -d "$d" ] && [ ! -L "$d" ] || return 0
  t=$(mktemp "$d/.status.XXXXXX") || return 0   # a fresh name (O_EXCL): never through a planted file
  if printf 'jobs=%s\nts=%s\n' "$j" "$now" > "$t" && chmod 644 "$t" && mv -f "$t" "$STATUS"; then
    [ "$j" != "$last_status" ] && log "jobs running here: $j"
    last_status=$j status_at=$now
  else rm -f "$t"; fi
}

# ------------------------------------------------------------------------------------------------- stop
again=0
stop_jobs() {
  if [ -f "$REQ" ] && [ ! -L "$REQ" ]; then
    rm -f "$REQ"
    "$PKILL" -USR1 -U "$RDU" -f '^rrun-runner' 2>/dev/null
    log "stop: the owner stopped the jobs here (USR1 to $RDU's runners)"
    again=1
  elif [ -L "$REQ" ]; then rm -f "$REQ"
  elif [ "$again" = 1 ]; then
    "$PKILL" -USR1 -U "$RDU" -f '^rrun-runner' 2>/dev/null   # a keeper forked after the first one
    again=0
  fi
}

# ------------------------------------------------------------------------------------------------ prune
prune_at=0
prune() {
  now=$(date +%s)
  [ $((now - prune_at)) -ge "$PRUNE_EVERY" ] || return 0
  prune_at=$now
  [ -f "$TUNE" ] && [ ! -L "$TUNE" ] || return 0
  # as rd (never root: it only ever touches rd's own ~/rr and Colima); rd-tune holds the lock, so a slow
  # prune is never doubled; its lines are timestamped like ours
  set -- /bin/bash "$TUNE" prune
  [ ! -f "$LOCK" ] || set -- /bin/sh "$LOCK" --service "$@"
  ( "$SUDO" -n -u "$RDU" -H "$@" </dev/null 2>&1 |
      while IFS= read -r line; do log "$line"; done ) &
}

n=0
log "start (tick ${TICK}s)"
while :; do
  stop_jobs
  awake
  status
  sshd_heal
  prune
  n=$((n + 1))
  [ "$TICKS" -gt 0 ] && [ "$n" -ge "$TICKS" ] && break
  sleep "$TICK" & wait $!
done
rest
