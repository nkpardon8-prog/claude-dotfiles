"""rdocker rd_daemon: launchd forwarder daemon loop, tailscale kick, global docker context.

Split out of rdocker.py; see rdocker.py for the overview.
"""
import glob
import json
import os
import select
import shutil
import subprocess
import sys
import time

import rd_common
import rd_args
import rd_tunnel
import rd_route
import rd_janitor
import rd_reporter

TS_CLI = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"


def tailscale_running():
    cli = (shutil.which("tailscale") or "/usr/bin/tailscale") if rd_common.IS_LINUX else TS_CLI
    rc, out, _ = rd_common.run([cli, "status", "--json"], timeout=8)
    try:
        return json.loads(out).get("BackendState") == "Running"
    except ValueError:
        return False


def tailscale_up():
    """Start laptop Tailscale if it is installed but stopped. True if we changed something."""
    if not rd_common.IS_MAC:
        return False
    if not os.path.exists(TS_CLI) or tailscale_running():
        return False
    rd_common.run(["open", "-ga", "Tailscale"], timeout=10)
    time.sleep(3)
    rd_common.run([TS_CLI, "up"], timeout=20)
    return tailscale_running()


# ---------------------------------------------------------------------------- daemon

def set_global_context(cfg, target):
    want = cfg["remote_context"] if target == "mini" else cfg["local_context"]
    rc, out, _ = rd_common.run([rd_common.real_docker(), "context", "show"], timeout=10)
    if rc == 0 and out.strip() != want:
        rd_common.run([rd_common.real_docker(), "context", "use", want], timeout=10)
        rd_common.log("global docker context -> " + want)


def context_target(cfg, resolved=None):
    """Engine the GLOBAL docker context should follow (tools that skip the shim read it). In auto mode
    a mini outage (e.g. the minutes after a laptop boot, before Tailscale is up) points it at the laptop
    only when laptop Docker is actually running or may be started; aiming it at a stopped Docker
    Desktop just invites some tool to launch it."""
    target, why = resolved or rd_tunnel.resolve_target(cfg)
    if target == "local" and not why.startswith("mode=") and not rd_tunnel.local_engine_up(cfg) \
            and not rd_tunnel.local_start_allowed(cfg):
        return "mini"
    return target


# Scheduling uses time.monotonic(): a wall-clock jump (NTP step, manual change) must neither fire
# every job at once nor starve them. Wall-clock time is only for persisted timestamps (local-last).
TS_KICK_EVERY = 300          # seconds between laptop Tailscale start attempts
ENGINE_KICK_EVERY = 600      # seconds between mini engine (colima) start attempts
JANITOR_FIRST_DELAY = 60     # first janitor run this long after daemon start
EVENTS_BACKOFF_MAX = 300     # events watcher restart backoff cap (seconds)
EVENTS_HEALTHY_AFTER = 60    # a watcher that lived this long resets the backoff
SYNC_ACTIONS = ("start", "die", "destroy", "stop", "kill", "unpause", "restart")
MODULES = ("rd_common", "rd_args", "rd_tunnel", "rd_route", "rd_janitor", "rd_daemon", "rd_run", "rd_setup",
           "rd_reporter")


def due(last_mono, interval, now_mono):
    """A job last run at `last_mono` (None = never) is due again `interval` seconds later."""
    return last_mono is None or now_mono - last_mono >= interval


def engine_fail_since(prev_since, h, now):
    """Monotonic start of the current run of ENGINE probe failures (live tunnel, silent engine), or
    None. A success or a tunnel-class failure ends the run: a flaky network must never restart the
    mini's Colima."""
    if not h.get("docker_ok") and h.get("failure") == "engine":
        return now if prev_since is None else prev_since
    return None


