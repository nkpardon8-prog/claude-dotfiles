#!/bin/bash
# rd-tune: the worker optimizer, run as root every 30 s by rd-tune.timer (installed by provision-linux.sh).
#  * slots.cap: ~$RD_USER/rr/slots.cap = how many rrun slots the runner may use right now, from live
#    free memory and temperature (never above MAX_SLOTS from /etc/rdocker/tune.conf); 0 while rd-doctor's
#    drain marker (/run/rdocker/drain) is fresh (touched in the last 5 min: a dead doctor never holds a
#    worker drained). Precedence: owner share switch > doctor drain > this cap > fleet slots (rd-doctor.sh);
#  * WSL only: drop the page cache when memory runs low (the Windows host does not reclaim it);
#  * restart docker / sshd when they are down (at most once per 5 min each);
#  * prune ~/rr, also while runs are in progress (never a mirror a run uses, nothing used in the last
#    30 min): every 30 min, ~/rr/w mirrors and ~/rr/deps entries unused 2 days, and ~/rr/git stores
#    unused 1 day that have no mirror (the client's next push makes a new one); on every tick, while the
#    ~/rr filesystem is low on space, least-recently-used mirrors, then store entries (see prune());
#    every 30 min, the pool result cache ~/rr/rcache (home worker): expired, then LRU over RCACHE_MAX_MB;
#    Linux, ~/rr on an rd-rrfs disk image: fstrim ~/rr while the disk holding the image is low (see trim_rr). A
#    trim only returns space the image already freed; when data on that disk itself keeps it under rd-doctor's
#    drain line, the doctor drains the worker and its log says so: an operator then shrinks the image or frees
#    the disk;
#    Every 30 min and only while no rrun slot is held: npm cache over 1 GB, and - on non-home workers
#    only - stopped containers (> 24 h) and images (unused, built > 72 h ago), never anything labelled
#    rdocker.keep nor a KEEP_IMAGE_REPOS image (the DB images; see pin_keep_images) (the home host's
#    janitor owns those);
#  * `rd-tune prune` (as the rd user, e.g. a Mac worker): just the ~/rr prune below, single instance
#    (~/rr/state/prune.lock), at low priority (nice 19; macOS taskpolicy -b, Linux ionice -c3) while the disk has room, started over at
#    normal priority once it runs low (prune_quiet). A Mac worker
#    has no systemd: its root daemon rd-worker-mac runs this as rd every 10 min (install-worker-mac.sh copies
#    this file to /usr/local/libexec/rd-tune); `rd-tune prune-loop [interval s]` is the same as a loop rd can
#    start detached by itself (one per worker: ~/rr/state/prune-loop.lock; log ~/rr/log/prune.log).
#    On macOS ~/rr is its own small volume (an 80 GB APFS quota) that fills in an evening, so pressure starts
#    below 25 % free (target 30 %) and the recent-use guard is 10 min (defaults below; env / tune.conf win),
#    and under pressure the worker's Colima (its VM disk is on ~/rr too: ~/.colima -> ~/rr/home/colima) is
#    pruned as well - only while Colima already runs, never started for it (see docker_prune);
#  * `rd-tune bench` (any user, e.g. over ssh): fixed CPU fixture -> ~/rr/speed (float, i7-6700 = 1.0).
#    A Mac worker may have no rd-tune installed: `rdocker bench-worker <name>` pipes this file over ssh
#    (`bash -s bench`), so bench must never read stdin and must find mise's node without shims.
# Test hooks (env): RD_MEMINFO, RD_TEMP_FILES, RD_CAP_FILE, RD_CONF, RD_RR_ROOT, RD_STATE_DIR,
# RD_NO_SERVICES=1, RD_DRAIN_FILE, RD_WSL=0|1, RD_BENCH_N, RD_BENCH_REF, RD_DF_CMD (prints what `df -Pk <path>` does),
# RD_OS (default uname -s), RD_DOCKER_SOCK (a Mac's Colima socket), RR_COLIMA, RD_FINDMNT, RD_SYS_BLOCK, RD_FSTRIM,
# RD_UID, RD_TMP_ROOT (default /tmp), RD_PRUNE_WATCH_S. `rd-tune --source` only defines the functions.
set -u
CONF="${RD_CONF:-/etc/rdocker/tune.conf}"
# shellcheck disable=SC2034  # HEAVY_SLOTS: read by the runner's probe via tune.conf
RD_USER=rd MAX_SLOTS=2 HEAVY_SLOTS=1 IS_HOME=0
OS=${RD_OS:-$(uname -s)}
is_mac() { [ "$OS" = Darwin ]; }
# ~/rr disk-pressure thresholds and the recent-use guard (env, or tune.conf, which wins): see prune()
if is_mac; then   # a Mac's ~/rr: its own small volume (see the header)
  PRUNE_MIN_FREE_PCT=${PRUNE_MIN_FREE_PCT:-25} PRUNE_TARGET_FREE_PCT=${PRUNE_TARGET_FREE_PCT:-30}
  PRUNE_MIN_FREE_GB=${PRUNE_MIN_FREE_GB:-10} PRUNE_TARGET_FREE_GB=${PRUNE_TARGET_FREE_GB:-15}
  PRUNE_RECENT_S=${PRUNE_RECENT_S:-600}
fi
PRUNE_MIN_FREE_PCT=${PRUNE_MIN_FREE_PCT:-20} PRUNE_TARGET_FREE_PCT=${PRUNE_TARGET_FREE_PCT:-25}
PRUNE_MIN_FREE_GB=${PRUNE_MIN_FREE_GB:-25} PRUNE_TARGET_FREE_GB=${PRUNE_TARGET_FREE_GB:-30}
PRUNE_RECENT_S=${PRUNE_RECENT_S:-1800}
GIT_IDLE_LOW_S=3600        # ~/rr/git stores on a low disk, one at a time; never one a waiting run names
PRUNE_URGENT_RECENT_S=60   # the guard for mirrors once the disk is below half its minimum
# image repositories (any tag; space-separated) the docker prune never removes: see pin_keep_images
KEEP_IMAGE_REPOS=${KEEP_IMAGE_REPOS:-postgres}
# shellcheck disable=SC1090
[ -r "$CONF" ] && . "$CONF"
# sha256 chain steps/s (4 threads) of the i7-6700 reference. UNCALIBRATED until measured on the HP.
BENCH_REF=${RD_BENCH_REF:-1200000}
MEMINFO="${RD_MEMINFO:-/proc/meminfo}"
CAP_FILE="${RD_CAP_FILE:-$(getent passwd "$RD_USER" 2>/dev/null | cut -d: -f6)/rr/slots.cap}"   # no getent on macOS
STATE="${RD_STATE_DIR:-/run/rdocker-tune}"
DRAIN_FILE="${RD_DRAIN_FILE:-/run/rdocker/drain}"   # rd-doctor's; only rd-doctor writes or removes it

