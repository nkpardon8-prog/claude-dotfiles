"""rdocker rd_common: paths, DEFAULTS, config/state files + locks, logging, subprocess + docker helpers.

Split out of rdocker.py; see rdocker.py for the overview.
"""
import copy
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager

IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

# Root of every laptop-side path below (config, state, ~/.local/bin, the LaunchAgent plist).
# RDOCKER_HOME overrides it; the test harness (tests/rdmods.py) points it at a temp dir so no
# test can write the real ~/.config/rdocker or ~/.local/state/rdocker.
HOME = os.path.abspath(os.path.expanduser(os.environ.get("RDOCKER_HOME") or "~"))
CFG_DIR = os.path.join(HOME, ".config", "rdocker")
CFG_PATH = os.path.join(CFG_DIR, "config.json")
STATE_DIR = os.path.join(HOME, ".local", "state", "rdocker")
HEALTH_PATH = os.path.join(STATE_DIR, "health.json")
HEALTH_LOCK = os.path.join(STATE_DIR, "health.lock")   # one inline health probe at a time
FORWARDS_PATH = os.path.join(STATE_DIR, "forwards.json")
LOCK_PATH = os.path.join(STATE_DIR, "sync.lock")
MASTER_LOCK = os.path.join(STATE_DIR, "master.lock")   # serializes ssh master (re)creation, all processes
FWD_SOCK = os.path.join(STATE_DIR, "fwd.sock")
MINI_SOCK = os.path.join(STATE_DIR, "mini-docker.sock")   # laptop end of the mini docker socket
LOG_PATH = os.path.join(STATE_DIR, "daemon.log")
ROUTE_LOG = os.path.join(STATE_DIR, "route.log")
JANITOR_PATH = os.path.join(STATE_DIR, "janitor.json")
LAPTOP_JANITOR_PATH = os.path.join(STATE_DIR, "laptop_janitor.json")   # laptop janitor state
# Stamped by the shim on every throwaway-shaped container it creates on the laptop engine; the laptop
# janitor only ever looks at containers carrying it.
PLACED_LABEL = "rdocker.placed=laptop-throwaway"
# Stamped (=<run nonce>) by the mini-side rrun docker shim on every container an rrun job creates.
# Those DBs are used on the mini only: the forwarder never mirrors their ports to the laptop.
RRUN_LABEL = "rdocker.rrun"
DAEMON_PATH = os.path.join(STATE_DIR, "daemon.json")   # running daemon: pid, start time, code mtime
# Laptop-engine activity (read by the daemon's Docker Desktop idle-quit): one file per shim process
# that is running a docker command on the laptop engine (named by its pid), and a file whose mtime
# is the last time the shim routed a command to the laptop.
LOCAL_ACTIVE_DIR = os.path.join(STATE_DIR, "local-active")
LOCAL_LAST_PATH = os.path.join(STATE_DIR, "local-last")
BIN_DIR = os.path.join(HOME, ".local", "bin")
HERE = os.path.dirname(os.path.realpath(__file__))
SHIM_SRC = os.path.join(HERE, "docker-shim")
ENTRY = os.path.join(HERE, "rdocker.py")   # the CLI entry point (launchd plist, ~/.local/bin/rdocker)
RRUN_SRC = os.path.join(HERE, "rrun")      # the `rrun` wrapper (~/.local/bin/rrun links here)
NPM_SHIM_SRC = os.path.join(HERE, "npm-shim")  # ~/.local/bin/npm: heavy `npm run` scripts -> rrun
RUNNER_SRC = os.path.join(HERE, "rr_runner.pl")   # the mini-side runner, sent with every rrun
RRUN_STATE = os.path.join(STATE_DIR, "rrun.json")  # last rrun result + runs in flight (status row)
# Version guarantee, layer 2: bump ONLY for a change every client must adopt (a protocol or label
# change the workers' other clients must not keep writing). A job's runner raises the worker's
# ~/rr/pool_version to this; a client that finds a higher one there (PROBE) updates its dotfiles
# (git pull --ff-only) and re-executes itself once before running anything (rd_run.check_version).
POOL_VERSION = 2
# rrun-<wt12>.lock (+ rrun-<wt12>.<k>.lock) in STATE_DIR: the worktree lanes - at most fleet.json wt_lanes
# rrun runs of one laptop worktree at once; rrun-<wt12>.gate: shared by every pool run, exclusive for a run
# that writes into the worktree (rd_run.take_wt_lanes);
# push-<host>.lock: one git push per worker at a time from this Mac (rd_run.push_lock)
PLIST_LABEL = "com.rdocker.forwarder"
PLIST_PATH = os.path.join(HOME, "Library", "LaunchAgents", PLIST_LABEL + ".plist")
UNITS_DIR = os.path.join(HERE, "units")          # launch agent templates installed by rd_setup
WARM_LABEL = "com.rdocker.warm"                  # `rdocker warm` loop (rd_warm), Mac clients
WARM_PLIST_PATH = os.path.join(HOME, "Library", "LaunchAgents", WARM_LABEL + ".plist")
WARM_LOG = os.path.join(STATE_DIR, "warm.log")   # one line per warm action
FLEET_PATH = os.path.join(HERE, "fleet.json")   # the machine registry (dotfiles, synced; no secrets)
FLEET_SSH_PATH = os.path.join(HOME, ".ssh", "config.d", "rdocker")   # the ssh Host blocks; rd_fleet owns + rewrites it
SYSTEMD_UNIT = "rdocker-forwarder.service"
SYSTEMD_PATH = os.path.join(HOME, ".config", "systemd", "user", SYSTEMD_UNIT)


