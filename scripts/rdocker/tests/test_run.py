"""rd_run (the laptop side of rrun), end to end on this machine.

A fake `ssh` (first on PATH) runs the remote command with /bin/sh locally, so the real loader,
the real rr_runner.pl (sent over stdin like on the mini), real git push/receive-pack into a bare
repo under the temp HOME's ~/rr, and the real stdin framing/heartbeat/signals are all exercised.
FAKE_SSH_DOWN=1 makes it fail like an unreachable host (255); FAKE_SSH_DROP=1 runs the remote
command and then reports a dropped connection (255) like a mid-run network loss.
"""
import contextlib
import fcntl
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import types
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rdmods  # noqa: E402

rd_run = rdmods.owner("rrun")
rd_common = rdmods.owner("RRUN_STATE")
import rd_pool  # noqa: E402
ENTRY = os.path.join(rdmods.STAGE, "rdocker.py")
RRUN = os.path.join(rdmods.STAGE, "rrun")

FAKE_SSH = r'''#!/usr/bin/python3 -I
import os, subprocess, sys
args = sys.argv[1:]
with open(os.environ["FAKE_SSH_LOG"], "a") as f:
    f.write(repr(args) + "\n")
i = 0
while i < len(args) and args[i].startswith("-"):
    i += 2 if len(args[i]) == 2 and args[i][1] in "bcDEeFIiJLlmOopQRSWw" else 1
cmd = " ".join(args[i + 1:])
host = args[i]
# per-host fakes (pool tests): FAKE_SSH_HOMES="w1=/a,w2=/b" gives each worker its own HOME;
# FAKE_SSH_PROBE_HOMES overrides it for the pool probe only; *_HOSTS lists name affected workers
def hosts(name):
    return [h for h in os.environ.get(name, "").split(",") if h]
def run_then_drop(cmd):
    # the remote command runs, then the link dies BEFORE the runner's "<nonce> EXIT <rc>" status
    # gets through (a real mid-run loss: the laptop never learns the result); FAKE_SSH_KEEP_EXIT=1
    # lets it through first (the link died during cleanup: the result is known)
    import re
    p = subprocess.Popen(["/bin/sh", "-c", cmd], stderr=subprocess.PIPE)
    for line in iter(p.stderr.readline, b""):
        if os.environ.get("FAKE_SSH_KEEP_EXIT") or not re.match(rb"^[0-9a-f]{32} EXIT ", line):
            os.write(2, line)
    p.wait()
    sys.exit(255)
homes = dict(x.split("=", 1) for x in os.environ.get("FAKE_SSH_HOMES", "").split(",") if "=" in x)
is_probe = "slots_busy" in cmd
if is_probe:
    homes.update(x.split("=", 1) for x in os.environ.get("FAKE_SSH_PROBE_HOMES", "").split(",") if "=" in x)
if host in homes:
    os.environ["HOME"] = homes[host]
if host in hosts("FAKE_SSH_DOWN_HOSTS") or (host in hosts("FAKE_SSH_RUNDOWN_HOSTS") and not is_probe):
    sys.stderr.write("ssh: connect to host %s port 22: Operation timed out\n" % host)
    sys.exit(255)
if host in hosts("FAKE_SSH_DROP_HOSTS") and "rrun-runner" in cmd:
    run_then_drop(cmd)
if os.environ.get("FAKE_SSH_DOWN") or os.path.exists(os.environ.get("FAKE_SSH_DOWN_FILE") or "/nonexistent"):
    sys.stderr.write("ssh: connect to host %s port 22: Operation timed out\n" % args[i])
    sys.exit(255)
if os.environ.get("FAKE_SSH_DROP") and "perl" in cmd:
    run_then_drop(cmd)
if os.environ.get("FAKE_SSH_HANG_DIR") and "perl" in cmd:
    import time
    d = os.environ["FAKE_SSH_HANG_DIR"]
    os.read(0, 4096)                       # pushed; the mini is "preparing" (e.g. waiting for a slot)
    open(os.path.join(d, "up"), "w").close()
    while not os.path.exists(os.path.join(d, "drop")):
        time.sleep(0.05)
    sys.exit(255)                          # then the link dies
if host in hosts("FAKE_SSH_QUIET_HOSTS") and "rrun-runner" in cmd:
    os.read(0, 4096)                       # a stalled link: the runner heard nothing, gave up before GO, and
    sys.exit(int(os.environ["FAKE_SSH_QUIET_RC"]))   # its exit code came through once the link recovered
if os.environ.get("FAKE_SSH_EARLY_DROP") and "perl" in cmd:
    os.read(0, 4096)                       # the push worked; the session dies before READY
    sys.exit(255)
if os.environ.get("FAKE_SSH_CUT_AFTER_GO") and "perl" in cmd:
    # relay both ways, but when the laptop answers READY with GO, drop the link instead of
    # delivering it: the runner sees EOF, the laptop sees 255 after having written GO
    import threading
    p = subprocess.Popen(["/bin/sh", "-c", cmd], stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    ready = threading.Event()
    def err():
        seen = b""
        while True:
            b = os.read(p.stderr.fileno(), 65536)
            if not b:
                break
            seen = (seen + b)[-200:]
            os.write(2, b)
            if b" READY\n" in seen:
                ready.set()
    threading.Thread(target=err, daemon=True).start()
    while True:
        b = os.read(0, 65536)
        if not b:
            break
        if ready.is_set() and b"GO\n" in b:
            break                          # GO lost in transit
        p.stdin.write(b)
        p.stdin.flush()
    p.stdin.close()
    os._exit(255)                          # the transport is gone now, whatever the worker does next
down_n = int(os.environ.get("FAKE_SSH_DOWN_AFTER_DROP") or 0)
if down_n and "perl" in cmd and os.path.exists(os.environ["FAKE_SSH_DROP_FLAG"]):
    # the link stays down for the next down_n sessions (Tailscale relinking), each failing like ssh does
    cf = os.environ["FAKE_SSH_DROP_FLAG"] + ".tries"
    k = int(open(cf).read()) if os.path.exists(cf) else 0
    if k < down_n:
        open(cf, "w").write(str(k + 1))
        sys.stderr.write(os.environ.get("FAKE_SSH_DOWN_SAYS",
                                        "ssh: connect to host %s port 22: Operation timed out\n" % host))
        sys.exit(255)
slow = float(os.environ.get("FAKE_SSH_SLOW_AFTER_DROP") or 0)
if slow and "perl" in cmd and os.path.exists(os.environ["FAKE_SSH_DROP_FLAG"]):
    import time
    time.sleep(slow)                       # a slow link: the runner's first word comes this much later
once = os.environ.get("FAKE_SSH_DROP_ONCE_AT")
if once and "perl" in cmd and not os.path.exists(os.environ["FAKE_SSH_DROP_FLAG"]):
    # relay both ways until the command's stdout shows FAKE_SSH_DROP_ONCE_AT, then the link dies
    # (we exit 255; the remote side is left running with broken pipes, like sshd after a lost link).
    # Only once: the reconnect after it goes through.
    import threading
    open(os.environ["FAKE_SSH_DROP_FLAG"], "w").close()
    p = subprocess.Popen(["/bin/sh", "-c", cmd], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE)
    def pump(src, dst):
        while True:
            b = os.read(src, 65536)
            if not b:
                break
            os.write(dst, b)
    threading.Thread(target=pump, args=(p.stderr.fileno(), 2), daemon=True).start()
    def feed():
        try:
            pump(0, p.stdin.fileno())
        except OSError:
            pass
    threading.Thread(target=feed, daemon=True).start()
    seen = b""
    while True:
        b = os.read(p.stdout.fileno(), 65536)
        if not b:
            break
        seen += b
        k = seen.find(once.encode())
        if k >= 0:
            os.write(1, b[:len(b) - (len(seen) - k - len(once))])   # up to the marker, then gone
            wipe = os.environ.get("FAKE_SSH_WIPE")        # ...and the worker's spool with it
            for n in (os.listdir(wipe) if wipe and os.path.isdir(wipe) else []):
                os.unlink(os.path.join(wipe, n))
            says = os.environ.get("FAKE_SSH_DROP_SAYS")   # ssh's own words as it gives up on the link
            if says:
                import time
                time.sleep(0.3)                           # after the remote's last stderr bytes
                os.write(2, says.encode())
            os._exit(255)
        os.write(1, b)
    sys.exit(p.wait())
os.execv("/bin/sh", ["/bin/sh", "-c", cmd])
'''
FAKE_DOCKER = "#!/bin/sh\nexit 0\n"


