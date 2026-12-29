"""Small checks on the agent's own Mac (rd_small): who qualifies, the overload switch, the self-measurement."""
import json
import os
import signal
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rdmods  # noqa: E402
import test_run  # noqa: E402

rd_run = rdmods.owner("rrun")
rd_small = rd_run.rd_small
CFG = {"rr_small": 1, "rr_small_s": 10, "rr_small_mb": 400}
SLUG = "dentall.87b21b48"
RECORD = "scripts/check-update-record.mjs"


class Decide(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=rdmods.TEST_HOME)
        self.addCleanup(tmp.cleanup)
        self.top = os.path.realpath(tmp.name)
        for f in ("check-ai-kb-corpus.mjs", "check-update-record.mjs", "check-code-hygiene-ratchet.mjs"):
            test_run.wfile(os.path.join(self.top, "scripts", f), "")
        test_run.wfile(os.path.join(self.top, "package.json"), json.dumps({"scripts": {
            "check:ai-kb": "node scripts/check-ai-kb-corpus.mjs", "check:both": "node scripts/check-ai-kb-corpus.mjs && tsc",
            "check:hooked": "node scripts/check-ai-kb-corpus.mjs", "precheck:hooked": "tsc",
            "check:strict": "A=true node scripts/check-ai-kb-corpus.mjs"}}))
        os.makedirs(os.path.join(self.top, "server"))
        for name, value in (("STATE_PATH", os.path.join(self.top, "small.json")), ("overloaded", lambda: ""), ("take_turn", lambda *_a: 1),
                            ("shutil", mock.Mock(which=lambda _n: "/usr/bin/node"))):
            p = mock.patch.object(rd_small, name, value)
            p.start()
            self.addCleanup(p.stop)

    def decide(self, cmd, cwd=None, **cfg):
        return rd_small.decide(dict(CFG, **cfg), cmd.split(), os.path.join(self.top, cwd or ""), self.top, SLUG)

    def test_a_measured_small_check_runs_here_however_it_is_typed(self):
        for cmd, cwd in (("node scripts/check-ai-kb-corpus.mjs", ""), ("npm run -s check:ai-kb", ""),
                         ("env A=1 node ../scripts/check-ai-kb-corpus.mjs", "server"), ("npm run check:strict", "")):
            self.assertEqual(self.decide(cmd, cwd), ("scripts/check-ai-kb-corpus.mjs", ""), cmd)

    def test_everything_else_goes_to_the_pool(self):
        for cmd in ("npx tsc --noEmit", "npx vitest run a.test.ts", "npm run check:both", "npm run check:hooked",
                    "npm run nope", "npm run check:ai-kb --strict", "npm --prefix server run check:ai-kb", "node scripts/check-code-hygiene-ratchet.mjs",
                    "node scripts/check-ai-kb-corpus.mjs --never-measured", "node scripts/gone.mjs",
                    "bash -c x"):
            self.assertEqual(self.decide(cmd)[0], None, cmd)

    def test_another_repo_with_the_same_file_name_goes_to_the_pool(self):
        self.assertIsNone(rd_small.decide(CFG, ["node", "scripts/check-ai-kb-corpus.mjs"], self.top, self.top, "other.1")[0])

    def test_when_every_turn_is_taken_the_next_goes_to_the_pool(self):
        with mock.patch.object(rd_small, "take_turn", lambda *_a: None):
            self.assertIn("already run here", self.decide("npm run check:ai-kb")[1])

    def test_the_limits_decide(self):
        self.assertIsNone(self.decide("npm run check:ai-kb", rr_small_mb=50)[0])
        self.assertIsNone(self.decide("npm run check:ai-kb", rr_small_s=1)[0])
        self.assertIsNone(self.decide("npm run check:ai-kb", rr_small=0)[0])

    def test_a_missing_package_sends_it_to_the_pool(self):
        self.assertIn("not installed", self.decide("node " + RECORD)[1])
        os.makedirs(os.path.join(self.top, "node_modules", "markdown-it"))
        self.assertEqual(self.decide("node " + RECORD), (RECORD, ""))

    def test_no_node_sends_it_to_the_pool(self):
        with mock.patch.object(rd_small.shutil, "which", lambda _n: None):
            self.assertIn("node", self.decide("npm run check:ai-kb")[1])

    def test_an_overloaded_mac_sends_all_of_them_to_the_pool(self):
        said = []
        with mock.patch.object(rd_small, "overloaded", lambda: "swapping"), mock.patch.object(rd_small, "CALM_POLL_S", 0.01):
            got = rd_small.decide(CFG, ["npm", "run", "check:ai-kb"], self.top, self.top, SLUG, wait_s=0.1, say=said.append)
        self.assertEqual((got[1], len(said)), ("swapping", 1))

    def test_a_short_busy_spell_is_waited_out_without_holding_a_turn(self):
        looks = iter(["short of memory", "", "processor is full", "", ""])      # busy, calm, busy again once it has a turn, calm
        turns = []

        def turn(*_a):
            turns.append(os.open(os.devnull, os.O_RDONLY))
            return turns[-1]
        with mock.patch.object(rd_small, "overloaded", lambda: next(looks)), mock.patch.object(rd_small, "take_turn", turn), \
                mock.patch.object(rd_small, "CALM_POLL_S", 0.01):
            self.assertEqual(self.decide("npm run check:ai-kb"), ("scripts/check-ai-kb-corpus.mjs", ""))
        self.assertEqual((len(turns), next(looks, "used up")), (2, "used up"))
        self.assertEqual(turns[0], turns[1])                     # the first was closed: its number is free again
        os.close(turns[1])

    def test_a_reason_that_does_not_pass_is_not_waited_for(self):
        with mock.patch.object(rd_small, "overloaded", lambda: "its memory could not be read"), \
                mock.patch.object(rd_small.time, "sleep", side_effect=AssertionError("waited")):
            self.assertIn("could not be read", self.decide("npm run check:ai-kb")[1])

    def test_two_runs_over_a_limit_send_it_back_to_the_pool(self):
        key, limit = "scripts/check-ai-kb-corpus.mjs", {"rr_small_mb": 90}
        for _ in range(2):
            self.assertEqual(self.decide("npm run check:ai-kb", **limit), (key, ""))
            self.assertEqual(rd_small.run(dict(CFG, **limit), key, [sys.executable, "-c", "x = bytearray(120 << 20); raise SystemExit(3)"],
                                          dict(os.environ))[0], 3)
        self.assertIn("outgrew", self.decide("npm run check:ai-kb", **limit)[1])

    def test_past_runs_are_judged_by_todays_limits(self):
        key = "scripts/check-ai-kb-corpus.mjs"
        for secs, mb, why in ((25, 152, ""), (25, 468, ""), (130, 152, "it outgrew the limit here"), (25, 1024, "it outgrew the limit here")):
            with open(rd_small.STATE_PATH, "w") as f:
                json.dump({key: [[int(time.time()), secs, mb, True]] * 2}, f)
            self.assertEqual(self.decide("npm run check:ai-kb", rr_small_s=60, rr_small_mb=1024), (key, why), (secs, mb))

    def test_the_shipped_list_is_within_the_limits(self):
        rows = rd_small._load(rd_small.LIST_PATH)[SLUG]
        self.assertTrue(rows)
        self.assertEqual([k for k, r in rows.items() if r["p90_s"] > 60 or r["p90_mb"] >= 1024 or r["runs"] < 5], [])


