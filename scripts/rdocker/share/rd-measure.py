#!/usr/bin/env python3
"""rd-measure: the pool's turnaround numbers for one time window, the same way every time (2026-11-21,
the before/after check of "place by net time": the cold-setup veto removed).

    rd-measure.py --hours 10                      # the last 10 h
    rd-measure.py --since "2026-11-21 21:50"      # from a local time to now (--until for an end)
    rd-measure.py --since ... --logs DIR          # reuse logs fetched before (--keep DIR saves them)
    rd-measure.py --worker-value W --hours 24     # only: is worker W worth keeping (--reference, default hp)

Read-only on the pool. It fetches (ssh cat) every client's route.log (+ .1) - this Mac and --client
aliases (default nickmini-docker) - and every fleet.json worker's ~/rr/log/runs.log (+ .1) (--fleet: another
fleet.json, e.g. the one in force in an old window). Log cache (2026-11-24): every fetched log is merged
into ~/.local/state/rdocker/logcache/<runs.W|route.C>.log (rd_logcache: append-only, deduped by record,
never loses a line; the warm daemon also mirrors reachable workers' runs.log there every 30 min), and
the report reads that copy, so lines older than the remote's rotation still count. A machine that does
not answer is read from the cache alone and listed as CACHE ONLY with the age of its newest line; with
no copy either it is listed as NOT READ and skipped. `--cache ''` turns the cache off; --logs never
touches it. Per job class (runs.log cls: light / normal / heavy / db / build):

  queue wait      slot_s + lock_s of each started job (runs.log), p50 / p90
  submit->finish  the client's wall seconds of each rrun (route.log "rc=N S s"), joined to its
                  runs.log row (same worker, same pred_s, end within JOIN_S) for the class, p50 / p95
  jobs per worker started commands (outcome rc=N, incl. timeout / lost / interrupted)
  cold            jobs whose setup was cold (npm install ran: setup=cold); clone = from the store
  cold estimate   for cold jobs: actual prepare_s vs the logged setup estimate spred_s (runs.log, from
                  the client that logs it) and cmd_s vs pred_s

Wasted capacity (owner, 2026-11-21): a per-minute timeline rebuilt from runs.log. Busy = a slot held
by a started run or a warm ([end - cmd_s - prepare_s, end]), or by a prepare that never started (held()); waiting = a job's slot_s + lock_s before
that (incl. runs that then moved or were abandoned). A worker counts at a minute only when it is
enabled in fleet.json and online (busy then, or a started / warm runs.log row in the ONLINE_S before
it, up to 5 min after - never judged on later rows; a busy / refused / moved row is a worker turning
work away, not capacity: 2026-11-24, airm4's refusals had counted as idle slots). Weighted utilization =
sum(busy slots x speed) / sum(max_slots x speed), speed = fleet.json `speed` (the bench speed rd_pool's
Model falls back to and calibrates its learned per-kind ratios on; the live ~/rr/speed is not
logged), busy capped at max_slots. Backlog = jobs waiting at that minute. Headline: idle-while-waiting
minutes = backlog >= 1 and utilization < 80 %, with the weighted idle capacity then (slot-minutes x
speed, and plain slot-minutes); plus utilization and backlog p50 / p90 over the window.

Headline first (owner): 1. jobs finished per hour across the pool (started runs.log commands that
ended in the window / its hours), 2. time per job, submit to finish (route.log wall seconds of every
rrun on both clients, cache hits included): average and median, 3. the idle-while-waiting minutes,
4. waiting minutes per submitted job.

Waiting (2026-11-25, the pool-routing Phase 1 proof): per rrun submitted in the window (route.log), the
slot waits of the attempts that got a slot (route.log slot_s) plus the waits of attempts that MOVED off a
worker (its runs.log rows with outcome `moved`: their slot_s, else wait_s - both windows have them, so a
before / after compares without route.log's newer mvwait_s, printed beside as a cross-check). Free but
waited: jobs placed on a worker the placement saw as free (route.log qpred_s 0) that then waited > 30 s /
> 120 s for the slot, and their minutes. --client-sha SHA (repeatable, prefix) keeps only route.log rrun
entries and moved rows whose client= is that code revision (pick each window's own revision: the clients
on the landed code), for every route.log number in this report.

Time per job (owner, 2026-11-21), comparable before / after: rrun jobs (route.log joined to runs.log)
grouped by repo + normalized command (norm_cmd: file / path arguments, `--shard` values and the words
after a `--` that are not flags are dropped, so `npm run test:db -- a.ts b` is `npm run test:db`). Per
group with >= GROUP_MIN runs: submit->finish p50 / p90, its parts (wait = slot_s + lock_s, setup =
prepare_s, run = cmd_s; p50 each) and the worker mix. `--save F` writes this run's JSON; `--compare F`
(a saved BEFORE) prints each group with >= GROUP_MIN runs in both windows and ONE pool-wide number:
the median over those groups of the change in submit->finish p50 (a job-mix shift cannot fake a win).

Replay (the hp queue spikes): every hp job that waited >= --spike-s for a slot is re-placed on the
other workers as they were then (slots busy from their runs.log), WITHOUT the cold veto: a worker is
a candidate when its fleet classes / heavy_slots take the job and it had a free slot of the kind. Its
finish = its setup (warm if it ran this repo in the prior 48 h, else cold: its measured prepare p75 of
that kind, else 2 s / 90 s) + the run there (its own median of the command, else hp's run x the
paired-command ratio, x 1.25 uncertain) + 15 % for an optional worker; one over its max_cost_s must
win by 25 % + 15 s (rd_pool.slow_wins). It wins when that beats what hp really took from arrival
(slot wait + prepare + run). A won slot is held for the replayed run, so one idle slot is not counted
twice. "veto" marks a win the old rule forbade (cold there and its cold p75 over 60 s). The logs do
not say which lockfile a worker had prepared, so the replay is bounded: `replay` calls a worker warm
when it ran this repo in the prior 48 h (optimistic), `replay_strict` only when it ran the same client
worktree (wt=) there (pessimistic); `_mini_db` adds db to the minis' classes. A replay candidate must
be online by the same started / warm rule as the timeline.

Interrupted runs (2026-11-24, research P10): runs.log rows ended by a signal or a lost link - outcome
`interrupted ...`, `lost ...`, or rc 130 / 137 / 143 - with their job-hours (prepare + run), by kind;
cap kills (`timeout rc=124`) beside them. Of those, how many had an identical successor: a run of the
same repo + argv (from the same owner session - a real `session:` id - or from any) whose arrival (end
- run - prepare - slot wait - lock wait) is after the interrupted run's arrival (it arrived while that
one ran) and at most SUCCESSOR_S after its end, on any worker, under another run id (not rrun's own
retry). A "join the in-flight identical run" feature could save, per such run, min(its work, the
rerun's work): the thrown-away work that was then redone (an upper bound). argv is runs.log's display
form (redacted, cut at ~120 chars), so near-identical commands can compare equal. route.log times are
read in this Mac's zone (every client is in the same one today).

Worker contention (research section 5, the hp table): each finished run (rc 0 / 1, run >= 5 s) gets the
mean number of slots busy on its worker during its run phase (itself included; started runs and warms,
prepare included), bucketed <= 3 / 4-6 / 7+. Per worker and repo + norm_cmd group: run p50 per bucket,
and the slowdown 4-6 vs <= 3 and 7+ vs <= 3 where both buckets have >= CONT_MIN runs; the worker's
headline is the median slowdown over those groups. An estimate: cmd_s runs to the runner's final log
line (cleanup included) and the group key is norm_cmd (file arguments dropped), so one group can mix a
few different test files.
Per worker also the per-level curve the pool places by (rd_pool probe ev.cont, the same definition:
level = the rounded mean slots busy, ratio = cmd_s over that exact command's median there) and its knee
(rd_pool.knee over 1 .. max_slots: the learned base slots and ceiling `top`).

Eligible idle-while-waiting: of the idle-while-waiting minutes, those where some waiting job's class
is taken (fleet classes; heavy_slots 0 takes no heavy job) by an online worker holding fewer than its
knee top (else max_slots) - idle capacity the job could really have used. Peak table: per repo +
norm_cmd, runs.log peak_mb p50 / p90 and cores (cpu_s / cmd_s) p50. Waits by wgate: the slot waits
(slot_s > 0) by what the runner last waited on (`(none)`: a row from before the field).

Worker value (`--worker-value W`, printed instead of everything above; --json gives its dict): is W
worth keeping, in seconds agents waited (submit->finish: the joined route.log wall less its mvwait_s,
else - and for an rrun that retried, retry_s, whose wall spans the earlier attempts charged on their own
rows - runs.log slot + lock + prepare + run). Every runs.log row on W in the window counts: results (rc 0
and code failures), machine failures (timeout, lost / interrupted after the start, rc 130 / 137 / 143,
SIGILL 132, OOM 134, deps-failed, runner error: slot wait + prepare + run lost; exit 126 / 127 too, unless
another worker exited the same code on the same exact argv (inexact: never a cut or redacted one) in the window - then the command is wrong
and it is a code failure, counted but never valued nor used as a comparator), setups the client abandoned
before the start (ABANDONED: shown with their minutes, in neither the failure rate nor the net - a cancel
and a worker fault log alike) and moves off W (moved / busy / refused / off: their slot wait lost), with
cold / clone setup time; the machine-failure rate beside every other worker's. Selection bias: the router
sends W what it predicts W is good at, so W is only compared on the same command against other enabled
workers' results in the same window. The exact command (repo + argv, file arguments kept; never an argv
the runner cut at ARGV_CUT bytes or logged with a <redacted> value, which two commands can share) first: like for like, the comparator's p50
of submit->finish less its slot / lock wait, against W's submit->finish less its lock_s (the client's
worktree-lane wait, the same whichever worker runs it). Otherwise the norm_cmd group (file arguments
dropped, so a 2-file and a 50-file run fall together) as a low-confidence fallback: the comparator's setup
p50 + this job's run x the comparator's run ratio to W (median over the exact commands both ran in the
window); a worker with the exact command is judged on it alone, never again through this fallback, against W's slot wait + setup + run; neither = the "no comparison" list, never a win. Per W
result the candidates are the other workers the router could have used (rd_pool.eligibility on the
logged class and the argv's memory need - the worst case for a cut or redacted heavy / build / db argv: classes, mem_gb, heavy_slots; one over its max_cost_s only when
rd_pool.slow_wins against W's actual) with that comparison; each is judged whole, its own wait (0 when it
had a slot free at the arrival - online, below the knee top else max_slots, heavy_slots - else until it
freed one, searched WV_HORIZON_S ahead, from the held() intervals of the timeline, failed prepares
included; the wait between READY and GO of a prepare the client then left is not logged) + its own time,
preferring those with >= GROUP_MIN runs; value = the best of those - W's; none = unknown, counted and not
summed. Net = the known values - machine-failure and move losses, per window and
per day (the losses go to the net only, never to a command's net); regrets = W results slower than the best
alternative free at the arrival (judged apart from the value, which may use a faster busy one) (worst WV_WORST listed, with wait / setup / run / other - push, client
lock, waits elsewhere - on both sides and which cost most); "only free capacity" = results with no other
eligible worker free. Prediction check: cmd_s / pred_s p50 on W and on each comparator, over W's groups.
Forced runs (runs.log placed=forced: rrun --host / RRUN_HOST, a person or agent chose the worker) are left
out of everything above - the failure rates, the comparisons on W and on the comparators, the run ratio,
the net and the verdict - and listed on a "forced runs (not judged)" line with W's count and minutes (they
still count as held slots in the free-capacity timeline, but their run times are no contention-curve samples,
and a forced route.log line never joins a routed row). Caveats printed as WARNING lines: rows with no
placement (`placed=-` or none: an older client), where forced runs cannot be told apart from routed ones,
and how many results had a cut or redacted argv. Verdict (wv_verdict): < WV_MIN_JOBS
started runs on W = INSUFFICIENT DATA; DROP when W's machine-failure rate > WV_FAIL_X x the --reference
worker's; fewer than GROUP_MIN results compared = INSUFFICIENT DATA; DROP when net < WV_DROP_MIN_PER_DAY
min / day; KEEP-NARROW when some command's net is negative (the ones that gain are named); else KEEP. An
empty or reversed window is refused.
"""
import argparse
import bisect
import datetime as dt
import json
import os
import re
import subprocess
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import rd_logcache  # noqa: E402  (stdlib only)
import rd_pool  # noqa: E402  (the contention curve's constants and knee: one definition with the probe)

