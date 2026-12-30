# rdocker share switch (for the owner of a Mac worker)

Your Mac runs rdocker jobs as a separate non-admin user `rd`. You decide how much it gets, from the menu
bar or the command line:

```sh
rdocker-share off       # no new jobs (running ones finish); the Docker VM stops once idle
rdocker-share low       # 25 % of the cores, jobs may use up to 25 % of the memory together
rdocker-share medium    # 75 % of the cores, up to 50 % of the memory      (old word: some)
rdocker-share high      # all the cores, no memory cap (same as no switch) (old word: max)
rdocker-share cpu 75    # custom: 75 % of the cores (keeps the RAM cap you have)
rdocker-share ram 4     # custom: jobs may use at most 4 GB together (keeps the CPU share)
rdocker-share stop      # off now AND stop the jobs running here (within about 15 s)
rdocker-share status    # what it is now, jobs running, paused-for-memory
```

On a 16 GB, 10-core Air: low = 2 cores / 4 GB, medium = 7 / 8 GB, high = 10 cores / no RAM cap. On Nick's 64 GB
MacBook the old `some` / `max` give exactly what they gave before (half / all the job slots, the Docker VM
6 CPU / 12 GB or 12 / 24).

It takes effect on the next job, with no restart and no admin password. The setting is stored in
`/Users/Shared/rdocker/share`, one line: a preset word, or `cpu=<10-100> ram=<GB>` (either or both; no
`cpu=` = 100, no `ram=` = no cap). No file = everything (how Linux workers run); anything it cannot read =
off. It is **sticky**: sleep, a wifi change, a Tailscale reconnect or a reboot never change it, and no
timer, idle rule or battery rule turns it off. Only you do.

What a setting means for the jobs (the runner and the pool's probe read the same rules: the `share-spec`
block of `rr_runner.pl`, copied verbatim into `rdocker-share.sh`):

