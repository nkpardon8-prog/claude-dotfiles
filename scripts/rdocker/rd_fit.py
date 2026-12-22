"""Replay of the workers' fit.jsonl (share/rd-fitlog.py): would placing jobs by measured size have let one more
start while runs were waiting? Read-only; nothing here changes how jobs are admitted.

A job's size is what its command used before (highest memory, 75th-percentile cores), learned only from samples
older than the moment being judged. A moment has room when, counting for every running job the larger of its size
and what it uses now, one more typical job still fits the machine's cores, its free memory less what running jobs
may still grow, and its disk is not stalled.
"""
import json
import re

CPU_OVERCOMMIT = 1.1      # a wrong CPU guess only slows jobs
KEEP_FREE_MB = 4096       # a wrong memory guess kills them
MEMORY_MARGIN = 1.2
IO_STALL_PCT = 40
MIN_RUNS = 3
UNKNOWN_MB, UNKNOWN_CORES = 4096, 2.0
MAX_GAP_S = 120


def rows_of(text):
    out = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
            row["t"], row["jobs"], row["free_mb"], row["cores"]
        except (ValueError, KeyError, TypeError):
            continue
        out.append(row)
    return out


def command_key(cmd):
    return re.sub(r"--shard[= ]\S+", "--shard", cmd)


def percentile(values, p):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(p * len(ordered)))]


class Sizes:
    """What each command used in the runs that have already ended."""

    def __init__(self):
        self.runs = {}

    def finished(self, cmd, mb, cores):
        self.runs.setdefault(command_key(cmd), []).append((mb, cores))

    def of(self, cmd):
        """-> (MB, cores), known?"""
        seen = self.runs.get(command_key(cmd), [])[-20:]
        if len(seen) < MIN_RUNS:
            return (UNKNOWN_MB, UNKNOWN_CORES), False
        return (max(m for m, _ in seen) * MEMORY_MARGIN, percentile([c for _, c in seen], .75)), True

    def typical(self):
        done = [r for runs in self.runs.values() for r in runs[-20:]]
        if len(done) < MIN_RUNS:
            return UNKNOWN_MB, UNKNOWN_CORES
        return percentile([m for m, _ in done], .75) * MEMORY_MARGIN, percentile([c for _, c in done], .75)


def blockers(row, running, new):
    """Why `new` (MB, cores) does not fit beside `running` [(size MB, size cores, MB now, cores now)]; [] = it fits."""
    why = []
    others = max(0.0, (row.get("busy") or 0) - sum(now for _, _, _, now in running))
    if others + sum(max(c, now) for _, c, _, now in running) + new[1] > row["cores"] * CPU_OVERCOMMIT:
        why.append("cpu")
    growth = sum(max(0.0, m - now) for m, _, now, _ in running)
    if row["free_mb"] - growth - new[0] < KEEP_FREE_MB:
        why.append("memory")
    if (row.get("io") or 0) > IO_STALL_PCT:
        why.append("disk")
    return why


def replay(rows):
    """-> minutes watched, minutes with runs waiting, of those minutes with room, what blocked the others, and how
    many of the running jobs had a known size."""
    sizes, live = Sizes(), {}
    out = {"min": 0.0, "wait_min": 0.0, "room_min": 0.0, "blocked": {}, "known": 0, "judged": 0, "runs": 0,
           "low_free_mb": None}
    before = None
    for row in rows:
        gap = row["t"] - before if before is not None else 0
        before = row["t"]
        fresh = 0 < gap <= MAX_GAP_S
        now_running, running = set(), []
        for j in row["jobs"]:
            mb, cpu = j["mb"] + (j["db_mb"] or 0), j["cpu_s"] + (j["db_cpu_s"] or 0)
            seen = live.setdefault(j["run"], {"cmd": j["cmd"], "mb": 0, "t0": row["t"], "cpu0": cpu, "cpu": cpu, "cores": 0.0})
            if fresh and seen["t0"] != row["t"]:
                seen["cores"] = max(0.0, cpu - seen["cpu"]) / gap
            seen.update(mb=max(seen["mb"], mb), cpu=cpu, t=row["t"])
            now_running.add(j["run"])
            (size_mb, size_cores), known = sizes.of(j["cmd"])
            out["known"] += known
            out["judged"] += 1
            running.append((size_mb, size_cores, mb, seen["cores"]))
        for run in set(live) - now_running:
            r = live.pop(run)
            if r["t"] > r["t0"]:
                sizes.finished(r["cmd"], r["mb"], (r["cpu"] - r["cpu0"]) / (r["t"] - r["t0"]))
                out["runs"] += 1
        if not fresh:
            continue
        out["min"] += gap / 60
        out["low_free_mb"] = min(row["free_mb"], out["low_free_mb"] or row["free_mb"])
        if row.get("wait"):
            out["wait_min"] += gap / 60
            why = blockers(row, running, sizes.typical())
            if not why:
                out["room_min"] += gap / 60
            for w in why:
                out["blocked"][w] = out["blocked"].get(w, 0) + gap / 60
    return out