FLEET = os.path.join(HERE, "..", "fleet.json")
CLASSES = ("light", "normal", "heavy", "db", "build", "browser")
JOIN_S = 90.0
COLD_BUDGET_OLD = 60.0
STARTED = re.compile(r"^(?:(?:timeout|lost|interrupted) )?rc=\d+$")
RUNS_RE = re.compile(r"^(\S+) repo=(\S*) wt=(\S*) sha=\S* outcome=(.+?) prepare_s=(\S+) cmd_s=(\S+) argv=([^\t\n]*)(?:\t(.*))?$")
ROUTE_HEAD = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (\S+)\s+(\S+)\s+(.*)$", re.S)
ROUTE_RRUN = re.compile(r"rc=(\d+) ([\d.]+)s \| ([^\t]*)(?:\t(.*))?$", re.S)


def num(v, d=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else None


def med(xs):
    xs = sorted(xs)
    n = len(xs)
    return None if not n else xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


def mmss(v):
    return "-" if v is None else "%dm %02ds" % (int(v) // 60, int(round(v)) % 60)


def fs(v):
    return "-" if v is None else "%.0f" % v if v >= 10 else "%.1f" % v


def fetch(alias, paths, timeout=12):
    """-> text of the files (older first) or None when the machine did not answer."""
    cmd = "; ".join("cat %s 2>/dev/null" % p for p in paths) + "; true"
    if alias is None:
        return subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, errors="replace").stdout
    try:
        r = subprocess.run(["ssh", "-o", "ConnectTimeout=8", "-o", "BatchMode=yes", alias, cmd],
                           capture_output=True, text=True, errors="replace", timeout=timeout * 10)
    except subprocess.TimeoutExpired:
        return None
    return r.stdout if r.returncode == 0 else None


def parse_runs(text, worker):
    rows = []
    for line in text.splitlines():
        m = RUNS_RE.match(line)
        if not m:
            continue
        t, repo, wt, out, ps, cs, argv, tail = m.groups()
        try:
            end = dt.datetime.strptime(t, "%Y-%m-%dT%H:%M:%S%z").timestamp()
        except ValueError:
            continue
        kv = dict(x.split("=", 1) for x in (tail or "").split(" ") if "=" in x)
        rows.append({"w": worker, "end": end, "repo": repo, "wt": wt, "out": out, "prep": num(ps, 0.0), "cmd": num(cs, 0.0),
                     "prep_logged": ps != "-",
                     "argv": re.sub(r" \[cpu_share=[^\]]*\]$", "", argv), "cls": kv.get("cls", "-"),
                     "setup": kv.get("setup", "-"), "slot": num(kv.get("slot_s"), 0.0),
                     "lock": num(kv.get("lock_s"), 0.0), "pred": num(kv.get("pred_s")),
                     "spred": num(kv.get("spred_s")), "started": bool(STARTED.match(out)),
                     "run": kv.get("run"), "owner": kv.get("owner"), "rev": kv.get("client"),
                     "wait": num(kv.get("wait_s")), "has_slot": "slot_s" in kv,
                     "peak": num(kv.get("peak_mb")), "cpu": num(kv.get("cpu_s")), "wgate": kv.get("wgate"),
                     "placed": kv.get("placed") if kv.get("placed") in ("forced", "routed") else None})
    return rows


def parse_route(text, client):
    """-> rrun entries; an entry spans lines when its command had newlines (a line not starting with a date)."""
    ents, cur = [], None
    for line in text.splitlines():
        if re.match(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d ", line):
            if cur is not None:
                ents.append(cur)
            cur = line
        elif cur is not None:
            cur += "\n" + line
    if cur is not None:
        ents.append(cur)
    out = []
    for e in ents:
        m = ROUTE_HEAD.match(e)
        if not m or m.group(3) != "rrun":
            continue
        r = ROUTE_RRUN.search(m.group(4))
        if not r:
            continue
        kv = dict(x.split("=", 1) for x in (r.group(4) or "").split() if "=" in x)
        end = dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").timestamp()   # the client's local zone
        out.append({"client": client, "end": end, "host": m.group(2), "rc": int(r.group(1)), "wall": float(r.group(2)),
                    "pred": num(kv.get("pred_s")), "slot": num(kv.get("slot_s"), 0.0), "lock": num(kv.get("lock_s"), 0.0),
                    "start": num(kv.get("start_s")), "qpred": num(kv.get("qpred_s")),
                    "mvwait": num(kv.get("mvwait_s"), 0.0), "retry": num(kv.get("retry_s")), "rev": kv.get("client"),
                    "placed": kv.get("placed") if kv.get("placed") in ("forced", "routed") else None})
    return out


def of_rev(rev, shas):
    """Is this client= sha one of the selected code revisions (prefix match either way; no filter = yes)?"""
    return not shas or bool(rev) and rev != "-" and any(rev.startswith(x) or x.startswith(rev) for x in shas)


def waiting(route, runs, lo, hi, shas=None):
    """Waiting minutes per submitted job (see the module doc): route.log slot_s + the moved attempts' waits
    from runs.log (outcome `moved`: slot_s, else wait_s), and the free-but-waited jobs."""
    moved = [r for r in runs if lo <= r["end"] <= hi and r["out"] == "moved" and of_rev(r["rev"], shas)]
    slot = sum(e["slot"] for e in route)
    mv = sum(r["slot"] if r["has_slot"] else (r["wait"] or 0.0) for r in moved)
    free = [e for e in route if e["qpred"] == 0]
    fw = [e for e in free if e["slot"] > 30]
    n = len(route)
    return {"jobs": n, "slot_min": slot / 60.0, "moved_n": len(moved), "moved_wait_min": mv / 60.0,
            "route_mvwait_min": sum(e["mvwait"] for e in route) / 60.0,
            "wait_min_per_job": (slot + mv) / 60.0 / n if n else None,
            "free_placed": len(free), "free_waited_30": len(fw), "free_waited_120": sum(1 for e in fw if e["slot"] > 120),
            "free_waited_min": sum(e["slot"] for e in fw) / 60.0}


def join(route, runs):
    """Each route entry -> its runs.log row (same worker, same pred_s, same placement when both logged it,
    nearest end within JOIN_S)."""
    by = {}
    for r in runs:
        if r["started"]:
            by.setdefault(r["w"], []).append(r)
    used = set()
    for e in route:
        best = None
        for r in by.get(e["host"], ()):
            d = e["end"] - r["end"]
            if -5 <= d <= JOIN_S and id(r) not in used and (e["pred"] is None or r["pred"] is None or abs(e["pred"] - r["pred"]) < 0.15) \
                    and (e["placed"] is None or r["placed"] is None or e["placed"] == r["placed"]):
                if best is None or abs(d) < abs(e["end"] - best["end"]):
                    best = r
        if best is not None:
            used.add(id(best))
        e["row"] = best


def held(r):
    """-> the [start, end) a runs.log row held a slot (started runs: [end - cmd - prepare, end]; a warm, and
    a prepare that never started - abandoned-setup, deps-failed, a runner error - for its prepare only), or
    None for a row that never held one. The runner logs prepare_s `-` exactly when it took no slot
    (rr_runner.pl run_log: $t_slot unset); a prepare that finished before the client left holds its slot
    until the row's end too, which this undercounts."""
    if r["started"]:
        return r["end"] - r["cmd"] - r["prep"], r["end"]
    if r["out"] == "warm" or r["prep_logged"]:
        return r["end"] - r["prep"], r["end"]
    return None


def busy_at(rows, t, heavy=False):
    """Slots held at time t on one worker (held())."""
    n = 0
    for r in rows:
        iv = held(r)
        if iv and iv[0] <= t < iv[1] and (not heavy or r["cls"] == "heavy"):
            n += 1
    return n


GROUP_MIN = 5


def norm_cmd(argv):
    """`npx vitest run src/a.test.ts --shard=2/4` -> `npx vitest run`; see the module doc."""
    out, after = [], False
    for t in argv.replace("...", " ").split():
        if t == "--":
            after = True
            continue
        if out and out[-1] == "node" and "/" in t and not after:
            out.append(os.path.basename(t))             # node scripts/run-guard-tier.mjs: the script names it
            continue
        if t.startswith("--shard") or "/" in t or re.search(r"\.(test|spec|db)\.|\.[cm]?[jt]sx?$", t):
            continue
        if after and not t.startswith("-"):
            continue
        out.append(t)
    return " ".join(out)[:80]


def gkey(r):
    """A runs.log row's command group: repo (no lockfile hash) + norm_cmd."""
    return "%s | %s" % (r["repo"].split(".")[0], norm_cmd(r["argv"]))


def groups(route):
    g = {}
    for e in route:
        r = e["row"]
        if r is not None:
            g.setdefault(gkey(r), []).append((e, r))
    res = {}
    for k, xs in g.items():
        if len(xs) < GROUP_MIN:
            continue
        mix = {}
        for _, r in xs:
            mix[r["w"]] = mix.get(r["w"], 0) + 1
        res[k] = {"n": len(xs), "s2f_p50": pct([e["wall"] for e, _ in xs], 0.5), "s2f_p90": pct([e["wall"] for e, _ in xs], 0.9),
                  "wait_p50": pct([r["slot"] + r["lock"] for _, r in xs], 0.5), "setup_p50": pct([r["prep"] for _, r in xs], 0.5),
                  "run_p50": pct([r["cmd"] for _, r in xs], 0.5), "mix": mix}
    return res


ONLINE_S = 3600.0
UTIL_IDLE = 0.8


REFUSED = re.compile(r"^(?:busy|refused|off)\b")


def online_index(rows):
    """One worker's rows -> what online() reads: the sorted ends of rows that show it taking work
    (started runs and warms) and of its refusals (busy / refused / off: the worker turning a job away -
    its owner's load guard or share switch - never capacity). Other rows (moved, abandoned-setup, lost
    before a start) say nothing either way."""
    return (sorted(r["end"] for r in rows if r["started"] or r["out"] == "warm"),
            sorted(r["end"] for r in rows if REFUSED.match(r["out"])))


def online(idx, t):
    """A worker counts as online at t when it logged a started / warm row in the hour before (or within
    5 min after), and no refusal in that hour came after its latest started / warm row before t (only
    taking work again clears a refusal). Never judged on rows from later alone (a worker that came
    online at 21:50 was no idle capacity at 21:00)."""
    ok, refused = idx
    i = bisect.bisect_left(ok, t - ONLINE_S)
    if not (i < len(ok) and ok[i] <= t + 300):
        return False
    j = bisect.bisect_right(refused, t) - 1
    if j < 0 or refused[j] < t - ONLINE_S:
        return True
    k = bisect.bisect_right(ok, t) - 1
    return k >= 0 and ok[k] > refused[j]


def takes(m, cls):
    """A fleet entry takes jobs of this class (classes; heavy_slots 0 = no heavy job)."""
    cs = m.get("classes")
    if isinstance(cs, list) and cls not in cs:
        return False
    return not (cls == "heavy" and m.get("heavy_slots") == 0)


def timeline(runs, fleet, lo, hi, tops=None):
    ms = {m["name"]: m for m in fleet["machines"] if "worker" in (m.get("roles") or []) and m.get("enabled", True)}
    tops = tops or {}
    byw = {}
    for r in runs:
        if r["w"] in ms:
            byw.setdefault(r["w"], []).append(r)
    busy_iv, wait_iv, seen = {w: [] for w in ms}, [], {w: online_index(rs) for w, rs in byw.items()}
    for w, rs in byw.items():
        for r in rs:
            b0 = r["end"] - (r["cmd"] if r["started"] else 0.0) - r["prep"]
            if held(r):
                busy_iv[w].append(held(r))
            q = r["slot"] + r["lock"]
            if q > 0 and r["out"] != "warm":
                wait_iv.append((b0 - q, b0, r["cls"]))
    mins = []
    t = lo + 30.0
    while t < hi:
        cap = used = 0.0
        slots_idle = 0
        room = []                                               # online workers below their knee top
        for w, m in ms.items():
            n, sp = m.get("max_slots", 1), float(m.get("speed", 1.0))
            b = min(n, sum(1 for a, z in busy_iv[w] if a <= t < z))
            if not b and not online(seen.get(w) or ([], []), t):
                continue                                        # offline (or no log) at this minute
            cap += n * sp
            used += b * sp
            slots_idle += n - b
            if b < min(n, tops.get(w, n)):
                room.append(m)
        waits = [c for a, z, c in wait_iv if a <= t < z]
        elig = any(takes(m, c) for c in set(waits) for m in room)
        mins.append((used / cap if cap else None, len(waits), cap - used, slots_idle, elig))
        t += 60.0
    util = [x[0] for x in mins if x[0] is not None]
    bad = [x for x in mins if x[0] is not None and x[1] >= 1 and x[0] < UTIL_IDLE]
    backs = [x[1] for x in mins]
    return {"minutes": len(mins), "util_p50": pct(util, 0.5), "util_p90": pct(util, 0.9),
            "backlog_p50": pct(backs, 0.5), "backlog_p90": pct(backs, 0.9), "backlog_max": max(backs or [0]),
            "idle_while_waiting_min": len(bad), "eligible_idle_while_waiting_min": sum(1 for x in bad if x[4]),
            "idle_weighted_slot_min": sum(x[2] for x in bad),
            "idle_slot_min": sum(x[3] for x in bad),
            "util_in_those_p50": pct([x[0] for x in bad], 0.5), "backlog_in_those_p50": pct([x[1] for x in bad], 0.5),
            "speed": {w: m.get("speed", 1.0) for w, m in ms.items()}}


def replay(runs, fleet, lo, hi, spike_s, mini_db, strict=False):
    ms = {m["name"]: m for m in fleet["machines"] if "worker" in (m.get("roles") or []) and m.get("enabled", True)}
    byw = {}
    for r in runs:
        byw.setdefault(r["w"], []).append(r)
    if "hp" not in ms:
        return [], []                        # a fleet with no enabled hp: nothing to replay
    hp = [r for r in byw.get("hp", []) if r["started"] and lo <= r["end"] <= hi and r["slot"] >= spike_s]
    hp.sort(key=lambda r: r["end"] - r["cmd"] - r["prep"] - r["slot"])
    medcmd = {}
    for r in runs:
        if r["out"] in ("rc=0", "rc=1"):
            medcmd.setdefault((r["w"], r["repo"], r["argv"]), []).append(r["cmd"])

    def ratio(w):
        rs = [med(v) / med(medcmd[("hp", k[1], k[2])]) for k, v in medcmd.items()
              if k[0] == w and ("hp", k[1], k[2]) in medcmd and med(medcmd[("hp", k[1], k[2])]) > 1]
        if len(rs) >= 3:
            return med(rs)
        return ms["hp"].get("speed", 1) / max(0.01, ms[w].get("speed", 1))
    ratios = {w: ratio(w) for w in ms if w != "hp" and w in byw}
    seen = {w: online_index(rs) for w, rs in byw.items()}
    held = {w: [] for w in ms}
    res = []
    for j in hp:
        arrive = j["end"] - j["cmd"] - j["prep"] - j["slot"]
        actual = j["slot"] + j["prep"] + j["cmd"]
        cands = []
        for w, m in ms.items():
            if w == "hp" or w not in byw:
                continue
            classes = list(m.get("classes") or CLASSES)
            if mini_db and w.startswith("mini") and "db" not in classes:
                classes.append("db")
            if j["cls"] not in classes or (j["cls"] == "heavy" and m.get("heavy_slots") == 0):
                continue
            rows = byw[w]
            if not busy_at(rows, arrive) and not online(seen[w], arrive):
                continue                                                 # not up then
            used = busy_at(rows, arrive) + sum(1 for a, b in held[w] if a <= arrive < b)
            if used >= m.get("max_slots", 1):
                continue
            if j["cls"] == "heavy" and busy_at(rows, arrive, True) >= m.get("heavy_slots", 99):
                continue
            prior = [r for r in rows if arrive - 14 * 86400 <= r["end"] < arrive]
            warm = any(r["repo"] == j["repo"] and (not strict or r["wt"] == j["wt"]) and r["end"] >= arrive - 48 * 3600
                       for r in prior)
            kind = [r["prep"] for r in prior if (r["setup"] == "cold") != warm and r["setup"] in ("cold", "warm", "spare", "clone")]
            setup = pct(kind, 0.75) if len(kind) >= 3 else (2.0 if warm else 90.0)
            cold_p75 = pct([r["prep"] for r in prior if r["setup"] == "cold"], 0.75)
            own = medcmd.get((w, j["repo"], j["argv"]))
            run = med(own) if own and len(own) >= 3 else j["cmd"] * ratios.get(w, 2.0) * 1.25
            eta = setup + run
            score = eta * (1.15 if m.get("optional") else 1.0)
            need = actual
            if m.get("max_cost_s") is not None and run > m["max_cost_s"]:
                need = actual - (0.25 * actual + 15)
            if score <= need:
                cands.append((score, w, eta, run, setup, not warm, (not warm) and (cold_p75 or 0) > COLD_BUDGET_OLD))
        if cands:
            score, w, eta, run, setup, cold, veto = min(cands)
            held[w].append((arrive, arrive + eta))
            res.append({"j": j, "w": w, "eta": eta, "actual": actual, "saved": actual - eta, "cold": cold, "veto": veto})
    return hp, res


SUCCESSOR_S = 600.0
SIGNAL_RC = (130, 137, 143)
RC_TAIL = re.compile(r"rc=(\d+)$")


def interrupted_kind(r):
    """-> how a runs.log row was cut short (`interrupted rc=130`, `lost rc=143`, `lost`, `rc=143`, ...),
    or None for a run that ended by itself (cap kills `timeout rc=124` included: counted beside)."""
    o = r["out"]
    if o.startswith(("interrupted", "lost")):
        return o
    m = RC_TAIL.search(o)
    return o if m and not o.startswith("timeout") and int(m.group(1)) in SIGNAL_RC else None


def arrival(r):
    return r["end"] - r["cmd"] - r["prep"] - r["slot"] - r["lock"]


def interrupted(runs, route, lo, hi):
    """Interrupted runs ending in [lo, hi], their job-hours, and those with an identical successor (the
    module doc). Successors come from every worker and may start after hi. `client_side`: the rruns the
    client saw end rc 130 / 143 (route.log, every host incl. workers with no runs.log; job-h = wall -
    start_s, which already holds the slot and lock waits; a row with no start_s has no job-h)."""
    attempts = {}
    for r in runs:
        if r["started"] or interrupted_kind(r):
            attempts.setdefault((r["repo"], r["argv"]), []).append(r)
    for xs in attempts.values():
        xs.sort(key=arrival)
    rows = [r for r in runs if lo <= r["end"] <= hi and interrupted_kind(r)]
    by_kind, same, anys, save = {}, [], [], {"same": 0.0, "any": 0.0}
    work = lambda x: x["prep"] + x["cmd"]  # noqa: E731
    for r in rows:
        k = by_kind.setdefault(interrupted_kind(r), {"n": 0, "job_h": 0.0})
        k["n"] += 1
        k["job_h"] += (r["prep"] + r["cmd"]) / 3600.0
        a0, horizon = arrival(r), r["end"] + SUCCESSOR_S
        succ = [x for x in attempts.get((r["repo"], r["argv"]), ())
                if x is not r and (x["run"] is None or x["run"] != r["run"]) and a0 < arrival(x) <= horizon]
        if succ:                     # the redone work: at most the thrown-away run's, at most the rerun's
            anys.append(r)
            save["any"] += min(work(r), max(work(x) for x in succ))
            own = [x for x in succ if (r["owner"] or "").startswith("session:") and x["owner"] == r["owner"]]
            if own:
                same.append(r)
                save["same"] += min(work(r), max(work(x) for x in own))
    caps = [r for r in runs if lo <= r["end"] <= hi and r["out"].startswith("timeout")]
    jh = lambda xs: sum(x["prep"] + x["cmd"] for x in xs) / 3600.0  # noqa: E731
    return {"runs": len(rows), "job_h": jh(rows), "by_kind": by_kind,
            "successor_same_session": len(same), "successor_same_session_job_h": jh(same),
            "successor_any_session": len(anys), "successor_any_session_job_h": jh(anys),
            "join_saves_same_session_job_h": save["same"] / 3600.0, "join_saves_any_session_job_h": save["any"] / 3600.0,
            "cap_kills": len(caps), "cap_kills_job_h": jh(caps), "successor_s": SUCCESSOR_S,
            "client_side": client_interrupted(route)}


def client_interrupted(route):
    xs = [e for e in route if e["rc"] in (130, 143)]
    h = lambda e: 0.0 if e["start"] is None else max(0.0, e["wall"] - e["start"]) / 3600.0  # noqa: E731
    by = {}
    for e in xs:
        b = by.setdefault(e["host"], {"n": 0, "job_h": 0.0})
        b["n"] += 1
        b["job_h"] += h(e)
    return {"runs": len(xs), "job_h": sum(h(e) for e in xs), "by_host": by}


CONT_BUCKETS = (("<=3", 3.5), ("4-6", 6.5), ("7+", float("inf")))
CONT_MIN = 3
CONT_RUN_MIN_S = 5.0


def busy_integral(rows):
    """-> f(a, b) = slot-seconds busy on one worker in [a, b] (started runs and warms, prepare
    included), from a sorted step function (one pass, no per-run scan)."""
    ev = []
    for r in rows:
        iv = held(r)
        if iv:
            ev += [(iv[0], 1), (iv[1], -1)]
    ev.sort()
    ts, area, level = [], [], []
    a = lv = 0.0
    prev = None
    for t, d in ev:
        if prev is not None:
            a += lv * (t - prev)
        lv += d
        ts.append(t)
        area.append(a)
        level.append(lv)
        prev = t

    def at(t):
        i = bisect.bisect_right(ts, t) - 1
        return 0.0 if i < 0 else area[i] + level[i] * (t - ts[i])
    return lambda x, y: at(y) - at(x)


def cont_curve(rs, f, lo, hi):
    """One worker's rows -> {level: [runs, median ratio]}: rd_pool's probe ev.cont (module doc), the same rule."""
    q = [r for r in rs if r["out"] in ("rc=0", "rc=1") and lo <= r["end"] <= hi
         and r["cmd"] >= rd_pool.CONT_RUN_MIN_S][-rd_pool.CONT_ROWS:]
    by = {}
    for r in q:
        by.setdefault((r["repo"], r["argv"]), []).append(r["cmd"])
    mk = {k: med(v) for k, v in by.items() if len(v) >= rd_pool.CONT_KEY_MIN}
    lev = {}
    for r in q:
        m = mk.get((r["repo"], r["argv"]))
        if m:
            n = int(f(r["end"] - r["cmd"], r["end"]) / r["cmd"] + 0.5)
            lev.setdefault(max(1, n), []).append(r["cmd"] / m)
    return {n: [len(v), med(v)] for n, v in sorted(lev.items())}


def contention(runs, lo, hi, fleet=None, skip_forced=False):
    """Per worker: run time of the same command by mean slots busy during the run, the per-level curve and
    its knee (module doc). skip_forced (--worker-value): placed=forced rows still occupy slots, but their
    run times are no samples."""
    byw = {}
    for r in runs:
        byw.setdefault(r["w"], []).append(r)
    slots = {m["name"]: m.get("max_slots", 1) for m in (fleet or {}).get("machines", [])}
    out = {}
    for w, rs in sorted(byw.items()):
        f = busy_integral(rs)
        samples = [r for r in rs if not (skip_forced and r["placed"] == "forced")]
        curve = cont_curve(samples, f, lo, hi)
        pts = rd_pool.cont_points(curve)
        kn = rd_pool.knee(lambda n: rd_pool.curve_slowdown(pts, n), slots.get(w, max(curve or [1]))) if pts else None
        g = {}
        for r in samples:
            if r["out"] not in ("rc=0", "rc=1") or not lo <= r["end"] <= hi or r["cmd"] < CONT_RUN_MIN_S:
                continue
            c = f(r["end"] - r["cmd"], r["end"]) / r["cmd"]
            b = next(lab for lab, top in CONT_BUCKETS if c <= top)
            g.setdefault(gkey(r), {}).setdefault(b, []).append(r["cmd"])
        res = {}
        for k, bs in g.items():
            n = sum(len(v) for v in bs.values())
            p50 = {lab: med(v) for lab, v in bs.items() if len(v) >= CONT_MIN}
            if n < GROUP_MIN or len(p50) < 2 or "<=3" not in p50:
                continue
            res[k] = {"n": n, "buckets": {lab: {"n": len(v), "p50": med(v)} for lab, v in bs.items()},
                      "slow_mid": p50["4-6"] / p50["<=3"] if "4-6" in p50 and p50["<=3"] else None,
                      "slow_top": p50["7+"] / p50["<=3"] if "7+" in p50 and p50["<=3"] else None}
        if res or curve:
            mids = [v["slow_mid"] for v in res.values() if v["slow_mid"]]
            tops = [v["slow_top"] for v in res.values() if v["slow_top"]]
            out[w] = {"groups": res, "slow_mid_med": med(mids), "slow_mid_groups": len(mids),
                      "slow_top_med": med(tops), "slow_top_groups": len(tops), "curve": curve,
                      "knee": list(kn) if kn else None}
    return out


def peaks(runs, lo, hi):
    """Per repo + norm_cmd: peak_mb p50 / p90 and cores (cpu_s / cmd_s) p50 of the completed runs (module doc)."""
    g = {}
    for r in runs:
        if r["out"] in ("rc=0", "rc=1") and lo <= r["end"] <= hi and r["peak"] is not None:
            g.setdefault(gkey(r), []).append(r)
    return {k: {"n": len(xs), "peak_p50": pct([r["peak"] for r in xs], 0.5), "peak_p90": pct([r["peak"] for r in xs], 0.9),
                "cores_p50": pct([r["cpu"] / r["cmd"] for r in xs if r["cpu"] is not None and r["cmd"] > 0], 0.5)}
            for k, xs in g.items()}


def wgates(runs, lo, hi):
    """Slot waits (slot_s > 0) by runs.log wgate: {gate: {n, slot_min}}."""
    out = {}
    for r in runs:
        if lo <= r["end"] <= hi and r["slot"] > 0:
            v = out.setdefault(r["wgate"] or "(none)", {"n": 0, "slot_min": 0.0})
            v["n"] += 1
            v["slot_min"] += r["slot"] / 60.0
    return out


WV_MIN_JOBS = 20         # fewer started runs on the worker in the window: INSUFFICIENT DATA
WV_DROP_MIN_PER_DAY = 10.0
WV_FAIL_X = 2.0          # machine-failure rate over this x the reference's: DROP
WV_HORIZON_S = 86400.0   # the avoided-wait search looks this far past the arrival
WV_WORST = 5
# SIGILL (the CPU lacks an instruction), SIGABRT / SIGKILL (OOM): the worker's failure.
MACHINE_RC = (132, 134, 137)
# 126 / 127 (the command's tool missing or not executable there): a worker whose setup left it unready
# answers in a second, which must not read as a fast result - but the same exit from another worker on the
# same group in the window means the command itself is wrong (run where its bin does not exist).
NOT_FOUND_RC = (126, 127)
MOVED_OFF = re.compile(r"^(?:moved|busy|refused|off)$")
# The client left before the command started (rr_runner.pl run_outcome: an INT / KILL from the client, or
# the runner's own ssh link dropping); bare `lost` / `interrupted` are the pre-2026-11-11 names for it. The
# log cannot tell a cancellation from a worker fault, so it is shown, never in the failure rate or the net.
ABANDONED = re.compile(r"^(?:abandoned-setup|lost|interrupted)$")
MACHINE_NOT_STARTED = re.compile(r"^(?:deps-failed|error rc=\d+|refused rc=\d+)$")
# rr_runner.pl redact_argv cuts the display argv at 120 bytes (Perl byte length: a multibyte character can
# be split, read back as U+FFFD) and adds "...", and logs every `--name=value` / `-e` value as <redacted>:
# two commands that differ after the cut or in a redacted value (`--shard=1/4` vs `--shard=2/4`) log the same
# argv, so neither is an exact command identity.
ARGV_CUT = 120
WV_METHOD = ("value per job = the best credible other worker's (wait for its own slot: 0 if it was free at the "
             "arrival, else until it freed one) + its time there - this worker's actual. A credible worker takes "
             "the job by the router's hard rules (classes, memory, heavy slots: rd_pool.eligibility) and, over its "
             "max_cost_s, beats this worker by the router's slow margin (rd_pool.slow_wins). Exact command (argv "
             "with its file arguments, never one cut at %d bytes or with a redacted value) run by another worker in-window: like for like, "
             "its p50 of submit->finish minus its slot / lock wait vs this worker's submit->finish. Else, the "
             "norm_cmd group (low-confidence): its setup p50 + this job's run x its median paired-command run ratio "
             "to this worker, vs this job's slot wait + setup + run. Neither = unknown (counted, not summed)" % ARGV_CUT)


def wv_outcome(r, not_found_elsewhere=False):
    """-> ok | code_fail | machine | abandoned | moved | warm | other for one runs.log row; the same split as
    rd_pool's probe (pass / fail / infra / isa / aband / moved / busy). A started run that was interrupted
    is a machine failure (that includes the worker owner's "Off now"); a client that left before the start
    is `abandoned` (ABANDONED). An exit 126 / 127 is the command's own failure when `not_found_elsewhere`
    (NOT_FOUND_RC), else the worker's."""
    o = r["out"]
    if o == "warm":
        return "warm"
    if MOVED_OFF.match(o):
        return "moved"
    if ABANDONED.match(o):
        return "abandoned"
    if MACHINE_NOT_STARTED.match(o) or o.startswith("timeout") or interrupted_kind(r):
        return "machine"
    m = re.match(r"^rc=(\d+)$", o)
    if m:
        rc = int(m.group(1))
        if rc == 0:
            return "ok"
        if rc in MACHINE_RC or rc in NOT_FOUND_RC and not not_found_elsewhere:
            return "machine"
        return "code_fail"
    return "other"


def wv_lost_s(r):
    """Seconds an agent spent on a row that gave it no answer: a move = its slot wait there (slot_s, else
    wait_s - wait_s also holds waits on other workers); a machine failure = slot wait + prepare + run."""
    if MOVED_OFF.match(r["out"]):
        return r["slot"] if r["has_slot"] else (r["wait"] or 0.0)
    return r["slot"] + r["prep"] + r["cmd"]


def ekey(r):
    """A runs.log row's exact command: repo (no lockfile hash) + argv as logged, file arguments kept."""
    return "%s | %s" % (r["repo"].split(".")[0], r["argv"])


def is_cut(r):
    """The runner cut this row's argv (ARGV_CUT bytes + "..."; an uncut one is at most ARGV_CUT bytes)."""
    return r["argv"].endswith("...") and len(r["argv"].encode("utf-8")) > ARGV_CUT


def inexact(r):
    """This row's logged argv names no one exact command: cut, or a value redacted (ARGV_CUT)."""
    return is_cut(r) or "<redacted>" in r["argv"]


def wv_job(r):
    """A runs.log row -> the job dict rd_pool.eligibility reads (cls, need_gb): rd_pool.classify on the
    logged argv, the logged class kept (a build's outputs and a db test's cwd are not in the argv). A cut or
    redacted argv (inexact) may hide what raises the need - a guard script or a db type-check, which the
    router classes heavy, build (with outputs) or db, never light / normal - so those get that worst case:
    no worker is credited that the full command might not fit on."""
    job = rd_pool.classify(r["argv"].split(), pg="logged" if r["cls"] == "db" else None)
    cls = r["cls"] if r["cls"] in CLASSES else job["cls"]
    need = max(job["need_gb"], rd_pool.NEED_GB.get(cls, 0))
    if inexact(r) and cls in ("heavy", "db", "build"):
        need = max(need, rd_pool.NEED_GB_DB_TYPECHECK)
    return {"cls": cls, "need_gb": need}


def level_fn(rows, heavy=False):
    """One worker's rows -> (f(t) = slots held at t, sorted event times) from held()."""
    ev = []
    for r in rows:
        iv = held(r)
        if iv and (not heavy or r["cls"] == "heavy"):
            ev += [(iv[0], 1), (iv[1], -1)]
    ev.sort()
    ts, lv, n = [], [], 0
    for t, d in ev:
        n += d
        ts.append(t)
        lv.append(n)

    def at(t):
        i = bisect.bisect_right(ts, t) - 1
        return lv[i] if i >= 0 else 0
    return at, ts


def worker_value(runs, route, fleet, lo, hi, w, ref="hp", tops=None):
    """The worker-value audit (module doc): every attempt on w in [lo, hi], its comparison with the other
    workers' runs of the same command in the same window, the per-job counterfactual and the totals.
    `route` must be join()ed: a joined row's submit->finish is its route.log wall less mvwait_s (waits on
    another worker before it moved here), any other row's - and one whose rrun retried (retry_s: the wall
    spans the earlier attempts, charged on their own rows) - is slot + lock + prepare + run."""
    if not hi > lo:
        raise ValueError("an empty or reversed window (%s -> %s)" % (lo, hi))
    tops = tops or {}
    ms = {m["name"]: m for m in fleet["machines"] if "worker" in (m.get("roles") or []) and m.get("enabled", True)}
    wall = {id(e["row"]): e["wall"] - e["mvwait"] for e in route if e["row"] is not None and e["retry"] is None}
    e2e = lambda r: wall.get(id(r), r["slot"] + r["lock"] + r["prep"] + r["cmd"])  # noqa: E731
    after = lambda r: max(0.0, e2e(r) - r["slot"] - r["lock"])  # noqa: E731
    # placed=forced (rrun --host / RRUN_HOST: a person or agent chose the worker, not the router) is no
    # evidence of the router's use of a worker: out of every rate, comparison and the net, only listed. It
    # still held its slots: the free / own_wait timeline below reads every row.
    win = [r for r in runs if lo <= r["end"] <= hi]
    forced = [r for r in win if r["placed"] == "forced"]
    win = [r for r in win if r["placed"] != "forced"]
    nf = {}                          # (exact command, 126 / 127) -> the workers that exited so on it
    for r in win:
        if not inexact(r) and re.match(r"^rc=(126|127)$", r["out"]):
            nf.setdefault((ekey(r), r["out"]), set()).add(r["w"])
    kind = lambda r: wv_outcome(r, not inexact(r) and bool(nf.get((ekey(r), r["out"]), set()) - {r["w"]}))  # noqa: E731
    mine = [r for r in win if r["w"] == w]
    kinds = {}
    for r in mine:
        kinds.setdefault(kind(r), []).append(r)
    results = kinds.get("ok", []) + kinds.get("code_fail", [])
    not_found = lambda r: re.match(r"^rc=(126|127)$", r["out"]) is not None  # noqa: E731
    valued = [r for r in results if not not_found(r)]     # a command that never found its tool is no result to time
    rates = {}
    for r in win:
        k = kind(r)
        if k in ("ok", "code_fail", "machine"):
            v = rates.setdefault(r["w"], {"attempts": 0, "machine": 0})
            v["attempts"] += 1
            v["machine"] += k == "machine"
    for v in rates.values():
        v["rate"] = v["machine"] / v["attempts"]
    mk = {}
    for r in kinds.get("machine", []):
        k = re.sub(r" rc=\d+$", "", r["out"]) if not r["out"].startswith("rc=") else r["out"]
        mk[k] = mk.get(k, 0) + 1
    started = [r for r in mine if r["started"]]
    outcomes = {"started": len(started), "ok": len(kinds.get("ok", [])), "code_fail": len(kinds.get("code_fail", [])),
                "machine": len(kinds.get("machine", [])), "machine_by_kind": mk,
                "machine_s": sum(wv_lost_s(r) for r in kinds.get("machine", [])),
                "abandoned": len(kinds.get("abandoned", [])),
                "abandoned_s": sum(wv_lost_s(r) for r in kinds.get("abandoned", [])),
                "moved": len(kinds.get("moved", [])), "moved_s": sum(wv_lost_s(r) for r in kinds.get("moved", [])),
                "warm": len(kinds.get("warm", [])), "other": len(kinds.get("other", [])),
                "joined": sum(1 for r in results if id(r) in wall), "results": len(results)}
    for s in ("cold", "clone"):
        xs = [r for r in mine if r["setup"] == s and r["out"] != "warm"]
        outcomes[s], outcomes[s + "_prepare_s"] = len(xs), sum(r["prep"] for r in xs)

    # Other workers' results of the same commands in the same window: the only fair comparison. The exact
    # command first (never a cut or redacted argv: inexact); the norm_cmd group (file arguments dropped: a 2-file and a
    # 50-file run alike) only as a scaled, low-confidence fallback.
    mine_e, mine_n = {ekey(r) for r in valued if not inexact(r)}, {gkey(r) for r in valued}
    comp_e, comp_n = {}, {}
    for r in win:
        if r["w"] != w and r["w"] in ms and kind(r) in ("ok", "code_fail") and not not_found(r):
            if not inexact(r) and ekey(r) in mine_e:
                comp_e.setdefault(ekey(r), {}).setdefault(r["w"], []).append(r)
            if gkey(r) in mine_n:
                comp_n.setdefault(gkey(r), {}).setdefault(r["w"], []).append(r)

    def stats(xs):
        return {"n": len(xs), "p50": med([e2e(r) for r in xs]), "after_p50": med([after(r) for r in xs]),
                "wait_p50": med([r["slot"] + r["lock"] for r in xs]), "setup_p50": med([r["prep"] for r in xs]),
                "run_p50": med([r["cmd"] for r in xs])}
    st_e = {k: {o: stats(xs) for o, xs in by.items()} for k, by in comp_e.items()}
    st_n = {k: {o: stats(xs) for o, xs in by.items()} for k, by in comp_n.items()}
    my_cmd = {}
    for r in valued:
        if not inexact(r):
            my_cmd.setdefault(ekey(r), []).append(r["cmd"])
    ratio = {}                       # other worker -> median over paired exact commands of its run / w's run
    for o in {x for by in comp_e.values() for x in by}:
        rs = [med([r["cmd"] for r in by[o]]) / med(my_cmd[k]) for k, by in comp_e.items()
              if o in by and med(my_cmd[k]) >= 1.0]
        if rs:
            ratio[o] = med(rs)

    byw = {}
    for r in runs:
        if r["w"] in ms and r["w"] != w:
            byw.setdefault(r["w"], []).append(r)
    lvl = {o: (level_fn(rs), level_fn(rs, True)[0], online_index(rs)) for o, rs in byw.items()}
    hosts = {o: rd_pool.Host(o, {}, ms[o]) for o in lvl}

    def free(o, t, cls):
        m = ms[o]
        (lv, _), hv, idx = lvl[o]
        b = lv(t)
        if not b and not online(idx, t):
            return False
        if b >= min(m.get("max_slots", 1), tops.get(o, m.get("max_slots", 1))):
            return False
        return not (cls == "heavy" and hv(t) >= m.get("heavy_slots", 99))

    def own_wait(o, t0, cls):
        """Seconds from t0 until worker o itself had a slot of the kind (0 when free then; None: not within
        WV_HORIZON_S)."""
        if free(o, t0, cls):
            return 0.0
        ts = lvl[o][0][1]
        for t in ts[bisect.bisect_right(ts, t0):bisect.bisect_right(ts, t0 + WV_HORIZON_S)]:
            if free(o, t, cls):
                return t - t0
        return None

    def mine_s(r, basis):
        """W's side: submit->finish less the client's worktree-lane lock_s (it waits whichever worker runs
        the job) for an exact match; slot wait + setup + run for the scaled fallback (no `other` either side)."""
        return e2e(r) - r["lock"] if basis == "exact" else r["slot"] + r["prep"] + r["cmd"]

    def choose(r, elig, t0):
        """-> (basis, {name: (est setup, est run, est after-slot, own wait, runs)}) of the credible
        alternatives for one W result, or None. Each candidate is
        judged whole - its own wait + its own time there - and a worker over its max_cost_s only when it
        beats W's actual by the router's slow margin. A worker with the exact command is judged on it alone:
        it never comes back through the scaled fallback."""
        exact = {} if inexact(r) else {o: s for o, s in st_e.get(ekey(r), {}).items() if o in elig}
        tiers = [("exact", {o: (s, s["setup_p50"], s["run_p50"], s["after_p50"]) for o, s in exact.items()}),
                 ("norm", {o: (s, s["setup_p50"], r["cmd"] * ratio[o], s["setup_p50"] + r["cmd"] * ratio[o])
                           for o, s in st_n.get(gkey(r), {}).items() if o in elig and o in ratio and o not in exact})]
        for b, cands in tiers:
            ours, opts = mine_s(r, b), {}
            for o, (s, setup, run, aft) in cands.items():
                wait = own_wait(o, t0, r["cls"])
                if wait is None:
                    continue
                mc = num(ms[o].get("max_cost_s"))
                if mc is not None and run > mc and not rd_pool.slow_wins(types.SimpleNamespace(eta=wait + aft), ours):
                    continue
                opts[o] = (setup, run, aft, wait, s["n"])
            if opts:
                return b, opts
        return None

    def label(r):
        """Where a row's value is summed: its exact command, or its norm_cmd group when only that compares."""
        scaled = (inexact(r) or ekey(r) not in st_e) and any(o in ratio for o in st_n.get(gkey(r), {}))
        return gkey(r) + " [norm]" if scaled else ekey(r)
    jobs, gnet = [], {}
    for r in sorted(valued, key=lambda r: r["end"]):
        t0, actual, job = r["end"] - r["cmd"] - r["prep"] - r["slot"], e2e(r), wv_job(r)
        elig = [o for o in lvl if rd_pool.eligibility(hosts[o], job) is None]
        freew = [o for o in elig if free(o, t0, r["cls"])]
        j = {"group": label(r), "basis": None, "end": r["end"], "actual_s": actual, "cls": r["cls"], "free": freew,
             "value_s": None, "comparator": None, "wait_there_s": None, "cause": None,
             "parts": None, "est_parts": None, "inexact": inexact(r)}
        c = choose(r, elig, t0)
        if c is not None:
            b, opts = c
            j["basis"] = b
            ours = mine_s(r, b)
            # other = what submit->finish holds beyond slot wait + setup + run (push, waits elsewhere)
            mine_p = [r["slot"], r["prep"], r["cmd"], ours - r["slot"] - r["prep"] - r["cmd"]]

            def vs(o):
                setup, run, aft, wait, _ = opts[o]
                est_p = [wait, setup, run, aft - setup - run]
                excess = {k: a - z for k, a, z in zip(("wait", "setup", "run", "other"), mine_p, est_p)}
                return {"value_s": wait + aft - ours, "comparator": o, "wait_there_s": wait,
                        "cause": max(excess, key=lambda k: excess[k]), "parts": mine_p, "est_parts": est_p}
            # the value: the best alternative, busy or not, preferring those with >= GROUP_MIN runs; a regret:
            # slower than the best one free at once, however few its runs (its own low confidence)
            sure = [o for o in opts if opts[o][4] >= GROUP_MIN] or list(opts)
            j.update(vs(min(sure, key=lambda o: (opts[o][3] + opts[o][2], o))))
            free_now = [o for o in opts if opts[o][3] == 0]
            if free_now:
                rg = vs(min(free_now, key=lambda o: (opts[o][2], o)))
                if rg["value_s"] < 0:
                    j["regret"] = rg
        jobs.append(j)
        if j["value_s"] is not None:
            gnet[j["group"]] = gnet.get(j["group"], 0.0) + j["value_s"]

    groups_out, nocomp, by = {}, [], {}
    for r, j in zip(sorted(valued, key=lambda r: r["end"]), jobs):
        by.setdefault(j["group"], []).append(r)
    chosen = {}                      # group -> the (basis, comparator) its valued jobs were judged against
    for j in jobs:
        if j["comparator"] is not None:
            chosen.setdefault(j["group"], []).append((j["basis"], j["comparator"]))
    for k, xs in by.items():
        s = stats(xs)
        if k not in chosen:
            nocomp.append({"group": k, "n": len(xs), "p50": s["p50"], "total_s": sum(e2e(r) for r in xs)})
            continue
        # the table shows the comparator its jobs were valued against (the most used), never another pick
        cb, name = max(set(chosen[k]), key=lambda p: (chosen[k].count(p), p))
        b = (st_e[ekey(xs[0])] if cb == "exact" else st_n[gkey(xs[0])])[name]
        groups_out[k] = {"basis": cb, "w": s, "best": dict(b, name=name, ratio=ratio.get(name)),
                         "low_conf": any(x == "norm" for x, _ in chosen[k]) or s["n"] < GROUP_MIN or b["n"] < GROUP_MIN,
                         "net_s": gnet.get(k)}
    known = [j for j in jobs if j["value_s"] is not None]
    regrets = sorted((dict(j, **j["regret"]) for j in known if j.get("regret")), key=lambda j: j["value_s"])
    days = (hi - lo) / 86400.0
    net = sum(j["value_s"] for j in known) - outcomes["machine_s"] - outcomes["moved_s"]

    pred = {}
    for o in {w} | {x for by_w in comp_n.values() for x in by_w}:
        xs = [r for r in win if r["w"] == o and gkey(r) in mine_n and kind(r) in ("ok", "code_fail")
              and r["pred"] and r["cmd"] > 0]
        pred[o] = {"n": len(xs), "ratio_p50": med([r["cmd"] / r["pred"] for r in xs])}
    n_cut = sum(1 for j in jobs if j["inexact"])
    caveats = []
    unplaced = [r for r in win if r["placed"] is None and r["out"] != "warm"]    # rd_warm sends none
    if unplaced:
        caveats.append("%d rows (%d on %s) have no placement (logged before runs.log placed=): forced runs (rrun "
                       "--host %s) among them cannot be told apart from routed ones, so a steward's diagnostic runs "
                       "count as ordinary traffic there" % (len(unplaced), sum(r["w"] == w for r in unplaced), w, w))
    if n_cut:
        caveats.append("%d of %d results have an argv cut at %d bytes or with a redacted value (two commands can log "
                       "alike): compared only by their norm_cmd group, low-confidence" % (n_cut, len(jobs), ARGV_CUT))
    res = {"worker": w, "reference": ref, "days": days, "method": WV_METHOD, "outcomes": outcomes,
           "machine_rate": rates, "groups": groups_out, "no_comparison": sorted(nocomp, key=lambda x: -x["n"]),
           "run_ratio": ratio, "caveats": caveats,
           "forced": {"n": sum(r["w"] == w for r in forced), "s": sum(wv_lost_s(r) for r in forced if r["w"] == w),
                      "other_n": sum(r["w"] != w for r in forced)},
           "jobs": {"n": len(jobs), "known": len(known), "unknown": len(jobs) - len(known),
                    "exact": sum(1 for j in known if j["basis"] == "exact"),
                    "norm": sum(1 for j in known if j["basis"] == "norm"), "inexact": n_cut,
                    "not_found": len(results) - len(valued),
                    "free_alt": sum(1 for j in jobs if j["free"]), "only_free": sum(1 for j in jobs if not j["free"]),
                    "value_s": sum(j["value_s"] for j in known)},
           "losses": {"moved_s": outcomes["moved_s"], "machine_s": outcomes["machine_s"],
                      "regret_s": -sum(j["value_s"] for j in regrets), "regrets": len(regrets),
                      "worst": [{k: j[k] for k in ("group", "basis", "end", "actual_s", "value_s", "comparator", "cause",
                                                   "parts", "est_parts")} for j in regrets[:WV_WORST]]},
           "group_net_s": gnet, "net_s": net, "net_min_per_day": net / 60.0 / days, "pred": pred}
    res["verdict"], res["why"] = wv_verdict(res)
    return res


def wv_verdict(res):
    """-> (INSUFFICIENT DATA | DROP | KEEP-NARROW | KEEP, why). Fewer than WV_MIN_JOBS started runs:
    insufficient. DROP when the worker's machine-failure rate is over WV_FAIL_X x the reference worker's
    (skipped when the reference ran nothing in the window). With fewer than GROUP_MIN results compared
    with another worker the net says nothing: insufficient. DROP when the net saved is under
    WV_DROP_MIN_PER_DAY min / day. KEEP-NARROW when some groups lose (net < 0): keep only the groups that
    gain. Else KEEP."""
    w, ref, n = res["worker"], res["reference"], res["outcomes"]["started"]
    if n < WV_MIN_JOBS:
        return "INSUFFICIENT DATA", "%d started runs on %s in the window (< %d)" % (n, w, WV_MIN_JOBS)
    mine, theirs = res["machine_rate"].get(w), res["machine_rate"].get(ref)
    why = []
    if ref != w and mine and theirs and mine["rate"] > WV_FAIL_X * theirs["rate"]:
        why.append("machine-failure rate %.1f %% > %gx %s's %.1f %%" % (100 * mine["rate"], WV_FAIL_X, ref, 100 * theirs["rate"]))
    known = res["jobs"]["known"]
    if known < GROUP_MIN:
        if why:
            return "DROP", why[0]
        return "INSUFFICIENT DATA", "%d of %d results compared with another worker's same command (< %d): the net " \
            "is not judged" % (known, res["jobs"]["n"], GROUP_MIN)
    if res["net_min_per_day"] < WV_DROP_MIN_PER_DAY:
        why.insert(0, "net saved %.1f min/day < %g" % (res["net_min_per_day"], WV_DROP_MIN_PER_DAY))
    if why:
        return "DROP", "; ".join(why)
    note = "" if theirs and ref != w else " (no %s runs in the window: failure rate not compared)" % ref
    gn = res["group_net_s"]
    losing = sorted(k for k, v in gn.items() if v < 0)
    if losing:
        keep = sorted((k for k, v in gn.items() if v > 0), key=lambda k: -gn[k])
        return "KEEP-NARROW", "net %.1f min/day, but %d groups lose; keep only: %s%s" % (
            res["net_min_per_day"], len(losing), "; ".join(keep) or "-", note)
    return "KEEP", "net %.1f min/day, no group loses%s" % (res["net_min_per_day"], note)


def print_worker_value(res, window):
    w, o, j, lo_ = res["worker"], res["outcomes"], res["jobs"], res["losses"]
    stamp = lambda t: dt.datetime.fromtimestamp(t).strftime("%m-%d %H:%M")  # noqa: E731
    parts = lambda p: "wait %s / setup %s / run %s / other %s" % tuple(fs(x) for x in p)  # noqa: E731
    print("WORKER VALUE: %s   window %s -> %s (%.2f days)" % (w, window[0], window[1], res["days"]))
    print("unit: seconds an agent waited, submit to finish (route.log wall, else runs.log wait + setup + run); "
          "%d of %d result runs joined to route.log" % (o["joined"], o["results"]))
    print("\nattempts on %s: started %d (ok %d, code failures %d, the rest machine failures); machine failures %d "
          "(%s; %s lost); moved off %d (%s waited there, all lost); abandoned before the start %d (%s: the client "
          "left - a cancel or a lost link, cause not logged - in neither the failure rate nor the net); setups: "
          "cold %d (%s), clone %d (%s); warms %d (not agent work)%s" % (
              w, o["started"], o["ok"], o["code_fail"], o["machine"],
              ", ".join("%s %d" % kv for kv in sorted(o["machine_by_kind"].items())) or "-", mmss(o["machine_s"]),
              o["moved"], mmss(o["moved_s"]), o["abandoned"], mmss(o["abandoned_s"]), o["cold"], mmss(o["cold_prepare_s"]),
              o["clone"], mmss(o["clone_prepare_s"]), o["warm"], (", other %d" % o["other"]) if o["other"] else ""))
    fo = res["forced"]
    if fo["n"] or fo["other_n"]:
        print("forced runs (not judged; rrun --host / RRUN_HOST): %d on %s (%s), %d on the other workers" % (
            fo["n"], w, mmss(fo["s"]), fo["other_n"]))
    print("machine-failure rate (machine / (ok + code + machine); exit 126 / 127 is the command's when another "
          "worker got the same exit on the same exact argv, never a cut or redacted one): " + ", ".join(
              "%s%s %.1f %% (%d/%d)" % ("*" if k == w else "", k, 100 * v["rate"], v["machine"], v["attempts"])
              for k, v in sorted(res["machine_rate"].items(), key=lambda kv: (kv[0] != w, kv[0]))))
    print("\ncommands (exact argv vs the other workers' runs of the same argv in the same window; `[norm]` = no "
          "exact match, the norm_cmd group with runs scaled by the paired-command ratio, low-confidence; ~ = "
          "low-confidence: [norm] or fewer than %d on a side)" % GROUP_MIN)
    print("| repo | command | %s n | %s p50 s (wait / setup / run) | best other (n) | its p50 s (wait / setup / run) | "
          "net saved s |" % (w, w))
    print("|---|---|---|---|---|---|---|")
    for k, g in sorted(res["groups"].items(), key=lambda kv: -kv[1]["w"]["n"]):
        repo, cmd = k.split(" | ", 1)
        a, b = g["w"], g["best"]
        theirs = ("%s (%s / %s / %s)" % (fs(b["p50"]), fs(b["wait_p50"]), fs(b["setup_p50"]), fs(b["run_p50"]))
                  if g["basis"] == "exact" else "setup %s, run %s x %.2f" % (fs(b["setup_p50"]), w, b["ratio"]))
        print("| %s | `%s` | %d%s | %s (%s / %s / %s) | %s (%d) | %s | %s |" % (
            repo, cmd[:100], a["n"], " ~" if g["low_conf"] else "", fs(a["p50"]), fs(a["wait_p50"]), fs(a["setup_p50"]),
            fs(a["run_p50"]), b["name"], b["n"], theirs, "-" if g["net_s"] is None else "%+.0f" % g["net_s"]))
    if res["no_comparison"]:
        print("no comparison (no other worker ran it in the window, or no paired command to scale by; not counted "
              "as a win): " + "; ".join("%s n=%d p50 %s s, %s in all" % (x["group"][:100], x["n"], fs(x["p50"]),
                                                                          mmss(x["total_s"])) for x in res["no_comparison"]))
    if res["run_ratio"]:
        print("paired-command run ratio (their run / %s's, median over exact commands both ran): %s" % (
            w, ", ".join("%s %.2f" % kv for kv in sorted(res["run_ratio"].items()))))
    print("\nmethod: " + res["method"])
    print("result jobs %d (+ %d command-not-found code failures, never valued): value known %d (exact %d, [norm] %d), "
          "unknown %d; another worker that takes the job was free at the arrival %d; %s was the only free capacity %d"
          % (j["n"], j["not_found"], j["known"], j["exact"], j["norm"], j["unknown"], j["free_alt"], w, j["only_free"]))
    print("TOTALS: job value %+.1f min - machine failures %.1f min - moves off %.1f min = NET %+.1f min "
          "(%+.1f min/day%s)" % (j["value_s"] / 60, lo_["machine_s"] / 60, lo_["moved_s"] / 60, res["net_s"] / 60,
                                 res["net_min_per_day"], ", extrapolated from %.1f h" % (24 * res["days"]) if res["days"] < 1 else ""))
    print("losses: moves %.1f min, machine failures %.1f min, regrets (slower than an alternative free at the arrival) "
          "%d jobs %.1f min"
          % (lo_["moved_s"] / 60, lo_["machine_s"] / 60, lo_["regrets"], lo_["regret_s"] / 60))
    for x in lo_["worst"]:
        print("  regret %s %s (%s): %s took %s s (%s), %s ~%s (%s): %+.0f s, mostly %s" % (
            stamp(x["end"]), x["group"][:100], x["basis"], w, fs(x["actual_s"]), parts(x["parts"]), x["comparator"],
            fs(x["actual_s"] + x["value_s"]) if x["basis"] == "exact" else fs(sum(x["est_parts"])),
            parts(x["est_parts"]), x["value_s"], x["cause"]))
    print("prediction check (cmd_s / pred_s p50 over these groups; > 1 = slower than the router expected): " + ", ".join(
        "%s%s %s (n %d)" % ("*" if k == w else "", k, "-" if v["ratio_p50"] is None else "%.2f" % v["ratio_p50"], v["n"])
        for k, v in sorted(res["pred"].items(), key=lambda kv: (kv[0] != w, kv[0]))))
    for c in res["caveats"]:
        print("WARNING: " + c)
    sure = sum(1 for g in res["groups"].values() if not g["low_conf"])
    n = len(res["groups"]) + len(res["no_comparison"])
    print("\nVERDICT %s%s: %s   [commands with >= %d exact runs on both sides: %d of %d]" % (
        res["verdict"], " (low confidence)" if 2 * sure < n else "", res["why"], GROUP_MIN, sure, n))
    print("rule: < %d started runs = INSUFFICIENT DATA; DROP if machine-failure rate > %gx %s's; < %d results compared "
          "= INSUFFICIENT DATA; DROP if net < %g min/day; KEEP-NARROW if some groups lose; else KEEP" % (
              WV_MIN_JOBS, WV_FAIL_X, res["reference"], GROUP_MIN, WV_DROP_MIN_PER_DAY))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--hours", type=float)
    ap.add_argument("--since", help="local time 'YYYY-MM-DD HH:MM'")
    ap.add_argument("--until", help="local time 'YYYY-MM-DD HH:MM' (default now)")
    ap.add_argument("--client", action="append", help="ssh alias of another client Mac (default nickmini-docker)")
    ap.add_argument("--logs", help="read logs from this dir (route.<c>.log, runs.<w>.log) instead of fetching")
    ap.add_argument("--keep", help="save the fetched logs here")
    ap.add_argument("--cache", default=rd_logcache.default_dir(),
                    help="persistent log cache dir (default %(default)s; '' = off); unused with --logs")
    ap.add_argument("--fleet", default=FLEET, help="fleet.json to measure against (default: the live one)")
    ap.add_argument("--spike-s", type=float, default=20.0, help="replay: hp jobs that waited this long for a slot")
    ap.add_argument("--mini-db", action="store_true", help="replay: as if the minis took db jobs")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--save", help="also write this run's JSON here (a BEFORE for --compare)")
    ap.add_argument("--compare", help="a saved BEFORE JSON: per-group change and the median change")
    ap.add_argument("--client-sha", action="append", default=[],
                    help="only route.log rrun entries / moved rows of this client code revision (repeatable, prefix)")
    ap.add_argument("--worker-value", metavar="W", help="only the worker-value audit of worker W (module doc)")
    ap.add_argument("--reference", default="hp", help="worker-value: the worker whose failure rate W is held to")
    a = ap.parse_args()
    now = dt.datetime.now().timestamp()
    hi = dt.datetime.strptime(a.until, "%Y-%m-%d %H:%M").timestamp() if a.until else now
    lo = dt.datetime.strptime(a.since, "%Y-%m-%d %H:%M").timestamp() if a.since else hi - 3600 * (
        10 if a.hours is None else a.hours)
    if not hi > lo:
        ap.error("the window is empty or reversed (--since must be before --until, --hours above 0)")
    with open(a.fleet) as f:
        fleet = json.load(f)
    workers = [(m["name"], m.get("alias")) for m in fleet["machines"] if "worker" in (m.get("roles") or [])]
    clients = [("this-mac", None)] + [(c, c) for c in (a.client or ["nickmini-docker"])]
    srcs = [("route." + n, al, ["~/.local/state/rdocker/route.log.1", "~/.local/state/rdocker/route.log"]) for n, al in clients] + \
        [("runs." + n, al, ["~/rr/log/runs.log.1", "~/rr/log/runs.log"]) for n, al in workers]
    texts, cache_only = {}, {}
    for key, alias, paths in srcs:
        texts[key], newest = load_log(a, key, alias, paths)
        if newest is not False:
            cache_only[key] = newest
    if a.keep:
        os.makedirs(a.keep, exist_ok=True)
        for k, t in texts.items():
            if t is not None:
                open(os.path.join(a.keep, k + ".log"), "w").write(t)
    missing = [k for k, t in texts.items() if t is None]
    out_cache = {k: (None if v is None else now - v) for k, v in cache_only.items()}
    runs = [r for name, _ in workers if texts.get("runs." + name) for r in parse_runs(texts["runs." + name], name)]
    route = [e for name, _ in clients if texts.get("route." + name) for e in parse_route(texts["route." + name], name)]
    route = [e for e in route if lo <= e["end"] <= hi and of_rev(e["rev"], a.client_sha)]
    join(route, runs)
    window = [dt.datetime.fromtimestamp(lo).strftime("%Y-%m-%d %H:%M"), dt.datetime.fromtimestamp(hi).strftime("%Y-%m-%d %H:%M")]
    if a.worker_value:
        cont = contention(runs, lo, hi, fleet, skip_forced=True)
        res = worker_value(runs, route, fleet, lo, hi, a.worker_value, a.reference,
                           {w: v["knee"][1] for w, v in cont.items() if v["knee"]})
        res.update(window=window, missing=missing, cache_only_age_s=out_cache)
        if a.json:
            print(json.dumps(res, indent=1, sort_keys=True))
            return
        if missing or out_cache:
            print("NOT READ: %s   CACHE ONLY: %s" % (", ".join(missing) or "-", ", ".join(
                "%s %s old" % (k, ago(v)) for k, v in sorted(out_cache.items())) or "-"))
        print_worker_value(res, window)
        return
    win = [r for r in runs if lo <= r["end"] <= hi]
    started = [r for r in win if r["started"]]
    out = {"window": window, "missing": missing,
           "cache_only_age_s": out_cache, "fleet": os.path.abspath(a.fleet), "classes": {}}
    for c in CLASSES + ("all",):
        js = [r for r in started if c == "all" or r["cls"] == c]
        rs = [e for e in route if e["row"] is not None and (c == "all" or e["row"]["cls"] == c)]
        q = [r["slot"] + r["lock"] for r in js]
        cold = [r for r in js if r["setup"] == "cold"]
        est = [r["prep"] / r["spred"] for r in cold if r["spred"]]
        out["classes"][c] = {
            "jobs": len(js), "per_worker": {w: sum(1 for r in js if r["w"] == w) for w in sorted({r["w"] for r in js})},
            "queue_p50": pct(q, 0.5), "queue_p90": pct(q, 0.9),
            "s2f_n": len(rs), "s2f_p50": pct([e["wall"] for e in rs], 0.5), "s2f_p95": pct([e["wall"] for e in rs], 0.95),
            "cold": len(cold), "clone": sum(1 for r in js if r["setup"] == "clone"),
            "cold_per_worker": {w: sum(1 for r in cold if r["w"] == w) for w in sorted({r["w"] for r in cold})},
            "cold_setup_p50": pct([r["prep"] for r in cold], 0.5),
            "cold_setup_over_est_p50": pct(est, 0.5), "cold_setup_est_n": len(est),
            "cold_run_over_pred_p50": pct([r["cmd"] / r["pred"] for r in cold if r["pred"]], 0.5)}
    out["route"] = {"rrun": len(route), "joined": sum(1 for e in route if e["row"]),
                    "by_host": {h: sum(1 for e in route if e["host"] == h) for h in sorted({e["host"] for e in route})}}
    walls = [e["wall"] for e in route]
    out["headline"] = {"jobs_per_hour": len(started) / max(1e-9, (hi - lo) / 3600.0), "jobs": len(started),
                       "time_mean_s": sum(walls) / len(walls) if walls else None, "time_median_s": med(walls),
                       "rrun_n": len(walls)}
    out["contention"] = contention(runs, lo, hi, fleet)
    out["wasted"] = timeline(runs, fleet, lo, hi, {w: v["knee"][1] for w, v in out["contention"].items() if v["knee"]})
    out["peak"] = peaks(runs, lo, hi)
    out["wgate"] = wgates(runs, lo, hi)
    out["waiting"] = waiting(route, runs, lo, hi, a.client_sha)
    out["client_sha"] = a.client_sha
    out["groups"] = groups(route)
    for key, md, strict in (("replay", False, False), ("replay_strict", False, True), ("replay_strict_mini_db", True, True)):
        spikes, res = replay(runs, fleet, lo, hi, a.spike_s, md, strict)
        out[key] = {
            "hp_spike_jobs": len(spikes), "hp_spike_wait_s": sum(r["slot"] for r in spikes),
            "wins": len(res), "veto_blocked_wins": sum(1 for x in res if x["veto"]),
            "cold_wins": sum(1 for x in res if x["cold"]), "saved_s": sum(x["saved"] for x in res),
            "by_worker": {w: sum(1 for x in res if x["w"] == w) for w in sorted({x["w"] for x in res})},
            "by_class": {c: sum(1 for x in res if x["j"]["cls"] == c) for c in sorted({x["j"]["cls"] for x in res})}}
    out["interrupted"] = interrupted(runs, route, lo, hi)
    if a.save:
        with open(a.save, "w") as f:
            json.dump(out, f, indent=1, sort_keys=True)
    if a.json:
        print(json.dumps(out, indent=1, sort_keys=True))
        return
    print("window %s -> %s (local)%s%s" % (
        out["window"][0], out["window"][1], ("   NOT READ: " + ", ".join(missing)) if missing else "",
        ("   CACHE ONLY (machine did not answer; newest cached line): " + ", ".join(
            "%s %s old" % (k, ago(v)) for k, v in sorted(out_cache.items()))) if out_cache else ""))
    hd, wa = out["headline"], out["wasted"]
    prev = json.load(open(a.compare)) if a.compare else None
    ph = (prev or {}).get("headline") or {}
    pw = (prev or {}).get("wasted") or {}
    vs = lambda k, d, f: ("   (before: %s)" % f(d[k]) if d.get(k) is not None else "") if prev else ""  # noqa: E731
    print("\n1. JOBS FINISHED PER HOUR (pool): %.1f  (%d jobs)%s" % (hd["jobs_per_hour"], hd["jobs"], vs("jobs_per_hour", ph, lambda v: "%.1f" % v)))
    print("2. TIME PER JOB, submit to finish: average %s, median %s  (%d rrun jobs)%s" % (
        mmss(hd["time_mean_s"]), mmss(hd["time_median_s"]), hd["rrun_n"],
        "   (before: average %s, median %s)" % (mmss(ph.get("time_mean_s")), mmss(ph.get("time_median_s"))) if prev else ""))
    print("3. IDLE-WHILE-WAITING: eligible %d min (raw %d min, %s weighted slot-min idle)%s" % (
        wa["eligible_idle_while_waiting_min"], wa["idle_while_waiting_min"], fs(wa["idle_weighted_slot_min"]),
        "   (before: eligible %s min, raw %s min, %s)" % (
            pw.get("eligible_idle_while_waiting_min", "-"), pw.get("idle_while_waiting_min"),
            fs(pw.get("idle_weighted_slot_min"))) if prev else ""))
    wt, pwt = out["waiting"], (prev or {}).get("waiting") or {}
    print("4. WAITING PER JOB: %s min (%d jobs; slot waits %s min + waits before a move %s min)%s" % (
        fs(wt["wait_min_per_job"]), wt["jobs"], fs(wt["slot_min"]), fs(wt["moved_wait_min"]),
        "   (before: %s min)" % fs(pwt.get("wait_min_per_job")) if prev else ""))
    print("\nDETAIL")
    print("waiting%s: %d moved attempts (route.log mvwait_s: %s min); placed as free (qpred_s 0) %d, of them waited "
          "> 30 s %d, > 120 s %d, %s min in all" % (
              " (client %s)" % ",".join(a.client_sha) if a.client_sha else "", wt["moved_n"], fs(wt["route_mvwait_min"]),
              wt["free_placed"], wt["free_waited_30"], wt["free_waited_120"], fs(wt["free_waited_min"])))
    print("route.log rrun entries: %(rrun)d (joined to runs.log: %(joined)d) by host %(by_host)s" % out["route"])
    print("\n| class | jobs | per worker | queue p50/p90 s | submit->finish p50/p95 s (n) | cold (clone) | cold per worker | cold setup p50 s | cold setup / est p50 (n) | cold run / pred p50 |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    for c, v in out["classes"].items():
        print("| %s | %d | %s | %s / %s | %s / %s (%d) | %d (%d) | %s | %s | %s (%d) | %s |" % (
            c, v["jobs"], " ".join("%s %d" % kv for kv in v["per_worker"].items()) or "-",
            fs(v["queue_p50"]), fs(v["queue_p90"]), fs(v["s2f_p50"]), fs(v["s2f_p95"]), v["s2f_n"],
            v["cold"], v["clone"], " ".join("%s %d" % kv for kv in v["cold_per_worker"].items()) or "-",
            fs(v["cold_setup_p50"]), fs(v["cold_setup_over_est_p50"]), v["cold_setup_est_n"], fs(v["cold_run_over_pred_p50"])))
    v = out["wasted"]
    print("\nwasted capacity (%d min; weight = fleet.json speed %s): weighted utilization p50 %s %% p90 %s %%; backlog "
          "p50 %s p90 %s max %d; IDLE-WHILE-WAITING %d min (backlog >= 1 and utilization < 80 %%; there: utilization "
          "p50 %s %%, backlog p50 %s), idle capacity then %s weighted slot-min (%s plain slot-min)" % (
              v["minutes"], v["speed"], fs(100 * v["util_p50"]) if v["util_p50"] is not None else "-",
              fs(100 * v["util_p90"]) if v["util_p90"] is not None else "-", fs(v["backlog_p50"]), fs(v["backlog_p90"]),
              v["backlog_max"], v["idle_while_waiting_min"],
              fs(100 * v["util_in_those_p50"]) if v["util_in_those_p50"] is not None else "-",
              fs(v["backlog_in_those_p50"]), fs(v["idle_weighted_slot_min"]), fs(v["idle_slot_min"])))
    print("\n| repo | command | n | submit->finish p50 / p90 s | wait / setup / run p50 s | workers |")
    print("|---|---|---|---|---|---|")
    for k, v in sorted(out["groups"].items(), key=lambda kv: -kv[1]["n"]):
        repo, cmd = k.split(" | ", 1)
        print("| %s | `%s` | %d | %s / %s | %s / %s / %s | %s |" % (
            repo, cmd, v["n"], fs(v["s2f_p50"]), fs(v["s2f_p90"]), fs(v["wait_p50"]), fs(v["setup_p50"]),
            fs(v["run_p50"]), " ".join("%s %d" % kv for kv in sorted(v["mix"].items()))))
    if a.compare:
        before = json.load(open(a.compare)).get("groups") or {}
        both = sorted(k for k in out["groups"] if k in before)
        print("\ncompare with %s (window %s): %d groups with >= %d runs in both" % (
            a.compare, " -> ".join(json.load(open(a.compare)).get("window") or []), len(both), GROUP_MIN))
        print("| repo | command | n before / after | s2f p50 before -> after s | change | p90 before -> after s |")
        print("|---|---|---|---|---|---|")
        ch = []
        for k in both:
            b, n = before[k], out["groups"][k]
            c = (n["s2f_p50"] - b["s2f_p50"]) / b["s2f_p50"] if b["s2f_p50"] else None
            if c is not None:
                ch.append(c)
            repo, cmd = k.split(" | ", 1)
            print("| %s | `%s` | %d / %d | %s -> %s | %s | %s -> %s |" % (
                repo, cmd, b["n"], n["n"], fs(b["s2f_p50"]), fs(n["s2f_p50"]),
                "-" if c is None else "%+.0f %%" % (100 * c), fs(b["s2f_p90"]), fs(n["s2f_p90"])))
        print("POOL-WIDE: median per-group change in submit->finish p50 = %s over %d groups" % (
            "-" if not ch else "%+.1f %%" % (100 * med(ch)), len(ch)))
    for k in ("replay", "replay_strict", "replay_strict_mini_db"):
        v = out[k]
        print("\n%s (hp jobs that waited >= %ss for a slot): %d jobs, %s s of hp slot wait; idle-worker wins %d "
              "(%d on a cold worker, %d of them forbidden by the old cold veto), %s s saved; by worker %s; by class %s" % (
                  k, fs(a.spike_s), v["hp_spike_jobs"], fs(v["hp_spike_wait_s"]), v["wins"], v["cold_wins"],
                  v["veto_blocked_wins"], fs(v["saved_s"]), v["by_worker"], v["by_class"]))
    print_interrupted(out["interrupted"])
    print_contention(out["contention"])
    print("\npeak memory by command (runs.log peak_mb: the largest process; cores = cpu_s / cmd_s)")
    print("| repo | command | n | peak_mb p50 / p90 | cores p50 |")
    print("|---|---|---|---|---|")
    for k, v in sorted(out["peak"].items(), key=lambda kv: -kv[1]["n"])[:20]:
        repo, cmd = k.split(" | ", 1)
        print("| %s | `%s` | %d | %s / %s | %s |" % (repo, cmd, v["n"], fs(v["peak_p50"]), fs(v["peak_p90"]),
                                                    "-" if v["cores_p50"] is None else "%.2f" % v["cores_p50"]))
    print("\nslot waits by wgate: " + (", ".join("%s %d (%s min)" % (k, v["n"], fs(v["slot_min"]))
                                              for k, v in sorted(out["wgate"].items(), key=lambda kv: -kv[1]["n"])) or "none"))


def ago(s):
    if s is None:
        return "(no timestamp)"
    s = max(0, int(s))
    return "%dd %02dh" % (s // 86400, s % 86400 // 3600) if s >= 86400 else "%dh %02dm" % (s // 3600, s % 3600 // 60)


def load_log(a, key, alias, paths):
    """-> (text or None, False | newest cached epoch when the machine did not answer and the cache stood
    in). --logs: the file in that dir. Else fetch, merge into the cache, and read the merged copy."""
    if a.logs:
        p = os.path.join(a.logs, key + ".log")
        return (open(p, errors="replace").read() if os.path.exists(p) else None), False
    t = fetch(alias, paths)
    if t is not None and not t.strip():
        t = None                     # answered but no log could be read: not a fresh read
    if not a.cache:
        return t, False
    try:
        if t is not None:
            rd_logcache.merge(a.cache, key, t)
        ct, newest = rd_logcache.read(a.cache, key)
    except OSError as e:
        sys.stderr.write("rd-measure: log cache %s unusable for %s: %s\n" % (a.cache, key, e))
        return t, False
    if ct is None:
        return t, False
    return ct, (False if t is not None else newest)


def print_interrupted(v):
    print("\ninterrupted runs (signal or lost link; job-h = prepare + run): %d runs, %.1f job-h; cap kills "
          "(timeout rc=124) %d, %.1f job-h" % (v["runs"], v["job_h"], v["cap_kills"], v["cap_kills_job_h"]))
    print("| kind | runs | job-h |")
    print("|---|---|---|")
    for k, x in sorted(v["by_kind"].items(), key=lambda kv: -kv[1]["job_h"]):
        print("| %s | %d | %.1f |" % (k, x["n"], x["job_h"]))
    cs = v["client_side"]
    print("client side (route.log rc 130 / 143, every host): %d rruns, %.1f job-h; by host %s" % (
        cs["runs"], cs["job_h"], ", ".join("%s %d / %.1f h" % (k, x["n"], x["job_h"]) for k, x in sorted(cs["by_host"].items()))))
    print("identical successor (same repo + argv, arriving while it ran or within %ds after): same owner session "
          "%d runs (%.1f job-h interrupted; joining saves <= %.1f job-h), any session %d runs (%.1f job-h; saves <= %.1f "
          "job-h). Saves = per run min(its work, the rerun's work). argv is runs.log's display form (redacted, "
          "cut at ~120 chars), so it can merge near-identical commands" % (
              v["successor_s"], v["successor_same_session"], v["successor_same_session_job_h"],
              v["join_saves_same_session_job_h"], v["successor_any_session"], v["successor_any_session_job_h"],
              v["join_saves_any_session_job_h"]))


def print_contention(c):
    print("\nworker contention (same command's run time by mean slots busy during it; groups with >= %d runs "
          "in <= 3 and another bucket)" % CONT_MIN)
    for w, v in c.items():
        print("%s: slowdown 4-6 vs <= 3 median %s over %d groups; 7+ vs <= 3 median %s over %d groups" % (
            w, "-" if v["slow_mid_med"] is None else "%.2fx" % v["slow_mid_med"], v["slow_mid_groups"],
            "-" if v["slow_top_med"] is None else "%.2fx" % v["slow_top_med"], v["slow_top_groups"]))
        print("| repo | command | n | <= 3 p50 s (n) | 4-6 | 7+ | 7+ vs <= 3 |")
        print("|---|---|---|---|---|---|---|")
        for k, g in sorted(v["groups"].items(), key=lambda kv: -kv[1]["n"])[:12]:
            repo, cmd = k.split(" | ", 1)
            cell = lambda lab: "%s (%d)" % (fs(g["buckets"][lab]["p50"]), g["buckets"][lab]["n"]) \
                if lab in g["buckets"] else "-"  # noqa: E731
            print("| %s | `%s` | %d | %s | %s | %s | %s |" % (repo, cmd, g["n"], cell("<=3"), cell("4-6"), cell("7+"),
                                                       "-" if g["slow_top"] is None else "%.2fx" % g["slow_top"]))
        if v.get("curve"):
            print("%s curve (level: runs, slowdown): %s; knee base %s top %s" % (
                w, ", ".join("%s: %d, %.2fx" % (n, x[0], x[1]) for n, x in sorted(v["curve"].items())),
                *(v["knee"] or ("-", "-"))))


if __name__ == "__main__":
    sys.exit(main())
