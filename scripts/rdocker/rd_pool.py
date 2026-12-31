"""rdocker rd_pool: per-job placement of `rrun` jobs on the worker pool (fleet.json workers).

rd_run asks `plan()` for an ordered list of hosts to try. With no fleet (or no rd_fleet module)
the list is cfg["host"] alone and nothing is probed: the single-host rrun of before. With exactly
one enabled worker it is that worker alone, also unprobed (same behaviour as before, on its
alias). With two or more, every worker is probed in parallel over its own rr-%C ssh master with a
small `perl -e` snippet (PROBE; nothing is installed on the worker) and given an estimated
completion time (score() + add_risk(); lower is better), every term measured from the workers'
runs.log (see "evidence" below; 2026-11-11, replacing a bench-speed scalar and constant cold costs):

    eta   = setup + queue + rank + rtt + risk               (rtt capped at RTT_CAP_S): the FINISH time
    run   = Model.predict (this command's evidence, keyed on repo + argv) / (cpu_share * mem_factor)
    rank  = run for a command with OWN_MIN+ runs there, else the pessimistic run (Model.predict_hi:
            estimate x UNCERTAIN_X of its source); a slow worker (over its max_cost_s) always ranks on
            the pessimistic run (p90 of its own runs when it has them)
    setup = measured prepare p75 there of the job's setup state: ready / clone / cold (+ COLD_GIT_S
            without the bare git mirror)
    queue = 0 with more open slots of the job's kind than runs waiting there, else queue_wait: the
            holders' ends (their own command's median hold there x QUEUE_OVERRUN_X, minus how long it has
            held; one past that: QUEUE_AGE_K x its age left) with the runs already waiting there (probe
            "waiting", each a typical hold) served first. Open slots: the share/slots.cap cap, of which only
            rr_slots_base while the worker has no spare room (the runner's own rule). Calibrated
            2026-11-23 against measured slot_s (QUEUE_OVERRUN_X); route.log logs it as qpred_s
    risk  = p_infra there x (setup + run / 2 lost + a rerun on the best other worker)
    free  = open slots not held (heavy jobs: min with free heavy slots); capped by ~/rr/slots.cap and the
            owner's share switch (rr_runner.pl share-spec: low / medium / high / cpu=% ram=GB scale the
            slots and cap the memory - probe mem_room_mb counts as the memory there; off = state "off",
            no eta, tried last; a Mac under memory pressure = state "paused", the same; slots.cap 0 (the doctor's
            drain) = state "drained", the same: its runner refuses every new job)
    overload: load1 / ncpu >= rr_overload_ratio (1.5) at probe time => "busy" even with a free
            slot, and run x= load1 / ncpu (a worker already oversubscribed is held off, not piled on)
    contention (rr_cont_aware, on by default): run = Model.predict x f / mem_factor with ONE factor
            f = max(slowdown at the concurrency the job would join, 1 / cpu_share - x load1 / ncpu when
            overloaded): the curve never multiplies the load evidence. The same curve sets the
            worker's base slots and its ceiling (apply_curve: the runner's slots_base / conc_max)
Each job logs its prediction (runs.log pred_s, the evidence run seconds), so it can be checked.

Eligibility (eligibility(); fleet.json per worker, a missing field = no limit) is decided BEFORE any
of that and is hard: a worker whose `classes` leave out the job's class, that has no heavy slot for a
heavy job, or that lacks the packages for this lockfile while its fleet entry says `cold_ok: false` (a
manual override), is no candidate at all - not ranked, not a wait host, no shard, no hedge, no warm.
Unprobed plans (one worker, --host) check the class only. A cold worker is otherwise a candidate like
any other (2026-11-21; before, a measured cold-setup p75 over rr_cold_budget_s made it warm-only and
left the laptop idle while hp queued): its eta carries the cold setup (setup_s), so it wins only when
its install + run still finishes first. A cold estimate that proved wrong cannot repeat itself:
setup_s lifts a cold worker's estimate by its measured overrun (actual prepare / the logged spred_s)
and never prices it below this repo's slowest recent cold prepare there.
Nothing eligible at all: plan.hosts is empty and plan.ineligible says why (rd_run: exit 77, config).
`max_cost_s` is firm on a `ready_hosts` (slow-disk) worker, where every run killed at 30 min had been expected over it, judged at its load of the moment, and soft elsewhere:
a worker whose predicted command is over it is "slow" (slow_why) and goes first only when its
pessimistic finish beats the best other worker's by SLOW_GAIN_RATIO (25 %) of it + SLOW_GAIN_S (15 s).
Order (rank()): every worker that can take the job now, free or queued, by eta (the predicted finish);
slow ones that do not win after them; then no-eta (low-mem, no slot of the kind), down, off. The first
is where the job waits for its slot (rd_run: the whole rr_wait_min there, no bounce; it may move once
when another worker becomes clearly better). Nothing is cached between plan() calls but the
down memo (probe_all): a worker that did not answer is skipped, unprobed, for 60 s, then 120 s, then
probed again (`rrun --where` always probes); any answer clears it. An "optional": true worker that is down is left out of the
order (it is a nice addition, often away) and never warned about; when it answers it ranks on its eta +
rr_optional_margin (15 %), so it never wins a tie with a regular worker. A worker that is this machine
itself (is_self: its fleet ip is one of ours) is left out of this machine's pool unless its share switch is
on here (self_share: low / medium / high / custom; owner 2026-11-21): then it is "this Mac's own worker",
probed and run over ssh like any worker under its share caps, ranked on its real eta with no optional margin,
and it wins ties (no transfer). Off, no file or unreadable: left out. shardable() / shard_assign() split a `vitest run`
across the free workers in shares proportional to their predicted rate (rd_run.run_shards runs them);
a worker with "shards": false in fleet.json never gets a shard, only whole jobs.

Job classes (classify): db (test:db & friends, a *.db.test.* file, a `bash x.sh` whose script runs one, a command or such a script that runs docker itself, or a whole vitest suite whose
setup reads DATABASE_URL - needs_db(): never re-run after GO, never local in a pool, never sharded),
heavy (tsc / typecheck: ~6 GB, never local in a pool), build (declared outputs, copied back),
browser (Playwright / Puppeteer, in the command or in the script it runs: only a worker whose fleet classes
list it takes one, and never after GO twice), normal (vitest / jest / test scripts), light (lint, check / verify scripts, with no test run in the same command: may run on the laptop
when every worker is busy for rr_local_after_s and the laptop has > 4 GB free; a big check never does).
"""
import base64
import binascii
import json
import lzma
import math
import os
import re
import shlex
import socket
import subprocess
import sys
import threading
import time
import zlib

import rd_cache
import rd_common

RTT_CAP_S = 0.5
PROBE_TIMEOUT_S = 6.0   # a busy Mac answers in ~3 s (its load is a 1 s CPU sample); a miss skips the worker for 2 min
LOCAL_AFTER_S = 20           # light jobs: run locally after waiting this long for any worker
LOCAL_MIN_FREE_GB = 4
COLD_GIT_S, COLD_DEPS_S = 30.0, 90.0   # eta: no bare git mirror yet / packages not installed there
NEED_GB = {"heavy": 6, "build": 3, "normal": 2, "light": 1, "db": 2, "browser": 3}
# A db job that also type-checks (a repo guard tier, or tsc / typecheck in the same command) holds a DB and
# a full tsc at once: dentall's server tsc alone peaks near 7 GB (2026-11-21: a guard tier placed as a 2 GB
# db job swapped the 8.5 GB laptop to load 37 for 90 min). It needs this much, so 8 GB workers never get it.
NEED_GB_DB_TYPECHECK = 8
NEED_GB_TEST_TYPECHECK = 11    # _TEST_TYPECHECK_RE: 10.2-10.5 GB at its peak on five workers
# loose on purpose (quotes, ; && | around the words): a missed match swaps a small worker for an hour
_GUARD_RE = re.compile(r"run-guard-tier\.mjs")
_TYPECHECK_ANY_RE = re.compile(r"""(^|[\s/;&|("'])(tsc|typecheck|type-check)($|[\s;&|)"':])""")
# seconds a job class takes at speed 1.0 until the workers' runs.log teaches better (rr_job_cost_s)
JOB_COST_S = {"heavy": 60.0, "normal": 60.0, "db": 120.0, "light": 30.0, "build": 90.0, "browser": 120.0}
JOB_CPUS = {"heavy": 2, "normal": 4, "db": 2, "light": 1, "build": 2, "browser": 3}   # cores a job keeps busy
MIN_RUN_S = 1.0              # a finished run's cost is never below this (ssh + spawn alone take that)
HIST_MIN = 3                 # runs of a class before its median replaces the default cost
HOLDER_COST_S = 60.0         # a slot holder's run at speed 1.0 when the worker has no history (queue wait)
# Queue wait calibration (2026-11-23: rd_pool's own queue_wait replayed on probes rebuilt from 48 h of every
# worker's runs.log, against each job's measured slot_s; commands/docker.md "Queue estimate"). A held slot
# lasts its command's median HOLD (prepare + command: the prepare holds the slot too) x QUEUE_OVERRUN_X: on a
# full worker runs took 1.32x their own median (median over 1932 holders). A holder already past that is not
# about to free: it has at least QUEUE_AGE_K x its age left (long runs have long tails; the old floor, 0.2 x
# its median, priced it as nearly done). With score() no longer calling a worker with runs waiting "free",
# actual / predicted wait went from median 30.6 (p90 450) to 1.06 (p90 12); 3+ runs waiting: 75 -> 1.00.
# Tunable: rr_queue_overrun_x, rr_queue_age_k; route.log qpred_s (predicted) beside slot_s (measured).
QUEUE_OVERRUN_X = 1.3
QUEUE_AGE_K = 1.0
MAC_SPARE_GAP_S = 10.0       # the same on a Mac (host_for)
SPARE_GAP_S = 60.0           # rr_spare_gap_s: spare slots grow one per this many s (rr_runner.pl spare_gate)
# Learned concurrency (ev.cont; rr_cont_aware, 0 = the constant base and no ceiling): a completed run of
# CONT_RUN_MIN_S+ whose command ran CONT_KEY_MIN+ times there gets the mean slots held during it (rounded)
# and its run time over that command's median there; slowdown() trusts a level with CONT_MIN+ runs. The
# probe keeps the last CONT_ROWS such runs. knee(): base = the last n still gaining rr_knee_gain of
# throughput (n / slowdown) over n - 1, top = the largest n within KNEE_TOP of the best throughput.
CONT_MIN = 30    # a few lucky or unlucky runs at one level must not halve a worker
CONT_RUN_MIN_S = 5.0
CONT_KEY_MIN = 3
CONT_ROWS = 2000
KNEE_GAIN = 0.10
KNEE_TOP = 0.9
# a worker whose 1-min load per CPU thread is at least this at probe time counts as busy (its free
# slot notwithstanding) and its run estimate grows by load/ncpu (rr_overload_ratio; 0 = off).
# 2026-11-10: the WSL laptop (8 threads, 4 slots) reached load1 19 while still being sent jobs
OVERLOAD_RATIO = 1.5
# an optional worker's eta counts this much longer when ranked (rr_optional_margin): never preferred on a tie
OPTIONAL_MARGIN = 0.15
_SHARD_ARG_RE = re.compile(r"(?:^|\s)--shard[= ]?(\d+)/(\d+)(?:\s|$)")
# rr_outputs: {"<repo name or slug>": {"<package dir relative to the repo>": ["dist", ...]}}
# Builds are only sent to the pool for a mapped package dir; outputs are copied back.
DEFAULT_OUTPUTS = {"dentall": {"server": ["dist"], "client": ["dist"], "admin-client": ["dist"]}}
BENCH_REF_S = 4.0            # bench seconds that score speed 1.0 (rr_bench_ref_s overrides)

# test:db and every test:db:<x> variant (test:db:rls, test:db:migrated: 30 runs on 2026-11-11 were
# classed "normal" - no DB placement, a 30-min cap instead of 90)
_NAME_END = r"""($|[\s;&|)>"'])"""     # what may follow a script name in a shell line
_DB_RE = re.compile(r"(^|\s)(test:db(:[\w.-]+)*|release:rehearse:migrations|check:db-all)" + _NAME_END
                    + r"|(^|[\s/])test-with-db\.mjs" + _NAME_END)   # guard tiers: no DB (heavy, see classify)
# dentall's server test type-check
_TEST_TYPECHECK_RE = re.compile(r"""(^|[\s"'])check:server-test-typecheck""" + _NAME_END
                                + r"|(^|[\s/])check-server-test-typecheck\.mjs" + _NAME_END)
_TYPECHECK_RE = re.compile(r"(^|[\s/(])tsc" + _NAME_END + r"|(^|\s)(typecheck|type-check)(:[\w:.-]*)?" + _NAME_END
                           + "|" + _TEST_TYPECHECK_RE.pattern)
# the type-check of the browser tests alone: peaks at 0.65 GB on two workers, so it fits in a browser job's own memory
_E2E_TYPECHECK_RE = re.compile(r"(?<!\S)((typecheck|type-check):e2e|tsc\s+(?:-p|--project)\s+[^\s;&|]*e2e[^\s;&|)>\"']*)"
                               r"(?=$|[\s;&|)>\"'])")
_BIGHEAP_RE = re.compile(r"--max-old-space-size=[0-9]{4,}")
# Measured whole-program checks: 4-5 GB each, whatever class their name gives them (docker.md "Memory per job")
NEED_GB_BIG_CHECK = 5
_BIG_CHECK_RE = re.compile(r"(^|[\s/;&|(\"'])(check:(tenant-context-coverage|enqueue-trace|trusted-infra-callers|db-all)"
                           r"|gen:demo-endpoints"
                           r"|(check-tenant-context-coverage|check-enqueue-trace|check-trusted-infra-callers"
                           r"|run-db-all|route-matrix-extract|gen-demo-endpoints)\.mjs)"
                           r"(?!:self-test|\s+(--\s+)?--self-test)($|[\s;&|)>\"'])")
_RUN_SCRIPT_RE = re.compile(r"(?:^|[\s/;&|(\"'])(?:npm|pnpm|yarn|bun)((?:\s+-\S+(?:\s+(?!-|run)[\w./-]+)?)*)"
                            r"\s+(?:run|run-script)(?:\s+-\S+)*\s+([\w:.-]+)")
_CD_RE = re.compile(r"(?:^|[\s;&|(\"'])cd\s+([\w./-]+)")
_PREFIX_RE = re.compile(r"\s(?:--prefix|-C|--dir)(?:=|\s+)([\w./-]+)")
_LINT_RE = re.compile(r"(^|[\s/])eslint(\s|$)|(^|\s)lint(:[\w:.-]*)?(\s|$)")
_CHECK_RE = re.compile(r"(^|\s)(check|verify)(:[\w:.-]*)?(\s|$)")
_SUITE_RE = re.compile(r"(^|[\s/])(vitest|jest)(\s|$)")
_RUNS_TESTS_RE = re.compile(_SUITE_RE.pattern + r"|(^|[\s/;&|(])(npm|pnpm|yarn|bun)(\s+(--prefix(=|\s+)\S+|-\S+))*"
                            r"(\s+(run|run-script)(\s+-\S+)*)?\s+test(:[\w:.-]*)?" + _NAME_END)
# `npm run build` (also run-script / --prefix X / pnpm|yarn|bun run build): the only build shape
# routed; its outputs come from rr_outputs, so nothing else ever copies back.
BUILD_RE = re.compile(r"(^|[\s/])(npm|pnpm|yarn|bun)(\s+(--prefix(=|\s+)\S+|-\S+))*\s+"
                      r"(run|run-script)(\s+-\S+)*\s+build(\s|$)")


def note(msg):
    sys.stderr.write("rrun: " + msg + "\n")
    sys.stderr.flush()


# ---------------------------------------------------------------------------- job class

def classify(argv, outputs=None, cwd=None, pg=None):
    """-> job dict: cls, db, need_gb, retry_ok (safe to repeat after a lost worker), local_ok.
    cwd: where the command runs - a vitest/jest run there may need a test DB (needs_db).
    pg: its rr_pg_lanes spec (rd_pnpm.pg_lane) - a db job that gets a run-local Postgres (job["pg"])."""
    s = " ".join(argv)
    whole = with_shell_scripts(s, cwd)
    rest = _E2E_TYPECHECK_RE.sub(" ", whole)       # the small check of the browser tests' own files
    db = bool(pg) or bool(_DB_RE.search(whole)) or bool(_DOCKER_CALL_RE.search(whole)) or needs_db(argv, cwd) \
        or wrapper_needs_db(argv, cwd) or any(_DOCKER_SPAWN_RE.search(t) for t in script_code(s, cwd))
    if db:
        cls = "db"
    elif outputs:
        cls = "build"
    elif _TYPECHECK_RE.search(whole) or _BIGHEAP_RE.search(whole) or _GUARD_RE.search(whole):
        # a guard tier type-checks but needs no database (dentall's 132 needs-install members verified
        # DB-, Docker- and network-free, 2026-11-24): heavy, so a worker without Docker may take it
        cls = "heavy"
    elif (_LINT_RE.search(s) or _CHECK_RE.search(s)) and not _RUNS_TESTS_RE.search(whole):
        cls = "light"
    else:
        cls = "normal"
    retry_ok = not db and (cls == "build" or bool(_TYPECHECK_RE.search(s) or _LINT_RE.search(s)
                                                   or _SUITE_RE.search(s)))
    need = NEED_GB[cls]
    if _TEST_TYPECHECK_RE.search(whole):
        need = NEED_GB_TEST_TYPECHECK
    elif _GUARD_RE.search(whole) or (db and _TYPECHECK_ANY_RE.search(rest)):
        need = NEED_GB_DB_TYPECHECK      # a full server tsc peaks near 7 GB: 8 GB, never the 8-8.5 GB workers
    big = bool(_BIG_CHECK_RE.search(whole)) or script_big_heap(whole, cwd)
    if big:
        need = max(need, NEED_GB_BIG_CHECK)
    browser = runs_browser(s, cwd)
    if need < NEED_GB_DB_TYPECHECK and browser:    # a bigger job would swap the browser worker
        small = not (big or _TYPECHECK_RE.search(rest) or _BIGHEAP_RE.search(rest))
        need = NEED_GB["browser"] if small else max(need, NEED_GB["heavy"])
        cls, retry_ok = "browser", False
    job = {"cls": cls, "db": db, "need_gb": need, "retry_ok": retry_ok,
           "local_ok": cls == "light" and not big, "never_local": big or cls in ("db", "heavy", "browser"),
           "sig": run_sig(argv)}
    if cls == "browser":
        job["webkit"], job["webkit_mixed"] = webkit_use(s, cwd)
    elif browser:
        job["opens_browser"] = True
    if pg:
        job["pg"] = pg
    return job


_BROWSER_CMD_RE = re.compile(r"""(^|[\s/;&|("'])playwright(@[\w.-]+)?\s+(test|install|install-deps|screenshot|pdf)\b"""
                             r"|mcr\.microsoft\.com/playwright")
_BROWSER_CODE_RE = re.compile(r"""(from|import|import\(|require\(|\)\()\s*\\?['"](@playwright/test|(playwright|puppeteer)(-core)?)\\?['"]""")
# a script's text that is searched for, printed or held as a sample package.json, never run
_ONLY_WORDS_RE = re.compile(r"""(?:\.(?:includes|indexOf|startsWith|endsWith)|\bconsole\.\w+)\(\s*(?:'[^'\n]*'|"[^"\n]*"|`[^`$]*`)"""
                            r"""|'\{"scripts"[^'\n]*'""")
_SCRIPT_FILE_RE = re.compile(r"(?:^|[\s;&|(\"'/])(?:bash|sh|zsh|node|tsx)\s+(?:-\S+\s+)*([\w./-]+\.(?:sh|[cm]?[jt]s))(?=$|[\s;&|)\"'])")


_WEBKIT_RE = re.compile(r"webkit|safari|iphone|ipad", re.I)
_OTHER_ENGINE_RE = re.compile(r"chrom|edge|firefox", re.I)
_PW_PROJECT_RE = re.compile(r"\s--project(?:=|\s+)[\"']?([\w.-]+)")
_PW_CONFIG_RE = re.compile(r"\s(?:-c|--config)(?:=|\s+)[\"']?([\w./-]+\.[cm]?[jt]s)")
_PW_DEFAULT_CONFIG_RE = re.compile(r"playwright(@[\w.-]+)?\s+test\b(?![^;&|\n]*\s(-c|--config)[=\s])")


def _command_dirs(s, cwd):
    return [cwd] + [os.path.join(cwd, d) for d in _CD_RE.findall(s) + _PREFIX_RE.findall(s)]


def _code_in(dirs, names):
    """The text (first 256 KB, comment lines dropped) of each named file that exists under one of dirs."""
    for path in {os.path.join(d, n) for d in dirs for n in names}:
        try:
            with open(path, errors="replace") as f:
                text = f.read(262144)
        except OSError:
            continue
        yield "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(("#", "//")))


_BASE64_RE = re.compile(r"[A-Za-z0-9+/]{120,}={0,2}")
_IMPORT_RE = re.compile(r"""(?:from|import|import\(|require\()\s*['"](\.\.?/[\w./-]+)['"]""")
_DOCKER_SPAWN_RE = re.compile(r"""\w\(\s*['"]docker['"]\s*,""")
_SCRIPT_ARG_RE = re.compile(r"""(?<=[\s"'])[\w-][\w.-]*\.[cm]?[jt]s(?=$|[\s;&|)"'])""")
SCRIPT_FILES_MAX = 40


