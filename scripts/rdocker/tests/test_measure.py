"""share/rd-measure.py and rd_logcache (2026-11-24): the online rule (started / warm rows only, a refusal
is no capacity), UTC and local runs.log stamps, the interrupted-runs and worker-contention sections, and
the persistent log cache (merge never loses a line; an unreachable machine is read from the copy)."""
import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rdmods  # noqa: E402

import rd_logcache  # noqa: E402

_spec = importlib.util.spec_from_file_location("rd_measure", os.path.join(rdmods.STAGE, "share", "rd-measure.py"))
m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(m)

T0 = dt.datetime(2026, 11, 24, 10, 0).timestamp()


def stamp(t, utc=False):
    d = dt.datetime.fromtimestamp(t, dt.timezone.utc if utc else None)
    return d.strftime("%Y-%m-%dT%H:%M:%S+0000") if utc else d.astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")


def line(end, out="rc=0", prep=1.0, cmd=10.0, argv="npx tsc --noEmit", repo="dentall.1", run="r1", owner="session:a",
         cls="normal", slot=0.0, utc=False, placed=None):
    """One runs.log line; placed=None: a row from before the placement field (no `placed=`)."""
    return "%s repo=%s wt=w1 sha=s1 outcome=%s prepare_s=%s cmd_s=%s argv=%s\trun=%s owner=%s cls=%s slot_s=%s lock_s=0%s\n" % (
        stamp(end, utc), repo, out, prep, cmd, argv, run, owner, cls, slot, "" if placed is None else " placed=" + placed)


def rows(text, w="hp"):
    return m.parse_runs(text, w)


def warm(end, held):
    """A warm row: a slot held `held` s up to `end` (busy, never a completed run)."""
    return "%s repo=other.1 wt=w9 sha=s1 outcome=warm prepare_s=%s cmd_s=- argv=-\trun=- owner=- cls=normal\n" % (
        stamp(end), held)


def overlap_fixture():
    """`npx tsc --noEmit` five times alone (60 s), five times beside one warm holder (66 s), five times beside
    two (96 s): the command's median is 66, so the curve is {1: 60/66, 2: 1.0, 3: 96/66}."""
    txt = ""
    for lvl, cmd in ((1, 60.0), (2, 66.0), (3, 96.0)):
        for i in range(5):
            t = T0 + (lvl * 10 + i) * 1000
            txt += line(t, cmd=cmd, prep=0.0, run="c%d%d" % (lvl, i))
            for _ in range(lvl - 1):
                txt += warm(t + 10, cmd + 30)
    return txt


WANT_CURVE = {1: [5, 60 / 66.0], 2: [5, 1.0], 3: [5, 96 / 66.0]}


class Parse(unittest.TestCase):
    def test_utc_and_local_stamps_are_the_same_instant(self):
        a, b = rows(line(T0, utc=True)), rows(line(T0))
        self.assertEqual(a[0]["end"], b[0]["end"])
        self.assertEqual((a[0]["run"], a[0]["owner"]), ("r1", "session:a"))


def route_line(end, wall=60.0, slot=0.0, qpred=None, mvwait=None, client="abc1234", host="hp"):
    extra = "slot_s=%s lock_s=0 pred_s=10 client=%s" % (slot, client)
    if qpred is not None:
        extra += " qpred_s=%s" % qpred
    if mvwait is not None:
        extra += " mvwait_s=%s" % mvwait
    return "%s %s rrun rc=0 %ss | npx tsc\t%s\n" % (dt.datetime.fromtimestamp(end).strftime("%Y-%m-%d %H:%M:%S"),
                                                   host, wall, extra)


class Waiting(unittest.TestCase):
    def test_waiting_per_job_counts_moved_attempts_from_runs_log(self):
        """2026-11-25: waiting per submitted job = route.log slot_s + the waits of attempts that moved off a
        worker, from its runs.log `moved` rows (slot_s, else wait_s: there in both windows of a before /
        after); free but waited = placed with qpred_s 0, then > 30 s / > 120 s; --client-sha keeps one
        code revision's rows."""
        route = m.parse_route(route_line(T0, slot=0, qpred=0) + route_line(T0 + 60, slot=45, qpred=0)
                              + route_line(T0 + 120, slot=200, qpred=0, mvwait=30)
                              + route_line(T0 + 180, slot=50, qpred=40) + route_line(T0 + 240, slot=999, client="old9999"),
                              "this-mac")
        runs = rows(line(T0 + 100, out="moved", prep="-", cmd="-", slot=30.0).replace("lock_s=0", "lock_s=0 client=abc1234")
                    + line(T0 + 110, out="moved", prep="-", cmd="-").replace(" slot_s=0.0", "").replace(
                        "lock_s=0", "wait_s=90.0 client=abc1234")
                    + line(T0 + 120, out="moved", prep="-", cmd="-", slot=500.0).replace("lock_s=0", "lock_s=0 client=old9999"))
        self.assertEqual([e["rev"] for e in route][-1], "old9999")
        keep = [e for e in route if m.of_rev(e["rev"], ["abc12"])]
        w = m.waiting(keep, runs, T0 - 10, T0 + 300, ["abc12"])
        self.assertEqual((w["jobs"], w["moved_n"], w["free_placed"], w["free_waited_30"], w["free_waited_120"]), (4, 2, 3, 2, 1))
        self.assertAlmostEqual(w["slot_min"], (45 + 200 + 50) / 60.0)
        self.assertAlmostEqual(w["moved_wait_min"], (30 + 90) / 60.0)          # slot_s, else wait_s
        self.assertAlmostEqual(w["wait_min_per_job"], (295 + 120) / 60.0 / 4)
        self.assertAlmostEqual(w["route_mvwait_min"], 0.5)
        self.assertAlmostEqual(w["free_waited_min"], 245 / 60.0)
        allw = m.waiting(route, runs, T0 - 10, T0 + 300)                       # no filter: every revision
        self.assertEqual((allw["jobs"], allw["moved_n"]), (5, 3))
        self.assertFalse(m.of_rev("-", ["abc"]))