def default_local_socket():
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    rootless = os.path.join(runtime, "docker.sock") if runtime else ""
    return rootless if rootless and os.path.exists(rootless) else "/var/run/docker.sock"

def server_linux(cfg):
    return (cfg.get("server_os") or "mac") == "linux"


def server_docker_bin(cfg):
    return cfg.get("server_docker_bin") or ("/usr/bin/docker" if server_linux(cfg) else "/opt/homebrew/bin/docker")


DEFAULTS = {
    "host": "macmini-docker",          # ssh Host alias (see ~/.ssh/config.d/rdocker)
    "ssh_hostname": "100.108.78.60",   # OpenDental Windows laptop, WSL2 Ubuntu (Tailscale) - the Docker host since 2026-11-01
    "ssh_user": "rd",
    "ssh_port": 2222,                  # sshd inside WSL (Windows' own sshd has 22)
    "host_ip": "",                     # tailnet IP (informational; health uses the ssh master)
    "remote_context": "mini",
    "remote_socket": "",               # mini docker socket, streamed over the SSH master
    "server_os": "linux",              # mac (Colima/launchd/brew) | linux (systemd dockerd, sudo -n)
    "server_docker_bin": "",           # real docker CLI on the server; "" = per server_os
    "local_context": "default" if IS_LINUX else "desktop-linux",
    "local_socket": default_local_socket() if IS_LINUX else os.path.join(HOME, ".docker", "run", "docker.sock"),
    "mode": "auto",                    # auto | mini | local | off
    "max_rtt_ms": 300,                 # auto mode: /_ping round-trip slower -> new throwaways on laptop
    "blip_wait_s": 30,                 # mini state unknown -> wait this long for it before refusing
    "local_idle_stop_min": 15,         # quit Docker Desktop after N idle minutes (0 = never)
    "local_autostart": False,          # never open Docker Desktop for a command (RDOCKER_LOCAL_START=1 does)
    # laptop-resident (sticky local); fallback = [{"name", "kind": container|compose, "ts"}]
    "pins": {"containers": [], "compose_projects": [], "fallback": []},
    "ephemeral_port_range": [20000, 29999],   # host ports the shim picks for `-p <ctr-port>`
    # Janitor (mini only). Labels: rdocker.keep=<anything but 0/false/no> exempts containers,
    # volumes and images; rdocker.ttl=<30m|2h|1d> hard lifetime.
    "janitor_interval_min": 10,
    "idle_stop_hours": 3,              # running, no net traffic + no TCP connections this long -> stop
    "exited_rm_hours": 24,             # stopped this long -> rm -v (plain rm if it mounts a kept volume)
    "image_unused_days": 3,            # no container used the image for this long -> image rm
    "disk_high_pct": 50,               # VM disk (30 GB) above this (~15 GB) -> rm unused images oldest-use first + cache
    "disk_critical_pct": 60,           # ...above this (~18 GB) also remove every stopped container now
    "volume_unused_days": 30,          # named volume unused this long -> removed (rdocker.keep exempts)
    "host_log_max_mb": 50,             # mini-side colima/lima log files are truncated past this
    "host_min_free_gb": 8,             # mini macOS disk free below this -> aggressive prune + warning
    # rrun: heavy jobs (test runner + its DB) run ON the mini (rd_run.py + rr_runner.pl).
    "rr_root": "rr",                   # mini dir under ~ (git/, w/, slots/, ...)
    "rr_base_branches": ["dev", "main", "master"],   # origin/<b> mirrored to the mini when present
    "rr_slots": 6,                     # max concurrent rrun commands on the mini (10 CPU / 16 GB)...
    "rr_slots_base": 2,                # ...this many always; the rest only while the mini has room:
    "rr_spare_min_free_pct": 25,       #    free memory % (kern.memorystatus_level) at least this
    "rr_spare_max_load": 1.5,          #    and 1-min load per CPU at most this
    "rr_spare_gap_s": 60,              #    and one more spare slot per this many s at most (0 = off; refills free)
    "rr_small": 1,                     # checks measured under both limits run on the agent's own Mac (rd_small); 0 = off,
                                       #   10 / 400 = only the tiny ones
    "rr_small_s": 60,
    "rr_small_mb": 1024,
    "rr_cont_aware": 1,                # pool: learn each worker's base slots + ceiling and price contention
                                       #   from its runs.log (rd_pool slowdown / knee); 0 = the constant base
    "rr_knee_gain": 0.10,              #   base = the last job count still adding this much throughput
    "rr_reconnect_wait_min": 10,       # mini unreachable before the command started: wait this long
                                       # for it to come back before running on the laptop instead
    "rr_wait_min": 360,                # give up waiting for a free slot after this. Giving up loses the place in
                                       # line, so it must outlast the line of a full pool: at 180, 37 runs on one
                                       # slow worker quit unrun within 2 h, some of them next in line
    "rr_hb_timeout": 60,               # mini kills the run after this many s without a laptop heartbeat
                                       # (before the command starts; once it runs, rr_detach_grace_s)
    "rr_detach_grace_s": 2700,         # a started command survives this long without its client (link
                                       # lost, e.g. this Mac asleep: it runs on detached, output spooled;
                                       # never past its own cap), then is cancelled; its result is kept
                                       # on the worker until then + 10 min
    "rr_detach_hb_s": 180,             # ... only this long once we had sent it INT (Ctrl-C, a tool's TERM)
    # link lost after GO: reconnect (fresh ssh, no shared master) for as long as the worker keeps the run
    # (rr_detach_grace_s after the loss or the last try that reached it), resuming the spooled output;
    "rr_reattach_backoff_s": [0, 5, 10, 20, 30, 60],   # waiting this long before each try (the last repeats)
    # hard wall-clock cap on the command per job class (minutes; RRUN_TIMEOUT=<min|0> overrides for
    # one run, 0 = no cap): past it the worker kills the command's process group -> exit 124
    "rr_timeout_min": {"light": 30, "normal": 30, "heavy": 60, "db": 90, "build": 60, "browser": 60},
    # ... raised per run to rr_timeout_pred_x x the scheduler's prediction for the chosen worker (never
    # lowered, at most rr_timeout_max_min; an explicit RRUN_TIMEOUT wins): rd_run.job_cap_s
    "rr_timeout_pred_x": 2.0,
    "rr_timeout_max_min": 240,
    "rr_exit_grace_s": 10,             # after the command's main process exits, its leftovers get this long
    "rr_silent_min": 1,                # "no output for N min" on stderr after this, then every 5x it;
                                       # never kills (RRUN_SILENT_MIN; 0 = off)
    "rr_status_every_s": 60,           # a run waiting for a slot / a worktree lane says so this often
    # placement (rd_pool.rank, rd_run.Mover): a job queues on the worker with the earliest predicted
    # finish for all of rr_wait_min, and moves at most rr_move_max times to one that became clearly faster
    "rr_move_max": 2,                  # moves per job while it waits for a slot (0 = never)
    "rr_move_poll_s": 15,              # a waiting job re-plans this often...
    "rr_move_first_s": 3,              # ...first this long after its first WAIT (a lost race moves at once)
    "rr_move_gain_ratio": 0.25,        # another worker must finish this share sooner than here...
    "rr_move_min_gain_s": 30,          # ...plus this many seconds
    "rr_slow_gain_ratio": 0.25,        # a worker over its fleet.json max_cost_s goes first only when its
    "rr_slow_gain_s": 15,              #    pessimistic finish beats the best other's by this share + seconds
    "rr_miss_x": 5,                    # a run over this x its prediction is a wild miss (fed back: rd_pool ev.miss)
    "rr_push_timeout_s": 300,          # a git push to a worker that takes longer = that worker is out
    # the pool tier of the result cache (rd_cache: ~rd/rr/rcache on the fleet's home worker, singleflight)
    "rr_pool_cache": True,             # false: this Mac's cache only
    "rr_pool_cache_stale_s": 90,       # a waiter takes over a lease its owner has not refreshed this long
    "rr_pool_cache_refresh_s": 30,     # the lease holder refreshes it this often
    "rr_pool_cache_poll_s": 5,         # a waiter polls the home worker at most this far apart
    # "rr_wt_wait_min": N              # wait for this worktree's lock at most N min (default: the job's cap)
    # `rdocker warm` (rd_warm, the client launch agent com.rdocker.warm): pre-warm each worker with
    # the repos this client ran rrun in lately (push the mirror, install deps), politely
    "rr_warm_interval_s": 300,         # between warm passes
    "rr_warm_tick_s": 60,              # reachability check between passes: a worker back online => pass now
    "rr_warm_window_h": 48,            # repos with an rrun line in route.log this recent
    "rr_warm_max_repos": 2,            # at most this many repos per pass (most recently used first)
    "rr_warm_max_load": 0.7,           # warm a worker only while its load1 / ncpu is below this
    "rr_warm_trigger": True,           # rrun starts a background `rdocker warm --once --repo` when a worker is cold for it
    "rr_warm_trigger_every_s": 600,    # ...at most once per repo + lockfiles in this long
    # evidence-based placement (rd_pool.Model; each worker's runs.log)
    "rr_history_days": 14,             # evidence window (fleet.json history_since cuts it further per worker)
    "rr_history_rows": 300,            # rates (infra, setup) over the last this many runs of it
    "rr_isa_days": 7,                  # a repo whose command died of SIGILL (exit 132) on a worker skips it this long
    # untracked/ignored env files copied for a run (basename globs), looked up ONLY in the repo
    # root, the command's cwd and the deps (lockfile) dirs; a symlink resolving outside the
    # worktree is skipped. 0600 on the mini and deleted when the run ends
    "rr_env_allow": [".env", ".env.test*", ".env.local"],
    # laptop env vars passed through to the remote command (fnmatch); `rrun -e K[=V]` adds more
    "rr_env_pass": ["CI", "DEBUG", "TEST_DB_*", "VITEST_*", "RR_NODE", "A5_SMOKE_ALLOW_LOCAL_DOCKER"],
    # Repo policy + run-local Postgres lane (rd_pnpm; rr_runner.pl; 2026-11-13). A git worktree whose top-level
    # package.json name is `repo_package` is under the policy for EVERY rrun command: no env file is ever
    # shipped (rd_run.build_overlay drops .env* except *.example/*.sample/*.template; a TRACKED one refuses the
    # run before anything ships, needs-human), no client DATABASE_URL* / PG* var is forwarded (only the runner
    # sets them), `strip_env` globs are dropped, and the runner re-checks the whole mirror for .env* before
    # installing. Every command there gets the lane unless rd_pnpm proves it runs only tsc / eslint: a fresh
    # `image` container (superuser user/password, database db, tmpfs data, published on 127.0.0.1 only,
    # removed by its id at the end), then the `setup` steps BEFORE GO (GITHUB_ENV = a private file), then
    # `app_url_env` must read exactly postgres://<app_role>:${pw}@127.0.0.1:<this run's port>/<db> or the run is
    # refused (65); a failed step is exit 79. The app role's password is generated per run by the setup step,
    # lives only in that container (loopback, tmpfs) and dies with it.
    "rr_pg_lanes": [{
        "repo_package": "david",
        "image": "postgres:16-alpine", "user": "david", "password": "david", "db": "postgres",
        "setup": [["pnpm", "db:migrate"], ["pnpm", "db:provision"]],   # provision: the david_app_login role
        "app_role": "david_app_login", "app_url_env": "DATABASE_URL_APP",
        "env": {"MESSAGING_TRANSPORT": "echo", "CALL_TRANSPORT": "echo"},
        "strip_env": ["TWILIO_*", "RETELL_*", "OPENROUTER_*", "SEED_ALLOW_REMOTE", "HAMMER_ALLOW_REMOTE_DB",
                      "APP_LOGIN_PASSWORD", "GITHUB_ENV", "GITHUB_ACTIONS"],
    }],
    # heavy commands (re.search on a command line or an npm_lifecycle_event) that belong on the mini
    "rr_route_patterns": [r"(^|\s)test:db(:rls)?(\s|$)",
                          r"(^|\s)release:rehearse:migrations(\s|$)",
                          r"(^|[\s/])test-with-db\.mjs(\s|$)",
                          r"(^|\s)check:db-all(\s|$)",   # dentall's 90-link guard sweep: pure CPU
                          r"(^|[\s/])run-guard-tier\.mjs(\s|$)",   # guard tiers (git diff vs origin/dev)
                          r"(^|\s)check:server-test-typecheck(\s|$)",
                          r"(^|[\s/])tsc(\s+\S+)*\s+--noEmit(\s|$)",   # whole-project typechecks
                          # a WHOLE vitest suite (flags only, no file/dir args); one or two files stay local
                          r"(^|[\s/])vitest\s+run(\s+(-\S+|[0-9]*>>?\s*&?\S+))*\s*$",
                          # BY CATEGORY, so new job names need no new rule: every check / lint / typecheck /
                          # verify script and every test:* script, except browser/e2e/watch ones (laptop)
                          r"(^|\s)(check|lint|typecheck|type-check|verify)"
                          r"(?![\w:.-]*(e2e|playwright|browser|watch|:ui(?=$|[\s:])))(:[\w:.-]*)?(\s|$)",   # check:ui-* is a check
                          r"(^|\s)test:(?![\w:.-]*(e2e|playwright|browser|watch|ui\b))[\w:.-]+(\s|$)",
                          r"(^|[\s/])jest(\s+(-\S+|[0-9]*>>?\s*&?\S+))*\s*$",   # a whole jest suite
                          r"(^|[\s/])eslint(\s+\S+)*\s+\.(\s|$)",               # eslint over the whole tree
                          # a node script that asks for a big heap is heavy by its own admission
                          r"(^|[\s/])node\s+(\S+\s+)*--max-old-space-size=[0-9]{4,}",
                          # vitest over a DIRECTORY (an argument with no file extension) = many files
                          r"(^|[\s/])vitest\s+run\s+(\S+\s+)*[A-Za-z0-9_][\w-]*(/[\w-]+)+/?(\s|$)"],
}

