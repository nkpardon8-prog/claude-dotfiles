#!/usr/bin/env python3
"""Read-only watcher on an rrun worker: what each running job really uses, database containers included.

Every INTERVAL_S it appends one JSON line to ~/rr/log/fit.jsonl:
  {"t", "free_mb", "total_mb", "cores", "busy" (cores in use, whole machine), "io" (PSI some avg10 %, or null),
   "wait": runs waiting for a slot,
   "jobs": [{"run" (rdocker.rrun label), "slot", "start", "started" (its command; null in the setup), "repo",
            "cmd", "mb", "db_mb", "cpu_s", "db_cpu_s"}]}
mb = private memory of the job's process tree; db_mb = anonymous + shared memory of its labelled containers
(null on a Mac: they live in the Colima VM). cpu_s / db_cpu_s only grow while a job runs.

Each sample also replaces ~/rr/state/fit.json, which rr_runner.pl (fit_shadow) reads:
  {"t", "cores", "busy", "free_mb", "jobs": {run: [MB, cores] now}, "sizes": {command_key: [MB, cores]},
   "typical": [MB, cores]}
Sizes come from the runs seen in fit.jsonl, so a restarted watcher reads them back from there. rd_fit.py replays
the same file with the same classes. `rd-fitlog.py --once` prints one sample and writes nothing.
"""
import glob
import json
import math
import os
import re
import stat
import subprocess
import sys
import time

INTERVAL_S = 15
MAX_BYTES = 40 * 1024 * 1024
LINUX = sys.platform.startswith("linux")

MEMORY_MARGIN = 1.2
MIN_RUNS, LAST_RUNS = 3, 20
UNKNOWN_MB, UNKNOWN_CORES = 4096, 2.0
MAX_GAP_S = 120           # a longer break between samples says nothing about the cores used in it
KEEP_KEYS_S = 14 * 86400
MAX_KEYS = 2000           # learned from; MAX_FIT_KEYS of them are published
MAX_FIT_KEYS = 300
MAX_FIT_BYTES = 65536     # rr_runner.pl FIT_MAX_BYTES: it ignores a larger file


def open_regular(path, mode="rb"):
    """Tested code can write under ~/rr: never through a symlink, never stuck on a FIFO."""
    flags = os.O_RDONLY if mode == "rb" else os.O_WRONLY | os.O_CREAT | os.O_APPEND
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError("%s is not a regular file" % path)
    return os.fdopen(fd, mode)


def read(path, limit=1 << 20):
    try:
        with open_regular(path) as f:
            return f.read(limit).decode("utf-8", "replace")
    except OSError:
        return ""


def command_key(repo, cmd):
    """rr_runner.pl fit_key builds the same text for a job about to start."""
    text = re.sub(r"[^\x20-\x7e]+", "?", "%s %s" % (repo, cmd))
    return re.sub(r"(^| )--shard[= ][^ ]+", r"\1--shard", text).rstrip(" ")


def percentile(values, p):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(p * len(ordered)))]


class Sizes:
    """What each command used in the runs that have already ended: {key: [(run, end, MB, cores)]}, the key that
    ended last at the end."""

    def __init__(self):
        self.runs, self.typical_size = {}, None

    def finished(self, key, run, t, mb, cores):
        """A run may end twice: its slot file was gone for a while."""
        before = self.runs.pop(key, [])
        mb = max([mb] + [r[2] for r in before if r[0] == run])
        self.runs[key] = ([r for r in before if r[0] != run] + [(run, t, mb, cores)])[-LAST_RUNS:]
        self.typical_size = None
        self.forget_old(t)

    def forget_old(self, now):
        while self.runs:
            oldest = next(iter(self.runs))
            if len(self.runs) <= MAX_KEYS and self.runs[oldest][-1][1] >= now - KEEP_KEYS_S:
                break
            del self.runs[oldest]
            self.typical_size = None

    def of(self, key):
        """-> (MB, cores), known?"""
        runs = self.runs.get(key, [])
        if len(runs) < MIN_RUNS:
            return self.typical(), False
        return (max(r[2] for r in runs) * MEMORY_MARGIN, percentile([r[3] for r in runs], .75)), True

    def typical(self):
        if self.typical_size is None:
            done = [r for runs in self.runs.values() for r in runs]
            self.typical_size = (UNKNOWN_MB, UNKNOWN_CORES) if len(done) < MIN_RUNS else (
                percentile([r[2] for r in done], .75) * MEMORY_MARGIN, percentile([r[3] for r in done], .75))
        return self.typical_size

    def latest_known(self):
        """The keys with a size, the most recently finished first."""
        return [k for k in reversed(list(self.runs)) if len(self.runs[k]) >= MIN_RUNS]


