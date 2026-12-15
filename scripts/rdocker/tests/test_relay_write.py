"""A local write error on rrun's own output (a full disk under `rrun ... > log`, a closed pipe, EIO).

2026-12-15, Nick's mini: stdout went to a file on a full disk; the stdout relay thread died of ENOSPC,
nothing drained ssh any more, ssh blocked, and rrun printed only "no output for N min" until the ssh
was killed by hand (a SIGINT then a SIGTERM did not end it: the stop's KILL went out, but the blocked
ssh could not exit). The relay must keep draining, the run end at once as a local infra failure with
the job cancelled on the worker, and the worker's STATUS lines still be read.
"""
import errno
import io
import os
import signal
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rdmods  # noqa: E402
import test_run  # noqa: E402  (fixture base + fake ssh; its TestCases are not re-collected here)

rd_run = rdmods.owner("rrun")
ENTRY = test_run.ENTRY

# rrun with its stdout on a "file" whose disk fills after FULL_AFTER bytes: the real stack (TextIOWrapper
# over a BufferedWriter over a raw file) whose raw write raises ENOSPC. Once rrun points fd 1 at
# /dev/null, writes succeed again, as they would on the real fd.
LAUNCH = r'''
import errno, io, os, runpy, sys
FULL_AFTER = int(os.environ["FULL_AFTER"])
NULL = os.stat(os.devnull)

class Full(io.RawIOBase):
    n = 0
    def writable(self):
        return True
    def fileno(self):
        return 1
    def write(self, b):
        if os.path.samestat(os.fstat(1), NULL):
            return len(b)
        if self.n + len(b) > FULL_AFTER:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        self.n += len(b)
        return os.write(1, b)

sys.stdout = io.TextIOWrapper(io.BufferedWriter(Full()), encoding="utf-8")
sys.argv = [sys.argv[1], "run"] + sys.argv[2:]
runpy.run_path(sys.argv[0], run_name="__main__")
'''


class FullDisk(test_run.RunBase):

    def launch(self, *argv, full_after=4096, **env):
        return subprocess.Popen([sys.executable, "-I", "-c", LAUNCH, ENTRY] + list(argv), cwd=self.wt,
                                env=self.env(FULL_AFTER=str(full_after), **env),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def gone(self, pid, within):
        end = time.time() + within
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            if time.time() > end:
                return False
            time.sleep(0.1)

    def test_a_full_disk_ends_the_run_as_infra_and_cancels_the_job(self):
        pidf = os.path.join(self.d, "pid")
        t0 = time.time()
        # a worker that keeps printing (paced: an unpaced `yes` would fill the worker's spool by gigabytes)
        p = self.launch("/bin/sh", "-c", "echo $$ > %s; while :; do echo 'a line of the command output %s'; "
                        "sleep 0.01; done" % (pidf, "x" * 100))
        try:
            out, err = p.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            p.send_signal(signal.SIGINT)
            time.sleep(2)
            p.send_signal(signal.SIGTERM)
            try:
                out, err = p.communicate(timeout=20)
            except subprocess.TimeoutExpired:
                p.kill()
                out, err = p.communicate()
                self.fail("rrun hung with its stdout on a full disk; SIGINT + SIGTERM did not end it:\n" + err[-3000:])
            self.fail("rrun hung with its stdout on a full disk until SIGINT + SIGTERM:\n" + err[-3000:])
        self.assertLess(time.time() - t0, 45, err[-3000:])
        self.assertEqual(p.returncode, rd_run.EXIT_MAY_HAVE_RUN, err[-3000:])
        self.assertEqual(rd_run.EXIT_CODES[p.returncode][0], "infra")
        self.assertIn("rrun: infra (exit 76", err)
        self.assertIn("local output write failed ([Errno 28] No space left on device)", err)
        self.assertIn("the job was cancelled on the Mac mini", err)
        self.assertIn("free space here and rerun", err)
        self.assertNotIn("Traceback", err)
        self.assertNotIn("Exception ignored", err)
        self.assertNotIn("no output for", err)
        self.assertTrue(self.gone(int(self.read(pidf)), 15), "the command still runs on the worker")
        self.assertEqual(sum("perl" in ln for ln in self.read(self.sshlog).splitlines()), 1,
                         "never re-run: one runner session, no second attempt")

    def test_the_worker_status_is_still_read_when_stderr_cannot_be_written(self):
        """A failing stderr loses the passthrough text, never the nonce STATUS lines in it."""
        s = rd_run.Session({"host": "x"}, [], "ab" * 16, rd_run.Timing(False))
        bad = rd_run.LocalOut(Broken())
        filt = rd_run.StatusFilter(s.nonce, bad, s.on_status)
        filt.feed(b"the command says something\n" + s.nonce.encode() + b" EXIT 3\nmore\n")
        filt.close()
        self.assertEqual(s.exit_rc, 3)
        self.assertEqual(bad.err.errno, errno.ENOSPC)


class Broken(io.RawIOBase):
    def writable(self):
        return True

    def write(self, b):
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))


if __name__ == "__main__":
    unittest.main()