def packed_code(s, layers=3):
    """The text of each script a command carries as base64 (plain, gzip or xz), and of those packed inside it, at most
    `layers` deep; a blob that is no text is left out."""
    for blob in _BASE64_RE.findall(s):
        try:
            raw = base64.b64decode(blob[:len(blob) // 4 * 4])
            if raw[:2] == b"\x1f\x8b":
                raw = zlib.decompressobj(31).decompress(raw, 262144)
            elif raw[:6] == b"\xfd7zXZ\x00":
                raw = lzma.LZMADecompressor().decompress(raw, 262144)
            text = raw[:262144].decode()
        except (binascii.Error, zlib.error, lzma.LZMAError, UnicodeDecodeError):
            continue
        yield text
        if layers > 1:
            yield from packed_code(text, layers - 1)


def with_shell_scripts(s, cwd):
    """The command and, without their comment lines, the shell scripts it carries packed or runs from a file."""
    names = [n for n in _SCRIPT_FILE_RE.findall(s) if n.endswith(".sh")] if cwd else []
    packed = ["\n".join(line for line in t.splitlines() if not line.lstrip().startswith(("#", "//"))) for t in packed_code(s)]
    return "\n".join([s] + packed + list(_code_in(_command_dirs(s, cwd), names) if names else []))


def script_code(s, cwd):
    """The text of each script the command carries (packed_code) or names, of a script named as an argument that
    lies beside one of those (`walks/run.sh recover.mjs`), and of the files they import by a relative path, at most
    SCRIPT_FILES_MAX files."""
    out = list(packed_code(s))
    todo = [os.path.join(d, n) for d in _command_dirs(s, cwd) for n in _SCRIPT_FILE_RE.findall(s)] if cwd else []
    todo += [os.path.join(d, n) for d in {os.path.dirname(t) for t in todo} for n in _SCRIPT_ARG_RE.findall(s)]
    seen = set()
    while todo and len(seen) < SCRIPT_FILES_MAX:
        path = os.path.normpath(todo.pop(0))
        if path in seen or not os.path.isfile(path):
            continue
        seen.add(path)
        for text in _code_in([""], [path]):
            out.append(text)
            todo += [os.path.join(os.path.dirname(path), n) for n in _IMPORT_RE.findall(text)]
    return out


def runs_browser(s, cwd):
    """Does the command, a package.json script it runs, or a script it carries or names start a real browser?"""
    if _BROWSER_CMD_RE.search(s) or _BROWSER_CODE_RE.search(s):
        return True
    return (cwd is not None and any(_BROWSER_CMD_RE.search(b) for b in package_script_bodies(s, _command_dirs(s, cwd)))
            ) or any(_BROWSER_CMD_RE.search(_ONLY_WORDS_RE.sub("", t)) or _BROWSER_CODE_RE.search(t)
                     for t in script_code(s, cwd))


def project_block(name, configs):
    """The text of Playwright project `name` in one of these config texts ("{ name: 'x', ..." up to the next
    project), or None."""
    for text in configs:
        parts = re.split(r"\{\s*name:\s*['\"]([\w.-]+)['\"]", text)
        if name in parts[1::2]:
            return parts[parts.index(name, 1) + 1]
    return None


def webkit_use(s, cwd):
    """(may this browser job open WebKit, does it name another engine as well). Playwright --project names decide
    when each names its engine or its config shows it; else the command, its package.json scripts, script files and Playwright configs
    are searched."""
    dirs = _command_dirs(s, cwd) if cwd else []
    texts = [s] + package_script_bodies(s, dirs) + script_code(s, cwd)
    projects = [n for t in texts for n in _PW_PROJECT_RE.findall(t)]
    configs = [n for t in texts for n in _PW_CONFIG_RE.findall(t)]
    if any(_PW_DEFAULT_CONFIG_RE.search(t) for t in texts):
        configs += ["playwright.config." + ext for ext in ("ts", "js", "mjs", "cjs", "mts", "cts")]
    configs = list(_code_in(dirs, configs))
    blocks = [n if _OTHER_ENGINE_RE.search(n) or _WEBKIT_RE.search(n) else project_block(n, configs) for n in projects]
    if projects and not any(b is None or _WEBKIT_RE.search(b) for b in blocks):
        return False, False
    texts += configs
    webkit = any(_WEBKIT_RE.search(t) for t in texts)
    return webkit, webkit and any(_OTHER_ENGINE_RE.search(t) for t in projects or texts)


_SHELLS = ("bash", "sh", "zsh")
# the docker CLI run as a command (not "docker daemon not reachable" in a message): only a worker with Docker
# can take the job, and only the db class is placed on one
_DOCKER_CALL_RE = re.compile(r"(^|[\s;&|(!])docker\s+(compose|ps|run|exec|start|create|build|pull|info|inspect|rm|stop"
                             r"|kill|logs|cp|version|network|volume|images?)($|[\s;&|)])")
_DB_TEST_FILE_IN_TEXT_RE = re.compile(r"\.db\.(test|spec)\.[cm]?[jt]sx?\b")


def wrapper_needs_db(argv, cwd):
    """`bash some-checks.sh` hides a test:db run inside the file, so the command line alone sends it to a
    worker without Docker (12-24: airm2, then minim4 failed "docker daemon not reachable" mid-job). Read the
    script the shell runs (relative to cwd, first 256 KB) and apply the same db markers to its text; a line
    of it that runs docker itself counts too (12-25: a push gate's smoke script, `docker ps`, on airm2)."""
    if cwd is None or len(argv) < 2 or os.path.basename(argv[0]) not in _SHELLS:
        return False
    path = next((a for a in argv[1:] if not a.startswith("-")), None)
    if path is None or not path.endswith(".sh"):
        return False
    try:
        with open(os.path.join(cwd, path), errors="replace") as f:
            text = f.read(262144)
    except OSError:
        return False
    return any(_DB_RE.search(line) or _DB_TEST_FILE_IN_TEXT_RE.search(line)
               or (not line.lstrip().startswith("#") and _DOCKER_CALL_RE.search(line)) for line in text.splitlines())


def script_big_heap(s, cwd):
    """Does a package.json script this command runs ask for a 4-digit-MB heap, or run a big check? Neither
    shows in the command itself. Looked up in cwd's package and in every directory the command names (cd / --prefix)."""
    if cwd is None:
        return False
    dirs = [cwd] + [os.path.join(cwd, d) for d in _CD_RE.findall(s) + _PREFIX_RE.findall(s)]
    return any(_BIGHEAP_RE.search(b) or _BIG_CHECK_RE.search(b) for b in package_script_bodies(s, dirs))


def package_script_bodies(s, dirs):
    """The package.json script texts behind every `npm run <name>` in the command, looked up from dirs."""
    names = [n for _, n in _RUN_SCRIPT_RE.findall(s) if not n.endswith(":self-test")]
    bodies = []
    for pkg in {_pkg_dir(d) for d in dirs if os.path.isdir(d)} - {None}:
        try:
            with open(os.path.join(pkg, "package.json")) as f:
                scripts = json.load(f).get("scripts") or {}
            bodies += [str(scripts.get(n, "")) for n in names]
        except (OSError, ValueError, AttributeError):
            continue
    return bodies


_DB_TEST_FILE_RE = re.compile(r"\.db\.(test|spec)\.[cm]?[jt]sx?$")
_SETUP_DB_READ_RE = re.compile(r"process\.env(\.|\[\s*['\"])(TEST_)?DATABASE_URL\b")
_SKIP_DIRS = {"node_modules", ".git", "dist", "build", "coverage", ".next"}


def _pkg_dir(cwd):
    d = os.path.abspath(cwd)
    while True:
        if os.path.isfile(os.path.join(d, "package.json")):
            return d
        up = os.path.dirname(d)
        if up == d:
            return None
        d = up


def needs_db(argv, cwd):
    """Does this vitest/jest run need a test database? (2026-11-11: a sharded `npx vitest run` in a
    server package went to workers with no DB; ~2,500 of 2,868 failures were "DATABASE_URL not
    found", reported as test failures.) The same db markers the argv rule (_DB_RE) uses, applied to
    the suite instead of the command line:
      - a named *.db.test.* / *.db.spec.* file;
      - a run that is not just named files (whole suite, dirs, globs) in a package that has a
        test:db-style script (the repo's own db marker), whose test setup files read
        process.env.DATABASE_URL, or with a *.db.test.* file under the dirs it runs.
    Named non-db files run anywhere; if one needed a DB after all, the run's missing-DB output is
    reported as infra (rd_run), never as a test failure."""
    if cwd is None:
        return False
    if not _SUITE_RE.search(" ".join(argv)):
        script = _npm_script(argv, cwd)       # `npm test` / `npm run test:unit` -> its vitest line
        return needs_db(script, cwd) if script else False
    i = next((k for k, a in enumerate(argv) if os.path.basename(a) in ("vitest", "jest")), None)
    if i is None:
        return False
    rest = argv[i + 1:]
    rest = rest[1:] if rest[:1] == ["run"] else rest
    filters, k = [], 0
    while k < len(rest):
        a = rest[k]
        k += 1
        if a.startswith("-"):
            if a in VITEST_VALUE_FLAGS and k < len(rest):
                k += 1
            continue
        filters.append(a)
    if any(_DB_TEST_FILE_RE.search(f) for f in filters):
        return True
    if filters and all(os.path.isfile(os.path.join(cwd, f)) for f in filters):
        return False
    pkg = _pkg_dir(cwd)
    if pkg is None:
        return False
    try:
        with open(os.path.join(pkg, "package.json")) as f:
            scripts = (json.load(f) or {}).get("scripts") or {}
    except (OSError, ValueError, AttributeError):
        scripts = {}
    if isinstance(scripts, dict) and any(_DB_RE.search(str(n)) for n in scripts):
        return True
    if _setup_reads_db(pkg):
        return True
    roots = [os.path.join(cwd, f) for f in filters if os.path.isdir(os.path.join(cwd, f))] or \
        ([pkg] if not filters else [])
    seen = 0
    for root in roots:
        for d, dirs, files in os.walk(root):
            dirs[:] = [x for x in dirs if x not in _SKIP_DIRS]
            seen += len(files)
            if any(_DB_TEST_FILE_RE.search(f) for f in files):
                return True
            if seen > 20000:          # a huge tree: stop looking (the output backstop still holds)
                return False
    return False


def _npm_script(argv, cwd):
    """`npm test [-- args]` / `npm run <name> [-- args]` -> the script's argv + args when it is one
    plain vitest/jest command (no && chains), else None."""
    if len(argv) < 2 or os.path.basename(argv[0]) != "npm":
        return None
    if argv[1] in ("test", "t"):
        name, rest = "test", argv[2:]
    elif argv[1] in ("run", "run-script") and len(argv) >= 3:
        name, rest = argv[2], argv[3:]
    else:
        return None
    pkg = _pkg_dir(cwd)
    try:
        with open(os.path.join(pkg, "package.json")) as f:
            text = ((json.load(f) or {}).get("scripts") or {}).get(name)
        words = shlex.split(text) if isinstance(text, str) and not re.search(r"&&|\|\||;|\|", text) else []
    except (OSError, ValueError, AttributeError, TypeError):
        return None
    words = [w for w in words if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w)]   # VAR=x prefixes
    if not words or not _SUITE_RE.search(" ".join(words)):
        return None
    return words + [a for a in rest if a != "--"]


def _setup_reads_db(pkg):
    """The package's vitest setupFiles (string literals in vitest.config.*) read DATABASE_URL in code."""
    for n in ("vitest.config.ts", "vitest.config.mts", "vitest.config.js", "vitest.config.mjs"):
        try:
            with open(os.path.join(pkg, n), errors="replace") as f:
                text = f.read(200000)
        except OSError:
            continue
        m = re.search(r"setupFiles\s*:\s*(\[[^\]]*\]|['\"][^'\"]+['\"])", text)
        for rel in re.findall(r"['\"]([^'\"]+)['\"]", m.group(1)) if m else []:
            try:
                with open(os.path.join(pkg, rel), errors="replace") as f:
                    code = [ln for ln in f.read(400000).splitlines() if not ln.lstrip().startswith(("//", "*", "/*"))]
            except OSError:
                continue
            if any(_SETUP_DB_READ_RE.search(ln) for ln in code):
                return True
        return False
    return False


_CPU_NOTE_RE = re.compile(r" \[cpu_share=[^\]]*\]$")


def run_sig(argv):
    """The argv as the runner's runs.log writes it (rr_runner.pl redact_argv: env-looking values
    redacted, control chars -> space, cut at 120 chars + "..."), so a job can be matched to earlier
    runs of the SAME command in the workers' history, not just of its class."""
    out, val = [], False
    for a in argv:
        if val:
            out.append("<redacted>")
            val = False
        elif a in ("-e", "--env"):
            out.append(a)
            val = True
        elif re.match(r"^(--env=|-e)(?=.*=)", a, re.S):
            out.append(re.match(r"^(--env=|-e)", a).group(1) + "<redacted>")
        elif re.match(r"^(-*[A-Za-z_][A-Za-z0-9_-]*=)", a):
            out.append(re.match(r"^(-*[A-Za-z_][A-Za-z0-9_-]*=)", a).group(1) + "<redacted>")
        else:
            out.append(a)
    s = re.sub(r"[\x00-\x1f\x7f]", " ", " ".join(out))
    return s[:120] + "..." if len(s) > 120 else s


def is_build(argv):
    return bool(BUILD_RE.search(" ".join(argv)))


_BUNDLE_SETUP_RE = re.compile(r"^(cd|set|export|echo|:)(\s|$)|^\w+=\S*$")


def build_in_bundle(argv):
    """A shell line that builds and also runs other steps (tests, type-checks): the steps are the job, not the build."""
    if len(argv) < 3 or os.path.basename(argv[0]) not in _SHELLS or not is_build(argv):
        return False
    steps = (p.strip(" \t(){}") for p in re.split(r"&&|\|\||[;\n]", argv[-1]))
    return any(p and not _BUNDLE_SETUP_RE.match(p) and not BUILD_RE.search(p) for p in steps)


def build_pkg_dir(relcwd, argv):
    """Repo-relative package dir a `npm run build` argv builds (relcwd + --prefix), or None."""
    d = relcwd
    for i, a in enumerate(argv):
        val = argv[i + 1] if a == "--prefix" and i + 1 < len(argv) else \
            a[len("--prefix="):] if a.startswith("--prefix=") else None
        if val:
            d = os.path.normpath(os.path.join(relcwd or ".", val)).replace(os.sep, "/")
    d = "" if d in (".", "") else d
    return None if d.startswith("../") or d == ".." or d.startswith("/") else d


def outputs_for(cfg, slug, pkg_dir):
    """rr_outputs lookup -> repo-relative output paths for a build in pkg_dir, or []. The repo key
    is the full rrun slug (<name>.<hash8>) or just <name>."""
    table = cfg.get("rr_outputs")
    table = table if isinstance(table, dict) else DEFAULT_OUTPUTS
    name = slug.rsplit(".", 1)[0] if "." in slug else slug
    per = table.get(slug) if isinstance(table.get(slug), dict) else table.get(name)
    if not isinstance(per, dict) or pkg_dir is None:
        return []
    outs = per.get(pkg_dir) or []
    res = []
    for o in outs if isinstance(outs, list) else []:
        p = os.path.normpath(os.path.join(pkg_dir, o)).replace(os.sep, "/") if pkg_dir else os.path.normpath(o)
        if p and not p.startswith(("../", "/")) and p not in (".", "..") and ".git" not in p.split("/"):
            res.append(p)
    return res


# ---------------------------------------------------------------------------- fleet

def _f(entry, key, default=None):
    v = entry.get(key) if isinstance(entry, dict) else getattr(entry, key, None)
    return default if v is None else v


def load_workers(cfg, skipped=None):
    """-> enabled worker entries from fleet.json, or None (no fleet: single-host rrun as before). This
    machine's own worker (is_self) is in it, marked "_self": <level>, only while its share switch is on
    here (self_share); else it is left out, and (entry, why) goes to `skipped` when a list is given."""
    path = cfg.get("fleet_path") or getattr(rd_common, "FLEET_PATH", None)
    if not path or not os.path.exists(path):
        return None                 # no registry here (yet): the configured host, as before
    try:
        import rd_fleet
    except ImportError:
        return None
    try:
        fleet = rd_fleet.load(cfg)
        ws, level = [], None
        for w in rd_fleet.workers(fleet):
            if is_self(w):
                level = level or self_share()
                if level not in SELF_SHARE_ON:
                    if skipped is not None:
                        skipped.append((w, self_skip_why(level)))
                    continue
                w = dict(w, _self=level)      # this Mac's own worker, sharing on: a candidate like any
            ws.append(w)
    except Exception as e:          # an unusable fleet.json must never stop a run: say so, use cfg host
        note("fleet.json unusable (%s) - using %s" % (str(e).strip()[:200], cfg.get("host")))
        return None
    if os.path.realpath(path) == os.path.realpath(getattr(rd_common, "FLEET_PATH", "") or "/nonexistent") \
            and installed_here():
        ensure_ssh_blocks(fleet, ws, cfg)   # only the real registry may rewrite the real ssh blocks
    return ws or None


def is_self(entry):
    """True when a fleet worker is this machine itself: its ip is one of this machine's own addresses (a UDP
    bind to it succeeds; nothing is sent). An agent on a Mac that is also a worker (the Air, Nick's MacBook
    Pro) sends its own jobs there only while the owner's share switch is on (load_workers / self_share):
    then over ssh into the `rd` account like any worker, under the same share caps; else they run on the
    other workers, or locally as on any agent Mac. RR_SELF_IPS (comma list) replaces the check (tests)."""
    ip = str(_f(entry, "ip", "") or "")
    if not ip:
        return False
    env = os.environ.get("RR_SELF_IPS")
    if env is not None:
        return ip in [x.strip() for x in env.split(",")]
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    except OSError:
        return False
    try:
        s.bind((ip, 0))
        return True
    except OSError:
        return False
    finally:
        s.close()


# the share levels on which this Mac's own worker takes this Mac's own jobs (share_spec: "max" = no share
# file, which on a Mac worker means the switch was never set: left out, like off)
SELF_SHARE_ON = ("low", "medium", "high", "custom")
SELF_SHARE_FILE = "/Users/Shared/rdocker/share"


def self_share():
    """-> this Mac's share level word, read here with the runner's own rules (rr_runner.pl share-spec block:
    share_read + share_spec on the share file; RR_SHARE_FILE overrides, as for the runner): off / low /
    medium / high / custom, "max" when there is no file, "unreadable" when it cannot be judged. Read on
    every plan (the switch is live), only when a fleet worker is this machine."""
    spec = share_spec_pl()
    if not spec:
        return "unreadable"
    pl = ("use strict; use warnings; use Fcntl qw(O_RDONLY O_NOFOLLOW O_NONBLOCK);\n" + spec +
          'print share_spec(share_read($ARGV[0]))->{level}, "\\n";\n')
    try:
        p = subprocess.run(["perl", "-e", pl, os.environ.get("RR_SHARE_FILE") or SELF_SHARE_FILE],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return "unreadable"
    out = p.stdout.decode(errors="replace").strip()
    return out if p.returncode == 0 and re.match(r"^[a-z]+$", out) else "unreadable"


def self_skip_why(level):
    """Why this machine's own worker is not in its plan (`rrun --where`)."""
    return "this Mac's own worker: sharing %s here, so its own jobs go to the pool" % (
        "is not set (no share file)" if level == "max" else "could not be read" if level == "unreadable"
        else "is off (or its file is not a small regular file)")


def is_own(h):
    """True for this machine's own worker, in the plan because its share switch is on (load_workers)."""
    return bool(_f(h.entry, "_self", None))


def installed_here():
    """True when this rdocker is the one installed for this user (~/.local/bin/rrun resolves into it).
    A stage or scratch copy carries its own fleet.json, which is "the registry" from inside the copy:
    it must never rewrite the real ~/.ssh/config.d/rdocker (2026-11-14: a scratch fleet of unreachable
    test hosts replaced every worker's Host block, twice; real rruns self-healed it within seconds)."""
    link = os.path.join(rd_common.BIN_DIR, "rrun")
    return os.path.lexists(link) and \
        os.path.dirname(os.path.realpath(link)) == os.path.realpath(rd_common.HERE)


def ensure_ssh_blocks(fleet, ws, cfg, path=None):
    """Self-heal deploy order: a Mac that pulled a new fleet.json but never ran `sync-fleet` has no
    `Host <alias>` for some worker, and every probe would fail -> silent local runs. Rewrite the
    blocks once when any worker alias is missing. Never raises."""
    path = path or getattr(rd_common, "FLEET_SSH_PATH", None)
    if not path:
        return False
    try:
        with open(path) as f:
            have = set(l.split()[1] for l in f if l.startswith("Host ") and len(l.split()) > 1)
    except OSError:
        have = set()
    want = [_f(e, "alias") for e in ws if _f(e, "alias") and _f(e, "ip")]
    if all(a in have for a in want):
        return False
    try:
        import rd_fleet
        changed = rd_fleet.ssh_blocks(fleet, None, path)
        if changed:
            note("ssh blocks refreshed from fleet.json (missing: %s)" % ", ".join(a for a in want if a not in have))
        return changed
    except Exception as e:
        note("could not refresh ssh blocks (%s) - run `rdocker sync-fleet`" % str(e).strip()[:200])
        return False


class Host:
    """One place to run: name (route.log target), cfg (host + slots for rd_run), fleet entry."""

    def __init__(self, name, cfg, entry=None):
        self.name, self.cfg, self.entry = name, cfg, entry
        self.probe, self.state = None, "-"
        self.eta = self.run_s = self.setup_s = self.setup_state = self.queue_s = self.eff = None   # set by score()
        self.lane = 0                          # the process lane this job's next run here takes (plan(lanes))
        self.run_hi = self.rank_s = None       # pessimistic run; the run the eta ranks on
        self.ahead = 0                         # runs already waiting for a slot there (probe "waiting")
        self.free = None                       # score(): open slots of the job's kind not held or waited for
        self.slow = None                       # slow_why(): over its max_cost_s (a ranking penalty)
        self.guess = None                     # history_guess: (seconds here, base seconds)
        self.pred_s = self.src = None          # Model.predict: evidence run seconds + where they came from
        self.risk_s, self.p_infra = 0.0, None  # add_risk
        self.overloaded = False                                                  # set by score()
        self.down_memo = None                  # probe_all: its fresh down memo (it was not probed)

    @property
    def speed(self):
        p = self.probe or {}
        try:
            return float(p.get("speed")) if p.get("speed") not in (None, "") else float(_f(self.entry, "speed", 1.0))
        except (TypeError, ValueError):
            return 1.0


def optional(h):
    """True for a worker whose fleet entry says "optional": true (a nice addition, often away): nothing
    warns about it when it is down."""
    return _f(h.entry, "optional", False) is True


def takes_shards(h):
    """False for a worker whose fleet entry says "shards": false (whole jobs only)."""
    return _f(h.entry, "shards", True) is not False


def host_for(cfg, entry):
    """Fleet entry -> Host whose cfg points rd_run at the worker (its ssh alias and slot count)."""
    alias = _f(entry, "alias") or _f(entry, "name")
    hc = dict(cfg, host=alias)
    ms = _f(entry, "max_slots")
    if isinstance(ms, int) and ms >= 1:
        hc["rr_slots"] = ms
        hc["rr_slots_base"] = max(1, min(int(cfg.get("rr_slots_base", ms)), ms))
    if _f(entry, "os") == "mac":     # its load is a live CPU sample (mac_load1), so no minute of lag to wait out
        hc["rr_spare_gap_s"] = min(_num(cfg.get("rr_spare_gap_s"), SPARE_GAP_S), MAC_SPARE_GAP_S)
    return Host(_f(entry, "name") or alias, hc, entry)


# ---------------------------------------------------------------------------- dev push priority
# A dev push's jobs (job["priority"], rd_run under_safe_push) get the next freed slot (rr_runner.pl push_yield)
# and prefer fleet.json's push_hosts, whatever their rank (a max_cost_s overflow machine too).
PUSH_PREF_QUEUE_S = 300.0    # the longest expected wait a push job accepts to run on a push host


def push_hosts(cfg):
    """fleet.json "push_hosts": the workers a push's jobs prefer, best first."""
    try:
        import rd_fleet
    except ImportError:
        return []
    return rd_fleet.push_hosts(cfg)


def push_first(cfg, order):
    """`order` with the push hosts that can start this job soon in front, in their fleet.json order; one that
    is down, off, drained or held up by a long queue keeps its ranked place."""
    first = [h for name in push_hosts(cfg) for h in order
             if h.name == name and h.state in ("free", "busy") and h.eta is not None
             and (h.queue_s or 0.0) <= PUSH_PREF_QUEUE_S]
    return first + [h for h in order if h not in first]


# ---------------------------------------------------------------------------- probe

def _runner_pl(pattern):
    """The first match of `pattern` in rr_runner.pl (beside this file), comment lines dropped; None when
    the file or the match is missing: importing rd_pool must never fail on it (the docker daemon imports
    it too)."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "rr_runner.pl")) as f:
            m = re.search(pattern, f.read(), re.S | re.M)
    except OSError:
        return None
    return re.sub(r"(?m)^\s*#.*\n", "", m.group(0)) if m else None


def share_spec_pl():
    """The share-spec block of rr_runner.pl (format, presets, caps, memory guard): the probe applies
    exactly the runner's rules, from the one copy the runner ships with every run. None when missing:
    probe_one then answers why instead of probing."""
    return _runner_pl(r"^# >>> share-spec.*?^# <<< share-spec\n")


def browsers_open_pl():
    """rr_runner.pl's browsers_open to heavy_beside_browsers: the probe judges browser work as the runner does."""
    return _runner_pl(r"^sub browsers_open \{.*?^sub heavy_beside_browsers \{.*?^\}\n") \
        or "sub browsers_open { 0 }\nsub browser_first { 0 }\nsub browser_waits { 0 }\nsub wait_key { undef }\nsub heavy_beside_browsers { $_[0] }\n"


def mac_load_pl():
    """rr_runner.pl's own `sub mac_load1` (a Mac's load as its busy cores), for the probe."""
    return _runner_pl(r"^my @mac_load;\nsub mac_load1 \{.*?^\}\n") or 'sub mac_load1 { (sysctl_n("vm.loadavg") =~ /([\\d.]+)/)[0] }\n'


def node_dir_pl():
    """rr_runner.pl's own `sub node_dir` (which node a run uses: RR_NODE, own mise, else brew's), for
    the probe's full deps stamp. Missing: a stand-in that turns the exact setup state off (NODE_DIR_OK 0)."""
    sub = _runner_pl(r"^sub node_dir \{.*?^\}\n")
    sub = sub and re.sub(r"(?m)^\s*print STDERR .*\n", "", sub)     # the probe prints only its JSON line
    return ("use constant NODE_DIR_OK => 1;\n" + sub) if sub else "use constant NODE_DIR_OK => 0;\nsub node_dir { undef }\n"


def pnpm_default():
    """rr_runner.pl PNPM_DEFAULT: the pnpm version a repo without a packageManager field installs with
    (None when it cannot be read: deps_shas then sends no pnpm stamp parts)."""
    m = re.search(r"PNPM_DEFAULT => '([^']+)'", _runner_pl(r"^use constant \{[^\n]*PNPM_DEFAULT[^\n]*\n") or "")
    return m.group(1) if m else None


# Read-only snapshot of a worker, one JSON line. stdin: {"slots", "heavy_slots", "mem_gb", "need_gb", "slug",
# "deps": [[rel, sha, tool, ...], ...] (deps_shas), "wt": [mirror id per process lane], "env": {RR_NODE}}.
# RR_ROOT / RR_PATH / RR_PROC (with RR_TEST=1) / RR_SYS / RR_SYSCTL_* / RR_USED_MB: same overrides as the
# runner (tests).
PROBE = r'''
use strict; use warnings; use JSON::PP; use POSIX (); use Fcntl qw(:flock O_RDONLY O_RDWR O_NOFOLLOW O_NONBLOCK);
my $R = $ENV{RR_ROOT} || "$ENV{HOME}/rr";
sub test_env { ($ENV{RR_TEST} // "") eq "1" ? $ENV{$_[0]} : undef }    # RR_PROC: tests only (the runner's rule)
my $q = eval { local $/; JSON::PP->new->decode(<STDIN> // "{}") } || {};
# every file the probe reads (~/rr is writable by tested code; /proc, /sys): the share-spec small_read - never
# a symlink, a FIFO or a device, at most 1 MB ("" otherwise), so no planted file can hang the probe
sub slurp { (small_read($_[0], 1 << 20))[0] }
''' + (share_spec_pl() or "@NO-SHARE-SPEC@") + mac_load_pl() + browsers_open_pl() + r'''
my %o = (os => ($ENV{RR_OS} || $^O));
if ($o{os} eq "linux") {
    my $p = test_env("RR_PROC") // "/proc";
    my $mi = slurp("$p/meminfo");
    my ($av) = $mi =~ /^MemAvailable:\s*(\d+)/m; my ($t) = $mi =~ /^MemTotal:\s*(\d+)/m;
    if ($t && defined $av) { $o{mem_free_pct} = int($av * 100 / $t); $o{mem_avail_mb} = int($av / 1024) }
    ($o{load1}) = slurp("$p/loadavg") =~ /^([\d.]+)/;
    $o{ncpu} = () = slurp("$p/cpuinfo") =~ /^processor\s*:/mg;
    my $max;
    for (glob(($ENV{RR_SYS} // "/sys") . "/class/thermal/thermal_zone*/temp")) {
        my ($v) = slurp($_) =~ /^(\d+)/; $max = $v if defined $v && (!defined $max || $v > $max) }
    $o{temp} = $max / 1000 if defined $max;
} else {
    my ($lvl) = sysctl_n("kern.memorystatus_level") =~ /^(\d+)/; my ($tot) = sysctl_n("hw.memsize") =~ /^(\d+)/;
    if (defined $lvl && $tot) { $o{mem_free_pct} = $lvl + 0; $o{mem_avail_mb} = int($tot / 1048576 * $lvl / 100) }
    $o{load1} = mac_load1(); $o{load1} += 0 if defined $o{load1}; ($o{ncpu}) = sysctl_n("hw.ncpu") =~ /^(\d+)/;
}
# x86: the CPU's x86-64 level (1-4) from its feature flags; none on ARM (rd_pool.no_newer_cpu)
{
    my $fl = $o{os} eq "linux" ? (slurp((test_env("RR_PROC") // "/proc") . "/cpuinfo") =~ /^flags\s*:([^\n]*)/m)[0]
           : lc(join " ", map { sysctl_n("machdep.cpu.$_") } qw(features extfeatures leaf7_features));
    my %mac = ("sse4.1" => "sse4_1", "sse4.2" => "sse4_2", "avx1.0" => "avx", sse3 => "pni", lahf => "lahf_lm",
               lzcnt => "abm");
    my $f = " " . join(" ", map { $mac{$_} // $_ } split ' ', $fl // "") . " ";
    my $has = sub { !grep { index($f, " $_ ") < 0 } @_ };
    if ($has->(qw(sse2))) {
        $o{x86} = 1;
        $o{x86} = 2 if $has->(qw(cx16 pni ssse3 sse4_1 sse4_2 lahf_lm popcnt));
        $o{x86} = 3 if $o{x86} == 2 && $has->(qw(avx avx2 bmi1 bmi2 fma movbe abm f16c));
        $o{x86} = 4 if $o{x86} == 3 && $has->(qw(avx512f avx512bw avx512cd avx512dq avx512vl));
    }
}
sub busy { my ($f) = @_; my $h; sysopen($h, $f, O_RDONLY | O_NOFOLLOW | O_NONBLOCK) && -f $h or return 0;
    return 0 if flock($h, LOCK_SH | LOCK_NB); 1 }
# the owner's share switch (rr_runner.pl's share-spec block, spliced in above): the level word (max = no
# file), its cpu % and RAM cap, and the memory guard. mem_room_mb: what a new job may still use here (the
# RAM cap minus what this user's processes use, and free memory over the guard's floor); paused: the
# guard refuses every new job now (macOS memory pressure is up).
my $shf = $ENV{RR_SHARE_FILE} || ($o{os} eq "darwin" ? "/Users/Shared/rdocker/share" : "$R/share");
my $shs = share_spec(share_read($shf));
my $share = $shs->{level};
$o{share} = $share;
my $tot_mb;
# unrounded MB from the raw KB / bytes (the runner's mem_total_mb: ram_heavy_cap rounds)
if ($o{os} eq "linux") { my ($t) = slurp((test_env("RR_PROC") // "/proc") . "/meminfo") =~ /^MemTotal:\s*(\d+)/m; $tot_mb = $t / 1024 if $t }
else { my ($t) = sysctl_n("hw.memsize") =~ /^(\d+)/; $tot_mb = $t / 1048576 if $t }
$o{mem_total_mb} = $tot_mb if $tot_mb;    # the live total RAM: eligibility judges need_gb on it (fleet mem_gb = fallback)
my $hs = ($q->{heavy_slots} // "") =~ /^(\d+)$/ ? $1 : undef;
# the job need_gb and the fleet mem_gb (rd_pool.heavy_fields): the heavy cap the runner will apply to this job
my ($qneed, $qmem) = map { ($q->{$_} // "") =~ /^(\d+(?:\.\d+)?)$/ ? $1 : undef } qw(need_gb mem_gb);
my $caps = share_caps($shs, ($q->{slots} // 1) =~ /^(\d+)$/ ? $1 : 1, $hs, $o{ncpu}, $tot_mb, $qneed, $qmem);
if ($share ne "off") {
    $o{share_cpu} = $shs->{cpu} + 0;
    $o{ram_cap_mb} = $caps->{ram_mb} if defined $caps->{ram_mb};
    my @room;
    if (defined $caps->{ram_mb}) { my $u = share_used_mb(); push @room, $caps->{ram_mb} - $u if defined $u }
    if ($o{os} ne "linux" && defined $o{mem_avail_mb} && $tot_mb) { push @room, $o{mem_avail_mb} - share_floor_mb($tot_mb) }
    if (@room) { my ($m) = sort { $a <=> $b } @room; $o{mem_room_mb} = $m > 0 ? $m : 0 }
    $o{paused} = "pressure" if share_guard($o{os}, 0) eq "pressure";
}
my $n = $caps->{slots};
my $cap = slots_cap_read("$R/slots.cap");    # (the share-spec block: the runner's rule, fail closed)
$n = $cap if defined $cap && $cap < $n;
$o{slots_cap} = $n; $o{slots_busy} = 0; my (@ages, @held);
# the occupancy and the spare growth stamp are read under a SHARED slots/.spare_lock (the runner counts, takes
# a spare slot and stamps under it exclusive), so a spare admission never lands between the two; never waited
# for: busy = a spare admission right now -> no refill budget (age 0, busy 0: the base slots only). No lock
# file = no spare admission under a gap yet = no stamp.
my ($spl, $spl_busy);
if (sysopen($spl, "$R/slots/.spare_lock", O_RDONLY | O_NOFOLLOW | O_NONBLOCK) && -f $spl) { $spl_busy = !flock($spl, LOCK_SH | LOCK_NB) }
else { undef $spl }
for my $i (0 .. $n - 1) {
    next unless busy("$R/slots/$i");
    $o{slots_busy}++;
    # how long each holder has run (<i>.who = "<slug> <epoch> <pid> <wt12>"): rd_pool's queue wait
    my (undef, $t) = split ' ', slurp("$R/slots/$i.who");
    my $age = defined $t && $t =~ /^\d+$/ && $t <= time ? time - $t : undef;
    push @ages, $age if defined $age;
    # held: [slot, age|null] per held slot - the runner tries only slots below its open count (base/spare)
    push @held, [$i + 0, $age];
}
$o{ages} = \@ages; $o{held} = \@held;
# the spare-slot growth stamp (rr_runner.pl spare_gate): its age and the busy count it allows refills up to
if ($spl && $spl_busy) { ($o{spare_age_s}, $o{spare_busy}) = (0, 0) }
elsif ($spl) { my @sp = spare_stamp("$R/slots/.spare_last"); ($o{spare_age_s}, $o{spare_busy}) = @sp if @sp }
close $spl if $spl;
# who runs what (<i>.own = tab-separated id= name= client= start= pid= label= timeout_s= cmd=, written by the runner
# beside <i>.who): only for a held slot whose .who names the same pid (never a leftover's)
my @jobs;
for my $f (glob("$R/slots/*.own")) {
    my ($i) = $f =~ m{/(\d+)\.own$} or next;
    next if -l $f || !busy("$R/slots/$i");
    my %j = map { /^([a-z]+)=(.*)$/ ? ($1 => $2) : () } split /\t/, ((slurp($f) =~ /^([^\n]*)/)[0] // "");
    my ($wslug, undef, $wpid) = split ' ', slurp("$R/slots/$i.who");
    next unless defined $j{pid} && defined $wpid && $j{pid} eq $wpid;
    $j{slot} = $i + 0;
    $j{repo} = $wslug if defined $wslug && $wslug ne "";
    $j{start} = ($j{start} // "") =~ /^\d+$/ ? $j{start} + 0 : undef;
    push @jobs, \%j;
}
$o{jobs} = \@jobs;
# runs waiting for a slot here (the runner's wait/<pid>, a live pid only): the queue a new job joins
my ($nw, $nb, @wk) = (0, 0);
if (!-l "$R/wait" && opendir(my $wd, "$R/wait")) {
    for (readdir $wd) { next unless /^(\d+)$/ && (kill(0, $1) || $!{EPERM}); $nw++; $nb += browser_waits("$R/wait/$_");
        my $k = wait_key("$R/wait/$_", 1); push @wk, $k - 0.3 * time if defined $k }
}
$o{wait_scores} = \@wk;    # expected seconds - 0.3 x waited: a new job there starts at its own expected seconds
$o{waiting} = $nw;
$o{browser_ahead} = browser_first($R, ($q->{slots} // 1) =~ /^(\d+)$/ ? $1 : 1, \&busy) ? $nb : $nw;    # those a new browser job waits for
$o{browsers_open} = browsers_open(test_env('RR_BROWSER_RUN'));
# heavy_cap: the heavy slots the runner hands out (share_caps: fleet heavy_slots lowered to what the live RAM
# holds, ram_heavy_cap, then the share level, then one less beside an open browser); heavy_ram_cap: the RAM step alone (eligibility says which one bit)
if (defined $hs) {
    my $hc = heavy_beside_browsers($caps->{heavy}, $o{browsers_open});
    $o{heavy_ram_cap} = ram_heavy_cap($hs, $tot_mb, $qneed, $qmem);
    $o{heavy_cap} = $hc; $o{heavy_busy} = 0; $o{heavy_busy} += busy("$R/slots/heavy-$_") for 0 .. $hc - 1 }
# Mac worker, share off, no slot held at all: stop its Colima in the background (rr_runner.pl's
# colima_stop_if_off does the same at job end). Never on Linux, never without colima installed.
my ($col) = $ENV{RR_COLIMA} || grep { -x } "/opt/homebrew/bin/colima", "$R/tools-docker/bin/colima";
my $mark = "$R/state/colima.started";
if ($share eq "off" && $o{os} ne "linux" && $col && -x $col
        && ((-f $mark && !-l $mark) || -S ($ENV{RR_COLIMA_SOCK} || "$ENV{HOME}/.colima/default/docker.sock"))
        && !grep { busy($_) } grep { !/\.who$/ } glob("$R/slots/*")) {
    my $L = "$R/colima.lock";
    rmdir $L if -d $L && time - (stat $L)[9] > 900;
    if (mkdir $L) {
        my $pid = fork;
        if (!defined $pid) { rmdir $L }
        elsif (!$pid) {
            eval {
                POSIX::setsid(); $SIG{$_} = "IGNORE" for qw(HUP INT TERM);
                open STDIN, "<", "/dev/null"; mkdir "$R/log", 0700;
                open(STDOUT, ">>", "$R/log/colima.log") or open(STDOUT, ">", "/dev/null");
                open STDERR, ">&", \*STDOUT;
                $ENV{PATH} = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin";
                system($col, "stop"); unlink $mark;
            };
            rmdir $L; POSIX::_exit(0);
        }
        $o{docker} = "stopping" if $pid;
    }
}
my ($sp) = -l "$R/speed" ? () : slurp("$R/speed") =~ /^\s*(\d+(?:\.\d+)?)\s*$/;
$o{speed} = $sp + 0 if defined $sp;
my $slug = $q->{slug} // ""; $slug = "" unless $slug =~ /^(?!\.)[A-Za-z0-9._-]+$/;
$o{warm_git} = $slug ne "" && -d "$R/git/$slug.git" ? 1 : 0;
my @deps = grep { ref eq "ARRAY" && ($_->[1] // "") =~ /^[0-9a-f]{64}$/ && ($_->[0] // "") !~ m{(^|/)\.\.(/|$)} && !ref $_->[0] } @{ $q->{deps} || [] };
# the deps dir as UTF-8 bytes, as the runner holds it (to_bytes): file paths and the store key need bytes
@deps = map { my @c = @$_; utf8::encode($c[0]); \@c } @deps;
my @stamps = map { slurp($_) } glob("$R/deps/*/node_modules/.rr-deps-stamp");
my $warm = 1;
for my $d (@deps) {
    my ($rel, $sha) = @$d; my $sub = $rel eq "" ? "" : "/$rel";
    my @mine = $slug eq "" ? () : map { slurp($_) } glob("$R/w{,2}/$slug-*$sub/node_modules/.rr-deps-stamp");
    $warm = 0 unless grep { index($_, "$sha ") == 0 } @stamps, @mine;
}
$o{warm_deps} = $warm;
# The setup this job meets on each of its mirrors (q.wt: the runner's mirror ids, process lanes 0, 1, ... -
# w2/<repo_slug>-<id>), decided by rr_runner.pl's own rule (deps(), store_clone(), pnpm_deps()) on its FULL
# deps stamp - lockfile digest, then the worker's raw `node -v` on the run's PATH (node_dir) and the install
# args - so a stamp left by another Node version or another install is not "there":
#   npm   ready: the mirror's stamp is this stamp; clone: the store entry deps/<deps_key> holds it, spare: with a
#         ready copy beside it (rr_runner.pl claim_ready: a rename instead of a copy); else cold
#   pnpm  ready: the mirror's stamp is this stamp; else cold (an install: pnpm has no store clone)
# A mirror is what its slowest deps dir is (cold, clone, spare, ready). -> setup_lanes [state per q.wt id],
# setup_fresh (a mirror holding none of them), and warm_deps / warm_wt become lane 0's (not cold / ready).
# Asked only with q.wt and every q.deps entry carrying its tool (rd_pool.deps_shas); without them, or with
# `node -v` not answering in 1.5 s: none of these - warm_deps / warm_wt stay the digest-prefix guesses.
my @wts = grep { defined && !ref && /^[0-9a-f]{12}$/ } @{ ref $q->{wt} eq "ARRAY" ? $q->{wt} : [] };
my @full = grep { ($_->[2] // "") eq "npm"
                  || (($_->[2] // "") eq "pnpm" && ($_->[3] // "") =~ /^[0-9a-f]{64}$/
                      && ($_->[4] // "") =~ /^\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?$/) } @deps;
my %h = (env => { ref $q->{env} eq "HASH" && defined $q->{env}{RR_NODE} && !ref $q->{env}{RR_NODE}
                  ? (RR_NODE => $q->{env}{RR_NODE}) : () });
''' + node_dir_pl() + r'''
sub node_v {    # rr_runner.pl node_version(): raw `node -v` on the run's PATH ("" when it fails); undef = no answer
    # one child in its own process group resolves the node (node_dir: maybe mise) and execs `node -v`; the
    # deadline holds until it has exited, then the whole group is killed and reaped
    my $pid = open(my $ph, '-|') // return undef;
    if (!$pid) {
        setpgrp(0, 0);
        open STDERR, '>', '/dev/null'; open STDIN, '<', '/dev/null';
        $ENV{PATH} = $ENV{RR_PATH}
            // join ':', grep { defined } node_dir(), '/opt/homebrew/bin', '/usr/local/bin', '/usr/bin', '/bin';
        { no warnings 'exec'; exec 'node', '-v' }
        POSIX::_exit(127);
    }
    my $out = '';
    my $ok = eval {
        local $SIG{ALRM} = sub { die "t\n" };
        require Time::HiRes;
        Time::HiRes::alarm(1.5);    # inside PROBE_TIMEOUT_S with the ssh round trip; `node -v` takes ~20 ms
        while (my $n = sysread($ph, my $buf, 4096)) { $out .= $buf if length $out < 4096 }
        waitpid($pid, 0);
        Time::HiRes::alarm(0);
        1;
    };
    Time::HiRes::alarm(0);
    if (!$ok) { kill 'KILL', -$pid, $pid; waitpid($pid, 0) }
    close $ph;
    $ok ? $out : undef;
}
my $exact = NODE_DIR_OK && $slug ne "" && @wts && @full == @deps;
my $nv = !$exact ? undef : @deps ? node_v() : "";
if (defined $nv) {
    require Digest::SHA;
    my $legacy = -e "$R/state/$slug.legacy-peer-deps" ? " --legacy-peer-deps" : "";
    my @need;    # [/rel, stamp, a store clone can supply it]
    for my $d (@deps) {
        my ($rel, $sha, $tool, $ws, $ver) = @$d;
        my $stamp = $tool eq "npm" ? "$sha $nv ci --no-audit --no-fund$legacy"     # (rd_run's stamps.npm_args: [])
                  : "$sha $ws $nv pnpm\@$ver install --frozen-lockfile";
        my $e = "$R/deps/" . substr(Digest::SHA::sha256_hex("$slug\0$rel\0$stamp"), 0, 32);
        my $store = $tool eq "npm" && !-l $e && -d "$e/node_modules" && !-l "$e/node_modules"
                    && slurp("$e/node_modules/.rr-deps-stamp") eq $stamp ? 1 : 0;
        my $spare = $store && -d $e =~ s{([^/]+)$}{.ready-$1}r . "/node_modules" ? 1 : 0;
        push @need, [$rel eq "" ? "" : "/$rel", $stamp, $spare ? "spare" : $store ? "clone" : "cold"];
    }
    my %rank = (ready => 0, spare => 1, clone => 2, cold => 3);
    my $state = sub {
        my ($m) = @_; my $s = "ready";
        for my $n (@need) {
            next if defined $m && slurp("$m$n->[0]/node_modules/.rr-deps-stamp") eq $n->[1];
            $s = $n->[2] if $rank{$n->[2]} > $rank{$s};
        }
        $s;
    };
    $o{setup_lanes} = [map { $state->("$R/w2/$slug-$_") } @wts];
    $o{setup_fresh} = $state->(undef);
    $o{warm_deps} = $o{setup_lanes}[0] eq "cold" ? 0 : 1;
    $o{warm_wt} = $o{setup_lanes}[0] eq "ready" ? 1 : 0;
} elsif ($slug ne "" && @wts) {    # no exact answer: lane 0's mirror on the digest prefix, the earlier guess
    $o{warm_wt} = (grep { index(slurp("$R/w2/$slug-$wts[0]" . ($_->[0] eq "" ? "" : "/$_->[0]")
                                      . "/node_modules/.rr-deps-stamp"), "$_->[1] ") != 0 } @deps) ? 0 : 1;
}
# the highest pool_version any client declared here (rr_runner.pl raise_pool_version): layer 2 of the
# version guarantee - an older client updates itself before it runs anything
my ($pv) = -l "$R/pool_version" ? () : slurp("$R/pool_version") =~ /^\s*(\d+)/;
$o{pool_version} = defined $pv ? $pv + 0 : 0;
# the pool result cache (rd_cache RCACHE_PL; only in the home worker's request): hit / inflight / miss
$o{rcache} = rcache($R, $q->{rcache}) if ref $q->{rcache} eq "HASH";
# Evidence for rd_pool.score (runs.log, at most its last 2 MB; runs.log.1 too when the live one is
# shorter): rows in [since, now] and the last q.days (EV_DAYS) days. Times are parsed WITH their offset (the
# workers keep different time zones). Outcomes are relabelled truthfully (ev_code): a bare pre-GO
# "lost"/"interrupted" from before 2026-11-11 is "aband" (abandoned-setup), never a lost job.
#   rows  the last EV_ROWS: [code, prepare_s|null, setup 0 warm / 1 cold / null, setup= "warm"|"spare"|"clone"|"cold"|null]
#         (the 4th: the runner's own label; null on rows from before setup=, which only the 15 s guess classifies)
# A command's timing is keyed on (repo, argv): `npm run test` is a different script in every repo
# (2026-11-13: dentall's took 30 min where another repo's took 5 s).
#   sig   this job's exact command in this repo (q.slug, q.sig): completed (rc 0/1) seconds, newest last (<= 30)
#   miss  [n, max cmd_s] of this command's started runs here that took over q.miss_x (5) x their pred_s
#         (and 30 s more): wild misses, any outcome (a cap kill too), fed back into the next prediction
#   kind  [n, median] of completed command seconds of the job's kind in this repo (kinds = q.kinds: first match;
#         a full suite and a run of named files are different kinds: KINDS)
#   kany  [n, median] of the same kind across every repo (a weaker fallback)
#   pk    {sha1(repo TAB sig)[0,8]: [n, median]} for the commands of the kind's family (q.fam, KINDS' third
#         field: both scopes) in this repo (paired-command ratios across workers)
#   all   [n, median] of every completed command
#   hold  [n, median] of every completed run's slot hold (prepare_s + cmd_s): a slot holder's typical hold
#         (queue estimate; the prepare holds the slot too)
#   hist  (q.cls) the history guess's evidence (rd_pool.history_guess), ln seconds of commands of the job's class that
#         ended rc 0-2 after over 1 s, any repo: {cls: [n, mean] of the newest 200, tok / norm / exact: the newest
#         values of the same tools / the same command but for numbers, hashes and paths / the same command,
#         f: [n, median ln(cmd_s / base)] of the newest 300 rows that logged guess=<s>/<base>, any class}
#   isa   [n, last epoch] of this repo's (q.slug) rc=132 runs (SIGILL) in the last q.isa_days days
#   scold this repo's (q.slug) cold prepare seconds here (an install ran), newest last (<= 10)
#   sover cold prepares that logged the setup estimate (spred_s, 2026-11-21): actual / estimate, newest
#         last (<= 5), any repo - setup_s's overrun factor
#   cont  {n: [runs, median ratio]} (q.cont = [min cmd_s, runs per command, last rows]; rd_pool CONT_*): each
#         completed (rc 0/1) run of min+ s whose command (repo TAB argv) has that many such runs: the mean
#         slots held during its command (started runs + warms, prepare included; rounded, at least 1) and
#         its cmd_s over that command's median - rd-measure's contention curve, the same definition
#   jobs[].med  the median of a running job's own command (in its repo) here
#   jobs[].hmed the median slot hold (prepare + command) of that command here (queue estimate)
if (ref $q->{kinds} eq "ARRAY" && defined $q->{kind}) {
    require Time::Local; require Digest::SHA;
    my $now = ($q->{now} // "") =~ /^\d+(\.\d+)?$/ ? $q->{now} : time;
    my $since = ($q->{since} // "") =~ /^\d+$/ ? $q->{since} : 0;
    my $lo = $now - 86400 * (($q->{days} // "") =~ /^\d+$/ ? $q->{days} : 14);
    $lo = $since if $since > $lo;
    my $cap = ($q->{rows} // "") =~ /^\d+$/ ? $q->{rows} : 300;
    my @kre = map { my $r = eval { qr/$_->[1]/ }; [$_->[0], $r, $_->[2] // $_->[0]] } grep { ref eq "ARRAY" } @{ $q->{kinds} };
    my $kof = sub { for (@kre) { return @$_[0, 2] if defined $_->[1] && $_[0] =~ $_->[1] } ("other", "other") };
    my $fam = $q->{fam} // $q->{kind};
    my @text;
    for my $f ("$R/log/runs.log", "$R/log/runs.log.1") {
        next if -l $f || !sysopen(my $lf, $f, O_RDONLY | O_NOFOLLOW);
        my $sz = -s $lf || 0; my $max = 2097152 - length join "", @text;
        last if $max <= 0;
        seek($lf, $sz > $max ? $sz - $max : 0, 0);
        my @l = do { local $/ = "\n"; <$lf> }; shift @l if $sz > $max;
        unshift @text, @l;
    }
    my $js = $q->{sig} // "";
    my $jcls = ($q->{cls} // "") =~ /^([a-z]+)$/ ? $1 : undef;
    my $norm = sub { my $s = $_[0]; $s =~ s/[0-9a-f]{7,40}/#/g; $s =~ s{/tmp/\S+|/Users/\S+|/private/\S+}{P}g; $s =~ s/\d+/N/g; $s };
    my $tok = sub { my %t; $t{$1} = 1 while $_[0] =~ /(tsc|vitest|playwright|test:db(?::\w+)?|lint|build|typecheck(?::\w+)?|npm ci|smoke|self-test|--shard|\S+\.test\.\w+)/g;
        my @t = sort keys %t; join "\t", @t > 6 ? @t[0 .. 5] : @t };
    my ($jnorm, $jtok, %hist, @hf) = defined $jcls ? ($norm->($js), $tok->($js)) : ();
    my (@rows, %by, %byh, @kc, @ka, @isa, @miss, @scold, @sover, @busy, @cq);
    my ($cmin, $ckey, $crows) = map { ($_ // "") =~ /^\d+(\.\d+)?$/ ? $_ : undef } @{ ref $q->{cont} eq "ARRAY" ? $q->{cont} : [] }[0 .. 2];
    undef $crows unless defined $cmin && defined $ckey;
    my $slug = $q->{slug} // "";
    my $mx = ($q->{miss_x} // "") =~ /^\d+(\.\d+)?$/ ? $q->{miss_x} : 5;
    my $isa_lo = $now - 86400 * (($q->{isa_days} // "") =~ /^\d+$/ ? $q->{isa_days} : 7);
    my $med = sub { my @v = sort { $a <=> $b } @_; my $n = @v; $n ? ($n % 2 ? $v[$n >> 1] : ($v[$n / 2 - 1] + $v[$n / 2]) / 2) : undef };
    for my $l (@text) {
        my ($y, $mo, $d, $hh, $mi, $ss, $sg, $oh, $om, $repo, $out, $ps, $cs, $argv, $tail) = $l =~
            /^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)([+-])(\d\d):?(\d\d) repo=(\S*) .*? outcome=(.+?) prepare_s=(\S+) cmd_s=(\S+) argv=([^\t\n]*)(?:\t([^\n]*))?/ or next;
        my $t = eval { Time::Local::timegm($ss, $mi, $hh, $d, $mo - 1, $y) } // next;
        $t -= ($sg eq "-" ? -1 : 1) * ($oh * 3600 + $om * 60);
        next if $t < $lo || $t > $now;
        my %kv = map { /^([a-z_]+)=(.*)$/ ? ($1 => $2) : () } split / /, $tail // "";
        $argv =~ s/ \[cpu_share=[^\]]*\]$//;
        my $code = $out =~ /^rc=0$/ ? "pass" : $out =~ /^rc=(134|137)$/ ? "infra" : $out eq "rc=132" ? "isa"
                 : $out =~ /^rc=\d+$/ ? "fail"
                 : $out =~ /^(timeout|lost) rc=\d+$/ || $out =~ /^(deps-failed|error rc=\d+|refused rc=\d+)$/ ? "infra"
                 : $out =~ /^interrupted rc=\d+$/ ? "stop" : $out =~ /^(lost|interrupted|abandoned-setup)$/ ? "aband"
                 : $out eq "moved" ? "moved" : $out eq "busy" ? "busy" : $out eq "warm" ? "warm" : "other";
        my $p = $ps =~ /^\d+(\.\d+)?$/ ? $ps + 0 : undef;
        my $cold = ($kv{setup} // "") eq "cold" ? 1 : ($kv{setup} // "") =~ /^(warm|spare|clone)$/ ? 0
                 : defined $p ? ($p > 15 ? 1 : 0) : undef;     # rows before setup= : > 15 s means an install ran
        push @rows, [$code, $p, $cold, ($kv{setup} // "") =~ /^(warm|spare|clone|cold)$/ ? $1 : undef];
        if (defined $crows) {
            my $run = $out =~ /^(?:(?:timeout|lost|interrupted) )?rc=\d+$/;
            push @busy, [$t - ($run && $cs =~ /^\d+(\.\d+)?$/ ? $cs : 0) - ($p // 0), 1], [$t, -1] if $run || $out eq "warm";
            push @cq, [$t - $cs, $t, "$repo\t$argv", $cs + 0] if $out =~ /^rc=[01]$/ && $cs =~ /^\d+(\.\d+)?$/ && $cs >= $cmin;
        }
        if (($cold // 0) && defined $p) {
            push @scold, $p if $slug ne "" && $repo eq $slug;
            push @sover, $p / $kv{spred_s} if ($kv{spred_s} // "") =~ /^\d+(\.\d+)?$/ && $kv{spred_s} > 0;
        }
        if ($code eq "isa" && $t >= $isa_lo && $slug ne "" && index($l, " repo=$slug ") >= 0) {
            $isa[0]++; $isa[1] = $t if !defined $isa[1] || $t > $isa[1] }
        if ($out =~ /^rc=[01]$/ && $cs =~ /^\d+(\.\d+)?$/) {
            push @{ $by{"$repo\t$argv"} }, $cs + 0;
            push @{ $byh{"$repo\t$argv"} }, $cs + ($ps =~ /^\d+(\.\d+)?$/ ? $ps : 0);    # its slot hold
        }
        if (defined $jcls && $out =~ /^rc=[012]$/ && $cs =~ /^\d+(\.\d+)?$/ && $cs > 1) {
            my $y = log $cs;
            push @hf, $y - log $1 if ($kv{guess} // "") =~ m{^[\d.]+/(\d+(?:\.\d+)?)$} && $1 > 0;
            if (($kv{cls} // "") eq $jcls) {
                push @{ $hist{cls} }, $y;
                push @{ $hist{tok} }, $y if $tok->($argv) eq $jtok;
                push @{ $hist{norm} }, $y if $norm->($argv) eq $jnorm;
                push @{ $hist{exact} }, $y if $argv eq $js;
            }
        }
        if ($repo eq $slug && $argv eq $js && $out =~ /^(?:(?:timeout|lost) )?rc=\d+$/ && $cs =~ /^\d+(\.\d+)?$/
                && ($kv{pred_s} // "") =~ /^\d+(\.\d+)?$/ && $kv{pred_s} > 0
                && $cs > $mx * $kv{pred_s} && $cs - $kv{pred_s} >= 30) {
            push @miss, $cs + 0 }
    }
    splice(@rows, 0, @rows - $cap) if @rows > $cap;
    my %ev = (rows => \@rows, sig => [], pk => {});
    if (my $v = $by{"$slug\t$js"}) { $ev{sig} = [@$v > 30 ? @$v[-30 .. -1] : @$v] }
    for my $key (keys %by) {
        my ($r, $sig) = split /\t/, $key, 2;
        my ($k, $kf) = $kof->($sig);
        next unless $kf eq $fam;
        $ev{pk}{substr(Digest::SHA::sha1_hex($key), 0, 8)} = [scalar @{ $by{$key} }, $med->(@{ $by{$key} })]
            if $r eq $slug;
        next unless $k eq $q->{kind};
        push @ka, @{ $by{$key} };
        push @kc, @{ $by{$key} } if $r eq $slug;
    }
    $ev{kind} = [scalar @kc, $med->(@kc)];
    $ev{kany} = [scalar @ka, $med->(@ka)];
    if (defined $jcls) {
        my $newest = sub { my ($n, @v) = @_; map { sprintf("%.3f", $_) + 0 } @v > $n ? @v[-$n .. -1] : @v };
        my %h = map { ($_->[0] => [$newest->($_->[1], @{ $hist{$_->[0]} || [] })]) } ["tok", 9], ["norm", 5], ["exact", 5];
        my @c = $newest->(200, @{ $hist{cls} || [] });
        my $sum = 0; $sum += $_ for @c;
        $h{cls} = [scalar @c, @c ? $sum / @c : undef];
        @hf = $newest->(300, @hf);
        $h{f} = [scalar @hf, $med->(@hf)];
        $ev{hist} = \%h;
    }
    $ev{miss} = [scalar @miss, (sort { $b <=> $a } @miss)[0]] if @miss;
    $ev{isa} = \@isa if @isa;
    $ev{scold} = [@scold > 10 ? @scold[-10 .. -1] : @scold] if @scold;
    $ev{sover} = [@sover > 5 ? @sover[-5 .. -1] : @sover] if @sover;
    if (@cq) {
        # slot-seconds busy up to x: a sorted step function, one binary search per run
        my (@ts, @ar, @lv); my ($area, $lvl, $prev) = (0, 0);
        for my $e (sort { $a->[0] <=> $b->[0] || $a->[1] <=> $b->[1] } @busy) {
            $area += $lvl * ($e->[0] - $prev) if defined $prev;
            $lvl += $e->[1]; push @ts, $e->[0]; push @ar, $area; push @lv, $lvl; $prev = $e->[0];
        }
        my $at = sub { my ($x, $l, $h) = ($_[0], 0, scalar @ts);
            while ($l < $h) { my $m = ($l + $h) >> 1; if ($ts[$m] <= $x) { $l = $m + 1 } else { $h = $m } }
            $l ? $ar[$l - 1] + $lv[$l - 1] * ($x - $ts[$l - 1]) : 0 };
        splice(@cq, 0, @cq - $crows) if @cq > $crows;
        my (%ck, %lev);
        push @{ $ck{$_->[2]} }, $_->[3] for @cq;
        my %cm = map { ($_ => $med->(@{ $ck{$_} })) } grep { @{ $ck{$_} } >= $ckey } keys %ck;
        for my $c (@cq) {
            my $m = $cm{$c->[2]} or next;
            my $n = int(($at->($c->[1]) - $at->($c->[0])) / $c->[3] + 0.5);
            push @{ $lev{$n < 1 ? 1 : $n} }, $c->[3] / $m;
        }
        $ev{cont} = { map { ($_ => [scalar @{ $lev{$_} }, $med->(@{ $lev{$_} })]) } keys %lev } if %lev;
    }
    my @all = map { @$_ } values %by;
    $ev{all} = [scalar @all, $med->(@all)];
    my @hold = map { @$_ } values %byh;
    $ev{hold} = [scalar @hold, $med->(@hold)];
    for my $j (@jobs) {
        my $k = ($j->{repo} // "") . "\t" . ($j->{cmd} // "");
        $j->{med} = $med->(@{ $by{$k} }) if $by{$k};
        $j->{hmed} = $med->(@{ $byh{$k} }) if $byh{$k};
    }
    $o{ev} = \%ev;
}
print JSON::PP->new->canonical->encode(\%o), "\n";
''' + rd_cache.RCACHE_PL


def remote_env(cfg):
    root = str(cfg.get("rr_root") or "rr").strip("/")
    return "" if root == "rr" else "RR_ROOT=\"$HOME\"/%s " % shlex.quote(root)


def ssh_base():
    import rd_run
    return ["ssh", "-T"] + rd_run.ssh_opts()


# ---------------------------------------------------------------------------- down memo
#
# A worker that does not answer the probe (Nick's MacBook away from home, a sleeping Mac) would cost
# every rrun the whole PROBE_TIMEOUT_S. So its no-answer is remembered in STATE_DIR/down/<alias>.json
# ({"since", "last", "n"}: first and latest no-answer, consecutive count; shared by every client on
# this Mac) and the host is not probed again until DOWN_TTL_S x 2^(n-1) after the latest one (capped
# at DOWN_TTL_MAX_S: 60 s, then 120 s - nickmbp comes and goes during the day and must rejoin fast);
# then the next job probes it as usual (that one job pays the timeout). Any answer (busy, share off,
# low memory: an answer) deletes the memo. `rrun --where` probes every host regardless and records
# what it sees. Only a real no-answer counts (NoAnswer): the probe timeout, or ssh failing to CONNECT
# (timed out, refused, no route, unknown name) - never a closed / reset connection after the connect
# (a busy sshd at MaxStartups does that) and never an answer that was an error.
DOWN_TTL_S, DOWN_TTL_MAX_S = 60, 120
OWN_LINK_MIN, OWN_LINK_RETRY_S, OWN_LINK_SPAN_S = 3, 2, 10      # own_link_down
_SSH_UNREACHABLE_RE = re.compile(
    r"connect to host \S+ port \d+: (Operation timed out|Connection timed out|Connection refused|No route to host"
    r"|Network is unreachable|Host is down)\s*$|Could not resolve hostname", re.I)


class NoAnswer(str):
    """A probe `why` that means the worker never answered (see "down memo")."""


def down_path(h):
    return os.path.join(rd_common.STATE_DIR, "down",
                        re.sub(r"[^A-Za-z0-9._-]", "_", str(h.cfg.get("host") or h.name))[:80] + ".json")


def down_ttl(n):
    """Seconds a host stays skipped after its n-th no-answer in a row: 60, then 120 (DOWN_TTL_MAX_S)."""
    return min(DOWN_TTL_S * 2 ** max(0, min(int(n), 16) - 1), DOWN_TTL_MAX_S)


def down_memo(h, now=None):
    """-> h's down memo while it is fresh ({"since", "last", "n", "until"}): do not probe h. Else None
    (no memo, expired, unreadable, or a clock that went back)."""
    m = rd_common.load_json(down_path(h), None)
    if not isinstance(m, dict) or not isinstance(m.get("n"), int) or isinstance(m.get("n"), bool) or m["n"] < 1:
        return None
    last, since = _num(m.get("last")), _num(m.get("since"))
    if last is None or since is None:
        return None
    now = time.time() if now is None else now
    until = last + down_ttl(m["n"])
    return dict(m, until=until) if last - 60 <= now < until else None


def mark_down(h, now=None):
    """Record one more no-answer from h (locked read-modify-write, atomic; never raises) -> the memo
    written, or None."""
    now = time.time() if now is None else now

    def apply(cur):
        n = cur.get("n") if isinstance(cur.get("n"), int) and not isinstance(cur.get("n"), bool) else 0
        n = n if n >= 1 else 0
        return {"host": h.cfg.get("host"), "since": _num(cur.get("since"), now) if n else now, "last": now,
                "n": n + 1}
    return rd_common.update_state(down_path(h), apply)


def clear_down(h):
    """h answered: forget its down memo (no file: nothing to do; never raises)."""
    path = down_path(h)
    if not os.path.exists(path):
        return
    try:
        with rd_common.file_lock(path + ".lock"):
            os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError as e:
        rd_common.log("down memo %s: %s" % (os.path.basename(path), e))


def probe_one(host, req, timeout):
    """ssh the PROBE to host -> (dict, rtt_s) or (None, why)."""
    if "@NO-SHARE-SPEC@" in PROBE:   # a broken install: never probe with half the rules
        return None, "rr_runner.pl is missing next to rd_pool.py (reinstall rdocker)"
    cmd = ssh_base() + [host.cfg["host"], "%sexec /usr/bin/perl -e %s" % (remote_env(host.cfg), shlex.quote(PROBE))]
    t = time.monotonic()
    try:
        p = subprocess.run(cmd, input=json.dumps(req).encode(), capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, NoAnswer("no answer in %.1f s" % timeout)
    except OSError as e:
        return None, str(e)
    rtt = time.monotonic() - t
    if p.returncode != 0:
        why = (p.stderr.decode("utf-8", "replace").strip().splitlines() or ["exit %d" % p.returncode])[-1][:160]
        return None, NoAnswer(why) if p.returncode == 255 and _SSH_UNREACHABLE_RE.search(why) else why
    try:
        out = json.loads(p.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return None, "unreadable probe output"
    return (out, rtt) if isinstance(out, dict) else (None, "unreadable probe output")


def own_link_down(silent, probed):
    """Did this many workers miss the same probe because this Mac's own connection stalled?"""
    return silent >= OWN_LINK_MIN and 2 * silent >= probed


def probe_all(hosts, req_for, timeout, fresh=False):
    """Probe every host in parallel; sets host.probe / host.rtt / host.why. A host with a fresh down
    memo (down_memo) is not probed at all: probe None, why says when it is checked again. fresh=True
    (`rrun --where`): probe every host anyway; the memos are still updated from what it sees. When most
    hosts miss the same probe (own_link_down) they are asked once more and get no memo; memos that most hosts
    got within OWN_LINK_SPAN_S (an rrun from before that rule writes them) are not believed."""
    now = time.time()
    todo = []
    memos = {} if fresh else {h.name: down_memo(h, now) for h in hosts}
    last = sorted(m["last"] for m in memos.values() if m)
    if any(own_link_down(sum(0 <= t - t0 <= OWN_LINK_SPAN_S for t in last), len(hosts)) for t0 in last):
        memos = {}
    for h in hosts:
        m = memos.get(h.name)
        if m is None:
            h.down_memo = None
            todo.append(h)
            continue
        h.probe, h.rtt, h.down_memo = None, None, m
        h.why = "skipped, not answering since %s; next check in %ds" % (
            time.strftime("%H:%M", time.localtime(m["since"])), max(1, int(m["until"] - now + 0.5)))
    silent = _probe_round(todo, req_for, timeout)
    if own_link_down(len(silent), len(todo)):
        time.sleep(OWN_LINK_RETRY_S)
        for h in _probe_round(silent, req_for, timeout):
            h.why = NoAnswer("%s (%d of %d workers at once: this Mac's own connection)" % (h.why, len(silent), len(todo)))
        return
    for h in silent:
        m = mark_down(h)
        if isinstance(m, dict) and isinstance(m.get("n"), int):
            h.why = "%s; jobs skip it for %ds" % (h.why, down_ttl(m["n"]))


def _probe_round(hosts, req_for, timeout):
    """Probe hosts in parallel once -> those that never answered (NoAnswer)."""
    answers = {}

    def run(h):
        answers[h.name] = probe_one(h, req_for(h), timeout)
    ts = [threading.Thread(target=run, args=(h,), daemon=True) for h in hosts]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout + 1)
    for h in hosts:
        h.probe, x = answers.get(h.name, (None, "no answer"))
        h.rtt, h.why = (x, None) if h.probe is not None else (None, x)
        if h.probe is not None:
            clear_down(h)
    return [h for h in hosts if isinstance(h.why, NoAnswer)]


def _num(v, default=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    return None if not n else xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2.0


# ---------------------------------------------------------------------------- evidence (runs.log)
#
# Every number the placement uses comes from what the workers' runs.log says actually happened
# (PROBE "ev", parsed on the worker with its own clock offset, since fleet.json history_since, last
# EV_DAYS days), never from a guess. Fallbacks, in order, only where evidence is missing:
#   run_s    (a "command" = repo + argv: one script name means different work in each repo)
#            1. this worker's median of the exact command (>= OWN_MIN completed rc 0/1 runs)
#            2. the pool's median of that command (each worker's median / its ratio) x this
#               worker's ratio; a worker's ratio (per kind) = median over commands it ran that
#               another worker ran too of (its median / the pool median), >= RATIO_MIN such pairs,
#               else its bench speed calibrated against the workers that have a learned ratio
#            3. the command's own runs here (1-2 of them)
#            4. this worker's median for the job's kind in this repo (>= OWN_MIN), else the pool's x ratio
#            5. the kind's median across all repos ("kind-any"), never below the class default (6.)
#            6. JOB_COST_S[class] / bench speed (the last resort; rr_job_cost_s overrides)
#            then, with < OWN_MIN own runs: a wild miss of this command (ev.miss, a run over MISS_X x
#            its pred_s, any outcome) on any worker lifts it to that run's time ("+miss")
#   setup_s  by the job's setup state on the mirror of the process lane its run takes there (host.lane;
#            a worker's k-th shard: lane k): ready = that mirror holds the runner's full deps stamp, clone
#            = only the store entry the runner clones from does, cold = an install (probe setup_lanes:
#            rr_runner.pl's own deps() rule; another worktree's mirror never counts). A probe without
#            setup_lanes: warm_wt / warm_deps, lane 0's digest guess; with no worktree id asked, ready and
#            clone are one "warm".
#            p75 of this worker's runs.log prepares of that setup= kind (>= OWN_MIN), else
#            WARM_SETUP_S / CLONE_SETUP_S / COLD_DEPS_S (setup_base: logged as runs.log spred_s); cold: x the overrun
#            factor (setup_over: the median actual / spred_s of its last cold prepares, 1..SETUP_OVER_MAX)
#            and never below this repo's slowest recent cold prepare there (ev.scold, max); + COLD_GIT_S without
#            the bare repo
#   risk_s   p_infra x (setup + run / 2 lost + a rerun on the best other worker); p_infra = infra
#            outcomes / runs that got a fair start, over the last EV_ROWS, with a weak prior
#            (PRIOR_P over PRIOR_N runs) so 0 of 3 is not "never fails"
# The kind of a command (KINDS, first match) groups commands for the kind median; its family (the
# third field, default the kind) groups them for the per-worker ratios. The worker applies the same table
# (it is sent with the probe), so there is one definition.
#
# Scope (2026-11-24): a full suite and a run of named files of the same script are different work (mini-b
# ran a full `npm run test:db` for 7.7 h). A "-files" kind is the targeted run: some positional argument
# after the script names files / a filter (_names_file, the rule shardable uses; dirs and globs still mean
# the suite), a -t test-name filter, or a --shard of it. The full suite is the plain kind, so its kind median never comes from
# targeted runs; both share a family, so a worker's learned ratio still covers both.
# vitest flags that take a separate value (`--project x`): the value is not a file filter
VITEST_VALUE_FLAGS = {"-c", "--config", "-r", "--root", "--dir", "-t", "--testNamePattern", "--project",
                       "--environment", "--pool", "--mode", "--exclude", "--maxWorkers", "--minWorkers",
                       "--retry", "--bail", "--testTimeout", "--hookTimeout", "--reporter",
                       "--sequence.seed"}
_GLOB_CHARS = "*?[{"


def _names_file(arg, cwd=None):
    """A positional argument of a test run -> True when it narrows the run (a file, a name filter), False
    for a glob or a directory: ends in "/", or is one under cwd; without cwd (a runs.log argv: the
    worker's history), a path with a "/" and no extension. _SCOPE_ARG_RE is this rule as the regex the
    probe applies to runs.log, without cwd."""
    if any(c in arg for c in _GLOB_CHARS) or arg.endswith("/"):
        return False
    if cwd is not None:
        return not os.path.isdir(os.path.join(cwd, arg))
    return "/" not in arg or "." in arg.rsplit("/", 1)[1]


# a word of a runs.log argv (words are joined with " ": run_sig; never \s, which Python and perl's bytes read
# differently): a |, ;, &, < or > ends the command's arguments; runs.log's "<redacted>" is part of a word
_TOK = r"(?:<redacted>|[^ |;&<>])"
_NOGLOB = r"[^ |;&<>*?\[{]"                  # ... with no glob character
_SEG = r"[^ |;&<>*?\[{/]"                    # ... of one path component
_VALUE_FLAG = r"(?:%s)" % "|".join(re.escape(f) for f in sorted(VITEST_VALUE_FLAGS, key=len, reverse=True))
# after the script: any words (a value flag with its value), then a --shard, a test-name filter (-t /
# --testNamePattern: a few tests of every file) or a word that _names_file (cwd=None): no "-", no glob, a bare
# name or a last path component with an extension, up to a space or the command's end (a file descriptor -
# the "2" of "2>&1" - is a redirect, not an argument)
_SCOPE_ARG_RE = (r"(?: +(?:{vf} +{t}+|(?!{vf}(?: |$)){t}+))*? +"
                 r"(?:--shard|(?:-t|--testNamePattern)(?:[ =]|$)|(?!-|[0-9]+[<>])(?:(?:{ng}*/)?{sg}*\.{sg}*|{sg}+)(?=[ |;&<>]|$))").format(
                     vf=_VALUE_FLAG, t=_TOK, ng=_NOGLOB, sg=_SEG)
KINDS = (
    ("tsc", r"(^|[ /])tsc( |$)|typecheck|type-check"),
    ("test-db-files", r"(test:db|test-with-db)[^ ]*" + _SCOPE_ARG_RE + r"|(^| )[^ *?\[{]*\.db\.(test|spec)\.", "test-db"),
    ("test-db", r"test:db|test-with-db"),
    ("vitest-shard", r"--shard"),
    ("vitest-files", r"(vitest|jest) run [^ ]+\.(test|spec)\.[a-z]+"),
    ("vitest-dirs", r"(vitest|jest) run [^ -]"),
    ("vitest-suite", r"vitest|jest"),
    ("npm-test-files", r"npm (run )?test[^ ]*" + _SCOPE_ARG_RE, "npm-test"),
    ("npm-test", r"npm (run )?test"),
    ("lint", r"lint|eslint"),
    ("build", r"(^| )build( |$)|run build"),
    ("check", r"check|verify"),
)
_KIND_RES = [(k[0], re.compile(k[1])) for k in KINDS]
_FAMILY = {k[0]: (k[2] if len(k) > 2 else k[0]) for k in KINDS}



def full_suite(sig):
    """Does this command run a project's whole test suite (no named files, no --shard)?"""
    return kind_of(sig) in ("test-db", "vitest-suite", "npm-test") and "--shard" not in sig


EV_DAYS, EV_ROWS = 14, 300   # recency window: last EV_DAYS days; rates over the last EV_ROWS runs of it
OWN_MIN = 3                  # completed runs before a worker's own median counts
RATIO_MIN = 3                # paired commands before a worker's per-kind ratio counts
PRIOR_P, PRIOR_N = 0.03, 30  # p_infra prior: 3 % over 30 runs
WARM_SETUP_S = 2.0           # a warm prepare (checkout + overlay) without evidence
# a store clone into a new or stale mirror without evidence: fleet runs.log setup=clone prepares measured
# p50 33 s / p75 53 s on hp and p50 81 s / p75 112 s on trialvm (warm: under 1 s on both)
CLONE_SETUP_S = 60.0
SPARE_SETUP_S = 15.0         # a ready copy taken by rename, without evidence: the lifecycle scripts still run
SETUP_OVER_MAX = 4.0         # the cold-setup overrun factor is capped at this (setup_over)
SHARD_SLOW_X = 2.0           # a worker whose shard would take > this x the fastest's gets none
FAIR = ("pass", "fail", "infra")     # outcomes of runs that got a fair start (p_infra's denominator)
# A worker whose CPU lacks an instruction a repo's code uses (a native package built for a newer x86
# level: x86-64-v3 code on an AVX-only i5) kills the command with SIGILL, exit 132. That is not the
# code's failure and not the worker's health (other repos run fine there): runs.log keeps it as
# outcome=rc=132 (probe code "isa", outside FAIR), and the probe sends this repo's count (ev.isa) -
# see isa_skips for who is skipped for this repo for ISA_DAYS (rr_isa_days, capped at rr_history_days).
# Measured, never declared; a new history_since forgets it. A SIGILL on every CPU tier is the code's
# own (a trap, an explicit exit 132): it skips nobody, so a repo is never locked out of the pool.
ISA_RC = 128 + 4             # SIGILL
ISA_DAYS = 7


def kind_of(sig):
    for k, r in _KIND_RES:
        if r.search(sig or ""):
            return k
    return "other"


def family_of(kind):
    """The kind's family (KINDS' third field): the commands a worker's per-kind ratio is learned over."""
    return _FAMILY.get(kind, kind)


def sig_key(sig, slug=""):
    """The 8-hex key the PROBE uses for a command in ev.pk (sha1 of "<repo> TAB <runs.log argv text>")."""
    import hashlib
    return hashlib.sha1(("%s\t%s" % (slug or "", sig or "")).encode("utf-8", "surrogateescape")).hexdigest()[:8]


def _pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else None


def ev(host):
    e = (host.probe or {}).get("ev")
    return e if isinstance(e, dict) else {}


def ev_rows(host):
    """[code, prepare_s, cold, kind] per runs.log row; kind (the runner's setup= label) is None on a
    3-field row."""
    return [r if len(r) == 4 else r + [None] for r in ev(host).get("rows") or []
            if isinstance(r, list) and len(r) in (3, 4)]


def isa_crashes(host):
    """How many times this repo's command crashed with SIGILL on this worker lately (probe ev.isa)."""
    v = ev(host).get("isa")
    return int(_num(v[0], 0)) if isinstance(v, list) and v else 0


def x86_level(host):
    v = _num((host.probe or {}).get("x86"))
    return int(v) if v in (1, 2, 3, 4) else None


def no_newer_cpu(h, than):
    """True when both CPUs' x86 levels are known and h's is no newer than `than`'s: code that hit an
    illegal instruction on `than` would hit it on h too."""
    a, b = x86_level(h), x86_level(than)
    return a is not None and b is not None and a <= b


def isa_days(cfg):
    """The SIGILL window in days: rr_isa_days, capped at the evidence window (rr_history_days) - the
    probe only reads rows inside that one."""
    return max(1, min(int(_num(cfg.get("rr_isa_days"), ISA_DAYS)), int(_num(cfg.get("rr_history_days"), EV_DAYS))))


def isa_skips(hosts, cfg, bad=()):
    """-> [(h, why)]: the workers (not already in `bad`) skipped for this repo because of SIGILL runs
    in its runs.log evidence (isa_crashes), judged across the whole pool:
      - a crash on a CPU tier while a HIGHER tier crashed too = the code's own: no worker is skipped
      - a crash on the top known tier alone says nothing about the CPU: no worker is skipped
      - a crash below a higher known tier: that worker and every worker whose CPU is no newer
      - a crash on a worker whose tier is unknown: that worker only
    and never every worker that is left (unknown tiers that all crashed): then no worker is skipped."""
    crashed = [c for c in hosts if isa_crashes(c)]
    lv = {h: x86_level(h) for h in hosts}
    known = [x for x in lv.values() if x is not None]
    if any(lv[a] is not None and lv[b] is not None and lv[b] > lv[a] for a in crashed for b in crashed):
        return []
    days, out = isa_days(cfg), {}
    for c in crashed:
        if lv[c] is not None and not any(x > lv[c] for x in known):
            continue
        n = isa_crashes(c)
        out.setdefault(c, "this repo crashed there with SIGILL (exit 132, illegal instruction) %s in the last %d "
                          "days: its CPU%s lacks an instruction this repo's code needs" % (
                              "once" if n == 1 else "%d times" % n, days,
                              " (x86-64-v%d)" % lv[c] if lv[c] else ""))
        for h in hosts:
            if h not in out and lv[c] is not None and no_newer_cpu(h, c):
                out[h] = "its CPU (x86-64-v%d) is no newer than %s's (v%d), where this repo crashed with SIGILL " \
                         "(exit 132)" % (lv[h], c.name, lv[c])
    skip = dict(bad)
    if not [h for h in hosts if h not in skip and h not in out]:
        return []                        # a SIGILL everywhere is the code's: never lock the repo out
    return [(h, why) for h, why in out.items() if h not in skip]


def browser_skips(hosts, job, bad=()):
    """-> [(h, why)]: for a job of another class that also opens a browser, the workers without one, while a
    worker that has one could take it, now or once a refusal that clears by itself (paused, drained) is over."""
    if not job.get("opens_browser"):
        return []
    left = [h for h in hosts if h not in dict(bad)]
    without = [h for h in left if "browser" not in (_f(h.entry, "classes") or ())]
    if not any(h.state not in ("down", "off") for h in left if h not in without):
        return []
    return [(h, "it has no browser, which this job also opens") for h in without]


def p_infra(host):
    """Share of this worker's recent fairly-started runs that failed for an infrastructure reason
    (lost mid-command, cap, OOM, deps install, runner error), with the PRIOR_P prior."""
    rows = [r for r in ev_rows(host) if r[0] in FAIR]
    infra = sum(1 for r in rows if r[0] == "infra")
    return (infra + PRIOR_P * PRIOR_N) / (len(rows) + PRIOR_N)


# The prepare this job meets on a worker's mirror lane (probe setup_lanes, else warm_deps / warm_wt): which
# runs.log rows predict it and the estimate without OWN_MIN of them. "warm" = a probe without warm_wt (no
# worktree id asked): ready and clone priced together, from every non-cold row.
SETUP_STATES = {
    "ready": (lambda r: r[3] == "warm", WARM_SETUP_S),
    "spare": (lambda r: r[3] == "spare", SPARE_SETUP_S),
    "clone": (lambda r: r[3] == "clone", CLONE_SETUP_S),
    "cold": (lambda r: r[2] == 1, COLD_DEPS_S),
    "warm": (lambda r: r[2] == 0, WARM_SETUP_S),
}


def setup_state(host, lane=None):
    """"ready" (the mirror of process lane `lane` - default host.lane, the lane this job's next run there
    takes - holds the packages: a checkout), "spare" (a ready copy of them is renamed in), "clone" (the runner
    copies them in from the store), "cold"
    (an install), or "warm" (ready or clone, unknown which). The probe's setup_lanes says it per lane
    (setup_fresh past the ids asked); a probe without them: warm_deps / warm_wt, lane 0's guess."""
    p = host.probe or {}
    lanes = p.get("setup_lanes")
    if isinstance(lanes, list):
        k = host.lane if lane is None else lane
        s = lanes[k] if k < len(lanes) else p.get("setup_fresh")
        if s in ("ready", "spare", "clone", "cold"):
            return s
    if not p.get("warm_deps"):
        return "cold"
    if "warm_wt" not in p:
        return "warm"
    return "ready" if p["warm_wt"] else "clone"


def setup_samples(host, state):
    """Measured prepare seconds of this worker's runs.log rows of that setup state. Abandoned setups
    count with the time they had taken: a lower bound, never left out."""
    is_kind = SETUP_STATES[state][0]
    return [_num(r[1]) for r in ev_rows(host)
            if is_kind(r) and _num(r[1]) is not None and r[0] in FAIR + ("aband", "warm")]


def cold_p75(host):
    xs = setup_samples(host, "cold")
    return _pct(xs, 0.75) if len(xs) >= OWN_MIN else None


def setup_base(host, lane=None):
    """The prepare estimate before any overrun correction: the p75 of this worker's prepares of the
    job's setup state (>= OWN_MIN of them), else that state's default (SETUP_STATES). rd_run sends the
    chosen worker's as the runner header spred_s (runs.log) when it expected a cold setup, the reference
    setup_over measures against - so the factor is measured against the uncorrected estimate and cannot
    feed on itself."""
    state = setup_state(host, lane)
    xs = setup_samples(host, state)
    if len(xs) >= OWN_MIN:
        return _pct(xs, 0.75)
    return SETUP_STATES[state][1]


def setup_over(host):
    """How far this worker's cold setups overran their estimate lately: the median of the last
    (<= 5) actual / spred_s ratios of its cold prepares (probe ev.sover), clamped to 1..SETUP_OVER_MAX;
    1.0 with none. Faster than estimated never lowers the estimate (the p75 already moves)."""
    xs = [x for x in (_num(v) for v in ev(host).get("sover") or []) if x is not None and x > 0]
    return min(SETUP_OVER_MAX, max(1.0, _median(xs))) if xs else 1.0


def setup_s(host, lane=None):
    """Predicted prepare seconds for this job on this worker's mirror lane (probe: warm_git, setup_state). Cold:
    the base x its measured overrun factor, and never below the SLOWEST of this repo's recent cold
    prepares there (ev.scold: its last 10 in the history window). A big lockfile installs slower than
    the worker's typical cold setup, and runs.log keys a prepare by repo, not lockfile: so one overrun
    raises the next cold estimate to at least what really happened until 10 newer cold prepares of this
    repo there (or the window) age it out - cheaper installs in the same repo never outvote it (a p75
    did, 2026-11-21 review). The worker-wide factor stays a median: one repo's lockfile is not every
    repo's."""
    p = host.probe or {}
    s = setup_base(host, lane)
    if setup_state(host, lane) == "cold":
        own = [x for x in (_num(v) for v in ev(host).get("scold") or []) if x is not None]
        s = max(s * setup_over(host), max(own) if own else 0.0)
    return s + (0.0 if p.get("warm_git") else COLD_GIT_S)


# How far a run estimate may be off, by where it came from: the ranking (eta) uses estimate x this
# (a well-known command's own median: its p90 instead, for a slow worker only). A worker with little
# evidence must win by more than its estimate's slack, so a misprediction never costs a long wait.
UNCERTAIN_X = {"own": 1.5, "pool": 1.25, "kind": 1.5, "pool-kind": 1.5, "kind-any": 2.0, "default": 2.0}
MISS_X = 5.0                 # rr_miss_x: a run that took over this x its prediction is a wild miss (probe ev.miss)
# max_cost_s is soft (2026-11-13): a worker whose predicted command is over it is "slow" and is used
# only when its pessimistic finish beats the best other worker's by SLOW_GAIN_RATIO of that + SLOW_GAIN_S
SLOW_GAIN_RATIO, SLOW_GAIN_S = 0.25, 15.0


class Model:
    """What the pool's evidence says about one job, shared by every worker's score (built once per
    plan from all probes): per-worker per-kind ratios and the pool's medians."""

    def __init__(self, hosts, job, cfg=None):
        self.cfg, self.job, self.kind = cfg or {}, job, kind_of(job.get("sig") or "")
        hs = [h for h in hosts if h.probe is not None]
        tables = {h.name: {k: v for k, v in (ev(h).get("pk") or {}).items()
                           if isinstance(v, list) and len(v) == 2 and _num(v[1]) is not None}
                  for h in hs}
        pool_med = {}
        for k in set(k for t in tables.values() for k in t):
            ms = [_num(t[k][1]) for t in tables.values() if k in t]
            if len(ms) >= 2:
                pool_med[k] = _median(ms)
        self.ratio, self.learned = {}, {}
        for h in hs:
            rs = [max(MIN_RUN_S, _num(v[1])) / max(MIN_RUN_S, pool_med[k])
                  for k, v in tables[h.name].items() if k in pool_med]
            if len(rs) >= RATIO_MIN:
                self.ratio[h.name], self.learned[h.name] = _median(rs), len(rs)
        # bench speed, calibrated on the workers that have a learned ratio (ratio x speed ~ constant)
        cal = [self.ratio[h.name] * h.speed for h in hs if h.name in self.ratio]
        self.k = _median(cal) if cal else (_median([h.speed for h in hs]) if hs else 1.0)
        self.hosts = hs

    def r(self, h):
        return self.ratio.get(h.name) or self.k / max(0.01, h.speed)

    @staticmethod
    def own(h):
        return [x for x in (_num(v) for v in ev(h).get("sig") or []) if x is not None]

    def predict(self, h):
        """-> (command seconds on h at its usual load, source): see the table above. Fewer than
        OWN_MIN runs of this command here and a wild miss of it anywhere (ev.miss: a run that took
        over MISS_X x its prediction): at least that run's time (scaled to h), source "+miss"."""
        s, src = self._predict(h)
        if len(self.own(h)) < OWN_MIN:
            ms = [_num(m[1]) / self.r(w) * self.r(h) for w in self.hosts
                  for m in [ev(w).get("miss")] if isinstance(m, list) and len(m) == 2 and _num(m[1]) is not None]
            if ms and max(ms) > s:
                return max(ms), src + "+miss"
        return s, src

    def predict_hi(self, h, s, src):
        """A pessimistic run estimate: this command's own p90 here when it ran OWN_MIN+ times, else
        the estimate x UNCERTAIN_X of its source."""
        own = self.own(h)
        if len(own) >= OWN_MIN and src == "own":
            return max(s, _pct(own, 0.9))
        return s * UNCERTAIN_X.get(src.split("+")[0], 1.5)

    def _predict(self, h):
        own = self.own(h)
        if len(own) >= OWN_MIN:
            return max(MIN_RUN_S, _median(own)), "own"
        refs = []
        for w in self.hosts:
            xs = [x for x in (_num(v) for v in ev(w).get("sig") or []) if x is not None]
            if xs:
                refs.append(_median(xs) / self.r(w))
        if refs:
            return max(MIN_RUN_S, _median(refs) * self.r(h)), "pool"
        if own:
            return max(MIN_RUN_S, _median(own)), "own"
        if self.kind == "other":         # a catch-all, not a kind: its median says nothing about this job
            return default_cost(self.cfg, self.job["cls"]) / max(0.01, h.speed), "default"
        kn = ev(h).get("kind") or [0, None]
        if _num(kn[0], 0) >= OWN_MIN and _num(kn[1]) is not None:
            return max(MIN_RUN_S, _num(kn[1])), "kind"
        refs = [_num((ev(w).get("kind") or [0, None])[1]) / self.r(w) for w in self.hosts
                if _num((ev(w).get("kind") or [0, None])[0], 0) >= OWN_MIN
                and _num((ev(w).get("kind") or [0, None])[1]) is not None]
        if refs:
            return max(MIN_RUN_S, _median(refs) * self.r(h)), "pool-kind"
        # the kind in other repos only: a weak hint (a script name says little about its work), never
        # below the class default - an unknown `npm run test` is not assumed to take 5 s
        dflt = default_cost(self.cfg, self.job["cls"]) / max(0.01, h.speed)
        ka = ev(h).get("kany") or [0, None]
        refs = [_num(ka[1])] if _num(ka[0], 0) >= OWN_MIN and _num(ka[1]) is not None else \
            [_num((ev(w).get("kany") or [0, None])[1]) / self.r(w) * self.r(h) for w in self.hosts
             if _num((ev(w).get("kany") or [0, None])[0], 0) >= OWN_MIN
             and _num((ev(w).get("kany") or [0, None])[1]) is not None]
        if refs:
            return max(MIN_RUN_S, dflt, _median(refs)), "kind-any"
        return dflt, "default"   # (config: no clamp)


# levels of the history guess, widest first: how many runs the wider level counts for at each
HIST_LEVELS = (("tok", 4.0), ("norm", 1.5), ("exact", 1.0))
WAIT_LONG_S = 1800      # rr_runner.pl WAIT_LONG_S: a longer job stands in the line as this one
HIST_FACTOR_MIN = 20    # runs that logged their guess before a worker's own speed is read from them


def history_guess(hosts, job, cfg=None):
    """Sets host.guess = (seconds there, base seconds) or None: a second estimate of the command, logged in
    runs.log (guess=<s>/<base>) beside pred_s and used only for the line of a "short_first_hosts" machine. Partial pooling in ln seconds: the class
    mean, then the same tools, the same command but for its numbers, the same command - each level's median over
    the whole pool pulled toward the wider level (n runs weigh n / (n + k)). base is that; a worker's factor is
    its own median actual / base, so every value is divided by its worker's factor first."""
    hist = {h.name: ev(h).get("hist") or {} for h in hosts if h.probe is not None}

    def pair(name, key):
        v = hist[name].get(key)
        n, x = v if isinstance(v, list) and len(v) == 2 else (0, None)
        return (int(_num(n, 0)), _num(x)) if _num(x) is not None else (0, 0.0)
    factor = {name: x if n >= HIST_FACTOR_MIN else 0.0 for name in hist for n, x in [pair(name, "f")]}
    cls = [(n, x - factor[name]) for name in hist for n, x in [pair(name, "cls")] if n]
    mu = sum(n * x for n, x in cls) / sum(n for n, _ in cls) if cls else math.log(default_cost(cfg or {}, job["cls"]))
    for key, k in HIST_LEVELS:
        xs = [_num(x) - factor[name] for name in hist for x in hist[name].get(key) or [] if _num(x) is not None]
        if xs:
            mu = (_median(xs) * len(xs) + k * mu) / (len(xs) + k)
    for h in hosts:
        h.guess = (math.exp(mu + factor[h.name]), math.exp(mu)) if h.name in factor else None


def default_cost(cfg, cls):
    """Seconds a job of this class takes at bench speed 1.0 when no worker has any evidence."""
    table = cfg.get("rr_job_cost_s") if isinstance(cfg.get("rr_job_cost_s"), dict) else {}
    return float(_num(table.get(cls), JOB_COST_S.get(cls, 60)))


def heavy_fields(h):
    """-> the fleet fields the runner's / probe's heavy cap reads (rr_runner.pl ram_heavy_cap): heavy_slots
    (the ceiling) and mem_gb (the RAM to assume when the live total cannot be read). Empty off the fleet."""
    if h.entry is None:
        return {}
    hs, mg = _f(h.entry, "heavy_slots"), _f(h.entry, "mem_gb")
    out = {"heavy_slots": hs} if isinstance(hs, int) and not isinstance(hs, bool) and hs >= 0 else {}
    if isinstance(mg, (int, float)) and not isinstance(mg, bool) and 1 <= mg <= 65536:   # whole GB, so the wire
        # never carries exponent notation: the runner and probe parse ^\d+(\.\d+)?$ alike
        out["mem_gb"] = int(mg)
    return out


def mem_total_gb(host):
    """-> the worker's total RAM in GB: the probe's live reading (mem_total_mb, rounded to 0.1 GB) when it
    answered, so a RAM upgrade counts at once; else fleet.json mem_gb (an unprobed plan, a down worker); else
    None (no limit). Unrounded: the comparison uses it as read, only messages round (gb_txt)."""
    live = _num((host.probe or {}).get("mem_total_mb"))
    return (live / 1024.0 if live else _num(_f(host.entry, "mem_gb"))) or None


def gb_txt(gb):
    """A GB amount for a message: one decimal, no ".0"."""
    g = round(gb, 1)
    return "%d" % g if g == int(g) else "%s" % g


SPARES_KEPT = 40        # header spares on a ready_only worker: every package set it used in the last two days

FILLER_MAX_S = 600.0    # a filler job holds one of the browser machine's slots: nobody waits longer for it


def is_filler(host, job):
    """Other work on a fleet.json browser_hosts machine: one short light / normal job while nobody browses there
    (header filler: rr_runner.pl filler_gate checks again when it takes the slot)."""
    return bool(_f(host.entry, "browser_first")) and job["cls"] != "browser"


def eligibility(host, job, cost_s=None, probed=False):
    """-> None when the worker may take this job, else why not. Hard rules from its fleet entry (a
    missing field = no limit):
      classes     the job classes it takes (light / normal / heavy / db / build / browser; browser must be listed)
      no_webkit   true = no browser job that may open WebKit (webkit_use)
      mem_gb      the job's need_gb must fit under its total RAM less 1 GB (the probe's live mem_total_mb when
                  it answered, else this fleet value)
      heavy_slots 0, or probe heavy_cap 0 (heavy_slots is a ceiling: the runner lowers it to what the live RAM
                  holds, ram_heavy_cap, then the share switch scales it): no heavy job ever gets a slot
      cold_ok     false = never a job whose packages it lacks (probe warm_deps = 0): a manual
                  warm-only override. Missing / true = a cold worker competes on its eta, which
                  carries the cold setup (setup_s; 2026-11-21: no measured cold budget any more)
    max_cost_s is a rule only on a ready_only (slow-disk) worker, elsewhere a ranking penalty (slow_why). cold needs a probe (probed=True); an
    unprobed plan (one worker, --host) checks the class and fleet.json heavy_slots only.
    SIGILL skips are judged across the pool, not per worker: plan() adds isa_skips.
    A worker that did not answer the probe is judged on its class and cost (cold unknown)."""
    if job["cls"] == "db" and is_own(host):
        return "this Mac's own worker never takes its own db jobs (they go to the pool)"
    classes = _f(host.entry, "classes")
    if job["cls"] == "browser" and "browser" not in (classes or ()):
        return "takes no browser jobs"
    if job.get("webkit") and _f(host.entry, "no_webkit"):
        return "its WebKit cannot start (choose a Chromium --project to use it)"
    if isinstance(classes, list) and job["cls"] not in classes:
        return "takes only %s jobs (this is %s)" % ("/".join(classes), job["cls"])
    if is_filler(host, job):
        if job.get("priority"):
            return "takes no push-gate jobs (its browser jobs go first)"
        if probed and host.probe is not None and any(_num(host.probe.get(k), 0) > 0
                                                     for k in ("slots_busy", "waiting", "browsers_open")):
            return "takes other jobs only while no browser is used there"
        if probed and (cost_s is None or cost_s > FILLER_MAX_S):
            return "takes no long job besides its browser work (expected %s there, at most %s)" % (
                fmt_s(cost_s) if cost_s is not None else "?", fmt_s(FILLER_MAX_S))
    mem_gb = mem_total_gb(host)
    # leave its OS ~1 GB: it would swap, not run. A Mac's runner also keeps a floor free (rr_runner.pl share_floor_mb)
    # and macOS itself holds about 2 GB: over that it would refuse the job forever
    kept = 2 + min(4.0, mem_gb / 5) if mem_gb and (host.probe or {}).get("os") == "darwin" else 1
    if mem_gb and job["need_gb"] > mem_gb - kept:
        return "needs about %s GB; it has %s GB" % (job["need_gb"], gb_txt(mem_gb))
    if job["cls"] == "heavy" and (_f(host.entry, "heavy_slots") == 0 or
                                  (host.probe is not None and _num(host.probe.get("heavy_cap")) == 0)):
        if _f(host.entry, "heavy_slots") == 0:
            return "has no heavy-job slot (heavy_slots 0)"   # fleet.json says so
        if _num(host.probe.get("heavy_ram_cap")) == 0:   # the fleet has some: its live RAM holds none
            return "has no heavy-job slot (its %s GB of RAM holds none: rr_runner.pl ram_heavy_cap)" % gb_txt(mem_gb)
        return "has no heavy-job slot now (its share level's RAM cap is under 6 GB)"
    if not probed:
        return None
    if host.probe is not None and setup_state(host) == "cold" and _f(host.entry, "cold_ok") is False:
        return "its packages for this lockfile are not prepared yet (cold_ok: false)"
    if host.probe is not None and _f(host.entry, "ready_only") and setup_state(host) not in ("ready", "spare"):
        return "its packages are not loaded there (a copy takes minutes on its disk)"
    if _f(host.entry, "ready_only") and slow_why(host, cost_s):
        return slow_why(host, cost_s)
    return None


def slow_why(host, cost_s):
    """-> why this worker is slow for the job (its predicted command is over its fleet.json max_cost_s),
    else None. A slow worker is still a candidate: plan() puts it first only when it wins by the margin."""
    mc = _num(_f(host.entry, "max_cost_s"))
    if mc is not None and cost_s is not None and cost_s > mc:
        return "expected ~%s there, over its max_cost_s %s" % (fmt_s(cost_s), fmt_s(mc))
    return None


def no_eligible_msg(job, ineligible):
    """Why no worker may take the job (plan.hosts empty): rd_run prints it and exits 77 (config)."""
    what = "class " + job["cls"]
    costs = [h.cost_s for h, _ in ineligible if getattr(h, "cost_s", None) is not None]
    if costs:
        what += ", predicted ~%s" % fmt_s(min(costs))
    return ("no eligible worker for this job (%s): %s - each worker's classes / heavy_slots / cold_ok (false = "
            "warm jobs only) are set in fleet.json; a SIGILL skip is measured (rr_isa_days)"
            % (what, "; ".join("%s %s" % (h.name, why) for h, why in ineligible)))


def mem_factor(avail_mb, need_gb):
    """1.0 with >= 1.5x the job's memory free; falls steeply (to 0.1 at exactly need) below that,
    because a worker that starts swapping is many times slower (hp: tsc 26 min vs 77 s)."""
    if avail_mb is None or not need_gb:
        return 1.0
    r = max(0.0, min(1.0, (avail_mb / 1024.0 - need_gb) / (0.5 * need_gb)))
    return 0.1 + 0.9 * r * r


def cpu_share(load, ncpu, cls):
    """Fraction of the cores the job wants (JOB_CPUS) it would get: all of them when that many are
    idle, else its processor-sharing slice of the machine."""
    want = JOB_CPUS.get(cls, 2)
    idle = max(0.0, ncpu - load)
    return min(1.0, max(idle, ncpu * want / (load + want)) / want)


def cont_points(cont):
    """ev.cont (or rd-measure's curve) {n: [runs, median ratio]} -> the monotone fit [(n, slowdown)] over the
    levels with CONT_MIN+ runs: more jobs at once are never faster (noise at a low level lifts the rest)."""
    pts = []
    for k, v in (cont or {}).items():
        n = _num(k)
        if n is None or n < 1 or not isinstance(v, list) or len(v) < 2:
            continue
        r = _num(v[1])
        if _num(v[0], 0) >= CONT_MIN and r is not None and r > 0:
            pts.append((int(n), r))
    out = []
    for n, r in sorted(pts):
        out.append((n, max(r, out[-1][1]) if out else r))
    return out


def curve_slowdown(pts, n):
    """x of the usual run time at n jobs at once on the fit: 1.0 without evidence, the lowest level's below it,
    linear between levels, proportional past the highest (pessimistic: no more throughput)."""
    if not pts:
        return 1.0
    if n <= pts[0][0]:
        return pts[0][1]
    if n >= pts[-1][0]:
        return pts[-1][1] * n / pts[-1][0]
    for (n0, s0), (n1, s1) in zip(pts, pts[1:]):
        if n <= n1:
            return s0 + (s1 - s0) * (n - n0) / (n1 - n0)


def slowdown(host, n):
    return curve_slowdown(cont_points(ev(host).get("cont")), n)


def knee(curve_fn, cap, gain=KNEE_GAIN):
    """-> (base, top) over 1 .. cap (see CONT_MIN); shared by apply_curve and rd-measure."""
    cap = max(1, int(cap))
    thr = {n: n / curve_fn(n) for n in range(1, cap + 1)}
    base = next((n for n in range(2, cap + 1) if thr[n] < thr[n - 1] * (1 + gain)), cap + 1) - 1
    best = max(thr.values())
    top = max(n for n in thr if thr[n] >= KNEE_TOP * best)
    return max(1, base), top


def cont_aware(host):
    return _num((host.cfg or {}).get("rr_cont_aware"), 1) != 0


def apply_curve(host):
    """The worker's learned base slots and ceiling into its cfg (the runner header's slots_base / conc_max):
    base clamped to 2 .. fleet max_slots, top never above max_slots. No curve, or rr_cont_aware 0: unchanged."""
    cfg = host.cfg
    if cfg is None or not cont_aware(host):
        return
    pts = cont_points(ev(host).get("cont"))
    ms = _num(cfg.get("rr_slots"))
    if not pts or ms is None or ms < 1:
        return
    cap = int(ms)
    base, top = knee(lambda n: curve_slowdown(pts, n), cap, _num(cfg.get("rr_knee_gain"), KNEE_GAIN))
    cfg["rr_slots_base"] = max(min(2, cap), min(base, cap))
    cfg["rr_conc_max"] = top


def slot_cap(host):
    """The slots the runner may hand out at all: the probe's slots_cap (share level, slots.cap) lowered by the
    learned ceiling (cfg rr_conc_max), as the runner's share_gate applies the header's conc_max."""
    cap = max(0, int(_num((host.probe or {}).get("slots_cap"), 1)))
    cm = _num((host.cfg or {}).get("rr_conc_max"))
    return min(cap, int(cm)) if cm is not None and cm >= 1 else cap


def holder_typ(host):
    """A slot holder's (or waiter's) typical slot hold here (not yet x QUEUE_OVERRUN_X): the worker's median
    completed hold (prepare + command; probe ev.hold), else its median command (ev.all), else the default."""
    e = ev(host)
    for key in ("hold", "all"):
        n, m = (e.get(key) or [0, None])[:2]
        if _num(n, 0) >= OWN_MIN and _num(m) is not None:
            return _num(m)
    return HOLDER_COST_S / max(0.01, host.speed)


def spare_room(host):
    """The runner's spare_room() on the probe's readings: free memory % >= rr_spare_min_free_pct and 1-min
    load per CPU <= rr_spare_max_load. None without a reading: no room (the runner fails safe the same way)."""
    p, cfg = host.probe or {}, host.cfg or {}
    fp, load, ncpu = _num(p.get("mem_free_pct")), _num(p.get("load1")), _num(p.get("ncpu"))
    if fp is None or load is None or not ncpu:
        return None
    return fp >= _num(cfg.get("rr_spare_min_free_pct"), 25) and load / ncpu <= _num(cfg.get("rr_spare_max_load"), 1.5)


def spare_gap(host):
    """-> (refill limit, seconds left) while the worker's spare-slot growth gap runs (rr_runner.pl spare_gate:
    inside rr_spare_gap_s of the last growth a spare admission only refills up to the stamped busy count, the
    probe's spare_busy, stamped spare_age_s ago), else None: the gap is over, off (0), or the probe has no
    stamp (an older probe or none written yet) - no gap, as the runner treats a missing stamp."""
    p, cfg = host.probe or {}, host.cfg or {}
    gap = _num(cfg.get("rr_spare_gap_s"), SPARE_GAP_S)
    age, mark = _num(p.get("spare_age_s")), _num(p.get("spare_busy"))
    if gap is None or gap <= 0 or age is None or mark is None or not 0 <= age < gap:
        return None
    return int(mark), gap - age


def slot_rule(host):
    """-> (base, limit, growth_s): how the runner hands out slots now (rr_runner.pl share_gate + take_slot +
    spare_gate). The probe's slots_cap (fleet slots scaled by the share level, under ~/rr/slots.cap); slots
    0 .. base-1 (rr_slots_base, the header's slots_base, 2 by default) always, by index; the rest only
    while the worker has spare room, and inside the spare growth gap only up to `limit` held in all (the
    stamped busy count; a refill, never a growth). growth_s: seconds until the gap lets one more spare
    slot in (None: no gap running, or nothing left to grow into)."""
    cap = slot_cap(host)
    base = _num((host.cfg or {}).get("rr_slots_base"))
    if base is None or base < 1 or base >= cap:
        return cap, cap, None
    base = int(base)
    if not spare_room(host):
        return base, base, None
    g = spare_gap(host)
    if g is None:
        return base, cap, None
    lim = min(cap, max(base, g[0]))
    return base, lim, (g[1] if lim < cap else None)


def open_slots(host):
    """How many slots the runner lets be held at once now (slot_rule): the probe's slots_cap, of which only
    rr_slots_base while the worker has no spare room (2026-11-23: the probe counted the whole cap, so a
    loaded hp holding 5 of 8 with runs waiting read as 3 free slots and queue 0), and inside the spare
    growth gap (2026-11-25) at most the stamped busy count (never below the base)."""
    return slot_rule(host)[1]


def slot_releases(host, job, now=None):
    """-> (free slots of the kind the job needs, [seconds until each held one should free]). Free = the open
    slots (open_slots) the holders leave. Each holder holds its slot for its command's median hold here
    (slots/<i>.own + the probe's hmed, else med), else this worker's typical hold, x QUEUE_OVERRUN_X, counted
    from its slot age; one past that has QUEUE_AGE_K x its age left. A heavy job with every heavy slot taken
    waits for a heavy holder: the longest-running holders are assumed to be the heavy ones (pessimistic)."""
    p, cfg = host.probe or {}, host.cfg or {}
    x = _num(cfg.get("rr_queue_overrun_x"), QUEUE_OVERRUN_X)
    k = _num(cfg.get("rr_queue_age_k"), QUEUE_AGE_K)
    now, typ = time.time() if now is None else now, holder_typ(host) * x

    def left(c, age):
        return max(k * age, c - age)
    base, n_open, _ = slot_rule(host)
    cap = slot_cap(host)
    jobs = [j for j in p.get("jobs") or [] if isinstance(j, dict)]

    def own_left(j):                     # a holder whose own command has a median here: its end, else None
        c, st = _num(j.get("hmed")) or _num(j.get("med")), _num(j.get("start"))
        return left(c * x, max(0.0, now - st)) if c is not None and st is not None else None
    held = p.get("held")
    if isinstance(held, list):
        # [slot, age] per held slot: each holder's end by its own command (jobs[], by slot), else its age
        # at the typical hold, else half the typical hold
        by_slot = {int(_num(j.get("slot"))): j for j in jobs if _num(j.get("slot")) is not None}
        ends = []
        for h_ in held:
            if not (isinstance(h_, list) and h_ and _num(h_[0]) is not None):
                continue
            i, age = int(_num(h_[0])), _num(h_[1]) if len(h_) > 1 else None
            e = own_left(by_slot[i]) if i in by_slot else None
            ends.append((i, e if e is not None else left(typ, age) if age is not None else typ / 2.0))
        # only the holders of open slots free one for us (the runner tries slots 0 .. open-1): free base
        # slots with the spare ones held is a free worker; a spare holder's end opens nothing while the
        # room is shut. The heavy lock is any holder's, open slot or not - one past the learned ceiling too.
        rel_all = sorted(e for _, e in ends)
        ends = [(i, e) for i, e in ends if i < cap]   # past the ceiling: never a regular slot for us
        if n_open <= base:
            rel = sorted(e for i, e in ends if i < n_open)
            free = n_open - len(rel)
        else:
            # spare slots open (inside the growth gap: by count, up to n_open held): the free base slots
            # (by index, never gated), then the free spare indexes while the held count stays <= n_open;
            # any holder's end frees one (a base index, or a refill under the count)
            rel = rel_all
            nb = sum(1 for i, _ in ends if i < base)
            fb = max(0, base - nb)
            free = fb + max(0, min(cap - base - (len(ends) - nb), n_open - len(ends) - fb))
    else:                                # an older probe: every holder, ages of all of them (oldest first)
        busy = max(0, int(_num(p.get("slots_busy"), 0)))
        ages = sorted((a for a in (_num(x_) for x_ in p.get("ages") or []) if a is not None), reverse=True)
        rel = [e for e in (own_left(j) for j in jobs) if e is not None]
        for a in ages[len(rel):]:
            if len(rel) >= busy:
                break
            rel.append(left(typ, a))
        rel += [typ / 2.0] * max(0, busy - len(rel))
        rel = rel_all = sorted(rel[:busy]) if busy else []
        free = n_open - busy
    if job["cls"] == "heavy" and p.get("heavy_cap") is not None:
        hfree = int(_num(p.get("heavy_cap"), 0) - _num(p.get("heavy_busy"), 0))
        if hfree <= 0:
            hb = max(0, int(_num(p.get("heavy_busy"), 0)))
            return 0, (rel_all[-hb:] if hb and rel_all else [typ / 2.0] * hb)
        free = min(free, hfree)
    return max(0, free), rel


def runs_before(host, job):
    """The runs waiting there that get a slot before this job would (rr_runner.pl waiters_ahead)."""
    p = host.probe or {}
    if job.get("priority"):
        return 0
    if job["cls"] == "browser" and "browser_ahead" in p:
        return p["browser_ahead"]
    if _f(host.entry, "short_first") and host.guess and isinstance(p.get("wait_scores"), list):
        return sum(1 for s in p["wait_scores"] if _num(s, 0.0) <= min(host.guess[0], WAIT_LONG_S))
    return p.get("waiting")


TIGHT_MEM_X = 0.6    # a job that needs more than this share of a worker's RAM starts only once the others there end


def tight(host, job):
    mem_gb = mem_total_gb(host)
    return bool(mem_gb) and job["need_gb"] > TIGHT_MEM_X * mem_gb


def queue_wait(host, job, ahead=None, now=None):
    """Seconds until this job gets a slot here, with `ahead` runs (default: the probe's waiters) served
    first, each holding its slot for this worker's typical hold (x QUEUE_OVERRUN_X): the free open slots
    now, then the open slots' holders' releases (slot_releases). None: no slot of its kind exists.
    A job that is tight there waits for every holder, and smaller waiters behind it pass it meanwhile: the whole
    line counts, one after another."""
    import heapq
    free, rel = slot_releases(host, job, now)
    if ahead is None:
        ahead = runs_before(host, job)
    ahead = max(0, int(_num(ahead, 0)))
    heap = [0.0] * free + list(rel)
    _, lim, grow = slot_rule(host)
    if grow is not None and job["cls"] != "heavy":
        # inside the spare growth gap: one more spare slot when it ends, then one per gap up to the cap
        # (a heavy job also needs a heavy slot: its estimate keeps to the holders' ends, pessimistic)
        gap = _num((host.cfg or {}).get("rr_spare_gap_s"), SPARE_GAP_S)
        cap = slot_cap(host)
        heap += [grow + k * gap for k in range(cap - lim)]
    if not heap:
        return None
    heapq.heapify(heap)
    typ = holder_typ(host) * _num((host.cfg or {}).get("rr_queue_overrun_x"), QUEUE_OVERRUN_X)
    if rel and tight(host, job):
        return max(rel) + typ * max(ahead, int(_num((host.probe or {}).get("waiting"), 0)))
    for _ in range(ahead):
        heapq.heappush(heap, heapq.heappop(heap) + typ)
    return heap[0]


def score(host, job, cfg=None, model=None):
    """-> (eta seconds or None when the host cannot take the job at all now, free slots). Lower is
    better. Sets host.state (down/off/paused/drained/busy/low-mem/free) and, with an eta, host.eta and its parts:

        eta = setup + queue + rank + rtt + risk     (risk: plan() adds it once every host is scored)
        run = Model.predict / (cpu_share * mem_factor)   (the evidence's run at the load seen now: pred_s)
        rank = run, or the pessimistic run (Model.predict_hi) when the estimate is not this worker's
               own median of the command (uncertain); a slow worker (slow_why) always ranks on it
        queue = 0 with more open slots of the job's kind (open_slots: the share/slots.cap cap, only
                rr_slots_base of it without spare room) than runs already waiting there (probe "waiting"),
                else queue_wait: when a slot frees after those waiters got theirs
        overloaded (load1 / ncpu >= rr_overload_ratio): busy with queue 0
        run = Model.predict / (cpu_share x mem_factor), x load1 / ncpu when overloaded; with
            rr_cont_aware (default) the larger of that and Model.predict x slowdown at
            min(busy + waiting + 1, slot_cap) / mem_factor
    The worker's learned base and ceiling (apply_curve) are set first, so the slot counts follow them.
    """
    cfg = cfg or {}
    p = host.probe
    host.eta = host.run_s = host.setup_s = host.queue_s = host.pred_s = host.run_hi = None
    host.risk_s, host.src, host.overloaded, host.ahead, host.free = 0.0, None, False, 0, 0
    if p is None:
        host.state = "down"
        return None, 0
    if p.get("share") == "off":          # the owner paused this worker: no new jobs
        host.state = "off"
        return None, 0
    if slot_cap(host) == 0:              # drained (slots.cap 0): the runner refuses every new job; the jobs
        host.state = "drained"           # still running there must not read as slots about to free
        return None, 0
    if p.get("paused"):                  # a Mac whose own apps need the memory now: its runner refuses
        host.state = "paused"
        return None, 0
    apply_curve(host)
    # the runs already waiting there take the open slots first (2026-11-23: ethanair, share medium = 3 slots,
    # read as free with 18 runs waiting, so every client kept sending it more)
    free, _ = slot_releases(host, job)
    waiting = max(0, int(_num(runs_before(host, job), 0)))
    free = max(0, free - waiting)
    host.free = free
    mem = _num(p.get("mem_avail_mb"))
    room = _num(p.get("mem_room_mb"))    # share level RAM cap / the Mac's free-memory floor, when it has one
    if room is not None:
        mem = room if mem is None else min(mem, room)
    if mem is not None and mem < job["need_gb"] * 1024:
        host.state = "low-mem" if free > 0 else "busy"
        return None, free
    load, ncpu = _num(p.get("load1"), 0.0), _num(p.get("ncpu"), 1.0) or 1.0
    model = model or Model([host], job, cfg)
    host.pred_s, host.src = model.predict(host)
    per_cpu = load / ncpu
    over = _num(cfg.get("rr_overload_ratio"), OVERLOAD_RATIO)
    loaded = over > 0 and per_cpu >= over
    overloaded = free > 0 and loaded
    aware = cont_aware(host)
    host.eff = max(0.01, cpu_share(load, ncpu, job["cls"]) * mem_factor(mem, job["need_gb"]))
    # the load evidence's run multiplier; the learned curve replaces it only when worse (max, never a
    # product). The overload term stays whole: load / ncpu alone never beats 1 / cpu_share once load > ncpu.
    # Aware, it follows the load alone: a learned ceiling that takes the free slot must not drop it.
    x = (max(1.0, per_cpu) if aware and loaded else per_cpu if overloaded else 1.0) / host.eff
    if aware:
        n_after = max(1, min(int(_num(p.get("slots_busy"), 0)) + waiting + 1, slot_cap(host)))
        x = max(x, slowdown(host, n_after) / max(0.01, mem_factor(mem, job["need_gb"])))
    host.run_s = host.pred_s * x
    host.run_hi = model.predict_hi(host, host.pred_s, host.src) * x
    host.setup_s = setup_s(host)
    host.setup_state = setup_state(host)
    # rd_run sends it as spred_s (runs.log), setup_over's reference - only for a placement that expected a
    # cold setup: a warm estimate whose run then installed (a lockfile the probe did not see) is a warm
    # misprediction, and would inflate the worker's cold factor
    host.setup_base = setup_base(host) if host.setup_state == "cold" else None
    if overloaded:
        # oversubscribed: held off like a busy worker (ranked after the free ones), its compute
        # slower in proportion to the overload (x above), so it only gets a job when it still finishes first
        host.overloaded = True
        host.state, host.queue_s = "busy", 0.0
    elif free > 0:
        host.state, host.queue_s = "free", 0.0
    else:
        host.state = "busy"
        host.ahead = waiting
        host.queue_s = queue_wait(host, job)
        if host.queue_s is None:         # no slot of its kind here at all (a drained worker): no eta
            return None, free
    well_known = host.src == "own" and len(Model.own(host)) >= OWN_MIN
    host.rank_s = host.run_s if well_known else max(host.run_s, host.run_hi)
    # rtt capped: a cold ssh master's one-off handshake (~2 s over a relay) is not the link's latency
    host.eta = host.setup_s + host.queue_s + host.rank_s + min(host.rtt or 0.0, RTT_CAP_S)
    return host.eta, free


def add_risk(hosts):
    """eta += p_infra x (time lost + a rerun on the best other worker): an unreliable worker loses
    only when that actually costs, and wins again as its record improves."""
    base = {h.name: h.eta for h in hosts if h.eta is not None}
    for h in hosts:
        if h.eta is None:
            continue
        alts = [v for n, v in base.items() if n != h.name]
        rerun = min(alts) if alts else base[h.name]
        h.p_infra = p_infra(h)
        h.risk_s = h.p_infra * (h.setup_s + 0.5 * h.run_s + rerun)
        h.eta += h.risk_s


# ---------------------------------------------------------------------------- deps stamps

def _sha_files(top, names):
    """rr_runner.pl sha_files(): each name (repo-relative) + NUL, then its bytes when it is a file."""
    import hashlib
    h = hashlib.sha256()
    for n in names:
        h.update(n.encode("utf-8", "surrogateescape") + b"\0")
        p = os.path.join(top, n)
        if os.path.isfile(p):
            with open(p, "rb") as f:
                h.update(f.read())
    return h.hexdigest()


def _pnpm_inputs(top, rel):
    """rr_runner.pl pnpm_deps()'s second digest's files: every package.json below the deps dir and every
    file under its patches/ (never inside node_modules or .git), then pnpm-workspace.yaml and .pnpmfile.cjs
    - as the mirror holds them: HEAD's files (the runner's checkout) and what the overlay ships over it
    (build_overlay: files changed against HEAD and untracked-not-ignored ones, regular files only - never
    a symlink or an ignored file). None when git cannot list them."""
    pre = rel + "/" if rel else ""
    lists = []
    for args in (["ls-tree", "-r", "--name-only", "-z", "HEAD"], ["diff", "--name-only", "--no-renames", "-z", "HEAD"],
                 ["ls-files", "-z", "-o", "--exclude-standard"]):
        try:
            p = subprocess.run(["git", "-C", top] + args + ["--", rel or "."], capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if p.returncode != 0:
            return None
        lists.append([os.fsdecode(x) for x in p.stdout.split(b"\0") if x])
    head, changed, untracked = lists
    changed = set(changed)
    tracked = [n for n in head if n not in changed]                  # the checkout's own files
    untracked = untracked + sorted(changed)                         # the overlay: regular files only
    there = lambda n, t: os.path.isfile(os.path.join(top, n)) and (t or not os.path.islink(os.path.join(top, n)))  # noqa: E731
    names = set()
    for n, t in [(n, True) for n in tracked] + [(n, False) for n in untracked]:
        parts = n[len(pre):].split("/")
        wanted = parts[-1] == "package.json" or (parts[0] == "patches" and len(parts) > 1) \
            or n[len(pre):] in ("pnpm-workspace.yaml", ".pnpmfile.cjs")
        if n.startswith(pre) and wanted and not {"node_modules", ".git"} & set(parts[:-1]) and there(n, t):
            names.add(n)
    return sorted(names, key=lambda n: n.encode("utf-8", "surrogateescape"))


def _pnpm_version(pkg_json):
    """rr_runner.pl pnpm_version(): package.json's packageManager pnpm@x.y.z, else PNPM_DEFAULT."""
    try:
        with open(pkg_json, "rb") as f:
            pm = json.loads(f.read()).get("packageManager")
    except (OSError, ValueError, AttributeError):
        pm = None
    m = re.match(r"^pnpm@(\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?)(?:\+[0-9A-Za-z.]+)?\n?\Z", pm) if isinstance(pm, str) else None
    return m.group(1) if m else pnpm_default()


def deps_shas(top, dirs):
    """Per deps dir the runner installs (rr_runner.pl deps(): an npm lockfile - npm-shrinkwrap.json, else
    package-lock.json, never a symlink - else a pnpm-lock.yaml; with a package.json):
        [rel, sha, "npm"]                  sha: the digest sha_files() puts first in its deps stamp
        [rel, sha, "pnpm", ws_sha, ver]    + pnpm_deps()'s second digest and the pnpm version
    the parts of the runner's full stamp this machine knows (the worker adds its `node -v`: the probe).
    A pnpm dir whose other parts cannot be had is [rel, sha] (the probe then guesses on the digest)."""
    out = []
    for rel in dirs:
        d = os.path.join(top, rel) if rel else top
        pre = rel + "/" if rel else ""
        if not os.path.isfile(os.path.join(d, "package.json")):
            continue
        lock = next((n for n in ("npm-shrinkwrap.json", "package-lock.json") if os.path.isfile(os.path.join(d, n))), None)
        if lock:
            if not os.path.islink(os.path.join(d, lock)):
                out.append([rel, _sha_files(top, [pre + n for n in (lock, "package.json", ".npmrc")]), "npm"])
            continue
        if not os.path.isfile(os.path.join(d, "pnpm-lock.yaml")) or os.path.islink(os.path.join(d, "pnpm-lock.yaml")):
            continue
        row = [rel, _sha_files(top, [pre + n for n in ("pnpm-lock.yaml", "package.json", ".npmrc")])]
        ws, ver = _pnpm_inputs(top, rel), _pnpm_version(os.path.join(d, "package.json"))
        out.append(row + (["pnpm", _sha_files(top, ws), ver] if ws is not None and ver else []))
    return out


# ---------------------------------------------------------------------------- local memory

def local_free_gb():
    """Available memory on this machine in GB (None when unknown)."""
    try:
        if sys.platform.startswith("linux"):
            with open("/proc/meminfo") as f:
                m = re.search(r"^MemAvailable:\s*(\d+)", f.read(), re.M)
            return int(m.group(1)) / 1048576.0 if m else None
        lvl = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.memorystatus_level", "hw.memsize"],
                             capture_output=True, text=True, timeout=5).stdout.split()
        return int(lvl[1]) / 1073741824.0 * int(lvl[0]) / 100.0 if len(lvl) == 2 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


# ---------------------------------------------------------------------------- plan

class Plan:
    def __init__(self, hosts, pool, local_after_s=None, ineligible=()):
        self.hosts, self.pool, self.local_after_s = hosts, pool, local_after_s
        self.ineligible = list(ineligible)   # [(Host, why)]: never tried (eligibility())
        self.home, self.rcache = None, None   # the pool result cache (plan(rcache=))
        self.away = []               # workers that are down: left out of hosts (plan())
        self.self_skip = []          # [(name, why)]: this machine's own worker, sharing off here (load_workers)


def pick_hosts(cfg, force=None, skipped=None):
    """-> (hosts, pool): every candidate Host (unordered) and whether this is a real pool (2+). skipped:
    as load_workers (this machine's own worker, left out while its sharing is off here)."""
    skipped = [] if skipped is None else skipped
    workers = load_workers(cfg, skipped)
    if not workers:
        hosts = [Host("mini", dict(cfg))]
    else:
        hosts = [host_for(cfg, w) for w in workers]
    pooled = len(hosts) >= 2         # before --not: one worker left is still planned as the pool (probed,
    avoid = cfg.get("rr_not") or []  # and a heavy / db job still never falls back to this machine)
    if avoid:
        if not workers:
            raise ValueError("--not needs the fleet's workers (fleet.json is missing or unusable here)")
        hosts = without(cfg, hosts, avoid, force)
    if force:
        sel = [h for h in hosts if force in (h.name, h.cfg.get("host"))]
        if not sel:
            raise ValueError("no worker named %r (have: %s%s)" % (force, ", ".join(h.name for h in hosts),
                             "; %s is this machine itself: %s" % (force, skipped[0][1])
                             if any(force in (_f(w, "name"), _f(w, "alias")) for w, _ in skipped) else ""))
        return sel, False
    return hosts, pooled


def without(cfg, hosts, avoid, force=None):
    """hosts less the ones `rrun --not` / RRUN_NOT names (by name or ssh alias). A name no fleet machine has
    is refused (a typo must not silently keep nothing off), as is a list that leaves no worker."""
    known = {n for h in hosts for n in (h.name, h.cfg.get("host"))}
    try:
        import rd_fleet
        known |= {_f(m, k) for m in rd_fleet.load(cfg) for k in ("name", "alias")}
    except Exception:       # no usable fleet.json: only the hosts above are known
        pass
    bad = [n for n in avoid if n not in known]
    if bad:
        raise ValueError("--not: no worker named %r (have: %s)" % (bad[0], ", ".join(h.name for h in hosts)))
    if force and any(force in (h.name, h.cfg.get("host")) and (h.name in avoid or h.cfg.get("host") in avoid)
                     for h in hosts):
        raise ValueError("--host %s and --not %s contradict each other" % (force, ",".join(avoid)))
    left = [h for h in hosts if h.name not in avoid and h.cfg.get("host") not in avoid]
    if not left:
        raise ValueError("--not %s leaves no worker" % ",".join(avoid))
    return left


def pool_node_major(cfg):
    """fleet.json's declared pool node major (rd_fleet.pool_node_major), else None."""
    try:
        import rd_fleet
    except ImportError:
        return None
    return rd_fleet.pool_node_major(cfg)


def home_of(hosts):
    """The fleet's home worker among hosts (it keeps the pool result cache), else None."""
    return next((h for h in hosts if "home" in (_f(h.entry, "roles") or [])), None)


def slow_wins(s, best, cfg=None):
    """True when slow worker s (its eta on its pessimistic run) beats `best` (the best other worker's
    eta, None = there is none) by rr_slow_gain_ratio (0.25) of it plus rr_slow_gain_s (15 s)."""
    cfg = cfg or {}
    if best is None:
        return True
    gain = _num(cfg.get("rr_slow_gain_ratio"), SLOW_GAIN_RATIO) * best + _num(cfg.get("rr_slow_gain_s"), SLOW_GAIN_S)
    return s.eta <= best - gain


def rank(hosts, cfg, pool):
    """Candidates (eligible) -> the order to try: every worker that can take the job now (free or
    queued, with an eta) by its predicted FINISH (queue wait + setup + run), so a busy worker whose
    queue clears soon beats a free slow one and a free fast one beats waiting. A slow worker (over its
    max_cost_s) comes first only when it wins by the margin (slow_wins), else after the others. Then
    workers with no eta (busy with no slot of the kind / short of memory), down, off or paused (refuses:
    73). An optional worker (someone's own Mac, a nice addition) ranks on its eta + rr_optional_margin
    (15 %): it goes before a regular worker only when it finishes clearly sooner, never on a tie. This
    machine's own worker (is_own: sharing on here) goes FIRST while it has a free slot of the job's kind
    (and is not slow); full, it competes on its eta with no margin, optional or not - nothing is copied to
    another machine - and wins a tie (owner 2026-11-21: own worker first, overflow to the pool)."""
    om = _num(cfg.get("rr_optional_margin"), OPTIONAL_MARGIN)
    margin = lambda h: optional(h) and not is_own(h)  # noqa: E731
    by_eta = lambda h: ((h.eta * (1 + om) if margin(h) else h.eta), not is_own(h), margin(h), h.rtt or 0)  # noqa: E731
    live = [h for h in hosts if h.eta is not None and h.state in ("free", "busy")]
    fast = sorted((h for h in live if not h.slow), key=by_eta)
    best = fast[0].eta if fast else None
    slow = sorted((h for h in live if h.slow), key=by_eta)
    won = [h for h in slow if slow_wins(h, best, cfg)]
    cap = lambda h: _num((h.probe or {}).get("slots_cap"), h.cfg.get("rr_slots", 1)) * h.speed  # noqa: E731
    full = sorted((h for h in hosts if h.state in ("busy", "low-mem") and h.eta is None), key=lambda h: -cap(h))
    down = sorted((h for h in hosts if h.state == "down"), key=lambda h: -(h.cfg.get("rr_slots", 1) * h.speed))
    off = [h for h in hosts if h.state in ("off", "paused", "drained")]
    order = sorted(fast + won, key=by_eta) + [h for h in slow if h not in won] + full + down + off
    own = [h for h in fast if is_own(h) and h.state == "free"]
    return own + [h for h in order if h not in own]


def header_node_env(cfg):
    """{"RR_NODE": v} when a runner header would carry it (rd_run.ship_env: an rr_env_pass match from this
    environment), else {}: the probe resolves the run's node the runner's way (node_dir)."""
    import fnmatch
    v = os.environ.get("RR_NODE")
    ok = v is not None and any(fnmatch.fnmatchcase("RR_NODE", g) for g in cfg.get("rr_env_pass") or [])
    return {"RR_NODE": v} if ok else {}


def plan(cfg, job, slug="", deps=(), force=None, probe=None, rcache=None, fresh=False, mirrors=(), lanes=None):
    """-> Plan with hosts in the order rd_run should try them. mirrors: the runner's mirror ids of this job's
    process lanes 0, 1, ... (rd_run.probe_lanes; none = unknown: the probe reports no setup_lanes / warm_wt);
    lanes: {host key: the lane its next run takes} (default 0), the lane each host's setup is priced on.
    Probes only in a real pool (or when
    probe=True, for `rrun --where`). fresh=True (`rrun --where`): no host is skipped on its down memo. rcache (rd_cache.Shared.req()): rides on the home worker's
    probe; its answer is plan.rcache (None: no home worker, not probed, or it did not answer)."""
    skipped = []
    hosts, pool = pick_hosts(cfg, force, skipped)
    self_skip = [(_f(w, "name") or _f(w, "alias"), why) for w, why in skipped]
    if not (pool or probe):
        bad = [(h, why) for h, why in ((h, eligibility(h, job)) for h in hosts) if why]
        p = Plan([h for h in hosts if h not in dict(bad)], False, ineligible=bad)
        p.self_skip = self_skip
        return p
    home = home_of(hosts) if rcache else None
    req = {"slug": slug, "wt": list(mirrors), "deps": [list(d) for d in deps], "env": header_node_env(cfg),
           "sig": job.get("sig") or "", "cls": job["cls"],
           "kind": kind_of(job.get("sig") or ""), "fam": family_of(kind_of(job.get("sig") or "")),
           "kinds": [list(k) for k in KINDS],
           "days": int(_num(cfg.get("rr_history_days"), EV_DAYS)), "rows": int(_num(cfg.get("rr_history_rows"), EV_ROWS)),
           "isa_days": isa_days(cfg), "miss_x": _num(cfg.get("rr_miss_x"), MISS_X)}
    if _num(cfg.get("rr_cont_aware"), 1) != 0:
        req["cont"] = [CONT_RUN_MIN_S, CONT_KEY_MIN, CONT_ROWS]

    def req_for(h):
        r = dict(req, slots=h.cfg.get("rr_slots", 1))
        since = _f(h.entry, "history_since")
        if isinstance(since, int) and since > 0:
            r["since"] = since                      # rows before a hardware / config change: ignored
        r.update(heavy_fields(h), need_gb=job["need_gb"])
        if h is home:
            r["rcache"] = rcache
        return r
    probe_all(hosts, req_for, float(cfg.get("rr_probe_timeout_s", PROBE_TIMEOUT_S)), fresh=fresh)
    rc_answer = (home.probe or {}).get("rcache") if home is not None else None
    model = Model(hosts, job, cfg)
    history_guess(hosts, job, cfg)
    bad = []
    for h in hosts:
        h.lane = int((lanes or {}).get(h.cfg.get("host"), 0))
        score(h, job, cfg, model)
        if h.pred_s is None and h.probe is None:
            h.pred_s, h.src = model.predict(h)      # a down worker: still judged on its cost
        h.cost_s = h.pred_s                         # eligibility: no momentary load factor
        if _f(h.entry, "ready_only") and h.run_s is not None:
            h.cost_s = max(h.pred_s, h.run_s)       # a slow disk that is busy now makes a tiny job a long one
        h.slow = slow_why(h, h.cost_s)
        if h.slow and h.eta is not None and h.run_hi is not None and h.rank_s < h.run_hi:
            h.eta += h.run_hi - h.rank_s            # a slow worker ranks on its pessimistic run
            h.rank_s = h.run_hi
        why = eligibility(h, job, h.cost_s, probed=True)
        if not why and is_own(h) and h.probe is not None and h.probe.get("share") not in SELF_SHARE_ON:
            # the worker read the switch itself (as rd): it must agree it is on, or caps would not apply
            why = "this Mac's own worker: its runner reads sharing as %s, so its own jobs go to the pool" % (
                h.probe.get("share") or "unknown")
        if why:
            bad.append((h, why))
    bad += isa_skips(hosts, cfg, bad)
    bad += browser_skips(hosts, job, bad)
    add_risk([h for h in hosts if h not in dict(bad)])
    hosts = [h for h in hosts if h not in dict(bad)]   # never a candidate: not ranked, not a wait host
    order = rank(hosts, cfg, pool)
    # a worker that is down is no candidate while another worker could take the job (one with
    # an eta: free, or busy with a queue - not down, share-off, paused, short of memory or with no slot
    # of its kind, which are all "busy"/"low-mem" with eta None): trying it would only cost a connect
    # timeout. With no such worker it stays, tried last - a missed probe never leaves the job nowhere to
    # go while an eligible worker exists.
    away = [h for h in order if h.state == "down"] if pool else []
    if away and any(h.eta is not None and h.state in ("free", "busy") for h in order):
        order = [h for h in order if h not in away]
    else:
        away = []
    if job.get("priority"):
        order = push_first(cfg, order)
    local_after = None
    if pool and order and not any(h.state == "free" for h in order) and job.get("local_ok") and not job.get("priority") \
            and os.environ.get("RRUN_STRICT") != "1":   # strict: it may never run here, so it queues
        lf = local_free_gb()
        if lf is not None and lf > float(cfg.get("rr_local_min_free_gb", LOCAL_MIN_FREE_GB)):
            local_after = float(cfg.get("rr_local_after_s", LOCAL_AFTER_S))
    p = Plan(order, pool, local_after, bad)
    p.away = away
    p.self_skip = self_skip
    p.req = req
    p.home, p.rcache = home, rc_answer
    return p


# ---------------------------------------------------------------------------- shards

SHARD_MAX = 8                # at most this many vitest shards per run (rr_shard_max)

def shard_mode(cfg, environ=None):
    """RRUN_SHARD: "0" = never, n >= 2 = force n shards, unset/other = auto (rr_shard, default on)."""
    environ = os.environ if environ is None else environ
    v = (environ.get("RRUN_SHARD") or "").strip()
    if v.isdigit():
        return 0 if int(v) <= 1 else int(v)
    return "auto" if cfg.get("rr_shard", True) else 0


def shardable(argv, job, cwd=None, forced=False):
    """-> (True, "") when `argv` is a `vitest run` that vitest's own --shard=i/n can split, else
    (False, why). Never: db jobs, --watch, --ui, --coverage, --shard already, a json/junit reporter or
    --outputFile (machine-read output). Auto (not forced) also needs no file arguments, or only
    dirs / globs: a run of named files is small, not worth n checkouts."""
    if job.get("db") or job.get("cls") == "db":
        return False, "a DB job"
    if job.get("priority"):
        return False, "a dev push job: it runs whole on its push machine"
    i = next((k for k, a in enumerate(argv[:-1]) if os.path.basename(a) == "vitest" and argv[k + 1] == "run"), None)
    if i is None:
        return False, "not a `vitest run`"
    rest, files, flags_done, k = argv[i + 2:], [], False, 0
    while k < len(rest):
        a = rest[k]
        k += 1
        if a == "--" and not flags_done:
            flags_done = True
            continue
        if not a.startswith("-") or flags_done:
            files.append(a)
            continue
        name, eq, val = a.partition("=")
        if name in ("-w", "--watch", "--ui", "--outputFile", "--merge-reports", "--standalone") \
                or name.startswith(("--coverage", "--shard", "--outputFile.")):
            return False, "%s is set" % name
        if name in VITEST_VALUE_FLAGS and not eq and k < len(rest):
            val, k = rest[k], k + 1                       # `--project x`: x is no file filter
        if name == "--reporter" and re.search(r"json|junit|blob", val):
            return False, "a machine-read reporter"
    if forced:
        return True, ""
    for f in files:
        if _names_file(f, cwd):
            return False, "names files / filters (%s)" % f
    return True, ""


def lane_setup_s(host, lane):
    """setup_s on process lane `lane` there: host.setup_s (scored for host.lane) unless the probe priced
    that lane's own mirror (setup_lanes)."""
    if lane == host.lane or not isinstance((host.probe or {}).get("setup_lanes"), list):
        return host.setup_s
    return setup_s(host, lane)


def shard_assign(cfg, plan, job, n=None):
    """Free workers -> [host per shard] (shard i/n runs on result[i-1]), or None when sharding would
    not help. Shares follow each worker's PREDICTED rate for this job (1 / its run_s: the evidence's
    run time at its load now), never equal slices: shards go one at a time to the worker that would
    then finish its share soonest (setup + k x run_s / n). A worker whose single shard would take
    over SHARD_SLOW_X x the fastest worker's gets none (2026-11-11: a laptop shard hit the 30-min
    cap). Auto: every free worker that can start before the best one would have FINISHED the whole
    job alone, n = sum of round(rate / lower-median rate) (>= 1, <= its free slots, <= rr_shard_max).
    A worker's k-th shard takes its k-th process lane (rd_run take_lane), so it pays the setup of that
    lane's mirror (lane_setup_s): a second shard on a worker whose lane 0 is ready may need a clone.
    Forced n: across the free workers by eta. A "shards": false worker never gets one. Auto, with this
    Mac's own worker first and free (is_own): None, the job runs there whole (own worker first)."""
    if not plan.pool:
        return None
    forced = bool(n)
    if not forced and plan.hosts and is_own(plan.hosts[0]) and plan.hosts[0].state == "free":
        return None          # this Mac's own worker is free: the whole job runs there, none to the pool
    cands = [h for h in plan.hosts if takes_shards(h)]   # never a "shards": false worker
    free = [h for h in cands if h.state == "free" and h.eta is not None]
    free.sort(key=lambda h: h.eta)
    if not free:
        if not n:
            return None
        free = [h for h in cands if h.eta is not None][:1] or cands[:1]
        if not free:
            return None
    best = free[0].eta if free[0].eta is not None else 0
    run = lambda h: h.run_s or (h.pred_s or 60.0)                               # noqa: E731
    setup = lambda h, j=0: (lane_setup_s(h, h.lane + j) or 0.0) + min(h.rtt or 0, RTT_CAP_S)   # noqa: E731
    elig = [h for h in free if h is free[0] or setup(h) < best]
    fastest = min(run(h) for h in elig)
    elig = [h for h in elig if run(h) <= SHARD_SLOW_X * fastest]
    slots = lambda h: max(1, int(h.free if h.free is not None else                 # noqa: E731  score()'s count;
                                 slot_cap(h) - _num((h.probe or {}).get("slots_busy"), 0)))
    if not n:
        if len(elig) < 2:
            return None
        rates = sorted(1.0 / run(h) for h in elig)
        med = rates[(len(rates) - 1) // 2]               # lower median: 2 hosts -> the slower
        n = sum(max(1, min(slots(h), int((1.0 / run(h)) / med + 0.5))) for h in elig)
        n = min(n, max(2, int(cfg.get("rr_shard_max", SHARD_MAX))))
        cap = slots
    else:
        cap = lambda h: n                                                      # noqa: E731
    k = {h.name: 0 for h in elig}
    for _ in range(n):
        # a "cold_ok": false worker never gets a shard on a lane whose mirror would install
        # (no setup_lanes: only the lane the probe's guess is about)
        lane_ok = [h for h in elig if _f(h.entry, "cold_ok") is not False
                   or (setup_state(h, h.lane + k[h.name]) != "cold"
                       and (k[h.name] == 0 or isinstance((h.probe or {}).get("setup_lanes"), list)))]
        if not lane_ok:
            break
        open_ = [h for h in lane_ok if k[h.name] < cap(h)] or lane_ok
        # its (k+1)-th shard runs on the next process lane there, with that lane's mirror's setup
        h = min(open_, key=lambda x: (max(setup(x, j) for j in range(k[x.name] + 1)) + (k[x.name] + 1) * run(x) / n,
                                      x.eta))
        k[h.name] += 1
    hs = [h for h in elig if k[h.name]]
    if len(hs) < 2 and not forced:
        return None
    return [h for h in hs for _ in range(k[h.name])]


def shard_summary(texts):
    """vitest summaries ("Test Files  1 failed | 3 passed (4)", "Tests  ...") of each shard's
    output -> merged lines in the same shape ([] when no shard printed one)."""
    tot = {}
    ansi = re.compile(r"\x1b\[[0-9;]*m")
    for t in texts:
        seen = set()
        for line in reversed(ansi.sub("", t).splitlines()):    # the last summary of each shard
            m = re.match(r"^\s*(Test Files|Tests)\s+(.*?)\s*\((\d+)\)\s*$", line)
            if not m or m.group(1) in seen:
                continue
            seen.add(m.group(1))
            d = tot.setdefault(m.group(1), {"total": 0})
            d["total"] += int(m.group(3))
            for cnt, word in re.findall(r"(\d+)\s+([a-z]+)", m.group(2)):
                d[word] = d.get(word, 0) + int(cnt)
    out = []
    for key, pad in (("Test Files", " "), ("Tests", "      ")):
        d = tot.get(key)
        if d:
            parts = ["%d %s" % (d[w], w) for w in ("failed", "passed", "skipped", "todo") if d.get(w)]
            parts += ["%d %s" % (v, w) for w, v in sorted(d.items())
                      if w not in ("failed", "passed", "skipped", "todo", "total")]
            out.append("%s%s  %s (%d)" % (pad, key, " | ".join(parts), d["total"]))
    return out


def fmt_s(s):
    if s is None:
        return "-"
    return "%ds" % round(s) if s < 600 else "%dm" % round(s / 60.0)


def where_report(cfg, job, p, shards=None):
    """Lines for `rrun --where` (shards: shard_assign()'s list, or a why-not string, or None). Per
    worker: its free slots, the queue wait (and how many runs wait there), the run estimate and where it
    came from, setup, infra rate and the predicted finish (eta) the order is sorted on."""
    lines = ["job class: %s (needs %s GB%s%s%s)" % (job["cls"], job["need_gb"],
                                                    ", safe to repeat" if job["retry_ok"] else "",
                                                    ", never local" if job["never_local"] else "",
                                                    ", run-local %s" % job["pg"].get("image")
                                                    if job.get("pg") else "")]
    pvs = sorted(set(int(_num((h.probe or {}).get("pool_version"), 0)) for h in p.hosts if h.probe is not None))
    if pvs:      # display only: the runner's handshake (PV) is what enforces it
        lines.append("pool version: workers %s, this client %d" % ("/".join(map(str, pvs)), rd_common.POOL_VERSION))
    lines.append("%-10s %-16s %-7s %5s %9s %8s %5s %5s %9s %7s %-14s %11s %6s %7s %5s" % (
        "worker", "ssh", "state", "free", "load/cpu", "mem GB", "git", "deps", "queue", "run", "(from)", "setup",
        "infra", "finish", "share"))
    for h in p.hosts:
        pr = h.probe or {}
        free = "-" if not pr else "%d/%d" % (h.free or 0, open_slots(h))   # score's free / the open slots
        load = "-" if not pr else "%.2f" % (_num(pr.get("load1"), 0) / (_num(pr.get("ncpu"), 1) or 1))
        mem = "-" if pr.get("mem_avail_mb") is None else "%.1f" % (_num(pr["mem_avail_mb"]) / 1024)
        yn = lambda k: "-" if not pr else ("warm" if pr.get(k) else "cold")  # noqa: E731
        queue = "-" if h.queue_s is None else fmt_s(h.queue_s) + ("/%d" % h.ahead if h.ahead else "")
        run = fmt_s(h.run_s) if h.rank_s is None or h.rank_s <= h.run_s else "%s-%s" % (fmt_s(h.run_s), fmt_s(h.rank_s))
        setup = fmt_s(h.setup_s) if not pr else "%s %s" % (h.setup_state or "-", fmt_s(h.setup_s))
        lines.append("%-10s %-16s %-7s %5s %9s %8s %5s %5s %9s %7s %-14s %11s %6s %7s %5s%s" % (
            h.name[:10], str(h.cfg.get("host"))[:16], h.state, free, load, mem, yn("warm_git"),
            yn("warm_deps"), queue, run, "(%s)" % (h.src or "-"), setup,
            "-" if h.p_infra is None else "%.0f%%" % (100 * h.p_infra), fmt_s(h.eta),
            str(pr.get("share") or "-")[:5],
            "  (overloaded: held off)" if h.overloaded
            else "  (slow: %s; first only when it finishes %d%% + %ds sooner)" % (
                h.slow, round(100 * _num(cfg.get("rr_slow_gain_ratio"), SLOW_GAIN_RATIO)),
                round(_num(cfg.get("rr_slow_gain_s"), SLOW_GAIN_S))) if h.slow and h.eta is not None
            else "" if h.probe is not None or not getattr(h, "why", None) else "  (%s)" % h.why)
            + ("  (this Mac's own worker (sharing on): no transfer, wins a tie)" if is_own(h) else ""))
    for h in p.away:
        lines.append("%-10s %-16s %-7s  (%s; %snot tried)" % (
            h.name[:10], str(h.cfg.get("host"))[:16], "down", getattr(h, "why", None) or "no answer",
            "optional: " if optional(h) else ""))
    for h, why in p.ineligible:
        lines.append("%-10s %-16s %-7s  %s" % (h.name[:10], str(h.cfg.get("host"))[:16], "never", why))
    for name, why in getattr(p, "self_skip", ()):
        lines.append("%-10s %-16s %-7s  %s" % (str(name)[:10], "-", "self", why))
    if not p.hosts:
        lines.append("pick: none - " + no_eligible_msg(job, p.ineligible) + " (rrun exits 77)")
        return lines
    if isinstance(shards, list):
        cnt = {}
        for h in shards:
            cnt[h.name] = cnt.get(h.name, 0) + 1
        lines.append("shards: %d (%s)" % (len(shards), ", ".join("%s %d" % kv for kv in cnt.items())))
    elif shards:
        lines.append("shards: no (%s)" % shards)
    first = p.hosts[0]
    if first.state == "busy" and first.eta is not None and p.pool:
        lines.append("pick: %s (earliest finish ~%s: queues there about %s%s, then runs; no other worker "
                     "finishes sooner)%s" % (first.name, fmt_s(first.eta), fmt_s(first.queue_s),
                                             " behind %d waiting" % first.ahead if first.ahead else "",
                                             "" if p.local_after_s is None
                                             else "; runs on this machine after %d s of waiting" % p.local_after_s))
    elif p.local_after_s is not None:
        lines.append("pick: %s (all busy: queues there; runs on this machine after %d s of waiting)"
                     % (first.name, p.local_after_s))
    else:
        lines.append("pick: %s%s" % (first.name, " (its owner turned sharing off: nothing runs there now)"
                                     if first.state == "off"
                                     else " (its doctor drained it: nothing starts there)"
                                     if first.state == "drained"
                                     else " (its owner's Mac needs its memory now: nothing starts there)"
                                     if first.state == "paused"
                                     else (" (earliest finish ~%s)" % fmt_s(first.eta)) if p.pool and first.eta is not None
                                     else "" if p.pool or first.probe is None or first.state == "free"
                                     else " (only host: queues there)" if first.state != "down"
                                     else " (only host)"))
    if is_own(first) and first.state == "free":
        lines[-1] = "pick: %s - this Mac's own worker (sharing on): first while it has a free slot (finish ~%s)" % (
            first.name, fmt_s(first.eta))
    elif is_own(first):
        lines[-1] += " - this Mac's own worker (sharing on)"
    return lines


# ---------------------------------------------------------------------------- bench

# Fixed single-thread CPU workload (perl, no deps); prints seconds, writes ~/rr/speed when asked.
BENCH = r'''
use strict; use warnings; use Time::HiRes qw(time); use Digest::SHA qw(sha256);
my $R = $ENV{RR_ROOT} || "$ENV{HOME}/rr";
my ($ref, $iters) = @ARGV;
my $t = time; my $x = "rrun-bench" x 100; my %h;
for my $i (1 .. $iters) { $x = sha256($x . $i); $h{$i % 4096} = substr($x, 0, 8); if ($i % 20000 == 0) { my @s = sort keys %h } }
my $s = time - $t;
my $speed = sprintf("%.3f", $ref / ($s || 0.001));
mkdir $R, 0700 unless -e $R || -l $R;    # a fresh worker (a new Mac) has no ~/rr until its first run
if (-d $R && !-l $R) { my $tmp = "$R/.speed.$$"; if (open(my $f, ">", $tmp)) { print $f "$speed\n"; close $f; rename $tmp, "$R/speed" } }
printf "%.3f %s\n", $s, $speed;
'''
BENCH_ITERS = 4000000


def bench(cfg, force=None):
    """`rrun --bench`: run the CPU benchmark on every worker (or --host), store ~/rr/speed there."""
    try:
        hosts, _ = pick_hosts(cfg, force)
    except ValueError as e:
        note(str(e))
        return 2
    ref = float(cfg.get("rr_bench_ref_s", BENCH_REF_S))
    rc = 0
    for h in hosts:
        cmd = ssh_base() + [h.cfg["host"], "%sexec /usr/bin/perl -e %s %s %d" % (
            remote_env(h.cfg), shlex.quote(BENCH), shlex.quote(str(ref)),
            int(cfg.get("rr_bench_iters", BENCH_ITERS)))]
        try:
            p = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=600)
            out = p.stdout.decode().split() if p.returncode == 0 else []
        except (OSError, subprocess.TimeoutExpired):
            out = []
        if len(out) == 2:
            print("%-10s %8ss  speed %s" % (h.name, out[0], out[1]))
        else:
            print("%-10s unreachable / failed" % h.name)
            rc = 1
    return rc