- **CPU %** = how many cores the jobs may keep busy together (a test job gets the cores free when it starts, at least cores / slots workers)
  and how many jobs at once (the fleet's slots x the percent, at least 1).
- **RAM cap** = the most memory the jobs may use together: at most one job per 2 GB of it and one heavy job
  (a full `tsc`, ~6 GB) per 6 GB (under 6 GB: no heavy job at all - the pool never plans one there, and the
  runner refuses one at once, `UNAVAIL ram-cap`), one job's node heap at most 3/4 of it, and a new job waits while the
  jobs already here use it up (the `rd` user's memory, measured). A Docker VM is never bigger than the cap.
- **Your apps first, always:** a new job starts only while macOS memory pressure is normal and free memory
  stays above a floor (20 % of RAM, at most 4 GB) after the job's own need. Otherwise the Mac refuses it at
  once (`UNAVAIL memory`) and the pool sends it elsewhere; the menu shows "paused for memory". Running jobs
  are never stopped for this.

What can lower capacity on its own, temporarily: the memory guard above, the pool's overload hold-off (a
busy Mac gets fewer jobs) and the doctor's health pause (below), which reopens by itself.

## Disk cap (every Mac worker)

`sudo sh share/rd-disk-cap-mac.sh <CAP e.g. 40g> [--docker] [--reporter <fleet name>]` puts everything the
pool keeps on a Mac (`/Users/rd/rr`: checkouts, package caches, logs, and the Colima VM + npm cache via
symlinks) on its own APFS volume `rdocker-rr` with a hard quota, mounted at `/Users/rd/rr` at every boot
(LaunchDaemon `com.rdocker.rrmount`). The pool can never use more than CAP of the SSD (Linux workers: rd-rrfs's fixed-size image).
It pauses the share while it moves the files (running jobs finish first) and restores the level (off
stays off). On a new Mac `setup-mac-worker.sh --disk-cap 40g` does it before the daemons start. The Colima
VM disk is 20 GB (rr_runner.pl `$VM_DISK_GB`). A worker whose disk is under 5 % free drains itself
(rd-doctor), so a full Mac is routed around, never a blocker.

**Changing the cap later:** `sudo sh share/rd-disk-grow-mac.sh <CAP e.g. 45g>` from the owner's admin account (it needs
no other file). macOS cannot resize a quota, so it makes a second volume, copies the logs, state, git objects and tool
caches, swaps the two and deletes the old one only once the new one is mounted. Running jobs finish first (at most
20 min, else nothing changes), a failure puts the old volume back, and it refuses a cap that could leave the Mac under
20 GB free. A worker with 4 slots needs about 45 GB: at 25 GB (minim4, 2026-12-25) it filled within minutes of a prune.

## The menu bar (SwiftBar)

`rdocker-share.1m.sh` is a [SwiftBar](https://swiftbar.app) (or xbar) plugin, refreshed every minute and
after each click. Title: `⚙ 75% · 4G` (CPU share · RAM cap), `· 2▶` while 2 team jobs run here, `⏸` while
the memory guard holds new jobs back, `⚙ off` when off. The menu:

- what is set now (cores, RAM cap), team jobs running here, paused-for-memory with the reason
- Off / Low / Medium / High, one click each (the current one ticked; labels in cores and GB)
- **CPU: <now>** and **RAM: <now>** submenus whose titles show what is in force: CPU 25 / 50 / 75 / 100 %
  and RAM up to 2 / 4 / 6 / 8 / 12 ... GB (up to this Mac's memory less 2 GB). Picking one makes the
  setting custom and keeps the other value (from Off they start from Medium's). The ticks always show
  what is in force, a preset's own values included; nothing is ticked while off.
- Stop the jobs running here now

The fleet dashboard offers the same choices on the Mac's page, but only when you opt in on this Mac:
`"shareControl": true` in `~/.config/rdocker/reporter.json` (your own reporter, not one running as `rd`),
then `launchctl kickstart -k gui/$(id -u)/com.rdocker.reporter`. If this Mac's stats reporter runs as `rd`
(a LaunchDaemon), a small control-only helper in your own session takes the orders instead
(`reporter/share-control-remote.sh <workspace> helper <name>`, or on this Mac
`reporter/share-control-mac.sh helper-prepare|helper-start`). Every change made there is logged on that
page with who made it (dashboard README, "Share control").

The jobs count comes from `rd-worker-mac` (root), which writes `/Users/Shared/rdocker/status` every 15-45 s:
you cannot read the `rd` user's files yourself.

## Setting up a Mac worker (once, with sudo; safe to re-run)

One way for every Mac (a new one, or re-provisioning Nick's), from the unpacked bundle (`share/` +
`server/rd-doctor.sh` + `reporter/` + `fleet.json`):

```sh
sudo sh share/setup-mac-worker.sh            # add --docker on a Mac that takes db jobs (Colima)
                                             # no Homebrew (minim4): share/mac-user-colima.sh, no admin
```

**First**, before any account, key or sshd: `/Users/Shared/rdocker` (yours or root's, no group/world write;
owned by anyone else = it refuses) with the switch seeded **off** when there is none, checked, or the install
stops (no file means everything on a Mac, so an install cut short can never leave a worker nobody opted
into). An existing setting is kept, so re-running it on a Mac that has **no** share file (Nick's, if it was
deleted) turns that Mac **off** until its owner picks a level. Then it creates the hidden standard user `rd`
(random password nobody knows), writes its `authorized_keys` from fleet.json `client_keys` (as `rd`: root
never writes inside its home), and runs a separate key-only sshd for `rd` alone on port 2222 **bound to this
Mac's Tailscale address only** (it refuses any address outside 100.64.0.0/10 or not up right now; no TCP,
socket, agent or X11 forwarding, no tunnels; LaunchDaemon `com.rdocker.sshd`, reloaded only when its config
changed, so running jobs keep their links). macOS Remote Login is not switched on or off, but its sshd gets
`DenyUsers rd` (drop-in `/etc/ssh/sshd_config.d/100-rdocker-deny-rd.conf`; the install refuses when the
main config does not read that folder), so `rd` can only ever log in through its own sshd. For admin work the Mac's owner
may run `rd-steward-login-mac.sh <steward IP> "<public key>"` once: a second sshd (`com.rdocker.steward`, port 2223)
for root with that one key from that one address; `rd-steward-login-mac.sh off` removes it. Then: node for `rd`'s jobs (brew's
node; fleet.json `pool_node_major`, a mismatch is reported, never upgraded for you), with `--docker` colima +
docker via brew, SwiftBar (brew cask when missing) with the plugin in its plugin folder, and finally
`install-worker-mac.sh` (below). It ends with `LISTEN-OK <ip>:2222 only` and a status summary. It never
changes system settings (sleep, firewall, Remote Login) itself; while sharing is ON the worker daemon keeps the Mac
awake (below). `--no-brew` / `--no-swiftbar` install nothing in the owner's name. A Mac without our files:
`share/mac-bundle.py` prints the lines to paste (`commands/dockersetup.md`).

**Personal files (`--confine`, with `--disk-cap`).** File permissions do not keep `rd` out of a home folder: macOS
often leaves its top level open to every account. With `--confine` everything that runs as `rd` starts through
`/usr/local/libexec/rd-confined`, a macOS sandbox it cannot leave: its ssh commands, and also the pool's own services and
root's steps as `rd` (`--service`), because a job can plant files (`~/.zshenv`, a python `.pth`) that the next start
would load. For the same reason `rd`'s login shell is `/bin/sh`, which reads none. Inside it `/Users` (but `rd`'s own home and the share
switch), `/Volumes` and Spotlight are closed, `launchctl` / `crontab` / `at`, login items and opening apps are refused. It starts no job while the
capped volume is not mounted or the Mac has under 15 GB free. Outside the cap: `/tmp`, macOS's per-user temp folder and
the small rest of `rd`'s home. A job still sees the process list with its arguments, and files in `/private/tmp`
that are open to everyone. Setup tries the lock on the Mac itself and stops if anything opens. It stays on in later
re-runs. It guards against ordinary jobs, not against someone attacking macOS's sandbox. Nobody's permissions change;
`sh /usr/local/libexec/rd-mac-check readable`, run as `rd`, reports what they alone would leave open.

**Dashboard and sharing from the same line.** `--reporter <fleet name>` (with `--disk-cap`) runs the dashboard reporter as
`rd` (`com.rdocker.reporter-rd`, inside the lock on a locked Mac): Homebrew's node, else `rd`'s own from mise, else it
tries again every minute. A Mac whose reporter was only started by hand gets the service with
`sudo sh share/rd-reporter-service-mac.sh`. `--share low|medium|high` sets the share switch as the owner, as the last step, and never when
the lock check failed.

**Taking the pool off a Mac:** `sudo sh /usr/local/libexec/rdocker-uninstall` (`--dry-run` prints it all first)
removes the services, the `rd` user and home, the `rdocker-rr` volume and the pool's files, and gives the Mac its
normal sleep back. User, volume and folders go only when setup recorded making them (`/etc/rdocker/created`), so on
a Mac set up before that record it says what it left.

Without `--docker` the Mac has no Docker for jobs: its fleet.json entry leaves out the `db` class (the Air).

`install-worker-mac.sh` also installs `com.rdocker.runs-public` (`rd-runs-public.py`, run as `rd`): the owner's
reporter cannot read `rd`'s `runs.log`, so every 30 s this writes the last hour of it, without command lines,
chat ids or client versions, to `/Users/Shared/rdocker-runs/runs.log`; reporter 1.9.0+ reads that file (only when
`rd` owns it), so the Mac's jobs count on the dashboard. Beside it, `wait` holds how many runs wait for a slot and
their mean wait (`waiting=`, `age_s=`, `ts=`; nothing else); reporter 1.10.0+ sends it as `queued` / `waitS`, and as
null (not known) when the file is missing or older than 2 minutes.

**Bringing a worker up to date as root:** `refresh-mac-worker.sh` replaces only the root-owned files that differ from
the bundle and restarts only the service whose file changed. No job, sshd, Remote Login, Tailscale or share level is
touched; when a service does not report back the old files return. It ends with `OK:` or `FAILED:`.
`python3 share/mac-bundle.py --refresh --out FILE` prints how to stage the bundle and the one line to paste.

`install-worker-mac.sh` (also on its own, to refresh the daemons; it makes the same share-folder owner
check) installs `rdocker-share` in `/usr/local/bin` (for you and the menu) and a root-owned copy in
`/usr/local/libexec` that the root daemon runs (never through PATH: `/usr/local/bin` is yours on an Intel
Homebrew Mac), the doctor and power daemons (below), refreshes your reporter (LaunchAgent
`com.rdocker.reporter`) when it is installed (rd's own reporter there is then kept current by the agent Macs'
hourly `rdocker reporter-update` over ssh; yours, running as you, only by this refresh or
`reporter/share-control-remote.sh`, and `rdocker status` warns while it lags), installs `server/rd-tune.sh` as `/usr/local/libexec/rd-tune`
(root-owned; the daemon runs it as `rd`), and adds `com.rdocker.worker` (`rd-worker-mac.sh`, a root
LaunchDaemon, RunAtLoad + KeepAlive, a 15 s loop):

- **Awake while lent out:** sharing on (any level but off) -> the Mac stays awake, lid open or closed, plugged in
  or not: it sets `pmset -a disablesleep 1` (the only way to hold a closed lid) and holds `caffeinate -s` on AC /
  `caffeinate -i` on battery. On battery below 10 % (lowest internal battery) it lets go and the Mac sleeps as
  usual (asleep = unreachable, and the pool routes around it); it holds again from 15 % or on AC, and after a
  daemon restart it also waits for 15 % on battery. Share off, or the daemon stopping, puts `disablesleep` back
  to 0. The mark file `/var/db/rdocker-disablesleep` is written before the switch is set: a daemon killed while
  holding undoes it at its next start, and a `disablesleep` that was already on without our mark (the owner's
  own) is never touched. To undo by hand: `sudo pmset -a disablesleep 0; sudo rm /var/db/rdocker-disablesleep`
  (also before removing the daemon). A closed lid runs warm and a battery drains in a few hours under load; the
  Mac's owner accepts that by sharing. A Mac gets this only when `install-worker-mac.sh` is re-run on it as root.
- **ssh back after Tailscale:** the worker's sshd (`com.rdocker.sshd`) listens on the Tailscale address only,
  and Tailscale comes up after the boot daemons and can drop and return on wake or a wifi change. When that
  address is up but nothing listens on it for 2 ticks, it runs `launchctl kickstart -k system/com.rdocker.sshd`
  (or bootstraps the plist when the job is not loaded). Log: `/var/log/rd-worker-mac.log` (changes only).
- **Menu status and Off now:** it writes the jobs count for the menu, and on `rdocker-share stop` (the menu's
  "Stop the jobs running here now") sends USR1 to `rd`'s runners only (never your own local `rrun`): a job that had not
  started is refused like share off (the pool moves it elsewhere), a running one is stopped (runs.log
  `interrupted`, not a pool failure).
- **~/rr prune (disk):** at start and every 10 min (`RD_PRUNE_EVERY_S`) it runs `rd-tune prune` as `rd`
  in the background: the Linux workers' own prune (`server/rd-tune.sh`, installed as
  `/usr/local/libexec/rd-tune`), single instance (`~/rr/state/prune.lock`), at nice 19 + `taskpolicy -b` (normal I/O while `~/rr` is low on space).
  Mirrors (`~/rr/w`, `~/rr/w2`) and store entries (`~/rr/deps`) unused 2 days go every 30 min, ready
  copies of entries (`~/rr/deps/.ready-*`, and the `.junk-*` beside them) after 1 hour and first of all under pressure; below
  **25 % free** on the `~/rr` volume (an 80 GB APFS quota on the Air) the least recently used go, one at a
  time, until 30 % is free - anything not used in the last 10 min, never a mirror a running job uses
  (its slot is held, or its `.who` pid is alive). Under that pressure, and only when no job holds a slot (it
  then holds them all, so none starts meanwhile), it also prunes the worker's own Colima (its VM disk lives on `~/rr` too: `~/.colima` ->
  `~/rr/home/colima`) through `rd`'s socket, only when Colima already runs (never started for it): stopped
  containers > 24 h, images no container uses, anonymous volumes no container uses, never anything labelled
  `rdocker.keep`, then `fstrim` in the VM so the sparse disk gives the space back. What it removes is
  logged in `/var/log/rd-worker-mac.log`. Without the root daemon (a Mac not yet re-installed), `rd` can run
  the same as its own detached loop: `rd-tune prune-loop [600]` (one per Mac:
  `~/rr/state/prune-loop.lock`; log `~/rr/log/prune.log`).