meminfo_kb() { awk -v k="$1:" '$1 == k { print $2 }' "$MEMINFO"; }

mem_free_pct() {
  local total avail
  total=$(meminfo_kb MemTotal); avail=$(meminfo_kb MemAvailable)
  [ -n "$total" ] && [ "${total:-0}" -gt 0 ] && [ -n "$avail" ] || { echo 0; return; }   # unreadable = no room
  echo $(( avail * 100 / total ))
}

max_temp_c() {   # hottest sensor in whole degrees C, 0 when none
  local f v best=0
  # shellcheck disable=SC2086
  for f in ${RD_TEMP_FILES:-/sys/class/hwmon/hwmon*/temp*_input}; do
    [ -r "$f" ] || continue
    v=$(cat "$f" 2>/dev/null) || continue
    case "$v" in ''|*[!0-9]*) continue ;; esac
    v=$(( v / 1000 )); [ "$v" -gt "$best" ] && best=$v
  done
  echo "$best"
}

compute_cap() {   # $1 free mem %, $2 temp C -> slots (>= 1: a worker with 0 slots would just look dead)
  local pct=$1 temp=$2 cap=$MAX_SLOTS half
  half=$(( (MAX_SLOTS + 1) / 2 ))
  if [ "$pct" -lt 15 ] || [ "$temp" -ge 90 ]; then cap=1
  elif [ "$pct" -lt 25 ] || [ "$temp" -ge 80 ]; then [ "$cap" -gt "$half" ] && cap=$half
  fi
  [ "$cap" -lt 1 ] && cap=1
  echo "$cap"
}

doctor_drained() { [ -f "$DRAIN_FILE" ] && [ -n "$(find "$DRAIN_FILE" -mmin -5 2>/dev/null)" ]; }

is_wsl() { [ "${RD_WSL:-}" = 1 ] || { [ "${RD_WSL:-}" != 0 ] && grep -qi microsoft /proc/version 2>/dev/null; }; }

stamped_within() {   # $1 = name, $2 = seconds: true when stamped less than that long ago
  local f="$STATE/$1"
  [ -f "$f" ] && [ $(( $(date +%s) - $(cat "$f" 2>/dev/null || echo 0) )) -lt "$2" ]
}
stamp() { mkdir -p "$STATE" 2>/dev/null && date +%s > "$STATE/$1" 2>/dev/null; }
cooldown_ok() {   # $1 = name, $2 = seconds (default 300); true when not acted on within that long (then stamps it)
  stamped_within "$1" "${2:-300}" && return 1
  stamp "$1"
}

write_cap() {   # only when the value changed; atomic; owned by RD_USER
  local want=$1 dir tmp
  [ "$(cat "$CAP_FILE" 2>/dev/null)" = "$want" ] && return 0
  dir=$(dirname "$CAP_FILE"); mkdir -p "$dir"
  tmp=$(mktemp "$dir/.slots.cap.XXXXXX") && echo "$want" > "$tmp" && chmod 644 "$tmp" && mv -f "$tmp" "$CAP_FILE"
  [ "$(id -u)" = 0 ] && chown "$RD_USER": "$dir" "$CAP_FILE" 2>/dev/null
  return 0
}

user_home() {   # getent (Linux), else dscl (macOS)
  local h; h=$(getent passwd "$RD_USER" 2>/dev/null | cut -d: -f6)
  [ -n "$h" ] || h=$(dscl . -read "/Users/$RD_USER" NFSHomeDirectory 2>/dev/null | awk '{ print $2 }')
  echo "$h"
}
rr_root() { echo "${RD_RR_ROOT:-$(user_home)/rr}"; }

idle_run() {   # $1 = what: `rd-tune __idle $1` once no rrun slot is held (a run in progress could be using
  # anything). Any slot held, or one it cannot open, or a symlink = nothing done, status 0 (fail closed).
  # "pressure" (a Mac's Colima under disk pressure) keeps every slot held through the cleanup, so no run
  # starts meanwhile; "normal" releases them first, as Linux always did (a slow docker pass never makes
  # the worker refuse jobs). perl flock(2): macOS has no util-linux flock.
  perl -MFcntl=:flock,O_RDWR,O_NOFOLLOW -e '
    $^F = 1023;                                   # the slot fds stay open across the exec
    my ($d, @cmd) = @ARGV; my @held;
    if (-e $d || -l $d) {
      exit 0 if -l $d || !opendir(my $dh, $d);
      for (grep { /^\d+$/ } readdir $dh) {
        my $p = "$d/$_"; exit 0 if -l $p; next unless -f $p;
        sysopen(my $f, $p, O_RDWR | O_NOFOLLOW) or exit 0;
        flock($f, LOCK_EX | LOCK_NB) or exit 0;
        push @held, $f;
      }
    }
    @held = () unless $cmd[-1] eq "pressure";     # closed = released
    exec @cmd or exit 127' "$(rr_root)/slots" /bin/bash "$SELF" __idle "$1"
}

tmo() {   # $1 = seconds, then the command; over that its process group gets TERM, then KILL (exit 124).
  # (alarm + exec alone would not stop a Go CLI like docker or colima: it ignores SIGALRM)
  perl -e 'my $t = shift; my $p = fork; exit 1 unless defined $p;
    if (!$p) { setpgrp(0, 0); exec @ARGV or exit 127 }
    my $fired = 0;
    $SIG{ALRM} = sub { $fired = 1; kill "TERM", -$p; sleep 3; kill "KILL", -$p };
    alarm $t; waitpid($p, 0); exit($fired || $? & 127 ? 124 : $? >> 8)' "$@"
}

