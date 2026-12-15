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

    def test_a_full_disk_never_hangs_the_run_and_ends_it_as_infra(self):
        """The relays keep draining ssh with our stdout dead: the job runs to its end on the worker
        (2000 lines, far past the full disk) and rrun reports infra 76 at once - never its pass."""
        t0 = time.time()
        p = self.launch("/bin/sh", "-c", "i=0; while [ $i -lt 2000 ]; do echo 'line %s'; i=$((i+1)); done; "
                        "echo done > %s" % ("x" * 100, os.path.join(self.d, "finished")))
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
        self.assertIn("rrun: infra (exit 76 on mini", err)
        self.assertIn("local output write failed ([Errno 28] No space left on device); its output was lost here; "
                      "the job finished or was stopped on the worker) - free space here and rerun", err)
        self.assertNotIn("Traceback", err)
        self.assertNotIn("Exception ignored", err)
        self.assertTrue(os.path.exists(os.path.join(self.d, "finished")), "the job ran to its end on the worker")
        self.assertEqual(sum("perl" in ln for ln in self.read(self.sshlog).splitlines()), 1,
                         "never re-run: one runner session, no second attempt")


class AfterTheFailure(unittest.TestCase):
    """In process: what the one process-wide flag (rd_run.LOCAL_FAIL) does to every later path."""

    def setUp(self):
        self.addCleanup(self.reset)

    @staticmethod
    def reset():
        rd_run.LOCAL_FAIL.update(err=None)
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
        self.assertFalse(s.aborted)                  # a write failure never stops the run: it drains on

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

    def test_a_note_that_fails_before_the_fallback_exec_stops_it(self):
        """The fallback's own loud line is the first write to fail (stderr a closed pipe): no exec."""
        execs = []
        with mock.patch.object(sys, "stderr", io.TextIOWrapper(io.BufferedWriter(Broken(errno.EPIPE)),
                                                                 encoding="utf-8", write_through=True)), \
                mock.patch.object(os, "execvpe", lambda *a: execs.append(a)), \
                mock.patch.object(rd_run, "share_after", lambda: None):
            rc = rd_run.run_local(["true"], {}, "every worker unreachable", pool_down=True)
            sys.stderr.buffer.raw.full = False
        self.assertEqual(execs, [])
        self.assertEqual((int(rc), rc.klass), (rd_run.EXIT_NEVER_RAN, "infra"))
        self.assertEqual(rd_run.LOCAL_FAIL["err"].errno, errno.EPIPE)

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

    def test_a_result_line_that_cannot_be_written_is_infra(self):
        """The first failure is the result line itself (a closed stderr pipe): a pass is never reported."""
        broken = Broken(errno.EPIPE)
        with mock.patch.object(rd_run, "_rrun", lambda *a: (rd_run.RESULT.update(job=True), 0)[1]), \
                mock.patch.object(rd_run, "share_after", lambda: None), \
                mock.patch.object(sys, "stderr", io.TextIOWrapper(io.BufferedWriter(broken), encoding="utf-8",
                                                                    write_through=True)):
            rc = rd_run.rrun(["true"])
            broken.full = False
        self.assertEqual(rc, rd_run.EXIT_NEVER_RAN)


class Broken(io.RawIOBase):
    """A raw file whose writes fail (a full disk; EPIPE: a closed pipe) until `full` is cleared."""
    full = True

    def __init__(self, code=errno.ENOSPC):
        self.code = code

    def writable(self):
        return True

    def write(self, b):
        if not self.full:
            return len(b)
        raise OSError(self.code, os.strerror(self.code))


if __name__ == "__main__":
    unittest.main()