class Run(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=rdmods.TEST_HOME)
        self.addCleanup(tmp.cleanup)
        for name, value in (("STATE_DIR", tmp.name),):
            p = mock.patch.object(rd_small.rd_common, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(rd_small, "STATE_PATH", os.path.join(tmp.name, "small.json"))
        p.start()
        self.addCleanup(p.stop)

    def test_turns_are_limited_and_come_back(self):
        fds = [rd_small.take_turn() for _ in range(rd_small.AT_ONCE)]
        self.assertNotIn(None, fds)
        with mock.patch.object(rd_small, "TURN_WAIT_S", 0):
            self.assertIsNone(rd_small.take_turn())
        threading.Timer(0.5, os.close, (fds.pop(),)).start()          # waits for the one that frees
        fds.append(rd_small.take_turn())
        self.assertIsNotNone(fds[-1])
        for fd in fds:
            os.close(fd)

    def test_no_turn_when_the_state_folder_cannot_be_used(self):
        with mock.patch.object(rd_small.rd_common, "STATE_DIR", "/dev/null/x"):
            self.assertIsNone(rd_small.take_turn())

    def test_only_memory_or_twice_the_time_counts_as_outgrown(self):
        for cfg, over in ((dict(CFG, rr_small_s=0.15), False), (dict(CFG, rr_small_s=0.01), True), (dict(CFG, rr_small_mb=1), True)):
            rd_small.run(cfg, "k", ["/bin/sleep", "0.2"], dict(os.environ))
            self.assertEqual(rd_small._load(rd_small.STATE_PATH)["k"][-1][3], over, cfg)

    def test_an_interrupt_and_a_hang_both_end_the_check(self):
        sleep = [sys.executable, "-c", "import time; time.sleep(20)"]
        timer = threading.Timer(0.6, os.kill, (os.getpid(), signal.SIGINT))
        timer.start()
        self.assertEqual(rd_small.run(CFG, "k", sleep, dict(os.environ))[0], 143)
        with mock.patch.object(rd_small, "HANG_S", 1):
            self.assertEqual(rd_small.run(CFG, "k", sleep, dict(os.environ))[0], 137)


class Overloaded(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "darwin", "macOS only")
    def test_this_mac_can_be_read(self):
        self.assertNotIn("could not be read", rd_small.overloaded())

    def why(self, level=1, free=60, load=1.0, swapouts=(500, 500)):
        with mock.patch.object(rd_small.sys, "platform", "darwin"), \
                mock.patch.object(rd_small, "_out", lambda *a: "%d\n%d\n" % (level, free)), \
                mock.patch.object(rd_small.os, "getloadavg", lambda: (load, 0, 0)), \
                mock.patch.object(rd_small.os, "cpu_count", lambda: 10), \
                mock.patch.object(rd_small, "SWAP_SAMPLE_S", 0), \
                mock.patch.object(rd_small, "_swapouts", mock.Mock(side_effect=swapouts)):
            return rd_small.overloaded()

    def test_healthy_even_with_old_swap(self):
        self.assertEqual(self.why(swapouts=(16736762, 16736762)), "")

    def test_each_signal(self):
        self.assertEqual(self.why(level=2), "short of memory")
        self.assertEqual(self.why(free=10), "short of memory")
        self.assertEqual(self.why(load=16.0), "processor is full")
        self.assertEqual(self.why(swapouts=(500, 5000)), "swapping")
        self.assertIn("could not be read", self.why(swapouts=OSError()))


class Bigger(unittest.TestCase):
    """A check over 10 s or 400 MB: stricter limits before it starts, and a watch while it runs."""
    CFG = dict(CFG, rr_small_s=60, rr_small_mb=1024)
    ROOM = {"level": 1, "free": 60, "swap_gb": 1.8, "disk_gb": 30.0}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=rdmods.TEST_HOME)
        self.addCleanup(tmp.cleanup)
        for obj, name, value in ((rd_small.rd_common, "STATE_DIR", tmp.name), (rd_small, "STATE_PATH", os.path.join(tmp.name, "small.json")),
                                 (rd_small, "WATCH_S", 0.1)):
            p = mock.patch.object(obj, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_it_starts_only_with_room_to_spare(self):
        for change, why in (({}, ""), ({"disk_gb": 14.9}, "short of storage"), ({"swap_gb": 3.1}, "much swap in use"),
                            ({"level": 2}, "short of memory"), ({"free": 39}, "short of memory")):
            with mock.patch.object(rd_small, "room", lambda: dict(self.ROOM, **change)):
                self.assertEqual(rd_small.no_room_for_bigger(), why, change)
        with mock.patch.object(rd_small, "room", mock.Mock(side_effect=OSError())):
            self.assertIn("could not be read", rd_small.no_room_for_bigger())

    def test_no_storage_is_not_waited_for_and_leaves_the_tiny_ones_alone(self):
        rows = {SLUG: {"big.mjs": {"runs": 9, "p90_s": 40, "p90_mb": 100}, "tiny.mjs": {"runs": 9, "p90_s": 2, "p90_mb": 50}}}
        with mock.patch.object(rd_small, "check_key", lambda argv, *_a: argv[1]), \
                mock.patch.object(rd_small, "overloaded", lambda: ""), \
                mock.patch.object(rd_small, "room", lambda: dict(self.ROOM, disk_gb=11)), \
                mock.patch.object(rd_small.shutil, "which", lambda _n: "/usr/bin/node"), \
                mock.patch.object(rd_small, "_load", lambda p: rows if p == rd_small.LIST_PATH else {}), \
                mock.patch.object(rd_small.time, "sleep", side_effect=AssertionError("waited")):
            self.assertEqual(rd_small.decide(self.CFG, ["node", "big.mjs"], "/", "/", SLUG), ("big.mjs", "short of storage"))
            self.assertEqual(rd_small.decide(self.CFG, ["node", "tiny.mjs"], "/", "/", SLUG), ("tiny.mjs", ""))

    def test_only_two_at_once(self):
        fds = [rd_small.take_turn("big", rd_small.BIG_AT_ONCE) for _ in range(2)]
        self.assertNotIn(None, fds)
        with mock.patch.object(rd_small, "TURN_WAIT_S", 0):
            self.assertIsNone(rd_small.take_turn("big", rd_small.BIG_AT_ONCE))
        for fd in fds:
            os.close(fd)

    def run_watched(self, room, code="import subprocess,sys; subprocess.run([sys.executable, '-c', 'import time; time.sleep(20)'])", **cfg):
        t0 = time.monotonic()
        with mock.patch.object(rd_small, "room", room):
            got = rd_small.run(dict(self.CFG, **cfg), "k", [sys.executable, "-c", code], dict(os.environ), watch=True)
        return got, time.monotonic() - t0

    def test_a_mac_that_gets_tight_stops_it_with_its_children(self):
        for change, why in (({"disk_gb": 11.9}, "short of storage"), ({"swap_gb": 4.1}, "much swap in use"), ({"level": 2}, "short of memory")):
            calls = iter([dict(self.ROOM)] * 3)
            mark = "steward-child-%d-%s" % (os.getpid(), why.replace(" ", "-"))
            code = "import subprocess,sys; subprocess.run([sys.executable, '-c', 'import time; time.sleep(20)', '%s'])" % mark
            with self.assertRaises(rd_small.Moved) as e:
                self.run_watched(lambda: next(calls, dict(self.ROOM, **change)), code)
            self.assertEqual(str(e.exception), why)
            self.assertNotEqual(os.system("pgrep -f '[s]teward-child-%s' >/dev/null" % mark[len("steward-child-"):]), 0)

    def test_one_that_grows_far_over_its_limit_is_stopped(self):
        with self.assertRaises(rd_small.Moved) as e:
            self.run_watched(lambda: dict(self.ROOM), "x = bytearray(200 << 20); import time; time.sleep(20)", rr_small_mb=60)
        self.assertEqual(str(e.exception), "it uses too much memory")

    def test_a_quiet_run_keeps_its_result(self):
        (rc, _s, mb), took = self.run_watched(lambda: dict(self.ROOM), "import time; time.sleep(0.4); raise SystemExit(3)")
        self.assertEqual(rc, 3)
        self.assertGreater(mb, 1)
        self.assertLess(took, 10)

    @unittest.skipUnless(sys.platform == "darwin", "macOS only")
    def test_this_macs_room_can_be_read(self):
        r = rd_small.room()
        self.assertGreater(r["disk_gb"], 0)
        self.assertGreaterEqual(r["swap_gb"], 0)


class Routing(unittest.TestCase):
    """rd_run's gate in front of rd_small: a dev push, a pinned run and a run with outputs never stay here."""

    def small_asked(self, outputs=(), priority=False, codex=False, asked=None, **env):
        wt = {"top": "/t", "slug": SLUG, "relcwd": "", "wt12": "0" * 12}
        asked = asked or mock.Mock(return_value=("k", ""))
        ran = mock.Mock(return_value=0)
        stop = mock.Mock(side_effect=rd_run.RunError("the pool path"))
        with mock.patch.multiple(rd_run, resolve_worktree=lambda _c: wt, sandbox_block=lambda: None,
                                 resolve_outputs=lambda *_a: list(outputs), classify_job=lambda *_a: ({"cls": "light"}, wt),
                                 under_safe_push=lambda: priority, codex_quick=lambda _j: codex,
                                 argv_refusal=lambda *_a: None, deps_dirs=lambda *_a: [], with_snapshot=stop,
                                 run_small=ran, note=lambda _m: None), \
                mock.patch.object(rd_small, "watched", lambda *_a: False), \
                mock.patch.object(rd_small, "decide", asked), mock.patch.dict(os.environ, env):
            for name in ("RRUN", "RRUN_REMOTE", "RRUN_STRICT"):
                if name not in env:
                    os.environ.pop(name, None)
            self.rc = rd_run._rrun(["node", "x.mjs"], (), {})
        return ran.called

    def test_who_may_stay_here(self):
        self.assertTrue(self.small_asked())
        self.assertFalse(self.small_asked(priority=True))
        self.assertFalse(self.small_asked(outputs=["dist"]))
        self.assertFalse(self.small_asked(RRUN_HOST="hp"))
        self.assertFalse(self.small_asked(RRUN_STRICT="1"))

    def test_who_waits_for_a_busy_mac(self):
        for kw, wait_s in (({}, rd_small.CALM_WAIT_S), ({"codex": True}, 0), ({"RRUN_WHERE": "1"}, 0)):
            asked = mock.Mock(return_value=("k", ""))
            self.small_asked(asked=asked, **kw)
            self.assertEqual(asked.call_args[1]["wait_s"], wait_s, kw)

    def test_a_stop_while_waiting_ends_it_with_a_result_and_nothing_run(self):
        before = signal.getsignal(signal.SIGTERM)
        self.assertFalse(self.small_asked(asked=mock.Mock(side_effect=lambda *_a, **_k: os.kill(os.getpid(), signal.SIGTERM) or time.sleep(5))))
        self.assertEqual((int(self.rc), signal.getsignal(signal.SIGTERM)), (128 + signal.SIGTERM, before))


class RunHere(unittest.TestCase):
    def test_exit_code_output_and_log(self):
        with mock.patch.object(rd_small, "STATE_PATH", os.path.join(rdmods.TEST_HOME, "small-e2e.json")), \
                mock.patch.object(rd_run, "record") as rec:
            rc = rd_run.run_small(CFG, "k", ["/bin/sh", "-c", "[ \"$RDOCKER_MODE$RRUN$A\" = local01 ] && exit 4"], {"A": "1"}, 0)
        self.assertEqual((rc, rec.call_args[0][0], rec.call_args[0][2]), (4, "local", 4))


    def test_a_check_stopped_for_the_macs_sake_goes_on_to_the_pool(self):
        with mock.patch.object(rd_small, "run", side_effect=rd_small.Moved("short of storage")), \
                mock.patch.object(rd_run, "record") as rec, mock.patch.object(rd_run, "note") as said, \
                mock.patch.dict(rd_run.ROUTE_EXTRA), mock.patch.dict(rd_run.VERSION):
            self.assertIsNone(rd_run.run_small(CFG, "k", ["true"], {}, 0, watch=True))
            self.assertFalse(rd_run.VERSION["started"])
        rec.assert_not_called()
        self.assertIn("short of storage", said.call_args[0][0])


class EndToEnd(test_run.RunBase):
    def test_another_repo_still_uses_the_pool(self):
        test_run.wfile(os.path.join(self.wt, "scripts", "check-ai-kb-corpus.mjs"), "")
        test_run.wfile(os.path.join(self.bin, "node"), '#!/bin/sh\nexit 4\n', 0o755)
        p = self.rrun("node", "scripts/check-ai-kb-corpus.mjs")
        self.assertIn("rrun: fail (exit 4 on mini", p.stderr)


if __name__ == "__main__":
    unittest.main()