class History:
    """Follows the rows of fit.jsonl: what each running job uses now, and the Sizes of those that ended."""

    def __init__(self):
        self.sizes, self.live = Sizes(), {}

    def running(self):
        """The runs of the last row; `live` also holds those missing from it alone."""
        return {run: r for run, r in self.live.items() if not r["missing"]}

    def add(self, row):
        """-> {run: (highest MB, learned from)} of the runs that ended: missing from two rows in a row. Only a run seen
        at two moments of its command is learned from: its setup says nothing about the job. Memory is the whole
        job's; cores are the CPU since the last sample before the command, over the command's time."""
        t, usage = row["t"], []
        for j in row["jobs"]:
            mb, cpu = j["mb"] + (j["db_mb"] or 0), j["cpu_s"] + (j["db_cpu_s"] or 0)
            if not (math.isfinite(mb) and math.isfinite(cpu) and math.isfinite(j.get("started") or 0)):
                raise ValueError("not a number in %r" % j)
            usage.append((str(j["run"]), command_key(j.get("repo", ""), j["cmd"]), j.get("started"), mb, cpu))
        for run, key, started, mb, cpu in usage:
            r = self.live.setdefault(run, {"key": key, "t": t, "cpu": 0.0, "used": 0.0, "cores": 0.0, "max_mb": 0,
                                           "started": None, "command_samples": 0})
            started = r["started"] if started is None else started
            gap, used = t - r["t"], max(0.0, cpu - r["cpu"])     # a restarted watcher counts from less
            if 0 < gap <= MAX_GAP_S:
                r["cores"] = used / gap
            if started is not None:
                r["used"] += used
                r["command_samples"] += 1
            r.update(t=t, started=started, mb=mb, max_mb=max(r["max_mb"], mb), cpu=cpu, missing=False)
        ended = {}
        for run in set(self.live) - {u[0] for u in usage}:
            r = self.live[run]
            if not r["missing"]:
                r["missing"] = True
                continue
            del self.live[run]
            learned = r["command_samples"] > 1 and r["t"] > r["started"]
            if learned:
                self.sizes.finished(r["key"], run, r["t"], r["max_mb"], r["used"] / (r["t"] - r["started"]))
            ended[run] = (r["max_mb"], learned)
        return ended


def rows_of(lines):
    for line in lines:
        try:
            row = json.loads(line)
            if math.isfinite(row["t"] + row["free_mb"] + row["cores"]) and isinstance(row["jobs"], list):
                yield row
        except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
            continue


def history_from(path, now):
    """The History that the samples in <path>.1 and <path> left behind; a row that is not one is skipped."""
    history = History()
    for part in (path + ".1", path):
        try:
            f = open_regular(part)
        except OSError:
            continue
        with f:
            if os.fstat(f.fileno()).st_size > 2 * MAX_BYTES:
                print("rd-fitlog: %s is too large, not read" % part, file=sys.stderr)
                continue
            for row in rows_of(iter(lambda: f.readline(1 << 20), b"")):
                if row["t"] > now:
                    continue
                try:
                    history.add(row)
                except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
                    continue
    return history