HEALTH_TTL = 30          # seconds a health reading stays fresh for the shim
PERIODIC = 15            # daemon full reconcile / health interval


# ---------------------------------------------------------------------------- utilities

def ensure_dirs():
    for d in (CFG_DIR, STATE_DIR):
        os.makedirs(d, exist_ok=True)


class ConfigWriteError(RuntimeError):
    """config.json could not be locked or written. Config writes fail closed (state writes don't)."""


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    """Atomic write: unique temp file in the same dir, fsync, rename. Never leaves a torn file."""
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix="." + os.path.basename(path) + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@contextmanager
def file_lock(lock_path, fail_closed=False):
    """Exclusive advisory flock on `lock_path` for the duration of the block.

    fail_closed=False (state files): if the lock cannot be taken, log and proceed unlocked - the
    write itself is still atomic. fail_closed=True (config): raise ConfigWriteError instead."""
    fh = None
    try:
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        fh = open(lock_path, "a+")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    except OSError as e:
        if fh is not None:
            fh.close()
            fh = None
        if fail_closed:
            raise ConfigWriteError("cannot lock %s: %s" % (lock_path, e))
        log("lock %s unavailable (%s); writing unlocked" % (lock_path, e))
    try:
        yield
    finally:
        if fh is not None:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            finally:
                fh.close()


