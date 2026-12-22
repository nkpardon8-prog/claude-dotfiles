import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("rd_fitlog", os.path.join(HERE, "..", "share", "rd-fitlog.py"))
fit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fit)


def usage(tracker, processes, root=10):
    children = {}
    for pid, row in processes.items():
        children.setdefault(row[0], []).append(pid)
    return tracker.tree_usage("r", root, processes, children)


class FitLog(unittest.TestCase):
    def test_a_job_is_its_whole_tree_and_nothing_else(self):
        mb, cpu = usage(fit.Tracker(), {10: (1, "a", 1, 5), 11: (10, "b", 2, 100), 12: (11, "c", 3, 200), 99: (1, "z", 50, 900)})
        self.assertEqual((mb, cpu), (305, 6))

    def test_an_orphaned_process_still_counts_and_a_reused_pid_does_not(self):
        t = fit.Tracker()
        usage(t, {10: (1, "a", 0, 5), 11: (10, "b", 0, 100), 12: (11, "c", 0, 200)})
        self.assertEqual(usage(t, {10: (1, "a", 0, 5), 12: (1, "c", 0, 200)})[0], 205)
        self.assertEqual(usage(t, {10: (1, "a", 0, 5), 12: (1, "other", 0, 200)})[0], 5)

    def test_mac_keeps_the_cpu_of_processes_that_ended(self):
        with mock.patch.object(fit, "LINUX", False):
            t = fit.Tracker()
            usage(t, {10: (1, "a", 1, 5), 11: (10, "b", 7, 100)})
            self.assertEqual(usage(t, {10: (1, "a", 2, 5)})[1], 9)

    def test_ps_times(self):
        self.assertEqual([fit.clock_seconds(s) for s in ("0:01.50", "2:03", "1:00:00", "1-00:00:01")], [1.5, 123, 3600, 86401])

    def test_held_jobs_skip_a_dead_pid(self):
        dead = subprocess.Popen([sys.executable, "-c", ""])
        dead.wait()
        with tempfile.TemporaryDirectory() as root:
            os.mkdir(root + "/slots")
            for slot, pid in ((0, os.getpid()), (1, dead.pid)):
                with open("%s/slots/%d.own" % (root, slot), "w") as f:
                    f.write("id=x\tstart=1700\tpid=%d\tlabel=run%d\tcmd=npm test -- --a=b\n" % (pid, slot))
            with open(root + "/slots/0.who", "w") as f:
                f.write("repo.1 1700 %d wt\n" % os.getpid())
            os.mkfifo(root + "/slots/2.own")
            jobs = fit.held_jobs(root)
            with open(root + "/slots/0.who", "w") as f:
                f.write("other.2 1600 1 wt\n")                    # left by an earlier holder
            stale = fit.held_jobs(root)
        self.assertEqual([(j["run"], j["repo"], j["cmd"]) for j in jobs], [("run0", "repo.1", "npm test -- --a=b")])
        self.assertEqual(stale[0]["repo"], "")


def row(t, *jobs):
    """jobs: (run, cmd, MB, container MB, cpu_s)"""
    return {"t": t, "free_mb": 9000, "total_mb": 16000, "cores": 8, "busy": 1.5, "io": 0, "wait": 0, "jobs": [
        {"run": r, "slot": 0, "start": 0, "repo": "repo.1", "cmd": cmd, "mb": mb, "db_mb": db, "cpu_s": cpu, "db_cpu_s": 0}
        for r, cmd, mb, db, cpu in jobs]}


def runs_of(cmd, uses, t=1000):
    """The rows of one run after the other, each (highest MB, cores)."""
    rows = []
    for i, (mb, cores) in enumerate(uses):
        run = "%s-%d-%d" % (cmd, t, i)
        rows += [row(t, (run, cmd, 1, 0, 0)), row(t + 10, (run, cmd, mb, 0, cores * 10)), row(t + 20)]
        t += 30
    return rows


