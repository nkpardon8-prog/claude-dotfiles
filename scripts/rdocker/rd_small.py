"""Small checks run on the agent's own Mac: on the pool they wait and set up for longer than they run.

small_checks.json holds the measured p90 seconds and memory of each check (14 days of the workers' runs.log),
per repo, keyed by "<script file> <flags>". One runs here only under rr_small_s and rr_small_mb. Everything else goes to
the pool: an unknown check, a missing package, a check that outgrew the limits here, a Mac short of memory.

A bigger one (over TINY_S or TINY_MB) also needs room to spare (no_room_for_bigger), two run at a time, and a watch
stops it (Moved: it only reads, so the pool starts it over) as soon as the Mac gets tight."""
import fcntl
import json
import os
import random
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time

import rd_common

LIST_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "small_checks.json")
STATE_PATH = os.path.join(rd_common.STATE_DIR, "small.json")
KEEP, OVER_TO_POOL, STATE_DAYS = 5, 2, 7     # 2 of a check's last 5 runs here over a limit: the pool for 7 days
AT_ONCE = 4                                  # small checks running on this Mac at one time, all windows together
TURN_WAIT_S = 20                             # a turn frees in seconds, a pool slot in minutes
CALM_WAIT_S = 180                            # busy spells of a Mac last a minute or two, the pool's queue half an hour
CALM_POLL_S = 5
PASSING = {"short of memory", "processor is full", "swapping"}
SLOW_X = 2                                   # a busy Mac stretches a run: only this many times rr_small_s counts as outgrown
HANG_S = 300
MIN_FREE_PCT, MAX_LOAD_PER_CPU = 20, 1.5
TINY_S, TINY_MB = 10, 400
BIG_AT_ONCE = 2
WATCH_S = 3
START = {"free": 40, "swap_gb": 3, "disk_gb": 15}    # a bigger check starts only inside these ...
STOP = {"free": MIN_FREE_PCT, "swap_gb": 4, "disk_gb": 12}    # ... and is stopped outside these
SWAP_SAMPLE_S, SWAP_PAGES = 0.4, 64          # a healthy Mac writes 0 pages to swap, however much swap it holds
_ASSIGN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_SCRIPT_RE = re.compile(r"[\w./-]+\.mjs")


def _strip_env(words):
    words = words[1:] if words[:1] == ["env"] else words
    while words and _ASSIGN_RE.match(words[0]):
        words = words[1:]
    return words


def check_key(argv, cwd, top):
    """"scripts/check-x.mjs --flag" for `node <file> ...` or an npm script that is only that; else None."""
    words, base = _strip_env(list(argv)), cwd
    if words[:1] == ["npm"]:
        args = [w for w in words[1:] if w not in ("-s", "--silent")]
        if len(args) < 2 or args[0] != "run":
            return None
        while not os.path.isfile(os.path.join(base, "package.json")):
            if base in (top, os.path.dirname(base)):
                return None
            base = os.path.dirname(base)
        try:
            with open(os.path.join(base, "package.json")) as f:
                scripts = json.load(f).get("scripts") or {}
            body = scripts.get(args[1])
            if not isinstance(body, str) or re.search(r"[;&|<>`$()]", body) \
                    or "pre" + args[1] in scripts or "post" + args[1] in scripts:
                return None
            if args[2:] and args[2] != "--":         # npm keeps such a flag for itself
                return None
            words = _strip_env(shlex.split(body)) + args[3:]
        except (OSError, ValueError, AttributeError):
            return None
    if len(words) < 2 or words[0] != "node" or not _SCRIPT_RE.fullmatch(words[1]):
        return None
    path = os.path.realpath(os.path.join(base, words[1]))
    rel = os.path.relpath(path, os.path.realpath(top))
    if rel.startswith("..") or not os.path.isfile(path):
        return None
    return " ".join([rel] + sorted({w.split("=")[0] for w in words[2:] if w.startswith("-")}))


