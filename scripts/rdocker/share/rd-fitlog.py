#!/usr/bin/env python3
"""Read-only watcher on an rrun worker: what each running job really uses, database containers included.

Every INTERVAL_S it appends one JSON line to ~/rr/log/fit.jsonl:
  {"t", "free_mb", "total_mb", "cores", "busy" (cores in use, whole machine), "io" (PSI some avg10 %, or null),
   "wait": runs waiting for a slot,
   "jobs": [{"run" (rdocker.rrun label), "slot", "start", "cmd", "mb", "db_mb", "cpu_s", "db_cpu_s"}]}
mb = private memory of the job's process tree; db_mb = anonymous + shared memory of its labelled containers
(null on a Mac: they live in the Colima VM). cpu_s / db_cpu_s only grow while a job runs. Nothing on the
worker reads this file, and the watcher never writes anywhere else. `rd-fitlog.py --once` prints one sample.
"""
import glob
import json
import os
import re
import subprocess
import sys
import time

INTERVAL_S = 15
MAX_BYTES = 40 * 1024 * 1024
LINUX = sys.platform.startswith("linux")


def read(path, limit=1 << 20):
    try:
        with open(path, "rb") as f:
            return f.read(limit).decode("utf-8", "replace")
    except OSError:
        return ""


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
        own = dict(p.split("=", 1) for p in read(path, 8192).strip().split("\t") if "=" in p)
        try:
            pid, start, slot = int(own["pid"]), int(own["start"]), int(os.path.basename(path)[:-4])
            os.kill(pid, 0)
        except PermissionError:
            pass
        except (KeyError, ValueError, OSError):
            continue
        jobs.append({"run": own.get("label", ""), "slot": slot, "start": start, "pid": pid,
                     "cmd": own.get("cmd", "")})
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
        self.members, self.cpu_gone, self.db_cpu = {}, {}, {}

    def forget_finished(self, live_runs):
        for table in (self.members, self.cpu_gone, self.db_cpu):
            for run in set(table) - live_runs:
                del table[run]

    def tree_usage(self, run, root_pid, processes, children):
        before = self.members.get(run, {})
        todo = [root_pid] + [p for p, (start, _) in before.items() if p in processes and processes[p][1] == start]
        now, mb = {}, 0.0
        while todo:
            pid = todo.pop()
            if pid in now or pid not in processes:
                continue
            _, start, cpu, private = processes[pid]
            now[pid] = (start, cpu)
            mb += private
            todo.extend(children.get(pid, ()))
        gone = 0.0
        if not LINUX:   # Linux: a reaped child's time is already in its parent's
            gone = sum(cpu for pid, (start, cpu) in before.items() if now.get(pid, (None,))[0] != start)
        self.members[run] = now
        self.cpu_gone[run] = self.cpu_gone.get(run, 0.0) + gone
        return mb, sum(cpu for _, cpu in now.values()) + self.cpu_gone[run]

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
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(row, separators=(",", ":")) + "\n")


def main():
    root, tracker = os.path.expanduser("~/rr"), Tracker()
    once = "--once" in sys.argv[1:]
    row, state = sample(root, tracker, None)
    while not once:
        append(os.path.join(root, "log", "fit.jsonl"), row)
        time.sleep(INTERVAL_S)
        row, state = sample(root, tracker, state)
    print(json.dumps(row, indent=1))


if __name__ == "__main__":
    main()
