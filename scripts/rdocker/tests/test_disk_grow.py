"""rd-disk-grow-mac.sh on a real APFS disk image (no root): launchctl / pgrep / pkill / tmutil / mdutil are stubs."""
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "share", "rd-disk-grow-mac.sh")


def run(*argv, **kw):
    return subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, **kw)


@unittest.skipUnless(sys.platform == "darwin", "needs diskutil")
class Grow(unittest.TestCase):
    def setUp(self):
        self.d = os.path.realpath(tempfile.mkdtemp(prefix="rdgrow"))
        self.addCleanup(shutil.rmtree, self.d, True)
        self.vol = "rdg" + os.path.basename(self.d)[-6:]
        img = os.path.join(self.d, "i.sparseimage")
        r = run("hdiutil", "create", "-size", "100g", "-type", "SPARSE", "-fs", "APFS", "-volname", self.vol + "base", img)
        self.assertEqual(r.returncode, 0, r.stdout)
        out = subprocess.check_output(["hdiutil", "attach", "-plist", "-nobrowse", img])
        ents = plistlib.loads(out)["system-entities"]
        self.disk = min((e["dev-entry"] for e in ents), key=len)
        self.addCleanup(run, "hdiutil", "detach", "-force", self.disk)
        base = next(e["mount-point"] for e in ents if e.get("mount-point"))
        self.cont = self.info(base)["APFSContainerReference"]
        self.rr = os.path.join(self.d, "rr")
        os.mkdir(self.rr)
        self.assertEqual(run("diskutil", "apfs", "addVolume", self.cont, "APFS", self.vol, "-quota", "25g", "-nomount").returncode, 0)
        self.assertEqual(run("diskutil", "mount", "-mountPoint", self.rr, self.vol).returncode, 0)
        self.old = self.info(self.rr)["VolumeUUID"]
        for p in ("log/runs.log", "state/pool", "git/a.git/HEAD", "home/npm/x", "w2/copy/file", "deps/k/file", "slots/0"):
            os.makedirs(os.path.dirname(os.path.join(self.rr, p)), exist_ok=True)
            with open(os.path.join(self.rr, p), "w") as f:
                f.write(p)
        self.bin = os.path.join(self.d, "bin")
        os.mkdir(self.bin)
        self.stub("launchctl", 'echo "$@" >> %s/launchctl.log; [ "$1" != print ]' % self.d)
        self.stub("pgrep", "exit 1")
        for n in ("pkill", "tmutil", "mdutil"):
            self.stub(n, "exit 0")
        os.mkdir(os.path.join(self.d, "daemons"))
        for s in ("rrmount", "sshd", "worker"):
            open(os.path.join(self.d, "daemons", "com.rdocker.%s.plist" % s), "w").close()
        self.share, self.record = os.path.join(self.d, "share"), os.path.join(self.d, "created")
        with open(self.share, "w") as f:
            f.write("high\n")
        with open(self.record, "w") as f:
            f.write("user rd 502\nvolume %s\n" % self.old)

    def stub(self, name, body):
        p = os.path.join(self.bin, name)
        with open(p, "w") as f:
            f.write("#!/bin/sh\n%s\n" % body)
        os.chmod(p, 0o755)

    def info(self, what):
        return plistlib.loads(subprocess.check_output(["diskutil", "info", "-plist", what]))

    def grow(self, cap, **env):
        return run("/bin/sh", SCRIPT, cap, env=dict(
            os.environ, PATH=self.bin + ":" + os.environ["PATH"], RD_GROW_RR=self.rr, RD_GROW_VOL=self.vol,
            RD_GROW_RECORD=self.record, RD_GROW_SHARE=self.share, RD_GROW_DAEMONS=os.path.join(self.d, "daemons"), **env))

    def read(self, p):
        with open(p) as f:
            return f.read()

    def volumes(self):
        cs = plistlib.loads(subprocess.check_output(["diskutil", "apfs", "list", "-plist", self.cont]))["Containers"]
        return {v["Name"]: v for v in cs[0]["Volumes"]}

    def assert_old_volume_untouched(self):
        self.assertEqual(self.info(self.rr)["VolumeUUID"], self.old)
        self.assertEqual(self.read(os.path.join(self.rr, "w2/copy/file")), "w2/copy/file")
        self.assertEqual(sorted(self.volumes()), sorted([self.vol, self.vol + "base"]))
        self.assertEqual(self.read(self.share), "high\n")

    def test_the_pool_gets_the_new_limit_and_keeps_its_logs_and_caches(self):
        r = self.grow("45g")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("RD-DISK-GROW-OK cap=45g", r.stdout)
        vols = self.volumes()
        self.assertEqual(sorted(vols), sorted([self.vol, self.vol + "base"]))
        self.assertAlmostEqual(vols[self.vol]["CapacityQuota"] / 1e9, 45, places=1)
        new = self.info(self.rr)["VolumeUUID"]
        self.assertNotEqual(new, self.old)
        for p in ("log/runs.log", "state/pool", "git/a.git/HEAD", "home/npm/x"):
            self.assertEqual(self.read(os.path.join(self.rr, p)), p)
        for p in ("w2", "deps", "slots"):
            self.assertFalse(os.path.exists(os.path.join(self.rr, p)), p)
        self.assertEqual(self.read(self.record), "user rd 502\nvolume %s\n" % new)
        self.assertEqual(self.read(self.share), "high\n")
        self.assertIn("bootstrap system", self.read(os.path.join(self.d, "launchctl.log")))

    def test_a_failure_after_the_swap_puts_the_old_volume_back(self):
        self.stub("diskutil", 'case "$1 $2 $3" in "mount -mountPoint %s") [ -e %s/failed ] || { touch %s/failed; exit 1; } ;; esac\n'
                  'exec /usr/sbin/diskutil "$@"' % (self.rr, self.d, self.d))
        r = self.grow("45g")
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn("the old volume is back in place", r.stdout)
        self.assert_old_volume_untouched()

    def test_a_program_that_holds_the_old_volume_open_does_not_stop_the_swap(self):
        """Spotlight (mds) held it on the first real Mac: `Volume rdocker-rr-old failed to unmount: dissented by PID`."""
        with open(os.path.join(self.rr, "log/runs.log")):
            r = self.grow("45g")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("RD-DISK-GROW-OK cap=45g", r.stdout)
        self.assertEqual(sorted(self.volumes()), sorted([self.vol, self.vol + "base"]))
        self.assertNotEqual(self.info(self.rr)["VolumeUUID"], self.old)
        self.assertEqual(self.read(os.path.join(self.rr, "log/runs.log")), "log/runs.log")

    def test_a_failed_copy_changes_nothing(self):
        self.stub("rsync", "exit 23")
        r = self.grow("45g")
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assert_old_volume_untouched()

    def test_jobs_that_do_not_finish_are_left_running(self):
        self.stub("pgrep", "exit 0")
        r = self.grow("45g", RD_GROW_WAIT_S="0")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("jobs still running", r.stdout)
        self.assert_old_volume_untouched()
        self.assertNotIn("bootout", self.read(os.path.join(self.d, "launchctl.log")))

    def test_a_limit_that_would_fill_the_mac_is_refused(self):
        r = self.grow("95g")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("at least 20 GB must stay free", r.stdout)
        self.assert_old_volume_untouched()


if __name__ == "__main__":
    unittest.main()