def wfile(path, text, mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    if mode:
        os.chmod(path, mode)


class RunBase(unittest.TestCase):
    """Fixture: a temp HOME, a git worktree, fake ssh/docker; no tests of its own."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="rrun-", dir=rdmods.TEST_HOME)
        self.home = os.path.join(self.d, "home")
        self.bin = os.path.join(self.d, "bin")
        os.makedirs(self.home)
        wfile(os.path.join(self.bin, "ssh"), FAKE_SSH, 0o755)
        wfile(os.path.join(self.bin, "docker"), FAKE_DOCKER, 0o755)
        self.sshlog = os.path.join(self.d, "ssh.log")
        self.wt = os.path.join(self.d, "wt")
        files = {".gitignore": "node_modules\n.env*\nignored.txt\n", "a.txt": "a\n",
                 "mod.txt": "old\n", "del.txt": "bye\n", "staged.txt": "s0\n", "sub/keep.txt": "k\n"}
        for n, c in files.items():
            wfile(os.path.join(self.wt, n), c)
        self.write_cfg()                    # no fleet: the single configured host (pool tests: test_pool)
        self.git("init", "-q", self.wt)
        self.git("-C", self.wt, "add", "-A")
        self.git("-C", self.wt, "commit", "-qm", "init")

    def tearDown(self):
        # a test that fails mid-run must not leave its rrun / fake runner / command looping (one
        # did, for 10 h, on 2026-10-15): every process of ours names self.d on its command line
        subprocess.run(["pkill", "-KILL", "-f", self.d], capture_output=True)
        shutil.rmtree(self.d, True)

    def write_cfg(self, **kw):
        cfgd = os.path.join(self.home, ".config", "rdocker")
        os.makedirs(cfgd, exist_ok=True)
        with open(os.path.join(cfgd, "config.json"), "w") as f:
            # rr_warm_trigger off: a job never starts a background `rdocker warm` in these tests
            json.dump(dict({"fleet_path": os.path.join(self.d, "no-fleet.json"), "rr_warm_trigger": False}, **kw), f)

    @staticmethod
    def read(path):
        with open(path) as f:
            return f.read()

    def env(self, **extra):
        return rdmods.child_env(self.home, self.bin, FAKE_SSH_LOG=self.sshlog,
                                RR_PATH=rdmods.safe_path(self.bin),
                                RR_REAL_DOCKER=os.path.join(self.bin, "docker"), **extra)

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c",
                               "commit.gpgsign=false"] + list(args), env=self.env(), check=True,
                              capture_output=True, text=True).stdout

    def rrun(self, *argv, cwd=None, timeout=60, **env):
        return subprocess.run([RRUN] + list(argv), cwd=cwd or self.wt, env=self.env(**env),
                              capture_output=True, text=True, timeout=timeout)

    def popen(self, *argv, **env):
        return subprocess.Popen([RRUN] + list(argv), cwd=self.wt, env=self.env(**env),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def hold_lanes(self, n=3):
        """flock every worktree lane (3 = fleet.json wt_lanes' default; no fleet here) -> the fds."""
        rr = rd_run.resolve_worktree(self.wt)
        st = os.path.join(self.home, ".local", "state", "rdocker")
        os.makedirs(st, exist_ok=True)
        fds = []
        for k in range(n):
            fd = os.open(os.path.join(st, "rrun-%s%s.lock" % (rr["wt12"], ".%d" % k if k else "")),
                         os.O_RDWR | os.O_CREAT)
            fcntl.flock(fd, fcntl.LOCK_EX)
            fds.append(fd)
        return fds

    @staticmethod
    def drop(fds):
        for fd in fds:
            os.close(fd)

    def mirror(self):
        w = os.path.join(self.home, "rr", "w2")
        names = [n for n in os.listdir(w) if not n.startswith(".")]
        self.assertEqual(len(names), 1, names)
        return os.path.join(w, names[0])

    def dirty(self):
        """modified, staged, deleted, untracked, ignored, env (incl. symlinks), node_modules."""
        wt = self.wt
        wfile(os.path.join(wt, "mod.txt"), "new\n")
        wfile(os.path.join(wt, "staged.txt"), "s1\n")
        self.git("-C", wt, "add", "staged.txt")
        os.unlink(os.path.join(wt, "del.txt"))
        wfile(os.path.join(wt, "new.txt"), "untracked\n")
        wfile(os.path.join(wt, "run.sh"), "#!/bin/sh\necho hi\n", 0o755)
        wfile(os.path.join(wt, "ignored.txt"), "ignored\n")
        wfile(os.path.join(wt, ".env"), "SECRET=1\n")
        wfile(os.path.join(wt, "sub", ".env.test.local"), "T=1\n")
        wfile(os.path.join(wt, "sub", ".env.production"), "NOT_ALLOWED=1\n")
        wfile(os.path.join(wt, "node_modules", ".env"), "NM=1\n")
        wfile(os.path.join(wt, "node_modules", "x.js"), "x\n")
        wfile(os.path.join(self.d, "real-env"), "LINKED=1\n")
        os.symlink(os.path.join(self.d, "real-env"), os.path.join(wt, "sub", ".env.local"))
        os.symlink(self.d, os.path.join(wt, ".env.local"))          # -> a dir: never followed
        os.symlink("../a.txt", os.path.join(wt, "sub", ".env.test.inside"))   # inside: followed
        wfile(os.path.join(wt, "deep", "x", ".env"), "DEEP=1\n")     # not a root/cwd/deps dir
        os.symlink("a.txt", os.path.join(wt, "link.txt"))            # plain symlink: never sent


class ActiveRunsPidReuse(unittest.TestCase):
    def test_a_reused_pid_is_not_the_run_it_recorded(self):
        """communications 2026-12-24: the Mac restarted at 13:42, the 13:30 run's pid became
        ssh-agent's, and `rdocker status` showed the dead run as running on win1 for hours. A pid
        counts as the run only if that process started no later than the run did."""
        now = time.time()
        with tempfile.TemporaryDirectory() as d:
            state = os.path.join(d, "rrun.json")
            me = str(os.getpid())
            for ts, want in ((now, [me]), (now - 10 * 86400, [])):
                with open(state, "w") as f:
                    json.dump({"active": {me: {"ts": ts, "argv": "x", "host": "w"}}}, f)
                with mock.patch.object(rd_run.rd_common, "RRUN_STATE", state):
                    self.assertEqual([k for k, _ in rd_run.active_runs(now)], want)


class RunTest(RunBase):
    # ---------------------------------------------------------------------------- end to end
    def test_happy_path_rc_and_argv(self):
        r = self.rrun("/bin/sh", "-c", "echo out; echo err >&2; exit 7")
        self.assertEqual(r.returncode, 7, r.stderr)
        self.assertEqual(r.stdout, "out\n")
        self.assertIn("err\n", r.stderr)
        self.assertNotIn("STARTED", r.stderr)
        r = self.rrun("--", "/bin/sh", "-c", "exit 0")
        self.assertEqual(r.returncode, 0, r.stderr)
        args = ["a b", "q'\"", "$(echo x)", "`id`", "*", "", "line1\nline2"]
        r = self.rrun("printf", "[%s]\\n", *args)
        self.assertEqual(r.stdout, "".join("[%s]\n" % a for a in args), r.stderr)
        r = self.rrun("-e", "FOO=x y 'q'", "-e", "BAR=", "/bin/sh", "-c", 'printf "%s|%s|%s" "$FOO" "$BAR" "$RRUN_REMOTE"')
        self.assertEqual(r.stdout, "x y 'q'||1", r.stderr)
        # -e NAME forwards our own value (the hook's `FOO=v rrun -e FOO ...` keeps it out of argv)
        r = self.rrun("-e", "SECRETV", "-e", "UNSETV", "/bin/sh", "-c", 'printf "%s|%s" "$SECRETV" "${UNSETV-unset}"',
                      SECRETV="s3 cr$t")
        self.assertEqual(r.stdout, "s3 cr$t|unset", r.stderr)
        self.assertIn("-e UNSETV: not set here, not passed", r.stderr)
        self.assertNotIn("s3 cr$t", self.read(self.sshlog))     # never in an ssh argv
        # the push went over our own master, through the ~ URL, with hooks off
        log = self.read(self.sshlog)
        self.assertIn("ControlPath=~/.ssh/rr-%C", log)
        self.assertIn("git -c core.hooksPath=/dev/null receive-pack", log)
        bare = [n for n in os.listdir(os.path.join(self.home, "rr", "git"))]
        self.assertEqual(len(bare), 1)
        self.assertRegex(bare[0], r"^wt\.[0-9a-f]{8}\.git$")
        cfg = subprocess.run(["git", "-C", os.path.join(self.home, "rr", "git", bare[0]), "config",
                              "receive.fsckObjects"], capture_output=True, text=True).stdout
        self.assertEqual(cfg.strip(), "true")
        st = json.loads(self.read(rd_common.RRUN_STATE.replace(rdmods.TEST_HOME, self.home)))
        self.assertEqual(st["last"]["target"], "mini")
        route = self.read(os.path.join(self.home, ".local", "state", "rdocker", "route.log"))
        self.assertRegex(route, r"mini  rrun     /bin/sh -c 'echo out.*rc=7 [0-9.]+s")

    def test_relcwd_and_prefix_deps(self):
        r = self.rrun("/bin/pwd", cwd=os.path.join(self.wt, "sub"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), os.path.join(os.path.realpath(self.mirror()), "sub"))
        top = self.wt
        for d in ("", "server", "server/src/x"):
            os.makedirs(os.path.join(top, d), exist_ok=True)
        wfile(os.path.join(top, "package-lock.json"), "{}")
        wfile(os.path.join(top, "server", "package-lock.json"), "{}")
        wfile(os.path.join(top, "client", "package-lock.json"), "{}")
        self.assertEqual(rd_run.deps_dirs(top, "server/src/x", ["npm", "test"]), ["server"])
        self.assertEqual(rd_run.deps_dirs(top, "docs", ["npm", "test"]), [""])
        # repo root: also every first-level subproject installed on the laptop (node_modules present)
        os.makedirs(os.path.join(top, "server", "node_modules"))
        self.assertEqual(rd_run.deps_dirs(top, "", ["npm", "run", "x"]), ["server", ""])
        self.assertEqual(rd_run.deps_dirs(top, "client", ["npm", "test"]), ["client"])
        self.assertEqual(rd_run.deps_dirs(top, "", ["npm", "--prefix", "client", "run", "t"]), ["server", "", "client"])
        # dentall's demo generator loads server/'s ts-morph even when run from client/
        for argv in (["npm", "run", "gen:demo-endpoints", "--", "--check"],
                     ["node", "scripts/gen-demo-endpoints.mjs", "--check"]):
            self.assertEqual(rd_run.deps_dirs(top, "client", argv), ["server", "client"])
        self.assertEqual(rd_run.deps_dirs(top, "server", ["npm", "--prefix=../client", "--prefix", "/etc"]),
                         ["server", "client"])

    def test_root_command_installs_git_tracked_subprojects(self):
        # a repo-root command can load a subproject the laptop never installed (dentall
        # run-guard-tier needs-install runs client/ guards): tracked lockfile dirs are kept too
        top = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, top, True)
        for d in ("client", "server", "admin-client", "ref-copy"):
            os.makedirs(os.path.join(top, d))
            wfile(os.path.join(top, d, "package-lock.json"), "{}")
        os.makedirs(os.path.join(top, "server", "node_modules"))
        subprocess.run(["git", "init", "-q", top], check=True)
        subprocess.run(["git", "-C", top, "add", "client", "server", "admin-client"], check=True)
        self.assertEqual(rd_run.deps_dirs(top, "", ["node", "scripts/x.mjs"]),
                         ["admin-client", "client", "server"])

    def test_every_send_of_a_run_has_the_code_it_was_started_with(self):
        """A commit made while the run waited: neither the old commit nor a new diff has what was uncommitted before."""
        cfg = dict(rd_common.DEFAULTS, host="w")
        wfile(os.path.join(self.wt, "mod.txt"), "the new test\n")
        wt = rd_run.with_snapshot(cfg, rd_run.resolve_worktree(self.wt), [])
        sent = []

        class Stop(Exception):
            pass

        def frames(h, wt, argv, env, deps, tar, envs, deleted, *a, **k):
            sent.append((wt["sha"], tar, deleted))
            raise Stop

        def send(t0):
            with mock.patch.object(rd_run, "push"), mock.patch.object(rd_run, "runner_frames", frames), \
                    mock.patch.object(rd_run, "_EDIT_NOTED", []), contextlib.redirect_stderr(io.StringIO()) as err, \
                    self.assertRaises(Stop):
                rd_run.attempt(rd_pool.Host("w", cfg), wt, ["true"], [], rd_run.Timing(False), t0,
                               rd_pool.classify(["true"]), True, deps=[])
            return err.getvalue()
        waited = time.monotonic() - 60
        self.assertNotIn("changed since", send(waited))
        subprocess.run(["git", "-C", self.wt, "commit", "-q", "-am", "while it waited"], check=True)
        wfile(os.path.join(self.wt, "del.txt"), "a later edit\n")
        self.assertIn("changed since", send(waited))
        self.assertEqual(sent[0], sent[1])
        with tarfile.open(fileobj=io.BytesIO(sent[1][1])) as t:
            self.assertEqual(t.extractfile("mod.txt").read(), b"the new test\n")
            self.assertNotIn("del.txt", t.getnames())

    def test_the_snapshot_is_taken_before_the_run_waits_for_anything(self):
        src = {"at": None}

        def lanes(*a, **k):
            wfile(os.path.join(self.wt, "mod.txt"), "an edit during the wait\n")

        def prepare(cfg, wt, *a):
            with tarfile.open(fileobj=io.BytesIO(wt["overlay"][0])) as t:
                src["at"] = t.extractfile("mod.txt").read()
            raise SystemExit
        wfile(os.path.join(self.wt, "mod.txt"), "as started\n")
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        os.chdir(self.wt)
        with mock.patch.object(rd_run, "take_wt_lanes", lanes), mock.patch.object(rd_run, "cache_prepare", prepare), \
                self.assertRaises(SystemExit):
            rd_run._rrun(["npx", "vitest", "run"], [], dict(os.environ))
        self.assertEqual(src["at"], b"as started\n")

    def test_a_run_whose_files_cannot_be_read_never_runs(self):
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        os.chdir(self.wt)
        for error in (OSError("disk"), rd_run.RunError("git")):
            with mock.patch.object(rd_run, "build_overlay", side_effect=error), \
                    mock.patch.object(rd_run, "take_wt_lanes", side_effect=AssertionError("went on")):
                rc = rd_run._rrun(["npx", "vitest", "run"], [], dict(os.environ))
            self.assertEqual((int(rc), rc.klass), (rd_run.EXIT_NEVER_RAN, "infra"))

    def test_the_overlay_is_against_the_commit_that_is_sent(self):
        """A commit can land between reading HEAD and listing the changes."""
        sha = rd_run.resolve_worktree(self.wt)["sha"]
        wfile(os.path.join(self.wt, "mod.txt"), "x\n")
        subprocess.run(["git", "-C", self.wt, "commit", "-q", "-am", "in between"], check=True)
        self.assertIn("mod.txt", rd_run.build_overlay(dict(rd_common.DEFAULTS), self.wt, sha)[1])

    def test_overlay_and_deleted(self):
        self.dirty()
        cfg = dict(rd_common.DEFAULTS)
        tar, files, envs, deleted = rd_run.build_overlay(cfg, self.wt, "HEAD", ["", "sub"])
        self.assertEqual(sorted(files), ["mod.txt", "new.txt", "run.sh", "staged.txt"])
        # sub/.env.local -> a file outside the worktree: skipped; deep/.env: not a root/cwd/deps
        # dir; sub/.env.inside -> a worktree file: fine
        self.assertEqual(envs, [".env", "sub/.env.test.inside", "sub/.env.test.local"])
        self.assertEqual(deleted, ["del.txt"])
        with tarfile.open(fileobj=io.BytesIO(tar)) as t:
            mem = {m.name: m for m in t.getmembers()}
            self.assertTrue(all(m.isreg() for m in mem.values()))
            self.assertEqual(t.extractfile(mem["sub/.env.test.inside"]).read(), b"a\n")
            self.assertEqual(mem[".env"].mode, 0o600)
            self.assertEqual(mem["run.sh"].mode, 0o700)
        self.assertEqual(rd_run.build_overlay(cfg, self.wt, "HEAD")[2], [".env"])     # root only
        # ... and on the "mini": the mirror has them, deleted/ignored/node_modules/symlinks do not
        r = self.rrun("/bin/sh", "-c", "cd .. && find . -path ./.git -prune -o -type f -print | LC_ALL=C sort; "
                      "cat mod.txt staged.txt", cwd=os.path.join(self.wt, "sub"))   # cwd sub => sub/.env*
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("not copying sub/.env.local: it resolves outside this worktree", r.stderr)
        listed = [x for x in r.stdout.splitlines() if x.startswith("./")]
        self.assertEqual(listed, ["./.env", "./.gitignore", "./a.txt", "./mod.txt", "./new.txt", "./run.sh",
                                  "./staged.txt", "./sub/.env.test.inside", "./sub/.env.test.local",
                                  "./sub/keep.txt"])
        self.assertTrue(r.stdout.endswith("new\ns1\n"), r.stdout)
        # env files are gone from the mirror after the run
        m = self.mirror()
        self.assertFalse(os.path.exists(os.path.join(m, ".env")))
        self.assertFalse(os.path.exists(os.path.join(m, "sub", ".env.test.local")))

    def test_spoofed_status_lines_pass_through(self):
        fake = "f" * 32
        r = self.rrun("/bin/sh", "-c", 'echo "%s STARTED" >&2; echo "%s KEPT x" >&2; exit 3' % (fake, fake))
        self.assertEqual(r.returncode, 3)
        self.assertIn(fake + " STARTED\n", r.stderr)          # relayed, not swallowed
        self.assertNotIn("containers stay", r.stderr)          # a forged KEPT triggers nothing
        seen = []
        out = io.BytesIO()
        f = rd_run.StatusFilter("a" * 32, out, seen.append)
        for chunk in (b"pro", b"gress 10%\n", b"aaaa", b"a" * 28 + b" STA", b"RTED\nx", b"\n",
                      b"b" * 32 + b" STARTED\n", b"aa", b"x\n"):
            f.feed(chunk)
        f.close()
        self.assertEqual(seen, ["STARTED"])
        self.assertEqual(out.getvalue(), b"progress 10%\nx\n" + b"b" * 32 + b" STARTED\naax\n")
        # a status line glued to stderr that had no trailing newline is still ours, never leaked
        seen, out = [], io.BytesIO()
        f = rd_run.StatusFilter("a" * 32, out, seen.append)
        for chunk in (b"50% done", b"a" * 32 + b" KEPT pg1\n", b"tail", b"a" * 10, b"a" * 22 + b" READY\n"):
            f.feed(chunk)
        f.close()
        self.assertEqual(seen, ["KEPT pg1", "READY"])
        self.assertEqual(out.getvalue(), b"50% done\ntail\n")

    # ---------------------------------------------------------------------------- fallback
    def test_unreachable_falls_back_locally_or_75_strict(self):
        r = self.rrun("/bin/sh", "-c", 'echo "mode=$RDOCKER_MODE"; exit 4', FAKE_SSH_DOWN="1",
                      RRUN_RECONNECT_WAIT="0")
        self.assertEqual(r.returncode, 4, r.stderr)
        self.assertEqual(r.stdout, "mode=local\n")
        # the pool failed: one loud line, and route.log's own decision for it (the steward counts it)
        self.assertRegex(r.stderr, r"^rrun: pool unavailable \(Mac mini unreachable \(.*\), and it did not come back "
                                   r"within 0 s\), ran LOCALLY on this Mac\n$")
        route = self.read(os.path.join(self.home, ".local", "state", "rdocker", "route.log"))
        self.assertRegex(route.splitlines()[-1], r"^\S+ \S+ fallback-local rrun .* rc=exec ")
        self.assertRegex(route.splitlines()[-1], r"\twhy=Mac_mini_unreachable_\S*$|\t.* why=Mac_mini_unreachable_\S*")
        self.assertEqual(len([ln for ln in route.splitlines() if " rrun " in ln]), 1, route)   # one line, not two
        r = self.rrun("/bin/sh", "-c", "echo ran", FAKE_SSH_DOWN="1", RRUN_STRICT="1",
                      RRUN_RECONNECT_WAIT="0")
        self.assertEqual(r.returncode, 75)
        self.assertEqual(r.stdout, "")
        self.assertNotIn("LOCALLY", r.stderr)
        # a push to a missing repo (mini fine, push broken) is the same "before anything started"
        r = self.rrun("/bin/sh", "-c", "echo ran", RRUN_GIT_URL=os.path.join(self.d, "nope", "x.git"))
        self.assertEqual((r.returncode, r.stdout), (0, "ran\n"), r.stderr)
        self.assertIn("git push to the mini failed", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.home, "rr", "w2")))

    def test_unreachable_waits_for_the_mini_then_runs_there(self):
        """A short outage before the command started: rrun waits and runs it on the mini, not here."""
        down = os.path.join(self.d, "down")
        open(down, "w").close()
        p = subprocess.Popen([RRUN, "/bin/sh", "-c", 'echo "mode=$RDOCKER_MODE"'], cwd=self.wt,
                             env=self.env(FAKE_SSH_DOWN_FILE=down, RRUN_RECONNECT_WAIT="30",
                                          RRUN_RECONNECT_POLL="0.2"),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(1.5)
        os.unlink(down)                                        # the mini comes back
        out, err = p.communicate(timeout=60)
        self.assertEqual((p.returncode, out), (0, "mode=\n"), err)    # ran remotely, not local
        self.assertIn("waiting up to 30 s for it to come back", err)
        self.assertIn("the Mac mini is back - trying there again", err)
        self.assertNotIn("running on the laptop", err)

    def test_unreachable_too_long_falls_back_after_the_wait(self):
        t0 = time.time()
        r = self.rrun("/bin/sh", "-c", 'echo "mode=$RDOCKER_MODE"', FAKE_SSH_DOWN="1",
                      RRUN_RECONNECT_WAIT="1", RRUN_RECONNECT_POLL="0.2")
        self.assertEqual((r.returncode, r.stdout), (0, "mode=local\n"), r.stderr)
        self.assertGreaterEqual(time.time() - t0, 1.0)
        self.assertIn("rrun: pool unavailable (Mac mini unreachable", r.stderr)
        self.assertIn("did not come back within 1 s), ran LOCALLY on this Mac", r.stderr)

    def test_stopped_while_waiting_for_the_mini_runs_nowhere(self):
        marker = os.path.join(self.d, "ran")
        p = subprocess.Popen([RRUN, "/bin/sh", "-c", "echo x >> %s" % marker], cwd=self.wt,
                             env=self.env(FAKE_SSH_DOWN="1", RRUN_RECONNECT_WAIT="60",
                                          RRUN_RECONNECT_POLL="0.2"),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        time.sleep(2.5)
        p.send_signal(signal.SIGTERM)
        _, err = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 128 + signal.SIGTERM, err)
        self.assertIn(b"waiting up to 60 s", err)
        self.assertIn(b"not running it anywhere", err)
        self.assertFalse(os.path.exists(marker))

    def test_255_before_ready_falls_back_once(self):
        marker = os.path.join(self.d, "ran")
        r = self.rrun("/bin/sh", "-c", 'echo "$RDOCKER_MODE" >> %s' % marker, FAKE_SSH_EARLY_DROP="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("rrun: pool unavailable (lost the Mac mini before the command started), ran LOCALLY on this Mac",
                      r.stderr)
        self.assertEqual(self.read(marker), "local\n")        # exactly one run, on the laptop
        ok, _, detail = rd_run.status_row(time.time())
        st = json.loads(self.read(rd_common.RRUN_STATE.replace(rdmods.TEST_HOME, self.home)))
        self.assertEqual(st["active"], {})                     # no stale "mini slot busy"
        self.assertEqual(st["last"]["target"], "fallback-local")

    def test_origin_base_branches_reach_the_mini(self):
        """`origin/dev` resolves inside rrun (guards diff against it); a missing base is skipped."""
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.wt, capture_output=True,
                             text=True, env=self.env()).stdout.strip()
        subprocess.run(["git", "update-ref", "refs/remotes/origin/dev", sha], cwd=self.wt, check=True,
                       env=self.env())
        r = self.rrun("git", "rev-parse", "origin/dev")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), sha)
        r = self.rrun("git", "rev-parse", "-q", "--verify", "origin/main")
        self.assertEqual(r.returncode, 1)                       # not present locally: not invented

    def commit_on(self, parent, msg):
        return self.git("-C", self.wt, "commit-tree", "-p", parent, "-m", msg, "HEAD^{tree}").strip()

    def set_dev(self, sha):
        self.git("-C", self.wt, "update-ref", "refs/remotes/origin/dev", sha)

    def dev_seen_by_a_run(self):
        r = self.rrun("git", "rev-parse", "origin/dev")
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_a_clone_that_is_behind_never_moves_the_shared_base_back(self):
        """origin/dev on a worker is shared by every Mac's runs: an older one must not replace it."""
        old = self.git("-C", self.wt, "rev-parse", "HEAD").strip()
        new = self.commit_on(old, "dev moved")
        self.set_dev(new)
        self.assertEqual(self.dev_seen_by_a_run(), new)
        self.set_dev(old)                                       # a clone that has not fetched
        self.assertEqual(self.dev_seen_by_a_run(), new)
        newer = self.commit_on(new, "dev moved again")
        self.set_dev(newer)
        self.assertEqual(self.dev_seen_by_a_run(), newer)
        rewritten = self.commit_on(old, "dev was force-pushed")
        self.set_dev(rewritten)
        self.assertEqual(self.dev_seen_by_a_run(), rewritten)
        bare = os.path.join(self.home, "rr", "git", rd_run.resolve_worktree(self.wt)["slug"] + ".git")
        self.assertEqual(self.git("-C", bare, "for-each-ref", "refs/rrbase/"), "")    # nothing left behind

    def test_a_base_that_a_job_moved_is_put_back_by_the_next_run(self):
        """origin/dev on a worker is shared: a job that set it to its own candidate gave everyone after it false guards."""
        old = self.git("-C", self.wt, "rev-parse", "HEAD").strip()
        dev = self.commit_on(old, "dev")
        self.set_dev(dev)
        self.assertEqual(self.dev_seen_by_a_run(), dev)
        r = self.rrun("/bin/sh", "-c", "git update-ref refs/remotes/origin/dev $(git commit-tree -p origin/dev -m candidate"
                      " 'HEAD^{tree}') && git log -1 --format=%s origin/dev")
        self.assertEqual((r.returncode, r.stdout), (0, "candidate\n"), r.stderr)
        self.assertEqual(self.dev_seen_by_a_run(), dev)
        self.set_dev(old)                                       # a clone that has not fetched
        self.assertEqual(self.dev_seen_by_a_run(), dev)

    def test_clones_that_borrow_objects_share_the_lenders_repo_on_the_worker(self):
        """12-30: agents' `git clone --shared` copies (and copies of those) each sent the whole history to every
        worker, 2-5 min a time, and hit the 300 s limit."""
        shared = os.path.join(self.d, "copy")
        nested = os.path.join(self.d, "copy of the copy")
        full = os.path.join(self.d, "full")
        self.git("clone", "-q", "--shared", self.wt, shared)
        self.git("clone", "-q", "--shared", shared, nested)
        self.git("clone", "-q", "--no-hardlinks", self.wt, full)
        ids = [rd_run.resolve_worktree(d) for d in (self.wt, shared, nested, full)]
        self.assertEqual([i["slug"] == ids[0]["slug"] for i in ids], [True, True, True, False])
        self.assertEqual(len({i["wt12"] for i in ids}), 4)                    # each its own checkout there
        old = self.git("-C", self.wt, "rev-parse", "HEAD").strip()
        dev = self.commit_on(old, "the real dev")
        self.set_dev(dev)
        self.git("-C", nested, "update-ref", "refs/remotes/origin/dev", self.git(
            "-C", nested, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "this copy's own dev").strip())
        self.git("-C", nested, "commit", "-q", "--allow-empty", "-m", "work in the copy")
        head = self.git("-C", nested, "rev-parse", "HEAD").strip()
        r = self.rrun("git", "rev-parse", "HEAD", "refs/remotes/origin/dev", cwd=nested)
        self.assertEqual((r.returncode, r.stdout.split()), (0, [head, dev]), r.stderr)
        self.assertEqual(self.dev_seen_by_a_run(), dev)                       # nor did it move the shared one

    def test_a_push_alone_leaves_the_shared_base_to_the_runs(self):
        """A run that is still waiting (or only warms) has pushed, but a running guard sees no change."""
        old = self.git("-C", self.wt, "rev-parse", "HEAD").strip()
        self.set_dev(self.commit_on(old, "dev moved"))
        seen = self.dev_seen_by_a_run()
        self.set_dev(old)
        wt = rd_run.resolve_worktree(self.wt)
        bare = os.path.join(self.home, "rr", "git", wt["slug"] + ".git")
        base = ["+%s:refs/remotes/origin/dev" % old]
        self.git("-C", self.wt, "push", "-q", "-f", bare, *rd_run.base_on_the_wire(base, wt["wt12"]))
        self.assertEqual(self.git("-C", bare, "rev-parse", "refs/remotes/origin/dev").strip(), seen)

    def test_stopped_before_ready_never_falls_back(self):
        """A tool timeout TERMs rrun while the mini is still preparing; the link then drops.
        That must end the run, not start it on the laptop."""
        marker = os.path.join(self.d, "ran")
        hang = os.path.join(self.d, "hang")
        os.makedirs(hang)
        e = self.env(FAKE_SSH_HANG_DIR=hang)
        p = subprocess.Popen([RRUN, "/bin/sh", "-c", "echo x >> %s" % marker], cwd=self.wt, env=e,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        end = time.time() + 30
        while not os.path.exists(os.path.join(hang, "up")):
            self.assertLess(time.time(), end, "fake ssh never came up")
            time.sleep(0.05)
        p.send_signal(signal.SIGTERM)
        time.sleep(0.3)
        open(os.path.join(hang, "drop"), "w").close()
        _, err = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 128 + signal.SIGTERM, err)
        self.assertIn(b"not running it anywhere", err)
        self.assertFalse(os.path.exists(marker))              # not run on the laptop either
        route = self.read(os.path.join(self.home, ".local", "state", "rdocker", "route.log"))
        self.assertRegex(route, r" rc=%d " % (128 + signal.SIGTERM))   # the exit code the caller saw, not ssh's

    def test_connection_lost_after_go_but_go_never_arrived_is_known_and_safe(self):
        """GO was written, then the link died before it arrived. The reconnect finds the run never
        started there (NORUN), so it is a loss BEFORE the start: today's rule for that (here: one
        retry, then the laptop) applies - exactly one run in all, never a guess. (Before
        2026-11-11 this was exit 75: the laptop could not know.)"""
        self.write_cfg(rr_reattach_backoff_s=[0, 0, 0])
        marker = os.path.join(self.d, "ran")
        r = self.rrun("/bin/sh", "-c", 'echo "$RDOCKER_MODE" >> %s' % marker, FAKE_SSH_CUT_AFTER_GO="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("reconnecting (try 1,", r.stderr)
        self.assertIn("before the command started (it never ran there)", r.stderr)
        self.assertEqual(self.read(marker), "local\n")        # exactly one run, on the laptop

    def test_a_command_exiting_255_itself_is_its_result_not_a_lost_link(self):
        r = self.rrun("/bin/sh", "-c", "echo out; exit 255")
        self.assertEqual((r.returncode, r.stdout), (255, "out\n"), r.stderr)
        self.assertNotIn("lost", r.stderr)
        r = self.rrun("/bin/sh", "-c", "exit 4", FAKE_SSH_DROP="1", FAKE_SSH_KEEP_EXIT="1")
        self.assertEqual(r.returncode, 4, r.stderr)                 # the link died during cleanup
        self.assertIn("dropped after the command finished there (exit 4)", r.stderr)

    def test_drop_detection_keepalives(self):
        o = rd_run.ssh_opts()
        self.assertIn("ServerAliveInterval=5", o)
        self.assertIn("ServerAliveCountMax=3", o)
        self.assertIn("ConnectTimeout=6", o)

    def test_255_after_started_is_76_and_never_reruns(self):
        """The link drops after the start and every reconnect drops too: may have run (76), no rerun."""
        self.write_cfg(rr_reattach_backoff_s=[0, 0, 0], rr_detach_grace_s=60)
        marker = os.path.join(self.d, "ran")
        r = self.rrun("/bin/sh", "-c", "echo x >> %s" % marker, FAKE_SSH_DROP="1")
        self.assertEqual(r.returncode, 76, r.stderr)
        self.assertIn("rrun: infra (exit 76", r.stderr)
        self.assertIn("lost mini mid-run and could not reconnect; it may have run there", r.stderr)
        self.assertIn("reconnecting (try 1,", r.stderr)       # tried to reattach first
        self.assertEqual(self.read(marker), "x\n")            # exactly one run (the remote one)

    def test_lost_link_mid_run_reattaches_and_returns_the_real_result(self):
        """2026-11-11 (Phase B): the link dies mid-run; the worker's keeper runs on and spools the
        output; rrun reconnects with a fresh ssh (no shared master), resumes the output exactly where
        it broke off and returns the command's own exit code. The command ran once."""
        self.write_cfg(rr_reattach_backoff_s=[0, 0, 0])
        marker = os.path.join(self.d, "ran")
        flag = os.path.join(self.d, "dropped")
        r = self.rrun("/bin/sh", "-c", "echo x >> %s; printf part1; echo e1 >&2; sleep 1; printf part2; "
                      "echo e2 >&2; exit 6" % marker, FAKE_SSH_DROP_ONCE_AT="part1", FAKE_SSH_DROP_FLAG=flag)
        self.assertEqual((r.returncode, r.stdout), (6, "part1part2"), r.stderr)
        self.assertTrue(os.path.exists(flag))
        self.assertEqual(self.read(marker), "x\n")                      # once
        self.assertIn("reconnecting (try 1,", r.stderr)
        self.assertIn("reconnected to the Mac mini", r.stderr)
        self.assertEqual(r.stderr.count("e2\n"), 1, r.stderr)           # nothing twice
        self.assertNotIn("lost the Mac mini mid-run", r.stderr)
        att = [ln for ln in self.read(self.sshlog).splitlines() if "ControlPath=none" in ln]
        self.assertEqual(len(att), 1)                                   # the reattach: its own connection
        self.assertIn("ControlMaster=no", att[0])
        runs = self.read(os.path.join(self.home, "rr", "log", "runs.log")).splitlines()
        self.assertRegex(runs[-1], r"outcome=rc=6 .*\trun=[0-9a-f-]{36} owner=\S+ cls=normal "
                                   r"wait_s=\d+\.\d exit_reason=fail setup=\S+ pred_s=\S+ client=\S+ pv=\S+ node=\S+ lock_s=[\d.]+ slot_s=[\d.]+ spred_s=\S+ cpu_s=\S+ away_s=\S+ peak_mb=\S+ wgate=\S+ placed=\S+ guess=\S+$")

    def test_a_brief_outage_reattaches_and_returns_the_result_not_76(self):
        """Measured (an rrun client on the Mac mini, worker nickmbp): the link died mid-run (ssh: "Timeout,
        server ... not responding."), six tries failed while Tailscale relinked ("ssh: connect to host ...
        Operation timed out"), the 7th reached the worker, which answered GONE "its output spool is shorter than
        what was already received": those ssh lines share the remote's stderr pipe and had been counted as the
        command's bytes. 9 runs ended 76 that way while the worker finished them. ssh's own words are shown,
        never counted, so the reattach resumes at the real offset and returns the command's rc."""
        self.write_cfg(rr_reattach_backoff_s=[0, 0, 0])
        cases = (("Timeout, server mini not responding.\r\n", None),         # the measured shapes
                 ("", "tailscale: no route to mini (relinking)\n"))       # any words of a try that never connected
        for k, (drop_says, down_says) in enumerate(cases):
            marker, flag = os.path.join(self.d, "ran%d" % k), os.path.join(self.d, "dropped%d" % k)
            env = dict(FAKE_SSH_DROP_ONCE_AT="part1", FAKE_SSH_DROP_FLAG=flag, FAKE_SSH_DROP_SAYS=drop_says,
                       FAKE_SSH_DOWN_AFTER_DROP="3")
            if down_says:
                env["FAKE_SSH_DOWN_SAYS"] = down_says
            r = self.rrun("/bin/sh", "-c", "echo x >> %s; echo e1 >&2; printf part1; sleep 1; printf part2; "
                          "echo e2 >&2; exit 6" % marker, **env)
            self.assertEqual((r.returncode, r.stdout), (6, "part1part2"), r.stderr)
            self.assertIn("reconnecting (try 4,", r.stderr)                 # three tries failed first
            self.assertIn("reconnected to the Mac mini", r.stderr)
            self.assertNotIn("spool is shorter", r.stderr)
            self.assertEqual((r.stderr.count("e1\n"), r.stderr.count("e2\n")), (1, 1), r.stderr)
            self.assertIn((drop_says or down_says).strip(), r.stderr)       # shown, never hidden
            self.assertEqual(self.read(marker), "x\n")                      # once

    def test_a_slow_reconnect_near_the_end_of_the_grace_gets_its_whole_handshake(self):
        """The grace only decides whether to begin another try: one begun inside it waits the full
        REATTACH_ANSWER_S for the runner's first word, not what was left of the grace."""
        self.write_cfg(rr_detach_grace_s=rd_run.REATTACH_MARGIN_S + 0.5)
        flag = os.path.join(self.d, "dropped")
        r = self.rrun("/bin/sh", "-c", "printf part1; sleep 1; printf part2; exit 6", FAKE_SSH_DROP_ONCE_AT="part1",
                      FAKE_SSH_DROP_FLAG=flag, FAKE_SSH_SLOW_AFTER_DROP="6")
        self.assertEqual((r.returncode, r.stdout), (6, "part1part2"), r.stderr)

    def test_runner_header_carries_a_uuid4_run_id_and_the_180s_tolerance(self):
        class H:
            cfg = dict(rd_common.DEFAULTS, host="x")
            entry = None
        wt = {"slug": "s", "wt12": "w", "sha": "0" * 40, "relcwd": ""}
        job = {"cls": "normal", "need_gb": 2}
        hs = []
        for _ in range(2):
            frames, nonce = rd_run.runner_frames(H, wt, ["true"], {}, [], b"", [], [], job, False)
            hs.append(json.loads(frames[3]))
        for h in hs:
            self.assertRegex(h["run_id"], r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
            self.assertEqual((h["detach_hb_s"], h["detach_grace_s"], h["job_cls"]), (180, 2700, "normal"))
        self.assertNotEqual(hs[0]["run_id"], hs[1]["run_id"])
        self.assertNotIn("conc_max", hs[0])                              # no learned ceiling: none sent
        self.assertEqual(hs[0]["slots_base"], 2)
        H.cfg = dict(H.cfg, rr_slots_base=3, rr_conc_max=5)              # rd_pool.apply_curve's
        h = json.loads(rd_run.runner_frames(H, wt, ["true"], {}, [], b"", [], [], job, False)[0][3])
        self.assertEqual((h["slots_base"], h["conc_max"]), (3, 5))
        self.assertIn("ControlMaster=no", rd_run.ssh_opts(mux=False))
        self.assertNotIn("ControlMaster=auto", rd_run.ssh_opts(mux=False))

    def test_a_pool_heavy_job_carries_its_heavy_cap_fields(self):
        """A job on a fleet worker sends cls / need_gb / heavy_slots / mem_gb (the runner's RAM-sized heavy cap and
        its mem_gb fallback), in a pool or not (--host hp); a host with no fleet entry keeps the plain slot logic."""
        class H:
            cfg = dict(rd_common.DEFAULTS, host="x")
            entry = {"name": "hp", "heavy_slots": 6, "mem_gb": 32}
        wt = {"slug": "s", "wt12": "w", "sha": "0" * 40, "relcwd": ""}
        heavy = {"cls": "heavy", "need_gb": 8}
        h = json.loads(rd_run.runner_frames(H, wt, ["true"], {}, [], b"", [], [], heavy, True)[0][3])
        self.assertEqual((h["cls"], h["need_gb"], h["heavy_slots"], h["mem_gb"]), ("heavy", 8, 6, 32))
        h = json.loads(rd_run.runner_frames(H, wt, ["true"], {}, [], b"", [], [], heavy, False)[0][3])
        self.assertEqual((h["cls"], h["need_gb"], h["heavy_slots"]), ("heavy", 8, 6))   # --host hp: its fleet entry

        class Bare:                                                      # a host with no fleet entry
            cfg = dict(rd_common.DEFAULTS, host="x")
            entry = None
        h = json.loads(rd_run.runner_frames(Bare, wt, ["true"], {}, [], b"", [], [], heavy, False)[0][3])
        self.assertFalse({"cls", "need_gb", "heavy_slots", "mem_gb"} & set(h))   # the plain slot logic
        H.entry = dict(H.entry, mem_gb=1e20)                            # never on the wire in exponent form
        h = json.loads(rd_run.runner_frames(H, wt, ["true"], {}, [], b"", [], [], heavy, True)[0][3])
        self.assertNotIn("mem_gb", h)
        self.assertEqual(h["heavy_slots"], 6)

    def test_shallow_clone_push_refused_says_why(self):
        shallow = os.path.join(self.d, "shallow")
        self.git("clone", "-q", "--depth", "1", "file://" + self.wt, shallow)
        wfile(os.path.join(self.wt, "b.txt"), "b\n")
        self.git("-C", self.wt, "add", "b.txt")
        self.git("-C", self.wt, "commit", "-qm", "b")
        r = self.rrun("/bin/sh", "-c", "echo ran", cwd=shallow)
        self.assertEqual((r.returncode, r.stdout), (0, "ran\n"), r.stderr)
        self.assertIn("cannot send this repo to the Mac mini: this clone is shallow", r.stderr)
        self.assertIn("running on the laptop instead", r.stderr)

    # ---------------------------------------------------------------------------- signals / locks
    def test_sigint_is_forwarded_to_the_command(self):
        ready = os.path.join(self.d, "ready")
        p = self.popen("/bin/sh", "-c", 'trap "echo GOTINT; exit 9" INT; touch %s; '
                       'while :; do sleep 0.1; done' % ready)
        end = time.time() + 30
        while not os.path.exists(ready):
            self.assertLess(time.time(), end, "remote command never started")
            time.sleep(0.05)
        p.send_signal(signal.SIGINT)
        out, err = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 9, err)
        self.assertIn("GOTINT", out)

    def test_second_ctrl_c_kills_and_slot_wait_is_reported(self):
        ready = os.path.join(self.d, "ready")
        slots = os.path.join(self.home, "rr", "slots")
        os.makedirs(slots)
        self.write_cfg(rr_slots=1)                           # one slot, so holding it makes rrun wait
        with open(os.path.join(slots, "0.who"), "w") as f:
            f.write("other.repo %d\n" % int(time.time() - 42))
        fd = os.open(os.path.join(slots, "0"), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)                       # another run holds the only slot
        errf = os.path.join(self.d, "err")
        with open(errf, "w") as ef:
            p = subprocess.Popen([RRUN, "/bin/sh", "-c", "trap '' INT; touch %s; while :; do sleep 0.1; done"
                                  % ready], cwd=self.wt, env=self.env(), stdout=subprocess.DEVNULL, stderr=ef)
        end = time.time() + 30
        while "queued on the Mac mini" not in self.read(errf):
            self.assertLess(time.time(), end, self.read(errf))
            time.sleep(0.05)
        self.assertIn("held longest by other.repo for 4", self.read(errf))
        os.close(fd)
        while not os.path.exists(ready):
            self.assertLess(time.time(), end, "remote command never started")
            time.sleep(0.05)
        p.send_signal(signal.SIGINT)                         # ignored by the command
        time.sleep(0.5)
        self.assertIsNone(p.poll())
        p.send_signal(signal.SIGINT)                         # second: stdin closed -> group TERM
        self.assertEqual(p.wait(30), 128 + signal.SIGTERM)
        self.assertEqual(self.read(errf).count("queued on the Mac mini"), 1)

    def test_worktree_lock_serialises(self):
        fds = self.hold_lanes()                              # every lane busy: it waits
        marker = os.path.join(self.d, "ran")
        errf = os.path.join(self.d, "err")
        with open(errf, "w") as ef:
            p = subprocess.Popen([RRUN, "/bin/sh", "-c", "touch %s" % marker], cwd=self.wt,
                                 env=self.env(), stdout=subprocess.DEVNULL, stderr=ef)
        end = time.time() + 30
        while "waiting for this worktree" not in self.read(errf):
            self.assertLess(time.time(), end, "rrun never reported waiting for the worktree lock")
            time.sleep(0.05)
        time.sleep(0.5)
        self.assertFalse(os.path.exists(marker))
        self.assertIsNone(p.poll())
        self.drop(fds)
        self.assertEqual(p.wait(30), 0)
        self.assertTrue(os.path.exists(marker))

    def test_timing_flag(self):
        r = self.rrun("true", RRUN_TIMING="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        line = [ln for ln in r.stderr.splitlines() if ln.startswith("rrun: timing:")]
        self.assertEqual(len(line), 1, r.stderr)
        for stage in ("resolve", "push", "overlay", "remote prepare", "command", "total"):
            self.assertIn(stage, line[0])
        self.assertNotIn("timing", self.rrun("true").stderr)

    def test_status_row_and_usage(self):
        ok, label, detail = rd_run.status_row(time.time())
        self.assertEqual(label, "rrun")
        r = self.rrun()
        self.assertEqual(r.returncode, 2)
        self.assertIn("usage: rrun", r.stderr)
        r = self.rrun("-e", "1BAD=x", "true")
        self.assertNotEqual(r.returncode, 0)
        r = self.rrun("/bin/sh", "-c", 'echo "$RDOCKER_MODE"', RRUN="0")
        self.assertEqual(r.stdout, "local\n")
        self.assertFalse(os.path.exists(self.sshlog))


class HangsAndOwners(RunBase):
    """2026-11-11: a finished test:db held its worktree lock ~4 h; an eslint sat 1 h 38 m silent; an
    agent killed another session's job it could not tell apart from its own."""

    def wt_lock_free(self):
        rr = rd_run.resolve_worktree(self.wt)
        lock = os.path.join(self.home, ".local", "state", "rdocker", "rrun-%s.lock" % rr["wt12"])
        fd = os.open(lock, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False
        finally:
            os.close(fd)

    def test_leftover_child_does_not_keep_rrun_or_the_lock(self):
        self.write_cfg(rr_exit_grace_s=1)
        t0 = time.time()
        r = self.rrun("/bin/sh", "-c", "(sleep 60; echo late) & echo main-done; exit 3", timeout=40)
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertLess(time.time() - t0, 20)
        self.assertEqual(r.stdout, "main-done\n")
        self.assertTrue(self.wt_lock_free())

    def test_a_line_of_output_reaches_a_log_file_while_the_command_still_runs(self):
        go = os.path.join(self.d, "go-on")
        p = self.popen("/bin/sh", "-c", "echo first; while [ ! -e %s ]; do sleep 0.1; done; echo last" % go)
        got = []
        t = threading.Thread(target=lambda: got.append(p.stdout.readline()), daemon=True)
        t.start()
        t.join(20)
        early = list(got)
        wfile(go, "")
        t.join(20)
        p.communicate(timeout=30)
        self.assertEqual(early, ["first\n"])

    def test_silent_job_gets_a_watchdog_line(self):
        r = self.rrun("/bin/sh", "-c", "sleep 3; echo done", RRUN_SILENT_MIN="0.02")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stderr, r"rrun: no output for \d+ s \(worker mini, running \d+ s\)")
        r = self.rrun("/bin/sh", "-c", "sleep 2; echo done", RRUN_SILENT_MIN="0")
        self.assertNotIn("no output", r.stderr)

    def test_wall_clock_cap_exits_124_and_frees_the_lock(self):
        t0 = time.time()
        r = self.rrun("/bin/sh", "-c", "echo started; sleep 60", RRUN_TIMEOUT="0.02", timeout=40)
        self.assertEqual(r.returncode, 124, r.stderr)
        self.assertLess(time.time() - t0, 25)
        self.assertIn("wall-clock cap", r.stderr)
        self.assertIn("RRUN_TIMEOUT", r.stderr)
        self.assertTrue(self.wt_lock_free())
        self.assertEqual(rd_run.timeout_s({}, "db", {}), 90 * 60)
        self.assertEqual(rd_run.timeout_s({}, "light", {}), 30 * 60)
        self.assertEqual(rd_run.timeout_s({}, "heavy", {"RRUN_TIMEOUT": "0"}), 0)
        self.assertEqual(rd_run.timeout_s({"rr_timeout_min": {"build": 5}}, "build", {}), 300)

    def test_cap_rises_to_the_jobs_own_prediction(self):
        """2026-11-13/14: 20 of 41 exit-124 runs were predicted (pred_s) to need longer than their class
        cap - certain to be killed. The cap now covers 2x the prediction, capped, never lowered, and an
        explicit RRUN_TIMEOUT (or 0 = no cap) always wins."""
        cap = rd_run.job_cap_s
        self.assertEqual(cap({}, "normal", None, {}), 30 * 60)            # no prediction: the class cap
        self.assertEqual(cap({}, "normal", 120.0, {}), 30 * 60)           # short job: never lowered
        self.assertEqual(cap({}, "normal", 4791.0, {}), 2 * 4791.0)       # hp 11-13 21:21: was killed at 30 min
        self.assertEqual(cap({}, "db", 17821.6, {}), 240 * 60)            # bounded by rr_timeout_max_min
        self.assertEqual(cap({"rr_timeout_max_min": 60}, "normal", 4791.0, {}), 60 * 60)
        self.assertEqual(cap({}, "normal", 4791.0, {"RRUN_TIMEOUT": "10"}), 10 * 60)
        self.assertEqual(cap({}, "normal", 4791.0, {"RRUN_TIMEOUT": "0"}), 0)
        frames, _ = rd_run.runner_frames(
            types.SimpleNamespace(cfg={}, entry=None, name="w"),
            {"slug": "r", "wt12": "a" * 12, "sha": "b" * 40, "relcwd": ".", "policy": {}},
            ["true"], {}, [], b"", [], [], {"cls": "normal", "need_gb": 0}, False, pred_s=4791.0)
        self.assertEqual(json.loads(frames[3])["timeout_s"], int(2 * 4791.0))   # the runner and rd-doctor see it

    def test_owner_tag_status_and_mine(self):
        os.makedirs(os.path.join(self.home, ".claude", "session-status"))
        wfile(os.path.join(self.home, ".claude", "session-status", "sess-1.txt"), "billing window\nx\n")
        ready = os.path.join(self.d, "ready")
        p = self.popen("/bin/sh", "-c", "touch %s; until [ -e %s.end ]; do sleep 0.1; done" % (ready, ready), CLAUDE_CODE_SESSION_ID="sess-1")
        self.addCleanup(wfile, ready + ".end", "")                 # a failed assert must not leave it running
        end = time.time() + 30
        while not os.path.exists(ready):
            self.assertLess(time.time(), end, "never started")
            time.sleep(0.05)
        mine = self.rrun("--mine", CLAUDE_CODE_SESSION_ID="sess-1")
        self.assertEqual(mine.returncode, 0, mine.stderr)
        self.assertIn("billing window (session:sess-1) = you", mine.stdout)
        self.assertRegex(mine.stdout, r"mini +\d\d:\d\d +\d+ s ")
        self.assertIn("/bin/sh -c touch", mine.stdout)
        other = self.rrun("--mine", CLAUDE_CODE_SESSION_ID="sess-2")
        self.assertIn("no of your rrun jobs running", other.stdout)
        every = self.rrun("--jobs", CLAUDE_CODE_SESSION_ID="sess-2")
        self.assertIn("billing window (session:sess-1)", every.stdout)
        self.assertNotIn("= you", every.stdout)
        st = json.loads(self.read(rd_common.RRUN_STATE.replace(rdmods.TEST_HOME, self.home)))
        (a,) = st["active"].values()
        self.assertEqual((a["owner"], a["name"], a["host"]), ("session:sess-1", "billing window", "mini"))
        self.assertEqual(a["cap_s"], 30 * 60)
        wfile(ready + ".end", "")
        p.communicate(timeout=30)
        self.assertEqual(p.returncode, 0)
        o = rd_run.owner_info({})
        self.assertRegex(o["id"], r"^pid:\d+$")                     # no session: the parent pid

    def test_worktree_lock_wait_is_bounded_exit_72(self):
        self.write_cfg(rr_wt_wait_min=0.03, rr_status_every_s=0.5)
        rr = rd_run.resolve_worktree(self.wt)
        lock = os.path.join(self.home, ".local", "state", "rdocker", "rrun-%s.lock" % rr["wt12"])
        fds = self.hold_lanes()
        try:
            t0 = time.time()
            r = self.rrun("/bin/sh", "-c", "echo ran")
            self.assertEqual(r.returncode, 72, r.stderr)
            self.assertLess(time.time() - t0, 20)
            self.assertNotIn("ran", r.stdout)
            self.assertIn("other rruns from this worktree kept all 3 of its lanes after 2 s", r.stderr)
            self.assertIn("exit 72", r.stderr)
            self.assertTrue(os.path.exists(lock))                     # never unlinked
            self.assertRegex(self.read(os.path.join(self.home, ".local", "state", "rdocker", "route.log")),
                             r"none +rrun .* rc=72 .*\tlock_s=[\d.]+")   # the lane wait is in route.log
        finally:
            self.drop(fds)
        self.assertEqual(rd_run.wt_wait_s({}, {"cls": "db"}, {}), 90 * 60)  # default: the job's own cap

    def test_busy_worker_queues_for_the_whole_wait_then_73(self):
        """No short wait and bounce (2026-11-13): the job queues on its worker for all of rr_wait_min,
        one wait, then exit 73 (one route.log line); a slot freed during the wait is taken."""
        self.write_cfg(rr_slots=1, rr_wait_min=0.1)
        slots = os.path.join(self.home, "rr", "slots")
        os.makedirs(slots)
        fd = os.open(os.path.join(slots, "0"), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            t0 = time.time()
            r = self.rrun("/bin/sh", "-c", "echo ran", timeout=90)
            self.assertEqual(r.returncode, 73, r.stderr)
            self.assertLess(time.time() - t0, 60)
            self.assertNotIn("re-planning", r.stderr)
            self.assertEqual(r.stderr.count("queued on the Mac mini"), 1, r.stderr)
            self.assertIn("waits here up to 6 s", r.stderr)
            self.assertIn("rrun: infra (exit 73", r.stderr)
            self.assertIn("no worker had a free slot for 6 s; never ran", r.stderr)
            route = self.read(os.path.join(self.home, ".local", "state", "rdocker", "route.log"))
            self.assertEqual([ln.split()[2] for ln in route.splitlines() if " rrun " in ln], ["none"])
            # freed during the wait: it runs
            threading_timer = __import__("threading").Timer(2.5, lambda: os.close(fd))
            threading_timer.start()
            r = self.rrun("/bin/sh", "-c", "echo ran", timeout=90)
            threading_timer.join()
            fd = None
            self.assertEqual((r.returncode, r.stdout), (0, "ran\n"), r.stderr)
        finally:
            if fd is not None:
                os.close(fd)

    def test_push_has_a_timeout(self):
        wt = rd_run.resolve_worktree(self.wt)
        from unittest import mock
        with mock.patch.object(rd_run.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired(["git"], 300)):
            with self.assertRaises(rd_run.RunError) as cm:
                rd_run.push({"host": "mini", "rr_push_timeout_s": 300}, wt)
        self.assertIn("did not finish in 300 s", str(cm.exception))

    def test_worktree_lock_wait_repeats_with_the_holder(self):
        self.write_cfg(rr_status_every_s=0.5)
        fds = self.hold_lanes()
        errf = os.path.join(self.d, "err")
        with open(errf, "w") as ef:
            p = subprocess.Popen([RRUN, "true"], cwd=self.wt, env=self.env(), stdout=subprocess.DEVNULL, stderr=ef)
        end = time.time() + 30
        while "still waiting for this worktree" not in self.read(errf):
            self.assertLess(time.time(), end, self.read(errf))
            time.sleep(0.05)
        self.drop(fds)
        self.assertEqual(p.wait(30), 0)


class SleepAndCancel(RunBase):
    """The client Mac sleeping: the sleep detector, bounded reconnects, a cancel while away, one runner."""

    def session(self, go_sent=True):
        s = rd_run.Session({"host": "x"}, [], "ab" * 16, rd_run.Timing(False))
        s.run_id, s.go_sent = "0f0f0f0f-0000-4000-8000-000000000000", go_sent
        killed = []
        s.proc = types.SimpleNamespace(kill=lambda: killed.append(1), poll=lambda: None,
                                       stdin=open(os.devnull, "wb"))
        self.addCleanup(s.proc.stdin.close)
        return s, killed

    def test_a_sleep_kills_the_dead_link_at_once(self):
        """monotonic stops while the Mac sleeps, the wall clock does not: their gap jumps by the sleep."""
        s, killed = self.session()
        self.assertFalse(s.check_sleep())                     # awake: nothing
        s.skew -= 100                                         # 100 s asleep since the last tick
        self.assertTrue(s.check_sleep())
        self.assertEqual((killed, s.link_lost), ([1], True))
        s, killed = self.session(go_sent=False)
        s.skew -= 40                                          # before GO, shorter than the runner's patience
        self.assertFalse(s.check_sleep())
        s.skew -= 100
        self.assertTrue(s.check_sleep())
        self.assertEqual(killed, [1])

    def test_the_writer_checks_for_a_sleep_each_tick(self):
        s, killed = self.session()
        s.skew -= 100
        t = threading.Thread(target=s.writer, daemon=True)
        t.start()
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertEqual(killed, [1])

    def test_a_session_with_no_answer_by_its_deadline_is_dropped_as_a_lost_link(self):
        hang = os.path.join(self.d, "hang")
        os.makedirs(hang)
        from unittest import mock
        s = rd_run.Session({"host": "x"}, [b"x"], "ab" * 16, rd_run.Timing(False))
        s.ready = s.go_sent = True
        s.stdout_out, s.stderr_out = io.BytesIO(), io.BytesIO()
        s.answer_by = time.monotonic() + 1.5
        t0 = time.monotonic()
        with mock.patch.dict(os.environ, self.env(FAKE_SSH_HANG_DIR=hang)):
            rc = s.run()
        self.assertEqual(rc, 255)
        self.assertLess(time.monotonic() - t0, 10)

    def test_the_runner_bytes_are_read_once_per_invocation(self):
        from unittest import mock
        src = os.path.join(self.d, "runner.pl")
        wfile(src, "first")

        class H:
            cfg = dict(rd_common.DEFAULTS, host="x")
        wt = {"slug": "s", "wt12": "w", "sha": "0" * 40, "relcwd": ""}
        with mock.patch.object(rd_common, "RUNNER_SRC", src):
            frames, nonce = rd_run.runner_frames(H, wt, ["true"], {}, [], b"", [], [], {"cls": "normal", "need_gb": 2}, False)
            wfile(src, "second, autopulled mid-run")
            att = rd_run.attach_frames("r", nonce, 0, 0)
        self.assertEqual((frames[1], att[1]), (b"first", b"first"))
        self.assertEqual(json.loads(frames[3])["detach_grace_s"], 2700)

    def test_a_stop_while_reconnecting_cancels_the_run_there(self):
        """Ctrl-C / a tool's TERM during the reconnect backoff: one kill attach stops the command now
        instead of after the long grace, and rrun says so."""
        self.write_cfg(rr_reattach_backoff_s=[4, 4])
        pidf, flag = os.path.join(self.d, "pid"), os.path.join(self.d, "dropped")
        p = self.popen("/bin/sh", "-c", "echo $$ > %s; printf part1; exec sleep 60" % pidf,
                       FAKE_SSH_DROP_ONCE_AT="part1", FAKE_SSH_DROP_FLAG=flag)
        end = time.time() + 30
        while not (os.path.exists(flag) and os.path.exists(pidf) and self.read(pidf).strip()):
            self.assertLess(time.time(), end, "the drop")
            time.sleep(0.05)
        pid = int(self.read(pidf))
        time.sleep(1)
        t0 = time.time()
        p.send_signal(signal.SIGTERM)
        _, err = p.communicate(timeout=40)
        self.assertEqual(p.returncode, 128 + signal.SIGTERM, err)
        self.assertLess(time.time() - t0, 20)
        self.assertIn("rrun: cancelled it on the Mac mini", err)
        self.assertIn("stopped by signal 15 before it finished", err)
        end = time.time() + 15
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            self.assertLess(time.time(), end, "the command still runs there")
            time.sleep(0.1)


class ReconnectStops(RunBase):
    """What reattach() starts when a stop is pending: never another follow, one kill attach instead."""

    def run_log(self):
        from unittest import mock
        seen = []

        def fake_run(sess):
            seen.append((json.loads(sess.frames[3]), sess.ints))
            return 255
        return seen, mock.patch.object(rd_run.Session, "run", fake_run)

    class H:
        name = "w"
        cfg = dict(rd_common.DEFAULTS, host="x", rr_reattach_backoff_s=[0, 0.1],
                   rr_detach_grace_s=rd_run.REATTACH_MARGIN_S + 0.15)   # the keeper's grace: a couple of tries

    def sess(self):
        s = rd_run.Session({"host": "x"}, [], "ab" * 16, rd_run.Timing(False))
        s.run_id, s.go_sent, s.ready = "0f0f0f0f-0000-4000-8000-000000000000", True, True
        return s

    def test_an_abort_during_the_backoff_sends_a_kill_attach_not_a_follow(self):
        s = self.sess()
        H = type("H", (), {"name": "w", "cfg": dict(self.H.cfg, rr_reattach_backoff_s=[2], rr_detach_grace_s=2700)})
        threading.Timer(0.3, s.abort).start()
        seen, patch = self.run_log()
        with patch:
            self.assertIsNone(rd_run.reattach(H, s))
        self.assertEqual([h.get("kill") for h, _ in seen], [1])

    def test_a_pending_interrupt_is_sent_again_on_the_new_link(self):
        s = self.sess()
        s.ints, s.first_sig = 1, signal.SIGTERM               # the INT went down with the old link
        seen, patch = self.run_log()
        with patch:
            rd_run.reattach(self.H, s)
        self.assertEqual(seen[0][1], 1)                        # the follow session forwards it first

    def test_giving_up_on_the_reconnects_sends_no_kill(self):
        """Every try dropped: the worker is out of reach, and a kill probe could only blur what the
        caller's lost-worker rules decide (a result it found would be dropped)."""
        s = self.sess()
        seen, patch = self.run_log()
        with patch:
            self.assertIsNone(rd_run.reattach(self.H, s))
        self.assertGreaterEqual(len(seen), 2)
        self.assertEqual({h.get("kill") for h, _ in seen}, {None})

    def test_tries_go_on_while_the_worker_keeps_the_run(self):
        """The worker keeps a started run for rr_detach_grace_s without its client, so the tries go on that
        long (not 8 in 5 min), spaced by the last backoff step; a try that reaches the runner restarts the
        keeper's grace, so the tries go on a full grace from it."""
        from unittest import mock
        grace = 1.0
        H = type("H", (), {"name": "w", "cfg": dict(self.H.cfg, rr_reattach_backoff_s=[0, 0.05],
                                                    rr_detach_grace_s=rd_run.REATTACH_MARGIN_S + grace)})
        seen = []

        def fake_run(sess, contact_at=None):
            seen.append(time.monotonic())
            if contact_at is not None and len(seen) == contact_at:
                sess.attached = True             # reached the runner, then the link dropped again
            return 255
        t0 = time.monotonic()
        with mock.patch.object(rd_run.Session, "run", fake_run):
            self.assertIsNone(rd_run.reattach(H, self.sess()))
        took = time.monotonic() - t0
        self.assertGreater(len(seen), 8)                         # past the old 8-try cap
        self.assertGreaterEqual(took, grace - 0.05)               # no try begins that its wait would end past it
        self.assertLess(took, grace + 1.5)
        gaps = [b - a for a, b in zip(seen[1:], seen[2:])]
        self.assertGreaterEqual(min(gaps), 0.04)                 # spaced: the last step repeats
        seen[:] = []
        t0 = time.monotonic()
        with mock.patch.object(rd_run.Session, "run", lambda sess: fake_run(sess, contact_at=5)):
            self.assertIsNone(rd_run.reattach(H, self.sess()))
        self.assertGreaterEqual(time.monotonic() - t0, grace - 0.05 + (seen[4] - seen[0]))   # a full grace from it

    def test_a_kill_attach_is_bounded_even_when_the_ssh_hangs(self):
        from unittest import mock
        hang = os.path.join(self.d, "hang")
        os.makedirs(hang)
        s = self.sess()
        s.stdout_out, s.stderr_out = io.BytesIO(), io.BytesIO()
        t0 = time.monotonic()
        with mock.patch.dict(os.environ, self.env(FAKE_SSH_HANG_DIR=hang)), \
                mock.patch.object(rd_run, "CANCEL_S", 1.5):
            self.assertIsNone(rd_run.cancel_remote(self.H, s))
        self.assertLess(time.monotonic() - t0, 8)


class ReattachStates(RunBase):
    """Phase B round 2 (2026-11-11): what a reattach may conclude, and what it may never do."""

    def test_result_gone_is_76_and_never_re_run(self):
        """The link drops and the worker's spool is gone when we reconnect: the run may have happened,
        so it is exit 76 - not NORUN, not a re-run (the command here is `vitest`-like: safe to repeat)."""
        self.write_cfg(rr_reattach_backoff_s=[0, 0, 0])
        marker = os.path.join(self.d, "ran")
        r = self.rrun("/bin/sh", "-c", "echo x >> %s; printf part1; sleep 1; exit 0; vitest" % marker,
                      FAKE_SSH_DROP_ONCE_AT="part1", FAKE_SSH_DROP_FLAG=os.path.join(self.d, "dropped"),
                      FAKE_SSH_WIPE=os.path.join(self.home, "rr", "spool"))
        self.assertEqual(r.returncode, 76, r.stderr)
        self.assertIn("the run's result is lost there", r.stderr)
        self.assertIn("so it is not re-run automatically", r.stderr)
        self.assertNotIn("never ran", r.stderr)
        time.sleep(1.5)
        self.assertEqual(self.read(marker), "x\n")                     # once, never again

    def session(self, run_id="r"):
        s = rd_run.Session({"host": "x"}, [], "ab" * 16, rd_run.Timing(False))
        s.run_id = run_id
        return s

    def test_stderr_cursor_counts_command_bytes_only(self):
        nonce = "ab" * 16
        counted, out = [], io.BytesIO()
        f = rd_run.StatusFilter(nonce, out, lambda line: None, on_bytes=counted.append)
        f.resumable = True
        f.feed(b"abc" + (nonce + " EX").encode())       # a status line cut by the lost link
        f.close()
        self.assertEqual((out.getvalue(), sum(counted)), (b"abc", 2))   # "c" may begin "client_loop: " (ssh's)
        counted[:], out = [], io.BytesIO()
        f = rd_run.StatusFilter(nonce, out, lambda line: None, on_bytes=counted.append)
        f.resumable = True
        f.feed(b"abx" + nonce[:3].encode())              # could be output or a cut tag: the spool has it
        f.close()
        self.assertEqual((out.getvalue(), sum(counted)), (b"abx", 3))
        counted[:], out = [], io.BytesIO()
        f = rd_run.StatusFilter(nonce, out, lambda line: None, on_bytes=counted.append)
        f.feed(b"abc" + nonce[:3].encode())              # not resumable (attached run): shown as before
        f.close()
        self.assertEqual(out.getvalue(), b"abc" + nonce[:3].encode())

    def test_ssh_own_words_are_shown_but_never_counted(self):
        """ssh writes its own messages to the stderr pipe the remote's stderr comes through: the trailing run of
        such lines is shown at once but counted only when more output follows it (then it was the command's),
        however the pipe's reads split it."""
        nonce = "ab" * 16
        diag = b"Timeout, server hp not responding.\r\n"

        def counted(*reads, resumable=True):
            n, out = [], io.BytesIO()
            f = rd_run.StatusFilter(nonce, out, lambda line: None, on_bytes=n.append)
            f.resumable = resumable
            for r in reads:
                f.feed(r)
            f.close()
            self.assertEqual(out.getvalue(), b"".join(reads))           # all of it shown
            return sum(n)

        self.assertEqual(counted(b"e1\n", diag), 3)
        self.assertEqual(counted(b"e1\n" + diag), 3)                    # one read with the command's bytes
        self.assertEqual(counted(b"abc", diag), 3)                      # glued to a partial line
        self.assertEqual(counted(b"e1\n", diag[:9], diag[9:]), 3)       # a read cut it
        self.assertEqual(counted(b"e1\n", diag[:1], diag[1:]), 3)
        for cut in range(1, len(diag)):
            self.assertEqual(counted(b"abc", diag[:cut], diag[cut:]), 3, cut)   # glued and cut anywhere
        self.assertEqual(counted(b"e1\nabx"), 6)                       # a plain partial line is the command's
        n, out = [], io.BytesIO()                                       # held before the run began: never its
        f = rd_run.StatusFilter(nonce, out, lambda line: None, on_bytes=n.append)
        f.resumable = True
        f.feed(b"ControlSocket /tmp/rr-x already exists, disabling multiplexing\n")
        f.feed(("%s STARTED 1\n" % nonce).encode())
        f.feed(b"e1\n")
        f.close()
        self.assertEqual(sum(n), 3)
        self.assertEqual(counted(b"e1\n", diag, diag), 3)              # ServerAlive says it more than once
        self.assertEqual(counted(b"e1\n", diag, b"more\n"), 3 + len(diag) + 5)   # output followed: the command's
        line = b"ssh: connect to host hp port 22: Operation timed out\n"
        self.assertEqual(counted(b"e1\n", line, resumable=False), 3 + len(line))   # not a detached run: as before

    def test_attached_marks_the_run_started(self):
        s = self.session()
        s.on_status("ATTACHED")                          # the first link died before STARTED arrived
        self.assertIsNotNone(s.started)
        s.count_err(5)
        self.assertEqual(s.err_off, 5)

    def test_a_cancel_while_reattached_is_a_stop_never_a_retry(self):
        from unittest import mock
        sess = self.session("0f0f0f0f-0000-4000-8000-000000000000")
        sess.go_sent = True

        class H:
            name = "w"
            cfg = dict(rd_common.DEFAULTS, host="x", rr_reattach_backoff_s=[0, 0, 0])

        def cancelled(self):
            self.first_sig = signal.SIGINT
            return 255
        with mock.patch.object(rd_run.Session, "run", cancelled):
            self.assertIsNone(rd_run.reattach(H, sess))
        self.assertTrue(sess.reattach_stopped)
        self.assertEqual(sess.first_sig, signal.SIGINT)

    def test_a_cancel_beats_a_norun_answer(self):
        """GO was lost, the reconnect stopped the runner before the start (NORUN) - and the user
        cancelled meanwhile: a stop, never another attempt."""
        from unittest import mock
        sess = self.session("0f0f0f0f-0000-4000-8000-000000000000")
        sess.go_sent = True

        class H:
            name = "w"
            cfg = dict(rd_common.DEFAULTS, host="x", rr_reattach_backoff_s=[0, 0, 0])

        def cancelled_norun(self):
            self.first_sig, self.norun = signal.SIGTERM, True
            return 0
        with mock.patch.object(rd_run.Session, "run", cancelled_norun):
            self.assertIsNone(rd_run.reattach(H, sess))
        self.assertTrue(sess.reattach_stopped)
        self.assertEqual(sess.first_sig, signal.SIGTERM)

    def test_an_empty_replan_is_75_never_the_stale_hosts(self):
        from unittest import mock
        rd_pool = rd_run.rd_pool

        class H:
            name = "w"
            cfg = {"host": "w"}
        job = rd_pool.classify(["npx", "tsc", "--noEmit"])
        ctx = rd_run.Ctx(dict(rd_common.DEFAULTS, rr_wait_min=5), {"slug": "s", "top": self.wt, "wt12": "w"},
                         {}, rd_run.Timing(False), time.monotonic(), job, rd_pool.Plan([H], True), [], [])
        h = H()
        empty = rd_pool.Plan([], True, ineligible=[(h, "takes only light jobs (this is heavy)")])
        tried = []

        def busy(ctx_, host, *a, **k):
            tried.append(host)
            return "busy", "w had no free slot after 2 min"
        with mock.patch.object(rd_run, "attempt_on", busy), mock.patch.object(rd_pool, "plan", return_value=empty), \
                mock.patch.object(rd_run.time, "sleep"):
            kind, val = rd_run.host_loop(ctx, [H], ["npx", "tsc", "--noEmit"])
        self.assertEqual((kind, val), ("done", 77))                     # needs-human: fleet.json
        self.assertEqual(val.klass, "needs-human")
        self.assertEqual(len(tried), 1)                                 # never the stale list again

    def test_a_worker_that_refused_the_job_is_never_a_move_target_again(self):
        """A lent Mac took the job into its line, then refused it when its owner's memory ran short; the
        job went back to the first worker's line, and an hour later a Mover sent it to that Mac again,
        which refused again (2026-12-24, nickmbp). The Mover skips every worker in ctx.left."""
        from unittest import mock
        rd_pool = rd_run.rd_pool

        def host(name):
            return type("H", (), {"name": name, "cfg": {"host": name}})()
        mac, hp = host("nickmbp"), host("hp")
        job = rd_pool.classify(["npx", "tsc", "--noEmit"])
        ctx = rd_run.Ctx(dict(rd_common.DEFAULTS, rr_wait_min=5), {"slug": "s", "top": self.wt, "wt12": "w"},
                         {}, rd_run.Timing(False), time.monotonic(), job, rd_pool.Plan([mac, hp], True), [], [])
        answers = {"nickmbp": ("busy", "nickmbp is not taking jobs for now (its owner's own apps need the memory now)"),
                   "hp": ("done", 0)}
        with mock.patch.object(rd_run, "attempt_on", lambda ctx_, h, *a, **k: answers[h.name]), \
                mock.patch.object(rd_run.time, "sleep"):
            kind, val = rd_run.host_loop(ctx, [mac, hp], ["npx", "tsc", "--noEmit"])
        self.assertEqual((kind, val), ("done", 0))
        self.assertEqual(ctx.left, {"nickmbp"})


    def movers_to(self, free, n):
        """n runs of this Mac, each waiting far back in hp's line, with trialvm just reopened with `free` open slots."""
        rd_pool = rd_run.rd_pool

        def host(name, **k):
            return type("H", (), dict({"name": name, "cfg": dict(rd_common.DEFAULTS, host=name), "probe": None,
                                       "overloaded": False}, **k))()
        job = rd_pool.classify(["npx", "tsc", "--noEmit"])
        out = []
        for _ in range(n):
            hp = host("hp", queue_s=3600.0, setup_s=10.0, rank_s=60.0, run_s=60.0, state="busy", eta=3670.0)
            vm = host("trialvm", free=free, state="free", eta=70.0)
            ctx = rd_run.Ctx(dict(rd_common.DEFAULTS), {"slug": "s", "top": self.wt, "wt12": "w"}, {},
                             rd_run.Timing(False), time.monotonic(), job, rd_pool.Plan([hp, vm], True), [], [])
            sess = self.session()
            sess.wait_since = time.monotonic()
            out.append((rd_run.Mover(ctx, hp, type("L", (), {"session": sess})()), sess, ctx.plan))
        return out

    def picks(self, movers):
        from unittest import mock
        got = []
        for m, sess, plan in movers:
            with mock.patch.object(rd_run.rd_pool, "plan", return_value=plan), \
                    mock.patch.object(rd_run, "probe_lanes", return_value={}):
                got.append(m.candidate(sess)[0])
                if got[-1] is not None:
                    self.addCleanup(rd_run.release_ticket, got[-1])
        return got

    def test_no_more_runs_move_to_a_worker_than_it_has_open_slots(self):
        """trialvm came back empty (2026-12-25): its slots read as open until the first uploads were done, so every
        waiting run of the Mac moved there at once, queued for the one-at-a-time upload and timed out."""
        movers = self.movers_to(free=2, n=4)
        got = self.picks(movers)
        self.assertEqual([c.name if c else None for c in got], ["trialvm", "trialvm", None, None])
        got[0].move_ticket.release()                          # the first one is in the worker's own books now
        self.assertEqual([c.name if c else None for c in self.picks(movers[2:])], ["trialvm", None])

    def test_a_moving_run_frees_its_ticket_once_the_worker_counts_it_or_the_attempt_ends(self):
        from unittest import mock
        for word, rest in (("PV", "?"), ("WAIT", "ahead=0")):
            (m, sess, plan), = self.movers_to(free=1, n=1)
            c, = self.picks([(m, sess, plan)])
            there = self.session()
            there.ticket = c.move_ticket
            there.on_status(("%s %s" % (word, rest)).strip())
            self.assertIsNone(c.move_ticket.fd, word)
        for kind in ("lost", "busy"):                         # the upload failed; the worker refused it
            (m, sess, plan), = self.movers_to(free=1, n=1)
            c, = self.picks([(m, sess, plan)])
            with mock.patch.object(rd_run, "attempt", return_value=(kind, "why")), \
                    mock.patch.object(rd_run, "hedge_on", return_value=False):
                rd_run.attempt_on(m.ctx, c, ["npx", "tsc", "--noEmit"])
            self.assertIsNone(c.move_ticket.fd, kind)

    def test_a_run_that_got_its_slot_after_all_frees_the_ticket_of_the_move(self):
        from unittest import mock
        (m, sess, plan), = self.movers_to(free=1, n=1)
        m.ctx.cfg.update(rr_move_first_s=0, rr_move_poll_s=0.02)
        sess.ready = sess.go_sent = False

        def attempt(h, wt, argv, *a, **k):
            a[8].bind(sess)
            end = time.monotonic() + 10
            while sess.move_to is None and time.monotonic() < end:
                time.sleep(0.01)
            self.assertIsNotNone(sess.move_to[0].move_ticket.fd)     # claimed while it waits to leave
            sess.on_status("SLOT 1.0")                              # the worker's slot came first
            self.assertIsNone(target.move_ticket.fd)                # freed now, not when this job ends
            return "done", 0
        target = plan.hosts[1]
        with mock.patch.object(rd_run, "attempt", attempt), mock.patch.object(rd_run, "hedge_on", return_value=False), \
                mock.patch.object(rd_run.rd_pool, "plan", return_value=plan), \
                mock.patch.object(rd_run, "probe_lanes", return_value={}):
            self.assertEqual(rd_run.attempt_on(m.ctx, m.h, ["npx", "tsc", "--noEmit"], mover=True), ("done", 0))

    def test_a_run_that_arrived_frees_its_ticket_at_the_workers_first_word(self):
        from unittest import mock
        (m, sess, plan), = self.movers_to(free=1, n=1)
        c, = self.picks([(m, sess, plan)])
        c.queue_s = c.run_s = None
        seen = []

        def run(there):
            seen.append(c.move_ticket.fd)
            there.on_status("PV ?")
            seen.append(c.move_ticket.fd)
            there.unavail = "drained"
            return 73
        wt = {"slug": "s", "top": self.wt, "wt12": "w", "sha": "0" * 40, "relcwd": "", "overlay": (b"", [], [], [])}
        with mock.patch.object(rd_run, "push", return_value=[]), mock.patch.object(rd_run.Session, "run", run), \
                mock.patch.object(rd_run, "runner_frames", return_value=([], "ab" * 16)), \
                mock.patch.object(rd_run, "record"):
            kind, _ = rd_run.attempt(c, wt, ["true"], {}, rd_run.Timing(False), time.monotonic(), m.ctx.job, True, deps=[])
        self.assertEqual(kind, "busy")
        self.assertIsNotNone(seen[0])
        self.assertIsNone(seen[1])

    def test_a_push_job_moves_without_a_ticket(self):
        movers = self.movers_to(free=1, n=2)
        for m, _, _ in movers:
            m.ctx.job = dict(m.ctx.job, priority=True)
        for _, sess, _ in movers:
            sess.wait_since -= 10 * rd_run.rd_pool.PUSH_PREF_QUEUE_S
        self.assertEqual([c.name if c else None for c in self.picks(movers)], ["trialvm", "trialvm"])

    def test_the_next_worker_is_told_how_long_the_run_has_asked_the_pool_for_a_slot(self):
        """A run that leaves its first worker (refused, no slot, moved) sends the next one the seconds since it
        first asked the pool (header queued_s): that worker's line dates it from then (rr_runner.pl
        join_waiters), not from its arrival. Its first worker gets none."""
        from unittest import mock
        rd_pool = rd_run.rd_pool

        def host(name):
            return type("H", (), {"name": name, "cfg": dict(rd_common.DEFAULTS, host=name), "entry": None})()
        mac, hp = host("nickmbp"), host("hp")
        job = rd_pool.classify(["npx", "tsc", "--noEmit"])
        ctx = rd_run.Ctx(dict(rd_common.DEFAULTS, rr_wait_min=5), {"slug": "s", "top": self.wt, "wt12": "w"},
                         {}, rd_run.Timing(False), time.monotonic(), job, rd_pool.Plan([mac, hp], True), [], [])
        wire = {"slug": "s", "wt12": "w", "sha": "0" * 40, "relcwd": ""}
        sent = {}

        def attempt_on(ctx_, h, argv, *a, **k):
            frames, _ = rd_run.runner_frames(h, wire, argv, {}, [], b"", [], [], ctx_.job, False)
            sent[h.name] = json.loads(frames[3]).get("queued_s")
            if h.name == "nickmbp":
                time.sleep(1.0)                              # in its line, until its owner's apps needed the memory
                return "busy", "nickmbp is not taking jobs for now (its owner's own apps need the memory now)"
            return "done", 0
        with mock.patch.object(rd_run, "attempt_on", attempt_on):
            kind, val = rd_run.host_loop(ctx, [mac, hp], ["npx", "tsc", "--noEmit"])
        self.assertEqual((kind, val), ("done", 0))
        self.assertIsNone(sent["nickmbp"])
        self.assertGreaterEqual(sent["hp"], 1.0)
        self.assertLess(sent["hp"], 30)

LANE_HOLDER = r"""
import os, sys, time
sys.path.insert(0, %r)
import rdmods
rd_run = rdmods.owner("rrun")
wt12, mode, wait, out, release, fleet = sys.argv[1:7]
cfg = {"rr_status_every_s": 0.3, "fleet_path": fleet}
try:
    got = rd_run.take_wt_lanes(wt12, float(wait), cfg, exclusive=mode in ("ex", "shard-ex"))
except rd_run.WorktreeBusy as e:
    open(out, "w").write("busy %%s" %% e)
    os._exit(72)
if mode in ("shard-sh", "shard-ex"):     # a sharded run's local shard: its marker command, under the run's gate
    job = {"cls": "normal", "never_local": False}
    ctx = rd_run.Ctx(cfg, {"wt12": wt12}, {}, rd_run.Timing(False), time.monotonic(), job,
                     rd_run.rd_pool.Plan([], True), (), [])
    t = time.time()
    sink = rd_run.Sink(rd_run.std_stream("stdout"))
    rc = rd_run.run_local_shard(ctx, ["/bin/sh", "-c", "touch %%s.ran; while [ ! -e %%s ]; do sleep 0.05; done"
                                      %% (out, release)], sink, sink, "no worker took it")
    open(out + ".span", "w").write("%%f %%f" %% (t, time.time()))
    open(out, "w").write("got %%s rc=%%d mode=%%s" %% (got, int(rc), rd_run.WT["mode"]))
    while not os.path.exists(release + ".end"):
        time.sleep(0.05)
    os._exit(0)
open(out, "w").write("got %%s" %% got)
while not os.path.exists(release):
    time.sleep(0.05)
os._exit(0)          # skip rdmods' atexit checks: they judge this child's temp HOME, not the suite
""" % os.path.dirname(os.path.abspath(__file__))


class WorktreeLanes(RunBase):
    """Phase C1 (2026-11-13): up to fleet.json wt_lanes (3) rruns of one worktree run at once, each with
    its own worker mirror and push ref; a 4th waits and says why; a run that writes into the worktree
    holds the gate exclusive; nothing shared is corrupted."""

    def setUp(self):
        super().setUp()
        # 6 slots on the fake worker: only the worktree lanes limit these runs
        self.write_cfg(rr_slots=6, rr_slots_base=6, rr_status_every_s=0.5)
        self.git("-C", self.wt, "update-ref", "refs/remotes/origin/main", "HEAD")   # a shared base ref
        self.wt12 = rd_run.resolve_worktree(self.wt)["wt12"]

    def wait_for(self, cond, what, secs=40):
        end = time.time() + secs
        while not cond():
            self.assertLess(time.time(), end, what)
            time.sleep(0.05)

    def job(self, i, errf):
        """An rrun that marks its start, drops a file in its checkout, waits for `go`, then lists the
        marks its checkout holds (a shared checkout would show another job's) and the overlay file."""
        cmd = ("touch %(d)s/start-%(i)s; echo %(i)s > mark-%(i)s; while [ ! -e %(d)s/go ]; do sleep 0.05; done; "
               "echo marks: $(ls mark-* | tr '\\n' ' '); echo overlay: $(cat new.txt)" % {"d": self.d, "i": i})
        with open(errf, "w") as ef:
            return subprocess.Popen([RRUN, "/bin/sh", "-c", cmd], cwd=self.wt, env=self.env(),
                                    stdout=subprocess.PIPE, stderr=ef, text=True)

    def started(self, i):
        return os.path.exists(os.path.join(self.d, "start-%s" % i))

    def test_three_run_at_once_a_fourth_waits_and_says_why_nothing_shared_breaks(self):
        wfile(os.path.join(self.wt, "new.txt"), "untracked-v1\n")           # shipped by every overlay
        errs = [os.path.join(self.d, "err-%d" % i) for i in range(4)]
        ps = [self.job(i, errs[i]) for i in range(3)]
        self.wait_for(lambda: all(self.started(i) for i in range(3)), "3 jobs never ran at once")
        p4 = self.job(3, errs[3])
        self.wait_for(lambda: "waiting for this worktree" in self.read(errs[3]),
                      "the 4th never said it waits")
        time.sleep(1.0)
        self.assertFalse(self.started(3))                                   # it really waits
        err4 = self.read(errs[3])
        self.assertIn("this worktree runs at most 3 rrun jobs at once (fleet.json wt_lanes); 3 running", err4)
        self.assertRegex(err4, r"; waited \d+ s \(/bin/sh -c 'touch")      # how long + names the holders
        self.assertIn("on mini, running", err4)
        self.assertIn("gives up after", err4)
        open(os.path.join(self.d, "go"), "w").close()
        outs = []
        for i, p in enumerate(ps + [p4]):
            out, _ = p.communicate(timeout=60)
            self.assertEqual(p.returncode, 0, self.read(errs[i]))
            self.assertIn("rrun: pass (exit 0 on mini", self.read(errs[i]))   # never a local fallback
            self.assertNotIn("git push", self.read(errs[i]))                  # no push failed (ref locks)
            outs.append(out)
        for i in range(3):                                                  # own checkout each: own mark only
            self.assertIn("marks: mark-%d\n" % i, outs[i])
            self.assertIn("overlay: untracked-v1\n", outs[i])
        # the 4th ran on a freed lane: its checkout is one of the three, cleaned for it (git clean)
        self.assertIn("marks: mark-3\n", outs[3])
        # three mirrors, three refs: lane 0 = the worktree's own, lanes 1-2 their own ids
        ids = [rd_run.lane_mirror_id(self.wt12, k) for k in range(3)]
        self.assertEqual(ids[0], self.wt12)
        self.assertEqual(len(set(ids)), 3)
        w2 = os.path.join(self.home, "rr", "w2")
        slug = rd_run.resolve_worktree(self.wt)["slug"]
        self.assertEqual(sorted(n for n in os.listdir(w2) if not n.startswith(".")),
                         sorted("%s-%s" % (slug, x) for x in ids))
        bare = os.path.join(self.home, "rr", "git", slug + ".git")
        head = self.git("-C", self.wt, "rev-parse", "HEAD").strip()
        refs = self.git("-C", bare, "for-each-ref", "--format=%(refname) %(objectname)", "refs/").split("\n")
        for x in ids:
            self.assertIn("refs/rrun/%s %s" % (x, head), refs)
        self.assertIn("refs/remotes/origin/main %s" % head, refs)           # the shared base ref, intact
        self.assertEqual(self.git("-C", bare, "fsck", "--no-progress"), "")
        # both waits, apart: route.log lock_s / slot_s (client), runs.log lock_s / slot_s (worker)
        route = self.read(os.path.join(self.home, ".local", "state", "rdocker", "route.log"))
        locks = [float(x) for x in __import__("re").findall(r"\tlock_s=([\d.]+)", route)]
        self.assertEqual(len(locks), 4, route)
        self.assertGreaterEqual(max(locks), 1.0)                            # the 4th's lane wait
        self.assertEqual(len(__import__("re").findall(r" slot_s=[\d.]+", route)), 4, route)
        runs = self.read(os.path.join(self.home, "rr", "log", "runs.log"))
        self.assertEqual(len(__import__("re").findall(r" node=\S+ lock_s=[\d.]+ slot_s=[\d.]+ spred_s=\S+ cpu_s=\S+ away_s=\S+ peak_mb=\S+ wgate=\S+ placed=\S+ guess=\S+\n", runs)), 4, runs)

    def holder(self, mode="one", wait=30, tag="h", fleet="/nonexistent"):
        out, release = os.path.join(self.d, "out-" + tag), os.path.join(self.d, "rel-" + tag)
        p = subprocess.Popen([sys.executable, "-c", LANE_HOLDER, self.wt12, mode, str(wait), out, release, fleet],
                             env=self.env(), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        return p, out, release

    def got(self, out):
        return os.path.exists(out) and self.read(out).startswith("got")

    def test_gate_a_writer_waits_for_running_jobs_and_jobs_wait_for_a_writer(self):
        j, j_out, j_rel = self.holder("one", tag="j")                       # a pool job runs
        self.wait_for(lambda: self.got(j_out), "job never started")
        w, w_out, w_rel = self.holder("ex", tag="w")                        # a writer comes
        time.sleep(1.5)
        self.assertFalse(os.path.exists(w_out))                             # waits for the job
        open(j_rel, "w").close()
        self.wait_for(lambda: self.got(w_out), "the writer never got the worktree")
        self.assertEqual(self.read(w_out), "got [0]")
        k, k_out, k_rel = self.holder("one", tag="k")                       # lanes 1-2 free, but a writer runs
        time.sleep(1.5)
        self.assertFalse(os.path.exists(k_out))
        self.assertIn("another rrun is writing into this worktree",       # says why it waits
                      self.read_err_until(k, "another rrun is writing into this worktree"))
        open(w_rel, "w").close()
        self.wait_for(lambda: self.got(k_out), "the job never ran after the writer")
        open(k_rel, "w").close()
        for p in (j, w, k):
            self.assertEqual(p.wait(10), 0)
        # a writer that never gets in: exit 72 path (WorktreeBusy), bounded
        j, j_out, j_rel = self.holder("one", tag="j2")
        self.wait_for(lambda: self.got(j_out), "job never started")
        w, w_out, _ = self.holder("ex", wait=1.5, tag="w2")
        self.assertEqual(w.wait(20), 72)
        self.assertIn("other rruns from this worktree kept running after 2 s", self.read(w_out))
        open(j_rel, "w").close()

    def read_err_until(self, p, text, secs=10):
        buf, end = "", time.time() + secs
        os.set_blocking(p.stderr.fileno(), False)
        while text not in buf and time.time() < end:
            chunk = p.stderr.read()
            buf += chunk or ""
            time.sleep(0.1)
        return buf

    def test_a_wt_lanes_change_while_running_never_breaks_exclusivity(self):
        three = os.path.join(self.d, "fleet3.json")
        one = os.path.join(self.d, "fleet1.json")
        with open(os.path.join(rdmods.STAGE, "fleet.json")) as f:
            doc = json.load(f)
        for path, n in ((three, 3), (one, 1)):
            with open(path, "w") as f:
                json.dump(dict(doc, wt_lanes=n), f)
        hs = [self.holder("one", tag="l%d" % i, fleet=three) for i in range(3)]
        for _p, out, _r in hs:
            self.wait_for(lambda out=out: self.got(out), "a lane holder never started")
        lane2 = next(h for h in hs if self.read(h[1]) == "got [2]")
        for h in hs:
            if h is not lane2:
                open(h[2], "w").close()                                       # only lane 2 still runs
        # fleet.json now says 1 lane: a writer still waits for the run on lane 2 (the gate, not lane count)
        w, w_out, w_rel = self.holder("ex", tag="w", fleet=one)
        time.sleep(1.5)
        self.assertFalse(os.path.exists(w_out))
        # ...and a 1-lane job may run on lane 0 meanwhile (lane 2 is outside its range, not a conflict)
        j, j_out, j_rel = self.holder("one", tag="j", fleet=one)
        self.wait_for(lambda: self.got(j_out), "a 1-lane job never ran")
        self.assertEqual(self.read(j_out), "got [0]")
        open(lane2[2], "w").close()
        open(j_rel, "w").close()
        self.wait_for(lambda: self.got(w_out), "the writer never got in")
        open(w_rel, "w").close()
        # raised back to 3 while a writer runs: a 3-lane job still waits for it
        w, w_out, w_rel = self.holder("ex", tag="w3", fleet=one)
        self.wait_for(lambda: self.got(w_out), "writer never started")
        j, j_out, j_rel = self.holder("one", tag="j3", fleet=three)
        time.sleep(1.5)
        self.assertFalse(os.path.exists(j_out))
        open(w_rel, "w").close()
        self.wait_for(lambda: self.got(j_out), "the job never ran after the writer")
        open(j_rel, "w").close()

    def gate_free_for_sh(self):
        st = os.path.join(self.home, ".local", "state", "rdocker", "rrun-%s.gate" % self.wt12)
        fd = os.open(st, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return True
        except OSError:
            return False
        finally:
            os.close(fd)

    def test_a_shared_sharded_run_never_runs_a_shard_locally(self):
        p, out, rel = self.holder("shard-sh", tag="s")
        self.wait_for(lambda: os.path.exists(out), "the shard never ended")
        self.assertRegex(self.read(out), r"^got \[0\] rc=75 mode=sh$")      # infra, and the gate never moved
        self.assertFalse(os.path.exists(out + ".ran"))                      # the command never ran here
        open(rel + ".end", "w").close()
        self.assertEqual(p.wait(10), 0)

    def test_an_exclusive_sharded_run_keeps_ex_through_its_local_shard_and_after(self):
        p, out, rel = self.holder("shard-ex", tag="x")
        self.wait_for(lambda: os.path.exists(out + ".ran"), "the local shard never ran")
        self.assertFalse(self.gate_free_for_sh())                           # EX while the shard runs
        open(rel, "w").close()
        self.wait_for(lambda: os.path.exists(out), "the shard never ended")
        self.assertEqual(self.read(out), "got [0] rc=0 mode=ex")
        self.assertFalse(self.gate_free_for_sh())                           # still EX after it: copy-back next
        open(rel + ".end", "w").close()
        self.assertEqual(p.wait(10), 0)
        self.assertTrue(self.gate_free_for_sh())

    def test_two_exclusive_runs_local_shards_never_overlap(self):
        a, a_out, a_rel = self.holder("shard-ex", tag="sa")
        b, b_out, b_rel = self.holder("shard-ex", tag="sb")
        self.wait_for(lambda: os.path.exists(a_out + ".ran") or os.path.exists(b_out + ".ran"), "no shard ran")
        time.sleep(1.5)
        first, second = ((a_out, a_rel), (b_out, b_rel)) if os.path.exists(a_out + ".ran") else \
            ((b_out, b_rel), (a_out, a_rel))
        self.assertFalse(os.path.exists(second[0] + ".ran"))                # the other waits for the gate
        open(first[1], "w").close()
        open(first[1] + ".end", "w").close()
        self.wait_for(lambda: os.path.exists(second[0] + ".ran"), "the second local shard never ran")
        open(second[1], "w").close()
        open(second[1] + ".end", "w").close()
        self.assertEqual((a.wait(10), b.wait(10)), (0, 0))
        s1 = [float(x) for x in self.read(first[0] + ".span").split()]
        s2 = [float(x) for x in self.read(second[0] + ".span").split()]
        self.assertLessEqual(s1[1], s2[0])                                  # one after the other

    def test_no_path_changes_the_gate_mode_mid_run(self):
        """The mode is set once per run (take_wt_lanes) and cleared only on release: a held gate cannot be
        taken again, and no other code assigns the mode or converts a gate flock."""
        import re
        src = open(os.path.join(rdmods.STAGE, "rd_run.py")).read()
        body = {}
        for m in re.finditer(r"^def (\w+)\(.*?(?=^def |^class |\Z)", src, re.S | re.M):
            body[m.group(1)] = m.group(0)
        setters = sorted(n for n, b in body.items() if re.search(r'WT\["mode"\]\s*=(?!=)|WT\.update\(.*\bmode=', b))
        self.assertEqual(setters, ["release_wt_lanes", "take_wt_lanes"])
        gate_flocks = sorted(n for n, b in body.items() if re.search(r"flock\((gate|WT\[\"gate\"\])", b))
        self.assertEqual(gate_flocks, [])                                   # only via _flock_nb, in take_wt_lanes
        self.assertEqual(sorted(n for n, b in body.items() if "_flock_nb(gate" in b), ["take_wt_lanes"])
        p, out, rel = self.holder("one", tag="t")
        self.wait_for(lambda: self.got(out), "holder never started")
        open(rel, "w").close()
        p.wait(10)
        code = ("import sys; sys.path.insert(0, %r); import rdmods, os; r = rdmods.owner('rrun')\n"
                "c = {'fleet_path': '/nonexistent'}; r.take_wt_lanes('%s', 5, c)\n"
                "try:\n    r.take_wt_lanes('%s', 5, c, exclusive=True); print('converted', flush=True)\n"
                "except RuntimeError as e:\n    print('refused', r.WT['mode'], flush=True)\nos._exit(0)\n"
                % (os.path.dirname(os.path.abspath(__file__)), self.wt12, self.wt12))
        r = subprocess.run([sys.executable, "-c", code], env=self.env(), capture_output=True, text=True, timeout=30)
        self.assertEqual(r.stdout.strip(), "refused sh", r.stderr)

    def test_build_with_outputs_and_local_fallback_hold_the_worktree_alone(self):
        h, h_out, h_rel = self.holder("one", tag="d")                       # another rrun on lane 0
        self.wait_for(lambda: os.path.exists(h_out), "holder never started")
        # a run whose push fails falls back to this machine, in the worktree: it must wait for lane 0
        errf = os.path.join(self.d, "err-local")
        marker = os.path.join(self.d, "ran-local")
        with open(errf, "w") as ef:
            p = subprocess.Popen([RRUN, "/bin/sh", "-c", 'touch %s; echo "mode=$RDOCKER_MODE"' % marker],
                                 cwd=self.wt, env=self.env(RRUN_GIT_URL=os.path.join(self.d, "nope", "x.git")),
                                 stdout=subprocess.PIPE, stderr=ef, text=True)
        self.wait_for(lambda: "this run writes into the worktree" in self.read(errf), "the local run never waited")
        time.sleep(0.5)
        self.assertFalse(os.path.exists(marker))
        open(h_rel, "w").close()
        out, _ = p.communicate(timeout=60)
        self.assertEqual((p.returncode, out), (0, "mode=local\n"), self.read(errf))
        self.assertEqual(h.wait(10), 0)
        # a build that copies outputs back (--outputs) runs alone from the start
        h, h_out, h_rel = self.holder("one", tag="e")
        self.wait_for(lambda: os.path.exists(h_out), "holder never started")
        errf = os.path.join(self.d, "err-build")
        with open(errf, "w") as ef:
            p = subprocess.Popen([RRUN, "--outputs", "dist", "/bin/sh", "-c", "mkdir -p dist && echo b > dist/a.txt"],
                                 cwd=self.wt, env=self.env(), stdout=subprocess.PIPE, stderr=ef, text=True)
        self.wait_for(lambda: "this run writes into the worktree" in self.read(errf), "the build never waited")
        self.assertFalse(os.path.exists(os.path.join(self.wt, "dist")))
        open(h_rel, "w").close()
        p.communicate(timeout=60)
        self.assertEqual(p.returncode, 0, self.read(errf))
        self.assertEqual(self.read(os.path.join(self.wt, "dist", "a.txt")), "b\n")

    def test_a_slot_wait_is_logged_as_slot_s_not_lock_s(self):
        import re
        import threading
        self.write_cfg(rr_slots=1, rr_slots_base=1, rr_status_every_s=0.5)
        slots = os.path.join(self.home, "rr", "slots")
        os.makedirs(slots)
        fd = os.open(os.path.join(slots, "0"), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)                                      # another job holds the slot
        t = threading.Timer(2.5, os.close, [fd])
        t.start()
        r = self.rrun("/bin/sh", "-c", "echo ran")
        t.join()
        self.assertEqual((r.returncode, r.stdout), (0, "ran\n"), r.stderr)
        route = self.read(os.path.join(self.home, ".local", "state", "rdocker", "route.log"))
        # the slot was held 2.5 s from launch; the runner's wait starts after the push + overlay
        self.assertGreaterEqual(float(re.search(r" slot_s=([\d.]+)", route).group(1)), 1.0, route)
        self.assertLess(float(re.search(r"\tlock_s=([\d.]+)", route).group(1)), 1.0, route)
        runs = self.read(os.path.join(self.home, "rr", "log", "runs.log"))
        m = re.search(r" wait_s=([\d.]+) .* lock_s=([\d.]+) slot_s=([\d.]+) spred_s=\S+ cpu_s=\S+ away_s=\S+ peak_mb=\S+ wgate=\S+ placed=\S+ guess=\S+\n", runs)
        self.assertGreaterEqual(float(m.group(3)), 1.0, runs)
        self.assertLess(float(m.group(2)), 1.0, runs)
        self.assertGreaterEqual(float(m.group(1)), float(m.group(3)))      # wait_s keeps its meaning (both)

    def test_a_pinned_host_is_logged_forced_and_a_planned_one_routed(self):
        """rrun --host (RRUN_HOST) -> placed=forced in both logs; no pin -> placed=routed: the worker audit
        (rd-measure --worker-value) leaves forced runs out of its verdict."""
        import re
        self.write_cfg()
        logs = os.path.join(self.home, ".local", "state", "rdocker", "route.log"), \
            os.path.join(self.home, "rr", "log", "runs.log")
        for env, want in (({"RRUN_HOST": "mini"}, "forced"), ({}, "routed")):
            r = self.rrun("/bin/sh", "-c", "echo ran", **env)
            self.assertEqual((r.returncode, r.stdout), (0, "ran\n"), r.stderr)
            route, runs = (self.read(p).splitlines()[-1] for p in logs)
            self.assertRegex(route, r"\brrun\b.*\t.*\bplaced=%s\b" % want)
            self.assertRegex(runs, r" wgate=\S+ placed=%s guess=\S+$" % want)
            self.assertEqual(len(re.findall(r"\bplaced=", route)), 1, route)

    def test_not_is_read_from_rrun_and_a_bad_name_never_runs_the_command(self):
        from unittest import mock
        env = {"RRUN_NOT": " hp, nickmbp ,", "RRUN_HOST": ""}
        self.assertEqual(rd_run.Opts(env).avoid, ["hp", "nickmbp"])
        self.assertEqual(env, {})                                          # popped: never reaches the command
        self.write_cfg()                                  # no fleet: nothing to keep off, so it refuses
        for argv, env in ((("--not", "nosuch"), {}), (("--not=nosuch",), {}), ((), {"RRUN_NOT": "nosuch"})):
            r = self.rrun(*argv, "/bin/sh", "-c", "echo ran", **env)
            self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
            self.assertIn("--not needs the fleet's workers", r.stderr)
        with mock.patch.object(rd_run.subprocess, "Popen") as popen:      # --not never starts the warmer
            rd_run.trigger_warm({"rr_not": ["hp"]}, None, None, None, None)
        self.assertFalse(popen.called)

    def test_a_push_lock_timeout_fails_the_attempt_and_never_pushes(self):
        from unittest import mock
        wt = rd_run.resolve_worktree(self.wt)
        cfg = {"host": "mini", "rr_root": "rr", "rr_push_timeout_s": 1, "rr_base_branches": []}
        lk = rd_run.push_lock("mini", 30).__enter__()                       # another push holds it
        real = subprocess.run
        calls = []

        def spy(args, *a, **kw):
            calls.append(list(args))
            return real(args, *a, **kw)
        try:
            with mock.patch.object(rd_run.subprocess, "run", spy):
                with self.assertRaises(rd_run.RunError) as cm:
                    rd_run.push(cfg, wt)
        finally:
            lk.__exit__(None, None, None)
        self.assertIn("another push to mini from this Mac did not finish in 1 s", str(cm.exception))
        self.assertFalse([c for c in calls if "push" in c])                 # git push never ran

    def test_lane_ids_never_collide(self):
        ids = [rd_run.lane_mirror_id(self.wt12, k, n) for k in range(8) for n in range(8)]
        self.assertEqual(len(set(ids)), 64)
        self.assertTrue(all(__import__("re").match(r"^[0-9a-f]{12}$", x) for x in ids))
        self.assertEqual(rd_run.lane_mirror_id(self.wt12, 0, 2), rd_run.short_hash("%s:lane2" % self.wt12, 12))

    def test_a_push_waits_for_another_processes_push_to_that_worker(self):
        """push_lock is cross-process: while another process pushes to this worker, ours waits."""
        st = os.path.join(self.home, ".local", "state", "rdocker")
        os.makedirs(st, exist_ok=True)
        name = os.path.basename(rd_run.push_lock(rd_common.DEFAULTS["host"]).path)   # push-<host>.lock
        fd = os.open(os.path.join(st, name), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)                                      # "another rrun is pushing"
        p = self.popen("/bin/sh", "-c", "echo ran")
        time.sleep(2.0)
        log = self.read(self.sshlog) if os.path.exists(self.sshlog) else ""
        self.assertNotIn("receive-pack", log)                               # it has not pushed
        self.assertIsNone(p.poll())
        os.close(fd)
        out, err = p.communicate(timeout=60)
        self.assertEqual((p.returncode, out), (0, "ran\n"), err)
        self.assertIn("receive-pack", self.read(self.sshlog))


class CodexSandbox(RunBase):
    """rrun inside a Codex sandbox (Codex sets CODEX_SANDBOX on every command; 2026-11-14): one the
    pool cannot be reached from runs the command here, cleanly, before any state write (it used to
    die with a PermissionError traceback, exit 1, the command never run); ssh never tries to create
    a ControlMaster in the read-only ~/.ssh."""
    NO_NET = {"CODEX_SANDBOX": "seatbelt", "CODEX_SANDBOX_NETWORK_DISABLED": "1"}

    def test_ssh_never_creates_a_master_inside_codex(self):
        from unittest import mock
        with mock.patch.dict("os.environ", {"CODEX_SANDBOX": "seatbelt"}):
            o = rd_run.ssh_opts()
        self.assertEqual(o[:4], ["-o", "ControlPath=~/.ssh/rr-%C", "-o", "ControlMaster=no"])
        self.assertFalse(any(x.startswith("ControlPersist") for x in o))
        with mock.patch.dict("os.environ"):
            os.environ.pop("CODEX_SANDBOX", None)
            o = rd_run.ssh_opts()
        self.assertIn("ControlMaster=auto", o)                     # negative control: everyone else
        self.assertIn("ControlPersist=30m", o)

    def test_no_network_runs_here_without_touching_ssh_or_state(self):
        st = os.path.join(self.home, ".local", "state", "rdocker")
        before = sorted(os.listdir(st)) if os.path.isdir(st) else []
        r = self.rrun("/bin/sh", "-c", 'echo "mode=$RDOCKER_MODE rrun=$RRUN"; exit 3', **self.NO_NET)
        self.assertEqual((r.returncode, r.stdout), (3, "mode=local rrun=0\n"), r.stderr)
        self.assertIn("rrun: cannot use the pool here (this Codex sandbox has no network) - running on "
                      "the laptop instead", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertFalse(os.path.exists(self.sshlog))               # no ssh at all
        self.assertEqual(sorted(os.listdir(st)) if os.path.isdir(st) else [], before)
        r = self.rrun("/bin/sh", "-c", 'echo "mode=$RDOCKER_MODE"', CODEX_SANDBOX="seatbelt")
        self.assertEqual((r.returncode, r.stdout), (0, "mode=\n"), r.stderr)   # network on: the pool

    def test_unwritable_state_dir_runs_here(self):
        st = os.path.join(self.home, ".local", "state", "rdocker")
        os.makedirs(st, exist_ok=True)
        os.chmod(st, 0o500)                     # empty: tearDown's rmtree removes it in any mode
        try:
            r = self.rrun("/bin/sh", "-c", 'echo "mode=$RDOCKER_MODE"', CODEX_SANDBOX="seatbelt")
        finally:
            os.chmod(st, 0o700)
        self.assertEqual((r.returncode, r.stdout), (0, "mode=local\n"), r.stderr)
        self.assertIn("(this Codex sandbox cannot write ~/.local/state/rdocker)", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(os.listdir(st), [])                       # the probe file is gone too

    def test_a_build_without_known_outputs_runs_here_except_in_strict_mode(self):
        marker = os.path.join(self.d, "ran")
        cmd = ("/bin/sh", "-c", ": > %s; : npm run build" % marker)
        r = self.rrun(*cmd, RRUN_STRICT="1")
        self.assertEqual(r.returncode, 75, r.stderr)
        self.assertIn("RRUN_STRICT=1: not running it on this machine", r.stderr)
        self.assertIn("--outputs", r.stderr)
        self.assertFalse(os.path.exists(marker))
        self.assertEqual(self.rrun(*cmd).returncode, 0)
        self.assertTrue(os.path.exists(marker))

    def test_strict_and_db_jobs_never_run_here(self):
        marker = os.path.join(self.d, "ran")
        r = self.rrun("/bin/sh", "-c", "touch %s" % marker, RRUN_STRICT="1", **self.NO_NET)
        self.assertEqual(r.returncode, 75, r.stderr)
        self.assertIn("rrun: infra (exit 75", r.stderr)
        self.assertIn("RRUN_STRICT=1: not running it on this machine", r.stderr)
        r = self.rrun("/bin/sh", "-c", "touch %s; : test:db" % marker, **self.NO_NET)
        self.assertEqual(r.returncode, 75, r.stderr)
        self.assertIn("this Codex sandbox has no network; a db job never runs on this machine", r.stderr)
        self.assertFalse(os.path.exists(marker))

    def test_where_says_it_would_run_here(self):
        r = self.rrun("--where", "true", **self.NO_NET)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr, "rrun: would run on this machine: this Codex sandbox has no network\n")
        self.assertFalse(os.path.exists(self.sshlog))


if __name__ == "__main__":
    unittest.main()
