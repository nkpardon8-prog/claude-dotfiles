#!/bin/bash
# rd-rrfs: put the rd user's ~/rr on a reflink-capable XFS volume - a loop-mounted image file, no
# repartitioning - so the runner's package clone (`cp -a --reflink=auto`, rr_runner.pl clone_cmd) and the
# store save share blocks instead of copying them. ext4 has no reflink: there every "clone" copied the
# whole node_modules (hundreds of thousands of small files).
# Measured 2026-11-13, one real store entry (655-788 MB, 24-35k files), file data cold:
#   hp (SSD, ext4)    7.4-9.0 s + 3.2 s writeback   ->  XFS reflink 0.84 s + 0.26 s
#   laptop (WSL2)     33 s                          ->  XFS reflink 5.8-7.8 s (metadata-bound in the VM;
#                                                       live dentall store clones 6.1-10.4 s for 24-49k files)
#   mini-a (HDD)      24-27 s + 7.3 s writeback     ->  XFS reflink 2.9 s + 0.7 s
#
#   rd-rrfs status              one line: rr=<path> fs=<type> reflink=0|1 img=<path> img_gb=<n> staged=0|1 old=0|1
#                               mode=disk|ram:<gb>:live=0|1
#   rd-rrfs create --gb N       xfsprogs, the image (sparse; refused when N could overcommit the disk, see
#                               max_gb), mkfs.xfs -m reflink=1, the rd-rrfs.service unit (enabled). Idempotent.
#   rd-rrfs create --ram [--gb N|auto]   RAM mode (see below): the same image on a tmpfs. Idempotent.
#   rd-rrfs mode                `disk`, or `ram gb=<n> live=0|1` (live = ~/rr is the RAM volume)
#   rd-rrfs ram-auto            the RAM volume GB provision should make here, 0 = none (see ram_auto)
#   rd-rrfs save                RAM mode: copy the files that must survive a reboot to the root disk (ExecStop,
#                               and rd-doctor's every tick); only what changed is written
#   rd-rrfs presync             mount the image at STAGE and copy ~/rr into it while the worker runs (no locks).
#                               Repeatable: each pass is a delta. Never touches ~/rr.
#   rd-rrfs cutover             only when no slot is held: hold every slot lock, stop the timers that write
#                               ~/rr, final pass, move ~/rr to ~/rr.pre-xfs, mount the image at ~/rr, verify (xfs,
#                               a reflink probe, the rd user can write ~/rr and every dir in it), restart. A failed
#                               verify rolls back.
#   rd-rrfs cutover --cold      RAM mode, without a presync: carry over only what survives a reboot ($KEEP) and start
#                               with empty caches, for a disk too slow to copy from. Same locks and rollback.
#   rd-rrfs mount               (rd-rrfs.service, at boot) attach + mount the image at ~/rr. Staged RAM mode: a
#                               ~/rr.pre-xfs that a cut-short switch left goes back to ~/rr first. Live RAM mode:
#                               also binds what $KEEP holds (see below; on a volume already mounted, only that)
#   rd-rrfs rollback            undo a cutover: unmount, put ~/rr.pre-xfs back (data written since is lost)
#   rd-rrfs drop-old            delete ~/rr.pre-xfs once ~/rr is the XFS mount (frees the old copy's disk); in
#                               RAM mode moved from the disk image, that image is the old copy and goes instead
#   rd-rrfs restore-nm          after a cutover by an older rd-rrfs: put back the node_modules it left out
#
# What the copy keeps (store / mirror names: rr_runner.pl deps_key, prepare_mirror):
#   * everything under ~/rr, exactly (rsync -aH) - never .trash (what rd-tune's prune is deleting);
#   * a mirror's npm node_modules (one with .rr-deps-stamp) whose stamp has a store entry is reflinked from
#     the store first, so only what runs wrote into it since is new data (see sync_mirrors);
#   * store entries (deps/<key>, written whole and never changed) are reflinked from the most recent copied
#     entry of the same package name, then made exact with `rsync --checksum` (npm stamps every package
#     file with one fixed 1985 mtime, so size+mtime cannot tell two installs apart). Only new entries are
#     copied on a later pass.
#   * on a later pass, a copied node_modules whose .rr-deps-stamp changed since is copied again from scratch
#     (the same 1985-mtime reason).
#   Each store entry / mirror starts only while the disk holding the image keeps RESERVE_GB free.
#
# The mountpoint under the volume is left empty, root-owned and immutable (chattr +i): when the volume is not
# mounted nothing can write there, so a missing mount fails runs loudly (runner `error rc=70`, which rd-doctor
# counts toward its drain) instead of silently filling the root disk with a cold ~/rr. rd-doctor also watches
# the disk under the image (a sparse image needs room to allocate), and rd-tune fstrims ~/rr while that disk is low
# (mounted without discard, the image gives freed blocks back only through a trim).
# Rollback by hand: `rd-rrfs rollback` (before drop-old), or: systemctl disable --now rd-rrfs; chattr -i ~rd/rr.
#
# RAM mode (a big-RAM worker on a slow disk; measured on a 52 MB/s virtual disk: one 810 MB / 37k-file store
# entry copies in 122 s there, 3.4 s in RAM). The same volume, its image file on a dedicated tmpfs ($RAMDIR,
# root 0700) instead of the root disk, so reflink, the immutable mountpoint, the unit and the cutover all work
# as above. The mode lives in $MODE_FILE on the root disk (live=1 once a cutover or a fresh create made ~/rr
# the RAM volume). The tmpfs is N GB; the image is N-1 GB, so the image can never fill the tmpfs: a full volume
# is ENOSPC inside XFS (what rd-tune's prune and rd-doctor already watch on ~/rr), never a failed write under
# it. Mounted with discard, so files deleted in XFS punch holes in the image and give the memory back.
#   * --gb auto = min(48, 40% of MemTotal), refused below 64 GB of RAM; an explicit --gb N is refused below 30 GB
#     of RAM or above 50% of it (a small volume needs PRUNE_*_FREE_GB in tune.conf lowered to match). A tmpfs or image left
#     at another size by a create that did not finish is made again at the size asked (never one in use). At
#     boot a box whose RAM shrank since gets a volume of 50% of the RAM it has now (the volume starts empty).
#   * memory accounting: the tmpfs pages are Shmem, which MemAvailable leaves out, so the live gates (rd-tune's
#     slot cap, rd-doctor's memory rule, the pool probe's mem_free_pct) see the volume as used. The heavy-slot
#     ceiling (rr_runner.pl ram_heavy_cap) counts MemTotal and does not: it can over-count by up to N GB.
#   * at boot the tmpfs is empty: `mount` makes a fresh tmpfs + image + mkfs, mounts it, then puts back what
#     must survive from $KEEP on the root disk. Everything else under ~/rr is a rebuildable cache (store,
#     mirrors, git bare repos, tools, pnpm-store, tmp, slots.cap which rd-tune rewrites each tick): the
#     first jobs run cold once. What survives:
#       ~/rr/log        bind-mounted from $KEEP/log (runs.log is the pool's measurement record; the reporter
#                       tails it by inode, so it must stay the same file across reboots)
#       ~/rr/spool      bind-mounted from $KEEP/spool: a detached job's output and signed exit status wait there
#                       for a client that may reattach after a reboot (rr_runner.pl keeps its own retention)
#       $KEEP_FILES     copied to $KEEP/files at the cutover, by rd-doctor every 30 s and on every clean stop
#                       (ExecStop=rd-rrfs save), copied back at boot. `share` is the owner's share switch: the
#                       runner reads it with O_NOFOLLOW and no file means full sharing, so neither a symlink nor
#                       a bind can stand in for it; a removed one is removed from $KEEP too. After a crash the
#                       values of the last save (at most one doctor tick old) come back.
#   * cutover: presync + cutover as above, from a plain ~/rr (the old copy stays as ~/rr.pre-xfs) or from the
#     disk image (that image is the old copy: cutover lazily unmounts it, rollback mounts it again, drop-old
#     deletes it). The copy stops once the RAM volume itself is down to RESERVE_GB (5 in RAM mode) free.
#   * the copies between ~/rr and $KEEP, both ways, run as the rd user: those trees are the rd user's, and a
#     symlink a job plants in them must never lead root's `rsync --delete` elsewhere.
#   * a staged RAM volume on a box with the disk image copies only from that image mounted at ~/rr (or from a
#     plain ~/rr with data): an empty ~/rr there is the image failing to mount, never an empty source.
#   * rollback also frees the tmpfs; a rollback of a RAM volume that never went live abandons it. Rollback
#     starts only with every slot free but does not hold them (they are open files on the volume it unmounts);
#     one still running fails the unmount, and ~/rr stays the RAM volume. It unmounts the binds and the volume
#     first, then copies $KEEP/log and $KEEP/spool into the old copy, so every line a run logged while the bind
#     was there is carried over. A run that ends in the second or so between that unmount and the old copy
#     going back cannot log at all (rr_runner.pl run_log finds no ~/rr/log); closing that needs the runner to
#     honour a pause outside ~/rr.
#
# Env: RD_RRFS_USER (else tune.conf's RD_USER, else rd); RD_DU_CMD (prints what `du -sxk ~/rr` does: an operator
# who already knows ~/rr's size can skip a slow du on create). Test hooks (env): RD_CONF, RD_RRFS_ROOT,
# RD_RRFS_IMG (the disk image), RD_RRFS_STAGE, RD_RRFS_UNIT_DIR, RD_RRFS_RESERVE_GB, RD_RRFS_LOCK, RD_RRFS_CLONE
# (the reflink copy argv), RD_RRFS_RSYNC (the rsync argv), RD_RRFS_OTHER_IMGS, RD_DF_CMD, RD_NO_SERVICES=1,
# RD_RRFS_SELF (this script's path for the unit), RD_RRFS_RAMDIR, RD_RRFS_KEEP, RD_RRFS_MODE_FILE, RD_MEMINFO,
# RD_RRFS_ROTA (0|1: is the root disk rotational), RD_RRFS_PROBE_MBPS (its write speed). `rd-rrfs --source`
# only defines the functions.
set -u
CONF="${RD_CONF:-/etc/rdocker/tune.conf}"
RD_USER=${RD_RRFS_USER:-rd}   # provision passes it (tune.conf comes later there)
[ -z "${RD_RRFS_USER:-}" ] && [ -r "$CONF" ] && { _u=$(sed -n 's/^RD_USER=//p' "$CONF" | head -1); [ -n "$_u" ] && RD_USER=$_u; }
RR="${RD_RRFS_ROOT:-$(getent passwd "$RD_USER" 2>/dev/null | cut -d: -f6)/rr}"
DISK_IMG="${RD_RRFS_IMG:-/var/lib/rdocker-rr.xfs}"
RAMDIR="${RD_RRFS_RAMDIR:-/var/lib/rdocker-rr-ram}"
RAM_IMG="$RAMDIR/rr.xfs"
KEEP="${RD_RRFS_KEEP:-/var/lib/rdocker-rr-keep}"
KEEP_FILES="speed pool_version share state/*.legacy-peer-deps"   # paths under ~/rr (globs)
KEEP_DIRS="log spool"                                            # ~/rr/<dir> bind-mounted from $KEEP/<dir>
PENDING="$KEEP/restore-pending"                                  # a RAM volume mounted, its restore not done
MODE_FILE="${RD_RRFS_MODE_FILE:-/etc/rdocker/rrfs.mode}"
MEMINFO="${RD_MEMINFO:-/proc/meminfo}"
RAM_FLOOR_GB=64 RAM_MIN_GB=30 RAM_PCT=50 RAM_AUTO_PCT=40 RAM_AUTO_MAX_GB=48 RAM_AUTO_MIN_MEM_GB=96 SLOW_DISK_MBPS=100
STAGE="${RD_RRFS_STAGE:-/var/lib/rdocker-rr.stage}"
OLD="$RR.pre-xfs"
die() { echo "rd-rrfs: $*" >&2; exit 1; }
# The mode file (root-written, on the root disk): mode=ram, gb=<tmpfs GB>, live=0|1. None = disk mode.
MODE=disk RAM_GB="" LIVE=0
if [ -e "$MODE_FILE" ]; then
  MODE=$(sed -n 's/^mode=//p' "$MODE_FILE" | head -1); RAM_GB=$(sed -n 's/^gb=//p' "$MODE_FILE" | head -1)
  LIVE=$(sed -n 's/^live=//p' "$MODE_FILE" | head -1)
  [ "$MODE" = ram ] && [[ "$RAM_GB" =~ ^[0-9]+$ ]] && [[ "$LIVE" =~ ^[01]$ ]] || die "bad $MODE_FILE (want mode=ram, gb=N, live=0|1)"
  RAM_GB=$((10#$RAM_GB))
fi
IMG=$DISK_IMG; [ "$MODE" = ram ] && IMG=$RAM_IMG
RESERVE_GB=${RD_RRFS_RESERVE_GB:-$([ "$MODE" = ram ] && echo 5 || echo 15)}
UNIT="${RD_RRFS_UNIT_DIR:-/etc/systemd/system}/rd-rrfs.service"
SELF="${RD_RRFS_SELF:-/usr/local/bin/rd-rrfs}"
# shellcheck disable=SC2206  # word-split on purpose: an argv
CLONE=(${RD_RRFS_CLONE:-cp -a --reflink=always})
OTHER_IMGS=${RD_RRFS_OTHER_IMGS:-/var/lib/rdocker-docker.img}   # sparse images on the same disk (provision's docker disk)
# shellcheck disable=SC2206  # word-split on purpose: an argv
RSYNC_BIN=(${RD_RRFS_RSYNC:-rsync})
# rsync -aH; exit 24 ("some files vanished") is a success: a live pass races rd-tune's prune and the runs,
# and the final pass runs under every slot lock. The vanished-file lines are dropped from the output.
# rs_rd: the same, as the rd user.
RS_AS=()
rs() {
  local rc
  ${RS_AS[@]+"${RS_AS[@]}"} "${RSYNC_BIN[@]}" -aH --numeric-ids "$@" 2> >(grep -v -e '^file has vanished' -e '^directory has vanished' \
                                                       -e 'some files vanished before' >&2)
  rc=$?
  [ "$rc" = 24 ] && rc=0
  return "$rc"
}
rs_rd() { local RS_AS=(as_rd); rs "$@"; }

say() { echo "rd-rrfs: $*"; }
LOCKD="${RD_RRFS_LOCK:-/run/rd-rrfs.lock}"
# one copy / switch at a time: two passes into one stage race each other's temp files (a mkdir lock with
# the holder's pid; a dead holder's lock is taken over). Released on exit.
take_lock() {
  if ! mkdir "$LOCKD" 2>/dev/null; then
    local pid; pid=$(cat "$LOCKD/pid" 2>/dev/null)
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then die "busy: another rd-rrfs (pid $pid) is running"; fi
    rm -rf "$LOCKD"; mkdir "$LOCKD" || die "cannot take $LOCKD"
  fi
  echo $$ > "$LOCKD/pid"
  trap 'rm -rf "$LOCKD"' EXIT
}

# ------------------------------------------------------------------------------------------- facts
fs_of() { findmnt -no FSTYPE -T "$1" 2>/dev/null | head -1; }
is_mount() { mountpoint -q "$1" 2>/dev/null; }
rr_is_xfs() { is_mount "$RR" && [ "$(fs_of "$RR")" = xfs ]; }
avail_gb() { ${RD_DF_CMD:-df -Pk} "$1" 2>/dev/null | awk 'NR == 2 { printf "%d\n", $4 / 1048576 }'; }
used_kb() { ${RD_DU_CMD:-du -sxk} "$1" 2>/dev/null | awk '{ print $1; exit }'; }
unalloc_kb() {   # $1 file -> logical size minus the blocks it holds (what a sparse image may still claim), KB
  perl -e 'my @s = stat $ARGV[0] or do { print "0\n"; exit }; my $u = $s[7] - $s[12] * 512; print int(($u > 0 ? $u : 0) / 1024), "\n"' "$1"
}

# A dir this script makes in the stage (deps/, w/, w2/: their own attributes are never in a copy pass) takes
# its owner and mode from ~/rr's: made by root, they would lock the runner out of new mirrors / store entries.
copy_attr() {   # $1 source dir, $2 dest dir
  [ -d "$1" ] && [ -d "$2" ] || return 0
  perl -e 'my @s = stat $ARGV[0] or exit 1; chown $s[4], $s[5], $ARGV[1]; chmod $s[2] & 07777, $ARGV[1] or exit 1' "$1" "$2"
}
as_rd() { if [ "$(id -u)" = 0 ]; then runuser -u "$RD_USER" -- "$@"; else "$@"; fi; }
# true when the rd user can create an entry in ~/rr and in each dir right under it (.trash is rd-tune's, root)
rd_can_write() {
  local d bad=""
  for d in "$1" "$1"/*/; do
    d=${d%/}
    as_rd sh -c 't=$(mktemp -d "$1/.rd-rrfs-probe.XXXXXX") && rmdir "$t"' _ "$d" 2>/dev/null || bad="$bad ${d#"$1"/}"
  done
  [ -z "$bad" ] || { echo "rd-rrfs: $RD_USER cannot write:$bad" >&2; return 1; }
}

reflink_ok() {   # $1 dir -> true when a reflink copy works there
  local p
  p=$(mktemp "$1/.rd-rrfs-probe.XXXXXX" 2>/dev/null) || return 1
  echo probe > "$p"
  "${CLONE[@]}" "$p" "$p.c" 2>/dev/null && [ "$(cat "$p.c" 2>/dev/null)" = probe ]
  local rc=$?
  rm -f "$p" "$p.c"
  return $rc
}

# max_gb: the largest image that can never overfill the disk under it. Once ~/rr lives in the image and the
# old copy is gone, the disk holds (used - rr) + image + what the other sparse images may still claim, so
#   N <= avail + rr_used - other_unalloc - RESERVE_GB     (rr_used counts only when ~/rr is on that disk)
max_gb() {
  local dir rr_kb=0 other_kb=0 f
  dir=$(dirname "$IMG")
  if [ -d "$RR" ] && ! rr_is_xfs && [ "$(df -P "$RR" 2>/dev/null | awk 'NR==2{print $1}')" = "$(df -P "$dir" 2>/dev/null | awk 'NR==2{print $1}')" ]; then
    rr_kb=$(used_kb "$RR"); rr_kb=${rr_kb:-0}
  fi
  for f in $OTHER_IMGS; do [ -f "$f" ] && other_kb=$(( other_kb + $(unalloc_kb "$f") )); done
  echo $(( $(avail_gb "$dir") + rr_kb / 1048576 - other_kb / 1048576 - RESERVE_GB ))
}

status() {
  local gb=0 mode=disk
  [ -f "$IMG" ] && gb=$(( $(perl -e 'print +(stat shift)[7]' "$IMG") / 1073741824 ))
  [ "$MODE" = ram ] && mode="ram:$RAM_GB:live=$LIVE"
  printf 'rd-rrfs: rr=%s fs=%s reflink=%s img=%s img_gb=%s staged=%s old=%s mode=%s\n' "$RR" "$(fs_of "$RR")" \
    "$( [ -d "$RR" ] && reflink_ok "$RR" && echo 1 || echo 0)" "$IMG" "$gb" \
    "$(is_mount "$STAGE" && echo 1 || echo 0)" "$( [ -e "$OLD" ] || old_is_disk_img && echo 1 || echo 0)" "$mode"
}

# ------------------------------------------------------------------------------------------- RAM mode
img_in_ram() { [ "$IMG" = "$RAM_IMG" ]; }
ram_live() { [ "$MODE" = ram ] && [ "$LIVE" = 1 ]; }
# a RAM volume moved in from the disk image: that image is the old copy (rollback / drop-old)
old_is_disk_img() { ram_live && [ ! -e "$OLD" ] && [ -f "$DISK_IMG" ]; }
mem_kb() { awk '$1 == "MemTotal:" { print $2; exit }' "$MEMINFO" 2>/dev/null; }
# MemTotal runs 1-3% under the installed RAM (firmware and kernel reservations): "at least F GB" of RAM is
# MemTotal >= 97% of F GiB, so a 64 GB box passes a 64 GB floor
mem_at_least() { local kb; kb=$(mem_kb); [ -n "$kb" ] && [ "$kb" -ge $(( $1 * 1048576 * 97 / 100 )) ]; }
ram_max_gb() { local kb; kb=$(mem_kb); echo $(( ${kb:-0} * ${1:-$RAM_PCT} / 100 / 1048576 )); }
ram_auto_gb() { local m; m=$(ram_max_gb "$RAM_AUTO_PCT"); [ "$m" -gt "$RAM_AUTO_MAX_GB" ] && m=$RAM_AUTO_MAX_GB; echo "$m"; }
check_ram_gb() {   # $1 GB, $2 RAM floor GB: refused below the floor and above RAM_PCT % of MemTotal
  local max
  mem_at_least "$2" || die "--ram needs at least $2 GB of RAM (MemTotal $(( $(mem_kb) / 1048576 )) GB)"
  max=$(ram_max_gb)
  [[ "$1" =~ ^[0-9]+$ ]] && [ "$1" -ge 9 ] || die "--ram --gb N needs N >= 9 (the image is N-1 GB)"
  [ "$1" -le "$max" ] || die "--ram --gb $1 is over ${RAM_PCT}% of RAM: at most $max GB"
}
write_mode() {   # MODE RAM_GB LIVE -> MODE_FILE (atomic)
  mkdir -p "$(dirname "$MODE_FILE")"
  printf 'mode=ram\ngb=%s\nlive=%s\n' "$RAM_GB" "$LIVE" > "$MODE_FILE.tmp" && mv "$MODE_FILE.tmp" "$MODE_FILE" \
    || { echo "rd-rrfs: cannot write $MODE_FILE" >&2; return 1; }
}
loops_of() { losetup -j "$1" -nO NAME 2>/dev/null; }
file_bytes() { perl -e 'my @s = stat shift; print @s ? $s[7] : -1' "$1"; }
tmpfs_gb() {   # the size option of the tmpfs at RAMDIR, in GB ("" when unreadable)
  findmnt -no OPTIONS "$RAMDIR" 2>/dev/null | tr , '\n' | awk -F= '$1 == "size" {
    n = $2 + 0; u = substr($2, length($2)); if (u == "k") n /= 1048576; else if (u == "m") n /= 1024; print n; exit }'
}
# The tmpfs and the image in it, formatted. mkfs only for an image just made, or one no loop device holds
# that is not XFS (a create that stopped before mkfs): never over one that may be mounted. A tmpfs or image at
# another size than RAM_GB (a create that stopped before its mode file, retried at another size) is made
# again, unless a loop device holds the image.
ensure_ram() {
  local fresh=0 have
  is_mount "$RAMDIR" || fit_ram_gb   # a new tmpfs (at boot, or a staged one after it): at most RAM_PCT % now
  if is_mount "$RAMDIR"; then
    have=$(tmpfs_gb)
    if [ "$have" != "$RAM_GB" ] || { [ -f "$RAM_IMG" ] && [ "$(file_bytes "$RAM_IMG")" != $(( (RAM_GB - 1) << 30 )) ]; }; then
      [ -z "$(loops_of "$RAM_IMG")" ] || die "$RAMDIR holds a ${have:-?} GB RAM volume in use, not ${RAM_GB} GB: rd-rrfs rollback first"
      say "dropping the ${have:-?} GB RAM volume a create that did not finish left at $RAMDIR"
      release_ram || die "cannot free $RAMDIR"
    fi
  fi
  if ! is_mount "$RAMDIR"; then
    mkdir -p "$RAMDIR" && chmod 700 "$RAMDIR"
    mount -t tmpfs -o "size=${RAM_GB}g,mode=700,uid=0,gid=0" rdocker-rr-ram "$RAMDIR" || die "cannot mount the tmpfs at $RAMDIR"
  fi
  if [ ! -f "$RAM_IMG" ]; then
    truncate -s "$(( RAM_GB - 1 ))G" "$RAM_IMG" || die "cannot create $RAM_IMG"
    chmod 600 "$RAM_IMG"; fresh=1
  fi
  if [ "$fresh" = 1 ] || { [ -z "$(loops_of "$RAM_IMG")" ] && ! blkid -p -s TYPE -o value "$RAM_IMG" 2>/dev/null | grep -qx xfs; }; then
    mkfs.xfs -q -m reflink=1 -s size=4096 -L rdrr "$RAM_IMG" || die "mkfs.xfs failed"
  fi
}
release_ram() {   # unmount the stage, detach the image, unmount the tmpfs: its memory goes back
  local d
  is_mount "$STAGE" && umount "$STAGE"
  for d in $(loops_of "$RAM_IMG"); do losetup -d "$d"; done
  if is_mount "$RAMDIR"; then umount "$RAMDIR" || { echo "rd-rrfs: cannot unmount $RAMDIR" >&2; return 1; }; fi
  return 0
}
# ~/rr/<d> of KEEP_DIRS is $KEEP/<d> on the root disk. Its mountpoint in the volume is left immutable like
# ~/rr's, so a lost bind fails the writes instead of writing into RAM.
keep_dir() {   # $KEEP/$1, made once: the rd user's, 0700
  [ -d "$KEEP/$1" ] && return 0
  mkdir -p "$KEEP" && chmod 755 "$KEEP" && mkdir -m 700 "$KEEP/$1" && chown "$RD_USER": "$KEEP/$1"
}
# is ~/rr/$1 our bind? A bind shows the very dir it binds: the same device and inode as $KEEP/$1.
is_keep_bind() {
  is_mount "$RR/$1" && perl -e 'my @a = stat $ARGV[0]; my @b = stat $ARGV[1];
    exit !(@a && @b && $a[0] == $b[0] && $a[1] == $b[1])' "$RR/$1" "$KEEP/$1"
}
# One bind. ~/rr is the rd user's, so a job can swap ~/rr/<d> for a symlink at any moment: the dir is opened
# without following one and the chattr and the bind act on that open dir (fchdir, then `.`), never on a path
# resolved again. A ~/rr/<d> that is not a plain dir is replaced. One with files in it (a live volume from
# before <d> was kept: an upgrade in place) moves them into $KEEP/<d> first, so the bind hides nothing.
# live (~/rr already in use): all of it runs holding every slot lock with no runner running (else busy, 75),
# so no run writes into ~/rr/<d> while it moves.
# shellcheck disable=SC2016  # Perl, expanded by perl
PIN_PL='
use strict; use warnings; use Fcntl qw(O_RDONLY O_DIRECTORY O_NOFOLLOW);
my ($dir, @cmd) = @ARGV;
sysopen(my $h, $dir, O_RDONLY | O_DIRECTORY | O_NOFOLLOW) or die "rd-rrfs: cannot open $dir: $!\n";
chdir $h or die "rd-rrfs: cannot enter $dir: $!\n";
exec @cmd or die "rd-rrfs: $cmd[0]: $!\n";
'
# In the open dir: immutable first (an immutable dir cannot be renamed), then ~/rr/<d> must still name it, else a
# job moved it away after the open and put another dir there: the bind would land on the moved one.
# shellcheck disable=SC2016  # expanded by sh
PIN_SH='chattr +i . || exit 1
perl -e '"'"'my @a = lstat $ARGV[0]; my @b = stat "."; exit !(@a && @b && $a[0] == $b[0] && $a[1] == $b[1])'"'"' "$2" \
  || { echo "rd-rrfs: $2 was moved while being bound" >&2; chattr -i .; exit 1; }
mount --no-canonicalize --bind "$1" .'
bind_one() {   # $1 dir name; $2: live | locked (live, the slot locks now held) | empty (nothing runs on ~/rr)
  local d=$1
  is_keep_bind "$d" && return 0
  if [ "${2:-}" = live ]; then
    RD_RRFS_IDLE=1 perl -e "$LOCK_PL" "$RR/slots" "$RD_USER" /bin/bash "$0" _bind_one "$d"; return
  fi
  is_mount "$RR/$d" && { echo "rd-rrfs: $RR/$d is another mount, not $KEEP/$d: unmount it by hand" >&2; return 1; }
  if [ -L "$RR/$d" ] || { [ -e "$RR/$d" ] && [ ! -d "$RR/$d" ]; }; then rm -f "$RR/$d" || return 1; fi
  [ -d "$RR/$d" ] || mkdir "$RR/$d" || return 1
  if [ -n "$(ls -A "$RR/$d" 2>/dev/null)" ]; then
    keep_dir "$d" && rs_rd "$RR/$d/" "$KEEP/$d/" && as_rd find "$RR/$d" -mindepth 1 -delete \
      || { echo "rd-rrfs: cannot move $RR/$d into $KEEP/$d" >&2; return 1; }
  fi
  keep_dir "$d" && perl -e "$PIN_PL" "$RR/$d" /bin/sh -c "$PIN_SH" _ "$KEEP/$d" "$RR/$d" \
    || { echo "rd-rrfs: cannot bind $KEEP/$d onto $RR/$d" >&2; return 1; }
}
bind_keep() { local d; for d in $KEEP_DIRS; do bind_one "$d" "${1:-}" || return; done; }
keep_bound() { local d; for d in $KEEP_DIRS; do is_keep_bind "$d" || return 1; done; }
unbind_keep() {   # our binds off ~/rr; 1 when one stays (another mount there is never touched)
  local d rc=0
  for d in $KEEP_DIRS; do
    if is_keep_bind "$d"; then umount "$RR/$d" || { echo "rd-rrfs: cannot unmount $RR/$d" >&2; rc=1; }
    elif is_mount "$RR/$d"; then echo "rd-rrfs: $RR/$d is another mount, not $KEEP/$d: left as it is" >&2; rc=1; fi
  done
  return "$rc"
}
# The copy pass for the KEEP_DIRS in RAM mode: ~/rr/<d> into $KEEP/<d>, exact. Refused when
# $KEEP/log/runs.log is newer than ~/rr's: then the RAM volume logged there after this copy of ~/rr was taken
# (a rollback that did not finish), and an exact copy would delete those lines.
sync_keep() {
  local d
  if [ -f "$KEEP/log/runs.log" ] && [ "$KEEP/log/runs.log" -nt "$RR/log/runs.log" ]; then
    echo "rd-rrfs: $KEEP/log/runs.log is newer than $RR/log/runs.log: copy $KEEP/log into $RR/log first" >&2; return 1
  fi
  for d in $KEEP_DIRS; do
    keep_dir "$d" || return 1
    [ -d "$RR/$d" ] && [ ! -L "$RR/$d" ] || continue
    rs_rd --delete "$RR/$d/" "$KEEP/$d/" || return 1
  done
}
# Rollback: $KEEP/<d> into the old copy ($1: ~/rr.pre-xfs, or the disk image mounted at STAGE), exact. A <d>
# there that is not a plain dir (a symlink a job planted) is removed, never followed.
keep_back() {
  local d
  for d in $KEEP_DIRS; do
    [ -d "$KEEP/$d" ] || continue
    if [ -L "$1/$d" ] || { [ -e "$1/$d" ] && [ ! -d "$1/$d" ]; }; then rm -f "$1/$d" || return 1; fi
    { [ -d "$1/$d" ] || as_rd mkdir "$1/$d"; } && rs_rd --delete "$KEEP/$d/" "$1/$d/" \
      || { echo "rd-rrfs: cannot copy $KEEP/$d into $1/$d" >&2; return 1; }
  done
}
save_keep() {   # $KEEP_FILES of ~/rr -> $KEEP/files (only what changed, each one atomic; owner and mode kept)
  local g f rel
  mkdir -p "$KEEP/files" && chmod 700 "$KEEP/files" || return 1
  for g in $KEEP_FILES; do
    for f in "$RR"/$g; do
      [ -f "$f" ] && [ ! -L "$f" ] || continue
      rel=${f#"$RR"/}
      cmp -s "$f" "$KEEP/files/$rel" && continue
      mkdir -p "$KEEP/files/$(dirname "$rel")"
      cp -p "$f" "$KEEP/files/$rel.tmp" && mv "$KEEP/files/$rel.tmp" "$KEEP/files/$rel" || return 1
    done
  done
  # no share file = full sharing: the owner's removal is kept too
  [ -e "$RR/share" ] || rm -f "$KEEP/files/share"
}
# $2, a path in the rd user's tree, gets the content and mode of $1 (read as root), written as the rd user
# through a fresh temp file: a symlink at $2 is replaced, never followed; a dir there fails (mv would move into it).
put_rd() {
  local m; m=$(perl -e 'my @s = stat $ARGV[0] or exit 1; printf "%o", $s[2] & 07777' "$1") || return 1
  as_rd sh -c 'mkdir -p "$(dirname "$1")" && t=$(mktemp "$1.XXXXXX") || exit 1
    { cat > "$t" && chmod "$2" "$t" && { [ ! -L "$1" ] || rm -f "$1"; } && [ ! -d "$1" ] && mv -f "$t" "$1"; } \
      || { rm -f "$t"; exit 1; }' _ "$2" "$m" < "$1"
}
restore_keep() {   # $KEEP/files -> a fresh ~/rr, only what it lacks
  local g f rel
  for g in $KEEP_FILES; do
    for f in "$KEEP/files"/$g; do
      [ -f "$f" ] || continue
      rel=${f#"$KEEP/files"/}
      [ -e "$RR/$rel" ] && continue
      put_rd "$f" "$RR/$rel" || { echo "rd-rrfs: cannot put $f back at $RR/$rel" >&2; return 1; }
    done
  done
}
# Rollback: the owner's share switch as the RAM volume had it (saved to $KEEP/files) into the old copy $1, or
# its removal.
share_back() {
  if [ -f "$KEEP/files/share" ]; then put_rd "$KEEP/files/share" "$1/share"; else as_rd rm -f "$1/share"; fi \
    || { echo "rd-rrfs: cannot carry the share switch into $1" >&2; return 1; }
}
save() {
  ram_live && rr_is_xfs || return 0
  save_keep || die "cannot save $KEEP_FILES to $KEEP/files"
}
# The RAM volume provision makes on this box, in GB; 0 = none. A big-RAM box (>= RAM_AUTO_MIN_MEM_GB) whose
# root disk is rotational, or writes slower than SLOW_DISK_MBPS (a virtual disk may claim rotational=0).
write_mbps() {   # $1 dir -> MB/s of a 256 MB direct write there
  local f t0 t1
  f=$(mktemp "$1/.rd-rrfs-probe.XXXXXX") || return 1
  t0=$(date +%s%N)
  dd if=/dev/zero of="$f" bs=1M count=256 oflag=direct conv=fsync 2>/dev/null
  t1=$(date +%s%N); rm -f "$f"
  [ "$t1" -gt "$t0" ] && echo $(( 256 * 1000000000 / (t1 - t0) ))
}
ram_auto() {
  local src rota mbps dir
  mem_at_least "$RAM_AUTO_MIN_MEM_GB" || { echo "rd-rrfs: ram-auto: under $RAM_AUTO_MIN_MEM_GB GB of RAM" >&2; echo 0; return; }
  dir=$(dirname "$DISK_IMG")
  rota=${RD_RRFS_ROTA:-}
  if [ -z "$rota" ]; then
    src=$(findmnt -no SOURCE -T "$dir" 2>/dev/null | head -1); src=${src%%\[*}
    rota=$(lsblk -ndo ROTA "$src" 2>/dev/null | head -1 | tr -d ' ')
  fi
  if [ "$rota" != 1 ]; then
    mbps=${RD_RRFS_PROBE_MBPS:-$(write_mbps "$dir")}
    if [ -z "$mbps" ] || [ "$mbps" -ge "$SLOW_DISK_MBPS" ]; then
      echo "rd-rrfs: ram-auto: $dir is not rotational and writes ${mbps:-?} MB/s" >&2; echo 0; return
    fi
  fi
  ram_auto_gb
}

# ------------------------------------------------------------------------------------------- create
unit_text() {
  # RAM mode: the image is gone after a reboot, so the condition is the mode file; ExecStop saves what must
  # survive (stopped after everything in Before=, so after the last run and the reporter: login sessions, the
  # runners' too, are ordered after systemd-user-sessions)
  # Without default dependencies systemd never stops the unit at shutdown (systemd-shutdown just kills and
  # unmounts), so ExecStop would never run: Conflicts= shutdown.target makes it stop. After= its own mounts
  # (~/rr and the KEEP_DIRS binds on it, made by this unit, so not in local-fs.target): it then stops before
  # any of them is unmounted, and a runner still finishing at shutdown logs into the bind, never a bare dir.
  local cond=$IMG desc="its reflink XFS image ($IMG)" stop="" after=local-fs.target before="" m base d
  if [ "$MODE" = ram ]; then
    cond=$MODE_FILE desc="its reflink XFS image in RAM ($RAM_IMG; ~/rr/{${KEEP_DIRS// /,}} on $KEEP)"
    stop="ExecStop=$SELF save" before=" shutdown.target"
    # systemd names a mount by its real path (a symlinked /home)
    base=$(realpath "$RR" 2>/dev/null || echo "$RR")
    for d in "" $KEEP_DIRS; do
      m=$(systemd-escape --path --suffix=mount "$base${d:+/$d}" 2>/dev/null) && after="$after $m"
    done
  fi
  cat <<UNIT
[Unit]
Description=rdocker: ~$RD_USER/rr on $desc
DefaultDependencies=no
After=$after
Before=ssh.service sshd.service docker.service rd-tune.service rd-doctor.service systemd-user-sessions.service$before
${stop:+Conflicts=shutdown.target
}ConditionPathExists=$cond

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$SELF mount
${stop:+$stop
}
[Install]
WantedBy=multi-user.target
UNIT
}
write_unit() {
  local tmp; tmp=$(mktemp)
  unit_text > "$tmp"
  if ! cmp -s "$tmp" "$UNIT"; then
    mkdir -p "$(dirname "$UNIT")"; install -m 644 "$tmp" "$UNIT"
    [ -n "${RD_NO_SERVICES:-}" ] || systemctl daemon-reload
    say "wrote $UNIT"
  fi
  rm -f "$tmp"
}
need_xfsprogs() {
  command -v mkfs.xfs >/dev/null 2>&1 && return 0
  say "installing xfsprogs"
  DEBIAN_FRONTEND=noninteractive apt-get install -y -q xfsprogs >/dev/null || die "apt-get install xfsprogs failed"
}

create() {
  local gb=$1 max
  [[ "$gb" =~ ^[0-9]+$ ]] && [ "$gb" -ge 8 ] || die "--gb N (>= 8) is required"
  gb=$((10#$gb))
  [ "$MODE" = disk ] || die "$MODE_FILE says RAM mode: rd-rrfs rollback first"
  need_xfsprogs
  if [ ! -f "$IMG" ]; then
    max=$(max_gb)
    [ "$gb" -le "$max" ] || die "--gb $gb could overfill $(dirname "$IMG"): at most $max GB (keeps ${RESERVE_GB} GB free once the old ~/rr is dropped)"
    truncate -s "${gb}G" "$IMG" || die "cannot create $IMG"
    chmod 600 "$IMG"
    say "created $IMG (${gb} GB, sparse; max was $max GB)"
  fi
  if ! blkid -p -s TYPE -o value "$IMG" 2>/dev/null | grep -qx xfs; then
    # 4096-byte sectors: the loop device runs with direct I/O (no second page cache of the image file)
    mkfs.xfs -q -m reflink=1 -s size=4096 -L rdrr "$IMG" || die "mkfs.xfs failed"
    say "formatted $IMG (xfs, reflink=1)"
  fi
  write_unit
  [ -n "${RD_NO_SERVICES:-}" ] || systemctl enable rd-rrfs.service >/dev/null 2>&1
}

# RAM mode. Live at once on a box whose ~/rr is an empty plain dir with no disk image and no old copy (nothing
# to copy: the unit mounts it);
# otherwise staged (live=0) until a cutover: the box keeps its current ~/rr, also across a reboot.
create_ram() {
  local gb=${1:-auto} floor=$RAM_MIN_GB
  [ "$gb" = auto ] && { gb=$(ram_auto_gb); floor=$RAM_FLOOR_GB; }
  check_ram_gb "$gb" "$floor"
  gb=$((10#$gb))
  if [ "$MODE" = ram ]; then
    [ "$RAM_GB" = "$gb" ] || die "$MODE_FILE says a ${RAM_GB} GB RAM volume: rd-rrfs rollback first to change it"
  else
    # an old copy from an earlier cutover would be taken for this one's by a rollback; cutover refuses it anyway
    [ -e "$OLD" ] && die "$OLD exists (the copy from an earlier cutover): rd-rrfs drop-old first"
    LIVE=0
    # never over a disk image or an old copy (a box whose image did not mount shows an empty ~/rr too)
    is_mount "$RR" || [ -n "$(ls -A "$RR" 2>/dev/null)" ] || [ -e "$DISK_IMG" ] || [ -e "$OLD" ] || LIVE=1
    MODE=ram RAM_GB=$gb IMG=$RAM_IMG
  fi
  need_xfsprogs
  ensure_ram
  write_mode || exit 1
  write_unit
  [ -n "${RD_NO_SERVICES:-}" ] || systemctl enable rd-rrfs.service >/dev/null 2>&1
  say "RAM volume: ${gb} GB tmpfs at $RAMDIR, image $RAM_IMG ($(( gb - 1 )) GB); live=$LIVE$([ "$LIVE" = 0 ] && echo " (rd-rrfs presync, then cutover)")"
}

# A volume in use made larger, jobs running: tmpfs, image, loop device, filesystem, each only ever grown, so a
# grow that stopped half-way is finished by running it again. The mode file last: a reboot until then makes the old size.
grow_ram() {
  local gb=${1:-} dev
  ram_live && rr_from "$RAM_IMG" || die "no RAM volume in use at $RR: nothing to grow"
  check_ram_gb "$gb" "$RAM_MIN_GB"
  gb=$((10#$gb))
  [ "$gb" -gt "$RAM_GB" ] || die "--gb $gb must be larger than $RAM_GB, its size now"
  dev=$(loops_of "$RAM_IMG" | head -1)
  mount -o "remount,size=${gb}g" "$RAMDIR" || die "cannot grow the tmpfs at $RAMDIR"
  truncate -s "$(( gb - 1 ))G" "$RAM_IMG" || die "cannot grow $RAM_IMG"
  losetup -c "$dev" || die "$dev does not take the new size of $RAM_IMG"
  xfs_growfs "$RR" >/dev/null || die "xfs_growfs $RR failed"
  RAM_GB=$gb; write_mode || exit 1
  say "grown: ${gb} GB tmpfs at $RAMDIR, image $(( gb - 1 )) GB"
}

# ------------------------------------------------------------------------------------------- mount
# -> the loop device holding IMG (attached once). Direct I/O on a disk image (no second page cache of it);
# never on the tmpfs one: tmpfs takes O_DIRECT only on newer kernels, and its pages are the storage anyway.
attach() {
  local dev dio=(--direct-io=on)
  img_in_ram && dio=()
  dev=$(loops_of "$IMG" | head -1)
  [ -n "$dev" ] || dev=$(losetup --find --show ${dio[@]+"${dio[@]}"} --sector-size 4096 "$IMG") || return 1
  echo "$dev"
}

mount_at() {   # $1 dir
  local dev opts=noatime
  is_mount "$1" && [ "$(fs_of "$1")" = xfs ] && return 0
  img_in_ram && opts=noatime,discard   # deleted blocks become holes in the tmpfs file: memory back
  dev=$(attach) || die "cannot attach $IMG"
  mkdir -p "$1"
  mount -o "$opts" "$dev" "$1" || die "cannot mount $dev at $1"
  # a fresh volume's root (root-owned after mkfs) goes to the rd user; a copy pass then takes ~/rr's own mode
  [ "$(perl -e 'print scalar getpwuid((stat shift)[4])' "$1")" = "$RD_USER" ] || { chown "$RD_USER": "$1"; chmod 755 "$1"; }
}

# at boot the mountpoint is the empty immutable dir cutover left; anything else means no cutover yet
# (a fresh box's ~/rr is empty too: it gets the same immutable mountpoint)
prep_mountpoint() {
  if [ -n "$(ls -A "$RR" 2>/dev/null)" ]; then die "$RR is not empty: run rd-rrfs presync + cutover first"; fi
  is_mount "$STAGE" && umount "$STAGE"
  if [ ! -d "$RR" ] || [ "$(perl -e 'print scalar getpwuid((stat shift)[4])' "$RR")" != root ]; then
    mkdir -p "$RR" && chown root: "$RR" && chmod 755 "$RR"
    chattr +i "$RR" 2>/dev/null || true
  fi
}

# ~/rr.pre-xfs back at ~/rr, when ~/rr is free: not there, or the empty mountpoint. Both holding data is refused.
restore_old() {
  is_mount "$RR" && { echo "rd-rrfs: $RR is mounted: $OLD left as it is" >&2; return 1; }
  if [ -n "$(ls -A "$RR" 2>/dev/null)" ]; then
    echo "rd-rrfs: $RR and $OLD both hold data: move one aside by hand" >&2; return 1
  fi
  chattr -i "$RR" 2>/dev/null
  { [ ! -e "$RR" ] || rmdir "$RR"; } && mv "$OLD" "$RR"
}

do_mount() {
  if ram_live; then mount_ram; return; fi
  rr_is_xfs && { say "$RR already mounted"; return 0; }
  if [ "$MODE" = ram ]; then   # staged, not live: the box keeps the disk image (or its plain ~/rr) until the cutover
    # an old copy here is a switch (a cutover, or a rollback) that stopped before it finished: it is ~/rr
    if [ -d "$OLD" ]; then
      restore_old || die "cannot put $OLD back at $RR"
      say "put $OLD back at $RR (a switch that did not finish)"; return 0
    fi
    [ -f "$DISK_IMG" ] || { say "RAM volume staged, not live; $RR stays as it is"; return 0; }
    IMG=$DISK_IMG
  fi
  prep_mountpoint
  mount_at "$RR"
  say "mounted $IMG at $RR"
}

# The volume is made afresh at boot, so it can take the RAM the box has now: at most RAM_PCT % of it.
fit_ram_gb() {
  local max; max=$(ram_max_gb)
  mem_at_least "$RAM_MIN_GB" && [ "$max" -ge 9 ] \
    || die "this box has $(( $(mem_kb) / 1048576 )) GB of RAM now, under the $RAM_MIN_GB GB a RAM volume needs: no RAM volume made"
  [ "$RAM_GB" -le "$max" ] && return 0
  say "the RAM is down to $(( $(mem_kb) / 1048576 )) GB: the volume is $max GB, not $RAM_GB"
  RAM_GB=$max; write_mode || exit 1
}

# RAM mode, live: after a reboot the tmpfs is empty, so this makes the volume afresh (an empty store: the
# first jobs run cold), then binds the KEEP_DIRS and puts back $KEEP_FILES. A failed bind unmounts ~/rr again:
# runs fail loudly (rc=70) rather than log into RAM.
mount_ram() {
  local mounted=0 fresh=0
  if ! rr_is_xfs; then
    prep_mountpoint
    ensure_ram
    { mkdir -p "$KEEP" && : > "$PENDING"; } || die "cannot write $PENDING"
    mount_at "$RR"; mounted=1
  fi
  # a failed bind or restore unmounts a volume this run mounted: a ~/rr without its log, spool or share
  # switch (no file = full sharing) must not take runs. $KEEP_FILES go back only into a volume not set up yet
  # ($PENDING, from its mount until its restore ends: a mount cut short is finished by the next): in one
  # already in use they are newer than $KEEP's (an owner's removed share switch, not saved yet).
  [ -e "$PENDING" ] && fresh=1
  local how=live; [ "$mounted" = 1 ] && how=""
  if ! bind_keep "$how" || { [ "$fresh" = 1 ] && ! restore_keep; }; then
    if [ "$mounted" = 1 ]; then
      unbind_keep && umount "$RR" || echo "rd-rrfs: cannot unmount $RR either: it is mounted without what $KEEP holds" >&2
    fi
    die "cannot put what $KEEP holds onto $RR"
  fi
  rm -f "$PENDING" || die "cannot remove $PENDING"
  [ -d "$RR/slots" ] || as_rd mkdir -p "$RR/slots"
  say "mounted $IMG (RAM, ${RAM_GB} GB tmpfs) at $RR; $(for d in $KEEP_DIRS; do printf '%s ' "$RR/$d"; done)on $KEEP"
}

# ------------------------------------------------------------------------------------------- copy
# The top-level "name" of an npm install (node_modules/.package-lock.json), "" when none.
nm_name() { sed -n 's/^  "name": "\(.*\)",$/\1/p' "$1/.package-lock.json" 2>/dev/null | head -1; }
room_ok() {   # the disk under the image; in RAM mode the volume itself (the tmpfs cannot fill: see the header)
  local d a
  d=$(dirname "$IMG"); img_in_ram && d=$STAGE
  a=$(avail_gb "$d")
  [ -n "$a" ] && [ "$a" -ge "$RESERVE_GB" ] || { echo "rd-rrfs: stopping: $d has ${a:-?} GB free (< ${RESERVE_GB} GB)" >&2; return 1; }
}

# store entries: new ones only (they never change); base = the newest copied entry of the same package name.
# The bases are "<name>\t<path>" lines in a file (no associative arrays: the tests run under macOS bash 3.2).
sync_store() {
  local src="$RR/deps" dst="$STAGE/deps" e name base n=0 copied=0 b seen
  mkdir -p "$dst"; copy_attr "$src" "$dst"
  for e in "$dst"/*; do [ -d "$e" ] && [ ! -e "$src/$(basename "$e")" ] && rm -rf "$e"; done
  rm -rf "$dst"/.part-*
  [ -d "$src" ] || return 0
  seen=$(mktemp) || return 1
  for e in "$dst"/*; do   # bases from an earlier pass
    [ -d "$e/node_modules" ] || continue
    name=$(nm_name "$e/node_modules"); [ -n "$name" ] && printf '%s\t%s\n' "$name" "$e" >> "$seen"
  done
  # newest first (store_clone touches an entry on use): the most used land first if the disk runs short
  while IFS= read -r e; do
    b=$(basename "$e")
    case "$b" in .*) continue ;; esac
    n=$((n + 1))
    [ -d "$dst/$b" ] && continue
    room_ok || { rm -f "$seen"; return 1; }
    name=$(nm_name "$e/node_modules"); base=""
    [ -n "$name" ] && base=$(awk -F '\t' -v n="$name" '$1 == n { p = $2 } END { print p }' "$seen")
    mkdir -p "$dst/.part-$b"
    if [ -n "$base" ] && [ -d "$base/node_modules" ]; then "${CLONE[@]}" "$base/node_modules" "$dst/.part-$b/node_modules" 2>/dev/null; fi
    rs --checksum --delete "$e/" "$dst/.part-$b/" || { rm -rf "$dst/.part-$b" "$seen"; return 1; }
    touch -r "$e" "$dst/.part-$b"
    mv "$dst/.part-$b" "$dst/$b"
    [ -n "$name" ] && printf '%s\t%s\n' "$name" "$dst/$b" >> "$seen"
    copied=$((copied + 1))
  done < <(ls -dt "$src"/*/ 2>/dev/null | sed 's#/$##')
  rm -f "$seen"
  say "store: $copied new of $n entries"
}

# rr_runner.pl deps_key: the store entry a mirror's deps dir would clone from
deps_key() {   # $1 repo slug, $2 rel ('' = the repo root), $3 stamp
  perl -MDigest::SHA=sha256_hex -e 'print substr(sha256_hex("$ARGV[0]\0$ARGV[1]\0$ARGV[2]"), 0, 32), "\n"' -- "$1" "$2" "$3"
}
# The npm node_modules dirs of a mirror: <dir>/node_modules holding .rr-deps-stamp (the repo root or a package
# dir, never inside a node_modules), one path per line.
mirror_nms() { find "$1" -maxdepth 4 -name node_modules -prune -type d -exec sh -c 'test -f "$1/.rr-deps-stamp"' _ {} \; -print 2>/dev/null; }
# $1 mirror, $2 its node_modules -> the store entry's node_modules with the same stamp under $3 (a deps dir),
# or nothing. Same stamp = same lockfile, package.json, .npmrc, node and npm args = the same install.
store_nm_for() {
  local b slug rel st key
  b=$(basename "$1"); slug=${b%-*}
  rel=${2#"$1"}; rel=${rel#/}; rel=${rel%node_modules}; rel=${rel%/}
  st=$(cat "$2/.rr-deps-stamp" 2>/dev/null) || return 0
  key=$(deps_key "$slug" "$rel" "$st")
  [ -d "$3/$key/node_modules" ] && [ "$(cat "$3/$key/node_modules/.rr-deps-stamp" 2>/dev/null)" = "$st" ] \
    && echo "$3/$key/node_modules"
}
# Mirrors, exact (sources, git state, every node_modules). A node_modules whose stamp has a store entry is
# first reflinked from the stage's copy of that entry: the same install, so the size+mtime pass after it only
# rewrites what the runs wrote since (prisma client, caches) and the copy costs next to no space. Without a
# store entry, a node_modules whose stamp changed since the last pass is dropped and copied whole again (npm's
# fixed 1985 mtime: a quick pass could keep a file of the old install).
sync_mirrors() {
  local kind m b nm rel dnm base n=0 based=0
  for kind in w w2; do
    [ -d "$RR/$kind" ] || continue
    mkdir -p "$STAGE/$kind"; copy_attr "$RR/$kind" "$STAGE/$kind"
    for m in "$STAGE/$kind"/*; do [ -e "$m" ] && [ ! -e "$RR/$kind/$(basename "$m")" ] && rm -rf "$m"; done
    for m in "$RR/$kind"/*; do
      [ -d "$m" ] && [ ! -L "$m" ] || continue
      b=$(basename "$m"); n=$((n + 1))
      room_ok || return 1
      while IFS= read -r nm; do
        [ -n "$nm" ] || continue
        rel=${nm#"$m"/}; dnm="$STAGE/$kind/$b/$rel"
        [ -d "$dnm" ] && cmp -s "$nm/.rr-deps-stamp" "$dnm/.rr-deps-stamp" && continue
        rm -rf "${dnm:?}"
        base=$(store_nm_for "$m" "$nm" "$STAGE/deps")
        [ -n "$base" ] || continue
        mkdir -p "$(dirname "$dnm")"
        "${CLONE[@]}" "$base" "$dnm" 2>/dev/null && based=$((based + 1))
      done < <(mirror_nms "$m")
      rs --delete "$m/" "$STAGE/$kind/$b/" || return 1
    done
  done
  say "mirrors: $n copied, $based node_modules reflinked from the store first"
}

# After a cutover made by an older rd-rrfs (which left store-covered node_modules out of the mirrors): put
# each one back from the store + the old copy, exactly as the mirror had it. Only a node_modules the mirror
# still lacks, and only while holding the mirror's lock (rr_runner.pl lock_mirror: w*/.<mirror>.lock), so a
# run never sees one half-made; a busy mirror is skipped (run it again). Never touches anything else.
# shellcheck disable=SC2016  # Perl, expanded by perl
MLOCK_PL='
use strict; use warnings; use Fcntl qw(:flock O_RDWR O_NOFOLLOW);
my ($lock, @cmd) = @ARGV;
sysopen(my $fh, $lock, O_RDWR | O_NOFOLLOW) or exit 75;
flock($fh, LOCK_EX | LOCK_NB) or exit 75;
exit(system(@cmd) == 0 ? 0 : 1);
'
restore_one() {   # $1 old node_modules, $2 new node_modules, $3 store node_modules (runs under the mirror lock)
  [ -e "$2" ] && return 0
  local t; t="$(dirname "$2")/.rd-rrfs-nm.$$"
  rm -rf "$t"
  "${CLONE[@]}" "$3" "$t" && rs --delete "$1/" "$t/" && mv "$t" "$2" || { rm -rf "$t"; return 1; }
}
restore_nm() {
  rr_is_xfs || die "$RR is not the XFS volume"
  [ -d "$OLD" ] || die "no $OLD to restore from"
  local kind m b nm rel new base lock rc put=0 busy=0 gone=0
  for kind in w w2; do
    for m in "$OLD/$kind"/*; do
      [ -d "$m" ] && [ ! -L "$m" ] || continue
      b=$(basename "$m")
      [ -d "$RR/$kind/$b" ] || { gone=$((gone + 1)); continue; }   # pruned since: nothing to put back
      while IFS= read -r nm; do
        [ -n "$nm" ] || continue
        rel=${nm#"$m"/}; new="$RR/$kind/$b/$rel"
        [ -e "$new" ] && continue
        [ -d "$(dirname "$new")" ] || continue
        base=$(store_nm_for "$m" "$nm" "$RR/deps")
        [ -n "$base" ] || continue
        lock="$RR/$kind/.$b.lock"
        # the runner opens this lock O_RDWR as rd: it must never be made by root
        [ -e "$lock" ] || as_rd sh -c 'umask 077; : >> "$1"' _ "$lock"
        perl -e "$MLOCK_PL" "$lock" /bin/bash "$0" _restore_one "$nm" "$new" "$base"; rc=$?
        case $rc in 0) [ -e "$new" ] && put=$((put + 1)) ;; 75) busy=$((busy + 1)) ;; *) echo "rd-rrfs: could not restore $new" >&2 ;; esac
      done < <(mirror_nms "$m")
    done
  done
  say "restore-nm: $put node_modules put back, $busy skipped (mirror in use), $gone mirrors gone"
}

sync_rest() {   # everything else under ~/rr (small: git, logs, state, slots, tools, pnpm-store, ...); never
                # .trash (what rd-tune's prune is still deleting). RAM mode: the KEEP_DIRS go to $KEEP (sync_keep).
  local x=() d
  if img_in_ram; then for d in $KEEP_DIRS; do x+=("--exclude=/$d"); done; fi
  rs --delete --exclude=/deps --exclude=/w --exclude=/w2 --exclude=/.trash ${x[@]+"${x[@]}"} "$RR/" "$STAGE/" || return 1
  if img_in_ram; then sync_keep; fi
}
sync_all() { sync_rest && sync_store && sync_mirrors; }

# RAM mode from the disk image: what the image holds must fit the RAM volume with RESERVE_GB to spare, or the
# copy would stop part way (a plain ~/rr is not measured first: a du there is slow; the copy stops the same way)
fits_ram() {
  local used size
  rr_is_xfs || return 0
  used=$(${RD_DF_CMD:-df -Pk} "$RR" 2>/dev/null | awk 'NR == 2 { printf "%d\n", $3 / 1048576 }')
  size=$(${RD_DF_CMD:-df -Pk} "$STAGE" 2>/dev/null | awk 'NR == 2 { printf "%d\n", $2 / 1048576 }')
  [ -n "$used" ] && [ -n "$size" ] || return 0
  [ $(( used + RESERVE_GB )) -le "$size" ] \
    || die "$RR holds $used GB; the RAM volume takes $size GB with $RESERVE_GB GB to spare: prune ~/rr first (rd-tune prune with a higher PRUNE_TARGET_FREE_GB)"
}

# The source of a staged RAM volume's copy. With the disk image on the box, ~/rr is that image mounted, or a
# plain ~/rr with data (an image that never held ~/rr); an empty unmounted ~/rr there is the image failing
# to mount, and copying it would make an empty "old copy" that rollback and drop-old then trust.
src_ok() {
  [ -f "$DISK_IMG" ] || return 0
  rr_from "$DISK_IMG" && return 0
  ! is_mount "$RR" && [ -n "$(ls -A "$RR" 2>/dev/null)" ] && return 0
  echo "rd-rrfs: $DISK_IMG is not mounted at $RR, which holds nothing: mount it first (systemctl restart rd-rrfs)" >&2
  return 1
}

presync() {
  [ "$MODE" = ram ] && ! ram_live && ensure_ram   # after a reboot the staged RAM image is gone: start it again
  [ -f "$IMG" ] || die "no image: run rd-rrfs create --gb N first"
  # a staged RAM volume copies from the disk image while that is ~/rr
  if rr_is_xfs && { [ "$MODE" != ram ] || ram_live; }; then die "$RR is already the XFS volume"; fi
  [ -d "$RR" ] || die "no $RR"
  if img_in_ram; then src_ok || exit 1; fi
  mount_at "$STAGE"
  reflink_ok "$STAGE" || die "no reflink on $STAGE"
  img_in_ram && fits_ram
  local t0; t0=$(date +%s)
  sync_rest || die "copy failed (the rest of ~/rr)"
  sync_store || die "copy failed (store)"
  sync_mirrors || die "copy failed (mirrors)"
  say "presync done in $(( $(date +%s) - t0 )) s; image $(df -Pk "$STAGE" | awk 'NR==2 { printf "%d GB used", $3 / 1048576 }')"
}

# ------------------------------------------------------------------------------------------- cutover
# Holds every slot lock (numeric and heavy-*, the runner's flock(2)) while it runs the switch, so no run can
# start; refuses (exit 75) when one is held. The runner takes its slot before it touches its mirror or makes
# its tmp dir (rr_runner.pl main / take_slot), so no lock held = nothing in use. Runners still waiting for a
# slot (a busy box always has some: each polls up to rr_slot_wait_s) are no obstacle: they resolve every
# path afresh and take a slot in the new ~/rr once it is mounted; one that polls in the moment between the
# move and the mount fails before its start (the client places it again).
# shellcheck disable=SC2016  # Perl, expanded by perl
LOCK_PL='
use strict; use warnings; use Fcntl qw(:flock O_RDWR O_CREAT O_NOFOLLOW);
my ($dir, $user, @cmd) = @ARGV;
my @held;
opendir(my $d, $dir) or die "rd-rrfs: no $dir\n";
for my $n (sort readdir $d) {
    next unless $n =~ /^(\d+|heavy-\d+)$/;
    sysopen(my $fh, "$dir/$n", O_RDWR | O_NOFOLLOW) or next;
    flock($fh, LOCK_EX | LOCK_NB) or do { print STDERR "rd-rrfs: busy: slot $n is held\n"; exit 75 };
    push @held, $fh;
}
my @p = `pgrep -u $user -f "^rrun-runner" 2>/dev/null` =~ /(\d+)/g;
print "rd-rrfs: all slots free; ", scalar(@p), " runner(s) waiting for a slot\n";
if ($ENV{RD_RRFS_IDLE} && @p) { print STDERR "rd-rrfs: busy: ", scalar(@p), " runner(s) running\n"; exit 75 }
exit(system(@cmd) == 0 ? 0 : 1);
'

SERVICES_STOPPED=()
stop_writers() {
  [ -n "${RD_NO_SERVICES:-}" ] && return 0
  local u
  for u in rd-tune.timer rd-doctor.timer rd-reclaim.timer; do
    systemctl is-active --quiet "$u" && { systemctl stop "$u"; SERVICES_STOPPED+=("$u"); }
  done
  # the reporter tails runs.log by inode: a new file would look rotated and resend it all; restart it after
  systemctl --user -M "$RD_USER@" is-active --quiet rd-reporter 2>/dev/null \
    && { systemctl --user -M "$RD_USER@" stop rd-reporter; SERVICES_STOPPED+=(reporter); }
}
start_writers() {
  local u
  for u in ${SERVICES_STOPPED[@]+"${SERVICES_STOPPED[@]}"}; do
    if [ "$u" = reporter ]; then systemctl --user -M "$RD_USER@" start rd-reporter; else systemctl start "$u"; fi
  done
}

unswitch() {   # $1 from_img: before the commit, the old copy (or the disk image) back at ~/rr
  if [ "$1" = 1 ]; then ( IMG=$DISK_IMG; mount_at "$RR" ) || echo "rd-rrfs: cannot mount $DISK_IMG at $RR again: rd-rrfs mount" >&2
  else restore_old || echo "rd-rrfs: $OLD is not back at $RR: rd-rrfs rollback" >&2; fi
}
switch() {   # runs under LOCK_PL; $1 cold: only the KEEP_DIRS are copied (and KEEP_FILES, below)
  local t0 from_img=0; t0=$(date +%s)
  if img_in_ram; then
    src_ok || exit 1
    rr_from "$DISK_IMG" && from_img=1   # a staged RAM volume from the disk image that is ~/rr now
  fi
  stop_writers
  if [ "${1:-}" = cold ]; then sync_keep; else sync_all; fi || { start_writers; die "final pass failed; ~/rr untouched"; }
  ! is_mount "$STAGE" || umount "$STAGE" || { start_writers; die "cannot unmount $STAGE"; }
  if img_in_ram; then save_keep || { start_writers; die "cannot save to $KEEP/files; ~/rr untouched"; }; fi
  if [ "$from_img" = 1 ]; then
    # lazily: this script's slot locks are open files on it. The empty immutable mountpoint under it shows.
    umount -l "$RR" || { start_writers; die "cannot unmount the disk image from $RR"; }
  else
    mv "$RR" "$OLD" || { start_writers; die "cannot move $RR aside"; }
    mkdir "$RR" && chown root: "$RR" && chmod 755 "$RR"
    chattr +i "$RR" 2>/dev/null || say "note: chattr +i $RR failed (the mountpoint stays writable when unmounted)"
  fi
  if img_in_ram; then
    # the commit; when it cannot be written the mode file still says staged: ~/rr goes straight back
    LIVE=1; write_mode || { LIVE=0; unswitch "$from_img"; start_writers; exit 1; }
  fi
  # a failed mount is the verify's to catch (and roll back), so it runs in a subshell; the unit of a box
  # already on the disk image is active, hence restart for RAM
  if [ -n "${RD_NO_SERVICES:-}" ]; then ( do_mount ) >/dev/null
  elif img_in_ram; then systemctl restart rd-rrfs.service
  else systemctl start rd-rrfs.service; fi
  if ! rr_is_xfs || ! reflink_ok "$RR" || [ ! -d "$RR/slots" ] || ! rd_can_write "$RR" \
     || { img_in_ram && ! keep_bound; }; then
    echo "rd-rrfs: verify failed after the switch: rolling back" >&2
    undo || echo "rd-rrfs: the roll back failed: $RR stays as it is now (rd-rrfs status; rollback again once idle)" >&2
    start_writers; exit 1
  fi
  start_writers
  local old=$OLD; [ "$from_img" = 1 ] && old=$DISK_IMG
  say "cutover done in $(( $(date +%s) - t0 )) s: $RR is xfs (reflink$(img_in_ram && echo ", RAM")); old copy at $old (rd-rrfs drop-old frees it)"
}

cutover() {   # $1: --cold or nothing
  local how=""
  case "${1:-}" in "") ;; --cold) how=cold ;; *) die "usage: rd-rrfs cutover [--cold]" ;; esac
  if ram_live || { [ "$MODE" = disk ] && rr_is_xfs; }; then say "$RR is already the XFS volume"; return 0; fi
  if [ "$how" = cold ]; then img_in_ram || die "cutover --cold is for a RAM volume: rd-rrfs create --ram first"
  else is_mount "$STAGE" || die "nothing staged: run rd-rrfs presync first"; fi
  if [ -e "$OLD" ]; then
    rr_is_xfs && die "$OLD exists (the copy from the first cutover; $DISK_IMG holds its data now): rd-rrfs drop-old first"
    die "$OLD exists (an earlier cutover?): resolve it first"
  fi
  if img_in_ram; then src_ok || exit 1; fi
  [ -d "$RR/slots" ] || mkdir -p "$RR/slots"
  perl -e "$LOCK_PL" "$RR/slots" "$RD_USER" /bin/bash "$0" _switch "$how"
}

# RAM mode, rollback: the KEEP_DIRS into the old copy, ~/rr.pre-xfs or the disk image (mounted at STAGE)
keep_to_old() {
  local rc
  if [ -d "$OLD" ]; then keep_back "$OLD" && share_back "$OLD"; return; fi
  is_mount "$STAGE" && { umount "$STAGE" || return 1; }
  ( IMG=$DISK_IMG; mount_at "$STAGE" ) || { echo "rd-rrfs: cannot mount $DISK_IMG" >&2; return 1; }
  keep_back "$STAGE" && share_back "$STAGE"; rc=$?
  umount "$STAGE" || return 1
  return "$rc"
}
# RAM mode, a rollback that failed with ~/rr off the volume: the volume (still in its tmpfs) goes back on
remount_ram() {
  ( mount_at "$RR" ) && bind_keep || echo "rd-rrfs: cannot mount the RAM volume again: rd-rrfs mount" >&2
}

# Back to the old copy: ~/rr.pre-xfs, or (a RAM volume moved in from it) the disk image. RAM mode: the binds
# and the volume come off first (the mode still says live: a power loss from here boots the RAM volume again,
# $KEEP intact), then what was written to $KEEP since goes into the old copy, and only then the mode goes back
# to staged, so a later boot or rollback finds the old copy complete (boot puts ~/rr.pre-xfs back itself).
undo() {
  local ram=0; img_in_ram && ram=1
  if [ "$ram" = 1 ] && [ ! -d "$OLD" ] && [ ! -f "$DISK_IMG" ]; then
    echo "rd-rrfs: no $OLD and no disk image to go back to" >&2; return 1
  fi
  if [ "$ram" = 1 ] && rr_is_xfs; then save_keep || { echo "rd-rrfs: cannot save to $KEEP/files" >&2; return 1; }; fi
  if is_mount "$RR"; then
    if ! { [ "$ram" = 0 ] || unbind_keep; } || ! umount "$RR"; then
      echo "rd-rrfs: cannot unmount $RR (in use?)" >&2
      [ "$ram" = 1 ] && bind_keep
      return 1
    fi
  fi
  if [ "$ram" = 1 ]; then
    keep_to_old || { remount_ram; return 1; }
    LIVE=0; write_mode || { LIVE=1; remount_ram; return 1; }
  fi
  if [ -d "$OLD" ]; then
    restore_old || return 1
  elif [ "$ram" = 1 ]; then
    ( IMG=$DISK_IMG; mount_at "$RR" ) && rr_from "$DISK_IMG" || { echo "rd-rrfs: cannot mount $DISK_IMG at $RR again" >&2; return 1; }
  else
    return 1
  fi
}

# Back to disk mode: no mode file; the unit text for the disk image (or disabled, with none)
to_disk_mode() {
  rm -f "$MODE_FILE" || return 1
  MODE=disk IMG=$DISK_IMG
  write_unit
  [ -f "$DISK_IMG" ] || [ -n "${RD_NO_SERVICES:-}" ] || systemctl disable rd-rrfs.service >/dev/null 2>&1
}

# A staged RAM volume (live=0) is abandoned. A cutover cut short before it went live (power loss, a failed
# step) may have left ~/rr as the empty mountpoint: the old copy goes back first.
abandon_ram() {
  if [ -d "$OLD" ]; then
    restore_old || die "cannot put $OLD back at $RR"
    say "put $OLD back at $RR (a cutover that did not finish)"
  elif [ -f "$DISK_IMG" ] && ! is_mount "$RR" && [ -z "$(ls -A "$RR" 2>/dev/null)" ]; then
    ( IMG=$DISK_IMG; mount_at "$RR" ) || die "cannot mount $DISK_IMG at $RR"
    say "mounted $DISK_IMG at $RR again (a cutover that did not finish)"
  fi
  release_ram || die "cannot free the RAM volume"
  to_disk_mode || die "cannot remove $MODE_FILE"
  say "the staged RAM volume is gone (its tmpfs freed)"
}

rollback() {
  if [ "$MODE" = ram ] && ! ram_live; then abandon_ram; return 0; fi
  [ -d "$OLD" ] || old_is_disk_img || die "no $OLD to go back to"
  # only when no slot is held, as the cutover. Not while holding them: those locks are open files on the
  # volume undo unmounts. A run that starts in between makes the unmount fail, and undo leaves ~/rr as it was.
  if [ -d "$RR/slots" ]; then perl -e "$LOCK_PL" "$RR/slots" "$RD_USER" /bin/sh -c : || exit $?; fi
  local to_dir=0; [ -d "$OLD" ] && to_dir=1
  stop_writers
  undo || { start_writers; die "rollback failed"; }
  # back on a plain ~/rr nothing mounts at boot; back on the disk image the unit must keep mounting it
  if [ "$to_dir" = 1 ]; then [ -n "${RD_NO_SERVICES:-}" ] || systemctl disable --now rd-rrfs.service >/dev/null 2>&1; fi
  if img_in_ram; then
    # the mode file (staged now) stays until the tmpfs is gone: rd-rrfs rollback again frees it then
    if ! release_ram; then start_writers; die "$RR is the old copy again, but the RAM volume could not be freed: rd-rrfs rollback again"; fi
    to_disk_mode || { start_writers; die "cannot remove $MODE_FILE"; }
    start_writers
    say "rolled back: $RR is $([ "$to_dir" = 1 ] && echo "the old copy" || echo "$DISK_IMG") again (data written since is lost; the log is kept); the RAM volume is freed"
    return 0
  fi
  start_writers
  say "rolled back: $RR is the old copy again; the image $IMG is kept (rm it by hand)"
}

# is ~/rr mounted from image $1 (by its loop device, not the mode file)?
rr_from() {
  local src; src=$(findmnt -no SOURCE "$RR" 2>/dev/null | head -1)
  [ -n "$src" ] && loops_of "$1" | grep -qxF -- "$src"
}

drop_old() {
  rr_is_xfs || die "$RR is not the XFS volume: nothing dropped"
  if [ -d "$OLD" ]; then rm -rf "$OLD" && say "removed $OLD"; return; fi
  if old_is_disk_img; then
    rr_from "$RAM_IMG" || die "$RR is not mounted from $RAM_IMG: $DISK_IMG kept"
    local d; for d in $(loops_of "$DISK_IMG"); do losetup -d "$d"; done
    rm -f "$DISK_IMG" && say "removed $DISK_IMG (the disk image the RAM volume came from)"
    return
  fi
  say "no $OLD"
}

case "${1:-}" in
  --source) ;;
  status) status ;;
  create)
    case "${2:-}" in
      --gb) create "${3:-}" ;;
      --ram) [ -z "${3:-}" ] || [ "$3" = --gb ] || die "usage: rd-rrfs create --ram [--gb N|auto]"; take_lock; create_ram "${4:-auto}" ;;
      *) die "usage: rd-rrfs create --gb N | create --ram [--gb N|auto]" ;;
    esac ;;
  grow) [ "${2:-}" = --gb ] || die "usage: rd-rrfs grow --gb N"; take_lock; grow_ram "${3:-}" ;;
  mode) if [ "$MODE" = ram ]; then echo "ram gb=$RAM_GB live=$LIVE"; else echo disk; fi ;;
  ram-auto) ram_auto ;;
  save) save ;;
  presync) take_lock; presync ;;
  cutover) take_lock; cutover "${2:-}" ;;
  _switch) switch "${2:-}" ;;
  _bind_one) bind_one "$2" locked ;;
  restore-nm) take_lock; restore_nm ;;
  _restore_one) restore_one "$2" "$3" "$4" ;;
  mount) do_mount ;;
  rollback) take_lock; rollback ;;
  drop-old) take_lock; drop_old ;;
  max-gb) max_gb ;;
  *) die "usage: rd-rrfs status|mode|create --gb N|create --ram [--gb N|auto]|grow --gb N|presync|cutover [--cold]|mount|save|rollback|drop-old|restore-nm|max-gb|ram-auto" ;;
esac