def kick_args(fail_since, last_kick, now):
    """-> argv extras for a kick job if one is due now, else None. `fail_since` = monotonic start of
    the engine-failure run. Due every ENGINE_KICK_EVERY, and once right when the run has lasted
    ENGINE_RESTART_AFTER_S. `--restart-ok` (run >= ENGINE_RESTART_AFTER_S) lets the job consider a
    VM-up restart; the job still requires the mini-side dead_check() to agree."""
    crossed = fail_since + rd_janitor.ENGINE_RESTART_AFTER_S
    long_enough = now >= crossed
    just_crossed = long_enough and (last_kick is None or last_kick < crossed)
    if not (due(last_kick, ENGINE_KICK_EVERY, now) or just_crossed):
        return None
    return ["--restart-ok"] if long_enough else []


FLAG_CHECK_EVERY = 86400     # daemon: compare the docker CLI's flags with rd_args.SPECS daily
FLAG_DRIFT_ATTENTION = "flag-drift"


def flag_drift_check():
    """Run the laptop docker CLI's `--help` for every command rd_args parses, diff the flags it
    lists against rd_args.SPECS; new ones -> the `flag-drift` attention item (cleared when none).
    -> sorted ["<cmd> <flag>", ...] or None when no help text could be read."""
    try:
        real = rd_common.real_docker()
    except SystemExit:
        return None

    def helper(argv):
        rc, out, err = rd_common.run([real] + argv, timeout=20)
        return out if rc == 0 else None
    drift = rd_args.flag_drift(helper)
    if drift is None:
        return None
    if drift:
        rd_common.attention_set(FLAG_DRIFT_ATTENTION, "docker CLI has %d flag(s) rdocker doesn't "
                                "know: %s - add them to rd_args.SPECS"
                                % (len(drift), ", ".join(drift[:8]) + (" ..." if len(drift) > 8 else "")))
        rd_common.log("docker CLI flags missing from rd_args.SPECS: %s" % ", ".join(drift))
    else:
        rd_common.attention_clear(FLAG_DRIFT_ATTENTION)
    return drift


# ---------------------------------------------------------------------------- detached jobs

