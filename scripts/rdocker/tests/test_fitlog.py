import importlib.util
import os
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
                    f.write("id=x\tstart=%d\tpid=%d\tlabel=run%d\tcmd=npm test -- --a=b\n" % (time.time(), pid, slot))
            jobs = fit.held_jobs(root)
        self.assertEqual([(j["run"], j["cmd"]) for j in jobs], [("run0", "npm test -- --a=b")])


if __name__ == "__main__":
    unittest.main()