class Online(unittest.TestCase):
    def test_refusals_are_never_capacity(self):
        refusing = rows(line(T0 - 600, out="busy", prep="-", cmd="-") + line(T0 - 60, out="refused rc=69"), "x")
        self.assertFalse(m.online(m.online_index(refusing), T0))

    def test_started_row_makes_it_online_until_a_later_refusal(self):
        rs = rows(line(T0 - 1200) + line(T0 - 300, out="busy", prep="-", cmd="-"), "x")
        idx = m.online_index(rs)
        self.assertTrue(m.online(idx, T0 - 600))          # after the run, before the refusal
        self.assertFalse(m.online(idx, T0))               # its latest word is a refusal
        self.assertTrue(m.online(m.online_index(rows(line(T0 - 600, out="warm", cmd="-"), "x")), T0))
        self.assertFalse(m.online(m.online_index(rs), T0 - 1200 - m.ONLINE_S - 400))   # never on later rows alone

    def test_only_taking_work_again_clears_a_refusal(self):
        rs = rows(line(T0 - 1200) + line(T0 - 600, out="busy", prep="-", cmd="-")
                  + line(T0 - 300, out="moved", prep="-", cmd="-"), "x")
        self.assertFalse(m.online(m.online_index(rs), T0))          # a later moved row says nothing
        rs += rows(line(T0 - 100, cmd=5.0, run="again"), "x")
        self.assertTrue(m.online(m.online_index(rs), T0))

    def test_replay_never_places_on_a_refusing_worker(self):
        fleet = {"machines": [{"name": "hp", "roles": ["worker"], "max_slots": 1, "speed": 1.0},
                              {"name": "x", "roles": ["worker"], "max_slots": 4, "speed": 4.0}]}
        hp = rows(line(T0, cmd=300.0, slot=600.0, run="h1"), "hp")
        refusing = rows("".join(line(T0 - k * 300, out="busy", prep="-", cmd="-", run="b%d" % k) for k in range(1, 4)), "x")
        _, res = m.replay(hp + refusing, fleet, T0 - 3600, T0 + 60, 20.0, False)
        self.assertEqual(res, [])
        working = rows(line(T0 - 1000, cmd=5.0, run="x1") + line(T0 - 990, cmd=5.0, run="x2") + line(T0 - 980, cmd=5.0, run="x3"), "x")
        _, res = m.replay(hp + working, fleet, T0 - 3600, T0 + 60, 20.0, False)
        self.assertEqual([r["w"] for r in res], ["x"])
        tl = m.timeline(refusing, fleet, T0 - 900, T0)
        self.assertEqual(tl["util_p50"], None)            # no minute had any capacity online
        self.assertEqual(m.replay(hp, {"machines": fleet["machines"][1:]}, T0 - 3600, T0 + 60, 20.0, False), ([], []))


class Interrupted(unittest.TestCase):
    def test_kinds_hours_and_identical_successors(self):
        txt = (line(T0, out="lost rc=143", prep=0.0, cmd=3600.0, run="a", owner="session:s1")
               + line(T0 + 400, run="a2", owner="session:s1", cmd=100.0)            # same session, 5 min later
               + line(T0 + 5, out="lost rc=143", prep=0.0, cmd=60.0, argv="npm run z", run="p", owner="-")
               + line(T0 + 30, argv="npm run z", run="p2", owner="-", cmd=10.0)      # owner "-" is no session
               + line(T0 + 1000, out="interrupted rc=130", prep=0.0, cmd=1800.0, argv="npm run test:db", run="b")
               + line(T0 + 1300, argv="npm run test:db", run="b2", owner="session:other", cmd=10.0)  # other session
               + line(T0 + 2000, out="rc=143", prep=0.0, cmd=360.0, argv="npm run x", run="c")
               + line(T0 + 2000 + 700, argv="npm run x", run="c2", cmd=10.0)          # too late (> 10 min)
               + line(T0 + 3000, out="lost rc=143", prep=0.0, cmd=360.0, argv="npm run y", run="d")
               + line(T0 + 3010, out="rc=0", argv="npm run y", run="d", cmd=1.0)      # same run id: a retry, not a rerun
               + line(T0 + 4000, out="timeout rc=124", prep=0.0, cmd=7200.0, argv="npm run e", run="e"))
        route = [{"rc": 143, "wall": 500.0, "slot": 50.0, "lock": 0.0, "start": 100.0, "host": "hp"},   # start_s holds slot
                 {"rc": 130, "wall": 10.0, "slot": 20.0, "lock": 0.0, "start": None, "host": "ethanair"},
                 {"rc": 0, "wall": 10.0, "slot": 0.0, "lock": 0.0, "start": 0.0, "host": "hp"}]
        v = m.interrupted(rows(txt), route, T0 - 1, T0 + 5000)
        self.assertEqual(v["runs"], 5)
        self.assertEqual(set(v["by_kind"]), {"lost rc=143", "interrupted rc=130", "rc=143"})
        self.assertAlmostEqual(v["job_h"], 1.0 + 0.5 + 0.1 + 0.1 + 60 / 3600.0)
        self.assertEqual((v["successor_same_session"], v["successor_any_session"]), (1, 3))
        self.assertAlmostEqual(v["successor_any_session_job_h"], 1.5 + 60 / 3600.0)
        self.assertAlmostEqual(v["join_saves_same_session_job_h"], (100 + 1) / 3600.0)   # min(lost, rerun)
        self.assertAlmostEqual(v["join_saves_any_session_job_h"], (100 + 1 + 11 + 11) / 3600.0)
        self.assertEqual((v["cap_kills"], v["cap_kills_job_h"]), (1, 2.0))
        cs = v["client_side"]
        self.assertEqual((cs["runs"], sorted(cs["by_host"])), (2, ["ethanair", "hp"]))
        self.assertAlmostEqual(cs["job_h"], 400.0 / 3600)


