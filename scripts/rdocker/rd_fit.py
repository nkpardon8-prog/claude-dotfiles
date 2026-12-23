"""Replay of the workers' fit.jsonl (share/rd-fitlog.py): would placing jobs by measured size have let one more
start while runs were waiting? And what rr_runner.pl's fit-shadow.jsonl says of the same rule at real admissions.
Read-only; nothing here changes how jobs are admitted.

A job's size is what its command used before (highest memory, 75th-percentile cores; rd-fitlog.py Sizes), learned
only from samples up to the moment being judged. A moment has room when, counting for every running job the larger
of its size and what it uses now, one more typical job still fits the machine's cores, its free memory less what
running jobs may still grow, and its disk is not stalled.
"""
import importlib.util
import json
import os

_spec = importlib.util.spec_from_file_location(
    "rd_fitlog", os.path.join(os.path.dirname(os.path.abspath(__file__)), "share", "rd-fitlog.py"))
rd_fitlog = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rd_fitlog)

# rr_runner.pl fit_check applies the same rule with the same numbers
CPU_OVERCOMMIT = 1.1      # a wrong CPU guess only slows jobs
KEEP_FREE_MB = 4096       # a wrong memory guess kills them
IO_STALL_PCT = 40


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
    history = rd_fitlog.History()
    out = {"min": 0.0, "wait_min": 0.0, "room_min": 0.0, "blocked": {}, "known": 0, "judged": 0, "runs": 0,
           "low_free_mb": None}
    before = None
    for row in rows:
        gap = row["t"] - before if before is not None else 0
        before = row["t"]
        out["runs"] += sum(learned for _, learned in history.add(row).values())
        running = []
        for r in history.running().values():
            size, known = history.sizes.of(r["key"])
            out["known"] += known
            out["judged"] += 1
            running.append((*size, r["mb"], r["cores"]))
        if not 0 < gap <= rd_fitlog.MAX_GAP_S:
            continue
        out["min"] += gap / 60
        out["low_free_mb"] = min(row["free_mb"], out["low_free_mb"] or row["free_mb"])
        if row.get("wait"):
            out["wait_min"] += gap / 60
            why = blockers(row, running, history.sizes.typical())
            if not why:
                out["room_min"] += gap / 60
            for w in why:
                out["blocked"][w] = out["blocked"].get(w, 0) + gap / 60
    return out


def shadow_events(lines):
    """The lines of fit-shadow.jsonl (rr_runner.pl fit_shadow); one that is not an event is skipped."""
    for line in lines:
        try:
            e = json.loads(line)
            if e["fit"] == "no-data" or (isinstance(e["fit"], list) and e["mb"] >= 0 and isinstance(e["known"], bool)):
                e["event"], e["run"], e["wgate"]
                yield e
        except (ValueError, KeyError, TypeError, RecursionError):
            continue


def shadow_summary(events, rows):
    """Today's rules against the measured ones. `events`: shadow_events; `rows`: the same worker's fit.jsonl rows.
    -> waited_but_fit {wgate: events}, admitted_but_no_fit {blocker: events} (`_total`: an event with two blockers is
    in both), the share of admitted jobs with a known size, and per known / unknown size how many finished jobs
    used more memory than that size (a job seen too briefly to know its highest memory counts once it is over)."""
    out = {"admitted": 0, "waiting": 0, "no_data": 0, "waited_but_fit": {}, "admitted_but_no_fit": {},
           "admitted_but_no_fit_total": 0, "known_share": None,
           "outgrew": {"known": {"runs": 0, "over": 0}, "unknown": {"runs": 0, "over": 0}}}
    size_of, known = {}, 0
    for e in events:
        if e["fit"] == "no-data":
            out["no_data"] += 1
        elif e["event"] == "waiting":
            out["waiting"] += 1
            if not e["fit"]:
                out["waited_but_fit"][e["wgate"]] = out["waited_but_fit"].get(e["wgate"], 0) + 1
        elif e["event"] == "admitted":
            out["admitted"] += 1
            known += e["known"]
            size_of[e["run"]] = e
            out["admitted_but_no_fit_total"] += bool(e["fit"])
            for w in e["fit"]:
                out["admitted_but_no_fit"][w] = out["admitted_but_no_fit"].get(w, 0) + 1
    if out["admitted"]:
        out["known_share"] = known / out["admitted"]
    history, ended = rd_fitlog.History(), {}
    for row in rows:
        for run, (mb, learned) in history.add(row).items():
            before = ended.get(run, (0, False))
            ended[run] = (max(mb, before[0]), learned or before[1])
    for run in set(ended) & set(size_of):
        (mb, learned), e = ended[run], size_of[run]
        if learned or mb > e["mb"]:
            group = out["outgrew"]["known" if e["known"] else "unknown"]
            group["runs"] += 1
            group["over"] += mb > e["mb"]
    return out