def update_json(path, fn, default=None, fail_closed=False):
    """Read-modify-write `path` under its sidecar `<path>.lock`; fn(current) returns the new data."""
    with file_lock(path + ".lock", fail_closed=fail_closed):
        cur = load_json(path, default)
        new = fn(copy.deepcopy(cur) if cur is not None else cur)
        try:
            save_json(path, new)
        except OSError as e:
            if fail_closed:
                raise ConfigWriteError("cannot write %s: %s" % (path, e))
            raise
        return new


def write_state(path, data):
    """Whole-file state write (health/forwards) that never raises - a full disk must not kill the
    daemon or break a docker call."""
    try:
        save_json(path, data)
    except OSError as e:
        log("state write %s failed: %s" % (os.path.basename(path), e))


# ---------------------------------------------------------------------------- janitor stop record
# Both janitors record the containers they idle-stopped: state file "stopped_by_janitor" =
# {container id: {"name", "ts" (wall), "idle_h"}}. The shim auto-starts such a container before an
# exec/cp/attach/top/port/logs -f at it; a user `stop`/`rm` of the name clears its entry, so a
# container the USER stopped is never auto-started.
STOPPED_KEY = "stopped_by_janitor"
STOPPED_KEEP_S = 7 * 86400      # entries older than this are dropped (the janitor rm's at 24 h)