class Contention(unittest.TestCase):
    def test_curve_per_level_and_its_knee(self):
        """The per-level curve (rd_pool's ev.cont rule) of a known 3-level overlap, and rd_pool.knee on it with
        the worker's max_slots: base 2 (3 jobs gain 3 % over 2), top = max_slots (no evidence past 3:
        flat throughput, still within 90 % of the best). The fixture has only a few runs per level."""
        fleet = {"machines": [{"name": "hp", "roles": ["worker"], "max_slots": 6}]}
        with mock.patch.object(m.rd_pool, "CONT_MIN", 5):
            c = m.contention(rows(overlap_fixture()), T0, T0 + 40000, fleet)["hp"]
        self.assertEqual(sorted(c["curve"]), [1, 2, 3])
        for n, (k, r) in WANT_CURVE.items():
            self.assertEqual(c["curve"][n][0], k)
            self.assertAlmostEqual(c["curve"][n][1], r)
        self.assertEqual(c["knee"], [2, 6])

    def test_the_worker_value_curve_takes_no_forced_run_times(self):
        """--worker-value (skip_forced): a forced run (rrun --host) still holds its slot, but its run time is
        no sample of the router's traffic - the same overlap run forced gives no curve; the warms around it
        still make the busy levels of every other run."""
        fleet = {"machines": [{"name": "hp", "roles": ["worker"], "max_slots": 6}]}
        forced = overlap_fixture().replace("lock_s=0\n", "lock_s=0 placed=forced\n")
        self.assertEqual(m.contention(rows(forced), T0, T0 + 40000, fleet)["hp"]["curve"], m.contention(
            rows(overlap_fixture()), T0, T0 + 40000, fleet)["hp"]["curve"])         # the plain report: all rows
        self.assertNotIn("hp", m.contention(rows(forced), T0, T0 + 40000, fleet, skip_forced=True))
        mixed = forced + "".join(line(T0 + 50000 + 1000 * i, cmd=60.0, prep=0.0, run="r%d" % i, placed="routed")
                                 for i in range(5))
        self.assertEqual(m.contention(rows(mixed), T0, T0 + 60000, fleet, skip_forced=True)["hp"]["curve"], {1: [5, 1.0]})

    def test_old_rows_and_new_fields_both_parse(self):
        old = rows(line(T0))[0]
        self.assertEqual((old["peak"], old["cpu"], old["wgate"]), (None, None, None))
        new = rows(line(T0).rstrip("\n") + " cpu_s=20.0 away_s=- peak_mb=812 wgate=gap\n")[0]
        self.assertEqual((new["peak"], new["cpu"], new["wgate"], new["cls"]), (812.0, 20.0, "gap", "normal"))

    def test_peak_table_and_waits_by_wgate(self):
        txt = "".join(line(T0 + i * 100, cmd=10.0, slot=30.0 if i < 2 else 0.0).rstrip("\n")
                      + " cpu_s=%s away_s=- peak_mb=%d wgate=%s\n" % (5.0 * (i + 1), 100 * (i + 1), "full" if i < 2 else "-")
                      for i in range(4))
        txt += line(T0 + 900, slot=60.0)                                   # an old row: no wgate
        rs = rows(txt)
        pk = m.peaks(rs, T0 - 1, T0 + 1000)["dentall | npx tsc --noEmit"]
        self.assertEqual((pk["n"], pk["peak_p50"], pk["peak_p90"]), (4, 300.0, 400.0))
        self.assertAlmostEqual(pk["cores_p50"], 1.5)
        self.assertEqual(m.wgates(rs, T0 - 1, T0 + 1000), {"full": {"n": 2, "slot_min": 1.0},
                                                          "(none)": {"n": 1, "slot_min": 1.0}})

    def test_eligible_idle_ignores_a_heavy_waiter_while_only_a_mini_is_idle(self):
        """hp (takes heavy) full, the mini (light / normal only) online and idle: a waiting heavy job is raw
        idle-while-waiting but not eligible; a waiting normal job is both. A worker at its knee top is no room."""
        fleet = {"machines": [{"name": "hp", "roles": ["worker"], "max_slots": 2, "speed": 1.0},
                              {"name": "mini", "roles": ["worker"], "max_slots": 2, "speed": 1.0,
                               "classes": ["light", "normal"]}]}
        hp = rows(line(T0 + 600, cmd=900.0, prep=0.0, run="a") + line(T0 + 600, cmd=900.0, prep=0.0, run="b"), "hp")
        mini = rows(line(T0 - 300, cmd=10.0, run="m"), "mini")
        lo, hi = T0 - 240, T0 + 360
        for cls, elig in (("heavy", 0), ("normal", 10)):
            waiter = rows(line(T0 + 700, cmd=10.0, prep=0.0, cls=cls, slot=900.0, run="w"), "hp")
            tl = m.timeline(hp + mini + waiter, fleet, lo, hi)
            self.assertEqual((tl["idle_while_waiting_min"], tl["eligible_idle_while_waiting_min"]), (10, elig), cls)
        tl = m.timeline(hp + mini + waiter, fleet, lo, hi, {"mini": 0})
        self.assertEqual(tl["eligible_idle_while_waiting_min"], 0)

    def test_same_command_slower_when_the_worker_is_full(self):
        txt, k = "", 0
        for i in range(4):                                # alone: 60 s each
            txt += line(T0 + i * 1000, cmd=60.0, prep=0.0, run="lo%d" % i)
        for i in range(4):                                # beside 7 long fillers: 120 s each
            t = T0 + 10000 + i * 1000
            txt += line(t, cmd=120.0, prep=0.0, run="hi%d" % i)
            for _ in range(7):
                k += 1
                txt += line(t + 10, cmd=200.0, prep=0.0, argv="sleep 1", run="f%d" % k)
        c = m.contention(rows(txt), T0 - 100, T0 + 20000)
        g = c["hp"]["groups"]["dentall | npx tsc --noEmit"]
        self.assertEqual({b: x["n"] for b, x in g["buckets"].items()}, {"<=3": 4, "7+": 4})
        self.assertAlmostEqual(g["slow_top"], 2.0)
        self.assertAlmostEqual(c["hp"]["slow_top_med"], 2.0)


WV_FLEET = {"machines": [{"name": "tv", "roles": ["worker"], "max_slots": 2, "speed": 1.0},
                         {"name": "hp", "roles": ["worker"], "max_slots": 1, "speed": 1.0}]}


def wv(runs_text_by_w, route=None, lo=T0 - 7200, hi=T0 + 7200):
    runs = [r for w, t in runs_text_by_w.items() for r in rows(t, w)]
    route = route or []
    m.join(route, runs)
    return m.worker_value(runs, route, WV_FLEET, lo, hi, "tv", "hp")