It never touches the share level, the `rd` user, the sshd config or Tailscale.

## This Mac is a worker AND an agent (the Air, Nick's MacBook Pro)

Owner decision 2026-11-21: while this Mac's share switch is ON (the share file exists and its level is
low / medium / high / custom), agents on it run their own jobs on its own capped `rd` worker FIRST: the pool
plan keeps the fleet worker whose ip is one of this Mac's addresses (`rd_pool.is_self` + `self_share`, the
runner's own share-spec rules read locally), probes it over ssh like any worker (`rd-airm4` to its own
Tailscale ip) and runs the job there under the same share caps. It ranks on its real predicted finish
(queue + setup + run) with no `rr_optional_margin`, and wins a tie (nothing is copied to another machine).
Jobs overflow to the pool when its own slots are full or its classes do not take the job (db: `airm4` has
no db class, so db jobs from the Air still go to the pool). `rrun --where` marks it "this Mac's own worker
(sharing on)".

Share off, no share file, or a file that cannot be read safely: it is left out of this Mac's own plan, as
before; `rrun --where` shows it as `self` with the reason, and its own agents' jobs go to the other workers
(or locally, as on any agent Mac). Other machines' jobs still come in under the switch either way. The
Air's entry (`airm4`) is `"optional": true`: when it is away or asleep nothing waits for it or warns about
it, and for OTHER machines it ranks on its predicted finish + 15 %, so it never wins a tie with hp or the
laptop there.