# ~/rr pruning. A busy pool always holds some slot, so pruning no longer waits for an idle worker
# (2026-11-11: the HP reached 92% used, 133 GB of mirrors + 53 GB of store, because it did). Instead:
#  * age rule (every 30 min): mirrors ~/rr/w/<slug>-<wt12> and store entries ~/rr/deps/<key> unused 2 days;
#  * disk-pressure rule (every tick; just one df unless low): below PRUNE_MIN_FREE_PCT % or
#    PRUNE_MIN_FREE_GB free on the ~/rr filesystem, git stores idle for GIT_IDLE_LOW_S (no mirror, run or
#    waiting run of theirs) go first, then mirrors, then store entries, the least recently used first and one
#    at a time, until PRUNE_TARGET_FREE_PCT % and PRUNE_TARGET_FREE_GB are free or nothing more is eligible.
#    Still below HALF the minimum then: mirrors unused for PRUNE_URGENT_RECENT_S, until
#    the minimum is reached (ten 3 GB mirrors in ten minutes filled a 42 GB volume, each inside the recent guard). The runner's ready copies and junk (~/rr/deps/.ready-*, .junk-*: rr_runner.pl tend_store) go
#    before all of them, and after 1 h in any case.
# Never evicted: a mirror a run uses, and anything used in the last PRUNE_RECENT_S (a run may be preparing
# it). "Uses": the runner flocks slots/<i> for the run's whole life, BEFORE it touches its mirror or the
# store, and writes <i>.who = "<repo_slug> <epoch> <pid> <wt12>". PRUNE_PL takes every free slot (so no
# run can start while it picks), protects the mirror a held slot's .who names (an old 3-field .who: the
# whole repo; a held slot with a garbled/stale .who: every mirror, fail closed) and the mirror a .who
# with a live pid names even when its slot is free; a dead pid on a free slot protects nothing (the same
# rules as rd_janitor's ~/rr housekeeping). A picked entry is renamed into ~/rr/.trash (atomic: a
# concurrent `cp` of a store entry then fails loudly and the runner falls back to npm ci, it never gets
# half a tree) and deleted after the slots are released (empty_trash).
# Store entries are copied into a mirror (store_clone: cp -a --reflink=auto), never linked, so deleting
# one never touches a mirror; store_clone bumps the entry's mtime right before its cp, and store_save
# writes a .tmp-<key>.<pid> (kept 1 h) then renames it, so the recent guard covers a prepare in progress.
# shellcheck disable=SC2016  # Perl, expanded by perl
PRUNE_PL='
use strict; use warnings;
use Fcntl qw(:flock O_RDWR O_NOFOLLOW);
my ($R, $kind, $max_age, $recent, $limit, $trash) = @ARGV;
$ENV{PATH} = "/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin";
sub mtime { my @s = lstat $_[0]; @s ? $s[9] : 0 }
sub git { system("git", "-c", "core.hooksPath=/dev/null", @_) == 0 }
my (%busy, %inuse, @held);
if ($kind eq "git" && opendir(my $wd, "$R/wait")) {   # before the slots: a run may go from the line to a slot now
    for my $pid (grep { /^[1-9]\d*$/ } readdir $wd) {
        next unless kill(0, $pid) || $!{EPERM};
        my $line = "";
        if (!-l "$R/wait/$pid" && -f _ && open(my $w, "<", "$R/wait/$pid")) { $line = <$w> // ""; close $w }
        if ($line =~ / repo=([A-Za-z0-9._-]+)$/) { $busy{$1} = 1 }
        elsif ($max_age < 25200) { $max_age = 25200 }   # an older client: longer than it waits after its push (6 h)
    }
}
if ($kind =~ /^(?:w2?|git)$/ && opendir(my $sd, "$R/slots")) {
    for my $s (sort grep { /^\d+$/ } readdir $sd) {
        sysopen(my $fh, "$R/slots/$s", O_RDWR | O_NOFOLLOW) or next;
        my $free = flock($fh, LOCK_EX | LOCK_NB);
        my ($who, $slug, $pid, $wt) = ("");
        if (open(my $w, "<", "$R/slots/$s.who")) { $who = <$w> // ""; close $w }
        chomp $who;
        ($slug, $pid, $wt) = $who =~ /^([A-Za-z0-9._-]+) \d+ (\d+)(?: ([A-Za-z0-9._-]+))?$/;
        my $alive = defined $pid && $pid > 0 && kill(0, $pid);
        if ($free) {
            push @held, $fh;                      # held until we exit: no run starts in this slot
            next unless $alive;                   # stale .who (dead pid) protects nothing
        } else {
            my @wst = lstat "$R/slots/$s.who";
            my @lst = stat $fh;
            undef $slug unless $alive && @wst && @lst && $wst[9] >= $lst[9];
        }
        if    (!defined $slug) { $busy{"*"} = 1 }
        elsif (defined $wt)    { $inuse{"$slug-$wt"} = 1 }
        else                   { $busy{$slug} = 1 }
    }
}
sub last_use {                                    # newest of the dir and (mirror) its worktree index/HEAD
    my ($p) = @_;
    my $last = mtime($p);
    if ($kind eq "git") {                         # a push writes a ref and, for new commits, objects
        for (map { "$p/$_" } qw(refs/rrun objects objects/pack packed-refs)) { my $t = mtime($_); $last = $t if $t > $last }
    }
    if ($kind =~ /^w2?$/ && open(my $g, "<", "$p/.git")) {
        my ($admin) = (<$g> // "") =~ /^gitdir: (.+)$/;
        close $g;
        if (defined $admin) {
            for ("$admin/index", "$admin/HEAD") { my $t = mtime($_); $last = $t if $t > $last }
        }
    }
    $last;
}
my $spare = $kind eq "ready";                     # ready copies and junk, beside the entries
my %mirrored;                                     # repos with a mirror: it is a worktree of their git store
if ($kind eq "git") {
    for my $w ("w", "w2") {
        opendir(my $wd, "$R/$w") or next;
        /^(.+)-[0-9a-f]{12}$/ and $mirrored{$1} = 1 for readdir $wd;
    }
}
my $dir = "$R/" . ($spare ? "deps" : $kind);
exit 0 if -l $dir;                                # never through a symlink out of ~/rr
opendir(my $dh, $dir) or exit 0;
my @cand;
for my $e (readdir $dh) {
    my $p = "$dir/$e";
    next if -l $p || !-d _;
    my $floor = $recent;
    if ($spare) { next unless $e =~ /^\.(?:ready|junk)-[0-9a-f]{32}$/ }
    elsif ($kind =~ /^w2?$/) {
        my ($slug) = $e =~ /^(?!\.)([A-Za-z0-9._-]+)-[0-9a-f]{12}$/ or next;
        next if $busy{"*"} || $busy{$slug} || $inuse{$e};
    } elsif ($kind eq "git") {
        my ($slug) = $e =~ /^(?!\.)([A-Za-z0-9._-]+)\.git$/ or next;
        next if $busy{"*"} || $busy{$slug} || $mirrored{$slug} || grep { /^\Q$slug\E-[0-9a-f]{12}$/ } keys %inuse;
    } elsif ($e =~ /^\.tmp-[0-9a-f]{32}\.\d+$/) { $floor = 3600 if $floor < 3600 }   # a save in progress
    elsif ($e !~ /^[0-9a-f]{32}$/) { next }
    my $age = time - last_use($p);
    next if $age < $floor || $age < $max_age;
    push @cand, [$age, $e];
}
my $n = 0;
for (sort { $b->[0] <=> $a->[0] || $a->[1] cmp $b->[1] } @cand) {   # least recently used first
    last if $limit && $n >= $limit;
    my ($age, $e) = @$_;
    my $p = "$dir/$e";
    next if time - last_use($p) < $recent;       # used since we listed it
    rename($p, "$trash/$kind-$e.$$.$n") or next;
    $n++;
    printf "TRASH %s %s %d\n", $kind, $e, $age / 3600;
    next unless $kind =~ /^w2?$/;
    unlink "$dir/.$e.envlist";
    my ($slug, $wt12) = $e =~ /^(.+)-([0-9a-f]{12})$/;
    my $bare = "$R/git/$slug.git";
    if (-d $bare && !-l $bare) {
        git("-C", $bare, "worktree", "prune");
        git("-C", $bare, "update-ref", "-d", "refs/rrun/$wt12");
    }
}
'

# Free space of the ~/rr filesystem -> "<free %> <free GB>"; empty when unknown.
# RD_DF_CMD: test hook, a command printing what `df -Pk <path>` prints.
disk_free() {
  ${RD_DF_CMD:-df -Pk} "$1" 2>/dev/null | awk 'NR == 2 && $2 > 0 { printf "%d %d\n", $4 * 100 / $2, $4 / 1048576 }'
}

# A locked Mac (rd-confined) refuses every job while its own disk has under 15 GB free, whatever ~/rr's quota has left:
# the prune starts before that line and stops well above it.
LOCK=${RD_LOCK:-/usr/local/libexec/rd-confined}
LOCKED_REFUSES_GB=15 LOCKED_MIN_FREE_GB=20 LOCKED_TARGET_FREE_GB=25
mac_disk_under() {   # $1 = rr, $2 = GB: true on a locked Mac whose own disk has less free; unknown = no
  local f; is_mac && [ -e "$LOCK" ] || return 1
  f=$(disk_free "$(dirname "$1")"); [ -n "$f" ] && [ "${f#* }" -lt "$2" ]
}

disk_low() {   # $1 = a path (~/rr, or the image file): true below the minimum free (% or GB); unknown = not low
  local f; f=$(disk_free "$1"); [ -n "$f" ] || return 1
  # shellcheck disable=SC2086
  set -- $f "$1"
  [ "$1" -lt "$PRUNE_MIN_FREE_PCT" ] || [ "$2" -lt "$PRUNE_MIN_FREE_GB" ] || mac_disk_under "$3" "$LOCKED_MIN_FREE_GB"
}

disk_very_low() {   # $1 = rr: true below half of either minimum; unknown = no
  local f; f=$(disk_free "$1"); [ -n "$f" ] || return 1
  # shellcheck disable=SC2086
  set -- $f "$1"
  [ $(( $1 * 2 )) -lt "$PRUNE_MIN_FREE_PCT" ] || [ $(( $2 * 2 )) -lt "$PRUNE_MIN_FREE_GB" ] ||
    mac_disk_under "$3" "$LOCKED_REFUSES_GB"
}

disk_ok() {    # $1 = rr: true once the target free (% and GB) is reached; unknown = done
  local f; f=$(disk_free "$1"); [ -n "$f" ] || return 0
  # shellcheck disable=SC2086
  set -- $f "$1"
  [ "$1" -ge "$PRUNE_TARGET_FREE_PCT" ] && [ "$2" -ge "$PRUNE_TARGET_FREE_GB" ] &&
    ! mac_disk_under "$3" "$LOCKED_TARGET_FREE_GB"
}

# rd-rrfs (Linux): ~/rr can be an XFS image file, loop-mounted without discard (rd-rrfs.sh), so blocks freed inside
# it stay allocated in the file - and taken from the disk holding it, which rd-doctor drains on (rrfs_under) - until
# an fstrim. While that disk is below PRUNE_MIN_FREE_PCT % or PRUNE_MIN_FREE_GB, root trims ~/rr at most every
# 10 min. Only what is mounted at exactly ~/rr right now counts: a /dev/loopN whose backing file (resolved: a
# symlinked image is measured where it is) sits on a disk - never a tmpfs, so not the RAM volume (its image is
# mounted with discard). RD_FINDMNT / RD_SYS_BLOCK / RD_FSTRIM / RD_UID: test hooks.
rr_image_file() {   # $1 = rr -> the disk image file ~/rr is loop-mounted from right now, else nothing
  local dev f fs
  is_mac && return 0
  dev=$(${RD_FINDMNT:-findmnt} -n -o SOURCE --mountpoint "$1" 2>/dev/null | tail -n 1)
  [[ $dev =~ ^/dev/loop[0-9]+$ ]] || return 0
  f=$(cat "${RD_SYS_BLOCK:-/sys/block}/${dev#/dev/}/loop/backing_file" 2>/dev/null) || return 0
  # a deleted backing file reads "<path> (deleted)": no such file, nothing
  f=$(perl -MCwd=abs_path -e 'my $p = abs_path($ARGV[0]); print $p if defined $p && -f $p' "$f")
  [ -n "$f" ] || return 0
  fs=$(${RD_FINDMNT:-findmnt} -n -o FSTYPE --target "$f" 2>/dev/null | tail -n 1)
  case "$fs" in ''|tmpfs|ramfs) return 0 ;; esac
  echo "$f"
}

trim_rr() {   # $1 = rr; root on Linux (the timer)
  local rr=$1 img io="" rc
  [ "${RD_UID:-$(id -u)}" = 0 ] || return 0
  img=$(rr_image_file "$rr"); [ -n "$img" ] && disk_low "$img" || return 0
  stamped_within rr-trim 600 && return 0
  # checked again right before: a cutover may have unmounted it. What is left (an unmount between this check and
  # fstrim's open) can only trim the host filesystem under ~/rr once: a trim never deletes data.
  [ "$(rr_image_file "$rr")" = "$img" ] || return 0
  stamp rr-trim || return 0   # no cooldown record = no trim (else a full /run trims every tick)
  command -v ionice >/dev/null 2>&1 && io="ionice -c3"
  # shellcheck disable=SC2086
  tmo 60 nice -n 19 $io "${RD_FSTRIM:-fstrim}" "$rr" >/dev/null 2>&1; rc=$?
  [ "$rc" = 0 ] || echo "rd-tune: fstrim $rr failed (rc $rc)"
  return 0
}

empty_trash() {   # $1 = rr; low priority, so a big delete does not starve the runs; low on space: as fast as it can
  local t="$1/.trash" slow="nice -n 19"
  [ -d "$t" ] && [ ! -L "$t" ] || return 0
  if disk_low "$1"; then
    slow=""
    # A mirror is some 100,000 small files, and one low-priority rm loses to the jobs that fill the disk: first the
    # packages (<entry>/client/node_modules/<package>), several at a time. Not as root: a path several folders deep
    # could be swapped for a symlink before its rm starts.
    [ "$(id -u)" = 0 ] ||
      find "$t" -mindepth 4 -maxdepth 4 -print0 2>/dev/null | xargs -0 -n 40 -P 4 rm -rf 2>/dev/null
  elif command -v ionice >/dev/null 2>&1; then slow="$slow ionice -c3"; fi
  # shellcheck disable=SC2086
  find "$t" -mindepth 1 -maxdepth 1 -exec $slow rm -rf {} + 2>/dev/null && return 0
  [ "$(id -u)" != 0 ] || return 0                   # root needs no write bit
  # only directories: a file's mode is shared with every other hard link to it
  find "$t" -type d ! -perm -700 -exec chmod u+rwx {} \; 2>/dev/null
  # shellcheck disable=SC2086
  find "$t" -mindepth 1 -maxdepth 1 -exec $slow rm -rf {} + 2>/dev/null
}

evict() {   # $1 rr, $2 w|w2|deps|ready|git, $3 max age s, $4 limit (0 = all), $5 why; logs what went; 0 when anything did
  local rr=$1 kind=$2 why=$5 out line what
  mkdir -p "$rr/.trash" 2>/dev/null
  [ -d "$rr/.trash" ] && [ ! -L "$rr/.trash" ] || return 1
  out=$(perl -e "$PRUNE_PL" "$rr" "$kind" "$3" "$PRUNE_RECENT_S" "$4" "$rr/.trash" 2>/dev/null)
  empty_trash "$rr"
  [ -n "$out" ] || return 1
  what=mirror; [ "$kind" = deps ] && what="store entry"; [ "$kind" = ready ] && what="ready copy"
  [ "$kind" = git ] && what="git store"
  while read -r line; do
    # shellcheck disable=SC2086
    set -- $line
    echo "rd-tune: prune rm $what $3 ($why, last used $4h ago)"
  done <<< "$out"
}

# ~/rr/spool (rr_runner.pl detached runs): a run's files 10 min after its result's mtime (.rc / .norun; written
# future-dated while its client may still come back), or 1 h after their last change - never while a keeper
# holds <id>.lock (a live keeper also touches its files every 5 min). Files of any kind, known or not. The
# same rule as rr_runner.pl spool_sweep, which runs only when a detached run ends.
sweep_spool() {
  perl -MFcntl=:flock,O_RDONLY,O_NOFOLLOW -e '
    my $d = "$ARGV[0]/spool"; exit 0 if -l $d || !opendir(my $dh, $d);
    my %g; for (readdir $dh) { push @{ $g{$1} }, $_ if /^([0-9a-f-]{36})\.[a-z][a-z0-9.]*$/ }
    for my $id (keys %g) {
      my $lk = "$d/$id.lock";
      if (!-l $lk && sysopen(my $fh, $lk, O_RDONLY | O_NOFOLLOW)) { my $free = flock($fh, LOCK_SH | LOCK_NB); close $fh; next unless $free }
      my ($new) = sort { $b <=> $a } map { (lstat "$d/$_")[9] // 0 } @{ $g{$id} };
      my $end = (lstat "$d/$id.rc")[9] // (lstat "$d/$id.norun")[9];
      next unless (defined $end && time - $end > 600) || time - $new > 3600;
      unlink map { "$d/$_" } @{ $g{$id} };
    }' "$1" 2>/dev/null
}

# /tmp on a Linux worker: what jobs left there as this account (test fixtures, tool temp folders) once the
# entry and everything in it went unchanged for a day; no job runs that long untouched. Node's compile
# cache stays: every job reuses it. A Mac's per-user temp folder is cleaned by macOS itself.
sweep_tmp() {   # $1 = rr
  local me e n=0 root=${RD_TMP_ROOT:-/tmp}; me=$(id -un)
  if is_mac; then root=$1/jobtmp; [ -d "$root" ] || return 0; fi   # a locked Mac's jobs; macOS cleans its own
  while IFS= read -r -d '' e; do
    [ -n "$(find "$e" -mtime -1 -print -quit 2>/dev/null)" ] && continue
    rm -rf -- "$e" 2>/dev/null; [ -e "$e" ] || [ -L "$e" ] || n=$((n + 1))
  done < <(find "$root" -mindepth 1 -maxdepth 1 -user "$me" -mtime +0 ! -name node-compile-cache -print0 2>/dev/null)
  [ "$n" -gt 0 ] && echo "rd-tune: prune rm $n temp entries in $root (unchanged 1d)"
  return 0
}

# ~/rr/rcache (rd_cache's pool result cache, on the home worker): entries past their TTL (pass 24 h,
# failure 20 min) or unreadable, leases past their expiry or untouched 1 h, temp files over 1 h; then
# the least recently used entries (mtime: a hit touches it) until the store is under RCACHE_MAX_MB.
RCACHE_MAX_MB=${RCACHE_MAX_MB:-512}
prune_rcache() {   # $1 = rr
  perl -MJSON::PP -e '
    my ($d, $cap, $now) = ("$ARGV[0]/rcache", $ARGV[1] * 1048576, time);
    exit 0 if -l $d || !opendir(my $dh, $d);
    my ($tot, @live) = (0);
    for my $n (readdir $dh) {
      my $p = "$d/$n";
      my @st = lstat $p or next;
      next unless -f _;
      if ($n =~ /\.tmp$/) { unlink $p if $now - $st[9] > 3600; next }
      my ($k, $ext) = $n =~ /^([0-9a-f]{64})\.(entry|lease)$/ or next;
      open(my $f, "<", $p) or next;
      my $line = <$f> // ""; close $f;
      my $m = eval { JSON::PP->new->decode($line) };
      if ($ext eq "lease") {
        unlink $p if ref $m ne "HASH" || ($m->{exp} // 0) < $now || $now - $st[9] > 3600;
        next;
      }
      my $ttl = ref $m eq "HASH" && ($m->{rc} // "") =~ /^\d+$/ ? ($m->{rc} == 0 ? 86400 : 1200) : -1;
      if ($ttl < 0 || ($m->{ts} // 0) !~ /^\d+(\.\d+)?$/ || $now - $m->{ts} > $ttl) { unlink $p; next }
      push @live, [$st[9], $st[7], $p, $k]; $tot += $st[7];
    }
    for (sort { $a->[0] <=> $b->[0] } @live) {
      last if $tot <= $cap;
      next unless unlink $_->[2];
      $tot -= $_->[1];
      printf "rd-tune: prune rm pool-cache entry %s (over %d MB, last used %dh ago)\n", substr($_->[3], 0, 12),
        $ARGV[1], ($now - $_->[0]) / 3600;
    }' "$1" "$RCACHE_MAX_MB" 2>/dev/null
}

# Docker on a non-home worker, only while holding every rrun slot (idle_run: a run may have pulled an image
# it has not started yet) and never anything labelled rdocker.keep. Normal (every 30 min): stopped containers > 24 h,
# unused images built > 72 h ago. "pressure" (a Mac whose ~/rr is low: its Colima VM disk lives there; at most every
# 10 min): also every image no container uses (created > 10 min ago) and every anonymous volume none uses
# (API 1.42+, client and server: older ones prune named volumes too), then fstrim in the VM so its sparse
# disk gives the space back. Linux: the system docker while systemd runs
# it. macOS: the worker's own Colima socket, only while Colima already runs (`docker info` answers within
# 20 s); never started here.
docker_up() {
  if is_mac; then
    local s=${RD_DOCKER_SOCK:-$(dirname "$(rr_root)")/.colima/default/docker.sock}
    PATH="$(rr_root)/tools-docker/bin:$PATH:/opt/homebrew/bin:/usr/local/bin"
    [ -S "$s" ] && command -v docker >/dev/null 2>&1 || return 1
    unset DOCKER_CONTEXT DOCKER_API_VERSION          # they would override this socket / the API version
    export DOCKER_HOST="unix://$s"
    tmo 20 docker info >/dev/null 2>&1
  else
    [ -z "${RD_NO_SERVICES:-}" ] && command -v docker >/dev/null 2>&1 && systemctl is-active --quiet docker
  fi
}
# The DB images (KEEP_IMAGE_REPOS, any tag) stay through docker's own prune. `image prune -a --filter until=`
# tests an image's BUILD date, not its last use, and cannot exclude a repository: postgres:17 (dentall's
# provisioner) and postgres:16-alpine (rr_pg_lanes) went at every prune that found no container up, and the
# next DB job re-pulled ~450 MB (2026-11-24). `image prune -a` keeps every image a container uses, even a
# stopped one, and the container prune skips rdocker.keep: so each such local image gets one created,
# never-started pin container (rd-pin-<repo>-<tag>, labels rdocker.keep=1 + rdocker.pin=<repo:tag>, no
# network). When the tag moves to a newer pull, the pin is re-made on it and the old image becomes prunable.
# A pin is removed (by the id just checked) only when its name AND its rdocker.pin label are ours;
# nothing else is touched. A pin that cannot be made (or a listing that fails) skips that image prune.
pin_keep_images() {   # status 1 = a pin could not be made (the caller then skips the image prune)
  local repo list="" ref iid name have hid rest bad=0
  for repo in $KEEP_IMAGE_REPOS; do
    list="$list$(tmo 60 docker image ls --no-trunc --format '{{.Repository}}:{{.Tag}} {{.ID}}' "$repo" 2>/dev/null || echo FAIL)
"
  done
  case "$list" in *FAIL*) return 1 ;; esac
  while read -r ref iid; do
    case "$ref" in *'<none>'*|'') continue ;; esac
    name="rd-pin-$(printf '%s' "$ref" | tr -c 'A-Za-z0-9_.-' '-')"
    # "<id>|<image>|<pin label>|", compared as exact strings (no field splitting: a label is not trimmed)
    have=$(tmo 30 docker container inspect --format '{{.Id}}|{{.Image}}|{{index .Config.Labels "rdocker.pin"}}|' "$name" 2>/dev/null)
    if [ -n "$have" ]; then
      hid=${have%%|*} rest=${have#*|}
      [ "$rest" = "$iid|$ref|" ] && continue                # pinned on the image the tag points at now
      if [ "${rest#*|}" != "$ref|" ]; then                  # that name is not our pin: never touched
        echo "rd-tune: pin $ref: the name $name is taken by another container"; bad=1; continue
      fi
      tmo 60 docker container rm "$hid" >/dev/null 2>&1 || { bad=1; continue; }   # by the id checked above
    fi
    tmo 60 docker container create --pull never --network none --name "$name" --label rdocker.keep=1 \
      --label "rdocker.pin=$ref" "$ref" >/dev/null 2>&1 || { echo "rd-tune: pin $ref: create failed"; bad=1; }
  done <<< "$list"
  return "$bad"
}
docker_prune() {   # $1 = pressure | (empty)
  [ "$IS_HOME" != 1 ] && docker_up || return 0
  local t="tmo 600" api   # a hung daemon never wedges the prune (and its locks)
  local pinned=1
  pin_keep_images || pinned=0                         # before any prune: the DB images stay
  $t docker container prune -f --filter until=24h --filter "label!=rdocker.keep" >/dev/null 2>&1
  if [ "${1:-}" = pressure ]; then
    [ "$pinned" = 1 ] && $t docker image prune -a -f --filter until=10m --filter "label!=rdocker.keep" >/dev/null 2>&1
    # anonymous volumes only (as the mini's janitor): a named one may be kept alive by rdocker.ttl
    api=$(tmo 20 docker version --format '{{.Client.APIVersion}} {{.Server.APIVersion}}' 2>/dev/null)
    if awk -v v="$api" 'BEGIN { n = split(v, w, " "); if (n != 2) exit 1
         for (i = 1; i <= 2; i++) { split(w[i], a, "."); if (a[1] + 0 < 1 || (a[1] == 1 && a[2] + 0 < 42)) exit 1 } }'; then
      $t docker volume prune -f --filter "label!=rdocker.keep" >/dev/null 2>&1
    fi
    is_mac && trim_vm
    echo "rd-tune: prune docker (disk low: unused images and volumes)"
  else
    [ "$pinned" = 1 ] && $t docker image prune -a -f --filter until=72h --filter "label!=rdocker.keep" >/dev/null 2>&1
  fi
}

# A Mac worker's containers live on the Colima VM's own disk (10-120 GB): it can fill while the Mac has room, and
# a busy Mac never reaches idle_run. While less than VM_MIN_FREE_PCT of it is free, stopped containers and untagged
# images older than VM_LEFTOVER_AGE (longer than runs last) go, also while runs hold slots.
VM_MIN_FREE_PCT=30 VM_LEFTOVER_AGE=6h
vm_disk_free_pct() {   # after docker_up; empty = unknown
  tmo 30 "$(colima_bin)" ssh -- df -Pk /var/lib/docker </dev/null 2>/dev/null |
    awk 'NR == 2 && $2 > 0 { printf "%d\n", $4 * 100 / $2 }'
}
vm_disk_prune() {
  local free after old="until=$VM_LEFTOVER_AGE"
  [ "$IS_HOME" != 1 ] && docker_up || return 0
  free=$(vm_disk_free_pct)
  [ -n "$free" ] && [ "$free" -lt "$VM_MIN_FREE_PCT" ] || return 0
  tmo 300 docker container prune -f --filter "$old" --filter "label!=rdocker.keep" >/dev/null 2>&1
  tmo 300 docker image prune -f --filter "$old" --filter "label!=rdocker.keep" >/dev/null 2>&1
  after=$(vm_disk_free_pct)
  echo "rd-tune: prune docker (its own disk low: $free% free, now ${after:-?}%)"
}

colima_bin() { echo "${RR_COLIMA:-$(command -v colima || echo /opt/homebrew/bin/colima)}"; }   # rr_runner.pl's
trim_vm() {   # after docker_up, which set PATH; safe under running containers: only blocks no file uses go back
  local colima; colima=$(colima_bin)
  [ -x "$colima" ] && tmo 120 "$colima" ssh -- sudo fstrim -a </dev/null >/dev/null 2>&1
}

prune() {
  local rr home_dir g kind age low=0; rr=$(rr_root); home_dir=$(dirname "$rr")
  [ -d "$rr" ] || return 0
  empty_trash "$rr"                                   # leftovers of a prune that was killed
  if disk_low "$rr"; then                             # LRU first, one entry per df
    low=1
    if is_mac && cooldown_ok vm-trim 600; then ( docker_up && trim_vm ); fi   # first: it costs no copy
    PRUNE_RECENT_S=0 evict "$rr" ready 0 0 "disk low"   # copies a run can do without, however new
    for kind in git w w2 deps; do
      age=0; [ "$kind" = git ] && age=$GIT_IDLE_LOW_S
      while ! disk_ok "$rr" && evict "$rr" "$kind" "$age" 1 "disk low: $(disk_free "$rr" | awk '{ print $1 "% / " $2 " GB free" }')"; do :; done
    done
    if disk_very_low "$rr"; then for kind in w w2; do   # finished mirrors, however recent
      while disk_low "$rr" && PRUNE_RECENT_S=$PRUNE_URGENT_RECENT_S evict "$rr" "$kind" 0 1 "disk still low: $(disk_free "$rr" | awk '{ print $1 "% / " $2 " GB free" }')"; do :; done
    done; fi
  fi
  if [ "$low" = 1 ] && is_mac; then idle_run pressure; fi
  if is_mac && cooldown_ok vm-disk 540; then ( vm_disk_prune ); fi
  trim_rr "$rr"
  evict "$rr" ready 3600 0 "unused 1h"
  cooldown_ok prune 1800 || return 0
  prune_rcache "$rr"
  evict "$rr" w $(( 2 * 86400 )) 0 "unused 2d"
  evict "$rr" w2 $(( 2 * 86400 )) 0 "unused 2d"   # mirrors of runners since 2026-11-11
  for g in "$rr"/git/*.git; do [ -d "$g" ] && git --git-dir="$g" worktree prune 2>/dev/null; done
  evict "$rr" git 86400 0 "unused 1d"             # after the mirrors: a store with one stays
  evict "$rr" deps $(( 2 * 86400 )) 0 "unused 2d"
  sweep_spool "$rr"
  sweep_tmp "$rr"
  idle_run normal                                     # npm cache / docker: no per-run owner to check
}

idle_cleanup() {   # $1 = normal | pressure; run by idle_run, every slot held
  local home_dir; home_dir=$(dirname "$(rr_root)")
  if [ "$1" = pressure ]; then cooldown_ok docker-pressure 540 && docker_prune pressure; return; fi
  if [ ! -L "$home_dir/.npm" ] && [ ! -L "$home_dir/.npm/_cacache" ] &&
     [ "$(du -sm "$home_dir/.npm/_cacache" 2>/dev/null | cut -f1)" -gt 1024 ] 2>/dev/null; then rm -rf "$home_dir/.npm/_cacache"; fi
  docker_prune
}

# `rd-tune prune` / `prune-loop`: as the worker user (rd), one at a time (a flock held across the exec).
# Exit 75 = another one holds the lock (nothing done); 1 = the lock file cannot be made.
locked() {   # $1 = lock file, then the command
  mkdir -p "$(dirname "$1")" 2>/dev/null
  perl -MFcntl=:flock,O_WRONLY,O_CREAT,O_NOFOLLOW,O_NONBLOCK -e '
    $^F = 255;                                    # keep the lock fd open across the exec
    my $l = shift; my $f;
    sysopen($f, $l, O_WRONLY | O_CREAT | O_NOFOLLOW | O_NONBLOCK, 0600) && -f $f or exit 1;
    flock($f, LOCK_EX | LOCK_NB) or exit 75;
    exec @ARGV or exit 127' "$@"
}
prune_quiet() {   # a low priority cannot be raised again without root: once the disk runs low, start over at normal priority
  local rr job watch rc; rr=$(rr_root)
  set -- /bin/bash "$SELF" __prune
  if command -v taskpolicy >/dev/null 2>&1; then set -- taskpolicy -b "$@"
  elif command -v ionice >/dev/null 2>&1; then set -- ionice -c3 "$@"; fi
  set -m                                            # each in its own process group: stopped with all its deletes
  nice -n 19 "$@" & job=$!
  ( while sleep "${RD_PRUNE_WATCH_S:-10}"; do if disk_low "$rr"; then kill -TERM -- "-$job"; break; fi; done ) >/dev/null 2>&1 & watch=$!
  set +m
  trap 'kill -TERM -- "-$job" "-$watch" 2>/dev/null; exit 143' TERM INT HUP
  wait "$job" 2>/dev/null; rc=$?
  kill -TERM -- "-$watch" 2>/dev/null; wait "$watch" 2>/dev/null
  if [ "$rc" -gt 128 ] && disk_low "$rr"; then exec /bin/bash "$SELF" __prune; fi
  return "$rc"
}
prune_loop() {   # $1 = interval s; logs what it did (timestamped, kept under 1 MB)
  local every=${1:-600} log out; log="$(rr_root)/log/prune.log"
  case $every in ''|*[!0-9]*|0) every=600 ;; esac
  mkdir -p "$(dirname "$log")" 2>/dev/null
  echo "$(date +%Y-%m-%dT%H:%M:%S%z) rd-tune: prune-loop start (pid $$, every ${every}s)" >> "$log"
  while :; do
    out=$(/bin/bash "$SELF" prune 2>&1)             # re-read each time: an updated rd-tune takes effect
    [ -n "$out" ] && printf '%s\n' "$out" | sed "s/^/$(date +%Y-%m-%dT%H:%M:%S%z) /" >> "$log"
    [ "$(wc -c < "$log" 2>/dev/null || echo 0)" -gt 1048576 ] && mv -f "$log" "$log.1"
    sleep "$every"
  done
}
SELF=$0

bench() {   # prints the speed (1.0 = i7-6700) and stores it in ~/rr/speed
  local js out speed
  export PATH="$HOME/.local/share/mise/shims:$HOME/.local/bin:$PATH"
  if ! command -v node >/dev/null 2>&1; then   # mise without shims (the Mac rd user); RD_MISE: tests
    local m n
    for m in ${RD_MISE:-$(command -v mise) /opt/homebrew/bin/mise}; do
      [ -x "$m" ] && n=$("$m" which node 2>/dev/null </dev/null) && [ -x "$n" ] && { PATH="$(dirname "$n"):$PATH"; break; }
    done
  fi
  command -v node >/dev/null 2>&1 || { echo "rd-tune: node not found" >&2; return 1; }
  js=$(mktemp "${TMPDIR:-/tmp}/rd-bench.XXXXXX") || return 1
  cat > "$js" <<'JS'
const { Worker, isMainThread } = require('worker_threads');
const c = require('crypto');
const N = +process.env.RD_BENCH_N || 300000, T = Math.min(require('os').cpus().length, 4);
if (isMainThread) {
  const t0 = process.hrtime.bigint(); let done = 0;
  for (let i = 0; i < T; i++) new Worker(__filename).on('exit', () => {
    if (++done === T) console.log(String(Number(process.hrtime.bigint() - t0) / 1e9) + ' ' + (T * N));
  });
} else { let h = Buffer.alloc(32); for (let i = 0; i < N; i++) h = c.createHash('sha256').update(h).digest(); }
JS
  mv "$js" "$js.js"; js="$js.js"
  out=$(node "$js" </dev/null) || { rm -f "$js"; return 1; }   # stdin may be this script (bash -s)
  rm -f "$js"
  speed=$(awk -v o="$out" -v ref="$BENCH_REF" 'BEGIN { split(o, a, " "); printf "%.2f", (a[2] / a[1]) / ref }')
  (umask 077; mkdir -p "$HOME/rr") && echo "$speed" > "$HOME/rr/speed"
  echo "$speed"
}

main() {
  local pct temp cap
  pct=$(mem_free_pct); temp=$(max_temp_c); cap=$(compute_cap "$pct" "$temp")
  doctor_drained && cap=0
  write_cap "$cap"
  if [ -n "${RD_NO_SERVICES:-}" ]; then echo "cap=$cap mem_free=$pct temp=$temp"; prune; return 0; fi
  if is_wsl && [ "$pct" -lt 30 ]; then sync; echo 1 > /proc/sys/vm/drop_caches 2>/dev/null; fi
  if systemctl is-enabled --quiet docker 2>/dev/null && ! systemctl is-active --quiet docker && cooldown_ok docker; then
    systemctl restart docker
  fi
  local ssh=ssh; systemctl cat sshd >/dev/null 2>&1 && ssh=sshd
  if ! systemctl is-active --quiet "$ssh" && cooldown_ok ssh; then systemctl restart "$ssh"; fi
  prune
}

case "${1:-}" in
  --source) ;;
  bench) bench ;;
  prune)   # low priority: nice 19 plus background I/O (macOS taskpolicy -b, Linux ionice -c3); a worker low
    #        on space runs it at normal priority: throttled deletes lose the race against the jobs filling ~/rr
    verb=__prune; disk_low "$(rr_root)" || verb=__prune-quiet
    locked "$(rr_root)/state/prune.lock" /bin/bash "$SELF" "$verb" ;;
  __prune-quiet) prune_quiet ;;
  prune-loop)   # detaches itself (own session, no terminal) once it holds the lock; prints its pid
    # shellcheck disable=SC2016  # Perl
    locked "$(rr_root)/state/prune-loop.lock" perl -MPOSIX -e '
      my $p = fork; exit 1 unless defined $p;
      if ($p) { print "rd-tune: prune-loop started (pid $p)\n"; exit 0 }
      POSIX::setsid(); open(STDIN, "<", "/dev/null"); open(STDOUT, ">", "/dev/null"); open(STDERR, ">&", \*STDOUT);
      exec @ARGV or exit 127' /bin/bash "$SELF" __prune-loop "${2:-600}" ;;
  __prune) RD_STATE_DIR=${RD_STATE_DIR:-$(rr_root)/state/tune}; export RD_STATE_DIR; STATE=$RD_STATE_DIR; prune ;;
  __idle) idle_cleanup "${2:-normal}" ;;
  __prune-loop) prune_loop "${2:-}" ;;
  *) main ;;
esac