def _out(*cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout


def _swapouts():
    return int(re.search(r"Swapouts:\s+(\d+)", _out("/usr/bin/vm_stat")).group(1))


def overloaded():
    """Why this Mac should not take even a small check now ("" = it can). Unreadable counts as overloaded."""
    if sys.platform != "darwin":
        return "not a Mac"
    try:
        level, free = map(int, _out("/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level",
                                    "kern.memorystatus_level").split())
        if level > 1 or free < MIN_FREE_PCT:
            return "short of memory"
        if os.getloadavg()[0] > MAX_LOAD_PER_CPU * (os.cpu_count() or 1):
            return "processor is full"
        before = _swapouts()
        time.sleep(SWAP_SAMPLE_S)
        return "swapping" if _swapouts() - before > SWAP_PAGES else ""
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return "its memory could not be read"


class Moved(Exception):
    """A bigger check was stopped here before it ended; str() = why."""


def room():
    """What this Mac has left: memory pressure level, free memory %, swap in use and free storage (GB)."""
    level, free = map(int, _out("/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level", "kern.memorystatus_level").split())
    swap_mb = float(re.search(r"used = ([\d.]+)M", _out("/usr/sbin/sysctl", "-n", "vm.swapusage")).group(1))
    disk = os.statvfs(os.path.expanduser("~"))
    return {"level": level, "free": free, "swap_gb": swap_mb / 1024, "disk_gb": disk.f_bavail * disk.f_frsize / 1e9}


def no_room_for_bigger(limits=None):
    """Why a bigger check may not start (START) or go on (STOP) here; "" = it may. Unreadable counts as no room."""
    limits = limits or START
    try:
        r = room()
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return "its memory could not be read"
    if r["disk_gb"] < limits["disk_gb"]:
        return "short of storage"
    if r["swap_gb"] > limits["swap_gb"]:
        return "much swap in use"
    return "short of memory" if r["level"] > 1 or r["free"] < limits["free"] else ""


def _group_mb(pgid):
    rows = (line.split() for line in _out("/bin/ps", "-axo", "pgid=,rss=").splitlines())
    return sum(int(rss) for group, rss in rows if int(group) == pgid) / 1024.0


def _load(path):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _over(cfg, secs, mb):
    return secs > SLOW_X * cfg["rr_small_s"] or mb >= cfg["rr_small_mb"]


def outgrown(cfg, key):
    rows = _load(STATE_PATH).get(key, [])
    return sum(1 for ts, secs, mb, _over_then in rows if _over(cfg, secs, mb) and time.time() - ts < STATE_DAYS * 86400) >= OVER_TO_POOL


def take_turn(name="small", at_once=AT_ONCE):
    """One of the at_once turns, held (locked) until this process ends -> its fd, or None when none frees in time."""
    give_up = time.monotonic() + TURN_WAIT_S
    while True:
        for n in range(at_once):
            try:
                os.makedirs(rd_common.STATE_DIR, exist_ok=True)
                fd = os.open(os.path.join(rd_common.STATE_DIR, "%s-%d.lock" % (name, n)), os.O_RDWR | os.O_CREAT, 0o600)
            except OSError:
                return None
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except OSError:
                os.close(fd)
        if time.monotonic() >= give_up:
            return None
        time.sleep(0.25)


def is_bigger(row):
    return row["p90_s"] > TINY_S or row["p90_mb"] >= TINY_MB


def watched(slug, key):
    return is_bigger(_load(LIST_PATH)[slug][key])


def decide(cfg, argv, cwd, top, slug, wait_s=CALM_WAIT_S, say=lambda text: None):
    """-> (key, why_not): key None = not a known small check; why_not "" = run it here. A busy Mac gets wait_s to
    calm down; no turn is held meanwhile."""
    if not cfg.get("rr_small", 1):
        return None, ""
    key = check_key(argv, cwd, top)
    row = _load(LIST_PATH).get(slug, {}).get(key) if key else None
    if not row or row["p90_s"] > cfg["rr_small_s"] or row["p90_mb"] >= cfg["rr_small_mb"]:
        return None, ""
    if not shutil.which("node"):
        return key, "node is not installed here"
    if any(not os.path.isdir(os.path.join(top, "node_modules", p)) for p in row.get("needs", [])):
        return key, "a package it needs is not installed here"
    if outgrown(cfg, key):
        return key, "it outgrew the limit here"
    bigger = is_bigger(row)
    turns = ("big", BIG_AT_ONCE) if bigger else ("small", AT_ONCE)

    def busy():
        return (no_room_for_bigger() if bigger else "") or overloaded()
    give_up, told = time.monotonic() + wait_s, False
    while True:
        why = busy()
        if not why:
            turn = take_turn(*turns)
            if turn is None:
                return key, "%d such checks already run here" % turns[1]
            why = busy()                     # read again after the wait for a turn
            if not why:
                return key, ""
            os.close(turn)
        if why not in PASSING or time.monotonic() >= give_up:
            return key, why
        if not told:
            say("this Mac is busy (%s): waiting up to %d s for it to calm down, then the pool" % (why, wait_s))
            told = True
        time.sleep(CALM_POLL_S * random.uniform(0.7, 1.3))


def _end_group(pid, sig):
    try:
        os.killpg(pid, sig)
    except OSError:                      # it ended by itself just now
        pass


def _watch(child, limit_mb, ended, moved):
    """Until `ended`: stop the check's whole process group once this Mac gets tight or the check far outgrows its limit."""
    while not ended.wait(WATCH_S):
        why = no_room_for_bigger(STOP)
        try:
            if not why and _group_mb(child.pid) > SLOW_X * limit_mb:
                why = "it uses too much memory"
        except (OSError, ValueError, subprocess.SubprocessError):
            why = "its memory could not be read"
        if why and not ended.is_set():
            moved.append(why)
            _end_group(child.pid, signal.SIGKILL)
            return


def run(cfg, key, argv, env, watch=False):
    """Run it here and measure it -> (exit code, seconds, MB of its biggest process). watch: a bigger check; Moved
    when it was stopped for the Mac's sake."""
    t0 = time.monotonic()
    child = subprocess.Popen(argv, env=env, preexec_fn=os.setpgrp if watch else None)

    def end(sig):
        if watch:
            _end_group(child.pid, sig)
        else:
            child.send_signal(sig)
    previous = {s: signal.signal(s, lambda _n, _f: end(signal.SIGTERM)) for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)}
    previous[signal.SIGALRM] = signal.signal(signal.SIGALRM, lambda _n, _f: end(signal.SIGKILL))
    signal.alarm(HANG_S)
    ended, moved = threading.Event(), []
    if watch:
        threading.Thread(target=_watch, args=(child, cfg["rr_small_mb"], ended, moved), daemon=True).start()
    try:
        _pid, status, usage = os.wait4(child.pid, 0)
    finally:
        ended.set()
        signal.alarm(0)
        for s, h in previous.items():
            signal.signal(s, h)
    child.returncode = os.waitstatus_to_exitcode(status)
    secs = time.monotonic() - t0
    mb = usage.ru_maxrss / (1048576.0 if sys.platform == "darwin" else 1024.0)
    if moved == ["it uses too much memory"]:         # all its processes together, not only the biggest
        mb = max(mb, SLOW_X * cfg["rr_small_mb"])
    over = _over(cfg, secs, mb)

    def add(cur):
        cur = cur if isinstance(cur, dict) else {}
        cur[key] = (cur.get(key) or [])[-(KEEP - 1):] + [[int(time.time()), round(secs, 1), int(mb), over]]
        return cur
    try:
        rd_common.update_json(STATE_PATH, add, default={})
    except OSError:
        pass
    if moved:
        raise Moved(moved[0])
    rc = child.returncode
    return (128 - rc if rc < 0 else rc), secs, mb
