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
import types
import unittest
from unittest import mock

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



class AfterTheFailure(unittest.TestCase):
    """In process: what the one process-wide flag (rd_run.LOCAL_FAIL) does to every later path."""

    def setUp(self):
        self.addCleanup(self.reset)

    @staticmethod
    def reset():
        rd_run.LOCAL_FAIL.update(err=None, hosts=[])
        rd_run.VERSION["started"] = False
        rd_run._STD.clear()

    def fail_now(self):
        rd_run.local_failure(OSError(errno.ENOSPC, os.strerror(errno.ENOSPC)), Broken())

    def test_the_worker_status_is_still_read_when_stderr_cannot_be_written(self):
        """Through Session.relay with our real stderr broken: the passthrough text is lost, the nonce
        STATUS lines in it never are, and the relay thread survives to the end of the stream."""
        s = rd_run.Session({"host": "x"}, [], "ab" * 16, rd_run.Timing(False))
        r, w = os.pipe()
        s.proc = types.SimpleNamespace(stderr=os.fdopen(r, "rb"), poll=lambda: 0, kill=lambda: None)
        self.addCleanup(s.proc.stderr.close)
        os.write(w, b"the command says something\n" + s.nonce.encode() + b" EXIT 3\nmore\n")
        os.close(w)
        broken = Broken()
        bad = io.TextIOWrapper(io.BufferedWriter(broken), encoding="utf-8")
        with mock.patch.object(sys, "stderr", bad):
            s.relay()
        broken.full = False                         # its leftover bytes go nowhere when it is collected
        self.assertEqual(s.exit_rc, 3)
        self.assertEqual(rd_run.LOCAL_FAIL["err"].errno, errno.ENOSPC)
        self.assertTrue(s.aborted is False)          # not live: local_failure stops only live sessions

    def test_never_run_here_or_again_after_the_failure(self):
        """The fallback and every new attempt end at local_rc(): the command never starts on this Mac."""
        execs = []
        self.fail_now()
        with mock.patch.object(sys, "stderr", io.StringIO()), \
                mock.patch.object(os, "execvpe", lambda *a: execs.append(a)), \
                mock.patch.object(rd_run, "share_after", lambda: None):
            rc = rd_run.run_local(["true"], {}, "every worker unreachable", pool_down=True)
        self.assertEqual(execs, [])
        self.assertEqual((int(rc), rc.klass), (rd_run.EXIT_NEVER_RAN, "infra"))
        h = types.SimpleNamespace(name="hp", cfg={})
        kind, rc = rd_run.attempt(h, {"wt12": "w"}, ["true"], {}, rd_run.Timing(False), 0, {}, None)
        self.assertEqual((kind, int(rc)), ("done", rd_run.EXIT_NEVER_RAN))

    def test_a_running_session_stops_and_never_sends_go(self):
        s = rd_run.Session({"host": "x"}, [], "ab" * 16, rd_run.Timing(False))
        s.ready = True
        with rd_run.LIVE_LOCK:
            rd_run.LIVE.add(s)
        self.addCleanup(rd_run.LIVE.discard, s)
        with mock.patch.object(sys, "stderr", io.StringIO()):
            self.fail_now()
        self.assertTrue(s.aborted)                  # a silent sibling shard is stopped too
        self.assertFalse(s.claim_go())

    def test_the_exit_is_infra_whatever_the_paths_returned(self):
        """main's choke point: a shard verdict, a cached pass or a later signal never survives it -
        76 when a command started anywhere, else 75."""
        for started, got, want in ((False, 0, rd_run.EXIT_NEVER_RAN), (True, 1, rd_run.EXIT_MAY_HAVE_RUN),
                                   (True, rd_run.stopped(15), rd_run.EXIT_MAY_HAVE_RUN)):
            self.reset()
            self.fail_now()
            rd_run.VERSION["started"] = started
            err = io.StringIO()
            with mock.patch.object(rd_run, "_rrun", lambda *a: (rd_run.RESULT.update(job=True), got)[1]), \
                    mock.patch.object(rd_run, "share_after", lambda: None), mock.patch.object(sys, "stderr", err):
                rc = rd_run.rrun(["true"])
            self.assertEqual(rc, want)
            self.assertIn("rrun: infra (exit %d" % want, err.getvalue())
            self.assertIn("local output write failed ([Errno 28] No space left on device)", err.getvalue())


class Broken(io.RawIOBase):
    def writable(self):
        return True

    full = True

    def write(self, b):
        if not self.full:
            return len(b)
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))


if __name__ == "__main__":
    unittest.main()
