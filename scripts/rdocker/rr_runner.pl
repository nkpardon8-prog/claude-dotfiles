#!/usr/bin/perl
# rr_runner.pl - the Mac-mini side of `rrun` (see the rrun plan, Revision 3 / 3.1).
#
# The laptop SENDS this file with every run; it is never trusted from disk on the mini, so code
# that tested programs plant under ~/rr cannot run on a later rrun. Core perl modules only.
#
# stdin protocol (nothing secret ever travels in argv, so nothing shows in `ps`):
#   "<len>\n" + <len> bytes of UTF-8 JSON header
#       {nonce, repo_slug, wt12, sha, relcwd, argv[], env{}, deleted[], tar_len,
#        stamps{dirs[], npm_args[]}, slots, wait_min, keep_containers_on_fail,
#        optional env_files[], hb_timeout, slots_base, conc_max, spare_min_free_pct, spare_max_load, spare_gap_s,
#        cls, need_gb, heavy_slots, outputs[], owner{id, name, client}, timeout_s, exit_grace,
#        wait_every}
#   conc_max: the worker's learned concurrency ceiling (rd_pool.apply_curve), applied like slots.cap after the
#   share level scales `slots` (share_gate, cpu_share).
#   cls=heavy + heavy_slots: a heavy job also holds one of $ROOT/slots/heavy-<i> (flock); heavy_slots is the
#   fleet ceiling, lowered to what the live RAM holds (ram_heavy_cap) and then by the share level;
#   need_gb: a slot is only taken while at least that much memory is available (re-checked here,
#   the client's probe can race another client); outputs: repo-relative build output paths,
#   deleted from the mirror before the command runs (git clean keeps ignored files) so a stale
#   dist never copies back. $ROOT/slots.cap (written by rd-tune) caps `slots`; a vitest/jest job gets
#   the threads free when it starts, at least max(1, cores / slots) (cpu_share, fair_share).
#   owner: who asked (the client's agent session id or parent pid, its /line window name, its host):
#   written to $ROOT/slots/<i>.own beside <i>.who (a separate file, so the 4-field .who parsers in
#   rd_janitor / rd-tune / the reporter stay as they are), shown in our process title and given to
#   the command as RRUN_OWNER. timeout_s: hard wall-clock cap on the command (0 = none); past it the
#   command's process group is killed, "<nonce> TIMEOUT <s>" is printed and the run ends with 124.
#   exit_grace (10 s): when the command's main process exits, leftover children (a DB, a vitest
#   worker, a dev server) get this long to finish and close the output pipes, then the whole
#   process group is killed. The command's stdout/stderr are pipes WE relay, never the ssh channel
#   itself, so a leftover that escaped the group cannot keep the laptop's ssh open either.
#   wait_every (60 s): a slot wait repeats its "<nonce> WAIT ..." line this often.
#   run_id (uuid4, optional): the run survives a lost link (see "Detached runs" below);
#   detach_hb_s (180): how long a started command lives on without any client once that client had sent
#   INT (it wanted the run to stop); detach_grace_s (default detach_hb_s): how long it lives on without
#   any client otherwise (a sleeping laptop is silent; never past timeout_s). waited_s: seconds the
#   client spent before this attempt (worktree lock, other workers); job_cls: the job class (runs.log).
#   queued_s (optional; anything else refused): seconds since this run first asked the pool for a slot,
#   on any worker: its place in this worker's line dates from then (join_waiters).
#   pred_s / client / pool_version (optional, runs.log; pool_version also raises $ROOT/pool_version):
#   the client's predicted command seconds, its code sha, its pool version; spred_s (optional, runs.log):
#   its setup estimate before the overrun correction (rd_pool.setup_base); placed (optional, runs.log;
#   anything else refused): forced = the user pinned this worker (rrun --host / RRUN_HOST), routed = the
#   pool placed it. warm: a background
#   prepare (rd_warm) that never sends GO: nice 19 + idle I/O class, runs.log outcome `warm`.
#   then tar_len bytes of an overlay tar (dirty/untracked/env files)
#   then the laptop stream: "." = heartbeat (alive); "INT\n" = forward SIGINT ("INT 1\n": the client's
#   first and only one - a reconnect may send it again, so it counts once); "GO\n" = start;
#   "KILL\n" = stop it now (the client's deliberate cancel: second Ctrl-C, a hedge's loser).
#   "MOVE\n" (before GO) = the client is leaving to re-plan elsewhere (runs.log `moved`, not abandoned-setup):
#   read during the slot wait it ends the run at once ("<nonce> MOVED <s>", exit 73); once the slot is
#   taken it is ignored (the client saw SLOT first and stays; a later close is abandoned-setup).
# Detached runs (header run_id): at READY the runner creates $ROOT/spool/<id>.lock (held, flock) and
# <id>.ctl. On GO it forks a KEEPER (setsid; no ssh fd at all) that owns the slot, spawns the
# command, appends its stdout/stderr to <id>.out / <id>.err, and writes <id>.rc ("rc=N timeout=S
# docker=0|1 base=0|1 mac=<hmac-sha256 by the nonce>": the command can read and write ~/rr, never the nonce,
# so it cannot forge a result). The ssh-side process becomes a FOLLOWER: it relays the spool from a
# byte offset, turns client heartbeats into the mtime of <id>.hb and INT / KILL into lines of <id>.ctl,
# and prints STARTED / TIMEOUT / DOCKER / EXIT / KEPT. A lost link ends only the follower: the keeper
# runs on, and cancels the command only after detach_grace_s without a heartbeat (detach_hb_s once an INT
# came), or at once on KILL (the keeper answers it with a KILLED line in <id>.ctl). A later
# session with header {nonce, attach: <id>, out_off, err_off} follows the same run from those offsets
# (ATTACHED, then the rest, then EXIT); before GO it stops the runner (KILL). With kill: 1 it only stops
# the run: KILLED once the keeper took the KILL or nothing runs under that id (a result or a NORUN is
# there), else NOKILL <why> / GONE <why>. NORUN (never started) only
# from the runner's own nonce-signed <id>.norun record; anything unproven (spool gone, no record) is
# GONE <why>, which the client never re-runs; so is a command the worker itself stopped. <id>.rc and <id>.norun are written with their mtime
# already at max(now, last heartbeat + detach_grace_s) + 10 min: every sweeper keeps a run's files 10 min
# past that mtime, so the result waits for a client that may still come back. Other spool files go
# 1 h after their last change once no keeper holds <id>.lock (a live keeper touches its files every
# 5 min, so a run whose files are all older than 1 h is safe for any pruner to delete); files of a kind this sweeper
# does not know go by the same rules.
# Exactly-once handshake: after checkout, overlay, deps and the slot, the runner prints
# "<nonce> READY" and waits. It spawns the command ONLY after reading "GO\n" (then prints
# "<nonce> STARTED"); EOF / INT / heartbeat timeout before GO => exit without running anything.
# So a laptop that never wrote GO knows the command never ran (=> safe to run it locally).
# Status lines go to STDERR as "<nonce> READY|STARTED|WAIT ...|BUSY|KEPT ...|DOCKER|BASE|TIMEOUT <s>|EXIT <rc>"
# (and "PV <n>" first, when the header has pool_version: the worker's pool version, before any prepare;
# "PV ?" when it is unknown; "MOVED <s>" when a MOVE ended the slot wait, with that wait; "SLOT <s>" only
# when a slot was taken, with that wait; "BUSY <s>" when the slot wait ran out, with that wait)
# (just before EXIT: DOCKER = the command called docker through the shim, never cached; BASE = origin/<branch>
# here was not the commit header `base` names, so a result that reads it is not cached). The nonce is 128
# random bits the tested code never sees (not in its env, shim or container labels; those use a
# separate random label token), so it cannot forge them. Exit = the command's rc (or 128+sig);
# 65 bad header/overlay/unsafe path, 69 missing bare repo, 70 runner error, 73 no free slot,
# 78 dependency install (npm ci / prisma generate / local package rebuild) failed, 130 gave up before the command started,
# 124 the command ran past timeout_s and was killed.
# Every run appends one line to $ROOT/log/runs.log (see run_log; no env values, never fails a run).
# Docker scope (write_shim): a job may only rm / stop / kill / restart / prune containers, networks
# and volumes it created itself (its rdocker.rrun label, or its one compose project rr<run12>-default:
# a compose call naming any project is refused); anything else, and any target it cannot check, is
# refused (exit 1); only full immutable ids reach docker.
# Test-only overrides: RR_ROOT (default ~/rr), RR_PATH (command PATH after the shim dir),
# RR_REAL_DOCKER (default /opt/homebrew/bin/docker or ~/rr/tools-docker/bin/docker, else /usr/bin/docker on a Linux server),
# RR_SHARE_FILE, RR_COLIMA (default: the same two places), RR_COLIMA_TIMEOUT (default 120 s),
# RR_NODE_V_S (the `node -v` bound, default 5 s).
#
# Share switch (a worker's owner rents it in or out; the share-spec block and take_slot): off = take no new
# job (exit 73 with "<nonce> UNAVAIL share=off", the client moves on; slots.cap 0, the doctor's drain, refuses the
# same way with UNAVAIL drained); low / medium / high or a custom
# cpu=<%> ram=<GB> = that share of the slots, heavy slots, cores (fair_share) and memory (the RAM cap:
# slots and the node heap sized to it, a new job waits while the jobs already use it up); high = every core and
# no RAM cap (the memory guard below still holds new jobs back); no share file (every Linux worker) = full. Old words: some = medium, max = high (the same slots and VM as before).
# A Mac worker also guards its owner's apps: a new job is refused (73 + "UNAVAIL memory") while macOS
# memory pressure is not normal or free memory would drop under the floor (share_guard); running jobs
# are never touched. SIGUSR1 (rd-worker-mac, the owner's "Off now (stop jobs)") stops a run: before GO
# it is refused like share off, after GO its command is stopped like a client KILL (runs.log interrupted).
# On a Mac worker with Colima, a db job (and any docker call through the shim) first makes sure the
# engine answers, starting Colima sized by the level (exit 73 + "UNAVAIL docker" when it does not come
# up in time); with the share off and no slot busy, the Colima this runner started is stopped in the
# background when a job ends.
use strict;
use warnings;
use POSIX qw(setsid WNOHANG _exit SIGINT SIGTERM SIGHUP SIG_BLOCK SIG_SETMASK);
use JSON::PP ();
use IO::Select;
use Time::HiRes qw(time sleep);
use Digest::SHA ();
use Fcntl qw(:flock O_RDONLY O_RDWR O_WRONLY O_CREAT O_EXCL O_NOFOLLOW O_APPEND O_NONBLOCK F_GETFL F_SETFL);
use File::Path qw(make_path remove_tree);
use File::Find ();
use File::Basename qw(dirname);
use File::Temp ();
use Cwd qw(realpath);