def janitor_state_path(target):
    """'mini' -> janitor.json, 'local' -> laptop_janitor.json."""
    return JANITOR_PATH if target == "mini" else LAPTOP_JANITOR_PATH


def record_janitor_stops(path, stops, now=None):
    """Merge {cid: {"name", "ts", "idle_h"}} into the record at `path`, dropping old entries."""
    if not stops:
        return
    now = time.time() if now is None else now

    def apply(st):
        cur = st.get(STOPPED_KEY) if isinstance(st.get(STOPPED_KEY), dict) else {}
        cur = {k: v for k, v in cur.items() if isinstance(v, dict)
               and isinstance(v.get("ts"), (int, float)) and now - v["ts"] < STOPPED_KEEP_S}
        cur.update(stops)
        return {**st, STOPPED_KEY: cur}
    update_state(path, apply)


def janitor_stops(path):
    rec = (load_json(path, {}) or {})
    rec = rec.get(STOPPED_KEY) if isinstance(rec, dict) else None
    return {k: v for k, v in rec.items() if isinstance(v, dict)} if isinstance(rec, dict) else {}


_ID_PREFIX = re.compile(r"^[0-9a-f]{12,64}$")


def stop_matches(cid, rec, ref):
    """Does a user reference name this recorded container? Exact name, or an id prefix of >= 12 hex
    chars (a short name must never hit another container's record by id prefix)."""
    ref = (ref or "").lstrip("/")
    return bool(ref) and (rec.get("name") == ref
                          or (bool(_ID_PREFIX.match(ref)) and cid.startswith(ref)))