def spawn_job(name, jobs, extra=()):
    """Start `rdocker <name> [extra...]` (janitor-run / kick) detached, so a hung job never blocks
    the loop. The job takes its own non-blocking lock, so a still-running previous one exits 0."""
    try:
        jobs[name] = subprocess.Popen([sys.executable, "-I", rd_common.ENTRY, name] + list(extra),
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as e:
        rd_common.log("cannot start %s: %s" % (name, e))


def reap_jobs(jobs):
    """poll() finished jobs (no zombies); also reap children a pre-reload daemon image started."""
    for name, child in list(jobs.items()):
        rc = child.poll()
        if rc is not None:
            del jobs[name]
            if rc:
                rd_common.log("%s exited rc=%s" % (name, rc))
    try:
        while os.waitpid(-1, os.WNOHANG)[0] > 0:
            pass
    except ChildProcessError:
        pass


# ---------------------------------------------------------------------------- Docker Desktop idle-quit

def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def live_local_markers():
    """Count `local-active/<pid>` markers whose pid is alive; delete the dead/garbage ones."""
    live = 0
    try:
        names = os.listdir(rd_common.LOCAL_ACTIVE_DIR)
    except OSError:
        return 0
    for n in names:
        if n.isdigit() and int(n) > 0 and pid_alive(int(n)):
            live += 1
            continue
        try:
            os.unlink(os.path.join(rd_common.LOCAL_ACTIVE_DIR, n))
        except OSError:
            pass
    return live


def last_local_route():
    """Wall-clock time the shim last routed a command to the laptop (None = never)."""
    try:
        return os.path.getmtime(rd_common.LOCAL_LAST_PATH)
    except OSError:
        return None


def desktop_idle(running_local, markers_alive, last_route_wall, now_wall, quiet_s):
    """Docker Desktop is idle only when no laptop container runs, no shim is running a laptop
    command, and nothing was routed to the laptop for `quiet_s`. A future `last_route_wall` (wall
    clock stepped back) counts as recent."""
    if running_local or markers_alive:
        return False
    return last_route_wall is None or now_wall - last_route_wall >= quiet_s


def list_local(cfg, ctx_key="local_context"):
    """-> (set of (name, kind) on the laptop engine - every container, kind "container", and every
    compose project, kind "compose" - , wall time the listing started), or (None, t) on failure.
    ctx_key="remote_context" lists the mini the same way."""
    t = time.time()
    rc, out, _ = rd_common.dk(cfg[ctx_key], "ps", "-a", "--format",
                              '{{.Names}}\t{{.Label "com.docker.compose.project"}}', timeout=15)
    if rc != 0:
        return None, t
    present = set()
    for line in out.splitlines():
        name, _, proj = line.strip().partition("\t")
        present |= {(n, kind) for n, kind in ((name, "container"), (proj, "compose")) if n}
    return present, t


def fmt_pins(entries):
    return ", ".join("%s/%s" % (k, n) for n, k in entries)


def snapshot_local_pins(cfg):
    """Fallback pins become exactly the laptop's containers (and compose projects) as Desktop
    quits, so a later command naming one starts Desktop and runs there instead of "not found" on
    the mini - and pins for things that no longer exist anywhere go away instead of piling up.
    -> True when the pins are saved."""
    present, listed_at = list_local(cfg)
    if present is None:
        return False
    # A name / compose project that also exists on the mini must NOT be pinned to the laptop: the
    # pin would send `docker compose up` for a project moved to the mini back to the laptop (a
    # second copy on stale data). Mini not listable -> no snapshot, so Desktop stays up for now.
    on_mini, _ = list_local(cfg, "remote_context")
    if on_mini is None:
        rd_common.log("laptop pins snapshot skipped: mini not listable - keeping Docker Desktop up")
        return False
    present = present - on_mini
    try:
        added, dropped = rd_route.sync_fallback_pins(present, listed_at, replace=True)
    except (rd_common.ConfigWriteError, OSError) as e:
        rd_common.log("laptop pins snapshot not saved (%s) - keeping Docker Desktop up" % e)
        return False
    if added:
        rd_common.log("pinned laptop containers before quitting Desktop: %s" % fmt_pins(added))
    if dropped:
        rd_common.log("dropped stale fallback pins before quitting Desktop: %s" % fmt_pins(dropped))
    return True


def prune_fallback_pins(cfg):
    """Desktop is up: drop fallback pins whose container / compose project no longer exists on the
    laptop. No docker call unless there are fallback pins, no config write unless one goes."""
    if not cfg["pins"].get("fallback") or not rd_tunnel.local_engine_up(cfg):
        return []
    present, listed_at = list_local(cfg)
    if present is None:
        return []
    cutoff = listed_at - rd_route.FALLBACK_PIN_GRACE
    if not any((p.get("name"), p.get("kind")) not in present and rd_route.fallback_ts(p) <= cutoff
               for p in cfg["pins"]["fallback"] if isinstance(p, dict)):
        return []
    try:
        _, dropped = rd_route.sync_fallback_pins(present, listed_at, replace=False)
    except (rd_common.ConfigWriteError, OSError) as e:
        rd_common.log("stale fallback pins not dropped: %s" % e)
        return []
    if dropped:
        rd_common.log("dropped fallback pins gone from the laptop: %s" % fmt_pins(dropped))
    return dropped


def idle_step(cfg, target, st, now_mono, now_wall):
    """Quit an idle laptop engine (that's the RAM we came here to free). st["idle_since"] is the
    monotonic time the idle condition started holding."""
    if not rd_common.IS_MAC:
        st["idle_since"] = None
        return False
    quiet = cfg["local_idle_stop_min"] * 60
    if not (quiet and target == "mini" and rd_tunnel.local_engine_up(cfg)):
        st["idle_since"] = None
        return False
    rc, out, _ = rd_common.dk(cfg["local_context"], "ps", "-q", timeout=10)
    if rc != 0 or not desktop_idle(bool(out.strip()), live_local_markers(), last_local_route(),
                                   now_wall, quiet):
        st["idle_since"] = None
        return False
    if st.get("idle_since") is None:
        st["idle_since"] = now_mono
    if now_mono - st["idle_since"] < quiet:
        return False
    st["idle_since"] = None
    if not snapshot_local_pins(cfg):
        return False
    rd_common.log("local engine idle %d min -> quitting Docker Desktop" % cfg["local_idle_stop_min"])
    # the app's AppleScript name is "Docker": `quit app "Docker Desktop"` silently did nothing, so
    # Docker Desktop never quit and kept ~1.5 GB (found 2026-10-15)
    rd_common.run(["osascript", "-e", 'quit app "Docker"'], timeout=20)
    return True


# ---------------------------------------------------------------------------- self-reload

def module_mtimes():
    paths = [rd_common.ENTRY] + sorted(glob.glob(os.path.join(rd_common.HERE, "rd_*.py")))
    out = {}
    for p in paths:
        try:
            out[p] = os.stat(p).st_mtime
        except OSError:
            out[p] = None
    return out


def code_mtime(mtimes):
    """Newest mtime of the rdocker code files (None when none could be read)."""
    vals = [m for m in mtimes.values() if m is not None]
    return max(vals) if vals else None


def import_check():
    """-> (ok, error text): do the modules on disk import cleanly in a fresh interpreter?"""
    code = "import sys; sys.path.insert(0, %r); import %s" % (rd_common.HERE, ", ".join(MODULES))
    rc, out, err = rd_common.run([sys.executable, "-I", "-c", code], timeout=30)
    return rc == 0, (err or out).strip()[-300:]


def should_reload(old_mtimes, new_mtimes, import_ok):
    return new_mtimes != old_mtimes and bool(import_ok)


def reload_step(st, before_exec=None, command="daemon"):
    """Re-exec this background process (`rdocker <command>`) when its code changed on disk - only if the new code imports cleanly;
    otherwise log once per changed mtime set and keep running the old code."""
    now = module_mtimes()
    if now == st["mtimes"] or now == st.get("reload_failed"):
        return False
    ok, err = import_check()
    if not should_reload(st["mtimes"], now, ok):
        rd_common.log("code changed but does not import - keeping the running %s: %s" % (command, err))
        st["reload_failed"] = now
        return False
    rd_common.log("code changed -> reloading %s" % command)
    if before_exec:
        before_exec()
    os.execv(sys.executable, [sys.executable, "-I", rd_common.ENTRY, command])
    return True


# ---------------------------------------------------------------------------- mini events

def parse_event(line):
    """`docker events --format '{{json .}}'` line -> container action ('start', 'die', ...) or None
    for anything malformed."""
    try:
        ev = json.loads(line)
    except ValueError:
        return None
    if not isinstance(ev, dict):
        return None
    action = ev.get("Action") or ev.get("status")
    return action if isinstance(action, str) else None


def start_events(cfg):
    try:
        p = subprocess.Popen(
            [rd_common.real_docker(), "--context", cfg["remote_context"], "events",
             "--filter", "type=container", "--format", "{{json .}}"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    except OSError as e:
        rd_common.log("cannot start events watcher: %s" % e)
        return None
    rd_common.log("watching mini container events")
    return p


def stop_child(p):
    if p is not None and p.poll() is None:
        p.terminate()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()


# ---------------------------------------------------------------------------- loop

def daemon():
    rd_common.log("daemon start pid=%d" % os.getpid())
    start = time.monotonic()
    st = {"idle_since": None, "mtimes": module_mtimes(), "reload_failed": None,
          "engine_fail_since": None}
    rd_common.write_state(rd_common.DAEMON_PATH, {"pid": os.getpid(), "started": time.time(),
                                                  "code_mtime": code_mtime(st["mtimes"])})
    jobs = {}
    stale = rd_tunnel.StaleMaster()     # only the daemon may rebuild a live-but-unresponsive master
    ev = {"p": None, "started": None, "next": start, "backoff": 5}
    last = {"tick": None, "ts_kick": None, "engine_kick": None, "flag_check": None,
            # first janitor JANITOR_FIRST_DELAY after start, whatever the interval
            "janitor": start - rd_common.load_cfg()["janitor_interval_min"] * 60 + JANITOR_FIRST_DELAY}
    last["laptop_janitor"] = last["janitor"]       # same schedule, own clock
    while True:
        cfg = rd_common.load_cfg()
        now = time.monotonic()
        if due(last["tick"], rd_common.PERIODIC, now):
            last["tick"] = now
            reap_jobs(jobs)
            reload_step(st, before_exec=lambda: stop_child(ev["p"]))
            if cfg["mode"] == "off":
                time.sleep(rd_common.PERIODIC)
                continue
            h = rd_tunnel.refresh_health(cfg, stale=stale)
            if not h["reachable"] and due(last["ts_kick"], TS_KICK_EVERY, now):
                last["ts_kick"] = now
                if tailscale_up():
                    rd_common.log("mini unreachable and laptop Tailscale was stopped -> started it")
                    h = rd_tunnel.refresh_health(cfg, stale=stale)
            healthy = h["reachable"] and h.get("docker_ok")
            st["engine_fail_since"] = engine_fail_since(st["engine_fail_since"], h, now)
            if h["reachable"] and not h.get("docker_ok"):
                # a tunnel-class failure (no engine run) still gets start-only kicks, never a restart
                fs = st["engine_fail_since"]
                extra = kick_args(now if fs is None else fs, last["engine_kick"], now)
                if extra is not None:
                    last["engine_kick"] = now
                    spawn_job("kick", jobs, extra)
            if healthy:
                rd_common.attention_clear(rd_janitor.ENGINE_ATTENTION)
            if due(last["flag_check"], FLAG_CHECK_EVERY, now):
                last["flag_check"] = now
                try:
                    flag_drift_check()
                except Exception as e:     # a help-text surprise must never stop the forwarder
                    rd_common.log("flag drift check failed: %r" % e)
            target, why = rd_tunnel.resolve_target(cfg)
            set_global_context(cfg, context_target(cfg, (target, why)))
            if healthy:
                rd_tunnel.sync_forwards(cfg)
            # mini reachable is enough: with the engine down the pass still runs its disk check +
            # rrun mirror housekeeping (ssh only) - a full disk is what kills the engine
            if h["reachable"] and due(last["janitor"], cfg["janitor_interval_min"] * 60, now):
                last["janitor"] = now
                spawn_job("janitor-run", jobs)
            prune_fallback_pins(cfg)
            # fleet reporters -> this dotfiles VERSION (here + every worker over ssh), hourly by its state ts
            try:
                if rd_reporter.update_due(time.time()):
                    spawn_job("reporter-update", jobs)
            except Exception as e:     # a bad state file must never stop the forwarder
                rd_common.log("reporter-update schedule failed: %r" % e)
            # laptop janitor (stamped throwaways only): whatever the mini's health, only while
            # Docker Desktop runs - never starts it
            if due(last["laptop_janitor"], cfg["janitor_interval_min"] * 60, now) \
                    and rd_tunnel.local_engine_up(cfg):
                last["laptop_janitor"] = now
                spawn_job("laptop-janitor-run", jobs)
            idle_step(cfg, target, st, now, time.time())
            p = ev["p"]
            if p is not None and p.poll() is not None:     # watcher died: back off, then restart
                lived = now - ev["started"]
                ev["backoff"] = 5 if lived >= EVENTS_HEALTHY_AFTER else min(ev["backoff"] * 2,
                                                                            EVENTS_BACKOFF_MAX)
                ev["next"] = now + ev["backoff"]
                ev["p"] = None
                rd_common.log("events watcher exited rc=%s; restart in %ds" % (p.returncode, ev["backoff"]))
            if ev["p"] is None and healthy and now >= ev["next"]:
                ev["p"], ev["started"] = start_events(cfg), now
        wait = max(0.5, last["tick"] + rd_common.PERIODIC - time.monotonic())
        p = ev["p"]
        if p is not None and p.poll() is None:
            r, _, _ = select.select([p.stdout], [], [], wait)
            if r:
                line = p.stdout.readline()
                if not line:
                    p.wait()
                    continue        # the tick handles the restart backoff
                action = parse_event(line)
                if action and action.startswith(SYNC_ACTIONS):
                    time.sleep(0.3)      # debounce bursts (compose up of N services)
                    rd_tunnel.sync_forwards(cfg)
        else:
            time.sleep(wait)