umask 077;    # everything the runner creates is owner-only (~/rr is 0700)
my $ROOT = $ENV{RR_ROOT} || "$ENV{HOME}/rr";
my $OS = $ENV{RR_OS} || $^O;                # RR_OS: tests only
# A test fake that swaps a reading's source (RR_PROC: the /proc dir) counts only when the harness says so
# (RR_TEST=1): a worker's inherited env never redirects it.
sub test_env { ($ENV{RR_TEST} // '') eq '1' ? $ENV{$_[0]} : undef }
# Homebrew's, else the worker account's own copy (share/mac-user-colima.sh: a Mac with no Homebrew)
my $OWN_TOOLS = "$ROOT/tools-docker/bin";
sub mac_tool { my ($n) = @_; (grep { -x } "/opt/homebrew/bin/$n", "$OWN_TOOLS/$n")[0] // "/opt/homebrew/bin/$n" }
my $REAL_DOCKER = $ENV{RR_REAL_DOCKER} || ($^O eq 'linux' && !-x '/opt/homebrew/bin/docker' ? '/usr/bin/docker' : mac_tool('docker'));
my $COLIMA = $ENV{RR_COLIMA} || mac_tool('colima');
my $VM_DISK_GB = 20;     # colima --disk (GB, sparse; owner 2026-11-22: 20 is plenty, it is not a constraint); --cpu / --memory come from the share level (share_caps)
# The VM's clock follows this Mac's alone (Lima's guest agent, every 10 s): Ubuntu's internet time service pulled it
# the other way, so a database's now() jumped back 0.1 s every few seconds. It leaves the kernel's clock speed
# changed when it stops, so that is set back too.
my $VM_CLOCK = 'systemctl disable --now systemd-timesyncd && python3 -c "import ctypes, struct; '
    . 'b = ctypes.create_string_buffer(256); struct.pack_into(\"I\", b, 0, 2); ctypes.CDLL(None).adjtimex(b)"';
# Holds the VM's clock on this Mac's: Lima corrects only gaps over 0.1 s, and a database a few ms behind calls a job
# written with the Mac's time "not due yet". macOS itself steps the Mac's clock by about 50 ms now and then (timed,
# settimeofday), so the look is four times a second. Behind: one step forward; ahead: the clock runs a tenth slower
# until it is right (50 ms takes half a second), so now() never goes back. One per Mac; it ends with the VM. A gap smaller than half the round trip is left alone.
# A gap over 20 ms, enough to fail a test, is a line in ~/rr/log/clock.log (negative = the VM was behind).
my $CLOCK_HOLD = <<'HOLD';
use strict; use warnings; use Fcntl qw(:flock); use IPC::Open2; use POSIX qw(strftime); use Time::HiRes qw(time sleep);
my ($colima, $lock, $log) = @ARGV;
open(my $l, '>>', $lock) or exit 1;
flock($l, LOCK_EX | LOCK_NB) or exit 0;
$SIG{PIPE} = 'IGNORE';
my $guest = <<'PY';
import ctypes, struct, sys, time
def tick(us):
    b = ctypes.create_string_buffer(256)
    struct.pack_into("I", b, 0, 0x4000)
    struct.pack_into("l", b, 88, us)
    ctypes.CDLL(None).adjtimex(b)
tick(10000)
for l in sys.stdin:
    if l.strip():
        us = int(l)
        if us > 0: time.clock_settime(time.CLOCK_REALTIME, time.time() + us / 1e6)
        else:
            try:
                tick(9000)
                time.sleep(min(-us * 9 / 1e6, 5))
            finally: tick(10000)
    print(time.time(), flush=True)
PY
my $seen = time;
sub note_gap {
    my ($gap, $trip) = @_;
    my $now = time;
    open(my $f, '>>', $log) or return;
    printf $f "%s.%03dZ gap_ms=%.1f trip_ms=%.1f unseen_s=%.1f\n", strftime('%Y-%m-%dT%H:%M:%S', gmtime $now),
        ($now - int $now) * 1000, $gap * 1000, $trip * 1000, $now - $seen;
}
for (my $left = 1; $left > 0; $left--) {
    my $pid = open2(my $o, my $i, $colima, 'ssh', '--', 'sudo', 'python3', '-u', '-c', $guest);
    my $ask = sub {
        my ($t, $a) = ('', time);
        local $SIG{ALRM} = sub { die "silent\n" };
        alarm 30;
        eval { syswrite($i, "$_[0]\n"); $t = <$o> // ''; 1 } or $t = '';
        alarm 0;
        $t =~ /^(\d+\.\d+)$/ ? (time - $a, $1 - ($a + time) / 2) : ();
    };
    while (1) {
        my @best;
        for (1 .. 3) {
            my @g = $ask->('') or last;
            @best = @g if !@best || $g[0] < $best[0];
        }
        last unless @best;
        $left = 6;
        my ($trip, $gap) = @best;
        if (abs($gap) > $trip / 2 + 0.0002) { $ask->(sprintf '%d', -$gap * 1e6) or last }
        note_gap($gap, $trip) if abs($gap) > $trip / 2 + 0.020;
        $seen = time;
        sleep 0.25;
    }
    kill 'TERM', $pid;
    waitpid $pid, 0;
    sleep 10 if $left > 1;
}
HOLD
my $SLUG = qr/^(?!\.\.?$)[A-Za-z0-9._-]+$/;    # one path component; never "." or ".."
# fair_share: the env vars vitest 3-5 read for its worker count; config words that mean "a limit is set"
my @VITEST_ENV = qw(VITEST_MAX_WORKERS VITEST_MAX_THREADS VITEST_MAX_FORKS);
my $LIMIT_RE = qr/\b(?:maxWorkers|minWorkers|maxThreads|minThreads|maxForks|minForks|singleThread|singleFork|fileParallelism|runInBand|projects|workspace)\b/;
my $cpu_note;    # run log: the cpu share fair_share applied, if any

my (%h, $nonce, $label, $tmp, $mirror, $envlist, $lock_fh, $who, $started, $heavy_fh);
my (@env_written, @overlay);
my ($stdin_open, $inbuf, $last_hb, $go) = (1, '', time, 0);
my ($lost, $intr, $intr_done) = (0, 0, 0);    # lost: laptop gone / runner signalled; intr: Ctrl-C count
my $timed_out = 0;    # the command hit timeout_s (rc 124)
my $EX_TIMEOUT = 124; # like timeout(1)
my ($own, $waitf, $owner_id, $owner_name);    # slots/<i>.own, wait/<pid>, sanitized owner fields
my $EX_DEPS = 78;    # EX_CONFIG: npm ci / prisma generate / local rebuild failed (never the command's own rc)
our $supervising = 0;
our $QUIET = 0;    # run_cmd: also send the tool's stderr to /dev/null
my %reaped;
my ($t_slot, $t_ready, $t_spawn);    # run log timings: slot taken, READY (prepare done), command spawned
my $t_wait0;                          # run log: when the slot wait began (wait_s)
my $unavail = 0;                      # we answered UNAVAIL (share off / memory / no docker): refused, not busy
my $caps;                             # share_caps of the level this run's slot was taken under (take_slot)
my $owner_stop = 0;                   # SIGUSR1: the worker's owner stopped the jobs here (rd-worker-mac)
my $move_asked = 0;                   # the client sent MOVE (read_stdin); only the slot wait acts on it
my $moved = 0;                        # the slot wait accepted that MOVE and said MOVED (runs.log "moved")
my $setup_kind;                       # runs.log setup=: warm (packages there) / spare (a ready copy) / clone (from the store) / cold (npm install ran)
my $store_work = 0;                   # this run left work for the store helper (tend_store)
my $node_major;                       # runs.log node=: `node -v` major on this run's PATH (undef = not known)
my $node_v;                           # node_version()'s cached raw `node -v` output
our $NODE_PROBE;                      # pid (= pgid) of a running `node -v` probe; finish() kills + reaps it
my $NODE_V_S = ($ENV{RR_NODE_V_S} // '') =~ /^\d{1,3}(\.\d+)?$/ ? $ENV{RR_NODE_V_S} : 5;    # its time bound
# Detached runs (header run_id; see the top): runner = before GO, or a run without run_id (attached,
# as before); keeper = the forked owner of a started command; follower = relays a run's spool
our $role = 'runner';
# The pid that owns this run's cleanup (finish / runs.log): the runner, then the keeper it forks. A
# helper fork (git / cp / npm via run_cmd, spawn, node -v) that got the runner's INT / TERM / HUP handler
# before it reset it - perl's pending-signal flag is copied into the child by fork - dies into main()'s
# eval like the runner itself; without this it ran finish() too: a second runs.log row for the same run id
# (hp 2026-11-13: 15 run ids, every one an abandoned-setup during a store clone) and the slot files unlinked
# under the runner. It now leaves with _exit and touches nothing.
our $OWNER_PID = $$;
my $UUID = qr/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
my ($run_id, $spool_fh, @kstat);      # spool lock (held by runner, then keeper); keeper's status lines
my ($ctl_off, $killed, $touched) = (0, 0, 0);
my $away;                             # runs.log away_s (keeper only; undef = no keeper)
my $peak_mb;                          # runs.log peak_mb: the command's largest process (peak_end; undef = `-`)
my $wgate;                            # runs.log wgate: what the slot wait last waited on (take_slot; undef = `-`)
my $kill_sent = 0;                    # (follower) its client sent KILL: it drains to EXIT, no idle cutoff
my $mirror_fh;                        # w/.<mirror>.lock: held while this run may touch the mirror   # <id>.ctl bytes read; KILL seen; last spool touch
my $FOLLOW_STALL_S = 600;             # a follower whose client reads nothing this long gives up

sub status {
    # the keeper has no channel; and never puts the nonce in a file the command could read
    if ($role eq 'keeper') { push @kstat, $_[0]; return }
    $unavail = 1 if $_[0] =~ /^UNAVAIL/;
    print STDERR "$nonce $_[0]\n";
}
sub fail {
    my ($msg, $code) = @_;
    # the owner stopped the jobs here before this one started: the share-off refusal, whatever stopped it
    # (the client moves on; nothing ran)
    ($msg, $code) = ("this worker's owner stopped its jobs; not taking new ones", 73) if $owner_stop && !$started
        && $role eq 'runner' && !$unavail && do { status('UNAVAIL share=off'); 1 };
    print STDERR "rrun-runner: $msg\n" if defined $msg;
    die { code => $code // 70 };
}

# A signal to the runner itself (sshd hangup, kill): stop the command and still clean up.
for my $s (qw(INT TERM HUP)) {
    $SIG{$s} = sub { $lost = 1; die { code => 128 + POSIX->can("SIG$s")->() } unless $supervising };
}
$SIG{PIPE} = 'IGNORE';    # a dead ssh must not kill us before cleanup (reset to default for children)
# The owner's "Off now (stop jobs)": rd-worker-mac (root) sends USR1 to rd's runners. Before GO: refused
# (fail turns it into 73 + UNAVAIL share=off); a started command is stopped like a client KILL.
$SIG{USR1} = sub {
    return if $role eq 'follower';    # the keeper it follows got its own USR1
    $owner_stop = $killed = 1;        # a started command: supervise stops it (client_lost)
    return if $started;
    $intr++;                          # a prepare step under supervise stops; every later check fails (73)
    fail(undef, 73) unless $supervising;
};

my $rc = eval { main() };
if (!defined $rc) {
    my $e = $@;
    $rc = ref $e eq 'HASH' ? $e->{code} : do { print STDERR "rrun-runner: $e"; 70 };
}
finish($rc);
exit $rc;

# ------------------------------------------------------------------------------------- main
sub main {
    read_header();
    return attach() if defined $h{attach};
    # version guarantee: the worker's pool_version (raised to ours first) goes to the client BEFORE any
    # prepare, so a client with older code stops here (no GO) on every path: probed, --host, one worker
    my $pv = eval { raise_pool_version() };
    status("PV " . ($pv // '?')) if defined $h{pool_version};    # ? = unknown (a bookkeeping error): never a number
    idle_priority() if $h{warm};
    yield_to_push() unless $h{warm} || $h{priority};
    set_owner();
    $label = rand_hex();    # container label token: never the nonce (the command can read labels)
    take_slot();
    $t_slot = time;
    $tmp = File::Temp::tempdir("run-XXXXXXXX", DIR => mk("$ROOT/tmp"));
    write_docker_up("$tmp/docker-up") if colima_managed();
    write_shim("$tmp/docker");
    my $path = "$tmp:" . ($ENV{RR_PATH} // join ':', grep { defined } node_dir(), '/opt/homebrew/bin', '/usr/local/bin', '/usr/bin', '/bin',
        $^O eq 'linux' ? "$ENV{HOME}/.local/bin" : undef);    # tools a worker's own account carries when the system lacks them (jq)
    $ENV{PATH} = $path;    # git/node/npm below resolve the same way the command will
    # the node major this run really uses (rd_cache's pool tier tags a shared result with it; runs.log node=)
    ($node_major) = node_version() =~ /^v(\d{1,3})\./;
    status('NODE ' . ($node_major // '?')) if $h{node_id};
    $ENV{GIT_TERMINAL_PROMPT} = '0';
    exclude_root();
    my %env = map { defined $ENV{$_} ? ($_ => $ENV{$_}) : () } qw(HOME USER LOGNAME SHELL TMPDIR LANG LC_ALL TERM);
    %env = (%env, %{ $h{env} }, PATH => $path, RRUN_REMOTE => '1');
    $env{RRUN_OWNER} = $owner_id if defined $owner_id;
    # docker scope: a compose project of this run's own (unless the job named one), and the label
    # its containers carry, for a harness that wants to clean up exactly its own
    $env{COMPOSE_PROJECT_NAME} = compose_project();    # never the job's own (see compose_project)
    $env{RRUN_DOCKER_LABEL} = "rdocker.rrun=$label";
    node_heap(\%env);
    policy_env(\%env) if $h{repo_policy};    # every command of a policy repo: no client DB URL / provider secret
    docker_up(\%env) if (($h{cls} // '') eq 'db' || $h{pg_lane}) && colima_managed();

    my $cwd = prepare_mirror();
    policy_files() if $h{repo_policy};       # before any install script runs: no env file anywhere in the mirror
    deps(\%env);
    tend_store() if $store_work;
    return 128 + 15 if $lost;
    fail("interrupted before the command started", 130) if $intr;
    pg_up(\%env) if $h{pg_lane};    # Postgres up, setup steps, exact URL check: all before GO
    return 128 + 15 if $lost;
    fail("interrupted before the command started", 130) if $intr;
    my $argv = fair_share($h{argv}, \%env, $cwd);    # the spawned argv; $h{argv} stays as requested
    cpu_record();
    policy_final(\%env) if $h{repo_policy};
    $t_ready = time;
    await_go();
    $started = 1;
    $t_spawn = time;
    return detach($argv, \%env, $cwd) if defined $run_id;
    my ($c0, @r0) = (child_cpu(), rusage_children());
    mark_started();
    my ($pid, $o_r, $e_r) = spawn($argv, \%env, $cwd, 'RELAY');
    status('STARTED');
    my $rc = supervise($pid, relay => [[$o_r, \*STDOUT], [$e_r, \*STDERR]],
                       grace => num_or($h{exit_grace}, 10), timeout => num_or($h{timeout_s}, 0));
    cpu_end($c0);
    peak_end(\@r0);
    # the command called docker (the shim left its marker): the laptop never caches such a result
    status('DOCKER') if !$lost && -e "$tmp/docker.used";
    status('BASE') if !$lost && other_base();
    # the command's own exit code, the moment it ends (before cleanup): a link that dies after this
    # is not "lost mid-run" - the laptop has the real result and never re-runs it
    status("EXIT $rc") unless $lost;
    return $rc;
}

# The exactly-once handshake: announce READY, then spawn nothing until the laptop writes GO.
sub await_go {
    my $hb = hb_timeout();
    spool_begin() if defined $run_id;    # <id>.lock held + <id>.ctl: a reattach can stop us here
    status('READY');
    until ($go) {
        fail("interrupted before the command started", 130) if $intr;
        drain_stdin();
        fail("laptop went away before GO; the command was not started", 130)
            if !$stdin_open || time - $last_hb > $hb;
        ctl_read() if defined $run_id;
        fail("the client reconnected before GO arrived; the command was not started", 130) if $killed;
        pump(0.5);
    }
    fail("interrupted before the command started", 130) if $intr;    # read in the same chunk as GO
}

sub rand_hex {
    open(my $r, '<:raw', '/dev/urandom') or fail("urandom: $!");
    (read($r, my $b, 16) // 0) == 16 or fail("urandom: short read");
    unpack 'H*', $b;
}

# Keep ~/rr (env files, mirrors) out of Time Machine and Spotlight. `tmutil addexclusion` (no -p)
# is sticky and needs no sudo; it runs once per root (marker), and a failure is not retried.
sub exclude_root {
    my $marker = "$ROOT/.rr-tm-excluded";
    if (!(-f $marker && !-l $marker)) {
        { local $QUIET = 1; run_cmd('/dev/null', 'tmutil', 'addexclusion', $ROOT) }
        write_once($marker, "1\n");
    }
    my $ni = "$ROOT/.metadata_never_index";
    write_once($ni, '') unless -f $ni && !-l $ni;
}

# A marker file that two runners starting at once on a fresh worker (shards of one rrun, two
# laptops) may both create: whoever loses the O_EXCL race finds the winner's regular file and is
# done. A symlink / non-file planted there is still replaced, never written through.
sub write_once {
    my ($path, $data) = @_;
    for (1 .. 2) {
        return if -f $path && !-l $path;
        unlink $path if -l $path || -e _;
        if (sysopen(my $fh, $path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0600)) {
            print {$fh} $data;
            close $fh or fail("write $path: $!");
            return;
        }
    }
    return if -f $path && !-l $path;
    fail("create $path: $!");
}

# ------------------------------------------------------------------------------ header + checks
sub read_exact {
    my ($n) = @_;
    my $buf = '';
    while (length($buf) < $n) {
        my $got = sysread(STDIN, $buf, $n - length($buf), length($buf));
        fail("truncated input", 65) unless $got;
    }
    $buf;
}

sub to_bytes {    # JSON strings -> UTF-8 byte strings, which is what exec/open/unlink need
    my ($v) = @_;
    return { map { my $k = $_; utf8::encode($k); ($k => to_bytes($v->{$_})) } keys %$v } if ref $v eq 'HASH';
    return [ map { to_bytes($_) } @$v ] if ref $v eq 'ARRAY';
    return $v if ref $v || !defined $v;
    my $s = "$v";
    utf8::encode($s);
    $s;
}

# Repo-relative path sent by the laptop. Refused: absolute, NUL, any ".." (escape), and any ".git"
# component (would let an overlay rewrite the worktree's link to the bare repo). Returns it
# normalised ("a//./b" -> "a/b").
sub check_rel {
    my ($what, $p, $allow_empty) = @_;
    fail("bad $what", 65) if !defined $p || ref $p || $p =~ /\0/ || $p =~ m{^/};
    my @c = grep { $_ ne '' && $_ ne '.' } split m{/}, $p;
    fail("bad $what: $p", 65) if grep { $_ eq '..' || $_ eq '.git' } @c;
    fail("empty $what", 65) if !@c && !$allow_empty;
    join '/', @c;
}

sub read_header {
    my $line = '';
    while ($line !~ /\n\z/) {
        fail("truncated header", 65) unless sysread(STDIN, my $c, 1);
        $line .= $c;
        fail("bad header length", 65) if length $line > 12;
    }
    fail("bad header length", 65) unless $line =~ /^(\d+)\n\z/;
    my $raw = eval { JSON::PP->new->utf8->decode(read_exact($1)) };
    fail("header is not a JSON object", 65) unless ref $raw eq 'HASH';
    %h = %{ to_bytes($raw) };
    # Every name that becomes a path component must be a plain slug; the commit must be a full sha.
    $nonce = $h{nonce} // '';
    fail("bad nonce", 65) unless $nonce =~ /^[0-9a-f]{32}$/;
    if (defined $h{attach}) {    # a reattach: follow run <attach> from the offsets the client has
        fail("bad run id", 65) unless $h{attach} =~ $UUID;
        ($h{$_} // '') =~ /^\d{1,15}$/ or fail("bad $_", 65) for qw(out_off err_off);
        $run_id = $h{attach};
        return;
    }
    if (defined $h{run_id}) { fail("bad run_id", 65) unless $h{run_id} =~ $UUID; $run_id = $h{run_id} }
    fail("bad job_cls", 65) if defined $h{job_cls} && $h{job_cls} !~ /^[a-z]+$/;
    defined $h{$_} && $h{$_} =~ $SLUG or fail("bad $_", 65) for qw(repo_slug wt12);
    fail("bad sha", 65) unless ($h{sha} // '') =~ /^[0-9a-f]{40}$/;
    $h{relcwd} = check_rel('relcwd', $h{relcwd} // '', 1);
    # argv/env end up in execve: NUL would silently truncate them, so refuse instead.
    fail("bad argv", 65) unless ref $h{argv} eq 'ARRAY' && @{ $h{argv} } && !grep { ref || /\0/ } @{ $h{argv} };
    $h{env} //= {};
    fail("bad env", 65) unless ref $h{env} eq 'HASH';
    for (keys %{ $h{env} }) { fail("bad env name", 65) unless /^[A-Za-z_][A-Za-z0-9_]*$/ && $h{env}{$_} !~ /\0/ }
    delete $h{env}{PATH};    # PATH is the runner's decision (shim first)
    $h{deleted} = [ map { check_rel('deleted path', $_) } @{ $h{deleted} // [] } ];
    $h{stamps} //= {};
    $h{stamps}{dirs} = [ map { check_rel('deps dir', $_, 1) } @{ $h{stamps}{dirs} // [] } ];
    my $npm_args = $h{stamps}{npm_args} // [];
    fail("bad npm_args", 65) if grep { ref || /\0/ } @$npm_args;
    $h{stamps}{npm_args} = $npm_args;
    $h{outputs} = [ map { check_rel('output path', $_) } @{ ref $h{outputs} eq 'ARRAY' ? $h{outputs} : [] } ];
    fail("bad cls", 65) if defined $h{cls} && $h{cls} !~ /^[a-z]+$/;
    fail("bad need_gb", 65) if defined $h{need_gb} && $h{need_gb} !~ /^\d+(\.\d+)?$/;
    fail("bad heavy_slots", 65) if defined $h{heavy_slots} && $h{heavy_slots} !~ /^\d+$/;
    fail("bad mem_gb", 65) if defined $h{mem_gb} && $h{mem_gb} !~ /^\d+(\.\d+)?$/;
    fail("bad queued_s", 65) if defined $h{queued_s} && $h{queued_s} !~ /^\d{1,7}(\.\d+)?$/;
    # runs.log v2 extras (2026-11-11): the client's predicted command seconds, its code sha and pool version
    delete $h{pred_s} if defined $h{pred_s} && $h{pred_s} !~ /^\d{1,7}(\.\d+)?$/;
    delete $h{client} if defined $h{client} && $h{client} !~ /^[0-9a-f]{7,40}$/;
    delete $h{pool_version} if defined $h{pool_version} && $h{pool_version} !~ /^\d{1,6}$/;
    delete $h{lock_s} if defined $h{lock_s} && $h{lock_s} !~ /^\d{1,7}(\.\d+)?$/;    # runs.log lock_s (C0)
    delete $h{spred_s} if defined $h{spred_s} && $h{spred_s} !~ /^\d{1,7}(\.\d+)?$/;  # runs.log spred_s
    delete $h{guess} if defined $h{guess} && (ref $h{guess} || $h{guess} !~ m{^\d{1,7}(\.\d+)?/\d{1,7}(\.\d+)?\z});  # runs.log guess
    fail("bad placed", 65) if exists $h{placed} && (ref $h{placed} || ($h{placed} // '') !~ /^(forced|routed)\z/);
    check_policy($h{repo_policy}) if defined $h{repo_policy};
    fail("bad pg_lane", 65) if $h{pg_lane} && !defined $h{repo_policy};
    $h{tar_len} //= 0;
    fail("bad tar_len", 65) unless $h{tar_len} =~ /^\d+$/;
    @overlay = parse_tar(read_exact($h{tar_len}));    # validated before anything is written
}

# Parse the overlay tar in perl (no /usr/bin/tar, so no surprises from its own link handling).
# Only regular files and directories are accepted: symlinks, hardlinks and devices are refused
# outright, and every member path goes through check_rel.
sub parse_tar {
    my ($tar) = @_;
    my ($off, %pax, $long, @out) = (0);
    while ($off + 512 <= length $tar) {
        my $hd = substr($tar, $off, 512);
        $off += 512;
        last if $hd =~ /^\0{512}\z/;
        my ($name, $mode, $size, $sum, $type, $prefix) =
            unpack('Z100 A8 x8 x8 A12 x12 A8 a1 x100 x6 x2 x32 x32 x8 x8 Z155', $hd);
        (my $blank = $hd) =~ s/^(.{148}).{8}/$1        /s;    # checksum field counts as spaces
        fail("overlay tar: bad checksum", 65) unless ($sum =~ /^\s*([0-7]+)/ ? oct $1 : -1) == unpack('%32C*', $blank);
        $size = $pax{size} // ($size =~ /^\s*([0-7]+)/ ? oct $1 : fail("overlay tar: bad size", 65));
        my $data = substr($tar, $off, $size);
        $off += 512 * int(($size + 511) / 512);
        if ($type eq 'x') {    # pax header for the next member
            while ($data =~ /\G(\d+) ([^=]+)=/gc) {
                my $len = $1 - length("$1 $2=");
                $pax{$2} = substr($data, pos($data), $len - 1);
                pos($data) += $len;
            }
            next;
        }
        next if $type eq 'g';
        if ($type eq 'L') { ($long = $data) =~ s/\0.*//s; next }
        fail("overlay tar: refused member type '$type' (only files and dirs)", 65) unless $type =~ /^[05\0]$/;
        my $path = $pax{path} // $long // ($prefix ne '' ? "$prefix/$name" : $name);
        %pax = ();
        undef $long;
        push @out, [ check_rel('overlay member', $path), $type eq '5', $data, oct($mode || 0) ];
    }
    @out;
}

# ------------------------------------------------------------------------------------- slot
sub mk { make_path($_[0]); $_[0] }

# Open/create a lock file WITHOUT following a symlink (tested code can write ~/rr and could plant
# one pointing at, say, ~/.zshrc). It is never written, so a hardlink there is harmless.
sub open_nofollow {
    my ($path, $flags) = @_;
    unlink $path if -l $path;
    sysopen(my $fh, $path, $flags | O_CREAT | O_NOFOLLOW, 0600) or fail("open $path: $!");
    $fh;
}

# Files the runner (re)writes are always created fresh: unlinking first means an existing symlink
# OR hardlink planted at that name is replaced, never written through.
sub create_fresh {
    my ($path) = @_;
    unlink $path if -l $path || -e _;
    sysopen(my $fh, $path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0600) or fail("create $path: $!");
    $fh;
}
sub write_file { my $fh = create_fresh($_[0]); print {$fh} $_[1]; close $fh or fail("write $_[0]: $!") }

sub hb_timeout { $h{hb_timeout} // $ENV{RR_HB_TIMEOUT} // 60 }
sub detach_hb { num_or($h{detach_hb_s}, 180) }
sub detach_grace { num_or($h{detach_grace_s}, detach_hb()) }
# Is the client gone (=> stop the command)? Attached: stdin EOF or no heartbeat for hb_timeout. A
# keeper has no stdin: KILL in <id>.ctl, or no heartbeat (<id>.hb mtime) for detach_grace_s - only
# detach_hb_s once an INT came (the client asked it to stop; its silence after that is no sleep).
# A step that never reads the laptop's stream (a node_modules copy, a git checkout) leaves its heartbeats
# unread: read them all before judging the laptop gone by their age.
sub drain_stdin { read_stdin() while $stdin_open && IO::Select->new(\*STDIN)->can_read(0) }
sub client_lost {
    return $killed || time - $last_hb > ($intr ? detach_hb() : detach_grace()) if $role eq 'keeper';
    drain_stdin();
    $killed || !$stdin_open || time - $last_hb > hb_timeout();
}

# Read what the laptop sent, waiting up to $secs: "." heartbeats (dropped; the writer never puts
# one inside a line), "INT" lines (counted in $intr) and the "GO" line ($go). Unknown lines are
# ignored. EOF clears $stdin_open. With stdin already closed it just sleeps.
sub pump {
    my ($secs) = @_;
    return sleep $secs unless $stdin_open;
    return unless IO::Select->new(\*STDIN)->can_read($secs);
    read_stdin();
}

# An INT line: plain = one more; "INT 1" = the client's one INT (sent again on a new link: no second one).
sub int_line { $intr = $_[0] ? ($intr || 1) : $intr + 1 }

sub read_stdin {
    my $n = sysread(STDIN, my $buf, 4096);
    if (!$n) { $stdin_open = 0; return }
    $last_hb = time;
    ($inbuf .= $buf) =~ tr/.//d;
    while ($inbuf =~ s/^([^\n]*)\n//) {
        my $l = $1;
        if    ($l =~ /^INT( 1)?$/) { int_line($1) }
        elsif ($l eq 'GO')   { $go = 1 }
        elsif ($l eq 'KILL') { $killed = 1; $intr++ }    # a deliberate stop: before GO = interrupted
        elsif ($l eq 'MOVE') { $move_asked = 1 }         # the client asks to leave the slot wait (moved_out)
    }
    $inbuf = substr($inbuf, -8) if length $inbuf > 8;    # no valid line is longer
}

# >>> share-spec: kept verbatim in rr_runner.pl and share/rdocker-share.sh; rd_pool.PROBE splices it from
# rr_runner.pl (tests/test_share.py fails when the copies differ). No single quotes in this block: the
# share script runs it from a quoted shell string.
#
# The share switch of the owner, one short line in the share file:
#   off | low | medium | high     presets (the old words: some = medium, max = high)
#   cpu=<10-100> ram=<1-256>      custom, either or both: the percent of the cores jobs may use, and the
#                                 most memory (GB) they may use together (no cpu= = 100, no ram= = no cap)
#   preset   cpu   RAM cap (share of the memory of this machine; the memory guard below still applies)
#   low       25 %   25 %
#   medium    75 %   50 %
#   high     100 %   none (all of it, like max)
# No file = no switch: every slot, no cap (a Linux worker, as before). A file that is not a small regular
# file, or says anything else, = off (the intent of the owner wins).
# (tables live in subs: the runner calls main() before any file-level assignment below it has run)
sub share_presets { (low => [25, 25], medium => [75, 50], high => [100, undef]) }
sub share_aliases { (some => "medium", max => "high") }
# -> undef (no file) or its text ("" when it cannot be read safely: off). Never through a symlink, never a
# FIFO or a device (opened non-blocking, must be a regular file), at most 64 bytes.
sub share_read {
    my ($f) = @_;
    my @st = lstat $f;
    return undef if !@st && $!{ENOENT};
    my ($v, $h) = ("");
    sysread($h, $v, 65) if @st && -f _ && sysopen($h, $f, O_RDONLY | O_NOFOLLOW | O_NONBLOCK) && -f $h;
    length $v > 64 ? "" : $v;
}
# share_read text -> {level => off|low|medium|high|custom|max, cpu => percent, ram => GB, ram_pct => percent}
# (level max = no file at all). Off refuses before any cap counts: its counts stay whole (cpu 100), so the
# jobs still running there are all counted.
sub share_spec {
    my ($t) = @_;
    return { level => "max", cpu => 100 } unless defined $t;
    my ($off, %preset, %alias) = ({ level => "off", cpu => 100 }, share_presets());
    %alias = share_aliases();
    (my $s = $t) =~ s/^\s+|\s+$//g;
    $s = $alias{$s} // $s;
    return $off if $s eq "off";
    return { level => $s, cpu => $preset{$s}[0], ram_pct => $preset{$s}[1] } if $preset{$s};
    my %v;
    for (split /\s+/, $s) {
        my ($k, $n) = /^(cpu|ram)=(\d{1,3})$/ or return $off;
        return $off if exists $v{$k} || ($k eq "cpu" ? $n < 10 || $n > 100 : $n < 1 || $n > 256);
        $v{$k} = $n + 0;
    }
    %v ? { level => "custom", cpu => $v{cpu} // 100, ram => $v{ram} } : $off;
}
# The heavy jobs this machine RAM holds (2026-11-25; the one home of the rule: the runner slot wait and
# the pool probe heavy_cap both get it through share_caps). fleet.json heavy_slots is only a ceiling: each
# heavy job reserves heavy_job_gb (or the job need_gb when larger) on top of heavy_reserve_gb for the OS and
# the ordinary jobs, from the LIVE total RAM, so a RAM upgrade needs no fleet edit: 24 GB -> 2, 32 -> 3,
# 40 -> 4, 64 -> 7 (then the ceiling). The total (MB, unrounded: from the raw KB / bytes) is rounded up to
# whole GB (Linux MemTotal leaves out the kernel own memory: a 24 GB box reads ~23.3). ram_heavy_cap(fleet
# heavy_slots or undef, total RAM MB or undef, need_gb or undef, fleet mem_gb or undef) -> the cap, never below
# 0; no heavy_slots stays undef. An unreadable total never restores the bare ceiling: the same rule on the
# fleet mem_gb, and with that unknown too at most 1.
sub heavy_reserve_gb () { 4 }
sub heavy_job_gb () { 8 }
sub ram_heavy_cap {
    my ($heavy, $tot, $need, $fleet_gb) = @_;
    return $heavy unless defined $heavy;
    $tot = $fleet_gb * 1024 if !$tot && $fleet_gb;
    return $heavy < 1 ? $heavy : 1 unless $tot;
    my $per = defined $need && $need > heavy_job_gb ? $need : heavy_job_gb;
    my $g = $tot / 1024;
    my $n = int((int($g) + ($g > int($g) ? 1 : 0) - heavy_reserve_gb) / $per);
    $n = 0 if $n < 0;
    $n < $heavy ? $n : $heavy;
}
# share_caps(spec, slots, heavy_slots or undef, logical cpus, RAM MB, need_gb or undef, fleet mem_gb or undef)
# -> what the level allows:
#   slots, heavy   the fleet counts (heavy: first lowered to what the RAM holds, ram_heavy_cap) x cpu % (floor,
#                  at least 1; 0 stays 0), then at most one job per 2 GB of the RAM cap and one heavy job per
#                  6 GB (rd_pool NEED_GB; 0 = no heavy job here)
#   cores          logical cpus x cpu % (floor, at least 1): what the jobs together may keep busy (fair_share)
#   ram_mb         the RAM cap: ram= GB, or the preset share of the machine; undef = none
#   vm_cpu, vm_mem a Colima VM: 12 CPU / 24 GB x cpu % (some = 6 / 12, max = 12 / 24, as before), never more
#                  than the cores, the RAM cap or half the machine
sub share_caps {
    my ($sp, $slots, $heavy0, $ncpu, $tot, $need, $fleet_gb) = @_;
    my $heavy = ram_heavy_cap($heavy0, $tot, $need, $fleet_gb);
    my $pct = $sp->{cpu};
    my $scale = sub { defined $_[0] && $_[0] > 0 ? (int($_[0] * $pct / 100) || 1) : $_[0] };
    my $ram = defined $sp->{ram} ? $sp->{ram} * 1024
            : defined $sp->{ram_pct} && $tot ? int($tot * $sp->{ram_pct} / 100) : undef;
    my %c = (slots => $scale->($slots), heavy => $scale->($heavy), ram_mb => $ram,
             cores => $ncpu ? (int($ncpu * $pct / 100) || 1) : undef);
    if (defined $ram) {
        my ($m, $hm) = (int($ram / 2048) || 1, int($ram / 6144));
        $c{slots} = $m if defined $c{slots} && $c{slots} > $m;
        $c{heavy} = $hm if defined $c{heavy} && $c{heavy} > $hm;
    }
    $c{vm_cpu} = int(12 * $pct / 100) || 1;
    $c{vm_cpu} = $c{cores} if $c{cores} && $c{vm_cpu} > $c{cores};
    $c{vm_mem} = int(24 * $pct / 100) || 1;
    for my $m ((defined $ram ? int($ram / 1024) : ()), ($tot ? int($tot / 2048) : ())) {
        $c{vm_mem} = $m if $m >= 1 && $c{vm_mem} > $m;
    }
    \%c;
}
# The memory guard: a Mac worker is a personal Mac, so a new job starts only while macOS memory pressure
# is normal and, after the need of the job (MB), free memory stays above a floor (20 % of RAM, at most 4 GB).
# -> "" (take it) or why not: "pressure" / "memory". Running jobs are never touched. Linux: always "".
# A reading that cannot be had does not block (like the need_gb gate).
sub share_floor_mb { my $f = int($_[0] / 5); $f > 4096 ? 4096 : $f }
sub share_guard {
    my ($os, $need) = @_;
    return "" if $os eq "linux";
    my ($pl) = sysctl_n("kern.memorystatus_vm_pressure_level") =~ /^(\d+)/;
    return "pressure" if defined $pl && $pl > 1;
    my ($lvl) = sysctl_n("kern.memorystatus_level") =~ /^(\d+)/;
    my ($tot) = sysctl_n("hw.memsize") =~ /^(\d+)/;
    return "" unless defined $lvl && $tot;
    my $mb = int($tot / 1048576);
    int($mb * $lvl / 100) - ($need // 0) < share_floor_mb($mb) ? "memory" : "";
}
# Memory (RSS, MB) of the processes of this user - the jobs, their DBs, a Colima VM: what counts against the RAM
# cap. undef when ps cannot be read. RR_USED_MB overrides (tests).
sub share_used_mb {
    return $ENV{RR_USED_MB} + 0 if ($ENV{RR_USED_MB} // "") =~ /^\d+$/;
    my $uid = $< + 0;
    my @kb = `/bin/ps -U $uid -o rss= 2>/dev/null` or return undef;
    my $s = 0;
    $s += $_ for map { /^\s*(\d+)/ ? $1 : 0 } @kb;
    int($s / 1024);
}
# sysctl -n <name> ("" when unknown). RR_SYSCTL_<name, dots as _> overrides (tests).
sub sysctl_n {
    (my $k = "RR_SYSCTL_$_[0]") =~ tr/./_/;
    return $ENV{$k} if defined $ENV{$k};
    my $v = `/usr/sbin/sysctl -n $_[0] 2>/dev/null`;
    defined $v ? $v : "";
}
# A small file under ~/rr (tested code can write there), read safely: never through a symlink, never a FIFO
# or a device (opened non-blocking, must be a regular file), at most $max bytes. -> (its text, its mtime), or
# ("", undef) when it is missing or unsafe. Every read of a slots/ or wait/ file goes through it (a planted
# FIFO must never hang a probe or a runner, least of all while it holds slots/.spare_lock).
sub small_read {
    my ($f, $max) = @_;
    my ($fh, $v) = (undef, "");
    sysopen($fh, $f, O_RDONLY | O_NOFOLLOW | O_NONBLOCK) && -f $fh or return ("", undef);
    while (length $v < $max) { sysread($fh, $v, $max - length $v, length $v) or last }
    my $m = (stat $fh)[9];
    close $fh;
    ($v, $m);
}
# The live cap of rd-tune / rd-doctor on concurrent runs (<rr>/slots.cap: one number, written atomically). -> undef
# = no cap (no file; a planted symlink is ignored, never followed), else that number. A file that is not a
# short regular file holding just one number (too long, garbage, a FIFO) = 0: fail closed, nothing admitted.
sub slots_cap_read {
    my ($f) = @_;
    return undef if -l $f || !-e $f;
    my ($t) = small_read($f, 65);
    length $t <= 64 && $t =~ /^\s*(\d+)\s*$/ ? $1 + 0 : 0;
}
# Spare slots grow one at a time (take_slot; rd_pool PROBE spare_age_s / spare_busy): <slots>/.spare_last
# holds the busy count after the last spare GROWTH, its mtime is when. -> (age s, count), or () when it is
# missing, unreadable, a symlink, not a small regular file (a FIFO never blocks: opened non-blocking, like
# share_read), not a count or dated in the future (= no gap: the old behaviour).
sub spare_stamp {
    my ($f) = @_;
    my ($line, $m) = small_read($f, 16);
    return () unless defined $m && $line =~ /^(\d{1,4})\s*$/;
    my $c = $1 + 0;
    my $age = time - $m;
    $age >= 0 ? ($age, $c) : ();
}
# <<< share-spec

# A Mac's load. The macOS load average counts far more than the running threads (nickmbp: 27 on 18 cores that
# were 45 % idle), so over one per core it is checked against a 1 s CPU sample: idle cores mean the busy ones
# are the load. Kept 5 s: the slot wait loop asks again and again. The probe carries this sub too (rd_pool.py).
my @mac_load;
sub mac_load1 {
    my ($always) = @_;    # sample even under one per core
    my ($load) = sysctl_n("vm.loadavg") =~ /([\d.]+)/;
    my ($ncpu) = sysctl_n("hw.ncpu") =~ /^(\d+)/;
    return $load unless defined $load && $ncpu && ($always || $load > $ncpu);
    return $mac_load[1] if @mac_load && CORE::time() - $mac_load[0] < 5;
    my $out = $ENV{RR_SYSCTL_cpu_sample} // `/usr/sbin/iostat -n 0 -c 2 -w 1 2>/dev/null`;
    my ($idle) = $out =~ /^\s*\d+\s+\d+\s+(\d+)\s[^\n]*\n?\z/m;    # the last line: us sy id, then the load
    $load = $ncpu * (100 - $idle) / 100 if defined $idle && $idle >= 10 && $idle <= 100;
    @mac_load = (CORE::time(), $load);
    $load;
}

# Slots 0..slots_base-1 are always usable; the extra ones up to `slots` only while the mini has room:
# free memory (kern.memorystatus_level, the % memory_pressure prints) >= spare_min_free_pct and the
# 1-min load per CPU <= spare_max_load. An unreadable reading counts as "no room" (fail safe).
# Linux: same three readings from /proc ($RR_PROC with RR_TEST=1 overrides the dir, tests); free level =
# MemAvailable/MemTotal*100 (the kern.memorystatus_level analogue).
sub proc_readings {
    my $p = test_env('RR_PROC') // '/proc';
    my $mi = slurp("$p/meminfo");
    my ($av) = $mi =~ /^MemAvailable:\s*(\d+)/m;
    my ($tot) = $mi =~ /^MemTotal:\s*(\d+)/m;
    my $ncpu = () = slurp("$p/cpuinfo") =~ /^processor\s*:/mg;
    return (($tot && defined $av) ? int($av * 100 / $tot) : undef, $ncpu);
}
# The 1-min load average (a Mac: mac_load1), for spare_room and cpu_share; undef when unreadable.
sub load1 {
    return mac_load1() if $OS ne 'linux';
    my ($l) = slurp((test_env('RR_PROC') // '/proc') . "/loadavg") =~ /^([\d.]+)/;
    $l;
}
sub spare_room {
    my $min = $h{spare_min_free_pct} // 25;
    my $max = $h{spare_max_load} // 1.5;
    my ($free, $ncpu);
    if ($OS eq 'linux') { ($free, $ncpu) = proc_readings() }
    else {
        ($free) = sysctl_n('kern.memorystatus_level') =~ /^(\d+)/;
        ($ncpu) = sysctl_n('hw.ncpu') =~ /^(\d+)/;
    }
    my $load = load1();
    return 0 unless defined $free && defined $load && $ncpu;
    return $free >= $min && $load / $ncpu <= $max;
}

# Available memory in MB (Linux MemAvailable; macOS memorystatus_level % of hw.memsize), undef
# when unreadable (then the need_gb gate does not block: the run would otherwise never start).
sub mem_avail_mb {
    if ($OS eq 'linux') {
        my ($av) = slurp((test_env('RR_PROC') // '/proc') . "/meminfo") =~ /^MemAvailable:\s*(\d+)/m;
        return defined $av ? int($av / 1024) : undef;
    }
    my ($lvl) = sysctl_n('kern.memorystatus_level') =~ /^(\d+)/;
    my ($tot) = sysctl_n('hw.memsize') =~ /^(\d+)/;
    return defined $lvl && $tot ? int($tot / 1048576 * $lvl / 100) : undef;
}
# V8 sizes its default heap from RAM: ~2 GB on an 8 GB worker, so a full `tsc -p server` that passes on
# a 16 GB Mac (4 GB default) dies with "JavaScript heap out of memory" here. Give node 70% of RAM,
# capped at 6 GB (12 GB on a worker with 30 GB+: a full tsc hit the 6 GB cap on the 64 GB MacBook,
# 2026-11-11, and 4 heavy slots x 12 GB still fit) and never below 2 GB, unless the caller's
# NODE_OPTIONS already sets the heap size.
sub mem_total_mb {
    if ($OS eq 'linux') {
        my ($kb) = slurp((test_env('RR_PROC') // '/proc') . "/meminfo") =~ /^MemTotal:\s*(\d+)/m;
        return defined $kb ? $kb / 1024 : undef;
    }
    return sysctl_n('hw.memsize') =~ /^(\d+)/ ? $1 / 1048576 : undef;    # unrounded MB (ram_heavy_cap rounds)
}

sub node_heap {
    my ($env) = @_;
    my $opts = $env->{NODE_OPTIONS} // '';
    return if $opts =~ /--max-old-space-size/;
    my $tot = mem_total_mb() // return;
    my $mb = int($tot * 0.7);
    my $cap = $tot >= 30720 ? 12288 : 6144;
    $mb = $cap if $mb > $cap;
    $mb = 2048 if $mb < 2048;
    # a RAM cap (share level): one job's heap never takes more than 3/4 of it (at least 1 GB)
    if (defined(my $ram = ($caps // {})->{ram_mb})) {
        my $r = int($ram * 3 / 4);
        $r = 1024 if $r < 1024;
        $mb = $r if $mb > $r;
    }
    $env->{NODE_OPTIONS} = join ' ', grep { length } $opts, "--max-old-space-size=$mb";
}

# ----------------------------------------------------------------------------- cpu share
# vitest and jest start about one worker per logical CPU, so N jobs on one worker run ~N x threads
# workers (nickmbp: load 44 with 3 jobs), and the pool's overload hold-off then parks the worker.
# cores = the threads the share level lets the jobs use (share_caps: all of them without a switch); slots =
# the header's `slots` (fleet max_slots) as the level allows them, lowered by slots.cap and conc_max; the
# floor share = max(1, floor(cores / slots)) (every slot busy: medium on an 18-thread Mac = 4 x 2 = 9 of 18).
# A test job gets the threads free when it starts, split with the jobs here that have not started yet:
#   share = floor(min(cores - peers' shares, threads - load1) / (1 + peers not started)), within [floor, cores]
# Peers = the other held slots: each started job records the share it was given in slots/<i>.cpu (the floor
# when nothing was capped); a held slot without one is still preparing. Both terms: load1 lags a burst by a
# minute (nickmbp: load 44 with 3 jobs), the recorded shares do not; load1 sees the owner's own work and
# uncapped commands. An unreadable load1 = the floor share. So a lone job on an idle 20-thread worker gets
# 18-20, a burst of 3 splits the free threads evenly, and a job arriving after them gets the floor.
# Applied to the argv the runner spawns, never the header's: the laptop's cache key and shard split use
# the requested argv.
#   `vitest run ...`  -> --maxWorkers=<share> right after `run` (vitest 3-5; the CLI value still
#                        yields to fileParallelism:false / poolOptions limits in the config)
#   `jest ...`        -> --maxWorkers=<share> right after `jest`
#   `npm test` / `npm run <s>` whose script is ONE plain vitest command -> env VITEST_MAX_WORKERS
#                        (vitest 4+) + VITEST_MAX_THREADS / VITEST_MAX_FORKS (vitest 3)
# Never when the caller chose already (a worker/pool flag, one of those env vars), when a vitest/jest
# config in the cwd names a worker limit (the env vars override even fileParallelism:false, and a
# raised deliberate limit - sequential DB tests - is worse than oversubscribing), or when
# share >= threads (the tool's default already fits). Jest has no env knob: an npm script that
# runs jest stays uncapped.

sub logical_cpus {
    if ($OS eq 'linux') {
        my $n = () = slurp((test_env('RR_PROC') // '/proc') . "/cpuinfo") =~ /^processor\s*:/mg;
        return $n || undef;
    }
    my ($n) = sysctl_n('hw.logicalcpu') =~ /^(\d+)/;
    ($n) = sysctl_n('hw.ncpu') =~ /^(\d+)/ unless $n;
    $n || undef;
}

# -> {threads, floor, share} for this run (computed once, when its command is about to start), or undef
# when the thread count cannot be read
my $plan;
sub cpu_plan {
    return $plan if $plan;
    my $threads = logical_cpus() // return undef;
    my $c = $caps // caps_of(share_now());
    my $cores = $c->{cores} // $threads;
    my $n = $c->{slots} || 1;
    my $cap = min_defined(slots_cap(), conc_max());
    $n = $cap if defined $cap && $cap >= 1 && $cap < $n;
    my $floor = int($cores / $n) || 1;
    my $share = $floor;
    my $load = load1();
    if (defined $load && $load =~ /^\d+(?:\.\d+)?$/ && cpu_lock()) {
        my ($held, $waiting) = peer_shares($threads);
        my $free = min_defined($cores - $held, $threads - $load);
        # Peers seldom use all they were promised (nickmbp: 14 of 18 cores promised, 45 % idle): on a Mac, whose
        # load is a CPU sample, half of the idle cores are free too.
        if ($OS ne 'linux' && $held) { my $idle = $threads - mac_load1(1); $free = $idle / 2 if $idle / 2 > $free }
        $share = int($free / (1 + $waiting));
        $share = $floor if $share < $floor;
        $share = $cores if $share > $cores;
    }
    $plan = { threads => $threads, floor => $floor, share => $share };
}
# -> the per-job worker count, or undef when there is nothing to cap (the share is all the threads)
sub cpu_share {
    my $p = cpu_plan() // return undef;
    $p->{share} < $p->{threads} ? $p->{share} : undef;
}
# Plans are made one at a time, each held until its share is recorded (cpu_record): two jobs starting together
# would each see the other preparing, or not yet there, and both take the free threads. A previous holder's
# record read before take_slot removes it only stands in for a peer that plans after us and sees our record.
# Never waited for unbounded (tested code can hold the file): up to 2 s, then the floor share.
my $cpu_lock_fh;
sub cpu_lock {
    my $lf = "$ROOT/slots/.cpu_lock";
    unlink $lf if -l $lf;
    sysopen(my $fh, $lf, O_RDWR | O_CREAT | O_NOFOLLOW, 0600) or return 0;
    my $until = time + 2;
    until (flock($fh, LOCK_EX | LOCK_NB)) {
        return 0 unless $!{EWOULDBLOCK} || $!{EAGAIN};
        return 0 if time >= $until;
        sleep(0.05);
    }
    $cpu_lock_fh = $fh;
}
my $cpu_sized;    # fair_share sized this test job: capped at the share, or left at a default that fits it
# The other held slots (0 .. header slots - 1, ours left out): -> (sum of their recorded shares, each at most
# the threads; how many have none yet). A record is trusted only while its slot is held: take_slot removes a
# freed slot's old one before anything else.
sub peer_shares {
    my ($threads) = @_;
    my $dir = "$ROOT/slots";
    my ($mine) = ($who // '') =~ m{/(\d+)\.who$};
    my ($sum, $waiting) = (0, 0);
    for my $i (0 .. header_slots() - 1) {
        next if defined $mine && $i == $mine;
        next unless slot_held("$dir/$i");
        my ($t) = small_read("$dir/$i.cpu", 16);
        if ($t =~ /^(\d{1,4})\s*$/ && $1 >= 1) { $sum += $1 > $threads ? $threads : $1 }
        else { $waiting++ }
    }
    ($sum, $waiting);
}
# Record the threads this run's command was given (its share when fair_share sized it, else the floor share)
# for the jobs that start after it (peer_shares). Best effort: unwritable = they count us as not started.
sub cpu_record {
    my $p = cpu_plan() or return;
    return unless $who;
    my $f = $who =~ s/\.who$/.cpu/r;
    eval { write_file($f, ($cpu_sized ? $p->{share} : $p->{floor}) . "\n") };
    close $cpu_lock_fh if $cpu_lock_fh;
    undef $cpu_lock_fh;
}

# A flag (before any `--`) by which the caller picked the parallelism: vitest/jest worker counts,
# vitest pool / file parallelism / inspect / browser, jest -w / -i / --runInBand.
sub chose_workers {
    for (@_) {
        last if $_ eq '--';
        return 1 if $_ eq '-w' || $_ eq '-i' || /^-w\d/;
        next unless /^--/;
        (my $n = lc((split /=/, $_, 2)[0])) =~ s/-//g;
        return 1 if $n =~ /^(?:maxworkers|minworkers|(?:no)?fileparallelism|pool|runinband|inspect|inspectbrk)$/
            || $n =~ /^(?:pooloptions|browser)/;
    }
    0;
}

# A config file's text (regular files only: a planted fifo/device must not hang the runner);
# undef = unreadable or too big to be a config.
sub small_text {
    my ($p) = @_;
    return undef unless -f $p && (-s _ // 0) < 1_000_000;
    open(my $fh, '<', $p) or return undef;
    local $/;
    <$fh> // '';
}

# Does a config the tool will load name a worker limit? (vitest/vite config or workspace in the cwd,
# or --root/--dir, plus --config; jest.config.* or package.json "jest"). Unreadable or a vitest
# workspace file = yes (no cap).
sub config_limits {
    my ($cwd, $tool, @args) = @_;
    my @files;
    my @dirs = ($cwd);
    for my $i (0 .. $#args) {
        last if $args[$i] eq '--';
        my ($n, $eq, $v) = $args[$i] =~ /^(--?[\w-]+)(=?)(.*)$/s or next;
        $v = $args[$i + 1] // '' unless $eq;
        my $p = $v =~ m{^/} ? $v : "$cwd/$v";
        if ($n eq '--config' || $n eq '-c') { push @files, $p }
        elsif ($tool eq 'vitest' && ($n eq '--root' || $n eq '--dir' || $n eq '-r')) { push @dirs, $p }
    }
    my $re = $tool eq 'jest' ? qr/^jest\.config\.[cm]?[jt]s(?:on)?$/
                             : qr/^(?:vitest|vite)\.(?:config|workspace)(?:\.[\w-]+)?\.[cm]?[jt]s(?:on)?$/;
    for my $d (@dirs) {
        opendir(my $dh, $d) or next;
        push @files, map { "$d/$_" } grep { $_ =~ $re } readdir $dh;
    }
    for my $f (@files) {
        return 1 if $f =~ m{(?:^|/)vitest\.workspace\.[^/]*$};    # each project's config may set its own
        my $t = small_text($f);
        return 1 if !defined $t || $t =~ $LIMIT_RE;
    }
    if ($tool eq 'jest' && -e "$cwd/package.json") {
        my $pj = eval { JSON::PP->new->decode(small_text("$cwd/package.json") // '') };
        return 1 if ref $pj ne 'HASH';
        return 1 if defined $pj->{jest} && (ref $pj->{jest} ne 'HASH' || JSON::PP->new->encode($pj->{jest}) =~ $LIMIT_RE);
    }
    0;
}

# `npm [-s] test|t|tst [-- args]` / `npm [-s] run|run-script <name> [-- args]` whose package.json
# script is one plain vitest command (optional VAR=value prefixes, optional npx, no shell operators)
# -> (vitest args from the script, args after --). Anything else (npm flags such as --prefix / -w,
# chained or wrapped scripts) -> () : the cwd or the command is not what we can see.
sub npm_vitest {
    my ($cwd, @a) = @_;
    shift @a while @a && $a[0] =~ /^(?:-s|--silent|-q|--quiet)$/;
    my $sub = shift @a // return;
    my $name = $sub =~ /^(?:test|t|tst)$/ ? 'test' : $sub =~ /^(?:run|run-script)$/ ? shift @a : undef;
    return unless defined $name && $name !~ /^-/;
    return if @a && $a[0] ne '--';
    shift @a;
    my $pj = eval { JSON::PP->new->decode(small_text("$cwd/package.json") // '') };
    my $s = ref $pj eq 'HASH' && ref $pj->{scripts} eq 'HASH' ? $pj->{scripts}{$name} : undef;
    return unless defined $s && !ref $s;
    return unless $s =~ /^\s*(?:[A-Za-z_]\w*=(?:"[^"]*"|'[^']*'|[^\s"';&|<>`\$]*)\s+)*(?:npx\s+)?vitest((?:\s+[^\s;&|<>`\$()"']+)*)\s*$/;
    return ([ split ' ', $1 ], \@a);
}

# -> the argv to spawn (a new array; $argv is the header's and stays as requested); may set $env vars.
sub fair_share {
    my ($argv, $env, $cwd) = @_;
    return $argv if grep { defined $env->{$_} } @VITEST_ENV;
    cpu_plan() // return $argv;
    my $share = cpu_share();    # undef: the tool's default already fits the share
    my @a = @$argv;
    my ($end) = grep { $a[$_] eq '--' } 0 .. $#a;
    $end //= scalar @a;
    my ($v) = grep { $a[$_] =~ m{(?:^|/)vitest$} && ($a[$_ + 1] // '') eq 'run' } 0 .. $end - 2;
    if (defined $v) {
        my @rest = @a[$v + 2 .. $#a];
        return $argv if chose_workers(@rest) || config_limits($cwd, 'vitest', @rest);
        $cpu_sized = 1;
        return $argv unless defined $share;
        $cpu_note = "cpu_share=$share --maxWorkers";
        return [ @a[0 .. $v + 1], "--maxWorkers=$share", @rest ];
    }
    my ($j) = grep { $a[$_] =~ m{(?:^|/)jest(?:\.js)?$} } 0 .. $end - 1;
    if (defined $j) {
        my @rest = @a[$j + 1 .. $#a];
        return $argv if chose_workers(@rest) || config_limits($cwd, 'jest', @rest);
        $cpu_sized = 1;
        return $argv unless defined $share;
        $cpu_note = "cpu_share=$share --maxWorkers";
        return [ @a[0 .. $j], "--maxWorkers=$share", @rest ];
    }
    if ($a[0] =~ m{(?:^|/)npm$}) {
        my ($script, $extra) = npm_vitest($cwd, @a[1 .. $#a]) or return $argv;
        return $argv if chose_workers(@$script) || chose_workers(@$extra)
            || config_limits($cwd, 'vitest', @$script, @$extra);
        $cpu_sized = 1;
        return $argv unless defined $share;
        $env->{$_} = $share for @VITEST_ENV;
        $cpu_note = "cpu_share=$share env";
    }
    $argv;
}

sub need_mb { int(($h{need_gb} // 0) * 1024) }
# The memory gate before a slot: the job's need_gb must be available, and with a RAM cap (share level) the
# jobs already here plus this one must fit under it (share_used_mb: this user's processes). Unreadable = go.
sub mem_ok {
    my $need = need_mb();
    if (defined(my $cap = ($caps // {})->{ram_mb})) {
        my $used = share_used_mb();
        return 0 if defined $used && $used + $need > $cap;
    }
    return 1 unless $need;
    my $mb = mem_avail_mb();
    return !defined $mb || $mb >= $need;
}
# rd-tune's live cap on concurrent runs ($ROOT/slots.cap: a number); undef = no cap file.
sub slots_cap { slots_cap_read("$ROOT/slots.cap") }    # (the share-spec block: same rule as the probe)
# The owner's share switch (the share-spec block: format, presets, caps, memory guard). RR_SHARE_FILE, else
# /Users/Shared/rdocker/share on macOS (the owner writes it with `rdocker-share`), else $ROOT/share. No
# file = everything (a worker without one behaves exactly as before). Read live, so a level change counts
# for the next job and for a job still waiting for its slot. Same rule as rd_pool's PROBE.
sub share_file { $ENV{RR_SHARE_FILE} || ($OS eq 'darwin' ? '/Users/Shared/rdocker/share' : "$ROOT/share") }
sub share_now { share_spec(share_read(share_file())) }
sub share_level { share_now()->{level} }
sub header_slots { $h{slots} && $h{slots} =~ /^\d+$/ ? $h{slots} : 1 }
sub caps_of {
    my $c = share_caps($_[0], header_slots(), $h{heavy_slots}, logical_cpus(), mem_total_mb(), $h{need_gb}, $h{mem_gb});
    $c->{heavy} = heavy_beside_browsers($c->{heavy}, browsers_open(test_env('RR_BROWSER_RUN')));
    $c;
}
sub share_off {
    status('UNAVAIL share=off');
    fail("this worker's owner has turned sharing off; not taking new jobs", 73);
}
# slots.cap 0 (rd-doctor's drain, rd-tune, or an unreadable file: fail closed): the worker stays closed until its
# doctor reopens it, which is no short full spell, so it refuses like share off and the client moves on at once.
sub drained {
    status('UNAVAIL drained');
    fail("this worker is drained by its doctor (slots.cap 0); not taking new jobs", 73);
}
# The memory guard said no (share_guard): refused like share off, so the client moves on at once.
sub share_paused {
    my ($why) = @_;
    status('UNAVAIL memory');
    fail("this Mac's owner needs its memory now (" . ($why eq 'pressure' ? 'macOS memory pressure is up'
        : 'free memory would drop under the floor') . "); not taking new jobs", 73);
}

# How many browsers agents hold open here by hand (scripts/devtools/laptop-browser: one server.sock each).
sub browsers_open {
    my ($run) = @_;
    my @s = glob(defined $run ? "$run/chrome-devtools-mcp-*/server.sock"
        : "/run/user/$</chrome-devtools-mcp-*/server.sock /tmp/chrome-devtools-mcp-*-$</server.sock");    # Linux, Mac
    scalar grep { -e } @s;
}
# Few machines run browser jobs, every other job has the whole pool: a waiting browser job takes the next free slot
# before the others (waiters_ahead), as long as browser jobs hold less than half of this machine's $n slots.
sub browser_first {
    my ($root, $n, $held) = @_;
    my $k = grep { m{/(\d+)\.own$} && $held->("$root/slots/$1") && (small_read($_, 65536))[0] =~ /\tkind=browser\t/ }
        glob("$root/slots/*.own");
    2 * $k < $n;
}
sub browser_waits { (small_read($_[0], 64))[0] =~ /^\S+ browser\b/ ? 1 : 0 }
# A waiter's place in the line from its wait file, lowest first: when it asked, or with header short_first its
# expected seconds less 0.3 s for every second it has waited (as a sum that does not change while it waits). Every
# long job counts as WAIT_LONG_S, so the short jobs that pass it are limited to those of the next WAIT_LONG_S / 0.3.
use constant { WAIT_LONG_S => 1800, WAIT_UNKNOWN_S => 120 };    # unknown: a client from before the guess
sub wait_key {
    my ($f, $short) = @_;
    my ($t, $g) = (small_read($f, 64))[0] =~ /^(\d+(?:\.\d+)?)(?:.* guess=(\d+(?:\.\d+)?))?/ or return undef;
    return $t + 0 unless $short;
    $g //= WAIT_UNKNOWN_S;
    ($g < WAIT_LONG_S ? $g : WAIT_LONG_S) + 0.3 * $t;
}
# While one is open it has the memory of one heavy job; the last heavy slot stays.
sub heavy_beside_browsers {
    my ($heavy, $browsers) = @_;
    defined $heavy && $heavy > 1 && $browsers ? $heavy - 1 : $heavy;
}
# Header filler: other work on the browser machine (rd_pool.is_filler). It never waits there: any run that holds
# a slot or waits, or an agent's open browser, refuses it.
sub filler_gate {
    my ($dir) = @_;
    return unless $h{filler};
    my $used = browsers_open(test_env('RR_BROWSER_RUN'));
    if (opendir(my $dh, $dir)) { $used += grep { /^\d+$/ && slot_held("$dir/$_") } readdir $dh }
    if (opendir(my $dh, "$ROOT/wait")) { $used += grep { /^\d+$/ && $_ != $$ && kill(0, $_) } readdir $dh }
    return unless $used;
    status('UNAVAIL browser');
    fail("this machine is being used for browser work; it takes other jobs only while it is not", 73);
}

# A heavy job (cls=heavy with heavy_slots in the header) also holds one heavy-<i> flock.
sub take_heavy {
    my ($dir) = @_;
    return 1 unless ($h{cls} // '') eq 'heavy' && defined $h{heavy_slots};
    for my $i (0 .. $h{heavy_slots} - 1) {
        my $fh = open_nofollow("$dir/heavy-$i", O_RDWR);
        if (flock($fh, LOCK_EX | LOCK_NB)) { $heavy_fh = $fh; return 1 }
        close $fh;
    }
    0;
}

# Who asked for this run (header "owner"): only plain characters survive, so the fields can go
# into a status line, a tab-separated file and our process title as they are.
sub clean_field {
    my ($v, $n) = @_;
    return undef if !defined $v || ref $v;
    $v =~ s{[^A-Za-z0-9 ._:@/+-]}{}g;
    $v =~ s/^\s+|\s+$//g;
    $v = substr($v, 0, $n);
    length $v ? $v : undef;
}
sub set_owner {
    my $o = ref $h{owner} eq 'HASH' ? $h{owner} : {};
    ($owner_id, $owner_name) = (clean_field($o->{id}, 64), clean_field($o->{name}, 48));
    $h{owner_client} = clean_field($o->{client}, 48);
    (my $w = $owner_name // '') =~ tr/ /_/;
    $0 = join ' ', 'rrun-runner', ($owner_id ? "owner=$owner_id" : ()), ($w ne '' ? "window=$w" : ()),
        ($h{owner_client} ? "from=$h{owner_client}" : ());
}

# Runs waiting for a slot register as $ROOT/wait/<pid> ("<epoch>[ browser][ guess=<s>] repo=<repo_slug>"), so a waiter
# can say how many wait ahead of it, and rd-tune keeps the git store the run was pushed to.
# Best effort: a planted symlink or an unwritable dir just means "ahead=0".
# The epoch is when the run first asked the pool for a slot, not when it reached this worker (header
# queued_s): a run a Mover brought here, or one another worker refused, keeps its place.
# A dev push's job (header priority) also holds its file locked while it waits and adds what others must not
# take meanwhile: "all", "heavy" (only the heavy slot is in its way) or "-".
my ($pushfh, $joined);
sub is_browser { ($h{cls} // '') eq 'browser' }
sub join_waiters {
    my $d = "$ROOT/wait";
    return '' if -l $d;
    mkdir $d, 0700 unless -d $d;
    my $f = "$d/$$";
    $joined = sprintf '%.3f', time - ($h{queued_s} // 0);
    if (!eval { write_file($f, $joined . (is_browser() ? ' browser' : '')
            . (!$h{priority} && ($h{guess} // '') =~ m{^([\d.]+)/} ? " guess=$1" : '') . " repo=$h{repo_slug}\n"); 1 }) {
        my $why = $@;
        unlink $f;
        die $why if $lost || $owner_stop;    # a signal to the runner, not a failed write
        return '';
    }
    if ($h{priority}) {
        my $fh;
        $pushfh = $fh if sysopen($fh, $f, O_RDWR | O_NOFOLLOW) && flock($fh, LOCK_EX | LOCK_NB);
    }
    $f;
}
sub leave_waiters { unlink $waitf if $waitf; $waitf = ''; close $pushfh if $pushfh; undef $pushfh }
sub push_says {
    my ($word) = @_;
    return unless $pushfh;
    sysseek $pushfh, 0, 0;
    syswrite $pushfh, sprintf("%s %-5s repo=%s\n", $joined, $word, $h{repo_slug});
}
# -> what a waiting dev push asks of the other runs here: 'all', 'heavy' or ''. Only a live one counts: its
# lock dies with it.
sub push_yield {
    my $d = "$ROOT/wait";
    my $want = '';
    return $want if -l $d || !opendir(my $dh, $d);
    for my $f (grep { /^\d+$/ } readdir $dh) {
        my ($word) = (small_read("$d/$f", 64))[0] =~ /^\S+ (all|heavy)/ or next;
        next unless slot_held("$d/$f");
        return 'all' if $word eq 'all';
        $want = 'heavy';
    }
    $want;
}
sub waiters_ahead {
    return 0 if !$waitf || $h{priority};    # a push job goes before every other waiter
    my $mine = wait_key($waitf, $h{short_first}) // return 0;
    opendir(my $dh, "$ROOT/wait") or return 0;
    my $first = browser_first($ROOT, header_slots(), \&slot_held);
    my $n = 0;
    for my $f (readdir $dh) {
        next unless $f =~ /^(\d+)$/ && $1 != $$;
        my $pid = $1;
        if (!kill(0, $pid)) { unlink "$ROOT/wait/$f"; next }    # its run is gone
        if ($first && (my $b = browser_waits("$ROOT/wait/$f")) != is_browser()) { $n += $b; next }
        my $t = wait_key("$ROOT/wait/$f", $h{short_first});
        $n++ if defined $t && ($t < $mine || ($t == $mine && $pid < $$));
    }
    $n;
}
# "WAIT holder=<slug> age=<s> busy=<k> slots=<n> ahead=<a> [gate=heavy|mem|push] [howner=<who>]": the
# longest-running holder of the slots we just found locked (its .who; the one expected to finish
# first), how many slots are held and how many runs wait before us.
sub wait_line {
    my ($dir, $n, $gate, $held) = @_;
    my $old;
    for my $i (@$held) {
        my ($slug, $t) = split ' ', (small_read("$dir/$i.who", 4096))[0];
        next unless ($t // '') =~ /^\d+$/ && $t <= time;
        $old = [$i, $slug, $t] if !$old || $t < $old->[2];
    }
    my $line = sprintf 'WAIT holder=%s age=%d busy=%d slots=%d ahead=%d',
        $old ? $old->[1] // '?' : '?', $old ? time - $old->[2] : 0, scalar @$held, $n, waiters_ahead();
    $line .= " gate=$gate" if $gate;
    if ($old) {
        my %f = map { /^([a-z]+)=(.*)$/ ? ($1 => $2) : () } split /\t/, ((small_read("$dir/$old->[0].own", 65536))[0] =~ /^([^\n]*)/)[0] // '';
        (my $hw = $f{name} || $f{id} || '') =~ s/[^A-Za-z0-9._:@\/+-]/_/g;
        $line .= " howner=$hw" if $hw ne '';
    }
    $line;
}

# <i>.who ("<slug> <start> <pid> <wt12>") and <i>.own (who asked, for `rrun --jobs` / the probe; a
# separate file: .who keeps its 4 fields). The pid is the slot holder's: rewritten by a keeper, which
# holds the slot from GO on (the runner it forked from becomes a follower that a lost link ends; the
# janitor, rd-doctor and the probe all trust a held slot's .who / .own only while that pid lives).
my $slot_t;
sub write_slot_files {
    write_file($who, "$h{repo_slug} $slot_t $$ $h{wt12}\n");
    $own = $who =~ s/\.who$/.own/r;
    eval { write_file($own, join("\t", "id=" . ($owner_id // '?'), "name=" . ($owner_name // ''),
        "client=" . ($h{owner_client} // ''), "start=$slot_t", "pid=$$",
        # label: rd-doctor's orphan-container rule keeps this run's containers while the slot is held
        # (before 2026-11-13 it was missing and the doctor's shim fallback never matched: live run DBs
        # were removed at ~2 min)
        "label=$label", (is_browser() ? 'kind=browser' : ()),    # browser_first counts these
        # timeout_s: the command's hard cap (whole seconds, rounded up; 0 = none), only when the client
        # sent one: rd-doctor reads 0 as "no limit", so an old client's missing cap must stay missing
        # (the doctor then uses its class limit, the dashboard its 95 min fallback).
        timeout_field(), "cmd=" . redact_argv()) . "\n") };
}
# Runs a step that only records: its error never reaches the run, the runner's own signals (fail and the handlers
# die with a hash) do.
sub record_only {
    my ($step) = @_;
    eval { $step->() };
    die $@ if ref $@ eq 'HASH';
}
# <i>.started ("<run label> <epoch>"), when the command was spawned: rd-fitlog.py sizes no run without it. A file of
# its own, so .own is never rewritten under rd-doctor; one left by an earlier holder has another label.
sub mark_started {
    record_only(sub {
        my $f = $who =~ s/\.who$/.started/r;
        unlink "$f.tmp";
        sysopen(my $fh, "$f.tmp", O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0600) or return;
        print {$fh} $label, ' ', int(time), "\n";
        close $fh and rename "$f.tmp", $f;
    });
}
sub timeout_field {
    my $t = num_or($h{timeout_s}, undef);
    defined $t ? 'timeout_s=' . (int($t) + ($t > int($t) ? 1 : 0)) : ();
}

# The slots, heavy slots and RAM cap the share level allows now (re-read on every pass of the slot wait:
# a level change counts at once), the memory guard first. Sets $caps; -> (slots, base slots, whether
# slots.cap or conc_max lowered the slots).
sub share_gate {
    my $sp = share_now();
    share_off() if $sp->{level} eq 'off';    # also switched off while we waited: move on now
    my $sc = slots_cap();
    drained() if defined $sc && $sc == 0;    # likewise drained while we waited
    if (my $why = share_guard($OS, need_mb())) { share_paused($why) }
    my $fleet_heavy = $h{heavy_slots};
    $caps = caps_of($sp);
    $h{heavy_slots} = $caps->{heavy} if defined $h{heavy_slots};
    # a heavy job where no heavy slot can exist - fleet heavy_slots 0, the machine's RAM (ram_heavy_cap) or the
    # share level's RAM cap: refused now, never a wait to the deadline (the probe reports heavy_cap 0, so a
    # probed plan never sends one here)
    if (($h{cls} // '') eq 'heavy' && defined $h{heavy_slots} && $h{heavy_slots} == 0) {
        my $tot = mem_total_mb();
        my $per = ($h{need_gb} // 0) > heavy_job_gb ? $h{need_gb} : heavy_job_gb;
        my ($tag, $why) = $fleet_heavy == 0 ? ('heavy-slots', "this worker's fleet heavy_slots is 0")
            : ram_heavy_cap($fleet_heavy, $tot, $h{need_gb}, $h{mem_gb}) == 0
            ? ('ram-total', sprintf("this worker has %s of RAM: a heavy job needs %s GB on top of %d GB kept back",
                $tot ? sprintf("%d MB", $tot) : defined $h{mem_gb} ? "$h{mem_gb} GB (fleet mem_gb)" : "an unknown amount",
                $per, heavy_reserve_gb))
            : ('ram-cap', "this Mac's share level caps the jobs' memory under 6 GB");
        status("UNAVAIL $tag");
        fail("$why: no heavy job here", 73);
    }
    my $n = $caps->{slots};
    my $lim = min_defined(slots_cap(), conc_max());
    my $capped = defined $lim && $lim < $n;
    $n = $lim if $capped;
    my $base = defined $h{slots_base} && $h{slots_base} =~ /^\d+$/ && $h{slots_base} >= 1
        && $h{slots_base} < $n ? $h{slots_base} : $n;
    ($n, $base, $capped);
}
# The header's conc_max (a positive whole number), else undef.
sub conc_max { my $c = $h{conc_max}; defined $c && $c =~ /^\d{1,4}$/ && $c >= 1 ? $c + 0 : undef }
sub min_defined { my ($m) = sort { $a <=> $b } grep { defined } @_; $m }

# Spare slots grow one at a time (2026-11-25). load1 lags a burst by about a minute, so every run arriving
# at once saw room and took a spare slot (nickmbp ran 8 jobs at load 31.8 on 18 threads). A spare index
# (>= base) is only taken under the worker-wide flock slots/.spare_lock; slots/.spare_last (spare_stamp)
# holds the busy count after the last GROWTH and its time. Inside spare_gap_s of it (header; rr_spare_gap_s,
# 60; 0 = off, the old behaviour) a spare admission may only REFILL up to that count, and a refill never
# stamps (steady turnover never moves the gap); a GROWTH waits for the gap to pass. Once it has passed (or
# with no readable stamp) the refill credit has expired too: the next spare admission is a growth - let in,
# and it stamps (now, its busy count). Busy = held slot locks 0..n-1, the probe's slots_busy (rd_pool's
# open_slots applies the same rule to the probe's spare_age_s / spare_busy). Base slots never take the lock.
# -> undef (no spare admission now) or {fh => the spare lock (none when off / unopenable: no gap),
# grow => the busy count to stamp once the slot is ours}.
sub slot_held { my $fh; sysopen($fh, $_[0], O_RDONLY | O_NOFOLLOW | O_NONBLOCK) && -f $fh or return 0; !flock($fh, LOCK_SH | LOCK_NB) }
sub spare_gate {
    my ($dir, $n, $deadline) = @_;
    my $gap = num_or($h{spare_gap_s}, 60);
    return {} unless $gap > 0;
    my $lf = "$dir/.spare_lock";
    unlink $lf if -l $lf;
    sysopen(my $sl, $lf, O_RDWR | O_CREAT | O_NOFOLLOW, 0600) or return {};    # fail safe: no gap
    # never waited for unbounded (tested code can hold it): one try at once, then retries for up to 2 s, never
    # past the queue deadline (checked before each retry; no sleep outlasts it); still busy = no spare slot
    # this pass (the wait goes on, and ends at its deadline)
    my $until = time + 2 < $deadline ? time + 2 : $deadline;
    until (flock($sl, LOCK_EX | LOCK_NB)) {
        return {} unless $!{EWOULDBLOCK} || $!{EAGAIN};    # cannot lock it at all (a FIFO): no gap
        my $left = $until - time;
        return undef if $left <= 0;
        sleep($left < 0.05 ? $left : 0.05);
    }
    if (time >= $deadline) { close $sl; return undef }    # got it only at/after the deadline: no admission
    my ($age, $mark) = spare_stamp("$dir/.spare_last");
    my $after = 1 + grep { slot_held("$dir/$_") } 0 .. $n - 1;
    return $after <= $mark ? { fh => $sl, mark => $mark } : undef if defined $age && $age < $gap;
    return { fh => $sl, grow => $after };
}
# Once the spare slot is ours (spare lock still held): recount. A base admission (never under the spare lock)
# may have landed since spare_gate counted: a refill that now exceeds the stamped count would be a growth -
# -> 0 (give the slot back and wait); a growth stamps the real count. -> 1 when the admission stands.
sub spare_recheck {
    my ($dir, $n, $sg) = @_;
    my $busy = grep { slot_held("$dir/$_") } 0 .. $n - 1;    # ours included (its flock is another open)
    return 0 if defined $sg->{mark} && $busy > $sg->{mark};
    $sg->{grow} = $busy if $sg->{grow};
    1;
}
sub spare_done {
    my ($dir, $sg) = @_;
    eval { write_file("$dir/.spare_last", "$sg->{grow}\n") } if $sg->{grow};    # unwritable: no gap next time
    close $sg->{fh} if $sg->{fh};
    delete $sg->{fh};
}

# True when a waiting dev push comes before this run.
sub behind_push {
    return 0 if $h{priority};
    my $yield = push_yield();
    $yield eq 'all' || ($yield eq 'heavy' && ($h{cls} // '') eq 'heavy');
}

# What a waiting push asks the others to leave (push_yield reads it), said BEFORE each of its tries and from
# the held locks alone: a slot that frees after this look is already held back for it. "-": nothing runs here
# whose end would help. "heavy": every heavy lock is held, so only heavy jobs are held back (lighter ones use
# the free slots, and the push may then wait for one of them to end).
sub push_publish {
    my ($dir, $n) = @_;
    return push_says('-') unless grep { slot_held("$dir/$_") } 0 .. $n - 1;
    my $heavy_full = ($h{cls} // '') eq 'heavy' && defined $h{heavy_slots}
        && !grep { !slot_held("$dir/heavy-$_") } 0 .. $h{heavy_slots} - 1;
    push_says($heavy_full ? 'heavy' : 'all');
}

# Shadow of admission by measured use: what fit_check would have said, written to log/fit-shadow.jsonl at each
# admission and at most every 15 s of a wait, and used by nothing. rd_fit.py shadow_summary reads it.
sub FIT_MAX_BYTES () { 65536 }    # rd-fitlog.py MAX_FIT_BYTES
sub FIT_MAX_AGE_S () { 90 }
sub FIT_SHADOW_EVERY_S () { 15 }

# rd-fitlog.py command_key builds the same text from slots/<i>.who and .own (whose cmd is redact_argv's).
sub fit_key {
    my ($slug, $cmd) = @_;
    (my $k = "$slug $cmd") =~ s/[^\x20-\x7e]+/?/g;
    $k =~ s/(^| )--shard[= ][^ ]+/$1--shard/g;
    $k =~ s/ +\z//;
    $k;
}
# rd_fit.py blockers: why $new [MB, cores] does not fit beside @$running ([size MB, size cores, MB now, cores
# now]) on $r {free_mb, busy, cores, io}; an empty list = it fits. test_fit.py holds both to one table of cases.
sub fit_check {
    my ($r, $running, $new) = @_;
    my ($in_use, $cores, $growth) = (0, 0, 0);
    for (@$running) {
        my ($size_mb, $size_cores, $mb, $now) = @$_;
        $in_use += $now;
        $cores += $size_cores > $now ? $size_cores : $now;
        $growth += $size_mb - $mb if $size_mb > $mb;
    }
    my $outside = ($r->{busy} // 0) - $in_use;
    $outside = 0 if $outside < 0;
    my @why;
    push @why, 'cpu' if $outside + $cores + $new->[1] > $r->{cores} * 1.1;
    push @why, 'memory' if $r->{free_mb} - $growth - $new->[0] < 4096;
    push @why, 'disk' if ($r->{io} // 0) > 40;
    @why;
}
sub fit_pair {
    my ($v) = @_;
    return undef unless ref $v eq 'ARRAY' && @$v == 2;
    my @n = map { num_or($_, undef) } @$v;
    defined $n[0] && defined $n[1] ? \@n : undef;
}
# state/fit.json (rd-fitlog.py), or undef when it is missing, unsafe, too big, malformed or too old.
sub fit_read {
    my ($text) = small_read("$ROOT/state/fit.json", FIT_MAX_BYTES + 1);
    return undef if $text eq '' || length $text > FIT_MAX_BYTES;
    my $f = eval { JSON::PP->new->utf8->max_depth(8)->decode($text) };
    die $@ if ref $@ eq 'HASH';    # a signal, not bad JSON (fit_shadow)
    return undef unless ref $f eq 'HASH' && ref $f->{jobs} eq 'HASH' && ref $f->{sizes} eq 'HASH'
        && defined num_or($f->{t}, undef) && num_or($f->{cores}, 0) && fit_pair($f->{typical});
    my $age = time - $f->{t};
    $age >= 0 && $age <= FIT_MAX_AGE_S ? $f : undef;
}
# The other runs that hold a slot now: [run label, fit_key]. From the .own files, not the locks: a look at a free
# slot's lock could cost another runner its try.
sub fit_running {
    opendir(my $dh, "$ROOT/slots") or return;
    my (@slots, @jobs);
    while (@slots < 64 && defined(my $f = readdir $dh)) { push @slots, $1 if $f =~ /^(\d{1,4})\.own\z/ }
    for my $i (@slots) {
        my %own = map { /^([a-z_]+)=(.*)$/s ? ($1 => $2) : () }
            split /\t/, (small_read("$ROOT/slots/$i.own", 8192))[0] =~ s/\n+\z//r;
        next unless ($own{pid} // '') =~ /^[1-9]\d{0,9}\z/ && defined $own{start} && defined $own{label} && defined $own{cmd};
        next if $own{label} eq $label || !(kill(0, $own{pid}) || $!{EPERM});
        my ($slug, $start) = split ' ', (small_read("$ROOT/slots/$i.who", 4096))[0];
        push @jobs, [$own{label}, fit_key(defined $start && $start eq $own{start} ? $slug : '', $own{cmd})];
    }
    @jobs;
}
sub fit_verdict {
    my $f = fit_read() or return (fit => 'no-data');
    my $linux = $OS eq 'linux';    # a Mac's readings need a subprocess: there the sample's have to do
    my ($free, $live) = (num_or($f->{free_mb}, undef), $linux ? mem_avail_mb() : undef);
    return (fit => 'no-data') if !defined $free || ($linux && !defined $live);
    my $typical = fit_pair($f->{typical});
    my ($busy, %held, @running) = (num_or($f->{busy}, 0));
    for (fit_running()) {
        my ($run, $key) = @$_;
        $held{$run} = 1;
        push @running, [@{ fit_pair($f->{sizes}{$key}) // $typical }, @{ fit_pair($f->{jobs}{$run}) // [0, 0] }];
    }
    # what a sampled job that ended since used is free again
    for my $run (grep { !$held{$_} } keys %{ $f->{jobs} }) {
        my ($mb, $cores) = @{ fit_pair($f->{jobs}{$run}) // [0, 0] };
        $busy -= $cores;
        $free += $mb;
    }
    # what each job uses now is as old as the sample: memory freed since then is not room
    $free = $live if defined $live && $live < $free;
    my $size = fit_pair($f->{sizes}{fit_key($h{repo_slug}, redact_argv())});
    my $known = defined $size;
    $size //= [need_mb() > $typical->[0] ? need_mb() : $typical->[0], $typical->[1]];
    my $io;
    ($io) = slurp((test_env('RR_PROC') // '/proc') . '/pressure/io') =~ /^some avg10=([\d.]+)/ if $linux;
    my @why = fit_check({ free_mb => $free, busy => $busy, cores => $f->{cores}, io => num_or($io, 0) }, \@running, $size);
    (fit => \@why, known => $known ? JSON::PP::true : JSON::PP::false, mb => $size->[0] + 0, cores => $size->[1] + 0);
}
my $fit_shadow_at;
sub fit_shadow {
    my ($event) = @_;
    record_only(sub {
        return if $event eq 'waiting' && defined $fit_shadow_at && time - $fit_shadow_at < FIT_SHADOW_EVERY_S;
        $fit_shadow_at = time;
        my $line = JSON::PP->new->canonical->encode({ t => int(time), run => $label, event => $event,
            wgate => $wgate // '-', fit_verdict() });
        my $fh = log_open('fit-shadow.jsonl') or return;
        syswrite $fh, "$line\n";
        close $fh;
    });
}

# In line (wait_key): a run that finds a free slot while others are ahead leaves it for a moment, longer the more
# are ahead, then takes it if it is still free (they may be waiting for a heavy slot or memory).
use constant OFFER_MAX_S => 4;
sub take_slot {
    my $dir = mk("$ROOT/slots");
    my $heavy0 = $h{heavy_slots};    # the fleet's ceiling: each pass caps it by RAM and scales it afresh
    share_gate();
    $t_wait0 = time;
    my $deadline = time + 60 * ($h{wait_min} // 30);
    my $every = num_or($h{wait_every}, 60) || 60;
    my ($said, @held, $offered);
    $waitf //= join_waiters() unless $h{priority} || $h{filler};
    while (1) {
        filler_gate($dir);
        $h{heavy_slots} = $heavy0;
        my ($n, $base, $capped) = share_gate();
        my $spare = $base < $n && spare_room();
        if ($h{priority}) { $waitf //= join_waiters(); push_publish($dir, $n) }
        my $behind = behind_push();
        my $heavy_ok = !$behind && take_heavy($dir);
        my $gate = $heavy_ok && mem_ok();
        if (!$gate && $heavy_fh) { close $heavy_fh; undef $heavy_fh }
        my @try = $gate ? (0 .. ($h{filler} ? 1 : $spare ? $n : $base) - 1) : ();    # one filler at most: slot 0
        @held = () if @try;
        @held = grep { slot_held("$dir/$_") } 0 .. $n - 1 if $behind;
        # seconds a free slot is left to the runs that came before this one, counted before any slot is locked
        my $ahead = @try && !$offered && $deadline - time > 2 * OFFER_MAX_S ? waiters_ahead() : 0;
        my $offer = $ahead ? 1 + $ahead / 2 : 0;
        $offer = OFFER_MAX_S if $offer > OFFER_MAX_S;
        my $offering = 0;
        my ($sg, $gapped);    # spare_gate's answer, once this pass reaches the spare indexes (held over all of them)
        for my $i (@try) {
            if ($i >= $base && !$sg) {
                $sg = spare_gate($dir, $n, $deadline);
                if (!$sg) {    # inside the growth gap with no refill left: no spare slot this pass
                    push @held, grep { slot_held("$dir/$_") } $i .. $n - 1;
                    $gapped = 1;
                    last;
                }
            }
            # flock(2) == the lock `/usr/bin/lockf -k` takes; it dies with this process (even -9).
            my $fh = open_nofollow("$dir/$i", O_RDWR);
            my $got = flock($fh, LOCK_EX | LOCK_NB);
            if ($got && behind_push()) {    # a push began to wait after our check: this slot is its
                close $fh;
                last;
            }
            if ($got && $offer) {
                close $fh;
                $offering = 1;
                last;
            }
            if ($got && $sg && !spare_recheck($dir, $n, $sg)) {    # over the refill limit after all
                close $fh;                                         # give it back: no spare slot this pass
                push @held, grep { slot_held("$dir/$_") } $i .. $n - 1;
                $gapped = 1;
                last;
            }
            if ($got) {
                spare_done($dir, $sg) if $sg;    # a growth stamps, then the spare lock goes
                # Before anything else: bump the lock's mtime, then rewrite .who (with our pid).
                # The janitor trusts a held slot's .who only when it is not older than the lock
                # and its pid is alive, so a stale .who left by a run killed -9 never names the
                # wrong repo in the moment between our flock and this rewrite. The 4th field
                # names our mirror (<repo_slug>-<wt12>): the janitor's disk-pressure eviction then
                # spares that mirror only, not every mirror of the repo (format: rd_janitor ~/rr).
                utime(undef, undef, $fh);
                unlink "$dir/$i.cpu";    # the last holder's share (peer_shares): not ours
                ($lock_fh, $who, $slot_t) = ($fh, "$dir/$i.who", int(time));
                write_slot_files();
                leave_waiters();
                status(sprintf 'SLOT %.1f', time - $t_wait0);    # the client's route.log slot_s
                fit_shadow('admitted');
                return;
            }
            push @held, $i;
            close $fh;
        }
        close $sg->{fh} if $sg && $sg->{fh};
        if ($heavy_fh) { close $heavy_fh; undef $heavy_fh }
        $offered = $offering;
        if ($offered) {
            my $end = time + $offer;
            while ((my $left = $end - time) > 0) {
                pump($left);
                moved_out() if $move_asked;
                fail("laptop went away while waiting", 130) if !$stdin_open || $intr;
            }
            next;
        }
        $wgate = $behind ? 'push' : !$gate ? ($heavy_ok ? 'mem' : 'heavy') : $gapped ? 'gap'
               : $base < $n && !$spare ? 'spare' : $capped ? 'cap' : 'full';
        $waitf //= join_waiters();
        if (!defined $said || time - $said >= $every) {
            $said = time;
            status(wait_line($dir, $n, $behind ? 'push' : $gate ? '' : $heavy_ok ? 'mem' : 'heavy', \@held));
        }
        fit_shadow('waiting') if $deadline - time >= 3;    # the last tries for a slot are never late for a log line
        my $left = $deadline - time;
        # never SLOT here: the client reads SLOT as an admission (it drops a pending move); BUSY carries the wait
        if ($left <= 0) { status(sprintf 'BUSY %.1f', time - $t_wait0); fail(undef, 73) }
        # a push job and the two oldest waiters see a freed slot before the others look again (the second may
        # have just become the oldest)
        my $poll = $h{priority} || waiters_ahead() < 2 ? 1 : 5;
        my $nap = $left < $poll ? $left : $poll;
        $nap = $every if $every < $nap;
        pump($nap);    # EOF or Ctrl-C while we wait = the user gave up
        moved_out() if $move_asked;
        fail("laptop went away while waiting", 130) if !$stdin_open || $intr;
    }
}
# The client's MOVE during the slot wait (2026-11-25: the runner arbitrates a move against its slot): read
# before a slot was taken, it ends the wait now as `moved` ("MOVED <s>": the wait here, route.log
# mvwait_s); read after (any later pump), it changes nothing - SLOT went out first, the client stays.
sub moved_out {
    $moved = 1;    # the only place: a later disconnect or interrupt in the setup is abandoned-setup, not moved
    leave_waiters();
    status(sprintf 'MOVED %.1f', time - $t_wait0);
    fail(undef, 73);
}

# --------------------------------------------------------------------------------- mirror
# `node -v` on the run's PATH, bounded: a hung or broken node must never stall a run that holds a slot.
# -> its raw stdout, byte for byte (the deps stamp hashes it), or '' when node is missing, or ran past
# $NODE_V_S (then its process group is KILLed and reaped). Resolved once per run (main, after PATH).
sub node_version {
    return $node_v if defined $node_v;
    $node_v = '';
    pipe(my $r, my $w) or return $node_v;
    my $pid = fork;
    if (!defined $pid) { close $r; close $w; return $node_v }
    $NODE_PROBE = $pid if $pid;    # a signal from here on dies into finish(), which ends the probe
    if (!$pid) {
        setpgrp(0, 0);
        $SIG{$_} = 'DEFAULT' for qw(INT TERM HUP PIPE);
        close $r;
        open STDIN, '<', '/dev/null';
        open STDOUT, '>&', $w;
        open STDERR, '>', '/dev/null';
        { no warnings 'exec'; exec 'node', '-v' }
        _exit(127);
    }
    close $w;
    my ($out, $end, $sel, $eof) = ('', time + $NODE_V_S, IO::Select->new($r), 0);
    while ((my $left = $end - time) > 0) {
        last unless $sel->can_read($left);
        my $n = sysread($r, my $buf, 4096);
        if (!$n) { $eof = 1; last }
        $out .= $buf if length $out < 4096;
    }
    close $r;
    my $done = 0;
    while ($eof && !($done = waitpid($pid, WNOHANG) == $pid) && time < $end) { sleep 0.02 }
    end_node_probe() unless $done;    # still running at the deadline: unknown
    undef $NODE_PROBE;
    $node_v = $out if $done;
    $node_v;
}
sub end_node_probe {    # KILL the probe's whole group (descendants too) and reap it
    my $pid = $NODE_PROBE // return;
    kill 'KILL', -$pid;
    kill 'KILL', $pid;
    waitpid($pid, 0);
    undef $NODE_PROBE;
}

# runs.log cpu_s (2026-11-25; measured only, nothing acts on it yet) = the CPU seconds (user + system) of the
# command's reaped descendants: POSIX times() right before and after its supervise, in the process that
# supervises it (this runner, or the keeper of a detached run) - prepare steps are outside it; no subprocess.
# A LOWER bound: what is never reaped here (orphans re-parented away, setsid children, Docker containers) is
# not counted. Unreadable = `-`.
# (declared only: main() runs before any file-level assignment down here)
my $cpu_s;
sub child_cpu {
    my $clk = eval { POSIX::sysconf(POSIX::_SC_CLK_TCK()) };
    my @t = POSIX::times();
    $clk && $clk > 0 && @t == 5 && defined $t[4] ? ($t[3] + $t[4]) / $clk : undef;
}
sub cpu_end {
    my ($c0) = @_;
    my $c1 = child_cpu();
    $cpu_s = $c1 - $c0 if defined $c0 && defined $c1 && $c1 >= $c0;
}
# getrusage(RUSAGE_CHILDREN) with no module: Perl has no binding, BSD::Resource is not on the workers.
# -> (user + system s, ru_maxrss MB) or () on an unknown platform or a failed call. The number and the
# struct are the kernel's, so they follow perl's own platform ($^O), never the RR_OS test override. Both
# platforms start struct rusage with two struct timeval (darwin: 8-byte tv_sec + 4-byte tv_usec + 4 pad;
# linux x86_64: two 8-byte fields - the usec fits the low half) and then a 64-bit ru_maxrss (darwin bytes,
# linux KB). RR_RUSAGE_NR (RR_TEST=1) forces a wrong call: peak_end's times() check must catch it.
sub rusage_children {
    my $t = test_env('RR_RUSAGE_NR');
    my $nr = defined $t ? ($t =~ /^\d{1,4}$/ ? $t + 0 : undef)
           : $^O eq 'darwin' ? 117 : $^O eq 'linux' && (POSIX::uname())[4] eq 'x86_64' ? 98 : undef;
    return () unless $nr;
    my $b = "\0" x 256;
    my $rc = eval { syscall($nr, -1, $b) };
    return () unless defined $rc && $rc == 0;
    my ($us, $uu, $ss, $su, $mx) = unpack 'q< l< x4 q< l< x4 q<', $b;
    ($us + $uu / 1e6 + $ss + $su / 1e6, $^O eq 'darwin' ? $mx / 1048576 : $mx / 1024);
}
# runs.log peak_mb, after the command's supervise ($r0 = rusage_children() taken beside child_cpu before it).
# maxrss over children is the largest single process, never a sum. The keeper is a fresh fork (zero child
# usage), so it sees the command alone; the attached runner has the prepare's npm children in the max
# already, so only a new max counts. `-` when the decoded CPU disagrees with times() (by more than 0.5 s and
# 5 %: a wrong syscall number or layout), and after Docker or a pg lane (that memory is outside the tree).
sub peak_end {
    my ($r0) = @_;
    my @r = rusage_children() or return;
    my $c = child_cpu() // return;
    my $d = abs($r[0] - $c);
    return if !@$r0 || ($d > 0.5 && $d > 0.05 * $c);
    return if -e "$tmp/docker.used" || $h{pg_lane};
    $peak_mb = int $r[1] if $r[1] > $r0->[1];
}

sub run_cmd {    # internal tool; its stdout goes to $out (default: our stderr, never the command's stdout)
    my ($out, @cmd) = @_;
    my $pid = fork // fail("fork: $!");
    if (!$pid) {
        $SIG{$_} = 'DEFAULT' for qw(INT TERM HUP PIPE);
        open STDIN, '<', '/dev/null';
        $out ? open(STDOUT, '>', $out) : open(STDOUT, '>&', \*STDERR);
        open(STDERR, '>', '/dev/null') if $QUIET;
        { no warnings "exec"; exec { $cmd[0] } @cmd }
        _exit(127);
    }
    waitpid($pid, 0);
    $?;
}

# Hooks and fsmonitor are the two places a (possibly tampered) repo config would run code on
# checkout/clean; both are neutralised on every git call.
sub git { run_cmd(undef, 'git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false', @_) == 0 or fail("git $_[2] failed") }

# Make sure no ancestor of $rel inside the mirror is a symlink (a tracked symlink dir would
# otherwise carry writes/unlinks outside the mirror). Creates missing dirs when $create.
sub safe_parent {
    my ($rel, $create) = @_;
    my @c = split m{/}, $rel;
    my $p = $mirror;
    for (@c[0 .. $#c - 1]) {
        $p .= "/$_";
        fail("refusing path through symlink: $rel", 65) if -l $p;
        next if -d _;
        return 0 unless $create && !-e _;
        mkdir $p or fail("mkdir $p: $!");
    }
    1;
}

# One run per mirror at a time on the worker: w/.<slug>-<wt12>.lock (flock), taken before the checkout
# and held until the run is over - by a keeper too, which outlives a lost link while its client may
# already have started the next run of the same worktree. That run waits here (pumping heartbeats) up
# to its slot-wait budget, then answers busy (73: the client re-plans). Runners from before
# 2026-11-11 do not know this lock - and never meet it: they use w/, new runners w2/.
sub lock_mirror {
    my ($wdir) = @_;
    $mirror_fh = open_nofollow("$wdir/.$h{repo_slug}-$h{wt12}.lock", O_RDWR);
    return if flock($mirror_fh, LOCK_EX | LOCK_NB);
    my $budget = 60 * ($h{wait_min} // 30);
    print STDERR "rrun-runner: an earlier run of this worktree still runs here (its link was lost); "
        . "waiting up to ${budget} s for it\n";
    my $end = time + $budget;
    until (flock($mirror_fh, LOCK_EX | LOCK_NB)) {
        fail("laptop went away while waiting", 130) if !$stdin_open || $intr;
        if (time >= $end) { status('BUSY'); fail("the mirror stayed in use by an earlier run", 73) }
        pump(1);
    }
}

sub git_line {
    open(my $fh, '-|', @_) or return '';
    my $line = <$fh> // '';
    close $fh;
    chomp $line;
    $line;
}

# origin/<branch> is one ref for every run of this repo here, and clients push theirs as
# refs/rrbase/<wt12>/<branch>. Take each over unless the shared one already contains it: a clone that
# has not fetched lately must not move origin/dev back under a running guard. A branch that was
# rewritten (neither contains the other) is taken over.
# A job can move the shared ref itself (git update-ref, git fetch in its checkout). refs/rrbase-told/<branch> is what the
# clients last sent, so the next run puts it back.
sub adopt_bases {
    my ($bare) = @_;
    my @git = ('git', '-c', 'core.hooksPath=/dev/null', '-C', $bare);
    open(my $ls, '-|', @git, 'for-each-ref', '--format=%(objectname) %(refname)', "refs/rrbase/$h{wt12}/")
        or fail("git for-each-ref: $!");
    my @pushed = <$ls>;
    close $ls or fail('git for-each-ref failed');
    for (@pushed) {
        my ($sha, $from, $branch) = m{^([0-9a-f]{40}) (refs/rrbase/[0-9a-f]{12}/(\S+))$} or next;
        my ($shared, $told) = ("refs/remotes/origin/$branch", "refs/rrbase-told/$branch");
        my $settled = 0;
        for (1 .. 20) {    # another run may move the shared ref between the read and the write
            my ($now, $said) = map { git_line(@git, 'rev-parse', '-q', '--verify', "$_^{commit}") } $shared, $told;
            my $base = $said || $now;
            my $to = $base ne '' && run_cmd(undef, @git, 'merge-base', '--is-ancestor', $sha, $base) == 0 ? $base : $sha;
            $settled = 1, last if $now eq $to && $said eq $to;
            open(my $refs, '|-', @git, 'update-ref', '--stdin') or fail("git update-ref: $!");
            print $refs map { "update $_->[0] $to " . ($_->[1] || '0' x 40) . "\n" } [$shared, $now], [$told, $said];
            $settled = 1, last if close $refs;
            select(undef, undef, undef, 0.05);
        }
        fail("could not update $shared") unless $settled;    # the client takes another worker
        run_cmd(undef, @git, 'update-ref', '-d', $from, $sha);
    }
}

# Did origin/<branch> here differ from the commits this client sent? It only moves forward, so the end
# of the run shows every difference. The client's cache keys on its own commits: such a result is not saved.
sub other_base {
    my $sent = $h{base} // {};
    my $bare = "$ROOT/git/$h{repo_slug}.git";
    for (sort keys %$sent) {
        next unless /^[A-Za-z0-9._-]+$/;
        return 1 if $sent->{$_} ne git_line('git', '-C', $bare, 'rev-parse', '-q', '--verify', "refs/remotes/origin/$_");
    }
    0;
}

sub prepare_mirror {
    my $bare = "$ROOT/git/$h{repo_slug}.git";
    fail("bare repo $bare is missing (the laptop pushes it before each run)", 69) unless -d $bare;
    # w2 (2026-11-11), not w: runners from before keep using w and do not know the mirror lock, so an
    # old client's run can never check out under a new keeper's command (one checkout per worktree)
    my $wdir = mk("$ROOT/w2");
    fail("$wdir is a symlink; refusing (remove it)", 65) if -l $wdir;
    $mirror = "$wdir/$h{repo_slug}-$h{wt12}";
    # Tested code can write ~/rr: a mirror swapped for a symlink would point checkout/clean/overlay
    # writes at any directory, so refuse it (the janitor never follows one either).
    fail("mirror $mirror is a symlink; refusing (remove it)", 65) if -l $mirror;
    lock_mirror($wdir);
    adopt_bases($bare);
    if (!-e "$mirror/.git") {    # first run for this laptop worktree: make the mirror once
        remove_tree($mirror) if -e $mirror;
        git('-C', $bare, 'worktree', 'prune');
        git('-C', $bare, 'worktree', 'add', '-q', '-f', '--detach', $mirror, $h{sha});
    }
    my ($rw, $rm) = (realpath($wdir), realpath($mirror));
    fail("mirror $mirror resolves outside $wdir; refusing", 65)
        unless defined $rw && defined $rm && !-l $mirror && index($rm, "$rw/") == 0;
    git('-C', $mirror, 'checkout', '-q', '-f', '--detach', $h{sha});
    clean_mirror();
    for my $rel (@{ $h{outputs} }) {        # stale build outputs (ignored, so clean kept them)
        next unless safe_parent($rel, 0);
        my $p = "$mirror/$rel";
        if (-l $p || -f _) { unlink $p } elsif (-d _) { remove_tree($p) }
    }
    # the ones git tracks come back: a generator may read its own output
    git('-C', $mirror, 'checkout', '-q', '-f', '--detach', $h{sha}) if @{ $h{outputs} };
    $envlist = "$wdir/.$h{repo_slug}-$h{wt12}.envlist";
    delete_env_files(1);                    # leftovers of a run that was killed -9
    for my $rel (@{ $h{deleted} }) {
        next unless safe_parent($rel, 0);
        unlink "$mirror/$rel" if -l "$mirror/$rel" || -f _;    # files/links only, never a dir
        # as git does: a folder this emptied goes too (rmdir refuses one that still holds anything)
        my $dir = $rel;
        1 while $dir =~ s{/[^/]+\z}{} && rmdir "$mirror/$dir";
    }
    my %envset = map { (check_rel('env file', $_), 1) } @{ $h{env_files} // [] };
    my @env = grep { !$_->[1] && ($envset{ $_->[0] } || $_->[0] =~ m{(^|/)\.env[^/]*$}) } @overlay;
    @env_written = map { $_->[0] } @env;
    write_file($envlist, join '', map { "$_\0" } @env_written);    # recorded BEFORE writing them
    my %is_env = map { $_ => 1 } @env_written;
    for (@overlay) {
        my ($rel, $is_dir, $data, $mode) = @$_;
        safe_parent($rel, 1);
        my $p = "$mirror/$rel";
        if ($is_dir) { fail("refusing symlink dir $rel", 65) if -l $p; mkdir $p unless -d $p; next }
        fail("overlay file over a directory: $rel", 65) if !-l $p && -d $p;
        my $fh = create_fresh($p);
        chmod(($is_env{$rel} || !($mode & 0100)) ? 0600 : 0700, $fh);    # env files: always 0600
        print {$fh} $data;
        close $fh or fail("write $rel: $!");
    }
    my $cwd = $h{relcwd} eq '' ? $mirror : "$mirror/$h{relcwd}";
    my $rc = realpath($cwd);
    fail("relcwd is not a directory inside the mirror", 65)
        unless defined $rc && -d $rc && ($rc eq $rm || index($rc, "$rm/") == 0);
    $cwd;
}

# Not -x: ignored files (node_modules) survive. A tool may leave read-only directories (Go's module
# cache), which git cannot empty: make the untracked ones writable, then clean once more.
sub clean_mirror {
    my @git = ('git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false', '-C', $mirror);
    return if run_cmd(undef, @git, 'clean', '-fdq') == 0;
    open(my $ls, '-|', @git, 'ls-files', '-z', '--others', '--directory', '--exclude-standard')
        or fail("git ls-files: $!");
    my @dirs = do { local $/ = "\0"; map { chomp; m{/$} ? "$mirror/$_" : () } <$ls> };
    close $ls;
    File::Find::find({ no_chdir => 1, wanted => sub {
        my @st = lstat($_);
        chmod($st[2] & 07777 | 0700, $_) if @st && -d _ && ($st[2] & 0700) != 0700;
    } }, @dirs) if @dirs;
    git('-C', $mirror, 'clean', '-fdq');
}

sub delete_env_files {
    my ($stale) = @_;
    return unless $envlist;
    my @list = $stale ? split(/\0/, slurp($envlist)) : @env_written;
    for my $rel (@list) {
        next unless eval { $rel = check_rel('env file', $rel); safe_parent($rel, 0) };
        unlink "$mirror/$rel";
    }
    unlink $envlist;
}

# ----------------------------------------------------------------------------------- deps
# Names are hashed relative to the mirror, so the same files give the same stamp in every mirror of a
# repo (the shared package store keys on it). Changed 2026-10-19: older absolute-path stamps simply
# no longer match, which costs each mirror one npm ci.
sub sha_files {
    my $d = Digest::SHA->new(256);
    my @pre = grep { defined && length } map { $_ ? "$_/" : undef } $mirror, ($mirror ? realpath($mirror) : undef);
    for (@_) {
        my $n = $_;
        for my $p (@pre) { last if $n =~ s/^\Q$p\E// }
        $d->add("$n\0");
        $d->addfile($_) if -f $_;
    }
    $d->hexdigest;
}
sub slurp { open(my $fh, '<', $_[0]) or return ''; local $/; <$fh> // '' }

# Shared package store: $ROOT/deps/<key>/node_modules, key = repo + deps dir + deps stamp. An entry is
# written whole into a temp dir and renamed into place, and never changed after, so a mirror can
# clone it (APFS clonefile, `cp -c`: shared blocks, near-zero disk, no npm ci) without ever seeing a
# half-written install. The janitor removes entries unused for a few days. Any failure (no APFS, a
# tampered or missing entry) just means a normal npm ci.
sub deps_key { substr(Digest::SHA::sha256_hex("$h{repo_slug}\0$_[0]\0$_[1]"), 0, 32) }

# Clone argv: APFS clonefile on macOS; Linux `cp -a --reflink=auto` (reflink where the fs has it, else a copy).
sub clone_cmd {
    my $cp = test_env('RR_CP') // '/bin/cp';
    $OS eq 'linux' ? ($cp, '-a', '--reflink=auto') : ($cp, '-cR');
}

sub store_clone {    # -> 'clone' or 'ready' when $dir/node_modules is now a copy of the store entry for $stamp
    my ($rel, $dir, $stamp) = @_;
    my $key = deps_key($rel, $stamp);
    my $entry = "$ROOT/deps/$key";
    return 0 if -l $entry || !-d "$entry/node_modules" || -l "$entry/node_modules";
    return 0 unless slurp("$entry/node_modules/.rr-deps-stamp") eq $stamp;
    utime(undef, undef, $entry);                          # used now (the janitor's LRU clock)
    local $QUIET = 1;                                     # cp's own complaints: we fall back quietly
    my $t = "$dir/.rr-nm-clone.$$";
    remove_tree($t) if -e $t || -l $t;
    my $how = claim_ready($key, $stamp, $t) ? 'ready' : 'clone';
    if ($how eq 'clone' && (run_cmd('/dev/null', clone_cmd(), "$entry/node_modules", $t) != 0
            || slurp("$t/.rr-deps-stamp") ne $stamp)) {
        remove_tree($t);
        return 0;
    }
    $store_work = 1;
    my $nm = "$dir/node_modules";
    if (-l $nm) { unlink $nm } elsif (-e $nm) { set_aside($nm) }
    # the store holds node_modules only: this mirror's ignored local-package builds (dist/) were not
    # made by that install, so drop the copied local stamp and let deps() rebuild them
    if (rename($t, $nm)) { unlink "$nm/.rr-local-stamp"; return $how }
    remove_tree($t);
    return 0;
}

# Ready copies (commands/docker.md, "Ready copies"): $ROOT/deps/.ready-<key>/node_modules is a whole clone of
# entry <key>, made by a background helper. $ROOT/deps/.junk-<32 hex> is garbage by its name alone: a copy still
# being made (renamed to .ready-<key> once whole) or a node_modules a run replaced.
# Header spares: this worker keeps that many, of every entry used in two days (fleet.json ready_hosts).
sub ready_max { ($h{spares} // '') =~ /^([1-9]\d?)$/ ? $1 : 6 }
sub ready_used_s { $h{spares} ? 2 * 86400 : 3600 }
use constant JUNK_MAX => 8;
use constant DISK_LOW => { darwin => [25, 10], linux => [20, 25] };    # free %, GB: rd-tune's PRUNE_MIN_FREE_*

sub junk_path { "$ROOT/deps/.junk-" . rand_hex() }

sub set_aside {    # left to the store helper only when one will come for it; else deleted here
    my ($p) = @_;
    $store_work = 1;
    my $dir = "$ROOT/deps";
    my $junk = () = glob("$dir/.junk-*");
    return if $junk < JUNK_MAX && !disk_low($dir) && !tend_stop() && rename($p, junk_path());
    remove_tree($p);
    rename($p, junk_path()) if -e $p;    # a directory without any permission: only delete_junk opens those
}

sub claim_ready {    # -> 1 when $t is now this run's own whole copy of entry $key
    my ($key, $stamp, $t) = @_;
    my $ready = "$ROOT/deps/.ready-$key";
    return 0 if -l $ready || -l "$ready/node_modules" || !rename("$ready/node_modules", $t);
    rmdir $ready;
    return 1 if slurp("$t/.rr-deps-stamp") eq $stamp;
    set_aside($t);
    0;
}

# The store helper: one per worker, in its own session with none of the run's files open (the slot, the mirror,
# the ssh channel). It keeps the runner's process title, so whatever waits for or stops runners sees it too.
sub tend_store {
    $store_work = 0;
    my $pid = fork;
    return unless defined $pid;
    if ($pid) { waitpid($pid, 0); return }
    eval {
        setsid();
        _exit(0) if fork // 1;
        $SIG{$_} = sub { die "stopped\n" } for qw(INT TERM HUP USR1);
        open STDIN, '<', '/dev/null';
        open STDOUT, '>', '/dev/null';
        open STDERR, '>', '/dev/null';
        opendir(my $fds, '/dev/fd') or _exit(0);
        POSIX::close($_) for grep { /^\d+$/ && $_ > 2 } readdir $fds;
        $0 = 'rrun-runner ready-copies';
        chdir '/';
        idle_priority();
        tend_loop();
    };
    _exit(0);
}

sub tend_stop { share_level() eq 'off' || (slots_cap() // 1) == 0 || share_guard($OS, 0) ne '' }

# Looks again after letting go of the lock: a run that found it held relies on us to see its work. At most
# ready_max copies are tried, so runs that keep claiming never keep one helper from the junk.
sub tend_loop {
    my ($made, %failed) = (0);
    while (tend_next(\%failed, $made)) {
        my $lock = open_nofollow(mk("$ROOT/state") . '/ready.lock', O_RDWR);
        flock($lock, LOCK_EX | LOCK_NB) or return;
        while (my ($do, $name) = tend_next(\%failed, $made)) {
            return if tend_stop();
            my $ok = $do eq 'make' ? make_ready($name) : $do eq 'retire' ? retire_ready($name) : delete_junk($name);
            $failed{"$do $name"} = 1 unless $ok;
            $made++ if $do eq 'make';
        }
        flock($lock, LOCK_UN);    # close alone keeps it: tend_store's POSIX::close left PerlIO's count of this fd too high
        close $lock;
    }
}

sub tend_next {    # -> (what to do, on which name), () when there is nothing (left) to do
    my ($failed, $made) = @_;
    my $dir = "$ROOT/deps";
    return if -l $dir || !opendir(my $dh, $dir);
    my $low = disk_low($dir);
    my (%used, @ready, @junk, @todo);
    for my $e (readdir $dh) {
        if ($e =~ /^\.junk-[0-9a-f]{32}$/) { push @junk, [delete => $e]; next }
        my $mtime = (lstat "$dir/$e")[9];
        next unless -d _;
        $used{$e} = $mtime if $e =~ /^[0-9a-f]{32}$/ && time - $mtime <= ready_used_s();
        push @ready, $1 if $e =~ /^\.ready-([0-9a-f]{32})$/ && -e "$dir/$e/node_modules";
    }
    my @retire = map { [retire => $_] } grep { $low || !$used{$_} } @ready;
    if (!$low && @ready < ready_max() && $made < ready_max()) {
        delete @used{@ready};
        @todo = map { [make => $_] } sort { $used{$b} <=> $used{$a} } keys %used;
    }
    my ($next) = grep { !$failed->{"@$_"} } @todo, @retire, @junk;    # copies first: runs wait for those
    $next ? @$next : ();
}

sub disk_low {    # unreadable = low
    my ($dir) = @_;
    open(my $df, '-|', test_env('RR_DF_CMD') // '/bin/df', '-Pk', $dir) or return 1;
    my ($size, $free) = (split ' ', (<$df>)[1] // '')[1, 3];
    close $df;
    my ($pct, $gb) = @{ DISK_LOW->{$OS} // DISK_LOW->{linux} };
    !$size || $free * 100 / $size < $pct || $free / 1048576 < $gb;
}

sub tend_cmd {    # -> whether the command succeeded; the helper told to stop: the command is stopped, then we die
    my $pid = fork // die "fork: $!\n";
    if (!$pid) {
        $SIG{$_} = 'DEFAULT' for qw(INT TERM HUP PIPE USR1);
        { no warnings "exec"; exec { $_[0] } @_ }
        _exit(127);
    }
    my $done = eval {
        for (my $n = 1; waitpid($pid, WNOHANG) != $pid; $n++) {
            die "stopped\n" if $n % 20 == 0 && tend_stop();
            sleep 0.1;
        }
        1;
    };
    return $? == 0 if $done;
    kill 'TERM', $pid;
    waitpid($pid, 0);
    die "stopped\n";
}

sub make_ready {
    my ($key) = @_;
    my ($from, $t) = ("$ROOT/deps/$key/node_modules", junk_path());
    mkdir $t, 0700 or return 0;
    # the entry still there: a janitor that evicted it meanwhile may have left us half of it
    tend_cmd(clone_cmd(), $from, "$t/node_modules") && -d $from && rename($t, "$ROOT/deps/.ready-$key");
}

sub retire_ready { rename("$ROOT/deps/.ready-$_[0]", junk_path()) }

sub delete_junk {
    my $p = "$ROOT/deps/$_[0]";
    return 1 if tend_cmd('/bin/rm', '-rf', $p);
    # only directories: a file's mode is shared with every other hard link to it
    tend_cmd('/usr/bin/find', $p, qw(-type d ! -perm -700 -exec /bin/chmod u+rwx {} ;));
    tend_cmd('/bin/rm', '-rf', $p);
}

# Local packages: directories inside the mirror that npm links into node_modules rather than installs,
# found two ways and walked transitively (dependencies first): `file:` / `link:` dependency specs in
# package.json, and node_modules entries (top level and @scope/*) that are symlinks resolving inside
# the mirror (npm workspaces). Their build output (an ignored dist/) lives in the mirror, outside
# node_modules and outside the lockfile stamp: a source change with an unchanged lockfile skips npm ci
# and would leave the old build in place (2026-11-06: dentall server's @summit/staff-signin-core,
# "... is not a function"). Outside the mirror, registry specs and tarballs are not ours to build.
sub local_deps {
    my ($dir, $rm, $seen, $out, $top) = @_;
    my $pkg = eval { JSON::PP->new->decode(slurp("$dir/package.json")) } || {};
    my @found;
    for my $sect ($top ? qw(dependencies devDependencies optionalDependencies) : qw(dependencies optionalDependencies)) {
        my $d = $pkg->{$sect};
        next unless ref $d eq 'HASH';
        for my $name (sort keys %$d) {
            my $spec = $d->{$name};
            next unless defined $spec && !ref $spec && $spec =~ m{^(?:file|link):(?!//)(.+)$};
            my $p = $1;
            push @found, realpath($p =~ m{^/} ? $p : "$dir/$p");
        }
    }
    push @found, linked_dirs("$dir/node_modules") if $top;
    for my $t (@found) {
        next unless defined $t && -d $t && -f "$t/package.json" && index($t, "$rm/") == 0;
        next if index("$dir/", "$t/") == 0;     # a link to this package or a parent: not a dependency
        next if $seen->{$t}++;
        local_deps($t, $rm, $seen, $out, 0);
        push @$out, $t;
    }
    $out;
}

sub linked_dirs {    # realpaths of the symlinked entries of a node_modules dir (top level + @scope/*)
    my ($nm) = @_;
    my @names;
    opendir(my $dh, $nm) or return ();
    for my $e (sort grep { !/^\./ } readdir $dh) {
        if ($e =~ /^@/ && !-l "$nm/$e" && -d _) {
            opendir(my $sh, "$nm/$e") or next;
            push @names, map { "$e/$_" } sort grep { !/^\./ } readdir $sh;
            closedir $sh;
        } else {
            push @names, $e;
        }
    }
    closedir $dh;
    grep { defined } map { realpath("$nm/$_") } grep { -l "$nm/$_" } @names;
}

sub rel_of { my ($p, $rm) = @_; $p eq $rm ? '' : substr($p, length($rm) + 1) }

# A local package's source = its tracked + untracked-not-ignored files (so the overlay's dirty and
# new files count, and its ignored build output and node_modules do not), hashed by sha_files.
sub source_hash {
    my ($rel) = @_;
    my $list = "$tmp/ls-files";
    run_cmd($list, 'git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false', '-C', $mirror,
            'ls-files', '-z', '-co', '--exclude-standard', '--', $rel, ':(exclude,glob)**/node_modules/**') == 0
        or fail("git ls-files ./$rel failed", $EX_DEPS);
    sha_files(sort grep { -f } map { "$mirror/$_" } grep { length } split /\0/, slurp($list));
}

# A package's declared entry files that do not exist: types / typings / main and every exports target
# (wildcard patterns skipped). A missing one means its build output is gone (or was never made here).
sub missing_entries {
    my ($t) = @_;
    my $pkg = eval { JSON::PP->new->decode(slurp("$t/package.json")) } || {};
    my (@e, $walk);
    $walk = sub {
        my ($v) = @_;
        if (ref $v eq 'HASH') { $walk->($v->{$_}) for sort keys %$v }
        elsif (ref $v eq 'ARRAY') { $walk->($_) for @$v }
        elsif (defined $v && length $v && $v !~ /\*/) { push @e, $v }
    };
    $walk->($pkg->{$_}) for qw(types typings main exports);
    undef $walk;
    my %seen;
    grep { !$seen{$_}++ && !-e "$t/$_" } @e;
}

# Local stamp: per local package its source hash and any missing entries, then the node version. The
# missing entries are part of the stamp (not a rebuild on every run): an entry that vanishes changes
# it and rebuilds once; one the build itself never makes stays in the rewritten stamp and settles.
sub local_stamp {
    my ($rm, $nodev, @local) = @_;
    join('', map {
        my $r = rel_of($_, $rm);
        my @miss = missing_entries($_);
        "$r " . source_hash($r) . (@miss ? ' missing:' . join(',', @miss) : '') . "\n";
    } @local) . $nodev;
}

# npm ci runs a linked package's own preinstall/install/postinstall/prepare and then the depending
# package's; a rebuild runs the same scripts in the same order. -> 1 when $dir's postinstall ran.
sub rebuild_local {
    my ($env, $dir, $rm, @local) = @_;
    my $post_ran = 0;
    for my $t (@local, $dir) {
        my $pkg = eval { JSON::PP->new->decode(slurp("$t/package.json")) } || {};
        my $sc = ref $pkg->{scripts} eq 'HASH' ? $pkg->{scripts} : {};
        my $tr = rel_of(realpath($t) // $t, $rm);
        for my $s (grep { defined $sc->{$_} && !ref $sc->{$_} && length $sc->{$_} } qw(preinstall install postinstall prepare)) {
            print STDERR "rrun: npm run $s  (in ./$tr)\n";
            my $rc = npm($env, $t, 'run', $s);
            return -1 if $lost || $intr;
            deps_failed("npm run $s", $tr, $rc) if $rc;
            $post_ran = 1 if $t eq $dir && $s eq 'postinstall';
        }
    }
    $post_ran;
}

sub store_save {     # after a real install: publish $dir/node_modules (incl. its stamps) to the store
    my ($rel, $dir, $stamp) = @_;
    my $deps = mk("$ROOT/deps");
    my $entry = "$deps/" . deps_key($rel, $stamp);
    return if -e $entry || -l $entry || slurp("$dir/node_modules/.rr-deps-stamp") ne $stamp;
    my $t = "$deps/.tmp-" . deps_key($rel, $stamp) . ".$$";
    remove_tree($t) if -e $t || -l $t;
    mk($t);
    local $QUIET = 1;
    if (run_cmd('/dev/null', clone_cmd(), "$dir/node_modules", "$t/node_modules") == 0) {
        utime(undef, undef, $t);
        return $store_work = 1 if rename($t, $entry);    # fails if another run saved it first
    }
    remove_tree($t);
}

# A folder whose postinstall runs `prisma generate --schema X` with X in a parent folder resolves
# @prisma/client from X's side: -> the mirror-relative folder holding the nearest package.json and
# lockfile at or above X, when that is outside the folder itself, else ().
sub schema_pkg {
    my ($rm, $rel) = @_;
    my $dir = $rel eq '' ? $rm : "$rm/$rel";
    my $pkg = eval { JSON::PP->new->decode(slurp("$dir/package.json")) } || {};
    my $post = ref $pkg->{scripts} eq 'HASH' ? ($pkg->{scripts}{postinstall} // '') : '';
    return () unless $post =~ /\bprisma\s+generate\b/ && $post =~ /--schema[=\s]+(\S+)/;
    my $sp = realpath("$dir/$1");
    return () unless defined $sp && index($sp, "$rm/") == 0;
    for (my $d = -d $sp ? $sp : dirname($sp); index("$d/", "$rm/") == 0; $d = dirname($d)) {
        next unless -f "$d/package.json" && grep { -f "$d/$_" } qw(npm-shrinkwrap.json package-lock.json);
        return () if index("$d/", realpath($dir) . "/") == 0;    # the folder's own packages
        return $d eq $rm ? '' : substr($d, length($rm) + 1);
    }
    return ();
}

sub deps {
    my ($env) = @_;
    my @saves;
    my $legacy = mk("$ROOT/state") . "/$h{repo_slug}.legacy-peer-deps";
    my $nodev = node_version();
    my $rm = realpath($mirror);
    # a folder's packages before those of the folders inside it: node and prisma resolve upward, and a
    # subfolder's `prisma generate --schema ../prisma/...` with no root node_modules yet installs
    # @prisma/client into the root, rewriting its package.json and lockfile (dentall, 2026-12-24)
    my @dirs = @{ $h{stamps}{dirs} };
    push @dirs, grep { my $p = $_; !grep { $_ eq $p } @dirs } map { schema_pkg($rm, $_) } @dirs;
    my %at = map { ($dirs[$_], $_) } reverse 0 .. $#dirs;
    my $depth = sub { $_[0] eq '' ? 0 : 1 + ($_[0] =~ tr{/}{}) };
    for my $rel (sort { $depth->($a) <=> $depth->($b) || $at{$a} <=> $at{$b} } @dirs) {
        my $dir = $rel eq '' ? $mirror : "$mirror/$rel";
        next unless -d $dir;
        # a tracked symlinked dir must not send npm ci / prisma outside the mirror
        my $rd = realpath($dir);
        fail("deps dir ./$rel resolves outside the mirror; refusing", 65)
            unless defined $rd && ($rd eq $rm || index($rd, "$rm/") == 0);
        my ($lock) = grep { -f } map { "$dir/$_" } qw(npm-shrinkwrap.json package-lock.json);
        if (!$lock && -f "$dir/pnpm-lock.yaml" && !-l "$dir/pnpm-lock.yaml" && -f "$dir/package.json") {
            pnpm_deps($env, $rel, $dir, $nodev);    # a pnpm workspace (no npm store / prisma step)
            return if $lost || $intr;
            next;
        }
        next unless $lock && -f "$dir/package.json" && !-l $lock;
        # deps stamp: lockfile + package.json + .npmrc + node version + the exact npm args
        my @args = ('ci', '--no-audit', '--no-fund', @{ $h{stamps}{npm_args} }, (-e $legacy ? '--legacy-peer-deps' : ()));
        my $stamp = sha_files($lock, "$dir/package.json", "$dir/.npmrc") . " $nodev @args";
        my $installed = 0;
        my $how = slurp("$dir/node_modules/.rr-deps-stamp") ne $stamp && store_clone($rel, $dir, $stamp);
        if ($how) {
            print STDERR "rrun: packages for ./$rel reused from the mini's shared store (no npm ci)"
                . ($how eq 'ready' ? ", a ready copy\n" : "\n");
            $setup_kind = $how eq 'ready' ? 'spare' : 'clone'
                unless ($setup_kind // '') eq 'cold' || ($how eq 'ready' && defined $setup_kind);
        } elsif (slurp("$dir/node_modules/.rr-deps-stamp") ne $stamp) {
            $installed = 1;
            $setup_kind = 'cold';
            print STDERR "rrun: npm @args  (in ./$rel)\n";
            my $rc = npm($env, $dir, @args);
            if ($rc && !-e $legacy && slurp("$tmp/npm.log") =~ /ERESOLVE/) {
                print STDERR "rrun: npm ERESOLVE, retrying with --legacy-peer-deps (remembered for $h{repo_slug})\n";
                write_file($legacy, "1\n");
                push @args, '--legacy-peer-deps';
                $stamp = sha_files($lock, "$dir/package.json", "$dir/.npmrc") . " $nodev @args";
                $rc = npm($env, $dir, @args);
            }
            my $what = "npm @args";
            my $refused = sub { $rc && !$lost && !$intr && slurp("$tmp/npm.log") =~
                    /can only install packages when your package\.json and package-lock\.json|code EUSAGE/ };
            if ($refused->() && !grep { $_ eq '--legacy-peer-deps' } @args) {
                # npm 11 reports a peer clash as an out-of-sync lockfile too. Not remembered: the flag is
                # part of the stamp, so remembering it would reinstall every mirror of the repo.
                my @peer = (@args, '--legacy-peer-deps');
                print STDERR "rrun: npm ci refuses ./$rel, retrying with --legacy-peer-deps\n";
                $rc = npm($env, $dir, @peer);
                $what = "npm @peer";
            }
            if ($refused->()) {
                # really out of sync: the laptop got its node_modules from `npm install`, so do the same,
                # then put the committed lockfile back (the command must not see a changed checkout)
                my $committed = slurp($lock);
                my @inst = ('install', grep { $_ ne 'ci' } @args);
                print STDERR "rrun: package-lock.json is out of sync with package.json in ./$rel"
                           . " (npm ci refuses) - using npm @inst on the mirror\n";
                $rc = npm($env, $dir, @inst);
                $what = "npm @inst";
                write_file($lock, $committed);
            }
            return if $lost || $intr;    # main() reports it
            deps_failed($what, $rel, $rc) if $rc;
            write_file("$dir/node_modules/.rr-deps-stamp", $stamp);
            push @saves, [$rel, $dir, $stamp];
        }
        # local stamp (local_stamp): npm ci has just built the local packages from this source;
        # otherwise a mismatch (or no stamp: a fresh or store-cloned node_modules) reruns their
        # lifecycle scripts. A failed rebuild exits $EX_DEPS before the stamp is written, so a stale
        # build is never used and the next run retries. Written after the build, so what the build
        # left (its entries now there) is what the next run compares against.
        my $post_ran = 0;
        my @local = @{ local_deps($rd, $rm, { $rd => 1 }, [], 1) };
        if (@local) {
            my $lstamp = local_stamp($rm, $nodev, @local);
            my $lfile = "$dir/node_modules/.rr-local-stamp";
            my $have = slurp($lfile);
            if (!$installed && $have ne $lstamp) {
                print STDERR "rrun: local package source changed or unbuilt ("
                           . join(', ', map { './' . rel_of($_, $rm) } @local) . ") - rebuilding  (in ./$rel)\n";
                $post_ran = rebuild_local($env, $dir, $rm, @local);
                return if $post_ran < 0;    # main() reports it
                $lstamp = local_stamp($rm, $nodev, @local);
            }
            if ($have ne $lstamp) {
                mk("$dir/node_modules");
                unlink $lfile;
                write_file($lfile, $lstamp);
            }
        }
        # schema stamp: *.prisma in ./prisma and in the dir of a `--schema X` named by the package's own
        # postinstall; a change means generate, not a reinstall. When postinstall runs prisma generate
        # (it knows the schema path and generator), rerun it; else `npx prisma generate`. No schema
        # found -> nothing to generate. Right after npm ci, postinstall has just run it.
        my $pkg = eval { JSON::PP->new->decode(slurp("$dir/package.json")) } || {};
        next unless grep { ref $pkg->{$_} eq 'HASH' && ($pkg->{$_}{prisma} || $pkg->{$_}{'@prisma/client'}) } qw(dependencies devDependencies);
        my $post = ref $pkg->{scripts} eq 'HASH' ? ($pkg->{scripts}{postinstall} // '') : '';
        my $post_gen = $post =~ /\bprisma\s+generate\b/;
        my @sdirs = ("$dir/prisma");
        if ($post_gen && $post =~ /--schema[=\s]+(\S+)/) {
            my $sp = realpath("$dir/$1");
            if (defined $sp && index($sp, "$rm/") == 0) { push @sdirs, -d $sp ? $sp : dirname($sp) }
        }
        my %seen; my @schemas;
        for my $sd (grep { -d && !$seen{realpath($_) // $_}++ } @sdirs) {
            File::Find::find({ no_chdir => 1, wanted => sub { push @schemas, $_ if /\.prisma$/ && -f } }, $sd);
        }
        next unless @schemas;
        my $sstamp = sha_files(sort @schemas);
        if (!($installed || $post_ran) || !$post_gen) {
            next if slurp("$dir/node_modules/.rr-schema-stamp") eq $sstamp;
            my @gen = $post_gen ? ('run', 'postinstall') : ('npx', 'prisma', 'generate');
            my $what = $post_gen ? 'npm run postinstall' : 'npx prisma generate';
            print STDERR "rrun: $what  (in ./$rel)\n";
            my $rc = npm($env, $dir, @gen);
            return if $lost || $intr;
            deps_failed($what, $rel, $rc) if $rc;
        }
        mk("$dir/node_modules");
        write_file("$dir/node_modules/.rr-schema-stamp", $sstamp);
    }
    store_save(@$_) for @saves;    # after the schema stamps, so a clone needs no prisma generate
}

# Dependency setup failed: show the last DEPS_TAIL lines of its log (the whole npm.log buried the
# error under thousands of lines an agent then read), exit $EX_DEPS (never the tool's own rc, which
# the laptop would otherwise take for the command's). The command was not started.
sub deps_failed {
    my ($what, $rel, $rc) = @_;
    my $DEPS_TAIL = 25;    # (inside: a file-scope `my` below main() is never assigned when main runs)
    my @l = split /\n/, slurp("$tmp/npm.log");
    print STDERR "rrun: ... (npm log: last $DEPS_TAIL of " . scalar(@l) . " lines)\n" if @l > $DEPS_TAIL;
    print STDERR map { redact_urls($_) . "\n" } @l > $DEPS_TAIL ? @l[-$DEPS_TAIL .. -1] : @l;
    fail(sprintf("%s failed in %s on the Mac mini (exit %d); the command was not started", $what,
                 $rel =~ m{^~} ? $rel : "./$rel", $rc), $EX_DEPS);
}

sub npm {    # npm/npx under the same heartbeat supervision as the command (a dead laptop stops them)
    my ($env, $dir, @args) = @_;
    unshift @args, 'npm' unless $args[0] eq 'npx';
    supervise(spawn(\@args, $env, $dir, "$tmp/npm.log"));
}

# ----------------------------------------------------------------------------------- pnpm
# pnpm workspaces (2026-11-12, DAVID). pnpm comes through corepack, which Node 25 no longer ships: a
# pinned corepack is installed once per worker into $ROOT/tools/corepack (npm, under the
# $ROOT/tools/.lock flock) with its pnpm / pnpx shims in $ROOT/tools/bin, which goes on the PATH of the
# install and of the command. The pnpm version is the repo's packageManager field (the shim reads it);
# without one, PNPM_DEFAULT, corepack's global default here. COREPACK_HOME (the downloaded pnpm
# versions) is $ROOT/tools/corepack-home; auto-pin is off, so corepack never edits a package.json.
# Packages: `pnpm install --frozen-lockfile` in the mirror against ONE content store per worker
# ($ROOT/pnpm-store: a new mirror links from it instead of downloading), skipped while the deps stamp
# (lockfile + package.json + .npmrc, then node + pnpm version) matches - the same stamp npm ci keeps,
# so the probe's warm check (rd_pool.deps_shas) and runs.log setup=warm|cold measure it unchanged.
# (constants, not file-scope `my`: main() runs before any statement below it executes)
use constant { COREPACK_PIN => 'corepack@0.36.0', PNPM_DEFAULT => '9.15.9' };
sub pnpm_version {
    my ($dir) = @_;
    my $pkg = eval { JSON::PP->new->decode(slurp("$dir/package.json")) };
    my $pm = ref $pkg eq 'HASH' && defined $pkg->{packageManager} && !ref $pkg->{packageManager} ? $pkg->{packageManager} : '';
    $pm =~ /^pnpm\@(\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?)(?:\+[0-9A-Za-z.]+)?$/ ? $1 : PNPM_DEFAULT;
}

sub corepack_ready {    # -> 1 once $ROOT/tools/bin/pnpm is corepack's shim; 0 when the run was stopped
    my ($env) = @_;
    my $tools = mk("$ROOT/tools");
    my $cp = "$tools/corepack/node_modules/corepack/dist/corepack.js";
    open(my $lk, '>>', "$tools/.lock") or fail("open $tools/.lock: $!");
    my $end = time + 600;                 # another run is setting corepack up: wait, still reading heartbeats
    until (flock($lk, LOCK_EX | LOCK_NB)) {
        fail("laptop went away while waiting for the corepack setup", 130) if !$stdin_open || $intr;
        fail("another run's corepack setup held ~/rr/tools/.lock for 10 min", 70) if time >= $end;
        pump(1);
    }
    my $run = sub {    # -> 1 ok, 0 stopped; a failure is exit 78 with the log tail
        my ($what, @argv) = @_;
        my $rc = supervise(spawn(\@argv, $env, $tools, "$tmp/npm.log"));
        return 0 if $lost || $intr;
        deps_failed($what, '~/rr/tools', $rc) if $rc;
        1;
    };
    if (slurp("$tools/.corepack") ne "@{[COREPACK_PIN]}\n" || !-f $cp || !-e "$tools/bin/pnpm") {
        print STDERR "rrun: installing @{[COREPACK_PIN]} on this worker (once; pnpm comes through it)\n";
        unlink "$tools/.corepack";
        remove_tree("$tools/corepack", "$tools/bin");
        $run->("npm install @{[COREPACK_PIN]}", 'npm', 'install', '--prefix', "$tools/corepack", '--no-audit',
               '--no-fund', '--no-package-lock', COREPACK_PIN) or return 0;
        mk("$tools/bin");
        $run->("corepack enable pnpm", 'node', $cp, 'enable', '--install-directory', "$tools/bin", 'pnpm') or return 0;
        write_file("$tools/.corepack", "@{[COREPACK_PIN]}\n");
    }
    if (!-e "$tools/.pnpm-default-@{[PNPM_DEFAULT]}") {    # a repo without packageManager gets this one
        $run->("corepack install -g pnpm\@@{[PNPM_DEFAULT]}", 'node', $cp, 'install', '-g', "pnpm\@@{[PNPM_DEFAULT]}") or return 0;
        write_file("$tools/.pnpm-default-@{[PNPM_DEFAULT]}", "1\n");
    }
    close $lk;
    1;
}

sub pnpm_deps {
    my ($env, $rel, $dir, $nodev) = @_;
    my $ver = pnpm_version($dir);
    my $tools = "$ROOT/tools";
    $env->{COREPACK_HOME} = "$tools/corepack-home";
    $env->{COREPACK_ENABLE_DOWNLOAD_PROMPT} = '0';
    $env->{COREPACK_ENABLE_AUTO_PIN} = '0';
    $env->{PATH} = "$tmp:$tools/bin:" . substr($env->{PATH}, length "$tmp:")
        if index($env->{PATH}, "$tmp:") == 0 && index($env->{PATH}, "$tools/bin:") < 0;
    $ENV{PATH} = $env->{PATH};
    corepack_ready($env) or return;
    # stamp: the probe's digest first (rd_pool.deps_shas: lockfile + package.json + .npmrc), then every
    # other install input - pnpm-workspace.yaml, .pnpmfile.cjs, every package.json below, patches/
    my @ws;
    File::Find::find({ no_chdir => 1, preprocess => sub { grep { $_ ne 'node_modules' && $_ ne '.git' } @_ },
                       wanted => sub { push @ws, $_ if -f $_ && (m{/package\.json$} || index($_, "$dir/patches/") == 0) } },
                     $dir);
    push @ws, grep { -f } "$dir/pnpm-workspace.yaml", "$dir/.pnpmfile.cjs";
    my $stamp = sha_files("$dir/pnpm-lock.yaml", "$dir/package.json", "$dir/.npmrc") . ' ' . sha_files(sort @ws)
              . " $nodev pnpm\@$ver install --frozen-lockfile";
    return if slurp("$dir/node_modules/.rr-deps-stamp") eq $stamp;    # warm: these packages are there
    $setup_kind = 'cold';
    print STDERR "rrun: pnpm\@$ver install --frozen-lockfile  (in ./$rel; this worker's store ~/rr/pnpm-store)\n";
    my $rc = supervise(spawn(["$tools/bin/pnpm", 'install', '--frozen-lockfile', "--store-dir=$ROOT/pnpm-store",
                              '--config.confirm-modules-purge=false', '--reporter=append-only'],
                             $env, $dir, "$tmp/npm.log"));
    return if $lost || $intr;
    deps_failed("pnpm install --frozen-lockfile", $rel, $rc) if $rc;
    write_file("$dir/node_modules/.rr-deps-stamp", $stamp);
}

# --------------------------------------------------------------------- repo policy + Postgres lane
# 2026-11-13 (rd_common rr_pg_lanes; header repo_policy, pg_lane). A repo under the policy, on EVERY
# command: policy_env drops every client-sent *DATABASE_URL* / PG* name and the strip_env globs (the
# client already did; this is the authority) and sets the spec's env; policy_files, before any install
# script runs, refuses (65) an env file the client sent and walks the whole mirror (not node_modules /
# .git) for .env* (not *.example / *.sample / *.template): a tracked one refuses (65), an ignored
# leftover is deleted. The lane (pg_lane) adds, all BEFORE GO: a fresh container (pg_up: name
# rr-pg-<run id>, its id from --cidfile, this run's rdocker.rrun label, tmpfs data, published on
# 127.0.0.1 only; not answering = 70, never ran), DATABASE_URL = postgres://user:${password}@127.0.0.1:
# <port>/db, the setup steps in the mirror root with GITHUB_ENV = a private file (output to a log;
# only a userinfo-redacted tail is shown on failure; a failed step = 79), then app_url_env must read
# EXACTLY postgres(ql)://<app_role>:<pw>@127.0.0.1:<port>/<db> (no query, no fragment) or the run is
# refused (65). policy_final, the last look before GO: only those exact URLs, no other DB URL name.
# pg_down (finish) removes the container by its id, only after checking it carries this run's label,
# and says so when that fails; it is never KEPT. The app role's password is made per run by the setup
# step, exists only in that container (loopback, tmpfs) and dies with it; values are never printed.
my ($pg_id, $pg_port);
sub is_env_name { my ($n) = @_; $n =~ s{.*/}{}; $n =~ /^\.env/ && $n !~ /\.(?:example|sample|template)$/ }
sub redact_urls { (my $s = $_[0] // '') =~ s{([A-Za-z][A-Za-z0-9+.-]*://)[^\s/@'"]*@}{$1****@}g; $s }
sub show_tail {    # the last $n lines of a log, userinfo redacted
    my ($path, $n) = @_;
    my @l = grep { length } split /\n/, slurp($path);
    print STDERR map { '  ' . redact_urls($_) . "\n" } @l > $n ? @l[-$n .. -1] : @l;
}

sub check_policy {
    my ($p) = @_;
    my $word = qr/^[A-Za-z0-9_]{1,63}$/;
    my $name = qr/^[A-Za-z_][A-Za-z0-9_]*$/;
    fail("bad repo_policy", 65) unless ref $p eq 'HASH';
    ($p->{$_} // '') =~ $word or fail("bad repo_policy $_", 65) for qw(user password db app_role);
    ($p->{app_url_env} // '') =~ $name or fail("bad repo_policy app_url_env", 65);
    ($p->{image} // '') =~ m{^[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9._-]+$} or fail("bad repo_policy image", 65);
    $p->{$_} //= [] for qw(setup strip_env);
    $p->{env} //= {};
    fail("bad repo_policy setup", 65) unless ref $p->{setup} eq 'ARRAY'
        && !grep { ref ne 'ARRAY' || !@$_ || grep { ref || !length || /\0/ } @$_ } @{ $p->{setup} };
    fail("bad repo_policy env", 65) unless ref $p->{env} eq 'HASH'
        && !grep { !/$name/ || ref $p->{env}{$_} || $p->{env}{$_} =~ /\0/ || /DATABASE_URL/i } keys %{ $p->{env} };
    fail("bad repo_policy strip_env", 65)
        unless ref $p->{strip_env} eq 'ARRAY' && !grep { ref || !/^[A-Za-z_*][A-Za-z0-9_*]*$/ } @{ $p->{strip_env} };
}

sub policy_env {
    my ($env) = @_;
    my $p = $h{repo_policy};
    my @strip = map { (my $g = quotemeta) =~ s/\\\*/.*/g; qr/^$g$/ } @{ $p->{strip_env} };
    for my $k (keys %$env) {
        delete $env->{$k} if $k =~ /DATABASE_URL/i || $k =~ /^PG/i || grep { $k =~ $_ } @strip;
    }
    $env->{$_} = $p->{env}{$_} for keys %{ $p->{env} };
}

sub policy_files {
    my @sent = grep { is_env_name($_) } map { $_->[0] } @overlay;
    fail("refusing: env file(s) were sent (" . join(', ', @sent) . "); this repo's runs never take one", 65) if @sent;
    run_cmd("$tmp/envls", 'git', '-C', $mirror, 'ls-files', '-z', '--', ':(glob)**/.env*') == 0
        or fail("git ls-files failed in the mirror");
    my %tracked = map { $_ => 1 } split /\0/, slurp("$tmp/envls");
    my @found;
    File::Find::find({ no_chdir => 1, preprocess => sub { grep { $_ ne 'node_modules' && $_ ne '.git' } @_ },
                       wanted => sub { push @found, $_ if (-f $_ || -l $_) && is_env_name($_) } }, $mirror);
    for my $f (sort @found) {
        my $rel = substr($f, length("$mirror/"));
        fail("refusing: this repo tracks env file $rel; its pool runs never take one", 65) if $tracked{$rel};
        unlink $f or fail("could not remove a leftover $rel from the mirror: $!", 65);
        print STDERR "rrun: removed a leftover $rel from the worker's mirror (this repo's runs never take env files)\n";
    }
}

sub db_url_ok { my ($u, $port) = @_; my $p = $h{repo_policy};
    defined $u && defined $port && $u eq "postgres://$p->{user}:$p->{password}\@127.0.0.1:$port/$p->{db}" }
sub app_url_ok { my ($u, $port) = @_; my $p = $h{repo_policy};
    defined $u && defined $port
        && $u =~ m{\Apostgres(?:ql)?://\Q$p->{app_role}\E:[A-Za-z0-9_-]{16,128}\@127\.0\.0\.1:\Q$port\E/\Q$p->{db}\E\z} }

sub pg_up {
    my ($env) = @_;
    my $p = $h{repo_policy};
    my $sh = <<'SH';
#!/bin/sh
# rrun db lane: start this run's Postgres and wait until it answers (generated; deleted when the run ends)
D='@REAL@' N='@NAME@' U='@USER@' B='@DB@'
"$D" run -d --cidfile '@TMP@/pg.cid' --name "$N" --label 'rdocker.rrun=@LABEL@' --label rdocker.pg-lane=1 \
  -e POSTGRES_USER="$U" -e POSTGRES_PASSWORD='@PW@' -e POSTGRES_DB="$B" \
  -p 127.0.0.1::5432 --tmpfs /var/lib/postgresql/data --shm-size 256m '@IMAGE@' \
  -c fsync=off -c synchronous_commit=off -c full_page_writes=off >/dev/null || exit 1
C=$(cat '@TMP@/pg.cid')
end=$(( $(date +%s) + @WAIT@ ))
until "$D" exec "$C" pg_isready -q -h 127.0.0.1 -p 5432 -U "$U" -d "$B"; do
  [ "$(date +%s)" -ge "$end" ] && { echo "postgres did not answer within @WAIT@ s" >&2; "$D" logs --tail 20 "$C" >&2; exit 1; }
  sleep 0.5
done
P=$("$D" port "$C" 5432/tcp | sed -n 's/^127\.0\.0\.1:\([0-9][0-9]*\)$/\1/p' | head -n 1)
[ -n "$P" ] || { echo "no 127.0.0.1 port published for $N" >&2; exit 1; }
until '@PERL@' -MIO::Socket::INET -e 'exit(IO::Socket::INET->new(PeerAddr => "127.0.0.1", PeerPort => $ARGV[0], Timeout => 1) ? 0 : 1)' "$P"; do
  [ "$(date +%s)" -ge "$end" ] && { echo "127.0.0.1:$P did not answer within @WAIT@ s" >&2; exit 1; }
  sleep 0.5
done
echo "$P" > '@TMP@/pg.port'
SH
    for ($REAL_DOCKER, $^X, $tmp) { fail("db lane: path must not contain a quote", 65) if /'/ }
    my $name = 'rr-pg-' . ($run_id // $label);
    my %v = (REAL => $REAL_DOCKER, NAME => $name, USER => $p->{user}, DB => $p->{db}, LABEL => $label,
             PW => $p->{password}, IMAGE => $p->{image}, WAIT => 120, PERL => $^X, TMP => $tmp);
    $sh =~ s/\@([A-Z]+)\@/$v{$1}/g;
    write_file("$tmp/pg-up", $sh);
    print STDERR "rrun: db lane: starting a run-local $p->{image} on this worker\n";
    my $rc = supervise(spawn(['/bin/sh', "$tmp/pg-up"], $env, $tmp, "$tmp/pg.log"));
    ($pg_id) = slurp("$tmp/pg.cid") =~ /^([0-9a-f]{64})\s*$/;    # set once created: cleanup by this id only
    return if $lost || $intr;
    my ($port) = slurp("$tmp/pg.port") =~ /^(\d{1,5})$/m;
    if ($rc || !$port || !$pg_id) {
        show_tail("$tmp/pg.log", 20);
        fail("the run-local Postgres ($p->{image}) did not come up on this worker; the command was not started", 70);
    }
    $env->{DATABASE_URL} = "postgres://$p->{user}:$p->{password}\@127.0.0.1:$port/$p->{db}";
    my $gh = "$tmp/pg.ghenv";
    my %senv = (%$env, GITHUB_ENV => $gh);
    my $i = 0;
    for my $step (@{ $p->{setup} }) {
        my $log = "$tmp/pg-step" . $i++ . ".log";
        write_file($gh, '');
        my $t0 = time;
        my $src = supervise(spawn($step, \%senv, $mirror, $log));
        return if $lost || $intr;
        if ($src) {
            show_tail($log, 25);
            fail(sprintf("db lane: `%s` failed on the worker (exit %d); the command was not started",
                         join(' ', @$step), $src), 79);
        }
        print STDERR sprintf("rrun: db lane: %s ok (%.0fs)\n", join(' ', @$step), time - $t0);
    }
    my $k = $p->{app_url_env};
    my ($app) = (map { /^\Q$k\E=(.*)$/ ? $1 : () } split /\n/, slurp($gh))[-1];
    unlink $gh;
    fail("refusing the db lane: the setup steps did not provide $k (the tests that need it would skip "
       . "silently); the command was not started", 65) unless defined $app;
    fail("refusing the db lane: $k is not exactly this run's Postgres ($p->{app_role} on 127.0.0.1:$port/"
       . "$p->{db}, no query); the command was not started", 65) unless app_url_ok($app, $port);
    $env->{$k} = $app;
    $pg_port = $port;
    print STDERR "rrun: db lane: ready - DATABASE_URL and $k point at this run's Postgres "
               . "(127.0.0.1:$port on the worker, removed when the run ends)\n";
}

sub policy_final {    # the last look before GO: only this run's exact DB URLs
    my ($env) = @_;
    my $p = $h{repo_policy};
    my %ok;
    if ($h{pg_lane}) {
        fail("refusing: DATABASE_URL is not exactly this run's Postgres", 65) unless db_url_ok($env->{DATABASE_URL}, $pg_port);
        fail("refusing: $p->{app_url_env} is not exactly this run's Postgres", 65)
            unless app_url_ok($env->{ $p->{app_url_env} }, $pg_port);
        %ok = (DATABASE_URL => 1, $p->{app_url_env} => 1);
    }
    my @extra = sort grep { /DATABASE_URL/i && !$ok{$_} } keys %$env;
    fail("refusing: " . join(', ', @extra) . " would reach the command; only rrun sets this repo's DB URLs", 65) if @extra;
}

sub pg_down {
    return unless defined $pg_id && $role ne 'follower' && -x $REAL_DOCKER;
    my $id = $pg_id;
    undef $pg_id;
    open(my $ph, '-|', $REAL_DOCKER, 'inspect', '-f', '{{index .Config.Labels "rdocker.rrun"}}', $id) or return;
    my $lab = do { local $/; <$ph> } // '';
    close $ph;
    my $irc = $?;
    chomp $lab;
    if ($irc) {    # gone already (or the engine is down: then the doctor reaps it by its label)
        print STDERR "rrun-runner: db lane container " . substr($id, 0, 12) . " could not be inspected for removal\n"
            if run_cmd('/dev/null', $REAL_DOCKER, 'container', 'inspect', $id) == 0;
        return;
    }
    if ($lab ne $label) {
        print STDERR "rrun-runner: not removing container " . substr($id, 0, 12) . ": it is not this run's\n";
        return;
    }
    run_cmd('/dev/null', $REAL_DOCKER, 'rm', '-f', '-v', $id) == 0
        or print STDERR "rrun-runner: could not remove the db lane container " . substr($id, 0, 12)
                      . " (rdocker.rrun label: the doctor reaps it once the run is gone)\n";
}

# ------------------------------------------------------------------------------- process
# $out: undef = inherit our stdout/stderr; a path = both into that file; 'RELAY' = two fresh pipes
# whose read ends are returned (pid, stdout_r, stderr_r) for supervise() to relay. The command never
# gets the ssh channel itself: a leftover child (even one that left our process group) can then
# hold only our pipe, which we stop reading, never the laptop's ssh session.
sub spawn {
    my ($argv, $env, $cwd, $out) = @_;
    my $relay = defined $out && $out eq 'RELAY';
    my ($or, $ow, $er, $ew);
    if ($relay) { pipe($or, $ow) && pipe($er, $ew) or fail("pipe: $!") }
    my $pid = fork // fail("fork: $!");
    if ($pid) {
        return $pid unless $relay;
        close $ow; close $ew;
        return ($pid, $or, $er);
    }
    $SIG{$_} = 'DEFAULT' for qw(INT TERM HUP PIPE);    # ignored signals would survive exec
    setsid();                                          # own session + group: the only group we signal
    open STDIN, '<', '/dev/null';
    if ($relay) {
        close $or; close $er;
        open STDOUT, '>&', $ow; open STDERR, '>&', $ew; close $ow; close $ew;
    } elsif ($out) { open STDOUT, '>', $out; open STDERR, '>&', \*STDOUT }
    chdir $cwd or do { print STDERR "rrun-runner: chdir $cwd: $!\n"; _exit(127) };
    %ENV = %$env;
    { no warnings "exec"; exec { $argv->[0] } @$argv }
    print STDERR "rrun-runner: $argv->[0]: $!\n";
    _exit(127);
}

# Reap without blocking. A pid is only ever signalled while this says it is unreaped, so a
# recycled pid/pgid can never be hit.
sub alive {
    my ($pid) = @_;
    return 0 if exists $reaped{$pid};
    my $w = waitpid($pid, WNOHANG);
    return 1 if $w == 0;
    $reaped{$pid} = $w == $pid ? $? : 0;
    0;
}

sub signal_group { my ($pid, $sig) = @_; kill($sig, -$pid) || kill($sig, $pid) if alive($pid) }
# After the leader is reaped its group id stays reserved while any member lives (a pid is never
# reused as long as a process group of that id exists), so signalling -$pid then is safe.
sub group_alive { kill(0, -$_[0]) }
sub num_or { my ($v, $d) = @_; defined $v && !ref $v && $v =~ /^\d+(\.\d+)?$/ ? $v + 0 : $d }

# Copy everything readable from the relay pipes to our stdout/stderr (whole writes: a short write to
# a slow ssh is finished, never dropped). A pipe at EOF is closed and forgotten.
sub write_all {
    my ($fh, $data) = @_;
    while (length $data) {
        my $n = syswrite($fh, $data);
        return unless defined $n;    # the laptop is gone (EPIPE): stdin EOF ends the run
        substr($data, 0, $n, '');
    }
}
sub io_wait {
    my ($secs, $pipes) = @_;
    my $sel = IO::Select->new;
    $sel->add(\*STDIN) if $stdin_open;
    $sel->add($_->[0]) for values %$pipes;
    return sleep $secs unless $sel->count;
    for my $fh ($sel->can_read($secs)) {
        if (fileno($fh) == fileno(STDIN)) { read_stdin(); next }
        my $fd = fileno $fh;
        my $n = sysread($fh, my $buf, 65536);
        if ($n) { write_all($pipes->{$fd}[1], $buf); next }
        close $fh;
        delete $pipes->{$fd};
    }
}

# Wait for the command (or an npm step) while pumping the laptop stream: Ctrl-C lines go to its
# group, a lost laptop TERMs it (KILL 10 s later). With `relay` (the command): its output is copied
# through, `timeout` caps its wall-clock time (TIMEOUT status, rc 124), and once the main process has
# exited, leftover members of its group get `grace` seconds to close the pipes and go away before the
# group is TERMed, KILLed 10 s later, and checked empty; then we stop reading, whatever still holds a
# pipe. Silence never kills: only the cap (timeout), a lost laptop, Ctrl-C or the main's exit do.
sub supervise {
    my ($pid, %o) = @_;
    local $supervising = 1;
    my %pipes = map { (fileno($_->[0]) => $_) } @{ $o{relay} || [] };
    my $relay = %pipes ? 1 : 0;
    my ($term_at, $exit_at, $gterm_at, $gkill_at);
    my $t0 = time;
    while (1) {
        keeper_poll() if $role eq 'keeper';
        my $up = alive($pid);
        if ($up) {
            while ($intr > $intr_done) { $intr_done++; signal_group($pid, 'INT') }
            $lost = 1 if client_lost();
            if ($o{timeout} && !$timed_out && time - $t0 > $o{timeout}) {
                $timed_out = 1;
                status(sprintf 'TIMEOUT %d', $o{timeout});
            }
            if (($lost || $timed_out) && !$term_at) { signal_group($pid, 'TERM'); $term_at = time }
            signal_group($pid, 'KILL') if $term_at && time - $term_at > 10;    # skipped once reaped
        } else {
            last unless $relay;
            $exit_at //= time;
            # nobody to relay to any more (a keeper relays into the spool: never "gone" by itself)
            my $gone = $role eq 'keeper' ? 0 : client_lost();
            my $grace = $gone || $lost || $killed || $timed_out || $intr > $intr_done ? 0 : $o{grace} // 10;
            my $grp = group_alive($pid);
            last if !%pipes && !$grp;
            if (time - $exit_at >= $grace) {
                # TERM the group (already done when the cap / a lost laptop stopped the main), KILL
                # what is left 10 s later, then make sure the group is gone before the slot is freed
                if (!$gterm_at) { kill('TERM', -$pid) if $grp && !$term_at; $gterm_at = $term_at // time }
                elsif (!$gkill_at && time - $gterm_at >= 10) { kill('KILL', -$pid) if $grp; $gkill_at = time }
                if ($gkill_at && (!$grp || time - $gkill_at > 5)) {
                    print STDERR "rrun-runner: process group $pid survived SIGKILL; leaving it\n" if $grp;
                    last;    # whatever still holds a pipe (it left the group): stop reading
                }
            }
        }
        $relay ? io_wait(0.1, \%pipes) : pump(0.1);
    }
    close $_->[0] for values %pipes;
    return $EX_TIMEOUT if $timed_out && $relay;
    my $s = $reaped{$pid};
    $s & 127 ? 128 + ($s & 127) : $s >> 8;
}

# ------------------------------------------------------------------------- detached runs
# (protocol at the top). Every spool file is created O_EXCL | O_NOFOLLOW: tested code can write ~/rr
# and could plant a symlink there; a run id that is already in use is refused, never reused.
sub spool_dir {
    my $d = "$ROOT/spool";
    fail("$d is a symlink; refusing (remove it)", 65) if -l $d;
    mkdir $d, 0700 unless -d $d;
    -d $d or fail("mkdir $d: $!");
    $d;
}
sub sp { "$ROOT/spool/$run_id.$_[0]" }
sub spool_new {
    my ($ext, $flags) = @_;
    sysopen(my $fh, sp($ext), ($flags // O_WRONLY) | O_CREAT | O_EXCL | O_NOFOLLOW, 0600)
        or fail("run $run_id: spool $ext: $!", 65);
    $fh;
}

# At READY: the lock (held from here until the keeper is done) and the control file.
sub spool_begin {
    spool_dir();
    $spool_fh = spool_new('lock', O_RDWR);
    flock($spool_fh, LOCK_EX | LOCK_NB) or fail("run $run_id: lock: $!");
    close spool_new('ctl');
}

# New INT / KILL lines in <id>.ctl (appended by a follower) -> $intr / $killed.
sub ctl_read {
    my $f = sp('ctl');
    return if -l $f || (-s $f // 0) <= $ctl_off;
    sysopen(my $fh, $f, O_RDONLY | O_NOFOLLOW) or return;
    sysseek($fh, $ctl_off, 0);
    sysread($fh, my $buf, 4096);
    while ($buf =~ s/^([^\n]*)\n//) {
        my $l = $1;
        $ctl_off += length($l) + 1;
        int_line($1) if $l =~ /^INT( 1)?$/;
        next unless $l eq 'KILL';
        # the answer a kill attach waits for (signed: the command can write <id>.ctl too)
        ctl_append("KILLED " . rc_mac("$run_id killed") . "\n") if $role eq 'keeper' && !$killed;
        $killed = 1;
    }
}
# -> true once the whole line is in <id>.ctl
sub ctl_append {
    my $f = sp('ctl');
    return 0 if -l $f;
    sysopen(my $fh, $f, O_WRONLY | O_APPEND | O_NOFOLLOW) or return 0;
    (syswrite($fh, $_[0]) // 0) == length $_[0];
}

# The keeper, each supervise tick: client lines, the heartbeat file, and a touch of its own spool files
# every 5 min (a live run's spool never looks older than 1 h to a pruner).
sub keeper_poll {
    ctl_read();
    my $hb = sp('hb');
    my $m = -l $hb ? undef : (Time::HiRes::stat($hb))[9];    # sub-second: the client's last heartbeat
    if (defined $m && $m > $last_hb) { away_add($m); $last_hb = $m }
    if (time - $touched > 300) {
        $touched = time;
        utime(undef, undef, grep { !-l } map { sp($_) } qw(lock out err));
    }
}

# runs.log away_s: the keeper's seconds without a client - every heartbeat gap longer than hb_timeout.
sub away_add { my $gap = $_[0] - $last_hb; $away += $gap if $gap > hb_timeout() }

# Does a keeper (or the runner before GO) still hold <id>.lock?
sub keeper_alive {
    my $f = sp('lock');
    return 0 if -l $f;
    sysopen(my $fh, $f, O_RDONLY | O_NOFOLLOW) or return 0;
    my $free = flock($fh, LOCK_SH | LOCK_NB);
    close $fh;
    !$free;
}

sub rc_mac { Digest::SHA::hmac_sha256_hex($_[0], $nonce) }
sub write_rc {
    my ($rc) = @_;
    my $body = sprintf 'rc=%d timeout=%d docker=%d base=%d lost=%d', $rc, $timed_out ? num_or($h{timeout_s}, 0) : 0,
        -e "$tmp/docker.used" ? 1 : 0, other_base(), $lost && !$killed && !$intr && !$timed_out ? 1 : 0;
    my $t = sp('rc.tmp');
    unlink $t if -l $t || -e _;
    my $fh = spool_new('rc.tmp');
    print {$fh} "$body mac=" . rc_mac("$run_id $body") . "\n";
    close $fh or fail("write rc: $!");
    rename $t, sp('rc') or fail("rename rc: $!");
    hold(sp('rc'));
}
# A result's mtime = when its client could last come back + 10 min (see the top).
sub hold {
    my $t = (sort { $b <=> $a } time, $last_hb + detach_grace())[0] + 600;
    utime($t, $t, $_[0]);
}
# -> {rc, timeout, docker, base, lost} once the keeper wrote a genuine result, else undef
sub read_rc {
    my $f = sp('rc');
    return undef if -l $f;
    return undef unless slurp($f) =~ /^(rc=(\d+) timeout=(\d+) docker=([01])(?: base=([01]))?(?: lost=([01]))?) mac=([0-9a-f]{64})\n?\z/;    # base, lost: absent from older keepers
    my ($body, $rc, $to, $dk, $base, $gone, $mac) = ($1, $2, $3, $4, $5, $6, $7);
    return $mac eq rc_mac("$run_id $body") ? { rc => $rc, timeout => $to, docker => $dk, base => $base, lost => $gone } : undef;
}

# After GO (run_id): fork the keeper, which owns everything from here on; we follow its spool.
sub detach {
    my ($argv, $env, $cwd) = @_;
    my %sp = map { ($_ => spool_new($_, O_WRONLY | O_APPEND)) } qw(out err hb);
    close delete $sp{hb};
    # hand-off: no INT / TERM / HUP may run finish() as an owner in either process until each one
    # knows its role (the parent must never clean up under the keeper)
    my ($block, $old) = (POSIX::SigSet->new(SIGINT, SIGTERM, SIGHUP), POSIX::SigSet->new);
    POSIX::sigprocmask(SIG_BLOCK, $block, $old) or fail("sigprocmask: $!");
    my $kpid = fork;
    if (!defined $kpid) { POSIX::sigprocmask(SIG_SETMASK, $old); fail("fork: $!") }
    if (!$kpid) {
        $role = 'keeper';
        $OWNER_PID = $$;
        POSIX::sigprocmask(SIG_SETMASK, $old);
        setsid();                         # no session of the ssh login: a lost link never reaches it
        open STDIN, '<', '/dev/null';
        open STDOUT, '>', '/dev/null';
        open STDERR, '>&', $sp{err};      # our own notes ("rrun-runner: ...") go out with its stderr
        ($stdin_open, $last_hb, $touched, $away) = (0, time, time, 0);
        write_slot_files() if $who;      # the slot's pid is ours now
        my ($c0, @r0) = (child_cpu(), rusage_children());
        mark_started() if $who;
        my ($pid, $o_r, $e_r) = spawn($argv, $env, $cwd, 'RELAY');
        my $rc = supervise($pid, relay => [[$o_r, $sp{out}], [$e_r, $sp{err}]],
                           grace => num_or($h{exit_grace}, 10), timeout => num_or($h{timeout_s}, 0));
        cpu_end($c0);
        peak_end(\@r0);
        open STDERR, '>', '/dev/null';    # the spool is final: nothing after the result
        close $_ for values %sp;
        write_rc($rc);
        return $rc;
    }
    $role = 'follower';
    POSIX::sigprocmask(SIG_SETMASK, $old);
    close $_ for values %sp;
    # the keeper holds the spool lock, the slot and the mirror now (the same open files: closing ours
    # keeps them locked)
    close $spool_fh;
    close $mirror_fh if $mirror_fh;
    close $lock_fh if $lock_fh;
    close $heavy_fh if $heavy_fh;
    status('STARTED');
    return follow(0, 0);
}

# A new session for a known run id: follow it, or say what became of it. NORUN ("it never started:
# safe to run it again") only from the runner's own signed record (<id>.norun, written when it gave up
# before GO); a missing spool, a lost record, anything unproven is GONE (the client: exit 75, no re-run).
sub norun_valid {
    my $f = sp('norun');
    return 0 if -l $f;
    my ($mac) = slurp($f) =~ /^norun mac=([0-9a-f]{64})\n?\z/ or return 0;
    $mac eq rc_mac("$run_id norun");
}
sub attach {
    $role = 'follower';
    spool_dir();
    return stop_run() if $h{kill};
    my ($end, $asked) = (time + 15, 0);
    while (1) {
        if (-e sp('out')) {               # it started (still running, or its result is there)
            status('ATTACHED');
            return follow($h{out_off}, $h{err_off});
        }
        if (norun_valid()) { status('NORUN'); return 0 }
        if (keeper_alive()) {             # the runner is still before GO: it must not start now
            ctl_append("KILL\n") unless $asked++;
            return gone("its runner did not answer before GO") if time > $end;
            sleep 0.2;
            next;
        }
        # no holder: one last look (the runner writes its record before it lets the lock go)
        next if -e sp('out') || norun_valid();
        return gone("no record of this run here (it may have run; its spool is gone)");
    }
}
sub gone { status("GONE $_[0]"); 70 }

# kill: 1 - the client's stop, sent on a fresh link after the first one died. KILLED only once the
# keeper answered the KILL in <id>.ctl, or the run is over (a signed result or NORUN is there).
sub stop_run {
    my ($end, $asked) = (time + 8, 0);
    my $ack = "KILLED " . rc_mac("$run_id killed");
    while (1) {
        if (read_rc() || norun_valid()) { status($asked ? 'KILLED' : 'KILLED ended'); return 0 }
        if ($asked && !-l sp('ctl') && slurp(sp('ctl')) =~ /^\Q$ack\E$/m) { status('KILLED'); return 0 }
        if (!keeper_alive()) {
            next if read_rc() || norun_valid();    # its record is written before the lock goes
            return gone("no record of this run here");
        }
        if (!$asked) {
            ctl_append("KILL\n") or do { status("NOKILL its control file cannot be written"); return 70 };
            $asked = 1;
        }
        if (time > $end) { status("NOKILL it did not answer within 8 s"); return 70 }
        sleep 0.2;
    }
}

sub set_nonblock { my $fl = fcntl($_[0], F_GETFL, 0) // 0; fcntl($_[0], F_SETFL, $_[1] ? $fl | O_NONBLOCK : $fl & ~O_NONBLOCK) }

# Relay <id>.out / <id>.err from byte offsets to our stdout / stderr until the keeper's result is in
# and every byte before it went out; meanwhile client heartbeats touch <id>.hb, INT / KILL go to
# <id>.ctl. Writes never block us (the client keeps being heard while its link is slow). -> the rc.
sub follow {
    my ($oo, $eo) = @_;
    my (%in, %pend);
    for (['out', $oo, \*STDOUT], ['err', $eo, \*STDERR]) {
        my ($k, $off, $dst) = @$_;
        my $fh;
        return gone("its output spool is missing") if -l sp($k) || !sysopen($fh, sp($k), O_RDONLY | O_NOFOLLOW);
        return gone("its output spool is shorter than what was already received") if (-s $fh // 0) < $off;
        sysseek($fh, $off, 0);
        ($in{$k}, $pend{$k}) = ([$fh, $dst], '');
    }
    set_nonblock($_, 1) for \*STDOUT, \*STDERR;
    my ($res, $stall) = (undef, time);
    while (1) {
        my $got = 0;
        for my $k (qw(out err)) {
            next if length $pend{$k} >= 262144;    # backpressure: the client reads slowly
            my $n = sysread($in{$k}[0], my $buf, 65536);
            if ($n) { $pend{$k} .= $buf; $got = 1 }
        }
        for my $k (qw(out err)) {
            next unless length $pend{$k};
            my $n = syswrite($in{$k}[1], $pend{$k});
            if ($n) { substr($pend{$k}, 0, $n, ''); $stall = time }
            elsif (!defined $n && !$!{EAGAIN} && !$!{EWOULDBLOCK}) { return 141 }    # the link is gone
        }
        my $pending = length($pend{out}) + length($pend{err});
        return 141 if $pending && time - $stall > $FOLLOW_STALL_S;
        # its client is gone (it beats every 15 s; one that sent KILL stops beating and waits for EXIT)
        return 141 if !$kill_sent && time - $last_hb > hb_timeout();
        if (!$got && !$pending) {
            last if $res;                  # the result, and every byte written before it
            $res = read_rc();
            next if $res;                  # one more pass for what was spooled just before it
            if (!keeper_alive()) {
                $res = read_rc() or return gone("its keeper ended without a result");
                next;
            }
        }
        my $r = IO::Select->new;
        $r->add(\*STDIN) if $stdin_open;
        my $w = IO::Select->new;
        $w->add($in{$_}[1]) for grep { length $pend{$_} } qw(out err);
        my ($rd) = IO::Select->select($r, $w, undef, $got ? 0 : 0.2);
        follow_stdin() if $rd && @$rd;
    }
    set_nonblock($_, 0) for \*STDOUT, \*STDERR;
    status(sprintf 'TIMEOUT %d', $res->{timeout}) if $res->{timeout};
    status('DOCKER') if $res->{docker};
    status('BASE') if $res->{base};
    return gone("the worker stopped it: a restart there, or its doctor") if $res->{lost};
    status("EXIT $res->{rc}");
    # the keeper still cleans up (env files, containers, the slot): the client's next run in this
    # worktree must not race it, so wait for it (<= 40 s; the client's backstop is 45 s)
    my $end = time + 40;
    sleep 0.2 while keeper_alive() && time < $end;
    status($_) for grep { /^KEPT [A-Za-z0-9._ -]+$/ } split /\n/, -l sp('end') ? '' : slurp(sp('end'));
    $res->{rc};
}
sub follow_stdin {
    my $n = sysread(STDIN, my $buf, 4096);
    if (!$n) { $stdin_open = 0; return }    # the link (or the client) went: the keeper decides
    $last_hb = time;
    my $hb = sp('hb');
    utime(undef, undef, $hb) unless -l $hb;
    ($inbuf .= $buf) =~ tr/.//d;
    while ($inbuf =~ s/^([^\n]*)\n//) {
        my $l = $1;
        next unless $l =~ /^(?:INT(?: 1)?|KILL)$/;
        my $ok = ctl_append("$l\n");
        $kill_sent = 1 if $ok && $l eq 'KILL';    # unrelayed: the idle cutoff ends us, the client's kill attach follows
    }
    $inbuf = substr($inbuf, -8) if length $inbuf > 8;
}

# Spool files of runs that ended 10 min ago, or untouched for 1 h with no keeper (keepers touch theirs).
sub spool_sweep {
    my $d = "$ROOT/spool";
    return if -l $d || !opendir(my $dh, $d);
    my %g;
    for (readdir $dh) { push @{ $g{$1} }, $_ if /^([0-9a-f-]{36})\.[a-z][a-z0-9.]*$/ }    # any kind, known or not
    my $now = time;
    for my $id (keys %g) {
        my $lk = "$d/$id.lock";
        if (!-l $lk && sysopen(my $fh, $lk, O_RDONLY | O_NOFOLLOW)) {
            my $free = flock($fh, LOCK_SH | LOCK_NB);
            close $fh;
            next unless $free;
        }
        my ($newest) = sort { $b <=> $a } map { (lstat "$d/$_")[9] // 0 } @{ $g{$id} };
        my $rcm = (lstat "$d/$id.rc")[9] // (lstat "$d/$id.norun")[9];
        next unless (defined $rcm && $now - $rcm > 600) || $now - $newest > 3600;
        unlink map { "$d/$_" } @{ $g{$id} };
    }
}

# ------------------------------------------------------------------------------------ end
sub finish {
    my ($rc) = @_;
    POSIX::_exit($rc // 70) if $$ != $OWNER_PID;    # a helper fork unwound into here: not ours to clean up
    return if $role eq 'follower';    # it owns nothing: the keeper (or nobody, on a reattach) cleans up
    local $SIG{$_} = 'IGNORE' for qw(INT TERM HUP USR1);    # cleanup must not be cut short
    eval { end_node_probe() };    # a signal during node_version(): its probe must not outlive us
    eval { delete_env_files(0) };
    eval { pg_down() };                # the lane's Postgres goes whatever the result (never KEPT)
    eval { containers($rc) } if $started;
    leave_waiters();
    unlink $own, $own =~ s/\.own$/.started/r if $own;
    if ($who) { unlink $who; close $lock_fh }
    close $heavy_fh if $heavy_fh;
    remove_tree($tmp) if $tmp;
    close $mirror_fh if $mirror_fh;    # the mirror is free (before any forked helper could inherit it)
    if ($spool_fh) {
        if ($role eq 'keeper') {      # what it kept, for the follower; then the lock goes (= done)
            eval { my $fh = spool_new('end'); print {$fh} map { "$_\n" } grep { /^KEPT / } @kstat; close $fh };
        } else {                      # never started (no GO): say so, signed, for a reattach
            eval { my $fh = spool_new('norun'); print {$fh} "norun mac=" . rc_mac("$run_id norun") . "\n"; close $fh; hold(sp('norun')) };
            unlink sp('ctl'), sp('lock');
        }
        close $spool_fh;
    }
    eval { tend_store() } if $store_work;
    eval { colima_stop_if_off() };
    away_add(time) if defined $away;    # a keeper that ends with nobody there
    eval { run_log($rc) };    # bookkeeping only: never changes the run's outcome
    eval { spool_sweep() } if defined $run_id && $role eq 'keeper';
}

# One line per run in $ROOT/log/runs.log (0600; dir 0700; one rotated generation, runs.log.1, past
# 5 MB): time, repo, worktree, commit, outcome, prepare/command seconds, then the first 120 chars
# of the argv with env-looking values redacted (-e X=.., --env=.., NAME=..). The header env is
# never logged. A test job fair_share capped ends with " [cpu_share=N --maxWorkers|env]" (after argv,
# so rd_pool's and the reporter's line parsers still match). Then (v2, 2026-11-11) a TAB and
# "run=<id|-> owner=<id|-> cls=<class|-> wait_s=<s> exit_reason=pass|fail|cap|stalled|lost|busy|refused|
# abandoned-setup|moved|warm", then (2026-11-11, same tab section, each field optional to readers)
# "setup=warm|spare|clone|cold|- pred_s=<s|-> client=<sha|-> pv=<pool_version|->", then (2026-11-12)
# "node=<major|->": the node major on the run's PATH (`node -v`, the one the NODE status reports), `-`
# when no slot was taken or node is missing. rd-steward compares it with fleet.json's pool_node_major.
# Then (2026-11-13, Phase C0) "lock_s=<s|-> slot_s=<s>": the two waits inside wait_s, apart - lock_s = the
# client's wait for a worktree lane on its Mac (header lock_s; `-` from an older client), slot_s = this
# runner's own wait for a slot (the same slot wait wait_s adds; a mirror-lock wait is in prepare_s).
# Then (2026-11-21) "spred_s=<s|->": the client's setup estimate before its overrun correction (header
# spred_s, rd_pool.setup_base) - rd_pool's probe compares a cold prepare_s with it (ev.sover).
# Then (2026-11-25) "cpu_s=<s|->": the command's measured CPU (a lower bound; see child_cpu above), `-` when
# not measured. Then "away_s=<s|->": a detached run's seconds without a client (away_add), `-` without a keeper.
# Then "peak_mb=<MB|->": the command's largest process (peak_end), `-` when not measured. Then
# "wgate=full|spare|gap|heavy|mem|cap|-": what the slot wait last waited on (take_slot): every slot held,
# no spare room (load / free memory), the spare growth gap, no heavy slot, need_gb not free, slots.cap /
# conc_max; `-` when it never waited. Then "placed=forced|routed|-": header placed - forced = the
# user pinned the worker (rrun --host / RRUN_HOST: rd-measure --worker-value leaves it out of its verdict),
# routed = the pool chose it, `-` from a client that sends none. Then "guess=<s>/<base>|-": the client's second
# estimate of the command here, and before this worker's speed factor (rd_pool.history_guess; wait_key).
# Truthful labels (2026-11-11; every reader - rd_pool's PROBE, rd-doctor, rd-steward, the reporter -
# accepts them): before GO, a client that left is `abandoned-setup` (it gave up or was killed during
# the prepare or the slot wait), or `moved` when it said MOVE first (a deliberate re-plan elsewhere);
# `lost rc=N` is only a started command whose client never came back (a detached keeper that
# outlived detach_hb_s without a heartbeat or a reattach). Rows written before this used bare `lost`
# (and `interrupted`) for the pre-GO cases: readers treat a bare `lost` / `interrupted` (no rc) as
# abandoned-setup, never as a lost job.
# Every parser anchors each field to the next one (the reporter: `^time repo= wt= sha= outcome=
# prepare_s= cmd_s= argv=(.*)$`; rd_pool's probe: `outcome=... cmd_s= argv=(.*)$`), so the only place
# new fields cannot break one is the end; the tab (never inside argv: redact_argv turns control
# characters into spaces) lets a parser cut them off exactly. wait_s = waited_s from the client
# (worktree lock, other workers) + this runner's slot wait. "stalled" is reserved (no stall kill yet).
# Tested code can write ~/rr: a planted symlink/hardlink at the log is replaced, never written through.
sub run_outcome {
    my ($rc) = @_;
    if ($started) {
        return $timed_out ? "timeout rc=$rc" : $killed ? "interrupted rc=$rc" : $lost ? "lost rc=$rc"
             : $intr ? "interrupted rc=$rc" : "rc=$rc";
    }
    return 'deps-failed' if $rc == $EX_DEPS;
    return $moved ? 'moved' : 'busy' if $rc == 73;
    return "refused rc=$rc" if $rc == 65 || $rc == 69;
    return 'warm' if $h{warm} && defined $t_ready && ($rc == 130 || $lost);    # rd_warm stops at READY
    return 'abandoned-setup' if $rc == 130 || $lost || $intr;    # (moved: only ever with 73, moved_out)
    "error rc=$rc";
}
sub exit_reason {
    my ($rc) = @_;
    return $timed_out ? 'cap' : $lost && !$killed ? 'lost' : $rc == 0 ? 'pass' : 'fail' if $started;
    return $unavail ? 'refused' : $moved ? 'moved' : 'busy' if $rc == 73;
    return 'refused' if $rc == 65 || $rc == 69;
    return 'warm' if $h{warm} && defined $t_ready && ($rc == 130 || $lost);
    return 'abandoned-setup' if $rc == 130 || $lost || $intr;    # (moved: only ever with 73, moved_out)
    'fail';    # deps-failed, runner error
}
# A header value for the runs.log row, or `-`: a refusal (an earlier check failed) logs a header whose
# later fields were never validated - a space, tab or newline there would break the row for every parser.
sub logv {
    my ($k, $re) = @_;
    my $v = $h{$k};
    defined $v && !ref $v && $v =~ $re ? $v : '-';
}
sub log_fields {
    my ($rc, $now) = @_;
    my $slot_wait = defined $t_wait0 ? ($t_slot // $now) - $t_wait0 : 0;
    (my $owner = $owner_id // '-') =~ tr/ \t/__/;
    my $setup = $setup_kind // (defined $t_ready ? 'warm' : '-');
    my $lock_s = defined $h{lock_s} ? sprintf('%.1f', $h{lock_s}) : '-';
    sprintf "\trun=%s owner=%s cls=%s wait_s=%.1f exit_reason=%s setup=%s pred_s=%s client=%s pv=%s node=%s lock_s=%s slot_s=%.1f spred_s=%s cpu_s=%s away_s=%s peak_mb=%s wgate=%s placed=%s guess=%s",
        $run_id // '-', $owner, defined $h{job_cls} ? logv('job_cls', qr/^[a-z]+\z/) : logv('cls', qr/^[a-z]+\z/),
        num_or($h{waited_s}, 0) + $slot_wait, exit_reason($rc), $setup, logv('pred_s', qr/^\d{1,7}(\.\d+)?\z/),
        logv('client', qr/^[0-9a-f]{7,40}\z/), logv('pool_version', qr/^\d{1,6}\z/), $node_major // '-',
        $lock_s, $slot_wait, logv('spred_s', qr/^\d{1,7}(\.\d+)?\z/), defined $cpu_s ? sprintf('%.1f', $cpu_s) : '-',
        defined $away ? sprintf('%.1f', $away) : '-', $peak_mb // '-', $wgate // '-', logv('placed', qr/^(forced|routed)\z/),
        logv('guess', qr{^[\d.]+/[\d.]+\z});
}

# Version guarantee (layer 2): $ROOT/pool_version holds the highest pool_version any client that ran
# a job here declared. The read-max-replace runs under a flock on the stable $ROOT/pool_version.lock,
# so two such clients declaring 2 and 3 at once never leave 2 behind (a pre-2026-11-11 writer ignores
# the lock: an accepted rollout gap, closed by autopull). -> the value there now, or undef when it is
# unknown (a symlink, an unreadable file, a lock that cannot be taken and no readable value): the
# client then proceeds with a warning (fail open). Never through a symlink.
sub raise_pool_version {
    my $want = $h{pool_version};
    # ~/rr may itself be a symlink on purpose (nickmbp: rr -> rr.noindex keeps Spotlight out):
    # resolve the root once, then refuse only a symlinked version or lock FILE.
    my $root = $ROOT;
    if (-l $root) { require Cwd; $root = Cwd::abs_path($root); return undef unless defined $root && -d $root }
    my $f = "$root/pool_version";
    return undef if -l $f;
    my $read = sub { my ($v) = slurp($f) =~ /^\s*(\d+)\s*$/; defined $v ? $v + 0 : (-e $f ? undef : 0) };
    my $lk = "$f.lock";
    my $lfh;
    eval { mk($ROOT) };
    unless (!-l $lk && sysopen($lfh, $lk, O_RDWR | O_CREAT | O_NOFOLLOW, 0644) && flock($lfh, LOCK_EX)) {
        # cannot raise it now: report a real number only; a missing file here is unknown, not 0
        my ($v) = slurp($f) =~ /^\s*(\d+)\s*$/;
        return defined $v ? $v + 0 : undef;
    }
    my $have = $read->();
    if (defined $have && defined $want && $want > $have) {
        my $t = "$f.$$.tmp";
        unlink $t;
        if (sysopen(my $fh, $t, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0644)) {
            print {$fh} "$want\n";
            close $fh;
            if (rename $t, $f) { $have = $want } else { unlink $t }
        }
    }
    close $lfh;    # releases the lock
    $have;
}

# A background prepare (rd_warm, header warm): nice 19 and, on Linux, the idle I/O class, inherited by
# the git checkout and npm install below - a warm never competes with a job for CPU or the disk.
# An ordinary job (not a dev push, header priority) runs at nice ORDINARY_NICE, and so does everything it
# starts: on a crowded worker a push gate (nice 0) gets the CPU first, and nothing stops or sits idle
# (2026-12-24: a safe-push guard tier crawled for 20+ min on trialvm beside 7 ordinary jobs at load 32).
# Never lowers a niceness that is already higher.
use constant ORDINARY_NICE => 4;
sub yield_to_push {
    my $now = getpriority(0, 0);
    eval { setpriority(0, 0, ORDINARY_NICE) } if defined $now && $now < ORDINARY_NICE;
}

sub idle_priority {
    eval { setpriority(0, 0, 19) };
    if ($OS eq 'linux') {
        my ($io) = grep { -x } qw(/usr/bin/ionice /bin/ionice);
        system($io, '-c', '3', '-p', $$) if $io;
    }
}

sub redact_argv {
    my @out;
    my $val = 0;
    for my $a (@{ $h{argv} // [] }) {
        if ($val) { push @out, '<redacted>'; $val = 0; next }
        if ($a eq '-e' || $a eq '--env') { push @out, $a; $val = 1; next }
        if ($a =~ /^(--env=|-e)(?=.*=)/s) { push @out, "$1<redacted>"; next }
        if ($a =~ /^(-*[A-Za-z_][A-Za-z0-9_-]*=)/) { push @out, "$1<redacted>"; next }
        push @out, $a;
    }
    (my $s = join ' ', @out) =~ s/[\x00-\x1f\x7f]/ /g;
    length $s > 120 ? substr($s, 0, 120) . '...' : $s;
}

# $ROOT/log/<name> open for appending (rotated to <name>.1 past 5 MB), or undef.
sub log_open {
    my ($name) = @_;
    my $dir = "$ROOT/log";
    return undef if -l $dir;
    mkdir $dir, 0700 unless -d $dir;
    chmod 0700, $dir;
    my $f = "$dir/$name";
    my @st = lstat $f;
    rename $f, "$f.1" if @st && -f _ && $st[7] > 5_000_000;
    @st = lstat $f;
    unlink $f if @st && (!-f _ || $st[3] != 1);    # symlink, hardlink or other: replace it
    my $fh;
    sysopen($fh, $f, O_WRONLY | O_APPEND | O_CREAT | O_NOFOLLOW | O_NONBLOCK, 0600) ? $fh : undef;
}
sub run_log {
    my ($rc) = @_;
    my $now = time;
    my $fh = log_open('runs.log') or return;
    my $id = sub { my ($v, $re) = @_; defined $v && !ref $v && $v =~ $re ? $v : '?' };
    my $secs = sub { defined $_[0] && defined $_[1] ? sprintf('%.1f', $_[1] - $_[0]) : '-' };
    printf {$fh} "%s repo=%s wt=%s sha=%s outcome=%s prepare_s=%s cmd_s=%s argv=%s\n",
        POSIX::strftime('%Y-%m-%dT%H:%M:%S%z', localtime $now),
        $id->($h{repo_slug}, $SLUG), $id->($h{wt12}, $SLUG),
        substr($id->($h{sha}, qr/^[0-9a-f]{40}$/), 0, 12), run_outcome($rc),
        $secs->($t_slot, $t_ready // $now), $secs->($t_spawn, $t_spawn && $now),
        redact_argv() . ($cpu_note && $started ? " [$cpu_note]" : '') . log_fields($rc, $now);
    close $fh;
}

# This run's ONE compose project: rr<run12>-default, exported as COMPOSE_PROJECT_NAME (a job's own
# value is dropped) and enforced by the shim, which refuses any compose call that names a project
# (-p / --project-name in any form, anywhere in its argv). No argv parsing to get wrong: a job can
# never address another run's stack, and cleanup has exactly one project to find.
sub compose_project { 'rr' . substr($label, 0, 12) . '-default' }

# -> [id, rdocker.keep] of every container / network / volume that is this run's: its rdocker.rrun
# label, or its compose project. Full ids only (--no-trunc; a short id could match another object's
# NAME, which docker resolves first); a volume's identity is its name.
sub run_listing {
    my ($kind, $objs) = @_;
    my $L = $kind eq 'volume' ? '{{.Name}}' : '{{.ID}}';
    my @ls = $kind eq 'container' ? ('ps', '-a', '--no-trunc') : $kind eq 'network' ? ('network', 'ls', '--no-trunc') : ('volume', 'ls');
    my $ok = $kind eq 'volume' ? qr/^[A-Za-z0-9][A-Za-z0-9_.-]*$/
        : $kind eq 'network' ? qr/^(?:[0-9a-f]{64}|[0-9a-z]{25})$/ : qr/^[0-9a-f]{64}$/;
    my (@out, %seen);
    for my $f ("label=rdocker.rrun=$label", $objs->{compose} ? 'label=com.docker.compose.project=' . compose_project() : ()) {
        open(my $ph, '-|', $REAL_DOCKER, @ls, '--filter', $f, '--format', "$L\t{{.Label \"rdocker.keep\"}}") or next;
        for (<$ph>) {
            chomp;
            my ($id, $keep) = split /\t/, $_, 2;
            push @out, [$id, $keep // ''] if defined $id && $id =~ $ok && !$seen{$id}++;
        }
        close $ph;
    }
    @out;
}

sub containers {
    my ($rc) = @_;
    return unless -x $REAL_DOCKER;
    my %objs = map { $_ => 1 } split /\n/, slurp("$tmp/docker.objs");    # what the shim saw this run make
    # never an rdocker.keep container: the job marked it to outlive the run
    my @names = map { $_->[0] } grep { !length $_->[1] } run_listing('container', \%objs);
    # the doctor that reaps kept containers does not know the account's own engine: nothing is kept there
    my $keep = ($h{keep_containers_on_fail} // 1) && $REAL_DOCKER ne "$OWN_TOOLS/docker";
    if ($rc == 0 || $lost || $intr || $killed || !$keep) {
        run_cmd('/dev/null', $REAL_DOCKER, 'rm', '-f', '-v', @names) if @names;
        for my $kind (grep { $objs{$_ eq 'network' ? 'net' : 'vol'} || $objs{compose} } qw(network volume)) {
            my @ids = map { $_->[0] } run_listing($kind, \%objs);
            run_cmd('/dev/null', $REAL_DOCKER, $kind, 'rm', @ids) if @ids;
        }
    }
    elsif (@names) { status('KEPT ' . join ' ', map { substr($_, 0, 12) } @names) }    # failed DBs stay for inspection; the janitor's idle rule reaps them
}

# The per-run docker shim (perl: core modules only, like this runner). Fail-closed ownership:
#   * labels what the run creates: `run` / `create` containers and `network|volume create` get
#     --label rdocker.rrun=<label> (the command has it as $RRUN_DOCKER_LABEL);
#   * every compose call runs as the run's one project (COMPOSE_PROJECT_NAME=rr<run12>-default, the
#     job's own value dropped); one that names a project (-p / --project-name, any form, anywhere in
#     its argv - fail closed, even a `-p` inside an exec'd command) is refused;
#   * every destructive spelling is normalised first - rm / container rm|remove / kill / stop /
#     restart, network rm|remove, volume rm|remove - and each target is resolved with inspect: only
#     the IMMUTABLE id of an object that is this run's (its label, or its compose project) is passed
#     to docker (a full 64-hex id; a volume's name). Another run's object is refused by name; an inspect
#     that fails for any reason but a clean "no such object" refuses the whole command; a missing object
#     is dropped (with -f silently, like docker); no targets at all goes to docker as it is (its own
#     usage error). Anything refused => exit 1; a docker killed by a signal => 128+signal, never 0;
#   * `container|network|volume prune` only with --filter label=<this run's label>; `system prune` never;
#   * after `run -d` waits (<= 5 s per port) until each published port answers;
#   * records what it saw ($tmp/docker.used: never cached; $tmp/docker.objs: net / vol / compose,
#     so the end-of-run cleanup looks for those too).
# Everything else is a plain exec of the real docker (absolute path). Paths go in hex-encoded.
# A job that runs the real docker by path, or a standalone docker-compose binary, is outside the shim
# (docker-compose still gets the run's COMPOSE_PROJECT_NAME).
sub write_shim {
    my ($path) = @_;
    my $sh = <<'SHIM';
#!/usr/bin/perl
# rrun per-run docker shim (generated; deleted when the run ends). See rr_runner.pl write_shim.
use strict; use warnings; use IO::Socket::INET; use IO::Select; use Time::HiRes qw(sleep);
my $REAL = pack 'H*', '@REAL@';
my $UP = pack 'H*', '@UP@';
my $TMP = pack 'H*', '@TMP@';
my $LABEL = '@LABEL@';
my $PROJ = '@PROJ@';
my ($LK, $LV) = split /=/, $LABEL, 2;
sub add { my ($f, $line) = @_; open(my $fh, '>>', "$TMP/$f") or return; print {$fh} defined $line ? "$line\n" : ''; close $fh }
add('docker.used');
if ($UP ne '' && !-f "$UP.ok") { system($UP) == 0 or exit 73 }
my @a = @ARGV;
my %GV = map { $_ => 1 } qw(-c --context -H --host --config -l --log-level --tlscacert --tlscert --tlskey);
my $i = 0;
$i += $GV{$a[$i]} ? 2 : 1 while $i < @a && $a[$i] =~ /^-/;
my @g = @a[0 .. ($i > @a ? @a : $i) - 1];
my $obj = $a[$i] // '';
my $vi = $i;                      # index of the verb
if ($obj =~ /^(?:container|network|volume|system|image|builder)$/) { $vi = $i + 1 } else { $obj = 'container' }
my $verb = $a[$vi] // '';
# one spelling per destructive verb
my %NORM = (container => { rm => 'rm', remove => 'rm', kill => 'kill', stop => 'stop', restart => 'restart' },
            network => { rm => 'rm', remove => 'rm' }, volume => { rm => 'rm', remove => 'rm' });
my $op = $NORM{$obj} ? $NORM{$obj}{$verb} : undef;
sub real { { no warnings "exec"; exec { $REAL } $REAL, @_ } print STDERR "rrun docker shim: $REAL: $!\n"; exit 127 }
sub refuse {
    print STDERR "rrun: refused `" . join(' ', 'docker', @a) . "`: $_[0]. A job on a shared worker may only "
        . "remove, stop or kill what it created itself (label $LABEL); "
        . "other runs' databases live on this engine too.\n";
}
sub st { my ($s) = @_; $s == -1 ? 127 : $s & 127 ? 128 + ($s & 127) : $s >> 8 }    # a signal death is never 0
sub capture {    # -> (rc, stdout, stderr) of the real docker; both streams through pipes, no file
    pipe(my $or, my $ow) && pipe(my $er, my $ew) or return (127, '', "pipe: $!");
    my $pid = fork // return (127, '', "fork: $!");
    if (!$pid) {
        close $or; close $er;
        open STDOUT, '>&', $ow; open STDERR, '>&', $ew;
        exec { $REAL } $REAL, @g, @_;
        exit 127;
    }
    close $ow; close $ew;
    my %buf = (fileno($or) => '', fileno($er) => '');
    my $sel = IO::Select->new($or, $er);
    while ($sel->count) {
        for my $fh ($sel->can_read) {
            my $n = sysread($fh, my $b, 65536);
            if ($n) { $buf{fileno $fh} .= $b } else { $sel->remove($fh); }
        }
    }
    my ($out, $err) = ($buf{fileno $or}, $buf{fileno $er});
    close $or; close $er;
    waitpid($pid, 0);
    (st($?), $out, $err);
}
# -> ('ours', id) | ('foreign') | ('missing') | ('unknown', why)
sub resolve {
    my ($kind, $t) = @_;
    my $L = $kind eq 'container' ? '.Config.Labels' : '.Labels';
    my $id = $kind eq 'volume' ? '{{.Name}}' : '{{.Id}}';
    my ($rc, $out, $err) = capture($kind eq 'container' ? ('inspect', '--type', 'container') : ($kind, 'inspect'),
        '--format', "$id|{{index $L \"$LK\"}}|{{index $L \"com.docker.compose.project\"}}", $t);
    if ($rc != 0) {
        return ('missing') if $out eq '' && $err =~ /\b(?:no such (?:container|object|network|volume)|not found)\b/i;
        (my $why = $err) =~ s/\s+/ /g;
        return ('unknown', $why || "inspect exit $rc");
    }
    my @l = split /\n/, $out;
    return ('unknown', 'inspect answered ' . scalar(@l) . ' objects') if @l != 1;
    my ($oid, $lv, $pj) = map { $_ eq '<no value>' ? '' : $_ } split /\|/, $l[0], 3;
    my $ok = $kind eq 'volume' ? qr/^[A-Za-z0-9][A-Za-z0-9_.-]*$/
        : $kind eq 'network' ? qr/^(?:[0-9a-f]{64}|[0-9a-z]{25})$/ : qr/^[0-9a-f]{64}$/;    # full ids only (25 = swarm network)
    return ('unknown', 'inspect gave no full id') unless defined $oid && $oid =~ $ok;
    return ('ours', $oid) if ($lv // '') eq $LV || ($pj // '') eq $PROJ;
    ('foreign');
}
# <op> <targets>: resolve each; forward only our objects' ids
sub scoped {
    my ($kind, @vals) = @_;
    my %val = map { $_ => 1 } @vals;
    my (@keep, @ids, @foreign, @missing, $unknown, $targets);
    my $k = $vi + 1;
    push @keep, @a[0 .. $vi];
    my $force = 0;
    while ($k < @a) {
        my $x = $a[$k++];
        if ($x =~ /^-/) {
            $force = 1 if $x =~ /^(?:-f|--force|-[a-z]*f[a-z]*)$/ && $x !~ /^--(?!force)/;
            push @keep, $x;
            push @keep, $a[$k++] if $val{$x} && $k < @a;
            next;
        }
        $targets++;
        my ($st, $v) = resolve($kind, $x);
        if ($st eq 'ours') { push @ids, $v }
        elsif ($st eq 'foreign') { push @foreign, $x }
        elsif ($st eq 'missing') { push @missing, $x }
        else { $unknown = "could not check $kind $x ($v)" }
    }
    real(@a) unless $targets;             # no targets at all: docker's own usage error and exit code
    if ($unknown) { refuse($unknown); exit 1 }
    refuse(sprintf "%s %s %s not this run's", $kind, join(', ', @foreign), @foreign == 1 ? 'is' : 'are') if @foreign;
    print STDERR "Error response from daemon: No such $kind: $_\n" for $force ? () : @missing;
    my $rc = 0;
    if (@ids) { system { $REAL } $REAL, @keep, @ids; $rc = st($?) }
    exit(@foreign || (@missing && !$force) ? 1 : $rc);
}
sub label_filtered { for my $k (0 .. $#a - 1) { return 1 if $a[$k] eq '--filter' && $a[$k + 1] eq "label=$LABEL" } grep({ $_ eq "--filter=label=$LABEL" } @a) ? 1 : 0 }

if ($obj eq 'container' && $verb eq 'compose') { compose() }
if ($obj eq 'container' && ($verb eq 'run' || $verb eq 'create')) {
    splice @a, $vi + 1, 0, '--label', $LABEL;
    my $detach = $verb eq 'run' && grep { /^(?:-d|--detach|--detach=true|-[it]{0,2}d[it]{0,2})$/ } @a[$vi + 3 .. $#a];
    real(@a) unless $detach;
    my ($rc, $out) = (0, '');
    {
        my $pid = open(my $ph, '-|') // exit 70;
        if (!$pid) { exec { $REAL } $REAL, @a; exit 127 }
        local $/;
        $out = <$ph> // '';
        close $ph;
        $rc = st($?);
    }
    print $out;
    exit $rc if $rc;
    my ($id) = (split /\n/, $out)[-1] // '';
    my (undef, $ports) = capture('port', $id);
    my %p = map { $_ => 1 } $ports =~ /:(\d+)$/mg;
    for my $port (sort keys %p) {
        for (1 .. 50) { last if IO::Socket::INET->new(PeerAddr => '127.0.0.1', PeerPort => $port, Timeout => 0.2); sleep 0.1 }
    }
    exit 0;
}
if (($obj eq 'network' || $obj eq 'volume') && $verb eq 'create') {
    add('docker.objs', $obj eq 'network' ? 'net' : 'vol');
    splice @a, $vi + 1, 0, '--label', $LABEL;
    real(@a);
}
scoped($obj, $obj eq 'container' ? qw(-t --time --timeout -s --signal) : ()) if defined $op;
if ($verb eq 'prune' && $obj eq 'system') { refuse("a system prune removes every run's stopped containers, networks and volumes"); exit 1 }
if ($verb eq 'prune' && $obj =~ /^(?:container|network|volume)$/ && !label_filtered()) {
    refuse("a $obj prune would remove other runs' ${obj}s too (scope it: --filter label=\$RRUN_DOCKER_LABEL)");
    exit 1;
}
real(@a);

# docker [global] compose ...: not available in pool jobs. Three review rounds showed that any argv
# check can be dodged (option values, -p=, clustered short flags like -vpX), and a compose project is
# the one way a job could address another run's stack. No pool job uses compose (DB tests use
# `docker run`), so refusing it outright is the smallest design that cannot leak.
sub compose {
    print STDERR "rrun: docker compose is not available in rrun pool jobs (use docker run; see /docker)\n";
    exit 1;
}
SHIM
    my %v = (REAL => unpack('H*', $REAL_DOCKER), UP => unpack('H*', -f "$tmp/docker-up" ? "$tmp/docker-up" : ''),
             TMP => unpack('H*', $tmp), LABEL => "rdocker.rrun=$label", PROJ => compose_project());
    $sh =~ s/\@([A-Z]+)\@/$v{$1}/g;
    write_file($path, $sh);
    chmod 0700, $path;
}

# ------------------------------------------------------------------------ Mac worker Docker VM
# A Mac worker has no Docker until Colima runs (as the rd user: no root, no GUI session needed).
# Managed only on macOS and only when colima is installed; Linux workers never get here.
sub colima_managed { $OS ne 'linux' && -x $COLIMA }
# Colima's docker socket: present while it runs, also when someone started it by hand.
sub colima_sock { -S ($ENV{RR_COLIMA_SOCK} || "$ENV{HOME}/.colima/default/docker.sock") }
sub colima_timeout { ($ENV{RR_COLIMA_TIMEOUT} // '') =~ /^(\d+)$/ ? $1 : 120 }

# $tmp/docker-up: exit 0 once `docker info` answers (20 s limit per try); else start Colima under the $ROOT/colima.lock
# mkdir lock (one start at a time across runs; a lock older than 15 min is stale) and wait for the
# engine up to RR_COLIMA_TIMEOUT s, else exit 73. The start itself runs in its own session, so a run
# that gives up (or is lost) never kills a half-done first start (about 90 s cold); the next run
# finds it up. Used before a db job (below) and by the docker shim on its first call.
sub write_docker_up {
    my ($path) = @_;
    my $c = $caps // caps_of(share_now());
    my ($cpu, $mem, $disk) = ($c->{vm_cpu}, $c->{vm_mem}, $VM_DISK_GB);
    for ($REAL_DOCKER, $COLIMA, $ROOT) { fail("docker-up: path must not contain a quote", 65) if /'/ }
    my $sh = <<'SH';
#!/bin/sh
# rrun: make sure this Mac worker's Docker engine answers (generated; deleted when the run ends)
PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin; export PATH
REAL='@REAL@' COLIMA='@COLIMA@' ROOT='@ROOT@' OK='@OK@'
mkdir -p "$ROOT/state"
LOCK="$ROOT/colima.lock" MARK="$ROOT/state/colima.started"
up() { /usr/bin/perl -e 'alarm shift; exec @ARGV' 20 "$REAL" info >/dev/null 2>&1; }   # a VM wedged by sleep must not hang the job
[ -f "$OK" ] && exit 0
hold_clock() { /usr/bin/perl -MPOSIX -e 'POSIX::setsid(); $SIG{HUP} = "IGNORE"; exec @ARGV' /usr/bin/perl '@HOLD@' "$COLIMA" "$ROOT/state/clock-hold.lock" "$ROOT/log/clock.log" </dev/null >/dev/null 2>&1 & }
ready() { hold_clock; : > "$OK"; exit 0; }
up && ready
end=$(( $(date +%s) + @TIMEOUT@ ))
echo "rrun: Docker is not running on this worker - starting Colima (@CPU@ CPU, @MEM@ GB; a cold start takes 1-2 min)" >&2
mine=0
while :; do
  up && ready
  [ "$(date +%s)" -ge "$end" ] && break
  if [ $mine = 0 ]; then
    [ -n "$(find "$LOCK" -maxdepth 0 -mmin +15 2>/dev/null)" ] && rmdir "$LOCK" 2>/dev/null
    if mkdir "$LOCK" 2>/dev/null; then
      mine=1
      mkdir -p "$ROOT/log" "$ROOT/state" && : > "$MARK"
      /usr/bin/perl -MPOSIX -e 'POSIX::setsid(); $SIG{HUP} = "IGNORE"; exec @ARGV' /bin/sh -c         '"$1" start --cpu "$2" --memory "$3" --disk "$4" --vm-type vz --vz-rosetta && perl -e "alarm 60; exec @ARGV" "$1" ssh -- sudo sh -c "$6"; rmdir "$5"' \
        sh "$COLIMA" @CPU@ @MEM@ @DISK@ "$LOCK" '@CLOCK@' </dev/null >>"$ROOT/log/colima.log" 2>&1 &
    fi
  elif [ ! -d "$LOCK" ]; then
    up && ready
    echo "rrun: colima start failed (see ~/rr/log/colima.log on the worker)" >&2
    exit 73
  fi
  sleep 1
done
echo "rrun: Docker did not come up within @TIMEOUT@ s (see ~/rr/log/colima.log on the worker)" >&2
exit 73
SH
    my %v = (REAL => $REAL_DOCKER, COLIMA => $COLIMA, ROOT => $ROOT, OK => "$path.ok",
             TIMEOUT => colima_timeout(), CPU => $cpu, MEM => $mem, DISK => $disk,
             CLOCK => $VM_CLOCK, HOLD => "$path.clock");
    write_file("$path.clock", $CLOCK_HOLD);
    $sh =~ s/\@([A-Z]+)\@/$v{$1}/g;
    write_file($path, $sh);
    chmod 0700, $path;
}

# Before a db job: the engine must answer, else 73 (nothing ran: the client tries the next worker).
# Runs under supervise(), so heartbeats are read while Colima boots and a lost laptop stops the wait.
sub docker_up {
    my ($env) = @_;
    # its notes (stderr only; it never writes stdout) reach the laptop live during a cold boot
    my $rc = supervise(spawn(['/bin/sh', "$tmp/docker-up"], $env, $tmp));
    return if $rc == 0;
    return if $lost || $intr;    # main() reports it
    status('UNAVAIL docker');
    fail("the Docker engine on this worker did not start; not running the db job here", 73);
}

# Share off and no slot held (ours is released by now): stop Colima (one a run started, or one that
# is running anyway: its socket is there), in its own
# session so this run's exit does not wait for it. The same lock as the start keeps them apart.
sub colima_stop_if_off {
    return unless colima_managed() && share_level() eq 'off';
    my $mark = "$ROOT/state/colima.started";
    return unless (-f $mark && !-l $mark) || colima_sock();
    for my $f (grep { !/\.who$/ } glob("$ROOT/slots/*")) {
        sysopen(my $fh, $f, O_RDWR | O_NOFOLLOW) or next;
        return unless flock($fh, LOCK_SH | LOCK_NB);    # someone holds a slot: not now
        close $fh;
    }
    mkdir "$ROOT/colima.lock" or return;
    my $pid = fork;
    if (!defined $pid) { rmdir "$ROOT/colima.lock"; return }
    return if $pid;
    eval {    # the child never returns into the runner's own cleanup, whatever happens here
        setsid();
        $SIG{$_} = 'IGNORE' for qw(HUP INT TERM USR1);
        open STDIN, '<', '/dev/null';
        mkdir "$ROOT/log", 0700;
        open(STDOUT, '>>', "$ROOT/log/colima.log") or open(STDOUT, '>', '/dev/null');
        open STDERR, '>&', \*STDOUT;
        $ENV{PATH} = '/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin';
        system($COLIMA, 'stop');
        unlink $mark;
    };
    rmdir "$ROOT/colima.lock";
    _exit(0);
}

sub node_dir {    # $RR_NODE (from the header env) = a mise node version; else own mise's node, else brew's
    my $v = $h{env}{RR_NODE} // $ENV{RR_NODE};
    if (defined $v && $v =~ /^[A-Za-z0-9._-]+$/) {
        my ($mise) = grep { -x } '/opt/homebrew/bin/mise', "$ENV{HOME}/.local/bin/mise", '/usr/local/bin/mise', '/usr/bin/mise';
        if ($mise && open(my $ph, '-|', $mise, 'which', 'node', '--tool', "node\@$v")) {
            my $p = <$ph> // '';
            close $ph;
            return $1 if $p =~ m{^(/.*)/node\s*$};
        }
        print STDERR "rrun-runner: RR_NODE=$v not found via mise; using the default node\n";
    }
    # the job user's own mise holds the pool's node, Homebrew's moves on its own; other mises only without brew's
    my $brew = -d '/opt/homebrew/opt/node/bin' ? '/opt/homebrew/opt/node/bin' : undef;
    my ($mise) = grep { -x } "$ENV{HOME}/.local/bin/mise",
        $brew ? () : ('/opt/homebrew/bin/mise', '/usr/local/bin/mise', '/usr/bin/mise');
    if ($mise && open(my $ph, '-|', $mise, 'which', 'node')) {
        my $p = <$ph> // '';
        close $ph;
        return $1 if $p =~ m{^(/.*)/node\s*$};
    }
    $brew;
}