def find_janitor_stop(stops, ref):
    """-> (cid, rec) for `ref` in a stopped_by_janitor map: an exact name match wins over an id-prefix
    match; None when neither."""
    ref = (ref or "").lstrip("/")
    by_name = [(c, r) for c, r in stops.items() if r.get("name") == ref]
    if by_name:
        return max(by_name, key=lambda cr: cr[1].get("ts") or 0)
    return next(((c, r) for c, r in stops.items() if stop_matches(c, r, ref)), None)


def drop_janitor_stops_ids(path, ids):
    """A janitor pass saw these containers running: they are no longer janitor-stopped."""
    ids = set(ids)
    if not ids or not ids & set(janitor_stops(path)):
        return

    def apply(st):
        rec = st.get(STOPPED_KEY) if isinstance(st.get(STOPPED_KEY), dict) else {}
        return {**st, STOPPED_KEY: {c: r for c, r in rec.items() if c not in ids}}
    update_state(path, apply)


def clear_janitor_stops(refs, paths=None):
    """Drop record entries named by `refs` (from both state files unless `paths`). No write unless
    something matches. Never raises."""
    for path in paths or (JANITOR_PATH, LAPTOP_JANITOR_PATH):
        cur = janitor_stops(path)
        if not any(stop_matches(c, r, ref) for c, r in cur.items() for ref in refs):
            continue

        def apply(st):
            rec = st.get(STOPPED_KEY) if isinstance(st.get(STOPPED_KEY), dict) else {}
            return {**st, STOPPED_KEY: {c: r for c, r in rec.items() if not (
                isinstance(r, dict) and any(stop_matches(c, r, ref) for ref in refs))}}
        update_state(path, apply)


def update_state(path, fn):
    """Fail-soft read-modify-write of a state file (janitor ledger). Returns the new data or None."""
    try:
        return update_json(path, lambda cur: fn(cur if isinstance(cur, dict) else {}), default={})
    except OSError as e:
        log("state update %s failed: %s" % (os.path.basename(path), e))
        return None


MIGRATIONS = ("rtt300",)   # recorded in config["migrated"] so each runs exactly once


def migrate_cfg(user):
    """-> (user', changed). rtt300: max_rtt_ms 150 measured raw TCP; the probe is now a docker
    round-trip (~2 RTT), so a stored 150 becomes 300."""
    done = set(user.get("migrated") or [])
    out = dict(user)
    changed = False
    if "rtt300" not in done:
        if out.get("max_rtt_ms") == 150:
            out["max_rtt_ms"] = 300
            changed = True
        done.add("rtt300")
    out["migrated"] = sorted(done)
    return out, changed


