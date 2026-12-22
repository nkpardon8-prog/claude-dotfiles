import unittest

import rdmods  # noqa: F401  (puts the modules on sys.path)
import rd_fit


def job(run, mb=500, cpu=0.0, cmd="npm test", db_mb=0):
    return {"run": run, "slot": 0, "start": 0, "cmd": cmd, "mb": mb, "cpu_s": cpu, "db_mb": db_mb, "db_cpu_s": 0}


def row(t, jobs, wait=1, free=12000, busy=1.0, io=0):
    return {"t": t, "free_mb": free, "total_mb": 16000, "cores": 8, "busy": busy, "io": io, "wait": wait, "jobs": jobs}


class Fit(unittest.TestCase):
    ONE_CORE = (1000, 1.0)

    def test_fits_when_cores_memory_and_disk_have_room(self):
        self.assertEqual(rd_fit.blockers(row(0, []), [(600, 1, 500, 1)] * 4, self.ONE_CORE), [])

    def test_each_resource_blocks_on_its_own(self):
        self.assertEqual(rd_fit.blockers(row(0, [], busy=8), [(600, 2, 600, 2)] * 4, self.ONE_CORE), ["cpu"])
        self.assertEqual(rd_fit.blockers(row(0, [], free=5000), [], self.ONE_CORE), ["memory"])
        self.assertEqual(rd_fit.blockers(row(0, [], io=80), [], self.ONE_CORE), ["disk"])

    def test_memory_a_running_job_has_yet_to_use_is_kept_for_it(self):
        self.assertEqual(rd_fit.blockers(row(0, []), [(9000, 1, 500, 1)], self.ONE_CORE), ["memory"])

    def test_work_outside_the_pool_uses_cores_too(self):
        self.assertEqual(rd_fit.blockers(row(0, [], busy=8.5), [(600, 1, 600, 1)], self.ONE_CORE), ["cpu"])

    def test_size_needs_three_ended_runs_and_joins_shards(self):
        s = rd_fit.Sizes()
        for i, mb in enumerate((100, 300)):
            s.finished("t --shard=%d/4" % i, mb, 1)
        self.assertFalse(s.of("t --shard=3/4")[1])
        s.finished("t --shard=3/4", 200, 2)
        self.assertEqual(s.of("t --shard=4/4"), ((360, 2), True))

    def test_replay_counts_only_minutes_with_waiting_runs(self):
        rows = [row(0, [job("a")]), row(60, [job("a", cpu=60)]), row(120, [job("a", cpu=120)], wait=0)]
        out = rd_fit.replay(rows)
        self.assertEqual((out["min"], out["wait_min"], out["room_min"]), (2, 1, 1))

    def test_a_break_in_the_record_is_not_counted(self):
        self.assertEqual(rd_fit.replay([row(0, []), row(5000, [])])["min"], 0)


if __name__ == "__main__":
    unittest.main()