def fit_text(row, history):
    history.sizes.forget_old(row["t"])

    def rounded(mb, cores):
        return [math.ceil(mb), round(cores, 2)]
    keys = history.sizes.latest_known()[:MAX_FIT_KEYS]
    while True:
        text = json.dumps({
            "t": row["t"], "cores": row["cores"], "busy": row["busy"], "free_mb": row["free_mb"],
            "jobs": {run: rounded(r["mb"], r["cores"]) for run, r in history.running().items()},
            "sizes": {k: rounded(*history.sizes.of(k)[0]) for k in keys},
            "typical": rounded(*history.sizes.typical())}, separators=(",", ":"))
        if len(text) <= MAX_FIT_BYTES or not keys:
            return text
        keys = keys[:len(keys) // 2]


def replace_file(path, text):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    if os.path.lexists(tmp):
        os.unlink(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def command_output(argv, timeout=10):
    try:
        return subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout,
                              universal_newlines=True).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def held_jobs(root):
    """The jobs holding a slot now, from slots/<i>.own; a dead pid's leftover file is skipped."""
    jobs = []
    for path in glob.glob(os.path.join(root, "slots", "*.own")):
        own = dict(p.split("=", 1) for p in read(path, 8192).rstrip("\n").split("\t") if "=" in p)
        started = re.match(r"(\S+) ([0-9]{1,12})\n\Z", read(path[:-4] + ".started", 256))
        who = read(path[:-4] + ".who", 4096).split()
        try:
            pid, start, slot = int(own["pid"]), int(own["start"]), int(os.path.basename(path)[:-4])
            os.kill(pid, 0)
        except PermissionError:
            pass
        except (KeyError, ValueError, OSError):
            continue
        jobs.append({"run": own.get("label", ""), "slot": slot, "start": start, "pid": pid,
                     "started": int(started[2]) if started and started[1] == own.get("label") else None,
                     "repo": who[0] if len(who) > 1 and who[1] == own["start"] else "", "cmd": own.get("cmd", "")})
    return sorted(jobs, key=lambda j: j["slot"])


def linux_processes(proc="/proc"):
    """{pid: (ppid, start_ticks, cpu_s with reaped children, private MB)}"""
    tick, page = os.sysconf("SC_CLK_TCK"), os.sysconf("SC_PAGE_SIZE")
    out = {}
    for name in os.listdir(proc):
        if not name.isdigit():
            continue
        fields = read("%s/%s/stat" % (proc, name)).rpartition(")")[2].split()
        statm = read("%s/%s/statm" % (proc, name)).split()
        if len(fields) < 20 or len(statm) < 3:
            continue
        cpu = sum(int(x) for x in fields[11:15]) / tick
        out[int(name)] = (int(fields[1]), fields[19], cpu, (int(statm[1]) - int(statm[2])) * page / 1048576)
    return out


def clock_seconds(text):
    """ps `time`: [[dd-]hh:]mm:ss[.cc]"""
    days, _, rest = text.rpartition("-")
    total = 0.0
    for part in rest.split(":"):
        total = total * 60 + float(part)
    return total + 86400 * int(days or 0)


def mac_processes(text=None):
    """As linux_processes, from ps. RSS counts shared pages, and reaped children are not in the CPU time."""
    out = {}
    if text is None:
        text = command_output(["/bin/ps", "-axo", "pid=,ppid=,rss=,time=,lstart="])
    for line in text.splitlines():
        f = line.split(None, 4)
        try:
            out[int(f[0])] = (int(f[1]), f[4], clock_seconds(f[3]), int(f[2]) / 1024)
        except (IndexError, ValueError):
            continue
    return out


class Tracker:
    """Follows each job's processes across samples: one that was once in the job's tree stays its own after its
    parent exits, and CPU of a process that is gone is kept."""

    def __init__(self):
        self.members, self.cpu_gone, self.db_cpu, self.missing = {}, {}, {}, set()

    def forget_finished(self, live_runs):
        """Missing from two samples in a row, as in History."""
        missing = set(self.members) - live_runs
        for run in missing & self.missing:
            for table in (self.members, self.cpu_gone, self.db_cpu):
                table.pop(run, None)
        self.missing = missing

    def tree_usage(self, run, root_pid, processes, children):
        before = self.members.get(run, {})
        todo = [root_pid] + [p for p, (start, _, _) in before.items() if p in processes and processes[p][1] == start]
        now, mb = {}, 0.0
        while todo:
            pid = todo.pop()
            if pid in now or pid not in processes:
                continue
            parent, start, cpu, private = processes[pid]
            now[pid] = (start, cpu, parent)
            mb += private
            todo.extend(children.get(pid, ()))
        # Linux adds a reaped child's time to its parent's: only one whose parent is not of this job takes it along
        gone = sum(cpu for pid, (start, cpu, parent) in before.items()
                   if now.get(pid, (None,))[0] != start and not (LINUX and parent in before))
        self.members[run] = now
        self.cpu_gone[run] = self.cpu_gone.get(run, 0.0) + gone
        return mb, sum(cpu for _, cpu, _ in now.values()) + self.cpu_gone[run]

    def database_usage(self, run, containers):
        seen, mb = self.db_cpu.setdefault(run, {}), 0.0
        for cid in containers:
            group = "/sys/fs/cgroup/system.slice/docker-%s.scope" % cid
            stat = dict(re.findall(r"^(anon|shmem) (\d+)", read(group + "/memory.stat"), re.M))
            mb += sum(int(v) for v in stat.values()) / 1048576
            used = re.search(r"^usage_usec (\d+)", read(group + "/cpu.stat"), re.M)
            if used:
                seen[cid] = int(used.group(1)) / 1e6
        return mb, sum(seen.values())


def containers_by_run():
    out = {}
    text = command_output(["docker", "ps", "--no-trunc", "--format", '{{.ID}} {{.Label "rdocker.rrun"}}'])
    for line in text.splitlines():
        cid, _, run = line.partition(" ")
        if run:
            out.setdefault(run, []).append(cid)
    return out


def linux_cpu_ticks():
    f = [int(x) for x in read("/proc/stat").split("\n", 1)[0].split()[1:9]]
    return sum(f), f[3] + f[4]


def machine(previous):
    """-> (readings, state for the next call)"""
    cores = os.cpu_count()
    if LINUX:
        mem = dict(re.findall(r"^(MemTotal|MemAvailable):\s+(\d+)", read("/proc/meminfo"), re.M))
        total, idle = linux_cpu_ticks()
        busy = None
        if previous and total > previous[0]:
            busy = round(cores * (1 - (idle - previous[1]) / (total - previous[0])), 2)
        io = re.search(r"^some avg10=([\d.]+)", read("/proc/pressure/io"))
        return {"free_mb": int(mem["MemAvailable"]) // 1024, "total_mb": int(mem["MemTotal"]) // 1024,
                "cores": cores, "busy": busy, "io": float(io.group(1)) if io else None}, (total, idle)
    total = int(command_output(["/usr/sbin/sysctl", "-n", "hw.memsize"]) or 0) // 1048576
    level = int(command_output(["/usr/sbin/sysctl", "-n", "kern.memorystatus_level"]) or 0)
    last = (command_output(["/usr/sbin/iostat", "-n", "0", "-c", "2", "-w", "1"]).strip().splitlines() or [""])[-1]
    f = last.split()
    busy = round(cores * (100 - int(f[2])) / 100, 2) if len(f) > 2 and f[2].isdigit() else None
    return {"free_mb": total * level // 100, "total_mb": total, "cores": cores, "busy": busy, "io": None}, None


def waiting(root):
    try:
        names = [n for n in os.listdir(os.path.join(root, "wait")) if n.isdigit()]
    except OSError:
        return 0
    return sum(1 for n in names if os.path.exists("/proc/" + n)) if LINUX else len(names)


def sample(root, tracker, previous):
    readings, state = machine(previous)
    jobs = held_jobs(root)
    processes = linux_processes() if LINUX else mac_processes()
    children = {}
    for pid, row in processes.items():
        children.setdefault(row[0], []).append(pid)
    containers = containers_by_run() if LINUX and jobs else {}
    tracker.forget_finished({j["run"] for j in jobs})
    rows = []
    for job in jobs:
        mb, cpu = tracker.tree_usage(job["run"], job.pop("pid"), processes, children)
        db_mb, db_cpu = tracker.database_usage(job["run"], containers.get(job["run"], ())) if LINUX else (None, None)
        rows.append(dict(job, mb=round(mb), cpu_s=round(cpu, 1), db_mb=None if db_mb is None else round(db_mb),
                         db_cpu_s=None if db_cpu is None else round(db_cpu, 1)))
    return dict({"t": int(time.time())}, **readings, wait=waiting(root), jobs=rows), state


def append(path, row):
    if os.path.exists(path) and os.path.getsize(path) > MAX_BYTES:
        os.replace(path, path + ".1")
    with open_regular(path, "ab") as f:
        f.write(json.dumps(row, separators=(",", ":")).encode() + b"\n")


def attempt(step, *args):
    """-> what the step returns, None when it fails: that costs one sample, not the watcher."""
    try:
        return step(*args)
    except Exception as e:
        print("rd-fitlog: %s: %s: %s" % (step.__name__, type(e).__name__, e), file=sys.stderr, flush=True)


def publish(path, row, history):
    history.add(row)
    replace_file(path, fit_text(row, history))


def main():
    root, tracker, state = os.path.expanduser("~/rr"), Tracker(), None
    if "--once" in sys.argv[1:]:
        print(json.dumps(sample(root, tracker, None)[0], indent=1))
        return
    log = os.path.join(root, "log", "fit.jsonl")
    history = history_from(log, time.time())
    while True:
        sampled = attempt(sample, root, tracker, state)
        if sampled:
            row, state = sampled
            attempt(append, log, row)
            attempt(publish, os.path.join(root, "state", "fit.json"), row, history)
        time.sleep(INTERVAL_S)


if __name__ == "__main__":
    main()