def merge_cfg(user):
    """DEFAULTS deep-merged with the stored (non-default) keys, migrations applied."""
    user, _ = migrate_cfg(user if isinstance(user, dict) else {})
    cfg = copy.deepcopy(DEFAULTS)
    if IS_LINUX:
        cfg["local_context"] = "default"
        cfg["local_socket"] = default_local_socket()
    cfg.update({k: copy.deepcopy(v) for k, v in user.items() if k != "pins"})
    cfg["pins"].update(copy.deepcopy(user.get("pins") or {}))
    return cfg


def cfg_diff(cfg):
    """Only the keys whose value differs from DEFAULTS, so later default changes take effect."""
    defaults = dict(DEFAULTS)
    if IS_LINUX:
        defaults.update(local_context="default", local_socket=default_local_socket())
    out = {k: v for k, v in cfg.items() if k != "pins" and (k not in defaults or v != defaults[k])}
    pins = {k: v for k, v in (cfg.get("pins") or {}).items() if DEFAULTS["pins"].get(k) != v}
    if pins:
        out["pins"] = pins
    out["migrated"] = sorted(set(cfg.get("migrated") or []) | set(MIGRATIONS))
    return out


def update_cfg(fn):
    """Locked read-modify-write of config.json (fail closed). fn(merged cfg) -> new merged cfg."""
    def apply(stored):
        return cfg_diff(fn(merge_cfg(stored if isinstance(stored, dict) else {})))
    return merge_cfg(update_json(CFG_PATH, apply, default={}, fail_closed=True))


def save_cfg(cfg):
    """Replace the stored config with `cfg` (non-default keys only), under the config lock."""
    return update_cfg(lambda _cur: cfg)


def load_cfg():
    user = load_json(CFG_PATH, {})
    if not isinstance(user, dict):
        user = {}
    if migrate_cfg(user)[1]:
        try:
            update_cfg(lambda c: c)          # persist the migration once; memory is right anyway
        except (ConfigWriteError, OSError) as e:
            log("config migration not persisted: %s" % e)
    return merge_cfg(user)


def say(msg):
    sys.stderr.write("rdocker: " + msg + "\n")


LOG_MAX = 10_000_000     # bytes; a log past this is rotated to <log>.1 (one generation kept; route.log ~2 MB/day -> ~1 week)


def log(msg, path=LOG_PATH):
    """Append one line to `path` (daemon.log / route.log). Many shim processes write route.log at
    once, so the size check + rotation + append run under the sidecar flock `<path>.lock`: exactly
    one writer rotates, and no line lands in a file that is being renamed away. The line goes out as
    a single O_APPEND write. If the lock cannot be taken the line is still appended, unrotated.
    Never raises (deliberately not file_lock(): that logs its own failures through here)."""
    line = (time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n").encode("utf-8", "replace")
    lk = None
    try:
        ensure_dirs()
        try:
            lk = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o644)
            fcntl.flock(lk, fcntl.LOCK_EX)
        except OSError:
            if lk is not None:
                os.close(lk)
            lk = None
        if lk is not None:
            try:
                if os.path.getsize(path) > LOG_MAX:
                    os.replace(path, path + ".1")
            except OSError:
                pass
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except OSError:
        pass
    finally:
        if lk is not None:
            os.close(lk)      # closing releases the flock


def real_docker():
    """The actual docker CLI: first `docker` on PATH (plus known spots) that is not our shim."""
    shim = os.path.realpath(SHIM_SRC)
    if IS_LINUX:
        dirs = [d for d in os.environ.get("PATH", "").split(":")
                if os.path.realpath(d) != os.path.realpath(BIN_DIR)] + [
                    "/usr/bin", "/usr/local/bin", "/snap/bin"]
    else:
        dirs = os.environ.get("PATH", "").split(":") + [
            "/usr/local/bin", "/opt/homebrew/bin", "/Applications/Docker.app/Contents/Resources/bin"]
    for d in dirs:
        p = os.path.join(d, "docker")
        rp = os.path.realpath(p)
        # skip our shim wherever it lives (repo, staging copy, a backup) - exec-ing it would loop
        if os.path.isfile(p) and os.access(p, os.X_OK) and rp != shim \
                and os.path.basename(rp) != "docker-shim":
            return p
    if IS_LINUX:
        raise SystemExit("rdocker: install the docker CLI: sudo apt install docker.io (the engine may stay off)")
    raise SystemExit("rdocker: no real docker CLI found (install Docker Desktop or `brew install docker`)")