class SizeLearning(unittest.TestCase):
    def learn(self, rows):
        history = fit.History()
        for r in rows:
            history.add(r)
        return history

    def test_a_size_is_the_highest_memory_and_a_margin_after_three_runs(self):
        two = self.learn(runs_of("t --shard=1/4", [(100, 1), (300, 1)]))
        self.assertFalse(two.sizes.of("repo.1 t --shard")[1])
        three = self.learn(runs_of("t --shard=1/4", [(100, 1), (300, 1)]) + runs_of("t --shard 2/4", [(200, 2)], t=2000))
        self.assertEqual(three.sizes.of("repo.1 t --shard"), ((360, 2), True))

    def test_only_the_last_twenty_runs_count(self):
        h = self.learn(runs_of("t", [(9000, 8)] + [(100, 1)] * 20))
        self.assertEqual(h.sizes.of("repo.1 t"), ((120, 1), True))

    def test_memory_is_the_tree_and_its_containers_at_one_moment(self):
        h = fit.History()
        h.add(row(0, ("r", "t", 100, 0, 0)))
        h.add(row(10, ("r", "t", 500, 50, 0)))
        h.add(row(20, ("r", "t", 100, 400, 0)))
        self.assertEqual(h.add(row(30)), {"r": 550})

    def test_an_unknown_command_is_typical(self):
        h = self.learn(runs_of("a", [(100, 1)] * 3) + runs_of("b", [(1000, 4)], t=2000))
        self.assertEqual(h.sizes.of("repo.1 new"), ((1200, 4), False))
        self.assertEqual(fit.Sizes().typical(), (fit.UNKNOWN_MB, fit.UNKNOWN_CORES))

    def test_a_restarted_watcher_counts_a_runs_cpu_from_less(self):
        h = self.learn([row(0, ("r", "t", 1, 0, 50)), row(10, ("r", "t", 1, 0, 60)), row(20, ("r", "t", 1, 0, 5)),
                        row(30, ("r", "t", 1, 0, 25)), row(40)])
        self.assertEqual(h.sizes.runs["repo.1 t"], [(30, 1, 1.0)])

    def test_a_restart_rebuilds_the_same_file(self):
        rows = runs_of("a", [(100, 1), (200, 2), (300, 3)]) + runs_of("b", [(50, 1)] * 4, t=2000)
        rows += [row(3000, ("live", "a", 10, 0, 0)), row(3015, ("live", "a", 70, 5, 30))]
        with tempfile.TemporaryDirectory() as d:
            for part, some in (("fit.jsonl.1", rows[:7]), ("fit.jsonl", rows[7:])):
                with open(os.path.join(d, part), "w") as f:
                    f.write("".join(json.dumps(r) + "\n" for r in some))
            with open(os.path.join(d, "fit.jsonl"), "a") as f:
                f.write("garbage\n[]\n" + "[" * 100000 + "\n" + json.dumps(dict(row(3016), free_mb=float("nan"))) + "\n")
                f.write(json.dumps(dict(row(3016), jobs=[1])) + "\n" + json.dumps(row(9e9, ("future", "a", 9e6, 0, 0))) + "\n")
                f.write(json.dumps(row(3016, ("nan", "a", float("nan"), 0, 0))) + "\n")
            back = fit.history_from(os.path.join(d, "fit.jsonl"), 4000)
            self.assertEqual(fit.fit_text(rows[-1], back), fit.fit_text(rows[-1], self.learn(rows)))
        got = json.loads(fit.fit_text(rows[-1], back))
        self.assertEqual(got["sizes"], {"repo.1 a": [360, 3.0], "repo.1 b": [60, 1.0]})
        self.assertEqual(got["jobs"], {"live": [75, 2.0]})

    def test_the_log_may_be_missing_or_planted(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(fit.history_from(d + "/fit.jsonl", 1).sizes.runs, {})
            os.mkfifo(d + "/fit.jsonl")
            self.assertEqual(fit.history_from(d + "/fit.jsonl", 1).sizes.runs, {})

    def test_a_command_not_run_for_two_weeks_is_dropped(self):
        h = self.learn(runs_of("a", [(100, 1)] * 3))
        self.assertIn("repo.1 a", json.loads(fit.fit_text(row(1000 + 13 * 86400), h))["sizes"])
        self.assertEqual(json.loads(fit.fit_text(row(2000 + 14 * 86400), h))["sizes"], {})
        self.assertEqual(h.sizes.runs, {})

    def test_the_file_stays_small_and_keeps_the_latest_commands(self):
        h = fit.History()
        for i in range(1000):
            for _ in range(3):
                h.sizes.finished("repo.1 %d %s" % (i, '"' * 200), i, 100, 1)
        text = fit.fit_text(row(1000), h)
        self.assertLessEqual(len(text), fit.MAX_FIT_BYTES)
        self.assertIn('repo.1 999 ', text)
        self.assertGreater(len(json.loads(text)["sizes"]), 50)

    def test_the_file_is_replaced_whole_and_private(self):
        with tempfile.TemporaryDirectory() as d:
            path, victim = d + "/state/fit.json", d + "/victim"
            fit.replace_file(path, "one")
            open(victim, "w").close()
            os.symlink(victim, path + ".tmp")
            os.unlink(path)
            os.symlink(victim, path)
            fit.replace_file(path, "two")
            self.assertEqual((fit.read(path), stat.S_IMODE(os.lstat(path).st_mode)), ("two", 0o600))
            self.assertFalse(os.path.islink(path))
            self.assertEqual((os.path.getsize(victim), os.listdir(d + "/state")), (0, ["fit.json"]))


if __name__ == "__main__":
    unittest.main()