class WorkerValue(unittest.TestCase):
    """--worker-value: every attempt on the worker counts, only same-group same-window comparisons, the
    per-job counterfactual (free alternative / all full / unknown) and the verdict rule."""

    def hp_group(self, n=3, start=T0 - 3000):
        """hp runs `npx tsc --noEmit` n times (1 s setup + 10 s run, 11 s after the slot), well before T0."""
        return "".join(line(start + 100 * i, prep=1.0, cmd=10.0, run="h%d" % i) for i in range(n))

    def test_a_move_off_the_worker_is_a_pure_loss(self):
        res = wv({"tv": line(T0, out="moved", prep="-", cmd="-", slot=120.0, run="mv")})
        self.assertEqual((res["outcomes"]["moved"], res["losses"]["moved_s"]), (1, 120.0))
        self.assertEqual(res["net_s"], -120.0)

    def test_a_machine_failure_counts_in_the_rate_and_the_loss(self):
        tv = "".join(line(T0 + 100 * i, run="t%d" % i) for i in range(3)) + line(T0 + 500, out="lost rc=143", prep=2.0,
                                                                                  cmd=30.0, slot=5.0, run="t9")
        res = wv({"tv": tv, "hp": "".join(line(T0 + 100 * i, run="h%d" % i) for i in range(4))})
        self.assertEqual(res["machine_rate"]["tv"], {"attempts": 4, "machine": 1, "rate": 0.25})
        self.assertEqual(res["machine_rate"]["hp"]["rate"], 0.0)
        self.assertEqual((res["outcomes"]["machine"], res["losses"]["machine_s"]), (1, 37.0))

    def test_command_not_found_is_no_answer_never_a_fast_win(self):
        """rc 127 in 0.1 s (a worker whose setup left the tool missing) is a machine failure, not a result
        that beat hp's 11 s."""
        res = wv({"tv": line(T0, out="rc=127", prep=0.5, cmd=0.1, run="t1"), "hp": self.hp_group()})
        self.assertEqual((res["outcomes"]["machine"], res["jobs"]["n"]), (1, 0))
        self.assertAlmostEqual(res["net_s"], -0.6)

    def test_command_not_found_on_another_worker_too_is_the_commands_failure(self):
        """The same group exiting 127 on hp in the window: the command is wrong (no such bin where it ran),
        not tv's setup - a code failure on both workers, never in either failure rate."""
        hp = self.hp_group() + line(T0 - 50, out="rc=127", prep=0.5, cmd=0.1, run="h127")
        res = wv({"tv": line(T0, out="rc=127", prep=0.5, cmd=0.1, run="t1"), "hp": hp})
        self.assertEqual((res["outcomes"]["machine"], res["outcomes"]["code_fail"]), (0, 1))
        self.assertEqual((res["machine_rate"]["tv"]["machine"], res["machine_rate"]["hp"]["machine"]), (0, 0))

    def test_a_command_not_found_code_failure_is_counted_but_never_valued(self):
        """tv's 0.1 s rc=127 (hp got 127 too: the command's fault) found no tool: it is no faster than hp's
        real 226 s rc=1 run, and hp's own 127 is no comparator either."""
        hp = self.hp_group() + line(T0 - 50, out="rc=127", prep=0.5, cmd=0.1, run="h127") + line(
            T0 - 1000, out="rc=1", cmd=226.0, argv="npx tsc --noEmit", run="h1")
        res = wv({"tv": line(T0, out="rc=127", prep=0.5, cmd=0.1, run="t1"), "hp": hp})
        self.assertEqual((res["outcomes"]["code_fail"], res["jobs"]["n"], res["jobs"]["value_s"]), (1, 0, 0))
        self.assertEqual(res["net_s"], 0)

    def test_losses_off_the_compared_commands_never_make_it_keep_narrow(self):
        """A move off tv on a command it never ran to the end costs the net, not a "losing group"."""
        tv = line(T0, out="moved", prep="-", cmd="-", slot=5.0, argv="npm run lint", run="mv")
        res = wv({"tv": tv + line(T0 + 100, prep=1.0, cmd=1.0, run="t1"), "hp": self.hp_group()})
        self.assertEqual(res["group_net_s"], {"dentall | npx tsc --noEmit": 11.0 - 2.0})
        self.assertAlmostEqual(res["net_s"], 9.0 - 5.0)

    def test_the_clients_own_lock_wait_is_on_neither_side(self):
        """lock_s is the client's wait for a worktree lane, whichever worker runs the job: tv's 130 s wall
        holds 100 s of it, so tv's 30 s vs hp's 11 s after its slot / lock is -19 s."""
        tv = line(T0, prep=1.0, cmd=20.0, run="t1").replace("lock_s=0", "lock_s=100")
        route = m.parse_route(route_line(T0 + 2, wall=130.0, host="tv"), "this-mac")
        res = wv({"tv": tv, "hp": self.hp_group()}, route)
        self.assertAlmostEqual(res["jobs"]["value_s"], 11.0 - 30.0)

    def test_a_busy_comparator_gets_its_wait(self):
        """hp (the only one that ran the command) is full until 200 s after tv's arrival while another
        worker is free: hp's wait counts, it is not a free alternative at 0 s."""
        fleet = {"machines": WV_FLEET["machines"] + [{"name": "x", "roles": ["worker"], "max_slots": 2}]}
        t0 = T0 - 101
        hp = self.hp_group() + line(t0 + 200, prep=0.0, cmd=600.0, argv="npm run long", run="hlong")
        runs = rows(line(T0, prep=1.0, cmd=100.0, run="t1"), "tv") + rows(hp, "hp") + rows(
            line(T0 - 600, cmd=5.0, argv="other", run="x1"), "x")
        res = m.worker_value(runs, [], fleet, T0 - 7200, T0 + 7200, "tv", "hp")
        self.assertEqual(res["jobs"]["free_alt"], 1)
        self.assertAlmostEqual(res["jobs"]["value_s"], 200.0 + 11.0 - 101.0)

    def test_the_exact_command_is_compared_before_its_norm_group(self):
        """hp ran small.test.ts three times (5 s) and big.test.ts once (90 s): tv's big.test.ts (100 s) is
        compared with hp's big.test.ts (1 + 90 s after the slot), never with the 5 s small file."""
        hp = "".join(line(T0 - 3000 + 100 * i, cmd=5.0, argv="npx vitest run small.test.ts", run="s%d" % i) for i in range(3))
        hp += line(T0 - 2000, cmd=90.0, argv="npx vitest run big.test.ts", run="hb")
        res = wv({"tv": line(T0, cmd=100.0, argv="npx vitest run big.test.ts", run="t1"), "hp": hp})
        self.assertAlmostEqual(res["jobs"]["value_s"], 91.0 - 101.0)
        self.assertEqual(res["losses"]["worst"][0]["basis"], "exact")
        self.assertEqual(res["groups"]["dentall | npx vitest run big.test.ts"]["best"]["run_p50"], 90.0)

    def test_the_norm_group_fallback_scales_the_run_and_is_low_confidence(self):
        """No other worker ran big2.test.ts: the norm group `npx vitest run` stands in, scaled. hp runs the
        paired exact command `npx tsc --noEmit` in 10 s to tv's 20 s (ratio 0.5), so hp would take its
        setup p50 1 s + 100 x 0.5 for tv's 1 + 100 s job: -50 s, not -95 s against hp's 5 s small file."""
        hp = "".join(line(T0 - 3000 + 100 * i, cmd=5.0, argv="npx vitest run small.test.ts", run="s%d" % i) for i in range(3))
        hp += line(T0 - 2000, cmd=10.0, run="htsc")
        tv = line(T0, cmd=100.0, argv="npx vitest run big2.test.ts", run="t1") + line(T0 + 500, cmd=20.0, run="t2")
        res = wv({"tv": tv, "hp": hp})
        self.assertEqual(res["run_ratio"], {"hp": 0.5})
        g = res["groups"]["dentall | npx vitest run [norm]"]
        self.assertEqual((g["basis"], g["low_conf"]), ("norm", True))
        self.assertAlmostEqual(g["net_s"], 51.0 - 101.0)
        self.assertAlmostEqual(res["groups"]["dentall | npx tsc --noEmit"]["net_s"], 11.0 - 21.0)
        self.assertEqual(res["jobs"]["norm"], 1)

    def test_a_regret_caused_by_setup_says_setup(self):
        res = wv({"tv": line(T0, prep=100.0, cmd=10.0, run="t1"), "hp": self.hp_group()})
        x = res["losses"]["worst"][0]
        self.assertEqual((x["cause"], x["basis"]), ("setup", "exact"))
        self.assertAlmostEqual(x["value_s"], 11.0 - 110.0)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            m.print_worker_value(res, ["a", "b"])
        self.assertIn("mostly setup", buf.getvalue())
        route = m.parse_route(route_line(T0 + 2, wall=400.0, host="tv"), "this-mac")    # 289 s beyond slot / setup / run
        x = wv({"tv": line(T0, prep=1.0, cmd=10.0, run="t1"), "hp": self.hp_group()}, route)["losses"]["worst"][0]
        self.assertEqual(x["cause"], "other")

    def test_a_group_with_no_comparator_is_listed_but_never_summed(self):
        res = wv({"tv": line(T0, argv="npm run only-here", run="t1"), "hp": self.hp_group()})
        self.assertEqual((res["jobs"]["n"], res["jobs"]["known"], res["jobs"]["unknown"]), (1, 0, 1))
        self.assertEqual(res["jobs"]["value_s"], 0)
        self.assertEqual([x["group"] for x in res["no_comparison"]], ["dentall | npm run only-here"])
        self.assertNotIn("dentall | npm run only-here", res["groups"])

    def test_slower_while_another_worker_was_free_is_a_regret(self):
        """tv took 110 s submit->finish (route.log wall 130 less 20 s waited on another worker first); hp was
        free then and takes 11 s after its slot: value 11 - 110 = -99, a regret."""
        tv = line(T0, prep=1.0, cmd=100.0, run="t1")
        route = m.parse_route(route_line(T0 + 2, wall=130.0, mvwait=20.0, host="tv"), "this-mac")
        res = wv({"tv": tv, "hp": self.hp_group()}, route)
        self.assertEqual(res["outcomes"]["joined"], 1)
        self.assertEqual((res["jobs"]["free_alt"], res["jobs"]["only_free"]), (1, 0))
        self.assertEqual(res["losses"]["regrets"], 1)
        self.assertEqual(res["losses"]["worst"][0]["comparator"], "hp")
        self.assertAlmostEqual(res["losses"]["worst"][0]["value_s"], -99.0)
        self.assertAlmostEqual(res["net_s"], -99.0)
        self.assertEqual(res["groups"]["dentall | npx tsc --noEmit"]["best"]["name"], "hp")
        self.assertTrue(res["groups"]["dentall | npx tsc --noEmit"]["low_conf"])     # 1 and 3 runs < GROUP_MIN

    def test_while_every_other_worker_was_full_it_gets_the_avoided_wait(self):
        """tv's job arrives at T0 - 101 (ends T0 after 1 s setup + 100 s); hp's one slot is held by another
        command until T0 - 101 + 300: value = 300 s wait avoided + hp's 11 s - tv's 101 s = 210."""
        t0 = T0 - 101
        hp = self.hp_group() + line(t0 + 300, prep=0.0, cmd=600.0, argv="npm run long", run="hlong")
        res = wv({"tv": line(T0, prep=1.0, cmd=100.0, run="t1"), "hp": hp})
        self.assertEqual((res["jobs"]["only_free"], res["jobs"]["free_alt"]), (1, 0))
        self.assertAlmostEqual(res["jobs"]["value_s"], 210.0)
        self.assertEqual(res["losses"]["regrets"], 0)

    def test_verdict_thresholds(self):
        def res(started=40, per_day=30.0, rate_w=0.02, rate_ref=0.02, gnet=None, known=30):
            return {"worker": "tv", "reference": "hp", "outcomes": {"started": started}, "net_min_per_day": per_day,
                    "jobs": {"known": known, "n": 40},
                    "machine_rate": {"tv": {"rate": rate_w}, "hp": {"rate": rate_ref}},
                    "group_net_s": gnet if gnet is not None else {"a | x": 600.0}}
        v = lambda **k: m.wv_verdict(res(**k))[0]  # noqa: E731
        self.assertEqual(v(started=19), "INSUFFICIENT DATA")
        self.assertEqual(v(started=20), "KEEP")
        self.assertEqual(v(per_day=9.9), "DROP")
        self.assertEqual(v(per_day=10.0), "KEEP")
        self.assertEqual(v(rate_w=0.041), "DROP")              # > 2x hp's 2 %
        self.assertEqual(v(rate_w=0.04), "KEEP")
        self.assertEqual(v(known=4, per_day=-50.0), "INSUFFICIENT DATA")   # the net of 4 compared jobs says nothing
        self.assertEqual(v(known=4, rate_w=0.041), "DROP")                # ... the failure rate still does
        self.assertEqual(v(known=5, per_day=9.9), "DROP")
        verdict, why = m.wv_verdict(res(gnet={"a | x": 900.0, "a | y": -60.0, "a | z": 30.0}))
        self.assertEqual(verdict, "KEEP-NARROW")
        self.assertIn("keep only: a | x; a | z", why)


