"""share/rd-disk-cap-mac.sh's com.rdocker.rrmount job: run its real command against fake mount/diskutil."""
import os, plistlib, re, subprocess, tempfile, unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(HERE, "share", "rd-disk-cap-mac.sh")


def rrmount_plist(rr):
    src = open(SCRIPT).read()
    body = re.search(r'MP=/Library/LaunchDaemons/com.rdocker.rrmount.plist\ncat > "\$MP" <<PLIST\n(.*?)\nPLIST\n', src, re.S).group(1)
    return plistlib.loads(body.replace("$RR", rr).encode())


class RrMountJob(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(); self.rr = os.path.join(self.tmp, "rr")
        self.calls = os.path.join(self.tmp, "calls"); self.mounts = os.path.join(self.tmp, "mounts")
        bin_ = os.path.join(self.tmp, "bin"); os.mkdir(bin_)
        with open(os.path.join(bin_, "mount"), "w") as f: f.write('#!/bin/sh\ncat "$MOUNTS"\n')
        with open(os.path.join(bin_, "diskutil"), "w") as f: f.write('#!/bin/sh\necho "$*" >> "$CALLS"\n')
        for n in ("mount", "diskutil"): os.chmod(os.path.join(bin_, n), 0o755)
        self.bin = bin_

    def run_job(self, mounted_line):
        open(self.mounts, "w").write(mounted_line + "\n")
        pl = rrmount_plist(self.rr)
        cmd = pl["ProgramArguments"][2].replace("/usr/sbin/diskutil", os.path.join(self.bin, "diskutil"))
        env = {**os.environ, "PATH": self.bin + ":/usr/bin:/bin", "MOUNTS": self.mounts, "CALLS": self.calls}
        subprocess.run(["/bin/sh", "-c", cmd], env=env, check=False)
        return open(self.calls).read().splitlines() if os.path.exists(self.calls) else []

    def test_volume_auto_mounted_under_volumes_is_moved_to_rr(self):
        calls = self.run_job("/dev/disk3s7 on /Volumes/rdocker-rr (apfs, local, journaled, protect)")
        self.assertEqual(calls, ["unmount rdocker-rr", f"mount -mountPoint {self.rr} rdocker-rr"])

    def test_volume_already_at_rr_is_left_alone(self):
        self.assertEqual(self.run_job(f"/dev/disk3s7 on {self.rr} (apfs, local, journaled)"), [])

    def test_a_volume_in_use_behind_the_noindex_link_is_never_unmounted(self):
        self.assertEqual(self.run_job(f"/dev/disk3s7 on {self.rr}.noindex (apfs, local, journaled)"), [])

    def test_job_retries_after_boot(self):
        pl = rrmount_plist(self.rr)
        self.assertTrue(pl["RunAtLoad"]); self.assertEqual(pl["StartInterval"], 60)


if __name__ == "__main__":
    unittest.main()