## Self-healing watchdog (rd-doctor, once, with sudo)

```sh
sudo sh install-doctor-mac.sh            # LaunchDaemon com.rdocker.doctor, runs as rd every 30 s
sudo sh install-doctor-mac.sh --uninstall # removes it and lifts any drain it set
```

It clears stale slot files of dead jobs, stops a job past its hard cap, removes leftover run containers
(never `rdocker.keep` ones), restarts a reporter loaded in rd's own launchd domain (yours, in your login session,
is kept alive by launchd's KeepAlive instead), pauses new jobs while the Mac is unhealthy (memory, disk,
repeated lost jobs; jobs cut by a lid close and logged in the 5 min after the wake do not count, and the
pause lifts itself after 3 healthy checks), stops a Colima VM that came back from sleep with an engine that
no longer answers (2 checks; the stop runs only while it holds every job slot, so no job can start under it;
the next job starts it fresh) and moves `~rd/rr` to `~rd/rr.noindex` (a symlink stays) while no job runs, so Spotlight
skips it. Log: `~rd/rr/log/doctor.log`; status: `~rd/rr/state/doctor.json`. Off switch: `DOCTOR_DISABLE=1` in
`/etc/rdocker/doctor.conf`. It never touches your share switch.

## Pool steward (rd-steward, on the always-on agent Mac only)
`rd-steward.py` is the pool's supervisor; it runs on Nick's Mac mini, not on workers. Every 30 min it
reads each enabled worker's rd-doctor status and last-hour job outcomes over ssh, applies fixed rules
(unreachable, except an `"optional": true` worker: reported `away`, no finding; doctor missing or
stale, drained over 15 min, disk under 10 %, memory under 8 %,
infra failures over 10 % of the hour: `lost`/`busy`/`refused`/caps/OOM, never test failures or
`interrupted`), and writes `~/.local/state/rd-steward/reports/`. When there are findings it starts one
headless Claude agent with a strict runbook (safe, reversible fixes only; "Needs a human" for anything
else). The same finding set is handed off again after 3 h, then 6, 12, max 24 h.
It also checks versions: a worker whose installed rd-doctor/rd-tune/rd-verify differs from the repo, and
this Mac's dotfiles autopull (`scripts/dotfiles-autopull.sh`: a 2-minute fast-forward-only pull that the
rrun-route hook self-installs on every Mac that uses the pool) being stale or stuck behind origin.
Routing accuracy: every report line shows each worker's median prediction error over the last 24 h
(`pred_s` the router logged vs the real `cmd_s`, jobs of 2 s or more); over 50 % across 30+ jobs is a
`pred-drift` finding.
Node version: a worker whose last-24 h jobs ran on a node major other than fleet.json's top-level
`pool_node_major` (runs.log `node=`, the `node -v` major on the job's PATH) is a `node-mismatch` finding naming
the worker and both majors (its results are not shared by the pool cache). Rows without `node=`, or with
`node=-`, are ignored; no `pool_node_major` = no check.
Every field is read from its own part of a runs.log line, never from the job's argv, and only bounded numbers
count. A worker whose answer cannot be read is a `steward-error` finding; the other workers are still checked.
Pool failing (2026-11-13): a job the pool failed now runs locally on the agent Mac (route.log
`fallback-local`), so it would be silent. `pool-failing` fires for a machine whose last hour has 3 or more
pool failures, or more than 20 % of at least 10 runs failed by the pool, and names the machine and the top
reason. Two sources: this Mac's own `route.log` (+ `.1`): `fallback-local` lines (their `why=` field is the
reason) and infra-class rcs (69 70 72 73 75 76 78 124 127 132); the other agent Macs have no ssh alias, so
for them each worker's runs.log stands in: `lost rc=N`, `error`/`refused rc=69|70`, `rc=127`, `rc=132` count as
pool failures, plus every infra outcome for the rate. On a worker it replaces the `infra` finding (one problem,
one finding). Set `RD_STEWARD_SELF` to name this Mac in the finding (default: its host name).

    python3 ~/.claude-dotfiles/scripts/rdocker/share/rd-steward.py --install     # user LaunchAgent, no sudo
    python3 .../rd-steward.py --once        # run now (RD_STEWARD_AGENT=0: report only)
    python3 .../rd-steward.py --uninstall