WV_FLEET3 = {"machines": WV_FLEET["machines"] + [{"name": "x", "roles": ["worker"], "max_slots": 1, "speed": 1.0}]}


def wv_fleet(fleet, runs_text_by_w, route=None, lo=T0 - 7200, hi=T0 + 7200):
    runs = [r for w, t in runs_text_by_w.items() for r in rows(t, w)]
    route = route or []
    m.join(route, runs)
    return m.worker_value(runs, route, fleet, lo, hi, "tv", "hp")


class WorkerValueHonesty(unittest.TestCase):
    """The worker-value review: cut argv, each worker's own wait, router eligibility, failed prepares in the
    slot timeline, a retried attempt charged once, 126 / 127 only on the same command, client cancellations,
    forced runs, no compared jobs and the window."""

    def hp_tsc(self, n=3):
        return "".join(line(T0 - 3000 + 100 * i, prep=1.0, cmd=10.0, run="h%d" % i) for i in range(n))

    def test_cut_argv_is_never_an_exact_match(self):
        """Two test files whose display argv share the 120-char cut: hp's 10 s file is not tv's 100 s one."""
        full = "npx vitest run --reporter=dot " + "x" * 100
        cut = full[:120] + "..."
        res = wv({"tv": line(T0, cmd=100.0, argv=cut, run="t1"),
                  "hp": "".join(line(T0 - 3000 + 100 * i, cmd=10.0, argv=cut, run="h%d" % i) for i in range(3))})
        self.assertEqual((res["jobs"]["exact"], res["jobs"]["known"]), (0, 0))
        self.assertEqual(res["jobs"]["inexact"], 1)
        self.assertEqual(res["run_ratio"], {})

    def test_the_counterfactual_uses_the_comparators_own_wait(self):
        """Both busy at tv's arrival: hp (ran the command, 11 s) frees in 300 s, x (never ran it) in 30 s.
        hp's finish is its own 300 + 11, never x's 30 + hp's 11: value 311 - 101 = 210."""
        t0 = T0 - 101
        hp = self.hp_tsc() + line(t0 + 300, prep=0.0, cmd=600.0, argv="npm run long", run="hlong")
        x = line(t0 + 30, prep=0.0, cmd=100.0, argv="other", run="x1")
        res = wv_fleet(WV_FLEET3, {"tv": line(T0, prep=1.0, cmd=100.0, run="t1"), "hp": hp, "x": x})
        self.assertAlmostEqual(res["jobs"]["value_s"], 210.0)

    def test_a_free_worker_the_router_rejects_is_no_alternative(self):
        """A guard job needs 8 GB; the 8.5 GB laptop keeps 1 GB for its OS, so the router never sends it
        there (rd_pool.eligibility). The laptop idle with a 10 s run of it is no regret: hp busy 300 s is."""
        guard = "node scripts/run-guard-tier.mjs"
        fleet = {"machines": WV_FLEET["machines"] + [{"name": "laptop", "roles": ["worker"], "max_slots": 3, "mem_gb": 8.5,
                                                      "classes": ["light", "normal", "db", "heavy"], "heavy_slots": 1}]}
        t0 = T0 - 101
        hp = "".join(line(T0 - 3000 + 100 * i, cmd=10.0, argv=guard, cls="heavy", run="h%d" % i) for i in range(3))
        hp += line(t0 + 300, prep=0.0, cmd=600.0, argv="npm run long", run="hlong")
        lap = "".join(line(T0 - 3000 + 100 * i, cmd=10.0, argv=guard, cls="heavy", run="l%d" % i) for i in range(3))
        res = wv_fleet(fleet, {"tv": line(T0, prep=1.0, cmd=100.0, argv=guard, cls="heavy", run="t1"), "hp": hp, "laptop": lap})
        self.assertEqual((res["jobs"]["free_alt"], res["losses"]["regrets"]), (0, 0))
        self.assertAlmostEqual(res["jobs"]["value_s"], 300.0 + 11.0 - 101.0)

    def test_a_slow_worker_counts_only_when_it_wins_by_the_routers_margin(self):
        """hp over its max_cost_s 60 (its run 100 s): the router puts it first only when it beats tv by 25 %
        + 15 s. hp 101 s vs tv's 110 s does not: no comparison, no regret."""
        fleet = {"machines": [WV_FLEET["machines"][0], dict(WV_FLEET["machines"][1], max_cost_s=60)]}
        hp = "".join(line(T0 - 3000 + 100 * i, cmd=100.0, run="h%d" % i) for i in range(3))
        res = wv_fleet(fleet, {"tv": line(T0, prep=10.0, cmd=100.0, run="t1"), "hp": hp})
        self.assertEqual((res["jobs"]["known"], res["losses"]["regrets"]), (0, 0))

    def test_an_abandoned_prepare_holds_its_slot(self):
        """hp's one slot spends 90 s on a prepare its client then left (abandoned-setup): a job arriving 10 s
        in waits 80 s for it, so hp's finish is 80 + 11 vs tv's 101 (-10 s), not a free 11 s (-90 s)."""
        ta = T0 - 101
        hp = self.hp_tsc() + line(ta + 80, out="abandoned-setup", prep=90.0, cmd="-", argv="npm run x", run="hab")
        res = wv({"tv": line(T0, prep=1.0, cmd=100.0, run="t1"), "hp": hp})
        self.assertAlmostEqual(res["jobs"]["value_s"], 80.0 + 11.0 - 101.0)
        self.assertEqual((res["jobs"]["free_alt"], res["losses"]["regrets"]), (0, 0))

    def test_a_retried_invocation_charges_the_failed_attempt_once(self):
        """tv's first attempt is lost after 60 s (a machine failure, 60 s lost); the retry on tv takes 30 s.
        route.log's wall (95 s, retry_s set) spans both: the result is valued on its own 30 s attempt."""
        tv = line(T0 - 40, out="lost rc=143", prep=0.0, cmd=60.0, run="t1") + line(T0, prep=0.0, cmd=30.0, run="t2")
        route = m.parse_route(route_line(T0 + 2, wall=95.0, host="tv").replace("\n", " retry_s=60.5\n"), "this-mac")
        res = wv({"tv": tv, "hp": self.hp_tsc()}, route)
        self.assertAlmostEqual(res["jobs"]["value_s"], 11.0 - 30.0)
        self.assertAlmostEqual(res["net_s"], 11.0 - 30.0 - 60.0)

    def test_another_commands_126_never_clears_a_127(self):
        """tv exits 127 on a.test.ts; hp exits 126 on b.test.ts (same norm group): tv's is still its own."""
        res = wv({"tv": line(T0, out="rc=127", prep=0.5, cmd=0.1, argv="npx vitest run a.test.ts", run="t1"),
                  "hp": line(T0 - 50, out="rc=126", prep=0.5, cmd=0.1, argv="npx vitest run b.test.ts", run="h1")})
        self.assertEqual((res["outcomes"]["machine"], res["outcomes"]["code_fail"]), (1, 0))

    def test_a_client_cancellation_is_no_machine_failure(self):
        """20 good runs and one abandoned setup on tv, none failed on hp: the abandonment is shown, but it
        is not in the failure rate nor the net, so it cannot DROP tv."""
        tv = "".join(line(T0 + 100 * i, prep=0.0, cmd=5.0, run="t%d" % i) for i in range(20))
        tv += line(T0 + 3000, out="abandoned-setup", prep=40.0, cmd="-", slot=5.0, run="tab")
        hp = "".join(line(T0 - 3000 + 100 * i, prep=0.0, cmd=10.0, run="h%d" % i) for i in range(20))
        res = wv({"tv": tv, "hp": hp})
        self.assertEqual(res["machine_rate"]["tv"], {"attempts": 20, "machine": 0, "rate": 0.0})
        self.assertEqual((res["outcomes"]["abandoned"], res["outcomes"]["abandoned_s"]), (1, 45.0))
        self.assertAlmostEqual(res["net_s"], 20 * (10.0 - 5.0))
        self.assertNotIn("machine-failure", res["why"])

    def report(self, res):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            m.print_worker_value(res, ["a", "b"])
        return buf.getvalue()

    def test_a_forced_route_line_never_lends_its_wall_to_a_routed_run(self):
        """route.log and runs.log both carry placed=: a forced rrun's wall never joins a routed row (same
        worker, pred_s and end), and a line or row without the field still joins as before."""
        row = lambda placed: rows(line(T0, run="t1", placed=placed), "tv")  # noqa: E731
        forced = route_line(T0 + 2, wall=45.0, host="tv").replace("\n", " placed=forced\n")
        for rl, placed, joins in ((forced, "routed", False), (forced, "forced", True), (forced, None, True),
                                  (route_line(T0 + 2, wall=45.0, host="tv"), "routed", True)):
            route = m.parse_route(rl, "this-mac")
            runs = row(placed)
            m.join(route, runs)
            self.assertEqual(route[0]["row"] is not None, joins, (rl, placed))

    def test_the_report_warns_only_about_rows_of_unknown_placement(self):
        """Rows from before runs.log `placed=` (an older client: `-` or no field) may be forced runs: the
        warning stays, with their count. A window of placed rows only has nothing to warn about."""
        res = wv({"tv": line(T0, run="t1") + line(T0 + 100, run="t2", placed="-"), "hp": self.hp_tsc()})
        self.assertIn("WARNING: 5 rows (2 on tv) have no placement (logged before runs.log placed=): forced runs "
                      "(rrun --host tv) among them cannot be told apart", self.report(res))
        routed = "".join(line(T0 - 3000 + 100 * i, run="h%d" % i, placed="routed") for i in range(3))
        res = wv({"tv": line(T0, run="t1", placed="routed") + warm(T0 + 50, 30), "hp": routed})
        self.assertNotIn("cannot be told apart", self.report(res))       # a warm (rd_warm) sends no placement

    def test_forced_runs_are_listed_but_never_judged(self):
        """placed=forced rows (rrun --host W / RRUN_HOST: someone chose the worker, not the router) are out of
        the verdict, the failure rates, the net and the comparisons - on W and on its comparators - but listed
        with their count and minutes. Counted, tv's forced failures would be a 20 % failure rate (DROP) and
        hp's forced 1 s runs would make hp's p50 1 s (tv's routed runs a loss)."""
        tv = "".join(line(T0 + 100 * i, prep=0.0, cmd=5.0, run="t%d" % i, placed="routed") for i in range(20))
        tv += "".join(line(T0 + 3000 + 100 * i, out="lost rc=143", prep=2.0, cmd=30.0, slot=5.0, run="f%d" % i,
                           placed="forced") for i in range(5))
        hp = "".join(line(T0 - 3000 + 100 * i, prep=0.0, cmd=10.0, run="h%d" % i, placed="routed") for i in range(3))
        hp += "".join(line(T0 - 2000 + 100 * i, prep=0.0, cmd=1.0, run="hf%d" % i, placed="forced") for i in range(4))
        res = wv({"tv": tv, "hp": hp})
        self.assertEqual(res["forced"], {"n": 5, "s": 5 * 37.0, "other_n": 4})
        self.assertEqual((res["outcomes"]["started"], res["outcomes"]["machine"]), (20, 0))
        self.assertEqual(res["machine_rate"]["tv"], {"attempts": 20, "machine": 0, "rate": 0.0})
        self.assertEqual(res["machine_rate"]["hp"]["attempts"], 3)
        self.assertAlmostEqual(res["net_s"], 20 * (10.0 - 5.0))
        self.assertEqual(res["verdict"], "KEEP")
        out = self.report(res)
        self.assertIn("forced runs (not judged; rrun --host / RRUN_HOST): 5 on tv (3m 05s), 4 on the other workers", out)
        self.assertNotIn("cannot be told apart", out)

    def test_no_compared_job_is_insufficient_data_not_drop(self):
        tv = "".join(line(T0 + 100 * i, prep=0.0, cmd=5.0, argv="npm run only-here", run="t%d" % i) for i in range(20))
        res = wv({"tv": tv, "hp": self.hp_tsc()})
        self.assertEqual(res["jobs"]["known"], 0)
        self.assertEqual(res["verdict"], "INSUFFICIENT DATA")

    def test_a_multibyte_cut_argv_is_never_an_exact_match(self):
        """The runner cuts at 120 BYTES (a split character reads back as U+FFFD): still a cut argv."""
        disp = ("npx vitest run src/" + "é" * 80).encode("utf-8")[:120].decode("utf-8", "replace") + "..."
        res = wv({"tv": line(T0, cmd=100.0, argv=disp, run="t1"),
                  "hp": "".join(line(T0 - 3000 + 100 * i, cmd=10.0, argv=disp, run="h%d" % i) for i in range(3))})
        self.assertEqual((res["jobs"]["exact"], res["jobs"]["known"], res["run_ratio"]), (0, 0, {}))

    def test_a_redacted_argv_is_no_exact_command(self):
        """`--shard=1/4` and `--shard=2/4` both log `--shard=<redacted>`: no exact match, and two 127s on it
        are not the same command."""
        sh = "npx vitest run --shard=<redacted>"
        res = wv({"tv": line(T0, cmd=100.0, argv=sh, run="t1"),
                  "hp": "".join(line(T0 - 3000 + 100 * i, cmd=10.0, argv=sh, run="h%d" % i) for i in range(3))})
        self.assertEqual((res["jobs"]["exact"], res["jobs"]["known"]), (0, 0))
        pk = "npx --package=<redacted> -c mytool"
        res = wv({"tv": line(T0, out="rc=127", prep=0.5, cmd=0.1, argv=pk, run="t1"),
                  "hp": line(T0 - 50, out="rc=127", prep=0.5, cmd=0.1, argv=pk, run="h1")})
        self.assertEqual((res["outcomes"]["machine"], res["outcomes"]["code_fail"]), (1, 0))

    def test_a_cut_heavy_argv_gets_the_worst_case_memory_need(self):
        """The guard script can sit past the cut: a cut heavy / db argv needs 8 GB, an uncut one what it says."""
        cut = "node --require=<redacted> " + "x" * 94 + "..."
        r = rows(line(T0, argv=cut, cls="heavy"))[0]
        self.assertEqual(m.wv_job(r), {"cls": "heavy", "need_gb": 8})
        self.assertEqual(m.wv_job(rows(line(T0, argv="npm run build:heavy", cls="heavy"))[0])["need_gb"], 6)

    def test_a_slow_worker_rejected_on_the_exact_command_never_returns_scaled(self):
        """hp (max_cost_s 60) runs a.test.ts in 100 s: it does not beat tv's 110 s by the slow margin. Its
        0.1 run ratio on other commands must not bring it back as an 11 s scaled estimate."""
        fleet = {"machines": [WV_FLEET["machines"][0], dict(WV_FLEET["machines"][1], max_cost_s=60)]}
        tv = line(T0, prep=10.0, cmd=100.0, argv="npx vitest run a.test.ts", run="t1")
        hp = "".join(line(T0 - 3000 + 100 * i, prep=1.0, cmd=100.0, argv="npx vitest run a.test.ts", run="ha%d" % i)
                     for i in range(3))
        for k, c in enumerate(("npx tsc --noEmit", "npx eslint .")):
            tv += line(T0 + 1000 + 300 * k, prep=0.0, cmd=100.0, argv=c, run="tp%d" % k)
            hp += "".join(line(T0 - 2000 + 100 * i + 1000 * k, prep=0.0, cmd=10.0, argv=c, run="hp%d%d" % (k, i))
                          for i in range(3))
        res = wv_fleet(fleet, {"tv": tv, "hp": hp})
        self.assertEqual(res["run_ratio"], {"hp": 0.1})
        self.assertIn("dentall | npx vitest run a.test.ts", [x["group"] for x in res["no_comparison"]])
        self.assertNotIn("dentall | npx vitest run [norm]", res["groups"])

    def test_a_faster_busy_worker_never_hides_a_regret(self):
        """tv took 101 s. hp, busy 10 s more, finishes in 10 + 20 = 30; x, free, in 40. The value counts the
        best (30 - 101 = -71); the regret is against the free one (40 - 101 = -61)."""
        t0 = T0 - 101
        hp = "".join(line(T0 - 3000 + 100 * i, prep=1.0, cmd=19.0, run="h%d" % i) for i in range(3))
        hp += line(t0 + 10, prep=0.0, cmd=600.0, argv="npm run long", run="hlong")
        x = "".join(line(T0 - 3000 + 100 * i, prep=1.0, cmd=39.0, run="x%d" % i) for i in range(3))
        res = wv_fleet(WV_FLEET3, {"tv": line(T0, prep=1.0, cmd=100.0, run="t1"), "hp": hp, "x": x})
        self.assertAlmostEqual(res["jobs"]["value_s"], -71.0)
        self.assertEqual(res["losses"]["regrets"], 1)
        self.assertEqual(res["losses"]["worst"][0]["comparator"], "x")
        self.assertAlmostEqual(res["losses"]["worst"][0]["value_s"], -61.0)

    def test_a_redacted_heavy_or_build_argv_gets_the_worst_case_memory_need(self):
        """`--require=./scripts/run-guard-tier.mjs` logs as `--require=<redacted>`: the guard (8 GB) can hide in
        any heavy / build / db argv that is cut or redacted; a light / normal one never had it."""
        need = lambda argv, cls: m.wv_job(rows(line(T0, argv=argv, cls=cls))[0])["need_gb"]  # noqa: E731
        self.assertEqual(need("node --require=<redacted> app.cjs", "heavy"), 8)
        self.assertEqual(need("node --require=<redacted> app.cjs", "build"), 8)
        self.assertEqual(need("node --require=<redacted> app.cjs", "normal"), 2)

    def test_a_regret_counts_a_free_worker_with_few_runs(self):
        """hp (5 runs, busy 10 s) finishes in 30 s, x (3 runs, free) in 40 s, tv took 101 s: the value prefers
        hp's 5 runs (-71 s); x is still the regret (-61 s), however few its runs."""
        t0 = T0 - 101
        hp = "".join(line(T0 - 3000 + 100 * i, prep=1.0, cmd=19.0, run="h%d" % i) for i in range(5))
        hp += line(t0 + 10, prep=0.0, cmd=600.0, argv="npm run long", run="hlong")
        x = "".join(line(T0 - 3000 + 100 * i, prep=1.0, cmd=39.0, run="x%d" % i) for i in range(3))
        res = wv_fleet(WV_FLEET3, {"tv": line(T0, prep=1.0, cmd=100.0, run="t1"), "hp": hp, "x": x})
        self.assertAlmostEqual(res["jobs"]["value_s"], -71.0)
        self.assertEqual((res["losses"]["regrets"], res["losses"]["worst"][0]["comparator"]), (1, "x"))
        self.assertAlmostEqual(res["losses"]["worst"][0]["value_s"], -61.0)

    def test_the_table_shows_the_comparator_the_jobs_were_valued_against(self):
        """hp (max_cost_s 60) is rejected on a.test.ts; x, scaled (setup 1 + 100 x 0.4), values tv's 110 s job
        at 41 - 110 = -69: the table names x, never hp's cheaper-looking scaled pick."""
        fleet = {"machines": WV_FLEET3["machines"][:1] + [dict(WV_FLEET["machines"][1], max_cost_s=60)]
                 + WV_FLEET3["machines"][2:]}
        tv = line(T0, prep=10.0, cmd=100.0, argv="npx vitest run a.test.ts", run="t1")
        tv += line(T0 + 1000, prep=0.0, cmd=100.0, run="t2") + line(T0 + 1300, prep=0.0, cmd=100.0, argv="npx eslint .", run="t3")
        hp = "".join(line(T0 - 3000 + 100 * i, prep=1.0, cmd=100.0, argv="npx vitest run a.test.ts", run="ha%d" % i)
                     for i in range(3))
        hp += "".join(line(T0 - 2000 + 100 * i, prep=0.0, cmd=10.0, run="ht%d" % i) for i in range(3))
        hp += "".join(line(T0 - 1000 + 100 * i, prep=0.0, cmd=10.0, argv="npx eslint .", run="he%d" % i) for i in range(3))
        x = "".join(line(T0 - 2000 + 100 * i, prep=0.0, cmd=40.0, run="xt%d" % i) for i in range(3))
        x += "".join(line(T0 - 1500 + 100 * i, prep=1.0, cmd=5.0, argv="npx vitest run b.test.ts", run="xb%d" % i)
                     for i in range(3))
        res = wv_fleet(fleet, {"tv": tv, "hp": hp, "x": x})
        self.assertEqual(res["run_ratio"]["hp"], 0.1)          # hp's scaled 1 + 100 x 0.1 = 11 s looks cheapest
        g = res["groups"]["dentall | npx vitest run a.test.ts"]
        self.assertEqual((g["best"]["name"], g["basis"]), ("x", "norm"))
        self.assertAlmostEqual(g["net_s"], 41.0 - 110.0)

    def test_zero_hours_is_refused_not_ten(self):
        argv = ["rd-measure.py", "--hours", "0", "--worker-value", "tv", "--logs", tempfile.mkdtemp()]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(m, "fetch", side_effect=AssertionError("fetched")), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            m.main()

    def test_an_empty_or_reversed_window_is_refused(self):
        for lo, hi in ((T0, T0), (T0, T0 - 60)):
            with self.assertRaises(ValueError):
                wv({"tv": line(T0, run="t1")}, lo=lo, hi=hi)