def run(cmd, timeout=30, input_=None):
    """Run a command quietly; return (rc, stdout, stderr). Never raises on failure. `input_` may be
    bytes (replayed verbatim, e.g. a buffered `compose -f -` file); output is still returned as str."""
    raw = isinstance(input_, bytes)
    try:
        p = subprocess.run(cmd, capture_output=True, text=not raw, timeout=timeout, input=input_)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 124, "", str(e)
    if raw:
        return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
    return p.returncode, p.stdout, p.stderr


# The shim's stdin, read once when a command needs it replayed to more than one docker process
# (`compose -f -`: the model render and the user's real command both read the compose file from
# stdin). None until buffer_stdin() runs; afterwards every docker the shim starts gets these bytes.
STDIN_REPLAY = {"data": None}


def buffer_stdin():
    if STDIN_REPLAY["data"] is None:
        stream = getattr(sys.stdin, "buffer", None)
        STDIN_REPLAY["data"] = stream.read() if stream is not None else b""
    return STDIN_REPLAY["data"]


def dk(ctx, *args, timeout=30):
    return run([real_docker(), "--context", ctx] + list(args), timeout=timeout)


# ---------------------------------------------------------------------------- attention (walk-away)

# Conditions a human must look at, kept while they hold: [{"key", "msg", "since"}] in attention.json
# (read-modify-write under its sidecar lock; one entry per key). Producers set a key when the
# condition appears and clear it when it resolves. `rdocker status` lists them as WARN rows; the
# shim prints one stderr line per item at most once per ATTENTION_NOTIFY_EVERY (attention-shown.json).
ATTENTION_PATH = os.path.join(STATE_DIR, "attention.json")
ATTENTION_SHOWN_PATH = os.path.join(STATE_DIR, "attention-shown.json")   # {key: wall time shown}
ATTENTION_NOTIFY_EVERY = 3600


def attention_items():
    """Current attention items (well-formed entries only)."""
    cur = load_json(ATTENTION_PATH, [])
    return [i for i in (cur if isinstance(cur, list) else [])
            if isinstance(i, dict) and isinstance(i.get("key"), str) and i.get("msg")]


def _attention_update(fn):
    """Fail-soft locked update of attention.json; fn(list) -> list. Writes only when it changed."""
    try:
        with file_lock(ATTENTION_PATH + ".lock"):
            cur = attention_items()
            new = fn([dict(i) for i in cur])
            if new != cur:
                save_json(ATTENTION_PATH, new)
            return new
    except OSError as e:
        log("attention update failed: %s" % e)
        return None


def attention_set(key, msg, now=None):
    """Raise (or re-word) attention item `key`. `since` is kept while the key stays set."""
    now = time.time() if now is None else now

    def apply(items):
        for i in items:
            if i["key"] == key:
                i["msg"] = msg
                return items
        return items + [{"key": key, "msg": msg, "since": now}]
    if not any(i["key"] == key and i["msg"] == msg for i in attention_items()):
        _attention_update(apply)


def attention_clear(*keys):
    """Drop the items whose key is in `keys` (no write when none of them is set)."""
    if any(i["key"] in keys for i in attention_items()):
        _attention_update(lambda items: [i for i in items if i["key"] not in keys])


def attention_notify(now=None):
    """Shim side: one stderr line per attention item not shown in the last ATTENTION_NOTIFY_EVERY
    seconds (any shim on this laptop). Never stdout, never raises, never changes the exit code."""
    try:
        items = attention_items()
        if not items:
            return []
        now = time.time() if now is None else now

        def stale(shown, i):
            t = shown.get(i["key"]) if isinstance(shown, dict) else None
            return not isinstance(t, (int, float)) or not 0 <= now - t < ATTENTION_NOTIFY_EVERY

        if not any(stale(load_json(ATTENTION_SHOWN_PATH, {}), i) for i in items):
            return []
        out = []

        def apply(shown):
            shown = {k: v for k, v in shown.items() if any(i["key"] == k for i in items)}
            for i in items:
                if stale(shown, i):        # re-checked under the lock: parallel shims print once
                    out.append(i["msg"])
                    shown[i["key"]] = now
            return shown
        update_state(ATTENTION_SHOWN_PATH, apply)
        for msg in out:
            say("needs attention: %s (run rdocker status)" % msg)
        return out
    except Exception as e:      # a notice must never break a docker call
        log("attention notice failed: %r" % e, path=ROUTE_LOG)
        return []
