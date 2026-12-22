"""share/rd-runs-public.py: the pool user's runs.log without private text."""
import importlib.util
import os
import stat
import tempfile
import time
import unittest
from unittest import mock

import rdmods  # noqa: F401  (hermetic test home)

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("rd_runs_public", os.path.join(HERE, "..", "share", "rd-runs-public.py"))
pub = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pub)

SECRET = "sk-live-9f8e7d6c5b4a"


def line(ago_s, run="r1", argv="npm test"):
    ts = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() - ago_s))
    return ("%s repo=dentall wt=%s sha=abc123abc123 outcome=lost rc=255 prepare_s=1.5 cmd_s=20.0 argv=%s\t"
            "run=%s owner=session:11112222-%s cls=heavy wait_s=3.0 exit_reason=lost client=deadbeef note=%s\n"
            % (ts, SECRET, argv, run, SECRET, SECRET))


class RunsPublic(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.src = os.path.join(tmp.name, "runs.log")
        self.dir = os.path.join(tmp.name, "public")
        self.out = os.path.join(self.dir, "runs.log")

    def publish(self, text, rotated=None):
        for path, body in ((self.src, text), (self.src + ".1", rotated)):
            if body is not None:
                with open(path, "w") as f:
                    f.write(body)
        pub.publish(self.src, self.dir)
        with open(self.out) as f:
            return f.read()

    def test_no_private_text_survives(self):
        old_umask = os.umask(0o077)
        self.addCleanup(os.umask, old_umask)
        fake = "\u2028" + line(1, argv=SECRET).strip()
        out = self.publish(line(10, argv="deploy --token %s%s" % (SECRET, fake)) + "garbage %s\n" % SECRET)
        for private in (SECRET, "owner=", "client=", "deploy", "note="):
            self.assertNotIn(private, out)
        self.assertRegex(out, r"^\S+ repo=dentall wt=- sha=- outcome=lost rc=255 prepare_s=1\.5 cmd_s=20\.0 "
                              r"argv=heavy\trun=r1 cls=heavy wait_s=3\.0\n$")
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(os.stat(self.out).st_mode), 0o644)

    def test_only_the_last_hour_including_the_rotated_file(self):
        out = self.publish(line(60, "new"), rotated=line(3700, "stale") + line(1800, "older"))
        self.assertEqual([x.split("run=")[1].split()[0] for x in out.splitlines()], ["older", "new"])

    def test_output_is_capped_keeping_the_newest(self):
        with mock.patch.object(pub, "OUT_MAX", 250):
            out = self.publish("".join(line(100 - i, "r%d" % i) for i in range(5)))
        self.assertLessEqual(len(out), 250)
        self.assertIn("run=r4 ", out)
        self.assertNotIn("run=r0 ", out)

    def test_replaces_the_file_instead_of_rewriting_it(self):
        self.publish(line(20, "a"))
        with open(self.out) as held:
            self.publish(line(10, "b"))
            self.assertIn("run=a ", held.read())
        self.assertEqual(os.listdir(self.dir), ["runs.log"])

    def test_refuses_a_folder_it_does_not_own_or_a_symlink(self):
        os.mkdir(self.dir + "-real")
        os.symlink(self.dir + "-real", self.dir)
        with self.assertRaises(OSError):
            pub.publish(self.src, self.dir)
        self.assertEqual(os.listdir(self.dir + "-real"), [])

    def test_refuses_a_real_folder_of_another_user(self):
        os.mkdir(self.dir)
        real = os.lstat(self.dir)
        other = os.stat_result(real[:4] + (real.st_uid + 1,) + real[5:])
        with mock.patch.object(pub.os, "lstat", return_value=other), self.assertRaises(OSError):
            pub.publish(self.src, self.dir)
        self.assertEqual(os.listdir(self.dir), [])


if __name__ == "__main__":
    unittest.main()