class Cache(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="logcache-", dir=rdmods.TEST_HOME)
        self.addCleanup(shutil.rmtree, self.d, True)

    def test_merge_dedupes_records_and_never_loses_a_line(self):
        a = "2026-11-24 10:00:00 hp rrun bash -c 'x\n}\n' rc=0 1.0s | /w\n2026-11-24 10:01:00 hp rrun y rc=0 1.0s | /w\n"
        b = "2026-11-24 10:01:00 hp rrun y rc=0 1.0s | /w\n2026-11-24 10:02:00 hp rrun bash -c 'z\n}\n' rc=0 1.0s | /w"
        self.assertEqual(rd_logcache.merge(self.d, "route.c", a), 2)
        self.assertEqual(rd_logcache.merge(self.d, "route.c", b), 1)       # the shared "}" line is kept twice
        self.assertEqual(rd_logcache.merge(self.d, "route.c", a + b.split("\n", 1)[1]), 0)   # the whole log again
        text, newest = rd_logcache.read(self.d, "route.c")
        self.assertEqual(text, a + b.split("\n", 1)[1] + "\n")
        self.assertEqual(newest, dt.datetime(2026, 11, 24, 10, 2).timestamp())
        self.assertEqual(rd_logcache.read(self.d, "nope"), (None, None))

    def test_identical_lines_in_one_log_are_all_kept(self):
        a = "2026-11-24 10:00:00 mini ps ok | /w\n" * 3 + "2026-11-24 10:00:01 mini ps ok | /w\n"
        self.assertEqual(rd_logcache.merge(self.d, "route.c", a), 4)
        self.assertEqual(rd_logcache.merge(self.d, "route.c", a), 0)
        self.assertEqual(rd_logcache.merge(self.d, "route.c", a[a.index("\n") + 1:] + "2026-11-24 10:00:02 x\n"), 1)
        self.assertEqual(rd_logcache.read(self.d, "route.c")[0], a + "2026-11-24 10:00:02 x\n")

    def main_out(self, fetched, extra=()):
        fleet = os.path.join(self.d, "fleet.json")
        with open(fleet, "w") as f:
            json.dump({"machines": [{"name": "hp", "alias": "rd-hp", "roles": ["worker"], "max_slots": 2},
                                    {"name": "mbp", "alias": "rd-mbp", "roles": ["worker"], "max_slots": 2}]}, f)
        argv = ["rd-measure", "--fleet", fleet, "--cache", os.path.join(self.d, "c"), "--json",
                "--since", dt.datetime.fromtimestamp(T0 - 7200).strftime("%Y-%m-%d %H:%M"),
                "--until", dt.datetime.fromtimestamp(T0 + 3600).strftime("%Y-%m-%d %H:%M"), *extra]
        buf = io.StringIO()
        with mock.patch.object(sys, "argv", argv), mock.patch.object(m, "fetch", side_effect=lambda alias, p: fetched.get(alias)), \
                contextlib.redirect_stdout(buf):
            m.main()
        return json.loads(buf.getvalue())

    def test_an_unreachable_worker_is_read_from_the_cache(self):
        first = self.main_out({"rd-hp": line(T0), "rd-mbp": line(T0 - 60, run="m1")})
        self.assertEqual((first["classes"]["all"]["jobs"], first["cache_only_age_s"]), (2, {}))
        out = self.main_out({"rd-hp": line(T0 + 60, run="h2")})          # mbp offline now
        self.assertEqual(out["classes"]["all"]["per_worker"], {"hp": 2, "mbp": 1})   # hp: the cache adds the old line
        self.assertEqual(sorted(out["cache_only_age_s"]), ["runs.mbp"])
        self.assertIn("route.this-mac", out["missing"])
        out = self.main_out({"rd-hp": line(T0 + 60, run="h2"), "rd-mbp": ""})   # answered, but no log read
        self.assertEqual(sorted(out["cache_only_age_s"]), ["runs.mbp"])

    def test_worker_value_mode_reports_only_that_worker(self):
        out = self.main_out({"rd-hp": line(T0), "rd-mbp": line(T0 - 60, run="m1")}, ["--worker-value", "mbp"])
        self.assertEqual((out["worker"], out["reference"], out["outcomes"]["started"]), ("mbp", "hp", 1))
        self.assertEqual(out["verdict"], "INSUFFICIENT DATA")
        self.assertNotIn("classes", out)


if __name__ == "__main__":
    unittest.main()
