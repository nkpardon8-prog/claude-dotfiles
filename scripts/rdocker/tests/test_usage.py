import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import rd_usage  # noqa: E402


def reading(**kw):
    return dict({"busy": 2, "cap": 4, "cpu": 40, "iowait": 0, "mem": 40, "waiting": 0, "cores": 8}, **kw)


class Usage(unittest.TestCase):
    def test_verdict_names_what_holds_a_machine_back(self):
        for kw, want in (({"busy": 4, "cpu": 50}, "JOB LIMIT"), ({"busy": 4, "cpu": 95}, "FULL"),
                         ({"busy": 4, "cpu": 9, "iowait": 37}, "DISK"), ({"busy": 4, "cpu": 50, "mem": 90}, "MEMORY"),
                         ({"busy": 15, "cap": 16, "waiting": 3, "cpu": 55}, "JOB LIMIT"),
                         ({"cap": 0, "busy": 0, "cpu": 90}, "not taking"), ({}, "has room"), ({"busy": 0, "cpu": 3}, "idle")):
            self.assertTrue(rd_usage.verdict(reading(**kw)).startswith(want), (kw, rd_usage.verdict(reading(**kw))))

    def test_history_counts_only_the_window_in_any_time_zone(self):
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(home + "/rr/log")
            now = time.time()
            with open(home + "/rr/log/runs.log", "w") as f:
                for ago, off in ((60, 0), (120, -7), (5 * 3600, 0)):
                    at = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - ago + off * 3600))
                    f.write("%s%s%02d00 repo=x prepare_s=10 cmd_s=20 cpu_s=15 wait_s=4\n" % (at, "-" if off < 0 else "+", abs(off)))
            p = subprocess.run([sys.executable, "-", "1", "[1]", "2", "100000"], input=rd_usage.REMOTE, text=True,
                               capture_output=True, env=dict(os.environ, HOME=home), timeout=30)
            r = json.loads(p.stdout)
        self.assertEqual({k: round(v) for k, v in r["hist"]["1"].items()},
                         {"jobs": 2, "slot_s": 60, "cpu_s": 30, "setup_s": 20, "wait_s": 8})
        slot, cpu, setup, wait = rd_usage.shares(dict(r, cap=2, cores=4), 1)
        self.assertAlmostEqual(slot, 100 * 60 / 7200, 1)
        self.assertAlmostEqual(cpu, 100 * 30 / 14400, 1)
        self.assertEqual((round(setup), round(wait)), (33, 4))


if __name__ == "__main__":
    unittest.main()