## Turnaround numbers (rd-measure, any Mac with the pool's ssh aliases)
`rd-measure.py` prints the pool's turnaround for one time window, the same way every time, so a
placement change can be compared before / after (2026-11-21: the cold-setup veto removed). Read-only on
the pool: it fetches every client's `route.log` (this Mac + `--client` aliases, default `nickmini-docker`)
and every fleet worker's `runs.log` over ssh. Per job class: queue wait (`slot_s` + `lock_s`) p50/p90,
submit-to-finish (the client's wall seconds) p50/p95, jobs per worker, cold jobs per worker and the
cold-setup estimate error (`prepare_s` / `spred_s`); then a replay of hp's queue spikes on the workers
that had a free slot then, with no cold veto (optimistic and strict warm bounds). A worker counts as
online (capacity, in the replay and the wasted-capacity timeline) only from started / warm rows, and not
after it refused (`busy` / `refused` / `off`): an optional Mac turning jobs away is no idle capacity.

Two more sections (2026-11-24): **interrupted runs** - runs.log rows cut short (`interrupted`, `lost`,
rc 130 / 137 / 143) with their job-hours by kind, cap kills (rc 124) beside them, the client-side count
(route.log rc 130 / 143 on every host, incl. workers with no runs.log), and how many had an identical
successor (same repo + argv, same owner session or any) arriving within 10 min: the job-hours a "join
the in-flight identical run" feature could save. **Worker contention** - per worker, the same command's
run time by the mean slots busy during it (<= 3 / 4-6 / 7+) and the median slowdown over the groups,
then the per-level curve the pool places by (the probe's `ev.cont`, one definition, pinned by test_pool)
and its knee (`rd_pool.knee`: the learned base and ceiling `top`).

Headline 3 prints **eligible** idle-while-waiting beside the raw count: only the minutes where some
waiting job's class is taken (fleet `classes`; `heavy_slots` 0 takes no heavy job) by an online worker
below its knee `top` (else `max_slots`). Two tables close the report: **peak memory by command**
(runs.log `peak_mb` p50 / p90 and cores = `cpu_s` / `cmd_s` p50) and **slot waits by `wgate`** (what the
runner last waited on; `(none)` = a row from before the field).

**Waiting per job** (2026-11-25, headline 4; the pool-routing Phase 1 before / after): per rrun submitted,
its slot waits (route.log `slot_s`) plus the waits of attempts that moved off a worker (that worker's
runs.log `moved` rows: `slot_s`, else `wait_s` - in both windows, so the comparison never needs route.log's
newer `mvwait_s`, shown beside as a cross-check), and the "free but waited" jobs (placed with
`qpred_s` 0, then waited > 30 s / > 120 s, and their minutes). `--client-sha SHA` (repeatable, prefix)
keeps only route.log entries and moved rows from that client code revision: give each window its own.

**Log cache.** Every fetched log is merged into `~/.local/state/rdocker/logcache/<runs.W|route.C>.log`
(append-only, deduped by record, never loses a line), and the report reads that copy. A machine that does
not answer is read from the cache alone and shown as `CACHE ONLY` with the age of its newest line. The
client warm daemon (`com.rdocker.warm`) also mirrors each reachable worker's `runs.log` there every 30 min
in the background, so an optional Mac's jobs survive it going offline. `--logs DIR` never touches the
cache; `--cache ''` turns it off. The cache dir has the `--logs` layout, so `--logs` can read it too.

**Worker value** (`--worker-value W`, with `--hours` / `--since` / `--until`, `--json`): one honest
answer to "is worker W worth keeping?", in seconds agents waited on rrun. It prints only this report.
Every attempt on W counts (results, code failures, machine failures - timeout, lost, interrupted after
the start, deps-failed, OOM / SIGILL, and exit 126 / 127 unless another worker exited the same on the same
uncut argv in the window (then the command is wrong: counted, never timed) - and moves off W, whose wait
there is pure loss), and the machine-failure rate is shown beside every other worker's. A setup the client
abandoned before the start is shown with its minutes but kept out of the failure rate and the net: the log
cannot tell a cancel from a worker fault. W is compared only on the same command against the other
workers' runs in the same window (the router's selection cannot fake a win): the exact argv first (never
one the runner cut at 120 bytes or logged with a `<redacted>` value - two commands can log alike); otherwise the normalized-command group as a
low-confidence fallback, with the run scaled by the comparator's measured run ratio to W on the exact
commands both ran. Commands no other worker ran are listed apart and never counted. Only workers the router
could have used count: its hard rules (classes, memory need - the worst case for a cut or redacted heavy / build / db argv -, heavy slots:
`rd_pool.eligibility`), and one
over its `max_cost_s` only when it beats W by the router's slow margin. Per W job, each such worker is
judged whole: its own wait for a slot (0 when free at the arrival; abandoned and failed prepares hold
slots too) + its own time there; value = the best of those - W's. An rrun that retried is valued on its
final attempt's runner timings, so a failed attempt is charged once. Totals: net minutes saved (window and
per day), losses (moves, machine failures, regrets - slower than the best alternative free at the arrival - with
the worst 5, each with wait / setup / run / other on both sides and which cost most), how often W was the
only free capacity, and the router's cmd_s / pred_s ratio for W and its comparators. Verdict: INSUFFICIENT
DATA under 20 started runs; DROP on a machine-failure rate over 2x the `--reference` worker's (default
hp); INSUFFICIENT DATA when under 5 results were compared; DROP under 10 min/day net; KEEP-NARROW when
some compared commands lose on their job values (the winners are named; move and failure losses count in
the net only); else KEEP. The client's own worktree-lane wait (`lock_s`) is left out on both sides. An
empty or reversed window is refused. Forced runs (runs.log `placed=forced`: `rrun --host W` / `RRUN_HOST`, a
person or agent chose the worker) are left out of the failure rates, the comparisons (on W and on the other
workers), the run ratio, the net and the verdict, and listed on a `forced runs (not judged)` line with W's
count and minutes; they still count as held slots when it asks whether another worker was free, but their
run times train no contention curve and a forced route.log line never joins a routed runs.log row. Rows with
no placement (`placed=-` or no field: a client from before the field) may hide forced runs: it warns with
their count while any are in the window.

```sh
python3 ~/.claude-dotfiles/scripts/rdocker/share/rd-measure.py --since "2026-11-21 22:30" --until "2026-11-22 08:30"
python3 .../rd-measure.py --hours 10 --keep /tmp/logs     # the last 10 h, logs saved; --logs DIR re-reads them, --json
python3 .../rd-measure.py --since ... --until ... --fleet old-fleet.json --save before.json   # pin the fleet of an old window
python3 .../rd-measure.py --since ... --until ... --client-sha 1a2b3c4 --compare before.json  # one code revision, vs before
python3 .../rd-measure.py --worker-value trialvm --hours 24            # keep or drop one worker (--reference hp)
```
